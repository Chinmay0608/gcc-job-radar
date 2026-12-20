"""Local headful Playwright Autopilot runner for HireLens Apply.

Polls an active HireLens Apply Autopilot session, opens each queued application URL in a
visible headful Chromium browser (headless=False, zero stealth/anti-bot evasion flags),
skips CAPTCHA or login walls cleanly, resolves DOM fields via HireLens (pausing cleanly
whenever the candidate needs to answer an unknown question in the HireLens Command Feed),
uploads the bound PDF resume, fills all mapped inputs, highlights the final Submit button
with a visible banner, and ALWAYS waits for the candidate to click Submit themselves.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import tempfile
from typing import Any, Callable, Optional
from urllib.parse import urljoin

import httpx

logger = logging.getLogger(__name__)

CAPTCHA_SELECTORS: tuple[str, ...] = (
    "iframe[src*='recaptcha']",
    "iframe[src*='hcaptcha']",
    "iframe[src*='turnstile']",
    "iframe[src*='challenges.cloudflare.com']",
    ".g-recaptcha",
    ".h-captcha",
    ".cf-turnstile",
    "[data-sitekey]",
    "#cf-challenge-running",
)

SUBMIT_BUTTON_SELECTORS: tuple[str, ...] = (
    "button[type='submit']",
    "input[type='submit']",
    "#submit_app",
    "button#submit_app",
    "button.template-btn-submit",
    "button:has-text('Submit Application')",
    "button:has-text('Submit')",
    "input[value*='Submit']",
)

EXTRACT_DOM_FIELDS_JS = """() => {
  const fields = [];
  const fileSelectors = [];
  const isVisible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 || rect.height > 0 || el.type === 'file';
  };
  const findLabel = (el) => {
    if (el.id) {
      const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (lbl && lbl.innerText.trim()) return lbl.innerText.trim();
    }
    const parentLabel = el.closest('label');
    if (parentLabel && parentLabel.innerText.trim()) return parentLabel.innerText.trim();
    if (el.getAttribute('aria-label')) return el.getAttribute('aria-label').trim();
    if (el.placeholder) return el.placeholder.trim();
    return el.name || el.id || '';
  };

  const elements = document.querySelectorAll('input, textarea, select');
  elements.forEach((el, idx) => {
    const tag = el.tagName.toLowerCase();
    const rawType = (el.getAttribute('type') || (tag === 'textarea' ? 'textarea' : tag === 'select' ? 'select' : 'text')).toLowerCase();
    if (['hidden', 'submit', 'button', 'reset', 'image', 'password'].includes(rawType)) return;
    if (rawType === 'file') {
      const sel = el.id ? `#${CSS.escape(el.id)}` : (el.name ? `input[type="file"][name="${CSS.escape(el.name)}"]` : 'input[type="file"]');
      fileSelectors.push(sel);
      return;
    }
    if (!isVisible(el)) return;
    const fieldKey = el.name || el.id || `field_${idx + 1}`;
    const options = tag === 'select'
      ? Array.from(el.options || []).map((o) => (o.text || o.value || '').trim()).filter(Boolean)
      : [];
    fields.push({
      fieldKey,
      name: el.name || '',
      id: el.id || '',
      label: findLabel(el),
      inputType: rawType.toUpperCase(),
      required: Boolean(el.required || el.getAttribute('aria-required') === 'true'),
      options,
    });
  });
  return { fields, fileSelectors };
}"""

FILL_FIELD_JS = """({ fieldKey, inputType, value }) => {
  const findEl = () => {
    if (!fieldKey) return null;
    return (
      document.querySelector(`[name="${CSS.escape(fieldKey)}"]`) ||
      document.getElementById(fieldKey)
    );
  };
  const el = findEl();
  if (!el) return false;
  const tag = el.tagName.toLowerCase();
  const type = (el.getAttribute('type') || inputType || '').toLowerCase();
  if (type === 'submit' || type === 'button' || type === 'file') return false;

  if (tag === 'select') {
    const lowerVal = String(value).trim().toLowerCase();
    for (const opt of Array.from(el.options || [])) {
      if (opt.value.trim().toLowerCase() === lowerVal || opt.text.trim().toLowerCase() === lowerVal) {
        el.value = opt.value;
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
        el.dispatchEvent(new Event('blur', { bubbles: true }));
        return true;
      }
    }
    return false;
  }

  if (type === 'checkbox') {
    const truthy = ['true', 'yes', '1', 'on'].includes(String(value).trim().toLowerCase());
    el.checked = truthy;
    el.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
  }

  if (type === 'radio') {
    const radios = document.querySelectorAll(`input[type="radio"][name="${CSS.escape(fieldKey)}"]`);
    const lowerVal = String(value).trim().toLowerCase();
    for (const r of Array.from(radios)) {
      const lbl = r.closest('label')?.innerText?.trim().toLowerCase() || '';
      if (r.value.trim().toLowerCase() === lowerVal || lbl === lowerVal) {
        r.checked = true;
        r.dispatchEvent(new Event('change', { bubbles: true }));
        return true;
      }
    }
    return false;
  }

  const proto = tag === 'textarea' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const nativeSetter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
  if (nativeSetter) {
    nativeSetter.call(el, String(value));
  } else {
    el.value = String(value);
  }
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  el.dispatchEvent(new Event('blur', { bubbles: true }));
  return true;
}"""

HIGHLIGHT_SUBMIT_BANNER_JS = """(selectors) => {
  const existing = document.getElementById('hirelens-autopilot-banner');
  if (existing) existing.remove();
  const banner = document.createElement('div');
  banner.id = 'hirelens-autopilot-banner';
  banner.textContent = 'HireLens Autopilot: All fields filled — review & click Submit';
  Object.assign(banner.style, {
    position: 'fixed',
    top: '12px',
    right: '12px',
    zIndex: '2147483647',
    background: '#065f46',
    color: '#ecfdf5',
    border: '2px solid #34d399',
    borderRadius: '12px',
    padding: '12px 16px',
    fontFamily: 'system-ui, sans-serif',
    fontSize: '13px',
    fontWeight: '600',
    boxShadow: '0 10px 25px rgba(0,0,0,0.35)',
  });
  document.body.appendChild(banner);

  for (const sel of selectors) {
    try {
      const btn = document.querySelector(sel);
      if (btn) {
        btn.style.outline = '4px solid #10b981';
        btn.style.outlineOffset = '3px';
        btn.scrollIntoView({ behavior: 'smooth', block: 'center' });
        return true;
      }
    } catch (_) {
      // ignore unsupported pseudo-selector
    }
  }
  return false;
}"""


class HireLensAutopilotClient:
    """Authenticated HTTP client for coordinating with HireLens Apply Autopilot endpoints."""

    def __init__(
        self,
        api_url: str,
        token: str,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.api_url = api_url.rstrip("/")
        self.token = token.strip()
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(timeout=30.0)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    async def close(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    async def get_active_session(self) -> dict[str, Any]:
        resp = await self._http.get(
            f"{self.api_url}/api/v1/apply/autopilot/active",
            headers=self._headers(),
        )
        resp.raise_for_status()
        return resp.json()

    async def lease_next_job(self, session_id: str) -> dict[str, Any]:
        resp = await self._http.post(
            f"{self.api_url}/api/v1/apply/autopilot/{session_id}/next-job",
            headers=self._headers(),
        )
        resp.raise_for_status()
        return resp.json()

    async def resolve_fields(
        self, session_id: str, job_id: str, fields: list[dict[str, Any]]
    ) -> dict[str, Any]:
        resp = await self._http.post(
            f"{self.api_url}/api/v1/apply/autopilot/{session_id}/items/{job_id}/resolve-fields",
            headers=self._headers(),
            json={"fields": fields},
        )
        resp.raise_for_status()
        return resp.json()

    async def update_item_status(
        self,
        session_id: str,
        job_id: str,
        status: str,
        status_message: Optional[str] = None,
        confirmation_url: Optional[str] = None,
        confirmation_code: Optional[str] = None,
        confirmation_text_snippet: Optional[str] = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"status": status}
        if status_message:
            payload["statusMessage"] = status_message
        if confirmation_url:
            payload["confirmationUrl"] = confirmation_url
        if confirmation_code:
            payload["confirmationCode"] = confirmation_code
        if confirmation_text_snippet:
            payload["confirmationTextSnippet"] = confirmation_text_snippet
        resp = await self._http.post(
            f"{self.api_url}/api/v1/apply/autopilot/{session_id}/items/{job_id}/status",
            headers=self._headers(),
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()

    async def download_resume(self, download_path: str, dest_dir: Path, fallback_name: str = "resume.pdf") -> Path:
        url = urljoin(f"{self.api_url}/", download_path.lstrip("/"))
        resp = await self._http.get(
            url,
            headers={"Authorization": f"Bearer {self.token}", "Accept": "*/*"},
        )
        resp.raise_for_status()
        safe_name = Path(fallback_name).name or "resume.pdf"
        out_path = dest_dir / safe_name
        out_path.write_bytes(resp.content)
        return out_path


async def detect_captcha_or_login_wall(page: Any) -> Optional[str]:
    """Detect CAPTCHA widgets or login walls without attempting any bypass."""
    for sel in CAPTCHA_SELECTORS:
        try:
            count = await page.locator(sel).count()
            if count > 0:
                return f"CAPTCHA or bot challenge detected ({sel})"
        except Exception:
            continue

    try:
        has_password = await page.locator("input[type='password']").count()
        has_file = await page.locator("input[type='file']").count()
        if has_password > 0 and has_file == 0:
            return "Login wall detected (password input present without application form)"
    except Exception:
        pass
    return None


async def extract_form_fields(page: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Extract visible application inputs and file upload selectors from the active page."""
    result = await page.evaluate(EXTRACT_DOM_FIELDS_JS)
    if not isinstance(result, dict):
        return [], []
    fields = result.get("fields") or []
    file_selectors = result.get("fileSelectors") or []
    return list(fields), list(file_selectors)


