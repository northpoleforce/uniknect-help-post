# deploy_help_post.py - 基于 MicroPython Raw-Paste 流控协议一键部署社区无障碍求助按钮固件至 STM32 /flash

import argparse
import base64
import glob
import hashlib
import io
import os
import struct
import subprocess
import sys
import time
import tokenize
import serial

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "micropython", "help_post"))


def wait_for_port_free(port, timeout=120.0):
    """若串口正被其他进程占用，礼貌等待其释放，避免并发冲突。"""
    deadline = time.monotonic() + timeout
    announced = False
    while time.monotonic() < deadline:
        res = subprocess.run(["fuser", port], capture_output=True, text=True)
        pids = res.stdout.strip()
        if not pids:
            if announced:
                print(f"[PORT] {port} 已释放，继续刷入。")
                time.sleep(0.5)
            return True
        if not announced:
            print(f"[PORT] {port} 正被其他进程占用 (PID={pids})，等待释放...")
            announced = True
        time.sleep(1.5)
    return False


def _read_exact(ser, n, timeout=10.0):
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while len(buf) < n and time.monotonic() < deadline:
        chunk = ser.read(n - len(buf))
        if chunk:
            buf += chunk
    if len(buf) < n:
        raise TimeoutError(f"Expected {n} bytes, got {len(buf)}: {bytes(buf)!r}")
    return bytes(buf)


def _read_until(ser, marker, timeout=15.0):
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while time.monotonic() < deadline:
        b = ser.read(1)
        if b:
            buf += b
            if buf.endswith(marker):
                return bytes(buf)
    raise TimeoutError(f"Timeout waiting for {marker!r}, got: {bytes(buf)!r}")


def auto_break_reset_and_enter(ser, boot_wait_timeout=26.0):
    """通过 UART Break 自动复位开发板并切入 Raw REPL，无需手工按 RESET。"""
    print("[AUTO-RESET] 正在通过 UART Break 自动复位开发板...")
    ser.reset_input_buffer()
    ser.send_break(duration=0.25)
    t0 = time.monotonic()
    deadline = t0 + boot_wait_timeout
    buf = bytearray()
    last_ctrl_c = 0.0
    while time.monotonic() < deadline:
        chunk = ser.read(512)
        if chunk:
            buf += chunk
            if (
                b"KeyboardInterrupt" in buf
                or b"\n>>>" in buf
                or b"\r>>>" in buf
                or b"[BOOT]" in buf
                or b"[HELP-POST]" in buf
                or b'Type "help()" for more information.' in buf
            ):
                time.sleep(0.25)
                ser.write(b"\x03\x03")
                time.sleep(0.25)
                ser.reset_input_buffer()
                ser.write(b"\x01")
                _read_until(ser, b"raw REPL; CTRL-B to exit\r\n>", timeout=3.0)
                print(f"[READY] 自动复位并进入 Raw REPL 成功（耗时 {time.monotonic() - t0:.1f}s）")
                return True
        if (time.monotonic() - t0) >= 5.0 and (time.monotonic() - last_ctrl_c) >= 0.45:
            last_ctrl_c = time.monotonic()
            ser.write(b"\x03\x03")
        time.sleep(0.05)
    return False


def enter_raw_repl(ser):
    ser.write(b"\r\x03\x03")
    time.sleep(0.35)
    ser.reset_input_buffer()
    ser.write(b"\x01")
    _read_until(ser, b"raw REPL; CTRL-B to exit\r\n>", timeout=3.0)


