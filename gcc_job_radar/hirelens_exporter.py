"""Stateless HireLens Apply discovery batch exporter for GCC Job Radar.

Scans ATS boards using GCC Job Radar's async scanner in broad discovery mode
(without single-user Android exclusions or strict >=1.0 YOE rejections), fetches
plain-text job descriptions without anti-bot bypass, extracts raw compensation
snippets without making pass/fail salary verdicts, and emits NormalizedJobBatchV1
payloads either to a local JSON file (--output-json) or via HMAC-SHA256 signed
chunked HTTP POSTs (--ingest-url).

SECURITY / PRIVACY INVARIANT:
This module must NEVER read or transmit local candidate PII files
(data/candidate_profile.json, builder/, tailored/) or Turso credentials.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Optional
import uuid

import httpx

from gcc_job_radar.config import COMPANIES
from gcc_job_radar.db import canonicalize_url, make_job_key
from gcc_job_radar.deep_verifier import (
    CLOSED_JOB_PATTERNS,
    clean_html_to_text,
    fetch_job_content,
)
from gcc_job_radar.dormant_companies import DORMANT_REGISTRY
from gcc_job_radar.filters import (
    broad_discovery_mode,
    extract_application_dates,
    is_remote_opening,
    normalize_date_str,
)
from gcc_job_radar.models import ATSProvider, CompanyConfig, JobPosting
from gcc_job_radar.scanner import DEFAULT_GLOBAL_CONCURRENCY, scan_all_companies

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "1.0"
SOURCE_SYSTEM = "gcc-job-radar"
MAX_CHUNK_SIZE = 100
MAX_DESCRIPTION_CHARS = 30_000
MAX_COMPENSATION_SNIPPETS = 8
DEFAULT_JD_FETCH_CONCURRENCY = 12

# Matches raw compensation phrases/lines for downstream Phase 3 classification in HireLens.
# Does NOT make pass/fail salary decisions or infer undisclosed salaries.
_COMPENSATION_SNIPPET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?i)(?:₹|rs\.?|inr)\s*\d[\d,]*(?:\.\d+)?(?:\s*(?:-|–|—|to)\s*(?:₹|rs\.?|inr)?\s*\d[\d,]*(?:\.\d+)?)?\s*(?:lpa|lakhs?(?:\s+per\s+annum)?|lakh|lac|k(?:\s*/\s*month|\s+per\s+month)?|per\s+(?:annum|year|month)|p\.a\.|/\s*(?:yr|year|month|mo))?"
    ),
    re.compile(
        r"(?i)\b\d+(?:\.\d+)?(?:\s*(?:-|–|—|to)\s*\d+(?:\.\d+)?)?\s*(?:lpa|lakhs?\s+per\s+annum|lakh\s+p\.a\.|ctc)\b"
    ),
    re.compile(
        r"(?i)\b(?:ctc|salary|compensation|pay\s+range|base\s+salary|stipend|remuneration)\s*[:\-–—]?\s*[^\n.;]{3,90}"
    ),
    re.compile(
        r"(?i)(?:\$|usd)\s*\d[\d,]*(?:\.\d+)?\s*[kK]?(?:\s*(?:-|–|—|to)\s*(?:\$|usd)?\s*\d[\d,]*(?:\.\d+)?\s*[kK]?)?(?:\s*(?:per\s+(?:year|annum|month|hour)|/\s*(?:yr|year|mo|hr)|usd))?"
    ),
)

_HYBRID_PATTERN = re.compile(r"(?i)\bhybrid\b")
_ONSITE_PATTERN = re.compile(r"(?i)\b(?:on[- ]?site|in[- ]?office|work\s+from\s+office|wfo)\b")
_REMOTE_PATTERN = re.compile(r"(?i)\b(?:remote|work\s+from\s+home|wfh|distributed|virtual|anywhere)\b")


def detect_source_commit(repo_root: Optional[Path] = None) -> str:
    """Resolve current git short SHA cleanly without failing when git is unavailable."""
    env_sha = os.getenv("GCC_RADAR_SOURCE_COMMIT", "").strip()
    if env_sha:
        return env_sha[:40]
    root = repo_root or Path(__file__).resolve().parent.parent
    try:
        out = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            timeout=3,
            text=True,
        ).strip()
        return out or "unknown"
    except Exception:
        return "unknown"


def extract_compensation_snippets(text: Optional[str]) -> list[str]:
    """Extract raw compensation/salary phrases from JD text without evaluating pass/fail."""
    if not text or not text.strip():
        return []

    snippets: list[str] = []
    seen_lower: set[str] = set()

    for line in re.split(r"[\r\n]+", text):
        cleaned_line = " ".join(line.split()).strip()
        if not cleaned_line:
            continue
        for pattern in _COMPENSATION_SNIPPET_PATTERNS:
            for match in pattern.finditer(cleaned_line):
                snippet = " ".join(match.group(0).split()).strip(" ,;:-–—|•")
                if len(snippet) < 4:
                    continue
                if len(snippet) > 140:
                    snippet = snippet[:140].rstrip()
                # Require at least one digit so generic prose like "competitive salary" is kept only if explicit or skip noise
                if not any(ch.isdigit() for ch in snippet):
                    continue
                key = snippet.lower()
                if key not in seen_lower:
                    seen_lower.add(key)
                    snippets.append(snippet)
                    if len(snippets) >= MAX_COMPENSATION_SNIPPETS:
                        return snippets
    return snippets


def parse_locations_list(location_raw: str) -> list[str]:
    """Split a raw location string into deduplicated location tokens."""
    if not location_raw or not location_raw.strip():
        return []
    parts = re.split(r"\s*[;|/]\s*", location_raw.strip())
    result: list[str] = []
    seen: set[str] = set()
    for part in parts:
        cleaned = " ".join(part.split()).strip()
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            result.append(cleaned)
    return result or [location_raw.strip()]


def infer_workplace_type(location_raw: str, is_remote: bool, description_text: str = "") -> str:
    """Infer coarse workplaceType: REMOTE, HYBRID, ONSITE, or UNKNOWN."""
    combined_loc = (location_raw or "").strip()
    if _HYBRID_PATTERN.search(combined_loc):
        return "HYBRID"
    if is_remote or _REMOTE_PATTERN.search(combined_loc):
        return "REMOTE"
    if _ONSITE_PATTERN.search(combined_loc):
        return "ONSITE"
    sample = (description_text or "")[:1500]
    if _HYBRID_PATTERN.search(sample):
        return "HYBRID"
    if _ONSITE_PATTERN.search(sample):
        return "ONSITE"
    if _REMOTE_PATTERN.search(sample):
        return "REMOTE"
    return "UNKNOWN"


def is_posting_closed_by_text(description_text: str) -> bool:
    """Detect explicitly closed/expired job posting text."""
    if not description_text:
        return False
    return any(p.search(description_text) for p in CLOSED_JOB_PATTERNS)


def build_normalized_job_v1(
    job: JobPosting,
    *,
    board_token: Optional[str] = None,
    description_text: str = "",
    description_fetch_status: str = "OK",
) -> dict[str, Any]:
    """Convert a GCC Job Radar JobPosting into a NormalizedJobV1 dictionary."""
    raw_url = str(job.apply_url).strip()
    canonical_url = canonicalize_url(raw_url) or raw_url
    clean_desc = clean_html_to_text(description_text or getattr(job, "description", None) or "")
    if len(clean_desc) > MAX_DESCRIPTION_CHARS:
        clean_desc = clean_desc[:MAX_DESCRIPTION_CHARS].rstrip()

    loc_raw = (job.location or "").strip() or "India"
    is_remote_claimed = bool(getattr(job, "is_remote", False) or is_remote_opening(job))
    workplace_type = infer_workplace_type(loc_raw, is_remote_claimed, clean_desc)

    published_at = normalize_date_str(getattr(job, "published_date", None))
    start_date, end_date = extract_application_dates(clean_desc, published_at)
    deadline = normalize_date_str(getattr(job, "application_end_date", None)) or end_date
    effective_published = published_at or start_date

    comp_snippets = extract_compensation_snippets(clean_desc)
    external_id = make_job_key(job)

    return {
        "externalId": external_id,
        "provider": job.provider.value.upper(),
        "boardToken": board_token or "",
        "company": job.company.strip(),
        "title": job.title.strip(),
        "locations": parse_locations_list(loc_raw),
        "locationRaw": loc_raw,
        "workplaceType": workplace_type,
        "isRemoteClaimed": is_remote_claimed,
        "canonicalApplyUrl": canonical_url,
        "rawApplyUrl": raw_url,
        "publishedAt": effective_published,
        "applicationDeadline": deadline,
        "descriptionText": clean_desc,
        "descriptionFetchStatus": description_fetch_status,
        "compensationRawSnippets": comp_snippets,
        "sourceMetadata": {
            "rawJobId": str(job.id),
            "discoveredVia": "ATS_PUBLIC_API" if job.provider != ATSProvider.CUSTOM else "CAREER_PAGE",
        },
    }


def build_normalized_batch_v1(
    jobs: list[dict[str, Any]],
    *,
    batch_id: Optional[str] = None,
    source_commit: Optional[str] = None,
    started_at: Optional[str] = None,
    completed_at: Optional[str] = None,
    companies_scanned: int = 0,
    companies_skipped_dormant: int = 0,
    raw_postings_fetched: int = 0,
    provider_error_count: int = 0,
) -> dict[str, Any]:
    """Assemble a NormalizedJobBatchV1 envelope."""
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    effective_batch_id = batch_id or f"scan-{now_iso}-{uuid.uuid4().hex[:8]}"
    return {
        "schemaVersion": SCHEMA_VERSION,
        "batchId": effective_batch_id,
        "sourceSystem": SOURCE_SYSTEM,
        "sourceCommit": source_commit or detect_source_commit(),
        "startedAt": started_at or now_iso,
        "completedAt": completed_at or now_iso,
        "stats": {
            "companiesScanned": companies_scanned,
            "companiesSkippedDormant": companies_skipped_dormant,
            "rawPostingsFetched": raw_postings_fetched,
            "normalizedPostingsEmitted": len(jobs),
            "providerErrorCount": provider_error_count,
        },
        "jobs": jobs,
    }


def chunk_normalized_batch(
    batch: dict[str, Any],
    max_chunk_size: int = MAX_CHUNK_SIZE,
) -> list[dict[str, Any]]:
    """Split a NormalizedJobBatchV1 into bounded chunks (<= max_chunk_size jobs each).

    When a batch fits in a single chunk, preserves the original batchId verbatim.
    When split into multiple chunks, appends deterministic -chunk-NNN suffixes so each
    chunk carries its own Idempotency-Key.
    """
    chunk_size = max(1, min(max_chunk_size, MAX_CHUNK_SIZE))
    all_jobs = list(batch.get("jobs") or [])
    if len(all_jobs) <= chunk_size:
        single = dict(batch)
        single_stats = dict(batch.get("stats") or {})
        single_stats["normalizedPostingsEmitted"] = len(all_jobs)
        single["stats"] = single_stats
        single["jobs"] = all_jobs
        return [single]

    chunks: list[dict[str, Any]] = []
    base_id = str(batch["batchId"])
    total_chunks = (len(all_jobs) + chunk_size - 1) // chunk_size
    for idx in range(total_chunks):
        slice_jobs = all_jobs[idx * chunk_size : (idx + 1) * chunk_size]
        chunk_stats = dict(batch.get("stats") or {})
        chunk_stats["normalizedPostingsEmitted"] = len(slice_jobs)
        chunk_payload = dict(batch)
        chunk_payload["batchId"] = f"{base_id}-chunk-{idx + 1:03d}"
        chunk_payload["stats"] = chunk_stats
        chunk_payload["jobs"] = slice_jobs
        chunks.append(chunk_payload)
    return chunks


def sign_hirelens_payload(timestamp: str, body_bytes: bytes, secret: str) -> str:
    """Compute HMAC-SHA256 hex signature over `timestamp + '.' + rawBodyBytes`."""
    if not secret:
        raise ValueError("HIRELENS_INTERNAL_INGEST_SECRET must not be empty.")
    signing_input = timestamp.encode("utf-8") + b"." + body_bytes
    return hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).hexdigest()


def build_signed_headers(
    *,
    worker_id: str,
    batch_id: str,
    body_bytes: bytes,
    secret: str,
    timestamp: Optional[str] = None,
) -> dict[str, str]:
    """Construct authenticated HTTP headers for POST /api/internal/v1/apply/discovery/batches."""
    ts = timestamp if timestamp is not None else str(int(time.time()))
    signature = sign_hirelens_payload(ts, body_bytes, secret)
    return {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-HireLens-Worker-Id": worker_id,
        "X-HireLens-Timestamp": ts,
        "X-HireLens-Signature": signature,
        "Idempotency-Key": batch_id,
    }


async def enrich_postings_with_descriptions(
    postings: list[JobPosting],
    *,
    company_lookup: dict[str, CompanyConfig],
    fetch_missing_descriptions: bool = True,
    jd_concurrency: int = DEFAULT_JD_FETCH_CONCURRENCY,
    http_client: Optional[httpx.AsyncClient] = None,
) -> tuple[list[dict[str, Any]], int]:
    """Fetch full plain-text descriptions where missing and omit confirmed-closed postings.

    Never bypasses Cloudflare/anti-bot challenges (keeps UNVERIFIED_CHALLENGE jobs as-is).
    Returns (normalized_jobs, fetch_error_count).
    """
    sem = asyncio.Semaphore(max(1, jd_concurrency))
    owns_client = False
    if http_client is None and fetch_missing_descriptions:
        http_client = httpx.AsyncClient(timeout=12.0, follow_redirects=True)
        owns_client = True

    error_count = 0

    async def process_one(job: JobPosting) -> Optional[dict[str, Any]]:
        nonlocal error_count
        cfg = company_lookup.get(job.company.lower())
        board_token = cfg.board_token if cfg else None

        existing_desc = clean_html_to_text(getattr(job, "description", None) or "")
        fetch_status = "OK" if existing_desc else "SKIPPED"
        desc_text = existing_desc

        if not desc_text and fetch_missing_descriptions and http_client is not None:
            async with sem:
                fetched_text, status = await fetch_job_content(
                    str(job.apply_url),
                    provider=job.provider,
                    board_token=board_token,
                    client=http_client,
                )
            fetch_status = status
            desc_text = fetched_text
            if status in ("CLOSED_HTTP_404", "HTTP_410"):
                return None
            if status in ("ERROR", "CONNECTION_TIMEOUT"):
                error_count += 1

        if desc_text and is_posting_closed_by_text(desc_text):
            return None

        return build_normalized_job_v1(
            job,
            board_token=board_token,
            description_text=desc_text,
            description_fetch_status=fetch_status,
        )

    try:
        results = await asyncio.gather(*(process_one(j) for j in postings))
    finally:
        if owns_client and http_client is not None:
            await http_client.aclose()

    normalized = [item for item in results if item is not None]
    return normalized, error_count


async def run_hirelens_discovery_export(
    *,
    companies: Optional[list[CompanyConfig]] = None,
    company_filter: Optional[str] = None,
    provider_filter: Optional[str] = None,
    concurrency: int = DEFAULT_GLOBAL_CONCURRENCY,
    fetch_descriptions: bool = True,
    max_jobs: Optional[int] = None,
    batch_id: Optional[str] = None,
    scanner_client: Optional[httpx.AsyncClient] = None,
    jd_client: Optional[httpx.AsyncClient] = None,
) -> dict[str, Any]:
    """Run stateless ATS discovery in broad mode and build a NormalizedJobBatchV1 payload."""
    started_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    dormant_names = {entry.config.name.lower() for entry in DORMANT_REGISTRY}

    source_companies = list(companies) if companies is not None else list(COMPANIES)
    skipped_dormant = 0

    if company_filter:
        needle = company_filter.strip().lower()
        target_companies = [
            c for c in source_companies
            if needle in c.name.lower() or needle in c.board_token.lower()
        ]
    else:
        target_companies = []
        for c in source_companies:
            if c.name.lower() in dormant_names:
                skipped_dormant += 1
                continue
            target_companies.append(c)

    if provider_filter:
        prov_needle = provider_filter.strip().lower()
        target_companies = [
            c for c in target_companies
            if c.provider.value.lower() == prov_needle
        ]

    company_lookup = {c.name.lower(): c for c in target_companies}

    with broad_discovery_mode(True):
        raw_postings = await scan_all_companies(
            companies=target_companies,
            concurrency=concurrency,
            client=scanner_client,
        )

    if max_jobs is not None and max_jobs > 0:
        raw_postings = raw_postings[:max_jobs]

    normalized_jobs, jd_errors = await enrich_postings_with_descriptions(
        raw_postings,
        company_lookup=company_lookup,
        fetch_missing_descriptions=fetch_descriptions,
        http_client=jd_client,
    )

    completed_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return build_normalized_batch_v1(
        normalized_jobs,
        batch_id=batch_id,
        started_at=started_at,
        completed_at=completed_at,
        companies_scanned=len(target_companies),
        companies_skipped_dormant=skipped_dormant,
        raw_postings_fetched=len(raw_postings),
        provider_error_count=jd_errors,
    )


def write_batch_to_json(batch: dict[str, Any], output_path: Path) -> Path:
    """Persist a NormalizedJobBatchV1 payload to a local JSON file (dry-run)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(batch, indent=2, ensure_ascii=False), encoding="utf-8")
    return output_path


