# hp_comms.py - 短超时 GNSS/LBS 定位 + 多志愿者 SMS 广播 + 顺序语音轮询 + 回拨自动接听 + 4G 双 Broker MQTT

import json
import hp_clock
import hp_geo


class LocationTracker:
    """
    面向户外公园求助桩的四级定位引擎（防 GNSS 冷启动数十秒卡死）：
    1. 优先尝试短超时新鲜 GNSS 实时锁星（gnss_live）；
    2. 超时未锁星时立刻降级：最近有效 GNSS 缓存（gnss_cached，带位置年龄）-> LBS 基站（lbs）-> 固定求助桩位预设坐标（site_fixed），
       并在短信与 MQTT 中明确标明坐标来源；
    3. 后台保持 90s 非阻塞 GNSS 追踪窗口，一旦锁定 3D 卫星坐标立即触发二次坐标补发！
    """

    def __init__(self, storage, cfg, gnss_cls=None, lbs_cls=None):
        self.storage = storage
        self.enable_gnss = bool(cfg.get("enable_gnss", True))
        self.enable_lbs = bool(cfg.get("enable_lbs", True))
        self._gnss_cls = gnss_cls
        self._lbs_cls = lbs_cls
        self._gnss = None
        self.gnss_started = False
        self.has_lbs_module = False

        self.cached = storage.load_last_location() or None
        self.followup_active = False
        self.followup_event_id = None
        self.followup_deadline_ms = 0
        self._last_poll_ms = 0
        self._lbs_tried = False

        # 动态探测固件是否编入 quectel.LBS
        if self._lbs_cls is not None:
            self.has_lbs_module = True
        else:
            try:
                from quectel import LBS
                self._lbs_cls = LBS
                self.has_lbs_module = True
            except Exception:
                self.has_lbs_module = False

    def start(self):
        if not self.enable_gnss:
            return False
        try:
            if self._gnss_cls is None:
                from quectel import GNSS
                self._gnss_cls = GNSS
            self._gnss = self._gnss_cls()
            self.gnss_started = bool(self._gnss.start())
            return self.gnss_started
        except Exception as e:
            print("[LOC] GNSS start skip:", e)
            self.gnss_started = False
            return False

    def stop(self):
        if self._gnss is not None and self.gnss_started:
            try:
                self._gnss.stop()
            except Exception:
                pass
        self.gnss_started = False

    def update_fix(self, lat, lon, source="gnss_live", fix_mode="3D", satellites=0, hdop=None, altitude=None, ts=None, label="HelpPost"):
        if lat is None or lon is None:
            return None
        now_ts = hp_clock.unix_now() if ts is None else int(ts)
        glat, glon = hp_geo.wgs84_to_gcj02(lat, lon)
        rec = {
            "lat": round(float(lat), 6),
            "lon": round(float(lon), 6),
            "gcj_lat": glat,
            "gcj_lon": glon,
            "amap_url": hp_geo.build_amap_url(lat, lon, label=label),
            "google_url": hp_geo.build_google_maps_url(lat, lon),
            "source": str(source),
            "fix_mode": str(fix_mode),
            "satellites": int(satellites or 0),
            "hdop": round(float(hdop), 2) if hdop is not None else None,
            "altitude": round(float(altitude), 1) if altitude is not None else None,
            "ts": now_ts,
        }
        self.cached = rec
        self.storage.save_last_location(rec)
        return rec

    def poll_gnss_once(self, label="HelpPost"):
        if not self.enable_gnss or self._gnss is None or not self.gnss_started:
            return None
        try:
            loc = self._gnss.get_location()
        except Exception:
            return None
        if not loc or loc.get("latitude") is None or loc.get("longitude") is None:
            return None
        lat = float(loc["latitude"])
        lon = float(loc["longitude"])
        if abs(lat) < 0.001 and abs(lon) < 0.001:
            return None
        dt = hp_geo.parse_gnss_datetime(loc.get("date", ""), loc.get("utc_time", ""))
        if dt is not None and not hp_clock.is_clock_valid():
            hp_clock.set_rtc_tuple(dt)
        return self.update_fix(
            lat=lat,
            lon=lon,
            source="gnss_live",
            fix_mode=loc.get("fix_mode", "3D"),
            satellites=loc.get("satellites", 0),
            hdop=loc.get("hdop"),
            altitude=loc.get("altitude"),
            label=label,
        )

    def poll_lbs_once(self, timeout_ms=5000, label="HelpPost"):
        if not self.enable_lbs or not self.has_lbs_module or self._lbs_cls is None:
            return None
        lbs = None
        try:
            lbs = self._lbs_cls()
            loc = lbs.get_location(int(timeout_ms))
            if loc and loc.get("latitude") is not None and loc.get("longitude") is not None:
                return self.update_fix(
                    lat=float(loc["latitude"]),
                    lon=float(loc["longitude"]),
                    source="lbs",
                    fix_mode="LBS",
                    satellites=0,
                    label=label,
                )
        except Exception as e:
            print("[LOC] LBS skip:", e)
        finally:
            if lbs is not None:
                try:
                    lbs.deinit()
                except Exception:
                    pass
        return None

    def get_snapshot(self, cfg, now_ts=None):
        ts = hp_clock.unix_now() if now_ts is None else int(now_ts)
        label = cfg.get("device_id", "HelpPost")
        if self.cached and self.cached.get("lat") is not None and self.cached.get("lon") is not None:
            age = max(0, ts - int(self.cached.get("ts", ts)))
            base_src = self.cached.get("source", "gnss_live")
            if base_src == "gnss_live":
                eff_src = "gnss_live" if age <= 20 else "gnss_cached"
            elif base_src == "lbs":
                eff_src = "lbs" if age <= 60 else "lbs_cached"
            else:
                eff_src = base_src
            out = dict(self.cached)
            out["location_age_s"] = age
            out["loc_source"] = eff_src
            out["loc_source_cn"] = hp_geo.loc_source_cn(eff_src)
            return out

        plat = cfg.get("post_lat")
        plon = cfg.get("post_lon")
        if plat is not None and plon is not None:
            glat, glon = hp_geo.wgs84_to_gcj02(plat, plon)
            return {
                "lat": round(float(plat), 6),
                "lon": round(float(plon), 6),
                "gcj_lat": glat,
                "gcj_lon": glon,
                "amap_url": hp_geo.build_amap_url(plat, plon, label=label),
                "google_url": hp_geo.build_google_maps_url(plat, plon),
                "source": "site_fixed",
                "loc_source": "site_fixed",
                "loc_source_cn": hp_geo.loc_source_cn("site_fixed"),
                "fix_mode": "FIXED",
                "satellites": 0,
                "hdop": None,
                "altitude": None,
                "ts": ts,
                "location_age_s": None,
            }
        return {
            "lat": None, "lon": None, "gcj_lat": None, "gcj_lon": None,
            "amap_url": "", "google_url": "", "source": "locating",
            "loc_source": "locating", "loc_source_cn": hp_geo.loc_source_cn("locating"),
            "fix_mode": "NONE", "satellites": 0, "hdop": None, "altitude": None,
            "ts": None, "location_age_s": None,
        }

    def begin_followup(self, event_id, timeout_s=90, now_ms=None):
        if now_ms is None:
            now_ms = hp_clock.ticks_ms()
        self.followup_active = True
        self.followup_event_id = event_id
        self.followup_deadline_ms = now_ms + int(timeout_s) * 1000
        self._last_poll_ms = 0
        self._lbs_tried = False
        if self.enable_gnss and not self.gnss_started:
            self.start()

    def stop_followup(self):
        self.followup_active = False
        self.followup_event_id = None

    def step_followup(self, cfg, now_ms=None, poll_interval_ms=2000):
        if not self.followup_active:
            return None
        if now_ms is None:
            now_ms = hp_clock.ticks_ms()
        if hp_clock.ticks_diff(now_ms, self.followup_deadline_ms) >= 0:
            self.followup_active = False
            return None
        if self._last_poll_ms and hp_clock.ticks_diff(now_ms, self._last_poll_ms) < poll_interval_ms:
            return None
        self._last_poll_ms = now_ms

        rec = self.poll_gnss_once(label=cfg.get("device_id", "HelpPost"))
        if rec is not None:
            eid = self.followup_event_id
            self.followup_active = False
            return eid, self.get_snapshot(cfg)

        if not self._lbs_tried and self.enable_lbs and self.has_lbs_module:
            self._lbs_tried = True
            lbs_rec = self.poll_lbs_once(timeout_ms=5000, label=cfg.get("device_id", "HelpPost"))
            if lbs_rec is not None:
                return self.followup_event_id, self.get_snapshot(cfg)
        return None


