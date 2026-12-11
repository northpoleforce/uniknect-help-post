import io
import json
import os
import socket
import sys
import threading
import urllib.error
import urllib.request
from unittest.mock import Mock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "server")))

from help_post_engine import HelpPostStore
from help_post_server import create_server
import help_post_webhook as webhook


URL = "https://gateway.example/hook?token=supersecret"


def address(ip):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return (family, socket.SOCK_STREAM, 6, "", (ip, 443, 0, 0) if family == socket.AF_INET6 else (ip, 443))


def test_approval_is_exact_and_requires_valid_https(monkeypatch):
    monkeypatch.delenv("HELP_POST_WEBHOOK_URL", raising=False)
    assert not webhook.approved_url(URL)
    monkeypatch.setenv("HELP_POST_WEBHOOK_URL", URL)
    assert webhook.approved_url(URL)
    assert not webhook.approved_url(URL + "x")
    for bad in ("http://example.com", "https://user:pass@example.com/", "https://example.com/#fragment",
                "https://example.com:invalid/", "https://example.com/\nheader", "https://example.com\\@evil.com/"):
        monkeypatch.setenv("HELP_POST_WEBHOOK_URL", bad)
        assert not webhook.approved_url(bad)


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "224.0.0.1", "::1", "fc00::1", "::ffff:8.8.8.8"])
def test_rejects_private_special_and_mixed_dns(monkeypatch, ip):
    monkeypatch.setenv("HELP_POST_WEBHOOK_URL", URL)
    monkeypatch.setattr(webhook.socket, "getaddrinfo", lambda *a, **kw: [address("8.8.8.8"), address(ip)])
    connect = Mock(side_effect=AssertionError("must not connect"))
    monkeypatch.setattr(webhook.socket, "socket", connect)
    with pytest.raises(ValueError):
        webhook.post_webhook(URL, b"sensitive")
    connect.assert_not_called()


def test_pins_resolved_address_tls_hostname_and_does_not_follow_redirect(monkeypatch):
    monkeypatch.setenv("HELP_POST_WEBHOOK_URL", URL)
    resolve = Mock(side_effect=[[address("8.8.8.8")], [address("127.0.0.1")]])
    monkeypatch.setattr(webhook.socket, "getaddrinfo", resolve)
    sock = Mock()
    sock.makefile.return_value = io.BytesIO(b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1/steal\r\nContent-Length: 0\r\n\r\n")
    monkeypatch.setattr(webhook.socket, "socket", Mock(return_value=sock))
    context = Mock()
    context.wrap_socket.return_value = sock
    monkeypatch.setattr(webhook.ssl, "create_default_context", lambda: context)
    assert webhook.post_webhook(URL, b"sensitive") == 302
    resolve.assert_called_once()
    sock.connect.assert_called_once_with(("8.8.8.8", 443))
    context.wrap_socket.assert_called_once_with(sock, server_hostname="gateway.example")
    assert b"POST /hook?token=supersecret HTTP/1.1" in b"".join(c.args[0] for c in sock.sendall.call_args_list)


def test_legacy_settings_and_logs_never_expose_secrets(tmp_path, monkeypatch):
    monkeypatch.delenv("HELP_POST_WEBHOOK_URL", raising=False)
    store = HelpPostStore(str(tmp_path / "store.db"))
    try:
        store.set_setting("grid_webhook_url", URL)
        with store._lock:
            store._insert_comm_log_unlocked("d", "e", "webhook", "grid_gateway_push",
                                            {"phone": URL, "text": "failure " + URL, "ok": False})
            store._conn.commit()
        send = Mock()
        monkeypatch.setattr("help_post_engine.post_webhook", send)
        store._dispatch_optional_webhook("d", "help_request", "e", {})
        send.assert_not_called()
        overview = store.get_overview()
        assert overview["webhook_configured"] and not overview["webhook_enabled"]
        assert "supersecret" not in json.dumps(overview)
        monkeypatch.setenv("HELP_POST_WEBHOOK_URL", URL)
        assert store.get_overview()["webhook_enabled"]
    finally:
        store.close()


def test_delivery_failure_does_not_log_exception_or_url(tmp_path, monkeypatch):
    monkeypatch.setenv("HELP_POST_WEBHOOK_URL", URL)
    store = HelpPostStore(str(tmp_path / "failure.db"))
    class ImmediateThread:
        def __init__(self, target, daemon):
            self.target = target
        def start(self):
            self.target()
    try:
        store.set_setting("grid_webhook_url", URL)
        monkeypatch.setattr("help_post_engine.threading.Thread", ImmediateThread)
        monkeypatch.setattr("help_post_engine.post_webhook", Mock(side_effect=RuntimeError(URL)))
        store._dispatch_optional_webhook("d", "help_request", "e", {})
        row = dict(store._conn.execute("SELECT * FROM comm_logs").fetchone())
        assert "supersecret" not in json.dumps(row)
        assert not row["ok"]
    finally:
        store.close()


def test_webhook_api_approves_exact_url_and_never_echoes_it(tmp_path, monkeypatch):
    monkeypatch.setenv("HELP_POST_WEBHOOK_URL", URL)
    httpd, store, bridge, _ = create_server(host="127.0.0.1", port=0, db_path=str(tmp_path / "api.db"), enable_mqtt=False)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        base = "http://127.0.0.1:%s" % httpd.server_address[1]
        def post(url):
            req = urllib.request.Request(base + "/api/settings/webhook", data=json.dumps({"webhook_url": url}).encode(), headers={"Content-Type": "application/json"})
            return urllib.request.urlopen(req, timeout=5)
        with pytest.raises(urllib.error.HTTPError) as exc:
            post("https://evil.example/")
        assert exc.value.code == 400
        with post(URL) as response:
            assert b"supersecret" not in response.read()
        with urllib.request.urlopen(base + "/api/overview", timeout=5) as response:
            data = response.read()
            assert b"supersecret" not in data
            assert json.loads(data)["webhook_enabled"]
        with post(""):
            pass
        assert not store.get_overview()["webhook_configured"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        bridge.stop()
        store.close()