async def fill_resolved_fields(page: Any, ready_to_fill: list[dict[str, Any]]) -> int:
    """Fill each resolved field using React/ATS-compatible DOM events. Never clicks Submit."""
    filled = 0
    for item in ready_to_fill:
        field_key = item.get("fieldKey")
        value = item.get("value")
        input_type = item.get("inputType", "TEXT")
        if not field_key or value is None:
            continue
        ok = await page.evaluate(
            FILL_FIELD_JS,
            {"fieldKey": field_key, "inputType": input_type, "value": str(value)},
        )
        if ok:
            filled += 1
    return filled


async def highlight_submit_button(page: Any) -> bool:
    """Render visible review banner and outline Submit button without clicking it."""
    css_safe = [s for s in SUBMIT_BUTTON_SELECTORS if ":has-text(" not in s]
    return bool(await page.evaluate(HIGHLIGHT_SUBMIT_BANNER_JS, css_safe))


async def wait_until_item_resolved_or_skipped(
    client: HireLensAutopilotClient,
    session_id: str,
    job_id: str,
    poll_interval_seconds: float = 2.0,
    max_wait_seconds: float = 600.0,
) -> str:
    """Poll HireLens while waiting for the candidate to answer unknown questions in the UI."""
    elapsed = 0.0
    while elapsed < max_wait_seconds:
        active = await client.get_active_session()
        session = active.get("session") or {}
        if session.get("id") != session_id:
            return "STOPPED"
        if session.get("status") in ("STOPPED", "COMPLETED"):
            return str(session.get("status"))
        for item in session.get("activeQueue") or []:
            if item.get("jobId") == job_id:
                status = str(item.get("itemStatus", ""))
                if status != "NEEDS_USER_INPUT":
                    return status
        await asyncio.sleep(poll_interval_seconds)
        elapsed += poll_interval_seconds
    return "TIMEOUT"


