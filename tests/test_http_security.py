"""HTTP baseline security tests: loopback default, no wildcard CORS, 405 OPTIONS, JSON POST limits, and security headers."""
import http.client
import inspect
import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "micropython", "help_post"), os.path.join(ROOT, "server")]

import help_post_server


def _req(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
    finally:
        conn.close()


def test_http_security_baseline(tmp_path):
    assert inspect.signature(help_post_server.create_server).parameters["host"].default == "127.0.0.1"
    httpd, store, bridge, _ = help_post_server.create_server(
        host="127.0.0.1", port=0, db_path=str(tmp_path / "sec.db"), enable_mqtt=False
    )
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        status, headers, _ = _req(port, "GET", "/api/health")
        assert status == 200
        assert "access-control-allow-origin" not in headers
        assert headers.get("x-content-type-options") == "nosniff"
        assert headers.get("x-frame-options") == "DENY"
        assert headers.get("referrer-policy") == "no-referrer"

        status, headers, _ = _req(port, "OPTIONS", "/api/settings/webhook", headers={"Origin": "https://evil.example"})
        assert status == 405
        assert "access-control-allow-origin" not in headers

        status, _, _ = _req(port, "POST", "/api/settings/webhook", body=b"{}", headers={"Content-Type": "text/plain"})
        assert status == 415

        status, _, _ = _req(port, "POST", "/api/settings/webhook", body=b"[]", headers={"Content-Type": "application/json"})
        assert status == 400

        status, _, _ = _req(port, "POST", "/api/settings/webhook", body=b"x" * 70000, headers={"Content-Type": "application/json"})
        assert status == 413
    finally:
        httpd.shutdown()
        httpd.server_close()
        bridge.stop()
        store.close()
        thread.join()


def test_frontend_url_sanitization_and_linkify():
    import re
    import shutil
    import subprocess
    import pytest

    if shutil.which("node") is None:
        pytest.skip("Node.js is required")
    html = open(os.path.join(ROOT, "web", "help_post.html"), encoding="utf-8").read()
    esc_fn = re.search(r"function escapeHtml\(val\) \{[\s\S]*?\n      \}", html).group(0)
    url_fn = re.search(r"function safeHttpUrl\(value\) \{[\s\S]*?\n      \}", html).group(0)
    link_fn = re.search(r"function linkifySafeText\(raw\) \{[\s\S]*?\n      \}", html).group(0)
    js = "\n".join([esc_fn, url_fn, link_fn]) + r"""
const assert = require('assert');
for (const bad of ['javascript:alert(1)', 'data:text/html,evil', '//evil.test/', '']) {
  assert.equal(safeHttpUrl(bad), '', bad);
}
assert.equal(safeHttpUrl('https://uri.amap.com/marker?a=1&b=2'), 'https://uri.amap.com/marker?a=1&b=2');
const linked = linkifySafeText('<b>hi</b> https://uri.amap.com/marker?position=121,31&name=test javascript:alert(1)');
assert.ok(linked.includes('&lt;b&gt;hi&lt;/b&gt;'));
assert.ok(linked.includes('href="https://uri.amap.com/marker?position=121,31&amp;name=test"'));
assert.ok(!linked.includes('href="javascript:'));
"""
    subprocess.run(["node", "-e", js], check=True)
