# hp_feedback.py - 无障碍声光振多模态强反馈（EC200U 原生中文/双语 TTS + LED + 警闪/蜂鸣器/夜间照明）

import hp_clock
import hp_config

try:
    import machine
except ImportError:
    machine = None


def split_tts_chunks(text, max_chars=36, max_bytes=110):
    """
    EC200U 单次 tts_play() 文本上限约 160 UTF-8 字节，超限会抛出 -3。
    按中英文标点切分为不超过 36 字且不超过 110 字节的安全分句，再将过短片段合并，确保播报连贯。
    """
    if not text:
        return []
    cleaned = str(text).replace("\r", " ").replace("\n", "。").strip()
    if not cleaned:
        return []

    def _fits(s):
        return len(s) <= max_chars and len(s.encode("utf-8")) <= max_bytes

    if _fits(cleaned):
        return [cleaned]

    seps = ("。", "！", "？", "；", "，", ".", "!", "?", ";", ",")
    chunks = []
    buf = ""
    for ch in cleaned:
        cand = buf + ch
        if not _fits(cand) and buf.strip():
            chunks.append(buf.strip())
            buf = ch
        else:
            buf = cand
            if ch in seps and len(buf) >= 12:
                chunks.append(buf.strip())
                buf = ""
    if buf.strip():
        chunks.append(buf.strip())

    merged = []
    for seg in chunks:
        if merged and _fits(merged[-1] + seg):
            merged[-1] = merged[-1] + seg
        else:
            merged.append(seg)
    return merged


# 无障碍语音播报文案库（中文 + 可选双语模式）
_PROMPTS = {
    "boot_ready": (
        "社区无障碍求助桩已就绪，需要帮助请长按大按钮两秒。",
        "Community help post ready. Hold the big button for two seconds for help.",
    ),
    "hold_hint": (
        "如需求助，请长按大按钮两秒；如果误碰请直接松手。",
        "Please hold the button for two seconds to request help.",
    ),
    "holding_start": (
        "正在确认求助，请继续按住。",
        "Confirming help request, keep holding.",
    ),
    "help_confirmed": (
        "已收到您的求助，正在定位并通知社区志愿者，请原地安心等待。如误触请按取消键。",
        "Help request received. Locating and notifying community volunteers.",
    ),
    "sms_sent": (
        "已向值班志愿者发送您的位置信息。",
        "Your location has been sent to volunteers.",
    ),
    "dialing": (
        "正在为您接通志愿者语音电话，请稍候。",
        "Calling community volunteer now.",
    ),
    "call_connected": (
        "语音已接通，请直接对着设备说话。",
        "Voice call connected. Please speak now.",
    ),
    "callback_answered": (
        "志愿者回拨已自动接通，请直接通话。",
        "Volunteer callback answered automatically.",
    ),
    "wait_ack": (
        "求助信息已送达社区调度台，志愿者正在赶来，请留在长椅旁等待。",
        "Alert delivered to community dispatch. Please stay nearby.",
    ),
    "acked": (
        "社区志愿者已受理您的求助，正在赶往现场，请不要着急。",
        "Volunteer has accepted your request and is on the way.",
    ),
    "resolved": (
        "本次求助已完成处置，祝您出行平安。",
        "Help request resolved. Stay safe.",
    ),
    "cancelled": (
        "已为您取消本次求助，祝您散步愉快。",
        "Help request cancelled.",
    ),
    "tamper_alert": (
        "警告，检测到求助桩异常倾倒或震动，已上报社区运维。",
        "Warning, post tilt or shock detected.",
    ),
    "config_updated": (
        "求助桩参数与联系人列表已更新。",
        "Settings updated.",
    ),
    "ping_ok": (
        "社区无障碍求助桩巡检正常，通信与语音状态良好。",
        "Help post self check passed.",
    ),
}


