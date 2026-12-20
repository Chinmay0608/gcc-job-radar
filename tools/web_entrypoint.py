#!/usr/bin/env python3
"""Dual-Mode Web Entrypoint for Render Free Tier Web Service deployment.

Runs:
1. Lightweight HTTP server on a daemon background thread binding to 0.0.0.0:$PORT
   with GET / and GET /health endpoints returning HTTP 200 health check JSON.
2. Long-polling Telegram bot listener on the main asyncio event loop.
3. Graceful signal handling for SIGTERM and SIGINT.
"""

import asyncio
import gc
import hashlib
import hmac
import http.server
import json
import logging
import os
from pathlib import Path
import signal
import sys
import threading
from typing import Any, Awaitable, Callable, Optional

import httpx

# Ensure project root is in sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
os.chdir(PROJECT_ROOT)

# Load environment variables (.env) from project root
from dotenv import load_dotenv
load_dotenv(PROJECT_ROOT / ".env")

# Ensure standard streams use utf-8 encoding on headless/Windows loggers
for _stream_name in ("stdout", "stderr"):
    _stream = getattr(sys, _stream_name, None)
    if _stream is not None and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

from gcc_job_radar.bot_listener import (
    dispatch_single_update,
    run_bot_listener,
    sync_telegram_bot_commands,
)
from gcc_job_radar.db import purge_invalid_jobs
from gcc_job_radar.display import console

logger = logging.getLogger("web_entrypoint")


def get_memory_usage_mb() -> float:
    """Get current process Resident Set Size (RSS) in megabytes."""
    # 1. Linux container /proc/self/status (Render runtime)
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    return round(float(parts[1]) / 1024.0, 2)
    except Exception:
        pass

    # 2. Unix / macOS resource module
    try:
        import resource
        rusage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform == "darwin":
            return round(rusage / (1024.0 * 1024.0), 2)
        return round(rusage / 1024.0, 2)
    except Exception:
        pass

    # 3. Tracemalloc fallback
    try:
        import tracemalloc
        if tracemalloc.is_tracing():
            cur, _ = tracemalloc.get_traced_memory()
            return round(cur / (1024.0 * 1024.0), 2)
    except Exception:
        pass

    return 0.0