class HelpCallSmsEngine:
    """
    社区无障碍求助双通道通信引擎：
    1. SMS 多志愿者广播（含精准地图直达链接与坐标来源声明，不依赖未验证短链；支持 GNSS 锁定后补发短信与误触取消短信）；
    2. Voice 多志愿者顺序拨号轮询（CallRoundRobin，失败或响铃超时自动切下一位，任一位接通即停止轮询进入免提对讲）；
    3. 外部志愿者回拨自动接听对讲（监听 DIR_MT + STATE_INCOMING 振铃计数达 auto_answer_rings 后自动 answer()）。
    """

    def __init__(self, sms_cls=None, voice_cls=None):
        self._sms_cls = sms_cls
        self._voice_cls = voice_cls
        self.has_sms_module = False
        self.has_voice_module = False

        if self._sms_cls is not None:
            self.has_sms_module = True
        else:
            try:
                from quectel import SMS
                self._sms_cls = SMS
                self.has_sms_module = True
            except Exception:
                self.has_sms_module = False

        if self._voice_cls is not None:
            self.has_voice_module = True
        else:
            try:
                from quectel import Voice
                self._voice_cls = Voice
                self.has_voice_module = True
            except Exception:
                self.has_voice_module = False

        self._voice = None
        self._voice_inited = False
        self.active_event_id = None
        self.pending_contacts = []
        self.current_idx = -1
        self.dial_started_ms = 0
        self.ring_timeout_ms = 22000
        self.call_state = "IDLE"     # IDLE / DIALING / ALERTING / CONNECT / INCOMING / ENDED / EXHAUSTED
        self.call_connected = False
        self.current_phone = ""
        self.current_contact_name = ""

        # 外部回拨自动接听状态
        self._incoming_number = ""
        self._incoming_rings = 0
        self._incoming_start_ms = 0
        self._auto_answered = False
        self._pending_voice_events = []

        self.sms_history = []
        self.voice_history = []
        self.last_sms_status = "idle"
        self.last_voice_status = "idle"

    def init_voice_listener(self):
        """尽早注册 Voice 回调，使待机态也能随时响应社区志愿者的外部回拨对讲。"""
        if self._voice_inited or not self.has_voice_module or self._voice_cls is None:
            return self._voice_inited
        try:
            self._voice = self._voice_cls()
            self._voice.init(self._on_voice_cb)
            self._voice_inited = True
            self.last_voice_status = "listener_ready"
            return True
        except Exception as e:
            self.last_voice_status = "init_err:%s" % e
            print("[VOICE] init warn:", e)
            return False

    def format_map_link(self, loc_snap, map_link_mode="amap"):
        amap = loc_snap.get("amap_url") or ""
        gmap = loc_snap.get("google_url") or ""
        if map_link_mode == "google":
            return gmap or amap
        if map_link_mode == "both":
            if amap and gmap:
                return amap + " | " + gmap
            return amap or gmap
        return amap or gmap

    def format_help_sms(self, cfg, event_id, loc_snap, env_data=None, kind="help_initial"):
        post_name = cfg.get("post_name", cfg.get("device_id", "HelpPost"))
        landmark = cfg.get("post_landmark", "")
        src = loc_snap.get("loc_source", "site_fixed")
        age = loc_snap.get("location_age_s")
        if src == "gnss_live":
            src_tag = "GNSS实时"
        elif src == "gnss_cached":
            src_tag = "GNSS缓存(%ds前)" % int(age or 0)
        elif src in ("lbs", "lbs_cached"):
            src_tag = "基站LBS定位"
        else:
            src_tag = "固定桩位描述"

        link = self.format_map_link(loc_snap, cfg.get("map_link_mode", "amap"))
        temp_part = ""
        if isinstance(env_data, dict) and env_data.get("temp_c") is not None:
            temp_part = " 现场%.1fC" % float(env_data["temp_c"])

        if kind == "help_followup":
            return "[无障碍求助-精准坐标补发] %s (%s) 已锁定3D卫星位置: %s (编号:%s)" % (
                post_name, landmark, link, event_id[-10:]
            )
        if kind == "help_cancel":
            return "[无障碍求助-误触取消] %s 现场已按取消键撤回求助，无需出勤。(编号:%s)" % (
                post_name, event_id[-10:]
            )
        if kind == "tamper":
            return "[无障碍求助桩-设备异常] %s 检测到立柱倾倒或剧烈撞击，请运维核查。%s" % (
                post_name, link
            )
        return "[无障碍求助中] %s(%s)%s 定位[%s]: %s" % (
            post_name, landmark, temp_part, src_tag, link or "定位中"
        )

    def broadcast_sms(self, cfg, event_id, loc_snap, env_data=None, kind="help_initial"):
        """向全部启用短信的志愿者广播求助/补发/取消短信，返回逐条发送记录。"""
        contacts = cfg.get("contacts") or []
        targets = [c for c in contacts if c.get("sms", True) and c.get("phone")]
        if not targets:
            return []
        text = self.format_help_sms(cfg, event_id, loc_snap, env_data=env_data, kind=kind)
        real_allowed = bool(cfg.get("enable_real_sms", False))
        sms_obj = None
        init_err = None

        if real_allowed and self.has_sms_module and self._sms_cls is not None:
            try:
                sms_obj = self._sms_cls()
            except Exception as e:
                init_err = str(e)

        results = []
        for c in targets:
            phone = str(c["phone"]).strip()
            ok = False
            mode = "mqtt_mirror"
            err = None
            if not real_allowed:
                mode = "safe_guard_mirror"
                err = "enable_real_sms=False(演示防误发保护，已同步推送看板短信镜像)"
            elif not self.has_sms_module:
                mode = "firmware_no_sms_mirror"
                err = "当前微固件未编入quectel.SMS，已自动走4G MQTT推送至看板短信镜像与网关"
            elif sms_obj is None:
                mode = "sms_init_failed"
                err = init_err or "sms_init_failed"
            else:
                try:
                    ok = bool(sms_obj.send(phone, text))
                    mode = "cellular_sms" if ok else "cellular_sms_rejected"
                    if not ok:
                        err = "modem_sms_send_false(请确认S501=USIM且SIM已开通短信业务)"
                except Exception as e:
                    mode = "cellular_sms_err"
                    err = str(e)

            rec = {
                "event_id": event_id,
                "kind": kind,
                "name": c.get("name", ""),
                "role": c.get("role", ""),
                "phone": phone,
                "text": text,
                "ok": ok,
                "mode": mode,
                "err": err,
                "ts": hp_clock.unix_now(),
            }
            self.sms_history.append(rec)
            if len(self.sms_history) > 24:
                self.sms_history.pop(0)
            results.append(rec)

        if sms_obj is not None:
            try:
                sms_obj.deinit()
            except Exception:
                pass
        self.last_sms_status = results[-1]["mode"] if results else "no_targets"
        return results

    def start_round_robin_call(self, cfg, event_id, now_ms=None):
        """启动多志愿者顺序语音轮询。"""
        if now_ms is None:
            now_ms = hp_clock.ticks_ms()
        targets = [c for c in (cfg.get("contacts") or []) if c.get("voice", True) and c.get("phone")]
        if not targets:
            self.call_state = "IDLE"
            return None
        self.active_event_id = event_id
        self.pending_contacts = targets
        self.current_idx = -1
        self.ring_timeout_ms = max(8000, int(cfg.get("call_ring_timeout_s", 22)) * 1000)
        self.call_connected = False
        return self._dial_next(cfg, now_ms)

    def _dial_next(self, cfg, now_ms):
        self.current_idx += 1
        if self.current_idx >= len(self.pending_contacts):
            self.call_state = "EXHAUSTED"
            eid = self.active_event_id
            self.active_event_id = None
            rec = {
                "action": "round_robin_exhausted",
                "event_id": eid,
                "total_tried": len(self.pending_contacts),
                "ts": hp_clock.unix_now(),
            }
            self._append_voice_log(rec)
            return rec

        target = self.pending_contacts[self.current_idx]
        eid = self.active_event_id
        phone = str(target["phone"]).strip()
        self.current_phone = phone
        self.current_contact_name = target.get("name", "")
        real_allowed = bool(cfg.get("enable_real_voice", False))
        ok = False
        mode = "safe_guard_skip"
        err = None

        if not real_allowed:
            mode = "safe_guard_skip"
            err = "enable_real_voice=False(演示防误拨保护，填入真实手机号并开启后立即实拨)"
            self.call_state = "EXHAUSTED"
            self.active_event_id = None
        elif not self.has_voice_module:
            mode = "firmware_no_voice"
            err = "firmware_no_voice_module"
            self.call_state = "EXHAUSTED"
            self.active_event_id = None
        else:
            if not self._voice_inited:
                self.init_voice_listener()
            if self._voice is not None and self._voice_inited:
                try:
                    ok = bool(self._voice.dial(phone))
                    mode = "cellular_voice" if ok else "cellular_dial_rejected"
                    if not ok:
                        err = "voice_dial_false(可能当前为仅数据eSIM，请切S501=USIM语音卡)"
                except Exception as e:
                    mode = "cellular_dial_err"
                    err = str(e)
            else:
                mode = "voice_init_failed"
                err = self.last_voice_status
            self.dial_started_ms = now_ms
            self.call_state = "DIALING" if ok else "ENDED"

        self.last_voice_status = mode
        rec = {
            "action": "dial",
            "event_id": eid,
            "idx": self.current_idx + 1,
            "total": len(self.pending_contacts),
            "name": self.current_contact_name,
            "phone": phone,
            "ok": ok,
            "mode": mode,
            "err": err,
            "ts": hp_clock.unix_now(),
        }
        self._append_voice_log(rec)
        return rec

    def _append_voice_log(self, rec):
        self.voice_history.append(rec)
        if len(self.voice_history) > 24:
            self.voice_history.pop(0)

    def _phone_in_whitelist(self, incoming_num, contacts):
        clean_in = "".join(ch for ch in str(incoming_num or "") if ch.isdigit())
        if not clean_in:
            return False
        tail_in = clean_in[-7:] if len(clean_in) >= 7 else clean_in
        for c in (contacts or []):
            cp = "".join(ch for ch in str(c.get("phone", "")) if ch.isdigit())
            if cp and (cp.endswith(tail_in) or clean_in.endswith(cp[-7:])):
                return True
        return False

    def _on_voice_cb(self, call_id, direction, state, number):
        vc = self._voice_cls
        dir_mt = getattr(vc, "DIR_MT", 1)
        st_in = getattr(vc, "STATE_INCOMING", 4)
        st_conn = getattr(vc, "STATE_CONNECT", 3)
        st_alert = getattr(vc, "STATE_ALERTING", 7)
        st_end = getattr(vc, "STATE_END", 6)

        num_str = str(number or "")
        if direction == dir_mt and state == st_in:
            now_ms = hp_clock.ticks_ms()
            if self.call_state != "INCOMING" or self._incoming_number != num_str:
                self._incoming_number = num_str
                self._incoming_rings = 1
                self._incoming_start_ms = now_ms
                self._auto_answered = False
            else:
                self._incoming_rings += 1
            self.call_state = "INCOMING"
            self._pending_voice_events.append(
                {
                    "action": "incoming_ring",
                    "phone": num_str,
                    "rings": self._incoming_rings,
                    "ts": hp_clock.unix_now(),
                }
            )
            return

        if state == st_alert:
            self.call_state = "ALERTING"
            self._pending_voice_events.append(
                {"action": "alerting", "phone": num_str or self.current_phone, "ts": hp_clock.unix_now()}
            )
        elif state == st_conn:
            self.call_state = "CONNECT"
            self.call_connected = True
            self.current_phone = num_str or self.current_phone
            self._pending_voice_events.append(
                {
                    "action": "connected",
                    "direction": "MT" if direction == dir_mt else "MO",
                    "phone": self.current_phone,
                    "name": self.current_contact_name,
                    "ts": hp_clock.unix_now(),
                }
            )
        elif state == st_end:
            was_conn = self.call_connected
            self.call_state = "ENDED"
            self._incoming_rings = 0
            self._auto_answered = False
            self._pending_voice_events.append(
                {
                    "action": "call_ended",
                    "was_connected": was_conn,
                    "phone": num_str or self.current_phone,
                    "ts": hp_clock.unix_now(),
                }
            )

    def hangup_and_stop(self, reason="cancelled"):
        if self._voice is not None and self.call_state in ("DIALING", "ALERTING", "CONNECT", "INCOMING"):
            try:
                self._voice.hangup()
            except Exception:
                pass
        self.active_event_id = None
        self.pending_contacts = []
        self.current_idx = -1
        self.call_state = "IDLE"
        self.call_connected = False
        self._incoming_rings = 0
        self._auto_answered = False
        if reason:
            self._append_voice_log({"action": "hangup", "reason": reason, "ts": hp_clock.unix_now()})

    def poll(self, cfg, now_ms=None):
        """主循环步进：处理外部回拨自动接听 + 顺序外呼超时切换，返回事件列表。"""
        if now_ms is None:
            now_ms = hp_clock.ticks_ms()
        events = []
        while self._pending_voice_events:
            ev = self._pending_voice_events.pop(0)
            self._append_voice_log(ev)
            events.append(ev)

        # 1. 外部志愿者回拨响铃计数自动接听（电梯紧急对讲机制）
        if self.call_state == "INCOMING" and cfg.get("auto_answer_enabled", True) and not self._auto_answered:
            target_rings = max(1, int(cfg.get("auto_answer_rings", 2)))
            elapsed = hp_clock.ticks_diff(now_ms, self._incoming_start_ms)
            # 既兼容多次触发 STATE_INCOMING 的模组，也兼容只触发一次 STATE_INCOMING 的固件（按约 4s/声估算）
            time_reached = elapsed >= max(1800, (target_rings - 1) * 4000 + 2000)
            if self._incoming_rings >= target_rings or time_reached:
                wl_only = bool(cfg.get("auto_answer_whitelist_only", False))
                allowed = (not wl_only) or self._phone_in_whitelist(self._incoming_number, cfg.get("contacts"))
                if allowed and self._voice is not None:
                    self._auto_answered = True
                    ok = False
                    err = None
                    try:
                        ok = bool(self._voice.answer())
                    except Exception as e:
                        err = str(e)
                    if ok:
                        self.call_state = "CONNECT"
                        self.call_connected = True
                        self.current_phone = self._incoming_number
                    rec = {
                        "action": "callback_answered" if ok else "callback_answer_failed",
                        "phone": self._incoming_number,
                        "rings": self._incoming_rings,
                        "ok": ok,
                        "err": err,
                        "ts": hp_clock.unix_now(),
                    }
                    self._append_voice_log(rec)
                    events.append(rec)
                elif not allowed:
                    self._auto_answered = True
                    rec = {
                        "action": "callback_blocked_whitelist",
                        "phone": self._incoming_number,
                        "ts": hp_clock.unix_now(),
                    }
                    self._append_voice_log(rec)
                    events.append(rec)

        # 2. 主动外呼多志愿者顺序轮询（CallRoundRobin）
        if self.active_event_id and self.pending_contacts:
            if self.call_state == "CONNECT":
                self.active_event_id = None
            elif self.call_state in ("DIALING", "ALERTING"):
                if hp_clock.ticks_diff(now_ms, self.dial_started_ms) >= self.ring_timeout_ms:
                    if self._voice is not None:
                        try:
                            self._voice.hangup()
                        except Exception:
                            pass
                    rec = self._dial_next(cfg, now_ms)
                    if rec:
                        events.append(rec)
            elif self.call_state == "ENDED":
                if self.call_connected:
                    self.active_event_id = None
                    self.call_state = "IDLE"
                    self.call_connected = False
                else:
                    rec = self._dial_next(cfg, now_ms)
                    if rec:
                        events.append(rec)
        elif self.call_state == "ENDED":
            self.call_state = "IDLE"
            self.call_connected = False

        return events

    def deinit(self):
        self.hangup_and_stop(reason=None)
        if self._voice is not None and self._voice_inited:
            try:
                self._voice.deinit()
            except Exception:
                pass
        self._voice_inited = False


