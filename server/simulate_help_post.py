# simulate_help_post.py - 无硬件虚拟社区无障碍求助桩仿真器（直接复用设备端真实 HelpPostApp 状态机）

import argparse
import os
import sys
import tempfile
import threading
import time

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(SERVER_DIR, ".."))
MP_HP_DIR = os.path.join(ROOT_DIR, "micropython", "help_post")
for p in (SERVER_DIR, MP_HP_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import hp_clock
import hp_config
from hp_app import HelpPostApp
from hp_comms import CellularMQTTLink, HelpCallSmsEngine, LocationTracker
from hp_feedback import HelpPostFeedback
from hp_sensors import HelpPostSensors
from hp_storage import HelpPostStorage
from mqtt_lite import MQTTLiteClient


class SimNetwork:
    def init(self):
        return True

    def query_usim(self):
        return True

    def attach(self):
        return True

    def is_connected(self):
        return True

    def get_ip(self):
        return "10.88.20.12"

    def get_signal(self):
        return (-85, 79)  # RSRP -85 dBm, SINR +16.0 dB

    def deinit(self):
        pass


class SimMQTTAdapter:
    def __init__(self, client_id, server, port=1883, user=None, password=None, keepalive=45):
        self._cli = MQTTLiteClient(client_id=client_id, host=server, port=port, username=user, password=password, keepalive=keepalive)
        self._cb = None
        self._inbox = []
        self._lock = threading.Lock()

    def set_callback(self, cb):
        self._cb = cb

        def _on_msg(topic, payload):
            with self._lock:
                self._inbox.append((topic.encode("utf-8"), payload))

        self._cli.on_message = _on_msg

    def connect(self):
        self._cli.connect()

    def subscribe(self, topic):
        self._cli.subscribe(topic.decode("utf-8") if isinstance(topic, bytes) else topic)

    def publish(self, topic, msg, qos=0):
        t = topic.decode("utf-8") if isinstance(topic, bytes) else topic
        if not self._cli.publish(t, msg):
            raise OSError("mqtt publish failed")

    def check_msg(self):
        self._cli.poll_once(timeout=0.02)
        while True:
            with self._lock:
                if not self._inbox:
                    break
                t, m = self._inbox.pop(0)
            if self._cb:
                self._cb(t, m)

    def disconnect(self):
        self._cli.stop()


class SimVoice:
    DIR_MO = 0
    DIR_MT = 1
    STATE_CONNECT = 3
    STATE_INCOMING = 4
    STATE_END = 6
    STATE_ALERTING = 7

    def __init__(self):
        self.cb = None
        self.call_num = ""

    def init(self, cb):
        self.cb = cb
        return True

    def dial(self, phone):
        self.call_num = phone
        print(f"[SIM-VOICE] 正在呼出 -> {phone}")
        if self.cb:
            self.cb(1, self.DIR_MO, self.STATE_ALERTING, phone)
        return True

    def answer(self):
        print(f"[SIM-VOICE] 自动接听外部回拨 -> {self.call_num}")
        if self.cb:
            self.cb(1, self.DIR_MT, self.STATE_CONNECT, self.call_num)
        return True

    def hangup(self):
        print(f"[SIM-VOICE] 挂断通话 -> {self.call_num}")
        if self.cb:
            self.cb(1, self.DIR_MO, self.STATE_END, self.call_num)

    def deinit(self):
        pass


class SimSMS:
    def send(self, phone, text):
        print(f"[SIM-SMS] -> {phone}: {text}")
        return True

    def deinit(self):
        pass


def main():
    parser = argparse.ArgumentParser(description="社区无障碍求助桩终端虚拟仿真器")
    parser.add_argument("--device-id", default="sim_help_post_01")
    parser.add_argument("--broker", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=1883)
    args = parser.parse_args()

    tmp_dir = tempfile.mkdtemp(prefix="hp_sim_")
    cfg = hp_config.clone_default_config()
    cfg["device_id"] = args.device_id
    cfg["mqtt_broker"] = args.broker
    cfg["mqtt_port"] = args.port
    cfg["enable_real_sms"] = True
    cfg["enable_real_voice"] = True

    storage = HelpPostStorage(flash_dir=tmp_dir)
    sensors = HelpPostSensors(cfg)
    sensors.last_temp = 23.6
    sensors.last_humi = 52.0
    sensors.last_lux_v = 1.15
    feedback = HelpPostFeedback(cfg)
    locator = LocationTracker(storage, cfg)
    sim_voice = SimVoice()
    comms = HelpCallSmsEngine(sms_cls=SimSMS, voice_cls=lambda: sim_voice)
    link = CellularMQTTLink(cfg, net_cls=SimNetwork, mqtt_cls=SimMQTTAdapter)

    app = HelpPostApp(
        storage=storage, sensors=sensors, feedback=feedback,
        locator=locator, comms=comms, link=link, config_override=cfg,
    )
    app.boot()
    print("\n=== 虚拟社区无障碍求助桩已上线 ===")
    print("输入命令并回车: [h]触发求助  [c]取消误触  [g]注入3D GNSS锁星  [b]志愿者回拨2声自动接听  [t]模拟立柱倾倒  [n]切换昼夜光照  [q]退出\n")

    running = True

    def _loop():
        last_slow = hp_clock.ticks_ms()
        while running:
            now = hp_clock.ticks_ms()
            app.step_fast(now)
            if hp_clock.ticks_diff(now, last_slow) >= 250:
                last_slow = now
                app.step_slow(now)
            time.sleep(0.05)

    th = threading.Thread(target=_loop, daemon=True)
    th.start()
    try:
        while True:
            cmd = input("sim> ").strip().lower()
            if cmd == "h":
                app.start_help_flow(trigger="sim_button_hold")
            elif cmd == "c":
                app.cancel_active_help(reason="sim_cancel_button")
            elif cmd == "g":
                app.locator.update_fix(31.222345, 121.417195, source="gnss_live", satellites=9, hdop=0.9)
                print("[SIM] 已注入新鲜 3D GNSS 坐标 (31.222345, 121.417195)")
            elif cmd == "b":
                if sim_voice.cb:
                    sim_voice.call_num = "13800138001"
                    sim_voice.cb(1, SimVoice.DIR_MT, SimVoice.STATE_INCOMING, "13800138001")
                    time.sleep(0.3)
                    sim_voice.cb(1, SimVoice.DIR_MT, SimVoice.STATE_INCOMING, "13800138001")
            elif cmd == "t":
                app.trigger_tamper_alarm("tamper_tilt", {"tilt_deg": 48.0, "hold_s": 3.1})
            elif cmd == "n":
                sensors.last_lux_v = 2.95 if (sensors.last_lux_v or 1.0) < 2.0 else 1.15
                app._apply_night_lighting(force=True)
            elif cmd == "q":
                break
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        running = False
        app.deinit()


if __name__ == "__main__":
    main()