def exec_raw_paste(ser, code, timeout=25.0):
    data = code.encode("utf-8")
    ser.reset_input_buffer()
    ser.write(b"\x05A\x01")
    hdr = _read_exact(ser, 2, timeout=3.0)
    if hdr != b"R\x01":
        raise RuntimeError(f"Raw-paste not accepted: {hdr!r}")
    win_size = struct.unpack("<H", _read_exact(ser, 2, timeout=3.0))[0]
    win_rem = 0

    idx = 0
    while idx < len(data):
        while win_rem == 0 or ser.in_waiting:
            ack = _read_exact(ser, 1, timeout=5.0)
            if ack == b"\x01":
                win_rem += win_size
            elif ack == b"\x04":
                ser.write(b"\x04")
                raise RuntimeError("Device aborted raw-paste transfer")
            else:
                raise RuntimeError(f"Unexpected raw-paste ack: {ack!r}")
        chunk = data[idx : idx + min(win_rem, 64)]
        ser.write(chunk)
        ser.flush()
        idx += len(chunk)
        win_rem -= len(chunk)

    ser.write(b"\x04")
    ser.flush()

    while True:
        b = _read_exact(ser, 1, timeout=5.0)
        if b == b"\x04":
            break
        if b == b"\x01":
            continue
        raise RuntimeError(f"Unexpected byte before execution: {b!r}")

    stdout_raw = _read_until(ser, b"\x04", timeout=timeout)[:-1]
    stderr_raw = _read_until(ser, b"\x04>", timeout=timeout)[:-2]
    stdout = stdout_raw.decode("utf-8", errors="replace")
    stderr = stderr_raw.decode("utf-8", errors="replace")
    if stderr.strip():
        raise RuntimeError(f"Remote execution error:\n{stderr}\nStdout:\n{stdout}")
    return stdout


def clean_flash_space(ser, keep_names=None, min_free_bytes=160000):
    """清理旧项目残留 .py 文件；若检测到 FAT 孤儿簇泄漏则重建 VfsFat 回收完整 227KB。"""
    keep = set(keep_names or ()) | {"boot.py", "pybcdc.inf", "README.txt"}
    code = f"""
import gc, os
try:
    from quectel import Log
    Log().set_level(Log.NONE)
except Exception:
    pass
keep = {sorted(keep)!r}
removed = []
vis_bytes = 0
for fn in os.listdir('/flash'):
    fp = '/flash/' + fn
    if fn.endswith('.py') and fn not in keep:
        try:
            os.remove(fp)
            removed.append(fn)
        except Exception:
            pass
    else:
        try:
            vis_bytes += os.stat(fp)[6]
        except Exception:
            pass
gc.collect()
st = os.statvfs('/flash')
total_b = st[0] * st[2]
free_b = st[0] * st[3]
leaked_b = max(0, total_b - free_b - vis_bytes)
reformatted = False
if leaked_b > 24576 or (free_b + vis_bytes) < {int(min_free_bytes)}:
    try:
        import pyb
        bdev = pyb.Flash(start=0)
        os.umount('/flash')
        os.VfsFat.mkfs(bdev)
        os.mount(bdev, '/flash')
        st = os.statvfs('/flash')
        free_b = st[0] * st[3]
        reformatted = True
    except Exception as _e:
        print('FLASH_MKFS_WARN:', _e)
print('FLASH_CLEAN:', len(removed), 'free=', free_b, 'leaked=', leaked_b, 'reformatted=', reformatted, removed)
"""
    out = exec_raw_paste(ser, code, timeout=20.0)
    print("[FLASH]", out.strip().splitlines()[-1])


