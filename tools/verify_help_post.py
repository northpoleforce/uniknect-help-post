# verify_help_post.py - 社区无障碍求助按钮端到端自动化验证脚本（固件编译 + 单元测试 + JS 语法 + 云端 HTTPS 验活）

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import urllib.request

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def run_step(title, cmd):
    print(f"\n[VERIFY] {title}")
    res = subprocess.run(cmd, cwd=ROOT_DIR)
    if res.returncode != 0:
        raise SystemExit(f"[FAIL] {title} exited with code {res.returncode}")
    print(f"[PASS] {title}")


def check_html_js():
    print("\n[VERIFY] Check web/help_post.html inline JS syntax")
    html_path = os.path.join(ROOT_DIR, "web", "help_post.html")
    html = open(html_path, encoding="utf-8").read()
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, flags=re.S | re.I)
    if not scripts:
        raise SystemExit("[FAIL] No inline <script> found in web/help_post.html")
    res = subprocess.run(["node", "--check"], input="\n".join(scripts), text=True, capture_output=True)
    if res.returncode != 0:
        sys.stderr.write(res.stderr)
        raise SystemExit(f"[FAIL] node --check failed ({res.returncode})")
    print("[PASS] web/help_post.html JS syntax ok")


def _fetch_text_retry(url, timeout=15, retries=4):
    last_err = None
    for idx in range(retries):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", errors="replace")
        except Exception as e:
            last_err = e
            if idx + 1 < retries:
                import time
                time.sleep(1.5)
    raise last_err


def check_cloud_url(base_url):
    base = base_url.rstrip("/") + "/"
    print(f"\n[VERIFY] Check live HTTPS dashboard: {base}")
    st, body = _fetch_text_retry(base)
    assert st == 200 and "社区无障碍求助守望台" in body, f"Unexpected HTML status={st}"
    st, raw = _fetch_text_retry(base + "api/health")
    health = json.loads(raw)
    assert st == 200 and health.get("status") == "ok", f"Unexpected health: {health}"
    print("[PASS] Cloud /api/health:", json.dumps(health, ensure_ascii=False))
    st, raw = _fetch_text_retry(base + "api/overview")
    ov = json.loads(raw)
    assert st == 200 and "posts" in ov and "incidents" in ov and "comm_logs" in ov
    print(f"[PASS] Cloud /api/overview: posts={len(ov['posts'])}, incidents={len(ov['incidents'])}, comm_logs={len(ov['comm_logs'])}")


def main():
    parser = argparse.ArgumentParser(description="Verify Community Accessible Help Post software & cloud endpoints")
    parser.add_argument("--cloud-url", default="", help="Optional HTTPS dashboard URL to verify, e.g. https://your-domain.example/help/")
    args = parser.parse_args()

    py_files = (
        sorted(glob.glob(os.path.join(ROOT_DIR, "micropython", "help_post", "*.py")))
        + [
            os.path.join(ROOT_DIR, "server", "help_post_engine.py"),
            os.path.join(ROOT_DIR, "server", "help_post_server.py"),
            os.path.join(ROOT_DIR, "server", "simulate_help_post.py"),
            os.path.join(ROOT_DIR, "tools", "deploy_help_post.py"),
            os.path.join(ROOT_DIR, "tests", "test_help_post.py"),
        ]
    )
    run_step("Python syntax compile check", [sys.executable, "-m", "py_compile", *py_files])
    check_html_js()
    run_step("Pytest unit + MQTT loopback integration tests", [sys.executable, "-m", "pytest", "-v", "tests/test_help_post.py"])

    if args.cloud_url:
        check_cloud_url(args.cloud_url)

    print("\n[ALL PASS] Community Accessible Help Post verification completed.")


if __name__ == "__main__":
    main()
