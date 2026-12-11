# test_help_post.py - 社区无障碍求助按钮端到端自动化单元与 MQTT 环回集成测试

import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import urllib.request

import pytest

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MP_HP_DIR = os.path.join(ROOT_DIR, "micropython", "help_post")
SERVER_DIR = os.path.join(ROOT_DIR, "server")
for p in (MP_HP_DIR, SERVER_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import hp_clock
import hp_config
import hp_geo
from hp_app import HelpPostApp
from hp_comms import CellularMQTTLink, HelpCallSmsEngine, LocationTracker
from hp_feedback import HelpPostFeedback, split_tts_chunks
from hp_sensors import AccessibleButtonController, HelpPostSensors, LightHysteresis, PostIntegrityMonitor
from hp_storage import HelpPostStorage
from help_post_engine import HelpPostStore
from help_post_server import create_server


# ---------- 轻量本地 TCP MQTT 3.1.1 环回 Broker（用于零外部依赖端到端集成测试） ----------
class LoopbackMQTTBroker:
    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(8)
        self.sock.settimeout(0.2)
        self._running = True
        self._lock = threading.Lock()
        self._clients = []  # list of (conn, set_of_filters)
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _match(self, filt, topic):
        fparts = filt.split("/")
        tparts = topic.split("/")
        for idx, fp in enumerate(fparts):
            if fp == "#":
                return True
            if idx >= len(tparts):
                return False
            if fp != "+" and fp != tparts[idx]:
                return False
        return len(fparts) == len(tparts)

    def _encode_rem_len(self, n):
        out = bytearray()
        while True:
            b = n % 128
            n //= 128
            if n > 0:
                b |= 0x80
            out.append(b)
            if n == 0:
                break
        return bytes(out)

    def _recv_exact(self, conn, n):
        buf = bytearray()
        while len(buf) < n:
            c = conn.recv(n - len(buf))
            if not c:
                return None
            buf += c
        return bytes(buf)

    def _accept_loop(self):
        while self._running:
            try:
                conn, _ = self.sock.accept()
                conn.settimeout(0.5)
                entry = [conn, set()]
                with self._lock:
                    self._clients.append(entry)
                threading.Thread(target=self._handle_client, args=(entry,), daemon=True).start()
            except socket.timeout:
                continue
            except OSError:
                break

    def _handle_client(self, entry):
        conn = entry[0]
        try:
            while self._running:
                try:
                    hdr = conn.recv(1)
                except socket.timeout:
                    continue
                if not hdr:
                    break
                ptype = hdr[0] >> 4
                mult = 1
                rem = 0
                while True:
                    b = self._recv_exact(conn, 1)
                    if b is None:
                        return
                    rem += (b[0] & 0x7F) * mult
                    if not (b[0] & 0x80):
                        break
                    mult *= 128
                body = self._recv_exact(conn, rem) if rem > 0 else b""
                if body is None:
                    break
                if ptype == 1:  # CONNECT
                    conn.sendall(b"\x20\x02\x00\x00")
                elif ptype == 8:  # SUBSCRIBE
                    pid = body[:2]
                    idx = 2
                    grants = bytearray()
                    while idx + 2 <= len(body):
                        tlen = struct.unpack("!H", body[idx : idx + 2])[0]
                        idx += 2
                        tfilter = body[idx : idx + tlen].decode("utf-8")
                        idx += tlen + 1
                        with self._lock:
                            entry[1].add(tfilter)
                        grants.append(0)
                    conn.sendall(b"\x90" + self._encode_rem_len(2 + len(grants)) + pid + bytes(grants))
                elif ptype == 3:  # PUBLISH
                    qos = (hdr[0] >> 1) & 0x03
                    tlen = struct.unpack("!H", body[:2])[0]
                    topic = body[2 : 2 + tlen].decode("utf-8")
                    idx = 2 + tlen
                    if qos > 0:
                        idx += 2
                    payload = body[idx:]
                    tb = topic.encode("utf-8")
                    pkt = b"\x30" + self._encode_rem_len(2 + len(tb) + len(payload)) + struct.pack("!H", len(tb)) + tb + payload
                    with self._lock:
                        targets = list(self._clients)
                    for oc, filters in targets:
                        if any(self._match(f, topic) for f in filters):
                            try:
                                oc.sendall(pkt)
                            except Exception:
                                pass
                elif ptype == 12:  # PINGREQ
                    conn.sendall(b"\xd0\x00")
                elif ptype == 14:  # DISCONNECT
                    break
        except Exception:
            pass
        finally:
            with self._lock:
                if entry in self._clients:
                    self._clients.remove(entry)
            try:
                conn.close()
            except Exception:
                pass

    def stop(self):
        self._running = False
        try:
            self.sock.close()
        except Exception:
            pass
        with self._lock:
            for c, _ in self._clients:
                try:
                    c.close()
                except Exception:
                    pass
            self._clients.clear()


# ---------- Mock 硬件驱动 ----------
class FakeVoice:
    DIR_MO = 0
    DIR_MT = 1
    STATE_CONNECT = 3
    STATE_INCOMING = 4
    STATE_END = 6
    STATE_ALERTING = 7

    def __init__(self):
        self.cb = None
        self.dialed = []
        self.answered = 0
        self.hangups = 0

    def init(self, cb):
        self.cb = cb
        return True

    def dial(self, phone):
        self.dialed.append(phone)
        if self.cb:
            self.cb(1, self.DIR_MO, self.STATE_ALERTING, phone)
        return True

    def answer(self):
        self.answered += 1
        return True

    def hangup(self):
        self.hangups += 1

    def deinit(self):
        pass


class FakeSMS:
    sent = []

    def send(self, phone, text):
        FakeSMS.sent.append((phone, text))
        return True

    def deinit(self):
        pass


class FakeGNSS:
    def __init__(self):
        self.fix = None
        self.started = False

    def start(self):
        self.started = True
        return True

    def stop(self):
        self.started = False

    def get_location(self):
        return self.fix


class FakeLink:
    def __init__(self):
        self.net_online = True
        self.mqtt_online = True
        self.sim_offline = False
        self.active_broker = "mock:1883"
        self.last_ip = "10.0.0.2"
        self.published = []
        self.on_command = None

    def init_network(self):
        return True

    def read_rf_metrics(self):
        return (-88, 15.5)

    def ensure_mqtt(self):
        return not self.sim_offline

    def publish_json(self, kind, payload):
        if self.sim_offline:
            return False
        self.published.append((kind, payload))
        return True

    def check_messages(self):
        pass

    def disconnect_mqtt(self):
        self.mqtt_online = False

    def deinit(self):
        pass


# ---------- 单元测试 ----------
def test_geo_gcj02_and_map_urls():
    glat, glon = hp_geo.wgs84_to_gcj02(31.221912, 121.416780)
    assert 31.21 < glat < 31.23
    assert 121.41 < glon < 121.43
    assert abs(glat - 31.221912) > 0.0005  # 确认国内做了真实偏移纠偏
    amap = hp_geo.build_amap_url(31.221912, 121.416780, label="HelpPost03")
    gmap = hp_geo.build_google_maps_url(31.221912, 121.416780)
    assert amap.startswith("https://uri.amap.com/marker?position=")
    assert f"{glon:.6f},{glat:.6f}" in amap
    assert gmap == "https://maps.google.com/?q=31.221912,121.416780"
    assert hp_geo.voltage_to_pct(3.28, "stm32_vbat") >= 95
    assert hp_geo.voltage_to_pct(3.75, "ext_battery") == 50


def test_tts_chunk_safety():
    long_text = "已收到您的求助，正在定位并通知社区志愿者，请留在公园长椅旁原地安心等待，如需取消误触请按下旁边绿色的取消按钮，社区网格员将尽快赶来协助您。"
    chunks = split_tts_chunks(long_text)
    assert len(chunks) >= 2
    for seg in chunks:
        assert len(seg) <= 36
        assert len(seg.encode("utf-8")) <= 110


def test_accessible_button_debounce_and_cancel():
    btn = AccessibleButtonController(trigger_hold_ms=2000, debounce_ms=60)
    # 机械毛刺 < 60ms 忽略
    assert btn.update(True, False, 1000)[0] is None
    assert btn.update(False, False, 1030)[0] is None
    # 短按松手 -> short_tap（防误触）
    assert btn.update(True, False, 2000)[0] is None
    assert btn.update(True, False, 2070)[0] == "hold_start"
    assert btn.update(True, False, 2500)[0] == "holding"
    assert btn.update(False, False, 2800)[0] == "short_tap"
    # 长按满 2000ms -> 立即触发 help_confirm
    assert btn.update(True, False, 4000)[0] is None
    assert btn.update(True, False, 4080)[0] == "hold_start"
    assert btn.update(True, False, 6000)[0] == "help_confirm"
    assert btn.update(False, False, 6200)[0] is None
    # 独立取消键
    assert btn.update(False, True, 7000)[0] is None
    assert btn.update(False, True, 7080)[0] == "cancel_press"


def test_post_integrity_tilt_and_shock():
    mon = PostIntegrityMonitor(tilt_alarm_deg=35.0, tilt_hold_s=3.0, shock_alarm_g=3.2, cooldown_s=20)
    # 标定竖直重力基准
    mon.set_baseline(0.0, 0.0, 9.81)
    assert mon.update(0.2, 0.1, 9.80, now_ms=1000)[0] is None
    # 剧烈撞击 > 3.2g -> tamper_shock
    ev, det = mon.update(0.0, 35.0, 9.81, now_ms=2000)
    assert ev == "tamper_shock"
    assert det["shock_g"] >= 3.2
    # 持续倾倒 60° 满 3 秒 -> tamper_tilt
    assert mon.update(8.5, 0.0, 4.9, now_ms=5000)[0] is None
    assert mon.update(8.5, 0.0, 4.9, now_ms=7000)[0] is None
    ev2, det2 = mon.update(8.5, 0.0, 4.9, now_ms=8200)
    assert ev2 == "tamper_tilt"
    assert det2["tilt_deg"] >= 55.0


def test_night_light_hysteresis():
    lh = LightHysteresis(dark_v_on=2.45, dark_v_off=2.15, high_is_dark=True)
    dark, chg = lh.update(1.20)
    assert not dark and not chg
    dark, chg = lh.update(2.60)
    assert dark and chg
    # 死区内部（2.30V）保持夜间，不反复抖动
    dark, chg = lh.update(2.30)
    assert dark and not chg
    dark, chg = lh.update(2.05)
    assert not dark and chg


def test_full_help_fsm_round_robin_gnss_followup_and_callback():
    FakeSMS.sent.clear()
    tmp_dir = tempfile.mkdtemp(prefix="hp_test_")
    cfg = hp_config.clone_default_config()
    cfg["enable_real_sms"] = True
    cfg["enable_real_voice"] = True
    cfg["locate_timeout_s"] = 2
    cfg["call_ring_timeout_s"] = 10
    cfg["auto_answer_rings"] = 2

    storage = HelpPostStorage(flash_dir=tmp_dir)
    sensors = HelpPostSensors(cfg)
    feedback = HelpPostFeedback(cfg)
    fake_gnss = FakeGNSS()
    locator = LocationTracker(storage, cfg, gnss_cls=lambda: fake_gnss)
    fake_voice = FakeVoice()
    comms = HelpCallSmsEngine(sms_cls=FakeSMS, voice_cls=lambda: fake_voice)
    link = FakeLink()

    app = HelpPostApp(
        storage=storage, sensors=sensors, feedback=feedback,
        locator=locator, comms=comms, link=link, config_override=cfg,
    )
    app.comms.init_voice_listener()
    app.locator.start()

    # 1. 长按触发进入 LOCATE（无实时 GNSS）
    eid = app.start_help_flow(trigger="button_hold", now_ms=10000)
    assert app.fsm_state == hp_config.STATE_LOCATE
    # 2. 短超时 2 秒后立刻以固定桩位发“求助中” + 广播 3 条 SMS + 拨打第 1 位志愿者
    app.step_fast(now_ms=12500)
    assert app.fsm_state == hp_config.STATE_CALL_ROUND_ROBIN
    assert len(FakeSMS.sent) == 3
    assert "固定桩位描述" in FakeSMS.sent[0][1]
    assert fake_voice.dialed == ["13800138001"]

    # 3. 第 1 位超时无人接听 -> 自动挂断转拨第 2 位
    app.step_slow(now_ms=23500)
    assert fake_voice.hangups == 1
    assert fake_voice.dialed == ["13800138001", "13800138002"]

    # 4. 第 2 位接通 -> 进入 IN_CALL 停止后续轮询
    fake_voice.cb(1, FakeVoice.DIR_MO, FakeVoice.STATE_CONNECT, "13800138002")
    app.step_slow(now_ms=24500)
    assert app.fsm_state == hp_config.STATE_IN_CALL
    assert len(fake_voice.dialed) == 2

    # 5. 后台 GNSS 冷启动 3D 锁星 -> 自动补发 location 与二次精准定位短信
    fake_gnss.fix = {"latitude": 31.222345, "longitude": 121.417195, "fix_mode": "3D", "satellites": 9, "hdop": 0.9}
    app.step_slow(now_ms=27000)
    loc_msgs = [p for k, p in link.published if k == "location"]
    assert len(loc_msgs) == 1
    assert loc_msgs[0]["event_id"] == eid
    assert loc_msgs[0]["loc_source"] == "gnss_live"
    assert any("精准坐标补发" in txt for _, txt in FakeSMS.sent)

    # 6. 挂断恢复待机后，外部志愿者回拨响铃 2 声自动接听对讲
    app.handle_command({"action": "resolve_help"})
    assert app.fsm_state == hp_config.STATE_IDLE
    fake_voice.cb(2, FakeVoice.DIR_MT, FakeVoice.STATE_INCOMING, "13800138001")
    app.step_slow(now_ms=30000)
    assert fake_voice.answered == 0
    fake_voice.cb(2, FakeVoice.DIR_MT, FakeVoice.STATE_INCOMING, "13800138001")
    app.step_slow(now_ms=30500)
    assert fake_voice.answered == 1
    assert app.fsm_state == hp_config.STATE_IN_CALL


def test_offline_queue_and_false_trigger_cancel():
    tmp_dir = tempfile.mkdtemp(prefix="hp_off_")
    cfg = hp_config.clone_default_config()
    cfg["locate_timeout_s"] = 1
    storage = HelpPostStorage(flash_dir=tmp_dir)
    link = FakeLink()
    link.sim_offline = True
    app = HelpPostApp(
        storage=storage, sensors=HelpPostSensors(cfg), feedback=HelpPostFeedback(cfg),
        locator=LocationTracker(storage, cfg), comms=HelpCallSmsEngine(), link=link, config_override=cfg,
    )
    app.start_help_flow(trigger="button_hold", now_ms=1000)
    app.step_fast(now_ms=2200)
    assert storage.queue_size() >= 1
    # 恢复联网自动补传
    link.sim_offline = False
    flushed = app.flush_offline_queue()
    assert flushed >= 1
    assert storage.queue_size() == 0
    # 误触取消
    assert app.cancel_active_help(reason="cancel_button", now_ms=3000)
    assert app.fsm_state == hp_config.STATE_IDLE
    assert any(p.get("type") == "help_cancelled" for k, p in link.published if k == "help")


def test_server_mqtt_loopback_dedup_and_api_end_to_end():
    broker = LoopbackMQTTBroker()
    tmp_dir = tempfile.mkdtemp(prefix="hp_srv_")
    db_path = os.path.join(tmp_dir, "test.db")
    httpd, store, bridge, director = create_server(
        host="127.0.0.1",
        port=0,
        broker="127.0.0.1",
        mqtt_port=broker.port,
        db_path=db_path,
        enable_mqtt=True,
        seed_demo=False,
    )
    srv_port = httpd.server_address[1]
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    try:
        # 等待 server MQTT 桥连上本地环回 Broker
        for _ in range(40):
            if bridge.mqtt_status.get("connected"):
                break
            time.sleep(0.05)
        assert bridge.mqtt_status["connected"]

        # 使用真实 MQTTLiteClient 模拟开发板发布重复告警与 GNSS 补发
        from mqtt_lite import MQTTLiteClient
        dev_cli = MQTTLiteClient("test_dev_hp", "127.0.0.1", broker.port)
        received_cmds = []
        dev_cli.on_message = lambda t, p: received_cmds.append(json.loads(p.decode("utf-8")))
        dev_cli.start_background(["uniknect/help_post/help_post_e2e/cmd"])
        for _ in range(30):
            if dev_cli.connected:
                break
            time.sleep(0.05)
        assert dev_cli.connected

        ev_payload = {
            "event_id": "help_e2e_0001",
            "device_id": "help_post_e2e",
            "post_name": "测试公园 01 号无障碍求助桩",
            "post_landmark": "南门长椅旁",
            "type": "help_request",
            "lat": 31.221912,
            "lon": 121.416780,
            "loc_source": "site_fixed",
            "temp_c": 24.5,
            "voltage_v": 3.28,
            "ts": int(time.time()),
        }
        body = json.dumps(ev_payload).encode("utf-8")
        # 故意连发两次验证弱网幂等去重
        dev_cli.publish("uniknect/help_post/help_post_e2e/help", body)
        dev_cli.publish("uniknect/help_post/help_post_e2e/help", body)
        time.sleep(0.35)

        with urllib.request.urlopen(f"http://127.0.0.1:{srv_port}/api/overview", timeout=5) as resp:
            ov = json.loads(resp.read().decode("utf-8"))
        assert len(ov["incidents"]) == 1
        assert ov["incidents"][0]["dup_count"] == 2
        inc_id = ov["incidents"][0]["id"]

        # 补发 3D GNSS 位置跃迁
        dev_cli.publish(
            "uniknect/help_post/help_post_e2e/location",
            json.dumps({"event_id": "help_e2e_0001", "lat": 31.222500, "lon": 121.417200, "loc_source": "gnss_live", "satellites": 10}).encode("utf-8"),
        )
        time.sleep(0.25)

        # 通过 HTTP API 下发受理 ACK 与远程修改联系人，验证开发板真实收到 MQTT 下行命令
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv_port}/api/incidents/{inc_id}/ack",
            data=json.dumps({"operator": "张网格员", "voice_note": "张网格员已接单，两分钟到场"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            ack_res = json.loads(resp.read().decode("utf-8"))
        assert ack_res["ok"]
        assert ack_res["incident"]["status"] == "acked"
        assert ack_res["incident"]["gnss_upgraded"] == 1

        req2 = urllib.request.Request(
            f"http://127.0.0.1:{srv_port}/api/posts/help_post_e2e/contacts",
            data=json.dumps({"contacts": [{"name": "王志愿", "role": "急救队", "phone": "13900139000", "sms": True, "voice": True, "priority": 1}]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req2, timeout=5) as resp:
            c_res = json.loads(resp.read().decode("utf-8"))
        assert c_res["ok"]
        time.sleep(0.3)

        actions = [c.get("action") for c in received_cmds]
        assert "ack_help" in actions
        assert "update_contacts" in actions
        dev_cli.stop()
    finally:
        httpd.shutdown()
        httpd.server_close()
        bridge.stop()
        store.close()
        broker.stop()