def minify_python_for_flash(src_bytes):
    """使用标准库 tokenize 安全移除注释与文档字符串，经 compile() 语法自检后写入 Flash。"""
    text = src_bytes.decode("utf-8")
    out = []
    prev_toktype = tokenize.INDENT
    last_lineno = -1
    last_col = 0
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except Exception:
        return src_bytes

    for tok_type, tok_str, (sline, scol), (eline, ecol), _ in tokens:
        if sline > last_lineno:
            last_col = 0
        if scol > last_col:
            out.append(" " * (scol - last_col))
        if tok_type == tokenize.COMMENT:
            pass
        elif tok_type == tokenize.STRING and prev_toktype in (tokenize.INDENT, tokenize.NEWLINE, tokenize.NL, tokenize.ENCODING):
            if prev_toktype == tokenize.INDENT:
                out.append("pass")
        else:
            out.append(tok_str)
        if tok_type not in (tokenize.NL, tokenize.COMMENT):
            prev_toktype = tok_type
        last_col = ecol
        last_lineno = eline

    compact_lines = [ln.rstrip() for ln in "".join(out).splitlines() if ln.strip()]
    result = ("\n".join(compact_lines) + "\n").encode("utf-8")
    try:
        compile(result, "<flash>", "exec")
        return result
    except SyntaxError:
        return src_bytes


def upload_file(ser, local_path, remote_path, retries=3, compact=True):
    with open(local_path, "rb") as f:
        raw_data = f.read()
    data = minify_python_for_flash(raw_data) if (compact and local_path.endswith(".py")) else raw_data
    local_sha = hashlib.sha256(data).hexdigest()

    last_err = None
    for attempt in range(retries):
        try:
            exec_raw_paste(
                ser,
                f"import binascii, gc, hashlib, os\n"
                f"try:\n    _f.close()\nexcept Exception:\n    pass\n"
                f"_f = None\ngc.collect()\n"
                f"_f = open({remote_path!r}, 'wb')",
            )
            batch_size = 512
            for i in range(0, len(data), batch_size):
                b64 = base64.b64encode(data[i : i + batch_size]).decode("ascii")
                exec_raw_paste(ser, f"_f.write(binascii.a2b_base64('{b64}'))")
            verify_code = (
                f"_f.close()\n_f = None\ngc.collect()\n"
                f"if hasattr(os, 'sync'): os.sync()\n"
                f"_h = hashlib.sha256()\n_n = 0\n"
                f"with open({remote_path!r}, 'rb') as _rf:\n"
                f"    while True:\n"
                f"        _c = _rf.read(1024)\n"
                f"        if not _c: break\n"
                f"        _h.update(_c)\n"
                f"        _n += len(_c)\n"
                f"print(_n, binascii.hexlify(_h.digest()).decode())"
            )
            out = exec_raw_paste(ser, verify_code)
            parts = out.strip().splitlines()[-1].split()
            remote_len = int(parts[0])
            remote_sha = parts[1] if len(parts) > 1 else ""
            if remote_len != len(data) or remote_sha != local_sha:
                raise RuntimeError(
                    f"Verify mismatch for {remote_path}: local=({len(data)}, {local_sha[:10]}) "
                    f"remote=({remote_len}, {remote_sha[:10]})"
                )
            ratio = f" (compact from {len(raw_data)}B)" if len(data) != len(raw_data) else ""
            print(f"[UPLOAD OK] {os.path.basename(local_path):18s} -> {remote_path} ({remote_len} bytes{ratio}, sha256 ok)")
            return remote_len
        except Exception as e:
            last_err = e
            if attempt + 1 < retries:
                print(f"[RETRY {attempt+1}/{retries}] {os.path.basename(local_path)}: {e}")
                time.sleep(0.35)
                enter_raw_repl(ser)
    raise last_err


