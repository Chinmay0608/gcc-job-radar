"""Unit tests for the additive local headful Playwright Autopilot runner."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from gcc_job_radar.autopilot_runner import (
    CAPTCHA_SELECTORS,
    EXTRACT_DOM_FIELDS_JS,
    FILL_FIELD_JS,
    HIGHLIGHT_SUBMIT_BANNER_JS,
    process_single_job,
    run_autopilot_loop,
)


class FakeLocator:
    def __init__(self, count_value: int = 0, uploaded_files: list[str] | None = None) -> None:
        self._count = count_value
        self._uploaded = uploaded_files if uploaded_files is not None else []
        self.first = self

    async def count(self) -> int:
        return self._count

    async def set_input_files(self, path: str) -> None:
        self._uploaded.append(path)


class FakePlaywrightPage:
    def __init__(
        self,
        *,
        captcha_selector: str | None = None,
        has_password_wall: bool = False,
        dom_fields: list[dict[str, Any]] | None = None,
        file_selectors: list[str] | None = None,
    ) -> None:
        self.captcha_selector = captcha_selector
        self.has_password_wall = has_password_wall
        self.dom_fields = dom_fields or []
        self.file_selectors = file_selectors or []
        self.visited_urls: list[str] = []
        self.filled_calls: list[dict[str, Any]] = []
        self.uploaded_files: list[str] = []
        self.banner_highlighted = False
        self.submit_clicked = False

    async def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 30000) -> None:
        self.visited_urls.append(url)

    def locator(self, selector: str) -> FakeLocator:
        if self.captcha_selector and selector == self.captcha_selector:
            return FakeLocator(count_value=1)
        if selector == "input[type='password']":
            return FakeLocator(count_value=1 if self.has_password_wall else 0)
        if selector == "input[type='file']":
            return FakeLocator(
                count_value=len(self.file_selectors),
                uploaded_files=self.uploaded_files,
            )
        if selector in self.file_selectors:
            return FakeLocator(count_value=1, uploaded_files=self.uploaded_files)
        return FakeLocator(count_value=0)

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        if script == EXTRACT_DOM_FIELDS_JS:
            return {"fields": self.dom_fields, "fileSelectors": self.file_selectors}
        if script == FILL_FIELD_JS:
            self.filled_calls.append(dict(arg))
            return True
        if script == HIGHLIGHT_SUBMIT_BANNER_JS:
            self.banner_highlighted = True
            return True
        return None


class FakeAutopilotClient:
    def __init__(
        self,
        *,
        resolve_responses: list[dict[str, Any]] | None = None,
        active_poll_sequence: list[dict[str, Any]] | None = None,
        lease_response: dict[str, Any] | None = None,
    ) -> None:
        self.resolve_responses = list(resolve_responses or [])
        self.active_poll_sequence = list(active_poll_sequence or [])
        self.lease_response = lease_response or {"hasJob": False}
        self.status_updates: list[dict[str, Any]] = []
        self.resolve_calls: list[list[dict[str, Any]]] = []
        self.closed = False

    async def close(self) -> None:
        self.closed = True

    async def get_active_session(self) -> dict[str, Any]:
        if len(self.active_poll_sequence) > 1:
            return self.active_poll_sequence.pop(0)
        return self.active_poll_sequence[0] if self.active_poll_sequence else {"hasActiveSession": False, "session": None}

    async def lease_next_job(self, session_id: str) -> dict[str, Any]:
        resp = self.lease_response
        self.lease_response = {"hasJob": False}
        return resp

    async def resolve_fields(
        self, session_id: str, job_id: str, fields: list[dict[str, Any]]
    ) -> dict[str, Any]:
        self.resolve_calls.append(fields)
        if len(self.resolve_responses) > 1:
            return self.resolve_responses.pop(0)
        return self.resolve_responses[0]

    async def update_item_status(
        self,
        session_id: str,
        job_id: str,
        status: str,
        status_message: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        self.status_updates.append(
            {"sessionId": session_id, "jobId": job_id, "status": status, "statusMessage": status_message}
        )
        return {"id": session_id}

    async def download_resume(self, download_path: str, dest_dir: Path, fallback_name: str = "resume.pdf") -> Path:
        out = dest_dir / fallback_name
        out.write_bytes(b"%PDF-1.7 test autopilot resume")
        return out


@pytest.mark.asyncio
async def test_skips_captcha_cleanly_without_filling_or_bypassing() -> None:
    page = FakePlaywrightPage(captcha_selector=CAPTCHA_SELECTORS[0])
    client = FakeAutopilotClient()
    lease = {
        "sessionId": "sess-1",
        "jobItem": {"jobId": "job-1", "applyUrl": "https://boards.greenhouse.io/acme/jobs/1"},
    }

    outcome = await process_single_job(client, page, lease, poll_interval_seconds=0.01)

    assert outcome == "SKIPPED_CAPTCHA_OR_AUTH"
    assert len(client.status_updates) == 1
    assert client.status_updates[0]["status"] == "SKIPPED_CAPTCHA_OR_AUTH"
    assert page.filled_calls == []
    assert page.banner_highlighted is False
    assert page.submit_clicked is False


@pytest.mark.asyncio
async def test_skips_login_wall_cleanly() -> None:
    page = FakePlaywrightPage(has_password_wall=True, file_selectors=[])
    client = FakeAutopilotClient()
    lease = {
        "sessionId": "sess-1",
        "jobItem": {"jobId": "job-2", "applyUrl": "https://company.wd3.myworkdayjobs.com/login"},
    }

    outcome = await process_single_job(client, page, lease, poll_interval_seconds=0.01)

    assert outcome == "SKIPPED_CAPTCHA_OR_AUTH"
    assert "Login wall" in (client.status_updates[0]["statusMessage"] or "")


@pytest.mark.asyncio
async def test_pauses_for_unknown_question_resumes_fills_uploads_pdf_and_highlights_submit() -> None:
    page = FakePlaywrightPage(
        dom_fields=[
            {"fieldKey": "email", "label": "Email", "inputType": "EMAIL", "required": True, "options": []},
            {"fieldKey": "notice_period", "label": "Notice Period", "inputType": "TEXT", "required": True, "options": []},
        ],
        file_selectors=["input[type='file']"],
    )
    client = FakeAutopilotClient(
        resolve_responses=[
            {
                "allFieldsResolved": False,
                "itemStatus": "NEEDS_USER_INPUT",
                "readyToFill": [
                    {"fieldKey": "email", "inputType": "EMAIL", "value": "dev@example.com"},
                ],
                "pendingQuestions": [
                    {"questionId": "notice_period", "fieldKey": "notice_period", "label": "Notice Period"}
                ],
            },
            {
                "allFieldsResolved": True,
                "itemStatus": "AUTOFILLING",
                "readyToFill": [
                    {"fieldKey": "email", "inputType": "EMAIL", "value": "dev@example.com"},
                    {"fieldKey": "notice_period", "inputType": "TEXT", "value": "Immediate"},
                ],
                "pendingQuestions": [],
            },
        ],
        active_poll_sequence=[
            # First poll during NEEDS_USER_INPUT wait -> user answered, item back to AUTOFILLING
            {"session": {"id": "sess-1", "status": "RUNNING", "activeQueue": [{"jobId": "job-3", "itemStatus": "AUTOFILLING"}]}},
            # Next poll during READY_FOR_USER_SUBMIT wait -> user clicked Submit & marked SUBMITTED
            {"session": {"id": "sess-1", "status": "RUNNING", "activeQueue": [{"jobId": "job-3", "itemStatus": "SUBMITTED"}]}},
        ],
    )
    lease = {
        "sessionId": "sess-1",
        "jobItem": {"jobId": "job-3", "applyUrl": "https://boards.greenhouse.io/stripe/jobs/3"},
        "resumeDownloadUrl": "/api/v1/apply/autopilot/sess-1/resume-file",
        "resumeFilename": "candidate_2027.pdf",
    }

    outcome = await process_single_job(client, page, lease, poll_interval_seconds=0.01)

    assert outcome == "SUBMITTED"
    assert len(client.resolve_calls) == 2
    assert any(c["fieldKey"] == "notice_period" and c["value"] == "Immediate" for c in page.filled_calls)
    assert len(page.uploaded_files) == 1
    assert page.uploaded_files[0].endswith("candidate_2027.pdf")
    assert page.banner_highlighted is True
    assert page.submit_clicked is False
    assert client.status_updates[-1]["status"] == "READY_FOR_USER_SUBMIT"


@pytest.mark.asyncio
async def test_run_autopilot_loop_launches_headful_chromium_without_stealth_flags() -> None:
    launched_kwargs: list[dict[str, Any]] = []
    fake_page = FakePlaywrightPage(
        dom_fields=[{"fieldKey": "email", "label": "Email", "inputType": "EMAIL", "required": True, "options": []}],
        file_selectors=[],
    )

    class FakeContext:
        async def new_page(self) -> FakePlaywrightPage:
            return fake_page

        async def close(self) -> None:
            pass

    class FakeBrowser:
        async def new_context(self) -> FakeContext:
            return FakeContext()

        async def close(self) -> None:
            pass

    class FakeChromium:
        async def launch(self, **kwargs: Any) -> FakeBrowser:
            launched_kwargs.append(kwargs)
            return FakeBrowser()

    class FakePlaywrightMgr:
        chromium = FakeChromium()

        async def __aenter__(self) -> "FakePlaywrightMgr":
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

    client = FakeAutopilotClient(
        resolve_responses=[
            {
                "allFieldsResolved": True,
                "itemStatus": "AUTOFILLING",
                "readyToFill": [{"fieldKey": "email", "inputType": "EMAIL", "value": "dev@example.com"}],
                "pendingQuestions": [],
            }
        ],
        active_poll_sequence=[
            {"session": {"id": "sess-9", "status": "RUNNING", "activeQueue": [{"jobId": "job-9", "itemStatus": "QUEUED"}]}},
            {"session": {"id": "sess-9", "status": "COMPLETED", "activeQueue": [{"jobId": "job-9", "itemStatus": "SUBMITTED"}]}},
        ],
        lease_response={
            "hasJob": True,
            "sessionId": "sess-9",
            "jobItem": {"jobId": "job-9", "applyUrl": "https://jobs.lever.co/acme/9"},
        },
    )

    processed = await run_autopilot_loop(
        api_url="http://localhost:8080",
        token="pilot-jwt",
        poll_interval_seconds=0.01,
        max_iterations=1,
        client_factory=lambda: client,
        playwright_launcher=lambda: FakePlaywrightMgr(),
    )

    assert processed == 1
    assert launched_kwargs == [{"headless": False}]
    assert client.closed is True


@pytest.mark.asyncio
async def test_run_autopilot_loop_ignores_driver_closed_error_on_teardown() -> None:
    fake_page = FakePlaywrightPage()

    class DisconnectingContext:
        async def new_page(self) -> FakePlaywrightPage:
            return fake_page

        async def close(self) -> None:
            raise Exception("BrowserContext.close: Connection closed while reading from the driver")

    class DisconnectingBrowser:
        async def new_context(self) -> DisconnectingContext:
            return DisconnectingContext()

        async def close(self) -> None:
            raise Exception("Browser.close: Connection closed while reading from the driver")

    class FakeChromium:
        async def launch(self, **kwargs: Any) -> DisconnectingBrowser:
            return DisconnectingBrowser()

    class FakePlaywrightMgr:
        chromium = FakeChromium()

        async def __aenter__(self) -> "FakePlaywrightMgr":
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

    client = FakeAutopilotClient(
        active_poll_sequence=[{"hasActiveSession": False, "session": None}]
    )

    processed = await run_autopilot_loop(
        api_url="http://localhost:8080",
        token="pilot-jwt",
        poll_interval_seconds=0.01,
        max_iterations=1,
        client_factory=lambda: client,
        playwright_launcher=lambda: FakePlaywrightMgr(),
    )

    assert processed == 0
    assert client.closed is True