async def push_batch_to_hirelens(
    batch: dict[str, Any],
    *,
    ingest_url: str,
    secret: str,
    worker_id: str = "gcc-job-radar-worker",
    max_chunk_size: int = MAX_CHUNK_SIZE,
    timeout_seconds: float = 30.0,
    max_retries: int = 2,
    client: Optional[httpx.AsyncClient] = None,
) -> list[dict[str, Any]]:
    """Push a NormalizedJobBatchV1 in bounded signed chunks to HireLens internal ingestion API."""
    if not ingest_url or not ingest_url.strip():
        raise ValueError("ingest_url is required.")
    if not secret or not secret.strip():
        raise ValueError("HIRELENS_INTERNAL_INGEST_SECRET is required for signed ingestion.")

    chunks = chunk_normalized_batch(batch, max_chunk_size=max_chunk_size)
    responses: list[dict[str, Any]] = []

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout_seconds)

    try:
        for chunk in chunks:
            body_bytes = json.dumps(chunk, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            chunk_batch_id = str(chunk["batchId"])
            last_error: Optional[Exception] = None

            for attempt in range(max_retries + 1):
                headers = build_signed_headers(
                    worker_id=worker_id,
                    batch_id=chunk_batch_id,
                    body_bytes=body_bytes,
                    secret=secret,
                )
                try:
                    resp = await http.post(ingest_url.strip(), content=body_bytes, headers=headers)
                    if resp.status_code in (200, 201, 202):
                        responses.append(resp.json())
                        last_error = None
                        break
                    if resp.status_code >= 500 and attempt < max_retries:
                        await asyncio.sleep(0.5 * (2**attempt))
                        continue
                    raise httpx.HTTPStatusError(
                        f"HireLens ingestion rejected chunk '{chunk_batch_id}' with HTTP {resp.status_code}",
                        request=resp.request,
                        response=resp,
                    )
                except (httpx.ConnectError, httpx.ReadTimeout, httpx.ConnectTimeout) as exc:
                    last_error = exc
                    if attempt < max_retries:
                        await asyncio.sleep(0.5 * (2**attempt))
                        continue
                    raise

            if last_error is not None:
                raise last_error
    finally:
        if owns_client:
            await http.aclose()

    return responses