class CellularMQTTLink:
    """封装 EC200U 4G 注网、真实 IP 校验、RSRP/SINR 采集与主备双 Broker MQTT 自动切换。"""

    def __init__(self, cfg, net_cls=None, mqtt_cls=None):
        self.device_id = cfg.get("device_id", "help_post_01")
        self.broker = cfg.get("mqtt_broker", "broker.emqx.io")
        self.port = int(cfg.get("mqtt_port", 1883))
        self.backup_broker = cfg.get("mqtt_backup_broker", "broker.emqx.io")
        self.backup_port = int(cfg.get("mqtt_backup_port", 1883))
        self.topic_prefix = str(cfg.get("mqtt_topic_prefix", "uniknect/help_post")).rstrip("/")
        self.user = cfg.get("mqtt_user") or None
        self.password = cfg.get("mqtt_password") or None
        self._net_cls = net_cls
        self._mqtt_cls = mqtt_cls

        self.net = None
        self.mqtt = None
        self.active_broker = ""
        self._last_ping_ms = 0
        self.net_online = False
        self.mqtt_online = False
        self.sim_ready = False
        self.sim_offline = bool(cfg.get("sim_offline", False))
        self.on_command = None
        self.last_ip = None
        self.last_rsrp = None
        self.last_sinr = None

    def topic(self, kind):
        return "%s/%s/%s" % (self.topic_prefix, self.device_id, kind)

    def init_network(self):
        try:
            if self._net_cls is None:
                from quectel import Network
                self._net_cls = Network
            self.net = self._net_cls()
            self.net.init()
            self.sim_ready = bool(self.net.query_usim())
            if self.sim_ready:
                self.net.attach()
        except Exception as e:
            print("[NET] init warn:", e)
        return self.check_net_ip()

    def check_net_ip(self):
        if self.sim_offline or self.net is None:
            self.net_online = False
            return False
        try:
            if not self.net.is_connected():
                self.net_online = False
                return False
            ip = self.net.get_ip()
            self.last_ip = ip
            self.net_online = bool(ip and ip not in ("127.0.0.1", "0.0.0.0"))
            return self.net_online
        except Exception:
            self.net_online = False
            return False

    def read_rf_metrics(self):
        if self.net is None or self.sim_offline:
            return self.last_rsrp, self.last_sinr
        try:
            if hasattr(self.net, "get_signal"):
                sig = self.net.get_signal()
                if sig and len(sig) >= 2:
                    if sig[0] is not None:
                        self.last_rsrp = int(sig[0])
                    if sig[1] is not None:
                        self.last_sinr = hp_geo.sinr_raw_to_db(sig[1])
        except Exception:
            pass
        return self.last_rsrp, self.last_sinr

    def _on_mqtt_cb(self, topic, msg):
        if self.on_command is None:
            return
        try:
            raw = msg.decode("utf-8") if isinstance(msg, (bytes, bytearray)) else str(msg)
            cmd = json.loads(raw)
            if isinstance(cmd, dict):
                self.on_command(cmd)
        except Exception as e:
            print("[MQTT] bad cmd:", e)

    def ensure_mqtt(self):
        if self.sim_offline:
            self.mqtt_online = False
            return False
        if not self.check_net_ip():
            if self.net is not None:
                try:
                    self.sim_ready = bool(self.net.query_usim())
                    if self.sim_ready:
                        self.net.attach()
                except Exception:
                    pass
            if not self.check_net_ip():
                self.mqtt_online = False
                return False
        if self.mqtt is not None and self.mqtt_online:
            return True

        endpoints = [(self.broker, self.port)]
        if self.backup_broker and (self.backup_broker, self.backup_port) not in endpoints:
            endpoints.append((self.backup_broker, self.backup_port))

        if self._mqtt_cls is None:
            try:
                from umqtt.simple import MQTTClient
                self._mqtt_cls = MQTTClient
            except ImportError:
                from umqtt.robust import MQTTClient
                self._mqtt_cls = MQTTClient

        uid_suffix = ""
        try:
            import machine
            if hasattr(machine, "unique_id"):
                raw_uid = machine.unique_id()
                uid_suffix = "".join("%02x" % b for b in raw_uid[-2:])
        except Exception:
            pass
        cid_base = "%s_hp_%s%04d" % (self.device_id, uid_suffix, hp_clock.ticks_ms() % 10000)

        for host, port in endpoints:
            try:
                c = self._mqtt_cls(
                    client_id=cid_base,
                    server=host,
                    port=port,
                    user=self.user if host == self.broker else None,
                    password=self.password if host == self.broker else None,
                    keepalive=45,
                )
                c.set_callback(self._on_mqtt_cb)
                c.connect()
                c.subscribe(self.topic("cmd").encode("utf-8"))
                self.mqtt = c
                self.mqtt_online = True
                self.active_broker = "%s:%d" % (host, port)
                self._last_ping_ms = hp_clock.ticks_ms()
                return True
            except Exception as e:
                print("[MQTT] connect %s:%d fail:" % (host, port), e)
        self.mqtt = None
        self.mqtt_online = False
        return False

    def publish_json(self, kind, payload):
        if self.sim_offline or not self.ensure_mqtt():
            return False
        try:
            body = json.dumps(payload).encode("utf-8")
            self.mqtt.publish(self.topic(kind).encode("utf-8"), body, qos=0)
            return True
        except Exception as e:
            print("[MQTT] pub fail:", kind, e)
            self.disconnect_mqtt()
            return False

    def check_messages(self):
        if self.sim_offline or self.mqtt is None or not self.mqtt_online:
            return
        try:
            self.mqtt.check_msg()
            now_ms = hp_clock.ticks_ms()
            if hp_clock.ticks_diff(now_ms, self._last_ping_ms) >= 22000:
                self._last_ping_ms = now_ms
                if hasattr(self.mqtt, "ping"):
                    self.mqtt.ping()
        except Exception:
            self.disconnect_mqtt()

    def disconnect_mqtt(self):
        if self.mqtt is not None:
            try:
                self.mqtt.disconnect()
            except Exception:
                pass
        self.mqtt = None
        self.mqtt_online = False

    def deinit(self):
        self.disconnect_mqtt()
        if self.net is not None:
            try:
                self.net.deinit()
            except Exception:
                pass
