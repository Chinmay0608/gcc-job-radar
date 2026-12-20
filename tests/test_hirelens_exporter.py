"""Tests for GCC Job Radar stateless HireLens Apply discovery batch exporter."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from typer.testing import CliRunner

from gcc_job_radar.cli import app
from gcc_job_radar.filters import (
    broad_discovery_mode,
    matches_target_title,
    requires_experienced_candidate,
)
from gcc_job_radar.hirelens_exporter import (
    SCHEMA_VERSION,
    SOURCE_SYSTEM,
    build_normalized_batch_v1,
    build_normalized_job_v1,
    build_signed_headers,
    chunk_normalized_batch,
    enrich_postings_with_descriptions,
    extract_compensation_snippets,
    push_batch_to_hirelens,
    sign_hirelens_payload,
    write_batch_to_json,
)
from gcc_job_radar.models import ATSProvider, CompanyConfig, JobPosting


def test_broad_discovery_mode_allows_android_and_one_year_experience_without_affecting_default() -> None:
    # Default single-user mode preserves existing strict exclusions
    assert matches_target_title("Android Software Engineer") is False
    assert requires_experienced_candidate("Requires 1-2 years of experience in Java.") is True

    # Broad discovery mode emits Android and 1-2 year postings for HireLens Phase 3 evaluation
    with broad_discovery_mode(True):
        assert matches_target_title("Android Software Engineer") is True
        assert matches_target_title("Software Engineer - New Grad") is True
        assert requires_experienced_candidate("Requires 1-2 years of experience in Java.") is False

    # Context automatically restores default mode on exit
    assert matches_target_title("Android Software Engineer") is False
    assert requires_experienced_candidate("Requires 1-2 years of experience in Java.") is True


def test_normalized_job_v1_preserves_canonical_url_and_raw_compensation_snippets() -> None:
    posting = JobPosting(
        id="7791267003",
        company="Databricks",
        title="Software Engineer - University Graduate (2027)",
        location="Bengaluru, India (Hybrid)",
        apply_url="https://job-boards.greenhouse.io/databricks/jobs/7791267003?gh_jid=7791267003&utm_source=linkedin",
        published_date="2026-12-06",
        provider=ATSProvider.GREENHOUSE,
    )
    jd = (
        "Build distributed backend systems in Java and Spring Boot.\n"
        "Compensation: ₹18 - 22 LPA plus equity.\n"
        "Application deadline: 15 Jan 2027."
    )

    normalized = build_normalized_job_v1(
        posting,
        board_token="databricks",
        description_text=jd,
        description_fetch_status="OK",
    )

    assert normalized["externalId"] == "greenhouse_databricks_7791267003"
    assert normalized["provider"] == "GREENHOUSE"
    assert normalized["boardToken"] == "databricks"
    assert normalized["canonicalApplyUrl"] == "https://job-boards.greenhouse.io/databricks/jobs/7791267003"
    assert "gh_jid=" in normalized["rawApplyUrl"]
    assert normalized["workplaceType"] == "HYBRID"
    assert normalized["isRemoteClaimed"] is False
    assert normalized["publishedAt"] == "2026-12-06"
    assert normalized["applicationDeadline"] == "2027-01-15"
    assert normalized["descriptionFetchStatus"] == "OK"
    assert any("18" in s and "22" in s for s in normalized["compensationRawSnippets"])
    assert "Java" in normalized["descriptionText"]


def test_extract_compensation_snippets_handles_inr_lpa_usd_and_undisclosed() -> None:
    assert extract_compensation_snippets("Great culture and competitive benefits.") == []

    snippets = extract_compensation_snippets(
        "Base Salary: INR 12,00,000 - 15,00,000 per annum\nStipend: ₹50,000/month\nUS Range: $110k - $130k"
    )
    assert len(snippets) >= 2
    assert any("12,00,000" in s for s in snippets)
    assert any("50,000" in s for s in snippets)


@pytest.mark.asyncio
async def test_enrich_omits_closed_postings_and_keeps_cloudflare_challenge() -> None:
    open_job = JobPosting(
        id="1",
        company="Acme",
        title="Software Engineer",
        location="Bengaluru, India",
        apply_url="https://boards.greenhouse.io/acme/jobs/1",
        provider=ATSProvider.GREENHOUSE,
    )
    closed_job = JobPosting(
        id="2",
        company="Acme",
        title="Software Engineer 1",
        location="Bengaluru, India",
        apply_url="https://boards.greenhouse.io/acme/jobs/2",
        provider=ATSProvider.GREENHOUSE,
    )
    challenge_job = JobPosting(
        id="3",
        company="Acme",
        title="Backend Engineer",
        location="India Remote",
        apply_url="https://boards.greenhouse.io/acme/jobs/3",
        provider=ATSProvider.GREENHOUSE,
    )

    async def fake_fetch(url: str, **kwargs):
        if url.endswith("/1"):
            return "Java Spring Boot backend role. CTC: 12 LPA.", "OK"
        if url.endswith("/2"):
            return "", "CLOSED_HTTP_404"
        return "", "UNVERIFIED_CHALLENGE"

    lookup = {"acme": CompanyConfig(name="Acme", provider=ATSProvider.GREENHOUSE, board_token="acme")}
    with patch("gcc_job_radar.hirelens_exporter.fetch_job_content", side_effect=fake_fetch):
        normalized, errors = await enrich_postings_with_descriptions(
            [open_job, closed_job, challenge_job],
            company_lookup=lookup,
            fetch_missing_descriptions=True,
        )

    assert errors == 0
    assert len(normalized) == 2
    by_id = {j["sourceMetadata"]["rawJobId"]: j for j in normalized}
    assert "1" in by_id
    assert "2" not in by_id
    assert by_id["3"]["descriptionFetchStatus"] == "UNVERIFIED_CHALLENGE"


def test_chunk_normalized_batch_splits_over_100_jobs_with_deterministic_ids() -> None:
    jobs = [
        {
            "externalId": f"greenhouse_acme_{i}",
            "provider": "GREENHOUSE",
            "company": "Acme",
            "title": f"Software Engineer {i}",
            "canonicalApplyUrl": f"https://boards.greenhouse.io/acme/jobs/{i}",
        }
        for i in range(235)
    ]
    batch = build_normalized_batch_v1(jobs, batch_id="scan-2026-12-07-base", companies_scanned=10)
    assert batch["schemaVersion"] == SCHEMA_VERSION
    assert batch["sourceSystem"] == SOURCE_SYSTEM

    chunks = chunk_normalized_batch(batch, max_chunk_size=100)
    assert len(chunks) == 3
    assert [len(c["jobs"]) for c in chunks] == [100, 100, 35]
    assert [c["batchId"] for c in chunks] == [
        "scan-2026-12-07-base-chunk-001",
        "scan-2026-12-07-base-chunk-002",
        "scan-2026-12-07-base-chunk-003",
    ]


@pytest.mark.asyncio
async def test_push_batch_to_hirelens_sends_valid_hmac_headers_and_chunks() -> None:
    secret = "test-internal-ingest-secret-at-least-32-bytes!"
    jobs = [
        {
            "externalId": f"greenhouse_acme_{i}",
            "provider": "GREENHOUSE",
            "company": "Acme",
            "title": f"Software Engineer {i}",
            "canonicalApplyUrl": f"https://boards.greenhouse.io/acme/jobs/{i}",
        }
        for i in range(5)
    ]
    batch = build_normalized_batch_v1(jobs, batch_id="scan-batch-hmac-01", companies_scanned=1)

    captured_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        ts = request.headers["X-HireLens-Timestamp"]
        sig = request.headers["X-HireLens-Signature"]
        expected = hmac.new(
            secret.encode("utf-8"),
            ts.encode("utf-8") + b"." + request.content,
            hashlib.sha256,
        ).hexdigest()
        assert hmac.compare_digest(sig, expected)
        body_json = json.loads(request.content.decode("utf-8"))
        assert request.headers["Idempotency-Key"] == body_json["batchId"]
        assert request.headers["X-HireLens-Worker-Id"] == "worker-test-1"
        return httpx.Response(
            200,
            json={
                "batchId": body_json["batchId"],
                "idempotentReplay": False,
                "insertedCount": len(body_json["jobs"]),
                "updatedCount": 0,
                "deduplicatedCount": 0,
                "rejectedValidationCount": 0,
                "status": "COMPLETED",
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as mock_client:
        responses = await push_batch_to_hirelens(
            batch,
            ingest_url="http://hirelens-backend:8080/api/internal/v1/apply/discovery/batches",
            secret=secret,
            worker_id="worker-test-1",
            max_chunk_size=2,
            client=mock_client,
        )

    assert len(captured_requests) == 3
    assert sum(r["insertedCount"] for r in responses) == 5


def test_write_batch_to_json_and_cli_export_hirelens_dry_run(tmp_path: Path) -> None:
    out_file = tmp_path / "batch.json"
    sample_batch = build_normalized_batch_v1([], batch_id="dry-run-01", companies_scanned=2)
    write_batch_to_json(sample_batch, out_file)

    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert loaded["batchId"] == "dry-run-01"
    assert loaded["schemaVersion"] == "1.0"

    runner = CliRunner()
    # Missing both --output-json and --ingest-url fails cleanly with exit code 2
    res_missing = runner.invoke(app, ["export-hirelens"])
    assert res_missing.exit_code == 2

    # Dry-run CLI writes JSON cleanly without touching SQLite/Turso/PII
    cli_out = tmp_path / "cli_batch.json"
    with patch(
        "gcc_job_radar.hirelens_exporter.run_hirelens_discovery_export",
        new=AsyncMock(return_value=sample_batch),
    ):
        res_ok = runner.invoke(app, ["export-hirelens", "--output-json", str(cli_out)])
    assert res_ok.exit_code == 0
    assert cli_out.exists()
    assert json.loads(cli_out.read_text(encoding="utf-8"))["batchId"] == "dry-run-01"


def test_sign_hirelens_payload_is_deterministic() -> None:
    headers = build_signed_headers(
        worker_id="w1",
        batch_id="b1",
        body_bytes=b'{"schemaVersion":"1.0"}',
        secret="a" * 32,
        timestamp="1765123456",
    )
    assert headers["X-HireLens-Signature"] == sign_hirelens_payload(
        "1765123456", b'{"schemaVersion":"1.0"}', "a" * 32
    )
    assert len(headers["X-HireLens-Signature"]) == 64