class HealthCheckHandler(http.server.BaseHTTPRequestHandler):
    """HTTP Request Handler serving health checks for Render keep-alive monitors."""
    timeout = 5.0  # Socket timeout in seconds to prevent stalled connections

    def _send_response_payload(self, status: int, data: dict, write_body: bool = True) -> None:
        payload = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        if write_body:
            self.wfile.write(payload)

    def do_GET(self) -> None:
        clean_path = self.path.split("?")[0].rstrip("/")
        if clean_path in ("", "/health"):
            mode = "webhook" if getattr(self.server, "dispatch_fn", None) is not None else "polling"
            payload = {
                "status": "healthy",
                "service": "gcc-job-radar",
                "mode": mode,
                "memory_rss_mb": get_memory_usage_mb(),
            }
            self._send_response_payload(200, payload)
        else:
            self._send_response_payload(404, {"error": "not found"})

    def do_HEAD(self) -> None:
        clean_path = self.path.split("?")[0].rstrip("/")
        if clean_path in ("", "/health"):
            self._send_response_payload(200, {"status": "healthy", "service": "gcc-job-radar"}, write_body=False)
        else:
            self._send_response_payload(404, {"error": "not found"}, write_body=False)

    MAX_REQUEST_BYTES = 1_048_576  # 1 MiB cap against DoS/OOM

    def _read_bounded_body(self) -> tuple[Optional[bytes], Optional[tuple[int, str]]]:
        """Safely read request body up to MAX_REQUEST_BYTES."""
        raw_len = self.headers.get("Content-Length", "0")
        try:
            content_length = int(raw_len)
        except (TypeError, ValueError):
            return None, (400, "invalid Content-Length header")
        if content_length < 0:
            return None, (400, "negative Content-Length header")
        if content_length > self.MAX_REQUEST_BYTES:
            return None, (413, "request payload too large")
        if content_length == 0:
            return b"", None
        return self.rfile.read(content_length), None

    def _get_notify_secret(self) -> str:
        """Return configured secret required for /send and /notify endpoints."""
        return (
            os.getenv("NOTIFY_API_SECRET", "").strip()
            or os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
            or (getattr(self.server, "webhook_secret", "") or "").strip()
        )

    def _is_notify_authorized(self, expected_secret: str) -> bool:
        """Verify Authorization: Bearer <secret> or X-Notify-Secret header."""
        if not expected_secret:
            return False
        auth_header = (self.headers.get("Authorization") or "").strip()
        bearer_token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
        header_secret = (self.headers.get("X-Notify-Secret") or "").strip()
        candidate = bearer_token or header_secret
        return bool(candidate) and hmac.compare_digest(candidate, expected_secret)

    def do_POST(self) -> None:
        clean_path = self.path.split("?")[0].rstrip("/")
        if clean_path == "/webhook":
            expected_secret = (getattr(self.server, "webhook_secret", "") or "").strip()
            if not expected_secret:
                self._send_response_payload(503, {"error": "webhook secret not configured"})
                return
            got_secret = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if not hmac.compare_digest(got_secret, expected_secret):
                self._send_response_payload(403, {"error": "invalid webhook secret"})
                return

            body_bytes, err = self._read_bounded_body()
            if err is not None:
                self._send_response_payload(err[0], {"error": err[1]})
                return
            raw_body = body_bytes.decode("utf-8", errors="replace") if body_bytes else "{}"
            try:
                update = json.loads(raw_body)
                if not isinstance(update, dict):
                    raise ValueError("Update payload must be a JSON object")
            except Exception:
                self._send_response_payload(400, {"error": "invalid json payload"})
                return

            loop = getattr(self.server, "loop", None)
            dispatch_fn = getattr(self.server, "dispatch_fn", None)
            if loop is not None and dispatch_fn is not None and not loop.is_closed():
                asyncio.run_coroutine_threadsafe(dispatch_fn(update), loop)
                self._send_response_payload(200, {"ok": True})
            else:
                self._send_response_payload(503, {"error": "bot dispatcher not ready"})
            return

        if clean_path in ("/send", "/notify"):
            expected_secret = self._get_notify_secret()
            if not expected_secret:
                self._send_response_payload(
                    403,
                    {"error": "Notification relay disabled: configure NOTIFY_API_SECRET or TELEGRAM_WEBHOOK_SECRET"},
                )
                return
            if not self._is_notify_authorized(expected_secret):
                self._send_response_payload(403, {"error": "unauthorized"})
                return

            body_bytes, err = self._read_bounded_body()
            if err is not None:
                self._send_response_payload(err[0], {"error": err[1]})
                return
            raw_body = body_bytes.decode("utf-8", errors="replace") if body_bytes else "{}"
            try:
                data = json.loads(raw_body)
                if not isinstance(data, dict):
                    raise ValueError("Payload must be a JSON object")
            except Exception:
                self._send_response_payload(400, {"error": "invalid json payload"})
                return

            text = data.get("text", "")
            configured_chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
            req_chat_id = str(data.get("chat_id") or "").strip()
            if req_chat_id and configured_chat_id and req_chat_id != configured_chat_id:
                self._send_response_payload(403, {"error": "chat_id not permitted"})
                return
            chat_id = configured_chat_id or req_chat_id
            bot_token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
            if not text or not isinstance(text, str) or not bot_token or not chat_id:
                self._send_response_payload(400, {"error": "Missing text or bot credentials"})
                return

            try:
                import urllib.request
                tg_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
                payload = {
                    "chat_id": chat_id,
                    "text": text,
                    "parse_mode": data.get("parse_mode", "HTML"),
                    "disable_web_page_preview": data.get("disable_web_page_preview", True),
                }
                req = urllib.request.Request(
                    tg_url,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=10.0) as resp:
                    resp_data = json.loads(resp.read().decode("utf-8"))
                    self._send_response_payload(200, {"ok": True, "result": resp_data.get("result")})
            except Exception as exc:
                logger.error("Failed relaying Telegram notification: %s", exc)
                self._send_response_payload(502, {"error": "failed to deliver notification"})
        else:
            self._send_response_payload(404, {"error": "not found"})

    def log_message(self, format: str, *args: object) -> None:
        """Suppress default stderr HTTP request logging to keep console logs clean."""
        return


class ThreadingHealthCheckServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    timeout = 10.0

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass: type[http.server.BaseHTTPRequestHandler],
        loop: Optional[asyncio.AbstractEventLoop] = None,
        webhook_secret: str = "",
        dispatch_fn: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None,
    ) -> None:
        self.loop = loop
        self.webhook_secret = webhook_secret
        self.dispatch_fn = dispatch_fn
        super().__init__(server_address, RequestHandlerClass)


def get_webhook_config(bot_token: str) -> Optional[tuple[str, str]]:
    """Return (webhook_url, secret_token) when running on Render or with TELEGRAM_WEBHOOK_URL."""
    use_wh = os.getenv("TELEGRAM_USE_WEBHOOK", "true").strip().lower() not in ("0", "false", "no")
    base_url = (os.getenv("TELEGRAM_WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip()
    if not (use_wh and base_url and bot_token):
        return None
    webhook_url = f"{base_url.rstrip('/')}/webhook"
    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
    if not secret:
        secret = hashlib.sha256(bot_token.encode("utf-8")).hexdigest()[:32]
    return webhook_url, secret


def start_http_server(
    host: str = "0.0.0.0",
    port: int = 10000,
    loop: Optional[asyncio.AbstractEventLoop] = None,
    webhook_secret: str = "",
    dispatch_fn: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None,
) -> ThreadingHealthCheckServer:
    """Start the multi-threaded HTTP server on a daemon background thread."""
    server = ThreadingHealthCheckServer(
        (host, port),
        HealthCheckHandler,
        loop=loop,
        webhook_secret=webhook_secret,
        dispatch_fn=dispatch_fn,
    )
    server_thread = threading.Thread(
        target=server.serve_forever,
        name="render-health-server",
        daemon=True,
    )
    server_thread.start()
    logger.info("HTTP Health Check server listening on http://%s:%d (GET / and GET /health)", host, port)
    try:
        console.print(f"[bold green]✔ HTTP Health Check Server running at http://{host}:{port}/health[/bold green]")
    except Exception:
        pass
    return server


async def memory_watchdog(interval_seconds: int = 300) -> None:
    """Periodic memory maintenance and logging to keep RAM footprint low."""
    while True:
        try:
            await asyncio.sleep(interval_seconds)
            rss_mb = get_memory_usage_mb()
            collected = gc.collect()
            new_rss = get_memory_usage_mb()
            if rss_mb > 250:
                logger.warning(
                    "Memory watchdog: High RAM usage detected (%.2f MB). GC collected %d objects -> %.2f MB",
                    rss_mb,
                    collected,
                    new_rss,
                )
            else:
                logger.debug("Memory watchdog: RAM usage %.2f MB (GC reclaimed %d objects)", new_rss, collected)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.debug("Memory watchdog error: %s", exc)


async def _register_telegram_webhook(
    client: httpx.AsyncClient,
    bot_token: str,
    webhook_url: str,
    secret_token: str,
) -> bool:
    """Register Telegram webhook URL so sleeping free-tier instances wake on incoming messages."""
    url = f"https://api.telegram.org/bot{bot_token}/setWebhook"
    payload = {
        "url": webhook_url,
        "secret_token": secret_token,
        "allowed_updates": ["message", "edited_message", "callback_query"],
        "drop_pending_updates": False,
    }
    for attempt in range(1, 4):
        try:
            resp = await client.post(url, json=payload, timeout=15.0)
            data = resp.json() if resp.status_code == 200 else {}
            if resp.status_code == 200 and data.get("ok"):
                logger.info("Telegram webhook registered at %s", webhook_url)
                return True
            logger.warning("setWebhook attempt %d returned %s: %s", attempt, resp.status_code, resp.text)
        except Exception as exc:
            logger.warning("setWebhook attempt %d failed: %s", attempt, exc)
        await asyncio.sleep(2 * attempt)
    return False


async def run_services() -> None:
    """Run HTTP health server and Telegram bot (webhook on Render, long-polling locally)."""
    port = int(os.getenv("PORT", "10000"))
    loop = asyncio.get_running_loop()
    bot_token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    allowed_chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    webhook_cfg = get_webhook_config(bot_token)

    stop_event = asyncio.Event()

    def _on_signal() -> None:
        logger.info("Shutdown signal received, initiating graceful termination...")
        loop.call_soon_threadsafe(stop_event.set)

    # Register OS signal handlers
    for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                loop.add_signal_handler(sig, _on_signal)
            except (NotImplementedError, RuntimeError):
                # Fallback for Windows or non-main threads
                try:
                    signal.signal(sig, lambda s, f: _on_signal())
                except Exception:
                    pass

    watchdog_task = asyncio.create_task(memory_watchdog())

    if webhook_cfg and allowed_chat_id:
        webhook_url, secret_token = webhook_cfg
        active_tasks: set[asyncio.Task[Any]] = set()
        http_client = httpx.AsyncClient(timeout=45.0)

        async def _dispatch_from_webhook(update: dict[str, Any]) -> None:
            task = asyncio.create_task(
                dispatch_single_update(
                    update=update,
                    bot_token=bot_token,
                    allowed_chat_id=allowed_chat_id,
                    client=http_client,
                )
            )
            active_tasks.add(task)
            task.add_done_callback(active_tasks.discard)

        server = start_http_server(
            host="0.0.0.0",
            port=port,
            loop=loop,
            webhook_secret=secret_token,
            dispatch_fn=_dispatch_from_webhook,
        )

        try:
            await sync_telegram_bot_commands(bot_token, http_client)
            from gcc_job_radar.turso_sync import is_turso_configured, sync_turso

            if is_turso_configured():
                try:
                    sync_turso(None, direction="pull")
                    logger.info("Synced state from Turso cloud database on startup.")
                except Exception as exc:
                    logger.warning("Failed to sync with Turso on startup: %s", exc)
            try:
                purge_invalid_jobs(None)
            except Exception as err:
                logger.debug("Startup purge error: %s", err)

            await _register_telegram_webhook(http_client, bot_token, webhook_url, secret_token)
            await stop_event.wait()
        finally:
            if active_tasks:
                logger.info("Awaiting %d in-flight webhook task(s) during shutdown...", len(active_tasks))
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*list(active_tasks), return_exceptions=True),
                        timeout=20.0,
                    )
                except (asyncio.TimeoutError, Exception):
                    pass
            await http_client.aclose()
            watchdog_task.cancel()
            try:
                await watchdog_task
            except asyncio.CancelledError:
                pass
            logger.info("Shutting down HTTP server...")
            server.shutdown()
            server.server_close()
            logger.info("Services stopped cleanly.")
        return

    server = start_http_server(host="0.0.0.0", port=port)
    bot_task = asyncio.create_task(run_bot_listener())
    stop_waiter = asyncio.create_task(stop_event.wait())

    try:
        done, pending = await asyncio.wait(
            [bot_task, stop_waiter],
            return_when=asyncio.FIRST_COMPLETED,
        )

        if stop_waiter in done:
            logger.info("Termination requested. Cancelling bot listener...")
            bot_task.cancel()
            try:
                await bot_task
            except asyncio.CancelledError:
                pass
        elif bot_task in done:
            exc = bot_task.exception()
            if exc:
                logger.error("Bot listener exited with error: %s", exc)
                raise exc
            logger.info("Bot listener finished cleanly.")

    finally:
        watchdog_task.cancel()
        try:
            await watchdog_task
        except asyncio.CancelledError:
            pass
        logger.info("Shutting down HTTP server...")
        server.shutdown()
        server.server_close()
        logger.info("Services stopped cleanly.")


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logger.info("Starting GCC Job Radar Dual-Mode Web Entrypoint...")
    try:
        asyncio.run(run_services())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Application stopped.")
    except Exception as exc:
        logger.exception("Fatal exception in main entrypoint: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