def main():
    parser = argparse.ArgumentParser(description="Deploy Community Accessible Help Post firmware to STM32 /flash")
    parser.add_argument("--port", default="/dev/ttyACM0")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--skip-upload", action="store_true", help="Skip uploading files and only run test/reboot")
    parser.add_argument("--run-test", action="store_true", help="Run live hardware + network + MQTT + TTS self-test after upload")
    parser.add_argument("--reboot", action="store_true", help="Soft reboot board after upload")
    args = parser.parse_args()

    wait_for_port_free(args.port)

    files = sorted(glob.glob(os.path.join(SRC_DIR, "*.py")))
    files.sort(key=lambda p: (os.path.basename(p) == "main.py", os.path.basename(p)))
    if not files:
        print("No .py files found in", SRC_DIR)
        sys.exit(1)

    ser = serial.Serial(args.port, args.baud, timeout=0.5)
    try:
        try:
            enter_raw_repl(ser)
        except TimeoutError:
            if not auto_break_reset_and_enter(ser):
                raise
        if not args.skip_upload:
            clean_flash_space(ser, keep_names=[os.path.basename(p) for p in files])
            total_uploaded = 0
            for fp in files:
                name = os.path.basename(fp)
                total_uploaded += upload_file(ser, fp, f"/flash/{name}")

            st_out = exec_raw_paste(
                ser,
                "import os, gc\nst = os.statvfs('/flash')\nprint('FLASH_AFTER:', 'total=', st[0]*st[2], 'free=', st[0]*st[3], 'files=', len(os.listdir('/flash')), 'mem_free=', gc.mem_free())\n",
            )
            print(f"[SUMMARY] Uploaded {len(files)} files ({total_uploaded} bytes). {st_out.strip()}")

        if args.run_test:
            print("[TEST] Soft resetting and running live Help Post hardware self-test...")
            ser.write(b"\x02")
            time.sleep(0.1)
            ser.write(b"\x04")
            time.sleep(1.2)
            try:
                enter_raw_repl(ser)
            except TimeoutError:
                auto_break_reset_and_enter(ser)

            test_code = """
import gc, json, os, time
from hp_app import HelpPostApp
app = HelpPostApp()
app.boot()
acc = app.sensors.read_accel_ms2()
app.sensors.integrity.update(acc[0], acc[1], acc[2], enabled=True)
env = app.sensors.read_environment()
pwr = app.sensors.read_power()
rf = app.link.read_rf_metrics()
gnss_ok = app.locator.poll_gnss_once()
loc = app.locator.get_snapshot(app.cfg)
app.feedback.speak("社区无障碍求助桩自检完成，设备守护运行正常。")
time.sleep(0.4)
app.publish_state(reason="self_test")
app.publish_heartbeat(reason="self_test")
st = os.statvfs('/flash')
report = {
    "i2c_addrs": app.sensors.i2c_addrs,
    "imu_direct": app.sensors._imu_direct,
    "acc_ms2": acc,
    "tilt_deg": app.sensors.integrity.last_tilt_deg,
    "mag_g": app.sensors.integrity.last_mag_g,
    "env": env,
    "night_lamp_on": app.feedback.night_lamp_on,
    "power": pwr,
    "rf": rf,
    "ip": app.link.last_ip,
    "net_online": app.link.net_online,
    "mqtt_online": app.link.mqtt_online,
    "active_broker": app.link.active_broker,
    "capabilities": {
        "voice_module": app.comms.has_voice_module,
        "sms_module": app.comms.has_sms_module,
        "lbs_module": app.locator.has_lbs_module,
        "gnss_started": app.locator.gnss_started,
        "audio_ready": app.feedback.audio_ready,
    },
    "gnss_fix": gnss_ok,
    "loc": {
        "source": loc.get("loc_source"),
        "lat": loc.get("lat"),
        "lon": loc.get("lon"),
        "amap_url": loc.get("amap_url"),
    },
    "storage_media": app.storage.media_name,
    "flash_total_bytes": st[0] * st[2],
    "flash_free_bytes": st[0] * st[3],
    "mem_free_bytes": gc.mem_free(),
}
print("SELF_TEST_JSON:" + json.dumps(report))
app.deinit()
"""
            out = exec_raw_paste(ser, test_code, timeout=65.0)
            print(out)

        if args.reboot:
            ser.write(b"\x02")
            time.sleep(0.1)
            ser.write(b"\x04")
            print("[DEPLOY] Soft reboot issued; Community Help Post starting automatically.")
    finally:
        ser.close()


if __name__ == "__main__":
    main()