class HelpPostFeedback:
    """管理 EC200U 原生 TTS 队列、三色 LED、外接警闪/蜂鸣/振动引脚与夜间引导照明灯。"""

    def __init__(self, cfg, audio_cls=None):
        self._audio_cls = audio_cls
        self._audio = None
        self.audio_ready = False
        self._queue = []
        self._speaking = False
        self._last_end_ms = 0
        self._chunk_gap_ms = 180
        self._speak_start_ms = 0
        self._max_chunk_ms = 12000
        self.spoken_log = []

        self.language_mode = cfg.get("language_mode", "zh")
        self.day_vol = int(cfg.get("day_speaker_vol", 5))
        self.night_vol = int(cfg.get("night_speaker_vol", 4))
        self.tts_vol = int(cfg.get("tts_volume", 78))
        self.tts_speed = int(cfg.get("tts_speed", 48))
        self.is_dark = False
        self.night_lamp_on = False

        self.led_g = None
        self.led_b = None
        self.led_r = None
        self.ext_strobe = None
        self.night_lamp = None
        self._blink_phase = False
        self._last_blink_ms = 0

        if machine is not None:
            self._init_pins(cfg)

    def _init_pins(self, cfg):
        for attr, name in (("led_g", "LED_GREEN"), ("led_b", "LED_BLUE"), ("led_r", "LED_RED")):
            try:
                setattr(self, attr, machine.Pin(name, machine.Pin.OUT, value=0))
            except Exception:
                pass
        strobe_pin = cfg.get("ext_strobe_pin", "PE13")
        if strobe_pin:
            try:
                self.ext_strobe = machine.Pin(strobe_pin, machine.Pin.OUT, value=0)
            except Exception:
                pass
        lamp_pin = cfg.get("night_lamp_pin", "PC3")
        if lamp_pin:
            try:
                self.night_lamp = machine.Pin(lamp_pin, machine.Pin.OUT, value=0)
            except Exception:
                pass

    def configure(self, cfg):
        self.language_mode = cfg.get("language_mode", self.language_mode)
        self.day_vol = int(cfg.get("day_speaker_vol", self.day_vol))
        self.night_vol = int(cfg.get("night_speaker_vol", self.night_vol))
        self.tts_vol = int(cfg.get("tts_volume", self.tts_vol))
        self.tts_speed = int(cfg.get("tts_speed", self.tts_speed))
        self._apply_audio_levels(urgent=False)

    def init_audio(self):
        try:
            if self._audio_cls is None:
                from quectel import Audio
                self._audio_cls = Audio
            self._audio = self._audio_cls()
            ok = bool(self._audio.init(self._on_audio_event))
            self.audio_ready = ok
            if ok:
                self._apply_audio_levels(urgent=False)
            return ok
        except Exception as e:
            print("[AUDIO] init skip:", e)
            self.audio_ready = False
            return False

    def _apply_audio_levels(self, urgent=False):
        if not self.audio_ready or self._audio is None:
            return
        spk = self.day_vol if (urgent or not self.is_dark) else self.night_vol
        try:
            self._audio.set_speaker_volume(spk)
            self._audio.tts_set_volume(self.tts_vol)
            self._audio.tts_set_speed(self.tts_speed)
        except Exception:
            pass

    def _on_audio_event(self, evt):
        tts_end = getattr(self._audio_cls, "TTS_END", 2)
        tts_stop = getattr(self._audio_cls, "TTS_STOP", 3)
        if evt in (tts_end, tts_stop):
            self._speaking = False
            self._last_end_ms = hp_clock.ticks_ms()

    def set_night_mode(self, is_dark, lamp_enabled=True):
        self.is_dark = bool(is_dark)
        self.night_lamp_on = bool(is_dark and lamp_enabled)
        if self.night_lamp is not None:
            try:
                self.night_lamp.value(1 if self.night_lamp_on else 0)
            except Exception:
                pass
        self._apply_audio_levels(urgent=False)

    def stop_speech(self):
        self._queue = []
        self._speaking = False
        if self.audio_ready and self._audio is not None:
            try:
                self._audio.tts_stop()
            except Exception:
                pass

    def speak(self, text, interrupt=False, urgent=False):
        if not text:
            return
        chunks = split_tts_chunks(text)
        if not chunks:
            return
        if interrupt:
            self.stop_speech()
        if urgent:
            self._apply_audio_levels(urgent=True)
        for seg in chunks:
            self._queue.append(seg)
        self.spoken_log.append({"text": str(text), "ts": hp_clock.unix_now()})
        if len(self.spoken_log) > 20:
            self.spoken_log.pop(0)
        print("[TTS]", text)

    def speak_prompt(self, key, extra_zh="", interrupt=False, urgent=False):
        zh, en = _PROMPTS.get(key, ("", ""))
        text = zh + (extra_zh or "")
        if self.language_mode == "bilingual" and en:
            text = text + " " + en
        self.speak(text, interrupt=interrupt, urgent=urgent)

    def poll_tts(self, now_ms=None):
        if now_ms is None:
            now_ms = hp_clock.ticks_ms()
        if self._speaking:
            if hp_clock.ticks_diff(now_ms, self._speak_start_ms) > self._max_chunk_ms:
                self._speaking = False
                self._last_end_ms = now_ms
            return
        if not self._queue:
            return
        if self._last_end_ms and hp_clock.ticks_diff(now_ms, self._last_end_ms) < self._chunk_gap_ms:
            return
        seg = self._queue.pop(0)
        if self.audio_ready and self._audio is not None:
            try:
                self._audio.tts_play(seg)
                self._speaking = True
                self._speak_start_ms = now_ms
            except Exception as e:
                print("[TTS] play warn:", e)
                self._speaking = False
                self._last_end_ms = now_ms
        else:
            # 无硬件/仿真环境直接消费队列
            self._last_end_ms = now_ms

    def _set_led(self, g, b, r, strobe=0):
        for pin, val in ((self.led_g, g), (self.led_b, b), (self.led_r, r), (self.ext_strobe, strobe)):
            if pin is not None:
                try:
                    pin.value(1 if val else 0)
                except Exception:
                    pass

    def update_indicators(self, fsm_state, net_online, tamper_active=False, now_ms=None):
        """
        声光振同步无障碍状态指示：
        - IDLE 在线: 绿灯常亮（离线红灯常亮）；
        - DEBOUNCE 按住确认中: 蓝灯快闪 + 外接提醒轻脉动；
        - LOCATE / SMS_BROADCAST / CALL_ROUND_ROBIN: 红灯 200ms 高频爆闪 + 外接警闪/振动同步；
        - IN_CALL 双向对讲: 蓝灯常亮 + 绿灯闪烁；
        - WAIT_ACK: 红绿交替闪烁提示已送达等待赶来；
        - tamper_active 立柱异常: 红蓝交替爆闪。
        """
        if now_ms is None:
            now_ms = hp_clock.ticks_ms()
        period = 200 if fsm_state in (
            hp_config.STATE_DEBOUNCE,
            hp_config.STATE_LOCATE,
            hp_config.STATE_SMS_BROADCAST,
            hp_config.STATE_CALL_ROUND_ROBIN,
        ) or tamper_active else 550
        if hp_clock.ticks_diff(now_ms, self._last_blink_ms) >= period:
            self._last_blink_ms = now_ms
            self._blink_phase = not self._blink_phase

        p = self._blink_phase
        if tamper_active:
            self._set_led(0, 1 if p else 0, 0 if p else 1, 1 if p else 0)
        elif fsm_state == hp_config.STATE_DEBOUNCE:
            self._set_led(0, 1 if p else 0, 0, 1 if p else 0)
        elif fsm_state in (hp_config.STATE_LOCATE, hp_config.STATE_SMS_BROADCAST, hp_config.STATE_CALL_ROUND_ROBIN):
            self._set_led(0, 0, 1 if p else 0, 1 if p else 0)
        elif fsm_state == hp_config.STATE_IN_CALL:
            self._set_led(1 if p else 0, 1, 0, 0)
        elif fsm_state == hp_config.STATE_WAIT_ACK:
            self._set_led(1 if p else 0, 0, 0 if p else 1, 1 if p else 0)
        elif fsm_state == hp_config.STATE_CANCELLED:
            self._set_led(1, 0, 0, 0)
        else:
            if net_online:
                self._set_led(1, 0, 0, 0)
            else:
                self._set_led(0, 0, 1, 0)

    def deinit(self):
        self.stop_speech()
        self._set_led(0, 0, 0, 0)
        if self.night_lamp is not None:
            try:
                self.night_lamp.value(0)
            except Exception:
                pass
        if self._audio is not None and self.audio_ready:
            try:
                self._audio.deinit()
            except Exception:
                pass
        self.audio_ready = False
