"""Tests for Render free tier web service entrypoint (tools/web_entrypoint.py)."""

import asyncio
import json
import socket
import threading
import time
import urllib.request
import pytest
from tools.web_entrypoint import get_webhook_config, start_http_server


def get_free_port() -> int:
    """Find a free local ephemeral port for testing."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def test_server():
    """Start test HTTP server on an available localhost port and cleanly shut it down."""
    port = get_free_port()
    server = start_http_server(host="127.0.0.1", port=port)
    yield f"http://127.0.0.1:{port}"
    server.shutdown()
    server.server_close()


def test_health_check_root(test_server):
    """Verify GET / returns HTTP 200 with expected health payload."""
    url = f"{test_server}/"
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=3.0) as resp:
        assert resp.status == 200
        assert "application/json" in resp.headers.get("Content-Type", "")
        body = json.loads(resp.read().decode("utf-8"))
        assert body["status"] == "healthy"
        assert body["service"] == "gcc-job-radar"
        assert "memory_rss_mb" in body
        assert isinstance(body["memory_rss_mb"], (int, float))


def test_health_check_endpoint(test_server):
    """Verify GET /health returns HTTP 200 with expected health payload."""
    url = f"{test_server}/health"
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=3.0) as resp:
        assert resp.status == 200
        assert "application/json" in resp.headers.get("Content-Type", "")
        body = json.loads(resp.read().decode("utf-8"))
        assert body["status"] == "healthy"
        assert body["service"] == "gcc-job-radar"
        assert "memory_rss_mb" in body
        assert isinstance(body["memory_rss_mb"], (int, float))


def test_not_found_endpoint(test_server):
    """Verify GET /nonexistent returns HTTP 404."""
    url = f"{test_server}/nonexistent"
    req = urllib.request.Request(url)
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        urllib.request.urlopen(req, timeout=3.0)


def test_post_send_requires_auth_and_validates_payload(test_server, monkeypatch):
    """Verify POST /send rejects unauthenticated callers (403) and returns 400 for missing text when authorized."""
    url = f"{test_server}/send"
    data = json.dumps({}).encode("utf-8")

    # 1. Unauthenticated / unconfigured secret -> 403
    req_unauth = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        urllib.request.urlopen(req_unauth, timeout=3.0)
    assert exc_info.value.code == 403

    # 2. Authorized caller with missing text -> 400
    monkeypatch.setenv("NOTIFY_API_SECRET", "test-notify-secret")
    req_auth = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer test-notify-secret",
        },
    )
    with pytest.raises(urllib.error.HTTPError) as exc_info_auth:
        urllib.request.urlopen(req_auth, timeout=3.0)
    assert exc_info_auth.value.code == 400


def test_get_webhook_config_render(monkeypatch):
    """Verify webhook URL and deterministic secret derivation from RENDER_EXTERNAL_URL."""
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://gcc-job-radar.onrender.com/")
    monkeypatch.delenv("TELEGRAM_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("TELEGRAM_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("TELEGRAM_USE_WEBHOOK", raising=False)

    cfg = get_webhook_config("123:abc")
    assert cfg is not None
    url, secret = cfg
    assert url == "https://gcc-job-radar.onrender.com/webhook"
    assert len(secret) == 32

    monkeypatch.setenv("TELEGRAM_USE_WEBHOOK", "false")
    assert get_webhook_config("123:abc") is None


def test_webhook_dispatch_and_auth():
    """Verify POST /webhook checks secret token, validates JSON, and dispatches updates."""
    received = []
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()

    async def fake_dispatch(update):
        received.append(update)

    port = get_free_port()
    server = start_http_server(
        host="127.0.0.1",
        port=port,
        loop=loop,
        webhook_secret="top-secret",
        dispatch_fn=fake_dispatch,
    )
    try:
        base = f"http://127.0.0.1:{port}"

        # Missing/wrong secret -> 403
        req_bad_secret = urllib.request.Request(
            f"{base}/webhook",
            data=b'{"update_id": 1}',
            headers={"Content-Type": "application/json", "X-Telegram-Bot-Api-Secret-Token": "wrong"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req_bad_secret, timeout=3.0)
        assert exc.value.code == 403

        # Malformed JSON -> 400
        req_bad_json = urllib.request.Request(
            f"{base}/webhook",
            data=b"{not-json",
            headers={"Content-Type": "application/json", "X-Telegram-Bot-Api-Secret-Token": "top-secret"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req_bad_json, timeout=3.0)
        assert exc.value.code == 400

        # Valid update -> 200 & dispatched
        req_ok = urllib.request.Request(
            f"{base}/webhook",
            data=json.dumps({"update_id": 42, "message": {"text": "/status"}}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Telegram-Bot-Api-Secret-Token": "top-secret"},
        )
        with urllib.request.urlopen(req_ok, timeout=3.0) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8")) == {"ok": True}

        for _ in range(20):
            if received:
                break
            time.sleep(0.05)
        assert received == [{"update_id": 42, "message": {"text": "/status"}}]
    finally:
        server.shutdown()
        server.server_close()
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=2.0)
        loop.close()
