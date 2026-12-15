# hp_app.py - 社区无障碍求助按钮主控有限状态机
# 完整实现: IDLE -> DEBOUNCE -> LOCATE(短超时) -> SMS_BROADCAST -> CALL_ROUND_ROBIN -> IN_CALL / WAIT_ACK / CANCELLED

import gc
import hp_clock
import hp_config
import hp_geo
from hp_comms import CellularMQTTLink, HelpCallSmsEngine, LocationTracker
from hp_feedback import HelpPostFeedback
from hp_sensors import HelpPostSensors
from hp_storage import HelpPostStorage


class HelpPostApp:
    """UniKnect Gen1 Pro 社区无障碍求助桩核心业务状态机。"""

    def __init__(
        self,
        storage=None,
        sensors=None,
        feedback=None,
        locator=None,
        comms=None,
        link=None,
        config_override=None,
    ):
        self.storage = storage or HelpPostStorage()
        cfg = hp_config.clone_default_config()
        saved = self.storage.load_config()
        if saved:
            cfg = hp_config.merge_and_validate_config(cfg, saved)
        if config_override:
            cfg = hp_config.merge_and_validate_config(cfg, config_override)
        self.cfg = cfg

        baseline = self.storage.load_tilt_baseline()
        self.sensors = sensors or HelpPostSensors(self.cfg, baseline=baseline)
        self.feedback = feedback or HelpPostFeedback(self.cfg)
        self.locator = locator or LocationTracker(self.storage, self.cfg)
        self.comms = comms or HelpCallSmsEngine()
        self.link = link or CellularMQTTLink(self.cfg)
        self.link.on_command = self.handle_command

        self.fsm_state = hp_config.STATE_IDLE
        self.fsm_entered_ms = hp_clock.ticks_ms()
        self.active_event_id = None
        self.active_incident_ts = None
        self.active_trigger = None
        self.active_acked = False
        self.active_acked_by = ""
        self.cancel_deadline_ms = 0
        self.locate_deadline_ms = 0
        self.tamper_active = False
        self.clock_synced = False
        self.help_count_today = 0
        self.cancel_count_today = 0
        self.tamper_count_today = 0
        self._stat_day = ""

        # 定时节拍器
        self._last_slow_ms = 0
        self._last_light_ms = 0
        self._last_hb_ms = 0
        self._last_gnss_bg_ms = 0
        self._last_queue_flush_ms = 0
        self._queue_backoff_ms = 3000
        self._last_mqtt_retry_ms = 0
        self._running = True

    def _new_event_id(self, prefix="help"):
        seq = self.storage.next_seq()
        return "%s_%s_%05d_%d" % (prefix, self.cfg["device_id"], seq, hp_clock.unix_now())

    def _roll_daily_counters(self):
        day = hp_clock.format_local_day()
        if day != self._stat_day:
            self._stat_day = day
            self.help_count_today = 0
            self.cancel_count_today = 0
            self.tamper_count_today = 0

    def _set_state(self, new_state, reason="", now_ms=None):
        if now_ms is None:
            now_ms = hp_clock.ticks_ms()
        prev = self.fsm_state
        self.fsm_state = new_state
        self.fsm_entered_ms = now_ms
        if prev != new_state:
            print("[FSM] %s -> %s (%s)" % (prev, new_state, reason))
            self.storage.append_blackbox_event(
                {
                    "kind": "fsm",
                    "from": prev,
                    "to": new_state,
                    "reason": reason,
                    "event_id": self.active_event_id,
                    "ts": hp_clock.unix_now(),
                }
            )

    def boot(self):
        try:
            from quectel import Log
            Log().set_level(Log.NONE)
        except Exception:
            pass

        self.feedback.init_audio()
        self.comms.init_voice_listener()
        self.sensors.read_accel_ms2()
        self.sensors.read_environment()
        self.sensors.read_power()
        self._apply_night_lighting(force=True)

        if self.link.init_network():
            ok, _ = hp_clock.sync_rtc_via_http()
            self.clock_synced = bool(ok or hp_clock.is_clock_valid())
            self.link.read_rf_metrics()
            self.link.ensure_mqtt()

        if self.cfg.get("enable_gnss", True):
            self.locator.start()
            self.locator.poll_gnss_once(label=self.cfg["device_id"])

        self._roll_daily_counters()
        self.feedback.speak_prompt("boot_ready", interrupt=True)
        self.publish_state(reason="boot")
        self.publish_heartbeat(reason="boot")
        now = hp_clock.ticks_ms()
        self._last_hb_ms = now
        self._last_slow_ms = now
        self._last_light_ms = now
        self._last_gnss_bg_ms = now

    def _apply_night_lighting(self, force=False):
        env = self.sensors.read_environment()
        is_dark, changed = self.sensors.light.update(env.get("lux_v"))
        if changed or force:
            self.feedback.set_night_mode(is_dark, lamp_enabled=self.cfg.get("night_light_enabled", True))
            if changed:
                self.publish_state(reason="night_light_toggle")

    def _emit_or_queue(self, kind, payload):
        self.storage.append_blackbox_event({"kind": kind, "payload": payload, "ts": hp_clock.unix_now()})
        if self.link.publish_json(kind, payload):
            return True
        q_copy = dict(payload)
        q_copy["queued_retry"] = True
        self.storage.enqueue_event(kind, q_copy)
        print("[HELP-POST] Offline -> queued %s (%s)" % (kind, payload.get("event_id", "")))
        return False

    def start_help_flow(self, trigger="button_hold", now_ms=None):
        """大按键长按确认通过后，正式进入 LOCATE 短超时定位阶段。"""
        if now_ms is None:
            now_ms = hp_clock.ticks_ms()
        if self.fsm_state in (
            hp_config.STATE_LOCATE,
            hp_config.STATE_SMS_BROADCAST,
            hp_config.STATE_CALL_ROUND_ROBIN,
            hp_config.STATE_IN_CALL,
        ):
            return self.active_event_id

        self._roll_daily_counters()
        self.help_count_today += 1
        self.active_event_id = self._new_event_id("help")
        self.active_incident_ts = hp_clock.unix_now()
        self.active_trigger = trigger
        self.active_acked = False
        self.active_acked_by = ""
        self.cancel_deadline_ms = now_ms + int(self.cfg.get("cancel_window_s", 5)) * 1000
        self.locate_deadline_ms = now_ms + int(self.cfg.get("locate_timeout_s", 4)) * 1000

        self._set_state(hp_config.STATE_LOCATE, reason=trigger, now_ms=now_ms)
        self.feedback.speak_prompt("help_confirmed", interrupt=True, urgent=True)
        self.publish_state(reason="locate_started")

        # 立即尝一次非阻塞 GNSS，若已热锁星则无需等短超时
        gnss_now = self.locator.poll_gnss_once(label=self.cfg["device_id"])
        if gnss_now is not None:
            self._finish_locate_and_dispatch(now_ms=now_ms)
        return self.active_event_id

    def _finish_locate_and_dispatch(self, now_ms=None):
        """短超时结束（或已获得实时 GNSS）-> 立刻发“求助中”与多志愿者 SMS -> 顺序语音轮询。"""
        if now_ms is None:
            now_ms = hp_clock.ticks_ms()
        if self.fsm_state != hp_config.STATE_LOCATE or not self.active_event_id:
            return

        loc = self.locator.get_snapshot(self.cfg)
        env = self.sensors.read_environment()
        pwr = self.sensors.read_power()
        rsrp, sinr = self.link.read_rf_metrics()

        self._set_state(hp_config.STATE_SMS_BROADCAST, reason=loc.get("loc_source", "site_fixed"), now_ms=now_ms)

        sms_results = []
        if self.cfg.get("enable_sms", True):
            sms_results = self.comms.broadcast_sms(
                self.cfg, self.active_event_id, loc, env_data=env, kind="help_initial"
            )

        payload = {
            "event_id": self.active_event_id,
            "device_id": self.cfg["device_id"],
            "post_name": self.cfg["post_name"],
            "post_zone": self.cfg["post_zone"],
            "post_landmark": self.cfg["post_landmark"],
            "type": "help_request",
            "trigger": self.active_trigger or "button_hold",
            "fsm_state": self.fsm_state,
            "ts": self.active_incident_ts or hp_clock.unix_now(),
            "local_time": hp_clock.format_local_datetime(self.active_incident_ts),
            "lat": loc.get("lat"),
            "lon": loc.get("lon"),
            "gcj_lat": loc.get("gcj_lat"),
            "gcj_lon": loc.get("gcj_lon"),
            "amap_url": loc.get("amap_url"),
            "google_url": loc.get("google_url"),
            "loc_source": loc.get("loc_source"),
            "loc_source_cn": loc.get("loc_source_cn"),
            "location_age_s": loc.get("location_age_s"),
            "satellites": loc.get("satellites", 0),
            "temp_c": env.get("temp_c"),
            "humi_pct": env.get("humi_pct"),
            "lux_v": env.get("lux_v"),
            "night_lamp_on": self.feedback.night_lamp_on,
            "voltage_v": pwr.get("voltage_v"),
            "battery_pct": pwr.get("battery_pct"),
            "voltage_source": pwr.get("voltage_source"),
            "rsrp": rsrp,
            "sinr": sinr,
            "tilt_deg": self.sensors.integrity.last_tilt_deg,
            "sms_records": sms_results,
            "language_mode": self.cfg.get("language_mode", "zh"),
            "demo_disclaimer": "原理验证原型，非认证求救产品，不可替代110/120",
        }
        self._emit_or_queue("help", payload)
        if sms_results:
            self.feedback.speak_prompt("sms_sent", interrupt=False, urgent=True)

        # 若尚未拿到实时 3D GNSS，启动后台 90s 非阻塞补发追踪窗口
        if loc.get("loc_source") != "gnss_live":
            self.locator.begin_followup(
                self.active_event_id,
                timeout_s=self.cfg.get("gnss_followup_timeout_s", 90),
                now_ms=now_ms,
            )

        # 进入多志愿者顺序语音呼叫轮询（CallRoundRobin）
        if self.cfg.get("enable_voice_round_robin", True) and (self.cfg.get("contacts") or []):
            self._set_state(hp_config.STATE_CALL_ROUND_ROBIN, reason="start_round_robin", now_ms=now_ms)
            dial_rec = self.comms.start_round_robin_call(self.cfg, self.active_event_id, now_ms=now_ms)
            if dial_rec:
                self._emit_or_queue("call_log", {"event_id": self.active_event_id, "channel": "voice", "record": dial_rec})
                if dial_rec.get("ok"):
                    self.feedback.speak_prompt("dialing", interrupt=False, urgent=True)
                elif self.comms.call_state in ("EXHAUSTED", "IDLE"):
                    self._set_state(hp_config.STATE_WAIT_ACK, reason=dial_rec.get("mode", "voice_fallback"), now_ms=now_ms)
                    self.feedback.speak_prompt("wait_ack", interrupt=False, urgent=True)
        else:
            self._set_state(hp_config.STATE_WAIT_ACK, reason="voice_disabled", now_ms=now_ms)
            self.feedback.speak_prompt("wait_ack", interrupt=False, urgent=True)

        self.publish_state(reason="help_dispatched")

    def cancel_active_help(self, reason="user_cancel", now_ms=None):
        """误触取消：停止语音轮询与定位补发，播报取消语音，并通知志愿者与调度台。"""
        if now_ms is None:
            now_ms = hp_clock.ticks_ms()
        if self.fsm_state == hp_config.STATE_IDLE:
            return False

        eid = self.active_event_id
        self.comms.hangup_and_stop(reason=reason)
        self.locator.stop_followup()
        self._roll_daily_counters()
        self.cancel_count_today += 1
        self._set_state(hp_config.STATE_CANCELLED, reason=reason, now_ms=now_ms)
        self.feedback.speak_prompt("cancelled", interrupt=True)

        if eid:
            loc = self.locator.get_snapshot(self.cfg)
            cancel_sms = []
            if self.cfg.get("enable_sms", True) and self.cfg.get("sms_on_cancel", True):
                cancel_sms = self.comms.broadcast_sms(self.cfg, eid, loc, kind="help_cancel")
            self._emit_or_queue(
                "help",
                {
                    "event_id": eid,
                    "device_id": self.cfg["device_id"],
                    "post_name": self.cfg["post_name"],
                    "type": "help_cancelled",
                    "reason": reason,
                    "ts": hp_clock.unix_now(),
                    "local_time": hp_clock.format_local_datetime(),
                    "sms_records": cancel_sms,
                },
            )
        self.active_event_id = None
        self.active_acked = False
        self._set_state(hp_config.STATE_IDLE, reason="after_cancel", now_ms=now_ms)
        self.publish_state(reason="help_cancelled")
        return True

    def trigger_tamper_alarm(self, alarm_type, detail, now_ms=None):
        """立柱倾倒（tamper_tilt）或剧烈撞击/暴力破坏（tamper_shock）告警。"""
        if now_ms is None:
            now_ms = hp_clock.ticks_ms()
        self._roll_daily_counters()
        self.tamper_count_today += 1
        self.tamper_active = True
        eid = self._new_event_id("tamp")
        loc = self.locator.get_snapshot(self.cfg)
        env = self.sensors.read_environment()
        pwr = self.sensors.read_power()

        sms_records = []
        if self.cfg.get("enable_sms", True):
            sms_records = self.comms.broadcast_sms(self.cfg, eid, loc, env_data=env, kind="tamper")

        payload = {
            "event_id": eid,
            "device_id": self.cfg["device_id"],
            "post_name": self.cfg["post_name"],
            "post_landmark": self.cfg["post_landmark"],
            "type": alarm_type,
            "detail": detail or {},
            "tilt_deg": self.sensors.integrity.last_tilt_deg,
            "shock_g": (detail or {}).get("shock_g", self.sensors.integrity.last_mag_g),
            "lat": loc.get("lat"),
            "lon": loc.get("lon"),
            "gcj_lat": loc.get("gcj_lat"),
            "gcj_lon": loc.get("gcj_lon"),
            "amap_url": loc.get("amap_url"),
            "google_url": loc.get("google_url"),
            "loc_source": loc.get("loc_source"),
            "voltage_v": pwr.get("voltage_v"),
            "sms_records": sms_records,
            "ts": hp_clock.unix_now(),
            "local_time": hp_clock.format_local_datetime(),
        }
        self._emit_or_queue("tamper", payload)
        self.feedback.speak_prompt("tamper_alert", interrupt=False, urgent=True)
        self.publish_state(reason=alarm_type)
        return eid

    def publish_state(self, reason="periodic"):
        loc = self.locator.get_snapshot(self.cfg)
        env = self.sensors.read_environment()
        pwr = self.sensors.read_power()
        rsrp, sinr = self.link.read_rf_metrics()
        payload = {
            "device_id": self.cfg["device_id"],
            "post_name": self.cfg["post_name"],
            "post_zone": self.cfg["post_zone"],
            "post_landmark": self.cfg["post_landmark"],
            "fsm_state": self.fsm_state,
            "active_event_id": self.active_event_id,
            "active_acked": self.active_acked,
            "active_acked_by": self.active_acked_by,
            "call_state": self.comms.call_state,
            "current_phone": self.comms.current_phone,
            "tamper_active": self.tamper_active,
            "tilt_deg": self.sensors.integrity.last_tilt_deg,
            "mag_g": self.sensors.integrity.last_mag_g,
            "lat": loc.get("lat"),
            "lon": loc.get("lon"),
            "gcj_lat": loc.get("gcj_lat"),
            "gcj_lon": loc.get("gcj_lon"),
            "amap_url": loc.get("amap_url"),
            "google_url": loc.get("google_url"),
            "loc_source": loc.get("loc_source"),
            "loc_source_cn": loc.get("loc_source_cn"),
            "location_age_s": loc.get("location_age_s"),
            "satellites": loc.get("satellites", 0),
            "temp_c": env.get("temp_c"),
            "humi_pct": env.get("humi_pct"),
            "lux_v": env.get("lux_v"),
            "is_dark": env.get("is_dark"),
            "night_lamp_on": self.feedback.night_lamp_on,
            "voltage_v": pwr.get("voltage_v"),
            "battery_pct": pwr.get("battery_pct"),
            "voltage_source": pwr.get("voltage_source"),
            "net_online": self.link.net_online,
            "mqtt_online": self.link.mqtt_online,
            "active_broker": self.link.active_broker,
            "ip": self.link.last_ip,
            "rsrp": rsrp,
            "sinr": sinr,
            "storage_media": self.storage.media_name,
            "offline_queue": self.storage.queue_size(),
            "capabilities": {
                "voice_module": self.comms.has_voice_module,
                "sms_module": self.comms.has_sms_module,
                "lbs_module": self.locator.has_lbs_module,
                "gnss_started": self.locator.gnss_started,
                "audio_ready": self.feedback.audio_ready,
            },
            "config_snapshot": {
                "post_lat": self.cfg["post_lat"],
                "post_lon": self.cfg["post_lon"],
                "trigger_hold_ms": self.cfg["trigger_hold_ms"],
                "locate_timeout_s": self.cfg["locate_timeout_s"],
                "cancel_window_s": self.cfg["cancel_window_s"],
                "call_ring_timeout_s": self.cfg["call_ring_timeout_s"],
                "auto_answer_enabled": self.cfg["auto_answer_enabled"],
                "auto_answer_rings": self.cfg["auto_answer_rings"],
                "auto_answer_whitelist_only": self.cfg["auto_answer_whitelist_only"],
                "tamper_enabled": self.cfg["tamper_enabled"],
                "tilt_alarm_deg": self.cfg["tilt_alarm_deg"],
                "shock_alarm_g": self.cfg["shock_alarm_g"],
                "night_light_enabled": self.cfg["night_light_enabled"],
                "ldr_dark_v_on": self.cfg["ldr_dark_v_on"],
                "ldr_dark_v_off": self.cfg["ldr_dark_v_off"],
                "language_mode": self.cfg["language_mode"],
                "map_link_mode": self.cfg["map_link_mode"],
                "enable_real_sms": self.cfg["enable_real_sms"],
                "enable_real_voice": self.cfg["enable_real_voice"],
                "heartbeat_interval_s": self.cfg["heartbeat_interval_s"],
                "low_power_daily_mode": self.cfg["low_power_daily_mode"],
                "contacts": self.cfg["contacts"],
            },
            "stats_today": {
                "day": self._stat_day or hp_clock.format_local_day(),
                "help_count": self.help_count_today,
                "cancel_count": self.cancel_count_today,
                "tamper_count": self.tamper_count_today,
            },
            "mem_free": gc.mem_free() if hasattr(gc, "mem_free") else None,
            "reason": reason,
            "ts": hp_clock.unix_now(),
            "local_time": hp_clock.format_local_datetime(),
        }
        return self.link.publish_json("state", payload)

    def publish_heartbeat(self, reason="scheduled"):
        loc = self.locator.get_snapshot(self.cfg)
        env = self.sensors.read_environment()
        pwr = self.sensors.read_power()
        rsrp, sinr = self.link.read_rf_metrics()
        payload = {
            "device_id": self.cfg["device_id"],
            "post_name": self.cfg["post_name"],
            "fsm_state": self.fsm_state,
            "voltage_v": pwr.get("voltage_v"),
            "battery_pct": pwr.get("battery_pct"),
            "voltage_source": pwr.get("voltage_source"),
            "rsrp": rsrp,
            "sinr": sinr,
            "temp_c": env.get("temp_c"),
            "humi_pct": env.get("humi_pct"),
            "lux_v": env.get("lux_v"),
            "night_lamp_on": self.feedback.night_lamp_on,
            "tilt_deg": self.sensors.integrity.last_tilt_deg,
            "loc_source": loc.get("loc_source"),
            "satellites": loc.get("satellites", 0),
            "storage_media": self.storage.media_name,
            "offline_queue": self.storage.queue_size(),
            "low_power_daily_mode": self.cfg.get("low_power_daily_mode", False),
            "day": hp_clock.format_local_day(),
            "reason": reason,
            "ts": hp_clock.unix_now(),
            "local_time": hp_clock.format_local_datetime(),
        }
        return self.link.publish_json("heartbeat", payload)

    def flush_offline_queue(self):
        items = self.storage.load_queue()
        if not items:
            self._queue_backoff_ms = 3000
            return 0
        if not self.link.ensure_mqtt():
            self._queue_backoff_ms = min(30000, self._queue_backoff_ms * 2)
            return 0
        sent = 0
        remaining = []
        for idx, it in enumerate(items):
            if self.link.publish_json(it.get("kind", "help"), it.get("payload", {})):
                sent += 1
            else:
                remaining = items[idx:]
                break
        self.storage.save_queue(remaining)
        if sent:
            self._queue_backoff_ms = 3000
            print("[QUEUE] Flushed %d offline events, remaining %d" % (sent, len(remaining)))
        return sent

    def handle_command(self, cmd):
        """响应云端调度台远程指令：受理、结案、取消、改联系人、调参、喊话、标定倾角、巡检自检。"""
        if not isinstance(cmd, dict):
            return
        action = str(cmd.get("action", "")).strip()
        now_ms = hp_clock.ticks_ms()
        print("[CMD] recv:", action)

        if action == "ack_help":
            self.active_acked = True
            self.active_acked_by = str(cmd.get("operator", "社区志愿者"))
            # 已受理则停止继续拨打其他志愿者，保留当前通话或进入等待现场到达状态
            if self.fsm_state == hp_config.STATE_CALL_ROUND_ROBIN and not self.comms.call_connected:
                self.comms.hangup_and_stop(reason="acked")
                self._set_state(hp_config.STATE_WAIT_ACK, reason="remote_ack", now_ms=now_ms)
            note = str(cmd.get("voice_note", "")).strip()
            if note:
                self.feedback.speak(note, interrupt=True, urgent=True)
            else:
                self.feedback.speak_prompt("acked", interrupt=True, urgent=True)
            self.publish_state(reason="acked")

        elif action == "resolve_help":
            self.comms.hangup_and_stop(reason="resolved")
            self.locator.stop_followup()
            self.active_event_id = None
            self.active_acked = False
            self.tamper_active = False
            self._set_state(hp_config.STATE_IDLE, reason="resolved", now_ms=now_ms)
            self.feedback.speak_prompt("resolved", interrupt=True)
            self.publish_state(reason="resolved")

        elif action == "cancel_help":
            self.cancel_active_help(reason=str(cmd.get("reason", "remote_cancel")), now_ms=now_ms)

        elif action == "update_contacts":
            contacts = hp_config.sanitize_contacts(cmd.get("contacts", []))
            self.cfg["contacts"] = contacts
            self.storage.save_config(self.cfg)
            self.feedback.speak_prompt("config_updated", interrupt=False)
            self.publish_state(reason="contacts_updated")

        elif action == "update_config":
            patch = cmd.get("config") if isinstance(cmd.get("config"), dict) else cmd
            self.cfg = hp_config.merge_and_validate_config(self.cfg, patch)
            self.storage.save_config(self.cfg)
            self.sensors.buttons.configure(self.cfg["trigger_hold_ms"], self.cfg["debounce_ms"])
            self.sensors.integrity.configure(
                self.cfg["tilt_alarm_deg"], self.cfg["tilt_hold_s"],
                self.cfg["shock_alarm_g"], self.cfg["tamper_cooldown_s"],
            )
            self.sensors.light.configure(
                self.cfg["ldr_dark_v_on"], self.cfg["ldr_dark_v_off"], self.cfg["ldr_high_is_dark"]
            )
            self.feedback.configure(self.cfg)
            self._apply_night_lighting(force=True)
            if not cmd.get("silent", False):
                self.feedback.speak_prompt("config_updated", interrupt=False)
            self.publish_state(reason="config_updated")

        elif action == "tts_announce":
            txt = str(cmd.get("text", "")).strip()
            if txt:
                self.feedback.speak(txt, interrupt=True, urgent=True)
                self.storage.append_blackbox_event({"kind": "tts_announce", "text": txt, "ts": hp_clock.unix_now()})

        elif action == "calibrate_tilt":
            ax, ay, az = self.sensors.read_accel_ms2()
            vec = self.sensors.integrity.set_baseline(ax, ay, az)
            if vec:
                self.storage.save_tilt_baseline(vec)
                self.tamper_active = False
            self.publish_state(reason="tilt_calibrated")

        elif action == "hangup_call":
            self.comms.hangup_and_stop(reason="remote_hangup")
            if self.fsm_state == hp_config.STATE_IN_CALL:
                self._set_state(hp_config.STATE_WAIT_ACK if self.active_event_id else hp_config.STATE_IDLE, reason="remote_hangup", now_ms=now_ms)
            self.publish_state(reason="hangup_call")

        elif action == "ping_test":
            self.feedback.speak_prompt("ping_ok", interrupt=True)
            self.publish_heartbeat(reason="ping_test")
            self.publish_state(reason="ping_test")

        elif action == "set_offline_sim":
            self.link.sim_offline = bool(cmd.get("offline", False))
            if self.link.sim_offline:
                self.link.disconnect_mqtt()
            else:
                self.link.ensure_mqtt()
                self.flush_offline_queue()
                self.publish_state(reason="online_restored")

        elif action == "simulate_help":
            self.start_help_flow(trigger="remote_test", now_ms=now_ms)

    def step_fast(self, now_ms=None):
        """高频 40ms 步进：按键消抖/长按、立柱倾倒/撞击检测、TTS 队列与声光振指示。"""
        if now_ms is None:
            now_ms = hp_clock.ticks_ms()

        self.feedback.poll_tts(now_ms)

        # 1. 按键扫描（大按钮 + 取消键）
        btn_ev, _ = self.sensors.poll_buttons(now_ms)
        if btn_ev == "cancel_press":
            if self.fsm_state != hp_config.STATE_IDLE:
                self.cancel_active_help(reason="cancel_button", now_ms=now_ms)
        elif btn_ev == "hold_start":
            if self.fsm_state == hp_config.STATE_IDLE:
                self._set_state(hp_config.STATE_DEBOUNCE, reason="button_down", now_ms=now_ms)
                self.feedback.speak_prompt("holding_start", interrupt=True)
        elif btn_ev == "help_confirm":
            self.start_help_flow(trigger="button_hold", now_ms=now_ms)
        elif btn_ev == "short_tap":
            if self.fsm_state == hp_config.STATE_DEBOUNCE:
                self._set_state(hp_config.STATE_IDLE, reason="short_release", now_ms=now_ms)
                self.feedback.speak_prompt("hold_hint", interrupt=True)
            elif self.fsm_state in (
                hp_config.STATE_LOCATE,
                hp_config.STATE_SMS_BROADCAST,
                hp_config.STATE_CALL_ROUND_ROBIN,
                hp_config.STATE_WAIT_ACK,
            ):
                # 无外接独立取消键时，求助态下短按板载 SW 亦可取消误触
                self.cancel_active_help(reason="short_tap_cancel", now_ms=now_ms)
            else:
                self.feedback.speak_prompt("hold_hint", interrupt=True)

        # 2. 立柱倾倒 / 防拆撞击采样（LIS2DH12TR）
        ax, ay, az = self.sensors.read_accel_ms2()
        t_alarm, t_detail = self.sensors.integrity.update(
            ax, ay, az, now_ms=now_ms, enabled=self.cfg.get("tamper_enabled", True)
        )
        if t_alarm is not None:
            self.trigger_tamper_alarm(t_alarm, t_detail, now_ms=now_ms)
        elif self.tamper_active and not self.sensors.integrity.is_tilted:
            # 扶正超过冷却后自动清除红蓝告警灯
            if hp_clock.ticks_diff(now_ms, self.fsm_entered_ms) > 15000:
                self.tamper_active = False

        # 3. LOCATE 短超时推进
        if self.fsm_state == hp_config.STATE_LOCATE:
            if hp_clock.ticks_diff(now_ms, self.locate_deadline_ms) >= 0:
                self._finish_locate_and_dispatch(now_ms=now_ms)

        self.feedback.update_indicators(self.fsm_state, self.link.net_online, self.tamper_active, now_ms)

    def step_slow(self, now_ms=None):
        """低频 250ms 步进：语音状态/回拨自动接听、GNSS 补发、MQTT 收发、夜间照明、离线补传与运维心跳。"""
        if now_ms is None:
            now_ms = hp_clock.ticks_ms()

        # 1. 语音轮询与外部志愿者回拨自动接听
        vevents = self.comms.poll(self.cfg, now_ms=now_ms)
        for ev in vevents:
            act = ev.get("action")
            self._emit_or_queue("call_log", {"event_id": self.active_event_id, "channel": "voice", "record": ev})
            if act == "connected":
                self._set_state(hp_config.STATE_IN_CALL, reason="voice_connected", now_ms=now_ms)
                self.feedback.speak_prompt("call_connected", interrupt=True, urgent=True)
                self.publish_state(reason="in_call")
            elif act == "callback_answered":
                self._set_state(hp_config.STATE_IN_CALL, reason="callback_auto_answer", now_ms=now_ms)
                self.feedback.speak_prompt("callback_answered", interrupt=True, urgent=True)
                self.publish_state(reason="callback_answered")
            elif act == "round_robin_exhausted":
                if self.fsm_state == hp_config.STATE_CALL_ROUND_ROBIN:
                    self._set_state(hp_config.STATE_WAIT_ACK, reason="all_contacts_tried", now_ms=now_ms)
                    self.feedback.speak_prompt("wait_ack", interrupt=False, urgent=True)
                    self.publish_state(reason="wait_ack")
            elif act == "call_ended":
                if self.fsm_state == hp_config.STATE_IN_CALL:
                    nxt = hp_config.STATE_WAIT_ACK if self.active_event_id else hp_config.STATE_IDLE
                    self._set_state(nxt, reason="call_ended", now_ms=now_ms)
                    self.publish_state(reason="call_ended")

        # 2. LOCATE 短超时内顺手再查一次 GNSS
        if self.fsm_state == hp_config.STATE_LOCATE:
            if self.locator.poll_gnss_once(label=self.cfg["device_id"]) is not None:
                self._finish_locate_and_dispatch(now_ms=now_ms)

        # 3. 告警后 90s 后台非阻塞 GNSS 精准坐标补发
        fu = self.locator.step_followup(self.cfg, now_ms=now_ms)
        if fu is not None:
            eid, snap = fu
            fu_sms = []
            if self.cfg.get("enable_sms", True) and self.cfg.get("sms_followup_on_gnss", True):
                fu_sms = self.comms.broadcast_sms(self.cfg, eid, snap, kind="help_followup")
            self._emit_or_queue(
                "location",
                {
                    "event_id": eid,
                    "device_id": self.cfg["device_id"],
                    "post_name": self.cfg["post_name"],
                    "lat": snap.get("lat"),
                    "lon": snap.get("lon"),
                    "gcj_lat": snap.get("gcj_lat"),
                    "gcj_lon": snap.get("gcj_lon"),
                    "amap_url": snap.get("amap_url"),
                    "google_url": snap.get("google_url"),
                    "loc_source": snap.get("loc_source"),
                    "loc_source_cn": snap.get("loc_source_cn"),
                    "satellites": snap.get("satellites", 0),
                    "hdop": snap.get("hdop"),
                    "location_age_s": snap.get("location_age_s", 0),
                    "sms_records": fu_sms,
                    "ts": hp_clock.unix_now(),
                    "local_time": hp_clock.format_local_datetime(),
                },
            )
            self.publish_state(reason="gnss_followup")

        # 4. MQTT 下行指令检查与断线自动重连
        if self.link.mqtt_online:
            self.link.check_messages()
        elif not self.link.sim_offline and hp_clock.ticks_diff(now_ms, self._last_mqtt_retry_ms) >= 10000:
            self._last_mqtt_retry_ms = now_ms
            if self.link.ensure_mqtt():
                self.flush_offline_queue()
                self.publish_state(reason="mqtt_reconnected")

        # 5. 离线队列退避补传
        if self.storage.queue_size() > 0 and not self.link.sim_offline:
            if hp_clock.ticks_diff(now_ms, self._last_queue_flush_ms) >= self._queue_backoff_ms:
                self._last_queue_flush_ms = now_ms
                self.flush_offline_queue()

        # 6. 光敏夜间照明联动（每 1.5s）
        if hp_clock.ticks_diff(now_ms, self._last_light_ms) >= 1500:
            self._last_light_ms = now_ms
            self._apply_night_lighting(force=False)

        # 7. 待机后台定时刷新 GNSS 缓存
        if self.fsm_state == hp_config.STATE_IDLE and self.cfg.get("enable_gnss", True):
            if hp_clock.ticks_diff(now_ms, self._last_gnss_bg_ms) >= int(self.cfg.get("gnss_bg_poll_s", 30)) * 1000:
                self._last_gnss_bg_ms = now_ms
                self.locator.poll_gnss_once(label=self.cfg["device_id"])

        # 8. 运维心跳与日报在线上报
        hb_s = 3600 if self.cfg.get("low_power_daily_mode", False) else int(self.cfg.get("heartbeat_interval_s", 60))
        if hp_clock.ticks_diff(now_ms, self._last_hb_ms) >= hb_s * 1000:
            self._last_hb_ms = now_ms
            self.publish_heartbeat(reason="daily_health" if self.cfg.get("low_power_daily_mode") else "periodic")
            self.publish_state(reason="periodic")
        gc.collect()

    def run_forever(self):
        while self._running:
            now_ms = hp_clock.ticks_ms()
            self.step_fast(now_ms)
            if hp_clock.ticks_diff(now_ms, self._last_slow_ms) >= 250:
                self._last_slow_ms = now_ms
                self.step_slow(now_ms)
            hp_clock.sleep_ms(40)

    def deinit(self):
        self._running = False
        self.comms.deinit()
        self.locator.stop()
        self.feedback.deinit()
        self.link.deinit()
