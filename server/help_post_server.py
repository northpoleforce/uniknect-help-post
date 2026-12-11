# help_post_server.py - 社区无障碍求助按钮云端/本地调度台后端（Python 标准库 + 双 Broker MQTT 桥接 + 交互演练导演台）

import argparse
import json
import mimetypes
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(SERVER_DIR, ".."))
MP_HP_DIR = os.path.join(ROOT_DIR, "micropython", "help_post")
for p in (SERVER_DIR, MP_HP_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import hp_config
import hp_geo
from help_post_engine import HelpPostStore
from help_post_webhook import approved_url
from mqtt_lite import MQTTLiteClient

WEB_HTML_PATH = os.path.abspath(os.path.join(ROOT_DIR, "web", "help_post.html"))
VENDOR_DIR = os.path.abspath(os.path.join(ROOT_DIR, "web", "vendor"))


class HelpPostMQTTBridge:
    """将 4G Cat.1 求助桩的 MQTT 上下行主题与 SQLite 调度引擎双向绑定，支持私有 Mosquitto + 公网 EMQX 双 Broker 共存。"""

    def __init__(
        self,
        store,
        broker="127.0.0.1",
        port=1883,
        topic_prefix="uniknect/help_post",
        username=None,
        password=None,
        enable_mqtt=True,
        extra_brokers=None,
    ):
        self.store = store
        self.broker = broker
        self.port = int(port)
        self.topic_prefix = topic_prefix.rstrip("/")
        self._clients = []
        self._broker_states = {}
        self.mqtt_status = {"connected": False, "detail": "disabled" if not enable_mqtt else "initializing", "brokers": {}}

        if enable_mqtt:
            endpoints = [(self.broker, self.port)]
            for spec in (extra_brokers or []):
                spec = str(spec).strip()
                if not spec:
                    continue
                if ":" in spec:
                    h, p = spec.rsplit(":", 1)
                    ep = (h.strip(), int(p))
                else:
                    ep = (spec, 1883)
                if ep not in endpoints:
                    endpoints.append(ep)

            base_cid = f"help_post_srv_{int(time.time()) % 100000}"
            for idx, (h, p) in enumerate(endpoints):
                label = f"{h}:{p}"
                self._broker_states[label] = {"connected": False, "detail": "initializing"}
                cli = MQTTLiteClient(
                    client_id=base_cid if idx == 0 else f"{base_cid}_{idx}",
                    host=h,
                    port=p,
                    username=username if idx == 0 else None,
                    password=password if idx == 0 else None,
                    keepalive=45,
                )
                cli.on_message = self._on_mqtt_message
                cli.on_status = self._make_status_cb(label)
                self._clients.append((label, cli))

    def _make_status_cb(self, label):
        def _cb(ok, detail):
            self._broker_states[label] = {"connected": bool(ok), "detail": str(detail)}
            any_ok = any(st["connected"] for st in self._broker_states.values())
            connected_labels = [k for k, v in self._broker_states.items() if v["connected"]]
            self.mqtt_status = {
                "connected": any_ok,
                "detail": ", ".join(connected_labels) if connected_labels else str(detail),
                "brokers": dict(self._broker_states),
            }
            print(f"[HP-MQTT][{label}] connected={ok} ({detail})")
        return _cb

    def start(self):
        if not self._clients:
            return
        topics = [
            f"{self.topic_prefix}/+/help",
            f"{self.topic_prefix}/+/location",
            f"{self.topic_prefix}/+/tamper",
            f"{self.topic_prefix}/+/heartbeat",
            f"{self.topic_prefix}/+/state",
            f"{self.topic_prefix}/+/call_log",
        ]
        for _, cli in self._clients:
            cli.start_background(topics)

    def stop(self):
        for _, cli in self._clients:
            cli.stop()

    def _on_mqtt_message(self, topic, payload):
        parts = topic.split("/")
        if len(parts) < 3:
            return
        kind = parts[-1]
        device_id = parts[-2]
        try:
            data = json.loads(payload.decode("utf-8", errors="replace"))
            if not isinstance(data, dict):
                return
        except Exception as e:
            print("[HP-MQTT] bad json:", topic, e)
            return

        if kind == "state":
            self.store.upsert_post_state(device_id, data, is_demo=False)
        elif kind == "help":
            self.store.record_help_or_tamper(device_id, data, default_type="help_request")
            if data.get("type") == "help_request":
                self.store.upsert_post_state(
                    device_id,
                    {
                        "post_name": data.get("post_name"),
                        "post_zone": data.get("post_zone"),
                        "post_landmark": data.get("post_landmark"),
                        "fsm_state": data.get("fsm_state") or hp_config.STATE_WAIT_ACK,
                        "active_event_id": data.get("event_id"),
                        "lat": data.get("lat"),
                        "lon": data.get("lon"),
                        "loc_source": data.get("loc_source"),
                        "temp_c": data.get("temp_c"),
                        "humi_pct": data.get("humi_pct"),
                        "voltage_v": data.get("voltage_v"),
                        "rsrp": data.get("rsrp"),
                        "sinr": data.get("sinr"),
                        "net_online": True,
                        "mqtt_online": True,
                        "ts": data.get("ts"),
                    },
                    is_demo=False,
                )
        elif kind == "tamper":
            self.store.record_help_or_tamper(device_id, data, default_type="tamper_tilt")
            self.store.upsert_post_state(
                device_id,
                {"tamper_active": True, "tilt_deg": data.get("tilt_deg"), "mag_g": data.get("shock_g"), "ts": data.get("ts")},
                is_demo=False,
            )
        elif kind == "location":
            self.store.record_location_followup(device_id, data)
        elif kind == "call_log":
            self.store.record_comm_payload(device_id, data)
        elif kind == "heartbeat":
            self.store.record_heartbeat(device_id, data)

    def publish_command(self, device_id, cmd_dict):
        topic = f"{self.topic_prefix}/{device_id}/cmd"
        body = json.dumps(cmd_dict, ensure_ascii=False).encode("utf-8")
        delivered = []
        for label, cli in self._clients:
            if cli.connected:
                try:
                    cli.publish(topic, body)
                    delivered.append(label)
                except Exception as e:
                    print(f"[HP-MQTT][{label}] publish_command error: {e}")
        self.store.record_command(device_id, str(cmd_dict.get("action", "cmd")), cmd_dict, ",".join(delivered))
        return delivered


class HelpPostDemoDirector:
    """
    内置交互演示导演台：
    无真机在线时也可由评审/访客在公网页面一键完整演练全部核心功能：
    长按求助全状态机（Debounce -> Locate 先发求助中 -> 多志愿者 SMS -> 顺序语音轮询 -> 2号志愿者接通 -> 后台 GNSS 3D 跃迁补发）、
    误触取消、外部回拨 2 声自动接听、立柱倾倒/破坏防拆、夜间光敏照明联动。
    """

    DEMO_ID = "demo_park_post_03"

    def __init__(self, store):
        self.store = store
        self._lock = threading.Lock()
        self._running_thread = None
        self._stop_evt = threading.Event()
        self.active_scenario = "idle"
        self.step_note = "就绪"

    def seed_demo_post(self):
        cfg = hp_config.clone_default_config()
        cfg["device_id"] = self.DEMO_ID
        cfg["post_name"] = "中山公园东门无障碍长椅 03 号桩（演示桩）"
        cfg["post_zone"] = "长宁区中山公园东门无障碍步道"
        cfg["post_landmark"] = "东门无障碍通道西侧第 2 张长椅旁"
        self.store.upsert_post_state(
            self.DEMO_ID,
            {
                "post_name": cfg["post_name"],
                "post_zone": cfg["post_zone"],
                "post_landmark": cfg["post_landmark"],
                "fsm_state": hp_config.STATE_IDLE,
                "active_event_id": None,
                "call_state": "IDLE",
                "tamper_active": False,
                "tilt_deg": 0.4,
                "mag_g": 1.00,
                "lat": 31.221912,
                "lon": 121.416780,
                "loc_source": "site_fixed",
                "loc_source_cn": hp_geo.loc_source_cn("site_fixed"),
                "satellites": 0,
                "temp_c": 22.4,
                "humi_pct": 54.0,
                "lux_v": 1.18,
                "is_dark": False,
                "night_lamp_on": False,
                "voltage_v": 3.29,
                "battery_pct": 98,
                "voltage_source": "stm32_vbat",
                "rsrp": -86,
                "sinr": 16.5,
                "net_online": True,
                "mqtt_online": True,
                "active_broker": "demo_director",
                "ip": "10.6.30.103",
                "storage_media": "UFS",
                "offline_queue": 0,
                "mem_free": 108416,
                "capabilities": {
                    "voice_module": True,
                    "sms_module": True,
                    "lbs_module": True,
                    "gnss_started": True,
                    "audio_ready": True,
                },
                "config_snapshot": cfg,
            },
            is_demo=True,
        )
        self.store.record_heartbeat(
            self.DEMO_ID,
            {
                "voltage_v": 3.29, "battery_pct": 98, "rsrp": -86, "sinr": 16.5,
                "temp_c": 22.4, "humi_pct": 54.0, "lux_v": 1.18, "night_lamp_on": False,
                "tilt_deg": 0.4, "loc_source": "site_fixed", "storage_media": "UFS",
                "reason": "daily_health", "ts": int(time.time()),
            },
        )

    def _get_demo_cfg(self):
        ov = self.store.get_overview()
        for p in ov["posts"]:
            if p["device_id"] == self.DEMO_ID:
                return p.get("config") or hp_config.clone_default_config()
        return hp_config.clone_default_config()

    def _wait(self, sec):
        return self._stop_evt.wait(sec)

    def run_scenario(self, scenario):
        with self._lock:
            self._stop_evt.set()
            if self._running_thread and self._running_thread.is_alive():
                self._running_thread.join(timeout=1.5)
            self._stop_evt = threading.Event()
            self.active_scenario = scenario
            self.step_note = f"正在演练: {scenario}"
            t = threading.Thread(target=self._exec_scenario, args=(scenario,), daemon=True)
            self._running_thread = t
            t.start()
        return {"ok": True, "scenario": scenario}

    def _exec_scenario(self, scenario):
        self.seed_demo_post()
        cfg = self._get_demo_cfg()
        contacts = cfg.get("contacts") or hp_config.DEFAULT_CONFIG["contacts"]
        now = int(time.time())

        if scenario == "reset_demo":
            self.active_scenario = "idle"
            self.step_note = "演示桩已复位至待机守护态"
            return

        if scenario == "night_light_toggle":
            ov = self.store.get_overview()
            cur = next((p for p in ov["posts"] if p["device_id"] == self.DEMO_ID), {})
            to_dark = not bool(cur.get("is_dark"))
            self.store.upsert_post_state(
                self.DEMO_ID,
                {
                    "lux_v": 2.94 if to_dark else 1.12,
                    "is_dark": to_dark,
                    "night_lamp_on": to_dark,
                    "fsm_state": hp_config.STATE_IDLE,
                },
                is_demo=True,
            )
            self.step_note = "夜间暗环境(2.94V)：自动开启求助桩引导背光" if to_dark else "日间明亮(1.12V)：自动关闭夜间引导背光"
            self.active_scenario = "idle"
            return

        if scenario in ("tamper_tilt", "tamper_shock"):
            is_tilt = scenario == "tamper_tilt"
            eid = f"tamp_{self.DEMO_ID}_{now}"
            amap = hp_geo.build_amap_url(31.221912, 121.416780, label="HelpPost03")
            gmap = hp_geo.build_google_maps_url(31.221912, 121.416780)
            detail = {"tilt_deg": 46.8, "hold_s": 3.2} if is_tilt else {"shock_g": 4.15, "tilt_deg": 4.2}
            sms_recs = [
                {
                    "event_id": eid, "kind": "tamper", "name": c.get("name", ""), "phone": c.get("phone", ""),
                    "ok": True, "mode": "demo_sms_preview",
                    "text": f"[无障碍求助桩-设备异常] {cfg['post_name']} 检测到{'立柱倾倒 46.8°' if is_tilt else '剧烈撞击 4.15g'}，请运维核查。{amap}",
                    "ts": now,
                }
                for c in contacts[:2]
            ]
            self.store.record_help_or_tamper(
                self.DEMO_ID,
                {
                    "event_id": eid, "type": scenario, "post_name": cfg["post_name"],
                    "post_landmark": cfg["post_landmark"], "detail": detail,
                    "tilt_deg": detail["tilt_deg"], "shock_g": detail.get("shock_g", 1.02),
                    "lat": 31.221912, "lon": 121.416780, "amap_url": amap, "google_url": gmap,
                    "loc_source": "site_fixed", "voltage_v": 3.29, "sms_records": sms_recs, "ts": now,
                },
                default_type=scenario,
            )
            self.store.upsert_post_state(
                self.DEMO_ID,
                {"tamper_active": True, "tilt_deg": detail["tilt_deg"], "mag_g": detail.get("shock_g", 1.02), "fsm_state": hp_config.STATE_IDLE},
                is_demo=True,
            )
            self.step_note = "已上报立柱倾倒防拆告警（46.8°）" if is_tilt else "已上报立柱暴力撞击告警（4.15g）"
            self.active_scenario = "idle"
            return

        if scenario == "volunteer_callback":
            vol = contacts[0] if contacts else {"name": "陈阿姨（社区网格员）", "phone": "13800138001"}
            eid = f"cb_{self.DEMO_ID}_{now}"
            self.step_note = f"志愿者 {vol['name']} 正在回拨求助桩，响铃第 1 声..."
            self.store.upsert_post_state(
                self.DEMO_ID,
                {"fsm_state": hp_config.STATE_IDLE, "call_state": "INCOMING", "current_phone": vol["phone"]},
                is_demo=True,
            )
            self.store.record_comm_payload(
                self.DEMO_ID,
                {"event_id": eid, "channel": "voice", "record": {"action": "incoming_ring", "name": vol["name"], "phone": vol["phone"], "rings": 1, "ok": True, "text": "外部志愿者回拨振铃第 1 次", "ts": now}},
            )
            if self._wait(1.2):
                return
            self.step_note = "振铃满 2 声 -> 自动调用 voice.answer() 接通免提双向语音对讲"
            self.store.record_comm_payload(
                self.DEMO_ID,
                {"event_id": eid, "channel": "voice", "record": {"action": "callback_answered", "name": vol["name"], "phone": vol["phone"], "rings": 2, "ok": True, "mode": "auto_answer_intercom", "text": "响铃 2 次自动接听，已开启免提对讲，可听现场环境声并对话", "ts": now + 2}},
            )
            self.store.upsert_post_state(
                self.DEMO_ID,
                {"fsm_state": hp_config.STATE_IN_CALL, "call_state": "CONNECT", "current_phone": vol["phone"]},
                is_demo=True,
            )
            self.active_scenario = "idle"
            return

        if scenario == "false_trigger_cancel":
            eid = f"help_{self.DEMO_ID}_{now}"
            self.step_note = "DEBOUNCE：长按 2 秒触发求助"
            self.store.upsert_post_state(self.DEMO_ID, {"fsm_state": hp_config.STATE_DEBOUNCE}, is_demo=True)
            if self._wait(1.0):
                return
            amap = hp_geo.build_amap_url(31.221912, 121.416780, label="HelpPost03")
            self.store.record_help_or_tamper(
                self.DEMO_ID,
                {
                    "event_id": eid, "type": "help_request", "trigger": "button_hold",
                    "post_name": cfg["post_name"], "post_landmark": cfg["post_landmark"],
                    "lat": 31.221912, "lon": 121.416780, "amap_url": amap,
                    "loc_source": "site_fixed", "temp_c": 22.4, "humi_pct": 54.0, "voltage_v": 3.29, "ts": now,
                },
            )
            self.store.upsert_post_state(self.DEMO_ID, {"fsm_state": hp_config.STATE_LOCATE, "active_event_id": eid}, is_demo=True)
            self.step_note = "LOCATE：用户 3 秒内按下绿色取消键撤回误触..."
            if self._wait(1.6):
                return
            cancel_sms = [
                {
                    "event_id": eid, "kind": "help_cancel", "name": c.get("name", ""), "phone": c.get("phone", ""),
                    "ok": True, "mode": "demo_sms_preview",
                    "text": f"[无障碍求助-误触取消] {cfg['post_name']} 现场已按取消键撤回求助，无需出勤。",
                    "ts": now + 3,
                }
                for c in contacts[:2]
            ]
            self.store.record_help_or_tamper(
                self.DEMO_ID,
                {"event_id": eid, "type": "help_cancelled", "reason": "cancel_button", "sms_records": cancel_sms, "ts": now + 3},
            )
            self.step_note = "已撤回误触并向志愿者补发取消短信，恢复待机"
            self.active_scenario = "idle"
            return

        # 默认核心完整演练: help_full_cycle
        eid = f"help_{self.DEMO_ID}_{now}"
        self.step_note = "1/6 DEBOUNCE：长按防水大按钮 2 秒防误触确认中..."
        self.store.upsert_post_state(self.DEMO_ID, {"fsm_state": hp_config.STATE_DEBOUNCE, "active_event_id": eid}, is_demo=True)
        if self._wait(1.0):
            return

        self.step_note = "2/6 LOCATE：短超时 4 秒快速搜星，先携带固定桩位坐标发「求助中」防冷启动卡死"
        self.store.upsert_post_state(self.DEMO_ID, {"fsm_state": hp_config.STATE_LOCATE, "active_event_id": eid}, is_demo=True)
        if self._wait(1.1):
            return

        init_lat, init_lon = 31.221912, 121.416780
        amap_init = hp_geo.build_amap_url(init_lat, init_lon, label="HelpPost03")
        gmap_init = hp_geo.build_google_maps_url(init_lat, init_lon)
        sms_init = [
            {
                "event_id": eid, "kind": "help_initial", "name": c.get("name", ""), "role": c.get("role", ""),
                "phone": c.get("phone", ""), "ok": True, "mode": "demo_sms_preview",
                "text": f"[无障碍求助中] {cfg['post_name']}({cfg['post_landmark']}) 现场22.4C 定位[固定桩位描述]: {amap_init}",
                "ts": now + 2,
            }
            for c in contacts if c.get("sms", True)
        ]
        self.step_note = f"3/6 SMS_BROADCAST：已向 {len(sms_init)} 位社区志愿者并发求助短信（含高德/Google 地图链接）"
        self.store.record_help_or_tamper(
            self.DEMO_ID,
            {
                "event_id": eid, "type": "help_request", "trigger": "button_hold",
                "post_name": cfg["post_name"], "post_landmark": cfg["post_landmark"],
                "lat": init_lat, "lon": init_lon, "amap_url": amap_init, "google_url": gmap_init,
                "loc_source": "site_fixed", "loc_source_cn": hp_geo.loc_source_cn("site_fixed"),
                "temp_c": 22.4, "humi_pct": 54.0, "voltage_v": 3.29, "rsrp": -86, "sinr": 16.5,
                "tilt_deg": 0.4, "sms_records": sms_init, "ts": now + 2,
            },
        )
        self.store.upsert_post_state(
            self.DEMO_ID,
            {"fsm_state": hp_config.STATE_SMS_BROADCAST, "active_event_id": eid},
            is_demo=True,
        )
        if self._wait(1.3):
            return

        # 4/6 CallRoundRobin: 1号未接听 -> 自动转拨2号接通
        c1 = contacts[0] if len(contacts) >= 1 else {"name": "陈阿姨", "phone": "13800138001"}
        c2 = contacts[1] if len(contacts) >= 2 else c1
        self.step_note = f"4/6 CALL_ROUND_ROBIN：顺序拨打第 1 位志愿者 {c1['name']}（响铃超时未接，自动转下一位）"
        self.store.upsert_post_state(
            self.DEMO_ID,
            {"fsm_state": hp_config.STATE_CALL_ROUND_ROBIN, "active_event_id": eid, "call_state": "ALERTING", "current_phone": c1["phone"]},
            is_demo=True,
        )
        self.store.record_comm_payload(
            self.DEMO_ID,
            {"event_id": eid, "channel": "voice", "record": {"action": "dial", "idx": 1, "total": len(contacts), "name": c1["name"], "phone": c1["phone"], "ok": False, "mode": "round_robin_timeout", "text": "响铃超时无人接听，自动挂断轮询下一位志愿者", "ts": now + 4}},
        )
        if self._wait(1.6):
            return

        self.step_note = f"5/6 IN_CALL：已自动轮询拨通第 2 位志愿者 {c2['name']}，开启免提双向对讲！"
        self.store.record_comm_payload(
            self.DEMO_ID,
            {"event_id": eid, "channel": "voice", "record": {"action": "connected", "idx": 2, "total": len(contacts), "name": c2["name"], "phone": c2["phone"], "ok": True, "mode": "round_robin_connected", "text": "第 2 位志愿者已接听，停止后续轮询，进入双向免提对讲", "ts": now + 6}},
        )
        self.store.upsert_post_state(
            self.DEMO_ID,
            {"fsm_state": hp_config.STATE_IN_CALL, "active_event_id": eid, "call_state": "CONNECT", "current_phone": c2["phone"]},
            is_demo=True,
        )
        if self._wait(1.6):
            return

        # 6/6 GNSS 后台冷启动 3D 锁星精准坐标补发
        gnss_lat, gnss_lon = 31.222345, 121.417195
        amap_live = hp_geo.build_amap_url(gnss_lat, gnss_lon, label="HelpPost03")
        gmap_live = hp_geo.build_google_maps_url(gnss_lat, gnss_lon)
        fu_sms = [
            {
                "event_id": eid, "kind": "help_followup", "name": c2["name"], "phone": c2["phone"],
                "ok": True, "mode": "demo_sms_preview",
                "text": f"[无障碍求助-精准坐标补发] {cfg['post_name']} 已锁定3D卫星位置(9星): {amap_live}",
                "ts": now + 8,
            }
        ]
        self.store.record_location_followup(
            self.DEMO_ID,
            {
                "event_id": eid, "lat": gnss_lat, "lon": gnss_lon,
                "amap_url": amap_live, "google_url": gmap_live,
                "loc_source": "gnss_live", "loc_source_cn": hp_geo.loc_source_cn("gnss_live"),
                "satellites": 9, "hdop": 0.9, "location_age_s": 0,
                "sms_records": fu_sms, "ts": now + 8,
            },
        )
        self.step_note = "6/6 后台 GNSS 3D 锁星（9 颗星）完成精准坐标补发，地图已更新跃迁轨迹，请点击「受理签收」或「结案」完成闭环"
        self.active_scenario = "idle"


def make_handler(store, bridge, director, public_url=""):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_json(self, obj, status=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path, content_type=None):
            if not os.path.isfile(path):
                self._send_json({"error": "not_found"}, status=404)
                return
            with open(path, "rb") as f:
                raw = f.read()
            ctype = content_type or mimetypes.guess_type(path)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-cache" if path.endswith(".html") else "public, max-age=86400")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self):
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send_json({"ok": False, "error": "Content-Type must be application/json"}, status=415)
                return None
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json({"ok": False, "error": "invalid Content-Length"}, status=400)
                return None
            if length < 0 or length > 65536:
                self._send_json({"ok": False, "error": "request body too large"}, status=413)
                return None
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                val = json.loads(raw.decode("utf-8"))
            except Exception as e:
                self._send_json({"ok": False, "error": f"invalid json: {e}"}, status=400)
                return None
            if not isinstance(val, dict):
                self._send_json({"ok": False, "error": "JSON object required"}, status=400)
                return None
            return val

        def do_OPTIONS(self):
            self.send_response(405)
            self.send_header("Allow", "GET, HEAD, POST")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_HEAD(self):
            path = urlparse(self.path).path
            if path in ("/", "/index.html", "/help_post.html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                return
            if path == "/api/health":
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self):
            path = urlparse(self.path).path
            if path in ("/", "/index.html", "/help_post.html"):
                self._send_file(WEB_HTML_PATH, "text/html")
                return
            if path.startswith("/vendor/"):
                rel = os.path.normpath(path[len("/vendor/"):]).lstrip("/\\")
                if ".." not in rel:
                    self._send_file(os.path.join(VENDOR_DIR, rel))
                    return
            if path == "/api/health":
                ov = store.get_overview()
                self._send_json(
                    {
                        "status": "ok",
                        "service": "quectel-help-post",
                        "public_url": public_url,
                        "mqtt": bridge.mqtt_status,
                        "summary": ov["summary"],
                        "server_time": ov["server_time"],
                    }
                )
                return
            if path == "/api/overview":
                ov = store.get_overview()
                ov["mqtt"] = bridge.mqtt_status
                ov["public_url"] = public_url
                ov["demo"] = {
                    "active_scenario": director.active_scenario,
                    "step_note": director.step_note,
                }
                self._send_json(ov)
                return
            self._send_json({"error": "not_found", "path": path}, status=404)

        def do_POST(self):
            path = urlparse(self.path).path
            body = self._read_json_body()
            if body is None:
                return
            parts = [p for p in path.split("/") if p]

            # /api/incidents/<id>/<action>
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "incidents":
                try:
                    inc_id = int(parts[2])
                except ValueError:
                    self._send_json({"error": "invalid_id"}, status=400)
                    return
                act = parts[3]
                if act == "ack":
                    op = str(body.get("operator") or "社区值班网格员").strip()
                    note = str(body.get("voice_note") or "").strip()
                    inc = store.ack_incident(inc_id, operator=op)
                    if not inc:
                        self._send_json({"error": "incident_not_found"}, status=404)
                        return
                    delivered = bridge.publish_command(
                        inc["device_id"],
                        {"action": "ack_help", "event_id": inc["event_id"], "operator": op, "voice_note": note},
                    )
                    self._send_json({"ok": True, "incident": inc, "delivered_brokers": delivered})
                    return
                if act == "resolve":
                    op = str(body.get("operator") or "社区值班网格员").strip()
                    note = str(body.get("note") or "志愿者已到场妥善协助").strip()
                    inc = store.resolve_incident(inc_id, operator=op, note=note)
                    if not inc:
                        self._send_json({"error": "incident_not_found"}, status=404)
                        return
                    delivered = bridge.publish_command(
                        inc["device_id"],
                        {"action": "resolve_help", "event_id": inc["event_id"], "operator": op, "note": note},
                    )
                    self._send_json({"ok": True, "incident": inc, "delivered_brokers": delivered})
                    return
                if act == "cancel":
                    reason = str(body.get("reason") or "dispatch_cancel").strip()
                    inc = store.cancel_incident(inc_id, reason=reason)
                    if not inc:
                        self._send_json({"error": "incident_not_found"}, status=404)
                        return
                    delivered = bridge.publish_command(
                        inc["device_id"],
                        {"action": "cancel_help", "event_id": inc["event_id"], "reason": reason},
                    )
                    self._send_json({"ok": True, "incident": inc, "delivered_brokers": delivered})
                    return

            # /api/posts/<device_id>/<action>
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "posts":
                dev_id = parts[2]
                act = parts[3]
                if act == "contacts":
                    contacts = hp_config.sanitize_contacts(body.get("contacts", []))
                    merged = store.update_post_config_local(dev_id, {"contacts": contacts})
                    delivered = bridge.publish_command(dev_id, {"action": "update_contacts", "contacts": merged["contacts"]})
                    self._send_json({"ok": True, "contacts": merged["contacts"], "delivered_brokers": delivered})
                    return
                if act == "config":
                    merged = store.update_post_config_local(dev_id, body)
                    delivered = bridge.publish_command(dev_id, {"action": "update_config", "config": merged})
                    self._send_json({"ok": True, "config": merged, "delivered_brokers": delivered})
                    return
                if act == "announce":
                    text = str(body.get("text") or "").strip()
                    if not text:
                        self._send_json({"error": "empty_text"}, status=400)
                        return
                    delivered = bridge.publish_command(dev_id, {"action": "tts_announce", "text": text})
                    store.record_comm_payload(
                        dev_id,
                        {"event_id": "", "channel": "voice", "record": {"action": "tts_announce", "name": "调度台远程喊话", "phone": dev_id, "mode": "remote_tts", "ok": True, "text": text}},
                    )
                    self._send_json({"ok": True, "delivered_brokers": delivered})
                    return
                if act == "calibrate":
                    delivered = bridge.publish_command(dev_id, {"action": "calibrate_tilt"})
                    self._send_json({"ok": True, "delivered_brokers": delivered})
                    return
                if act == "ping":
                    delivered = bridge.publish_command(dev_id, {"action": "ping_test"})
                    self._send_json({"ok": True, "delivered_brokers": delivered})
                    return
                if act == "hangup":
                    delivered = bridge.publish_command(dev_id, {"action": "hangup_call"})
                    self._send_json({"ok": True, "delivered_brokers": delivered})
                    return
                if act == "simulate_help":
                    delivered = bridge.publish_command(dev_id, {"action": "simulate_help"})
                    self._send_json({"ok": True, "delivered_brokers": delivered})
                    return

            # /api/demo/scenario
            if path == "/api/demo/scenario":
                sc = str(body.get("scenario") or "help_full_cycle").strip()
                if sc not in ("help_full_cycle", "false_trigger_cancel", "volunteer_callback", "tamper_tilt", "tamper_shock", "night_light_toggle", "reset_demo"):
                    self._send_json({"error": "unknown_scenario"}, status=400)
                    return
                self._send_json(director.run_scenario(sc))
                return

            # /api/settings/webhook
            if path == "/api/settings/webhook":
                url = str(body.get("webhook_url") or "").strip()
                if url and not approved_url(url):
                    self._send_json({"error": "webhook_not_approved"}, status=400)
                    return
                store.set_setting("grid_webhook_url", url)
                self._send_json({"ok": True, "webhook_configured": bool(url)})
                return

            self._send_json({"error": "not_found", "path": path}, status=404)

    return Handler


def create_server(
    host="127.0.0.1",
    port=8092,
    broker="127.0.0.1",
    mqtt_port=1883,
    extra_brokers=None,
    topic_prefix="uniknect/help_post",
    db_path=None,
    enable_mqtt=True,
    seed_demo=False,
    public_url="",
):
    if db_path is None:
        db_path = os.path.join(SERVER_DIR, "help_post.db")
    store = HelpPostStore(db_path)
    bridge = HelpPostMQTTBridge(
        store=store,
        broker=broker,
        port=mqtt_port,
        topic_prefix=topic_prefix,
        enable_mqtt=enable_mqtt,
        extra_brokers=extra_brokers,
    )
    director = HelpPostDemoDirector(store)
    if seed_demo:
        director.seed_demo_post()
    bridge.start()
    httpd = ThreadingHTTPServer((host, int(port)), make_handler(store, bridge, director, public_url=public_url))
    return httpd, store, bridge, director


def main():
    parser = argparse.ArgumentParser(description="社区无障碍求助按钮调度台后端服务器")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8092)
    parser.add_argument("--broker", default="broker.emqx.io")
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument("--extra-broker", action="append", default=[])
    parser.add_argument("--topic-prefix", default="uniknect/help_post")
    parser.add_argument("--db", default=os.path.join(SERVER_DIR, "help_post.db"))
    parser.add_argument("--no-mqtt", action="store_true")
    parser.add_argument("--seed-demo", action="store_true")
    parser.add_argument("--public-url", default="")
    args = parser.parse_args()

    httpd, store, bridge, _ = create_server(
        host=args.host,
        port=args.port,
        broker=args.broker,
        mqtt_port=args.mqtt_port,
        extra_brokers=args.extra_broker,
        topic_prefix=args.topic_prefix,
        db_path=args.db,
        enable_mqtt=not args.no_mqtt,
        seed_demo=args.seed_demo,
        public_url=args.public_url,
    )
    print(f"[HELP-POST-SRV] Listening on http://{args.host}:{args.port} (db={args.db}, mqtt={not args.no_mqtt})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[HELP-POST-SRV] Shutting down...")
    finally:
        httpd.shutdown()
        httpd.server_close()
        bridge.stop()
        store.close()


if __name__ == "__main__":
    main()