async def wait_for_user_submit_or_skip(
    client: HireLensAutopilotClient,
    session_id: str,
    job_id: str,
    poll_interval_seconds: float = 2.0,
    max_wait_seconds: float = 900.0,
) -> str:
    """Wait while the filled browser tab is open for the candidate to review & click Submit."""
    elapsed = 0.0
    while elapsed < max_wait_seconds:
        active = await client.get_active_session()
        session = active.get("session") or {}
        if session.get("id") != session_id or session.get("status") in ("STOPPED", "COMPLETED"):
            return "STOPPED"
        for item in session.get("activeQueue") or []:
            if item.get("jobId") == job_id:
                status = str(item.get("itemStatus", ""))
                if status != "READY_FOR_USER_SUBMIT":
                    return status
        await asyncio.sleep(poll_interval_seconds)
        elapsed += poll_interval_seconds
    return "TIMEOUT"


async def _safe_close(resource: Any) -> None:
    """Close Playwright/HTTP resources without failing if the driver already exited (e.g. Ctrl+C on Windows)."""
    if resource is None:
        return
    try:
        await resource.close()
    except Exception:
        pass


def _is_driver_disconnect_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return (
        "connection closed while reading from the driver" in msg
        or "target page, context or browser has been closed" in msg
        or "browser has been closed" in msg
    )


async def _bring_page_to_front(page: Any) -> None:
    """Ask Chromium to surface the headful Autopilot window to the foreground."""
    bring_fn = getattr(page, "bring_to_front", None)
    if callable(bring_fn):
        try:
            await bring_fn()
        except Exception:
            pass


