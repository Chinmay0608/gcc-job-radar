"""Contract tests verifying the hardened non-root discovery worker Dockerfile."""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_dockerfile_is_hardened_non_root_and_excludes_playwright_browsers_and_pii() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")

    assert "FROM python:3.11-slim" in dockerfile
    assert "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1" in dockerfile
    assert "playwright install" not in dockerfile.lower()
    assert "USER worker" in dockerfile
    assert "COPY pyproject.toml" in dockerfile
    assert "COPY gcc_job_radar/" in dockerfile
    assert "COPY data/" not in dockerfile
    assert "COPY builder/" not in dockerfile
    assert "COPY tailored/" not in dockerfile
    assert 'ENTRYPOINT ["gcc-job-radar"]' in dockerfile

    for excluded in ("data/", "builder/", "tailored/", ".env", "tests/", "chrome-extension/"):
        assert excluded in dockerignore