async def _show_standby_page(page: Any, api_url: str) -> None:
    """Render an unmistakable standby screen so the headful Chromium window is easy to spot."""
    set_content_fn = getattr(page, "set_content", None)
    if not callable(set_content_fn):
        return
    html = f"""<!doctype html>
<html>
<head><title>HireLens Apply Autopilot — Live Browser</title></head>
<body style="margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:#0b1020;color:#e5e7eb;font-family:system-ui,-apple-system,sans-serif;">
  <div style="max-width:560px;padding:32px;border-radius:16px;border:1px solid #334155;background:#111827;">
    <div style="font-size:12px;letter-spacing:0.12em;text-transform:uppercase;color:#34d399;font-weight:700;">
      HireLens Apply Autopilot
    </div>
    <h1 style="margin:10px 0 8px;font-size:22px;">Live Autofill Browser Ready</h1>
    <p style="margin:0;color:#94a3b8;line-height:1.5;font-size:14px;">
      Connected to <code>{api_url}</code>. Employer application forms will open and autofill right here.
      Autopilot will always stop before the final Submit button so you can review and click Submit yourself.
    </p>
  </div>
</body>
</html>"""
    try:
        await set_content_fn(html)
    except Exception:
        pass


async def process_single_job(
    client: HireLensAutopilotClient,
    page: Any,
    lease: dict[str, Any],
    *,
    poll_interval_seconds: float = 2.0,
) -> str:
    """Execute headful browser autofill for one leased job item, pausing on Q&A and before Submit."""
    session_id = str(lease["sessionId"])
    job_item = lease["jobItem"]
    job_id = str(job_item["jobId"])
    company = str(job_item.get("company") or "Employer")
    title = str(job_item.get("title") or "Role")
    apply_url = str(job_item.get("applyUrl") or "").strip()

    if not apply_url:
        await client.update_item_status(
            session_id, job_id, "FAILED", status_message="Job posting is missing canonical apply URL."
        )
        return "FAILED"

    print(f"[Autopilot] Opening {company} — {title}", flush=True)
    await _bring_page_to_front(page)
    try:
        await page.goto(apply_url, wait_until="domcontentloaded", timeout=30_000)
    except Exception as exc:
        if _is_driver_disconnect_error(exc):
            raise
        await client.update_item_status(
            session_id, job_id, "FAILED", status_message=f"Could not open application page ({type(exc).__name__})."
        )
        return "FAILED"

    block_reason = await detect_captcha_or_login_wall(page)
    if block_reason:
        print(f"[Autopilot] Skipped {company}: {block_reason}", flush=True)
        await client.update_item_status(
            session_id, job_id, "SKIPPED_CAPTCHA_OR_AUTH", status_message=block_reason
        )
        return "SKIPPED_CAPTCHA_OR_AUTH"

    fields, file_selectors = await extract_form_fields(page)
    resolution = await client.resolve_fields(session_id, job_id, fields)

    # Fill already-known fields immediately while waiting if any unknown questions remain
    ready_to_fill = resolution.get("readyToFill") or []
    filled_count = await fill_resolved_fields(page, ready_to_fill)

    if not resolution.get("allFieldsResolved", False):
        print(
            f"[Autopilot] Waiting for your reply in HireLens Live Pilot Feed ({company})...",
            flush=True,
        )
        next_state = await wait_until_item_resolved_or_skipped(
            client, session_id, job_id, poll_interval_seconds=poll_interval_seconds
        )
        if next_state != "AUTOFILLING":
            return next_state
        # Re-resolve now that candidate answers are saved to memory
        resolution = await client.resolve_fields(session_id, job_id, fields)
        ready_to_fill = resolution.get("readyToFill") or []
        filled_count = await fill_resolved_fields(page, ready_to_fill)

    # Attach bound PDF resume to detected <input type="file">
    resume_url = lease.get("resumeDownloadUrl")
    resume_filename = lease.get("resumeFilename") or "resume.pdf"
    resume_uploaded = False
    if resume_url and file_selectors:
        with tempfile.TemporaryDirectory(prefix="hirelens_autopilot_") as tmpdir:
            pdf_path = await client.download_resume(resume_url, Path(tmpdir), fallback_name=resume_filename)
            for sel in file_selectors[:1]:
                try:
                    await page.locator(sel).first.set_input_files(str(pdf_path))
                    resume_uploaded = True
                    break
                except Exception:
                    continue

    # Highlight Submit button with visible banner (NEVER click Submit!)
    await highlight_submit_button(page)
    await _bring_page_to_front(page)

    msg = (
        f"Filled {filled_count} field(s)"
        + (f" + attached {resume_filename}" if resume_uploaded else "")
        + " — review in browser and click Submit."
    )
    print(f"[Autopilot] Ready in Chromium ({company}): {msg}", flush=True)
    await client.update_item_status(session_id, job_id, "READY_FOR_USER_SUBMIT", status_message=msg)

    return await wait_for_user_submit_or_skip(
        client, session_id, job_id, poll_interval_seconds=poll_interval_seconds
    )


async def run_autopilot_loop(
    *,
    api_url: str,
    token: str,
    poll_interval_seconds: float = 3.0,
    max_iterations: Optional[int] = None,
    client_factory: Optional[Callable[[], HireLensAutopilotClient]] = None,
    playwright_launcher: Optional[Callable[[], Any]] = None,
) -> int:
    """Main headful Chromium Autopilot loop polling HireLens for active sessions."""
    client = client_factory() if client_factory else HireLensAutopilotClient(api_url=api_url, token=token)
    processed_jobs = 0

    try:
        if playwright_launcher is not None:
            context_mgr = playwright_launcher()
        else:
            from playwright.async_api import async_playwright
            context_mgr = async_playwright()

        try:
            async with context_mgr as p:
                # Strictly headful Chromium with zero stealth/anti-bot evasion flags
                browser = await p.chromium.launch(headless=False)
                context = await browser.new_context()
                page = await context.new_page()
                await _show_standby_page(page, api_url)
                await _bring_page_to_front(page)
                print(
                    "[Autopilot] Headful Chromium window is open — look for 'Chrome for Testing' / "
                    "'HireLens Apply Autopilot' in your taskbar or Alt+Tab.",
                    flush=True,
                )

                try:
                    iterations = 0
                    while max_iterations is None or iterations < max_iterations:
                        iterations += 1
                        is_closed_fn = getattr(page, "is_closed", None)
                        if callable(is_closed_fn) and is_closed_fn():
                            print("[Autopilot] Browser window closed — stopping runner.", flush=True)
                            break

                        try:
                            active_resp = await client.get_active_session()
                        except httpx.HTTPStatusError as exc:
                            status_code = exc.response.status_code if exc.response is not None else 0
                            if status_code in (401, 403):
                                print(
                                    "[Autopilot] Authentication failed (HTTP "
                                    f"{status_code}). Generate a fresh token in HireLens -> Profile & Memory and restart.",
                                    flush=True,
                                )
                                break
                            logger.warning("Autopilot poll HTTP error status=%s", status_code)
                            await asyncio.sleep(poll_interval_seconds)
                            continue
                        except httpx.RequestError as exc:
                            logger.warning("Autopilot poll connection error: %s", type(exc).__name__)
                            await asyncio.sleep(poll_interval_seconds)
                            continue

                        session = active_resp.get("session")
                        if not session or session.get("status") != "RUNNING":
                            await asyncio.sleep(poll_interval_seconds)
                            continue

                        session_id = str(session["id"])
                        try:
                            lease = await client.lease_next_job(session_id)
                        except httpx.HTTPStatusError as exc:
                            status_code = exc.response.status_code if exc.response is not None else 0
                            if status_code in (401, 403):
                                print(
                                    "[Autopilot] Authentication failed (HTTP "
                                    f"{status_code}). Generate a fresh token in HireLens -> Profile & Memory and restart.",
                                    flush=True,
                                )
                                break
                            logger.warning("Autopilot lease HTTP error status=%s", status_code)
                            await asyncio.sleep(poll_interval_seconds)
                            continue
                        except httpx.RequestError as exc:
                            logger.warning("Autopilot lease connection error: %s", type(exc).__name__)
                            await asyncio.sleep(poll_interval_seconds)
                            continue

                        if not lease.get("hasJob"):
                            await asyncio.sleep(poll_interval_seconds)
                            continue

                        try:
                            outcome = await process_single_job(
                                client, page, lease, poll_interval_seconds=poll_interval_seconds
                            )
                        except Exception as exc:
                            if _is_driver_disconnect_error(exc):
                                print("[Autopilot] Browser window closed — stopping runner.", flush=True)
                                break
                            raise

                        processed_jobs += 1
                        logger.info("Autopilot finished job with outcome=%s", outcome)
                except (asyncio.CancelledError, KeyboardInterrupt):
                    print("\n[Autopilot] Stopping headful browser runner...", flush=True)
                finally:
                    await _safe_close(context)
                    await _safe_close(browser)
        except Exception as exc:
            if _is_driver_disconnect_error(exc):
                print("\n[Autopilot] Headful browser runner stopped cleanly.", flush=True)
            else:
                raise
    finally:
        await _safe_close(client)

    return processed_jobs
