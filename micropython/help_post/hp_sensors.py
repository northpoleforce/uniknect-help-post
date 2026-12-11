# hp_sensors.py - 无障碍双按键防误触 + LIS2DH12TR 立柱倾倒/防拆监测 + GL5528 夜间照明 + AHT20 环境采集

import math
import struct
import hp_clock
import hp_geo

try:
    import machine
except ImportError:
    machine = None

try:
    import pyb
except ImportError:
    pyb = None

_LIS2DH12_ADDR = 0x19
_GRAVITY = 9.80665


class AccessibleButtonController:
    """
    社区无障碍求助桩双按键控制器：
    - 求助大按钮（板载 SW=PC13 高电平有效 + 外接防水蘑菇头 D2=PF15 低电平有效并联）：
      按下超过 debounce_ms 进入 DEBOUNCE 阶段并提供声光振即时反馈；
      持续按住满 trigger_hold_ms（默认 2000ms）立即发出 "help_confirm"；
      未满长按时长松手发出 "short_tap"（待机态语音提示“请长按两秒求助”，求助活跃/取消窗内充当无外设误触取消键）。
    - 独立取消按钮（外接绿色取消键 D5=PE11 低电平有效）：
      消抖确认后发出 "cancel_press"，随时撤回误触求助。
    """

    def __init__(self, trigger_hold_ms=2000, debounce_ms=60):
        self.trigger_hold_ms = int(trigger_hold_ms)
        self.debounce_ms = int(debounce_ms)
        self._help_down = False
        self._help_start_ms = 0
        self._help_debounced = False
        self._help_confirmed = False
        self._cancel_down = False
        self._cancel_start_ms = 0
        self._cancel_fired = False

    def configure(self, trigger_hold_ms=None, debounce_ms=None):
        if trigger_hold_ms is not None:
            self.trigger_hold_ms = max(300, int(trigger_hold_ms))
        if debounce_ms is not None:
            self.debounce_ms = max(20, int(debounce_ms))

    def hold_progress(self, now_ms):
        if not self._help_down or not self._help_debounced:
            return 0.0
        if self._help_confirmed:
            return 1.0
        elapsed = max(0, hp_clock.ticks_diff(now_ms, self._help_start_ms))
        return min(1.0, round(float(elapsed) / float(max(1, self.trigger_hold_ms)), 2))

    def update(self, help_active, cancel_active, now_ms):
        """
        返回 (event_name, progress_float):
          event_name 可为: None / "hold_start" / "holding" / "help_confirm" / "short_tap" / "cancel_press"
        """
        if cancel_active:
            if not self._cancel_down:
                self._cancel_down = True
                self._cancel_start_ms = now_ms
                self._cancel_fired = False
            elif not self._cancel_fired and hp_clock.ticks_diff(now_ms, self._cancel_start_ms) >= self.debounce_ms:
                self._cancel_fired = True
                return "cancel_press", 0.0
        else:
            self._cancel_down = False
            self._cancel_fired = False

        if help_active:
            if not self._help_down:
                self._help_down = True
                self._help_start_ms = now_ms
                self._help_debounced = False
                self._help_confirmed = False
                return None, 0.0
            elapsed = hp_clock.ticks_diff(now_ms, self._help_start_ms)
            if not self._help_debounced and elapsed >= self.debounce_ms:
                self._help_debounced = True
                if elapsed >= self.trigger_hold_ms:
                    self._help_confirmed = True
                    return "help_confirm", 1.0
                return "hold_start", self.hold_progress(now_ms)
            if self._help_debounced and not self._help_confirmed:
                if elapsed >= self.trigger_hold_ms:
                    self._help_confirmed = True
                    return "help_confirm", 1.0
                return "holding", self.hold_progress(now_ms)
            return None, 1.0 if self._help_confirmed else 0.0
        else:
            if self._help_down:
                was_debounced = self._help_debounced
                was_confirmed = self._help_confirmed
                self._help_down = False
                self._help_debounced = False
                self._help_confirmed = False
                if was_debounced and not was_confirmed:
                    return "short_tap", 0.0
            return None, 0.0


class PostIntegrityMonitor:
    """
    基于板载 LIS2DH12TR 的求助桩立柱倾倒与防拆破坏检测器（STM32 与 PC 单测同源）：
    - 标定立柱垂直安装时的重力基准向量；
    - 持续倾斜超过 tilt_alarm_deg 达 tilt_hold_s 秒 -> 触发 tamper_tilt（立柱倾倒/被撞歪）；
    - 瞬时冲击合加速度达到 shock_alarm_g -> 触发 tamper_shock（暴力敲砸/撬动破坏）。
    """

    def __init__(self, tilt_alarm_deg=35.0, tilt_hold_s=3.0, shock_alarm_g=3.2, cooldown_s=25, baseline=None):
        self.tilt_alarm_deg = float(tilt_alarm_deg)
        self.tilt_hold_ms = int(float(tilt_hold_s) * 1000)
        self.shock_alarm_g = float(shock_alarm_g)
        self.cooldown_ms = int(float(cooldown_s) * 1000)

        self.baseline = None
        if isinstance(baseline, dict) and "x" in baseline and "y" in baseline and "z" in baseline:
            self.set_baseline(baseline["x"], baseline["y"], baseline["z"])

        self.last_tilt_deg = 0.0
        self.last_mag_g = 1.0
        self.peak_shock_g = 1.0
        self.is_tilted = False
        self._tilt_start_ms = None
        self._tilt_latched = False
        self._last_tilt_alarm_ms = -1000000
        self._last_shock_alarm_ms = -1000000

    def configure(self, tilt_alarm_deg=None, tilt_hold_s=None, shock_alarm_g=None, cooldown_s=None):
        if tilt_alarm_deg is not None:
            self.tilt_alarm_deg = float(tilt_alarm_deg)
        if tilt_hold_s is not None:
            self.tilt_hold_ms = int(float(tilt_hold_s) * 1000)
        if shock_alarm_g is not None:
            self.shock_alarm_g = float(shock_alarm_g)
        if cooldown_s is not None:
            self.cooldown_ms = int(float(cooldown_s) * 1000)

    def set_baseline(self, ax, ay, az):
        mag = math.sqrt(ax * ax + ay * ay + az * az)
        if mag < 1.0:
            return None
        self.baseline = (ax / mag, ay / mag, az / mag)
        self._tilt_start_ms = None
        self._tilt_latched = False
        self.is_tilted = False
        self.last_tilt_deg = 0.0
        return {"x": round(self.baseline[0], 4), "y": round(self.baseline[1], 4), "z": round(self.baseline[2], 4)}

    def update(self, ax, ay, az, now_ms=None, enabled=True):
        """返回 (alarm_type, detail_dict) 或 (None, None)。"""
        if now_ms is None:
            now_ms = hp_clock.ticks_ms()
        mag = math.sqrt(ax * ax + ay * ay + az * az)
        mag_g = mag / _GRAVITY
        self.last_mag_g = round(mag_g, 2)
        if mag_g > self.peak_shock_g:
            self.peak_shock_g = round(mag_g, 2)

        # 首次收到稳定静止样本时自动锁定基准姿态
        if self.baseline is None and 0.75 <= mag_g <= 1.25:
            self.set_baseline(ax, ay, az)

        tilt_deg = 0.0
        if self.baseline is not None and mag > 0.5:
            nx, ny, nz = ax / mag, ay / mag, az / mag
            dot = self.baseline[0] * nx + self.baseline[1] * ny + self.baseline[2] * nz
            if dot > 1.0:
                dot = 1.0
            elif dot < -1.0:
                dot = -1.0
            tilt_deg = math.degrees(math.acos(dot))
        self.last_tilt_deg = round(tilt_deg, 1)

        if not enabled:
            return None, None

        # 1. 剧烈撞击/暴力破坏检测
        if mag_g >= self.shock_alarm_g:
            if hp_clock.ticks_diff(now_ms, self._last_shock_alarm_ms) >= self.cooldown_ms:
                self._last_shock_alarm_ms = now_ms
                return "tamper_shock", {
                    "shock_g": round(mag_g, 2),
                    "tilt_deg": self.last_tilt_deg,
                }

        # 2. 立柱持续倾倒检测（避开冲击瞬间的动态加速度干扰）
        if 0.65 <= mag_g <= 1.45:
            if tilt_deg >= self.tilt_alarm_deg:
                if self._tilt_start_ms is None:
                    self._tilt_start_ms = now_ms
                hold_ms = hp_clock.ticks_diff(now_ms, self._tilt_start_ms)
                if hold_ms >= self.tilt_hold_ms:
                    self.is_tilted = True
                    if (not self._tilt_latched) and hp_clock.ticks_diff(now_ms, self._last_tilt_alarm_ms) >= self.cooldown_ms:
                        self._tilt_latched = True
                        self._last_tilt_alarm_ms = now_ms
                        return "tamper_tilt", {
                            "tilt_deg": self.last_tilt_deg,
                            "hold_s": round(hold_ms / 1000.0, 1),
                        }
            else:
                self._tilt_start_ms = None
                if tilt_deg < self.tilt_alarm_deg * 0.6:
                    self.is_tilted = False
                    self._tilt_latched = False

        return None, None


class LightHysteresis:
    """GL5528 光敏电阻滞回控制器：夜间自动开启无障碍求助桩引导背光，防止路人遮挡引起频繁开关。"""

    def __init__(self, dark_v_on=2.45, dark_v_off=2.15, high_is_dark=True):
        self.dark_v_on = float(dark_v_on)
        self.dark_v_off = float(dark_v_off)
        self.high_is_dark = bool(high_is_dark)
        self.is_dark = False

    def configure(self, dark_v_on=None, dark_v_off=None, high_is_dark=None):
        if dark_v_on is not None:
            self.dark_v_on = float(dark_v_on)
        if dark_v_off is not None:
            self.dark_v_off = float(dark_v_off)
        if high_is_dark is not None:
            self.high_is_dark = bool(high_is_dark)

    def update(self, voltage_v):
        if voltage_v is None:
            return self.is_dark, False
        prev = self.is_dark
        v = float(voltage_v)
        if self.high_is_dark:
            if not self.is_dark and v >= self.dark_v_on:
                self.is_dark = True
            elif self.is_dark and v <= self.dark_v_off:
                self.is_dark = False
        else:
            if not self.is_dark and v <= self.dark_v_on:
                self.is_dark = True
            elif self.is_dark and v >= self.dark_v_off:
                self.is_dark = False
        return self.is_dark, (self.is_dark != prev)


class HelpPostSensors:
    """统一封装 UniKnect Gen1 Pro 的按键、LIS2DH12TR(0x19)、AHT20(0x38)、GL5528(PC5) 与电源电压。"""

    def __init__(self, cfg, baseline=None):
        self.i2c = None
        self.aht = None
        self.imu = None
        self._imu_direct = False
        self.ldr = None
        self.sw = None
        self.ext_help = None
        self.ext_cancel = None
        self.batt_adc = None
        self._adcall = None
        self._batt_divider = float(cfg.get("batt_divider_ratio", 2.0))

        self.buttons = AccessibleButtonController(
            trigger_hold_ms=cfg.get("trigger_hold_ms", 2000),
            debounce_ms=cfg.get("debounce_ms", 60),
        )
        self.integrity = PostIntegrityMonitor(
            tilt_alarm_deg=cfg.get("tilt_alarm_deg", 35.0),
            tilt_hold_s=cfg.get("tilt_hold_s", 3.0),
            shock_alarm_g=cfg.get("shock_alarm_g", 3.2),
            cooldown_s=cfg.get("tamper_cooldown_s", 25),
            baseline=baseline,
        )
        self.light = LightHysteresis(
            dark_v_on=cfg.get("ldr_dark_v_on", 2.45),
            dark_v_off=cfg.get("ldr_dark_v_off", 2.15),
            high_is_dark=cfg.get("ldr_high_is_dark", True),
        )

        self.last_temp = None
        self.last_humi = None
        self.last_lux_v = None
        self.last_voltage_v = 3.28
        self.voltage_source = "stm32_vbat"
        self.last_accel = (0.0, 0.0, _GRAVITY)
        self.i2c_addrs = []

        if machine is not None:
            self._init_gpio(cfg)
            self._init_i2c()

    def _init_gpio(self, cfg):
        try:
            self.sw = machine.Pin("SW", machine.Pin.IN)
        except Exception as e:
            print("[SENS] SW init warn:", e)

        ext_h = cfg.get("ext_help_pin", "PF15")
        if ext_h:
            try:
                self.ext_help = machine.Pin(ext_h, machine.Pin.IN, machine.Pin.PULL_UP)
            except Exception as e:
                print("[SENS] ext_help init warn:", e)

        ext_c = cfg.get("ext_cancel_pin", "PE11")
        if ext_c:
            try:
                self.ext_cancel = machine.Pin(ext_c, machine.Pin.IN, machine.Pin.PULL_UP)
            except Exception as e:
                print("[SENS] ext_cancel init warn:", e)

        try:
            self.ldr = machine.ADC(machine.Pin("C5"))
        except Exception as e:
            print("[SENS] LDR init warn:", e)

        batt_pin = cfg.get("batt_adc_pin", "")
        if batt_pin:
            try:
                self.batt_adc = machine.ADC(machine.Pin(batt_pin))
                self.voltage_source = "ext_battery"
            except Exception:
                self.batt_adc = None

        if pyb is not None and hasattr(pyb, "ADCAll"):
            try:
                self._adcall = pyb.ADCAll(12, 0x70000)
            except Exception:
                self._adcall = None

    def _init_i2c(self):
        try:
            self.i2c = machine.I2C(1, freq=400000)
            addrs = self.i2c.scan()
            self.i2c_addrs = ["0x%02x" % a for a in addrs]
        except Exception as e:
            print("[SENS] I2C1 init warn:", e)
            return

        if _LIS2DH12_ADDR in addrs:
            try:
                who = self.i2c.readfrom_mem(_LIS2DH12_ADDR, 0x0F, 1)[0]
                if who == 0x33:
                    # CTRL_REG1 (0x20): 0x47 -> 50Hz ODR, 正常模式, XYZ 使能
                    self.i2c.writeto_mem(_LIS2DH12_ADDR, 0x20, b"\x47")
                    # CTRL_REG4 (0x23): 0xA8 -> BDU=1, ±8g 量程, 12-bit 高分辨率 (4mg/LSB)
                    self.i2c.writeto_mem(_LIS2DH12_ADDR, 0x23, b"\xA8")
                    self._imu_direct = True
            except Exception as e:
                print("[SENS] LIS2DH12 direct cfg warn:", e)
            if not self._imu_direct:
                try:
                    from lis2dh12 import LIS2DH12
                    self.imu = LIS2DH12(self.i2c)
                except Exception as e:
                    print("[SENS] LIS2DH12 lib warn:", e)

        if 0x38 in addrs:
            try:
                from ahtx0 import AHT20
                self.aht = AHT20(self.i2c)
            except Exception as e:
                print("[SENS] AHT20 init warn:", e)

    def poll_buttons(self, now_ms=None):
        if now_ms is None:
            now_ms = hp_clock.ticks_ms()
        sw_pressed = bool(self.sw.value()) if self.sw is not None else False
        ext_help_pressed = (self.ext_help.value() == 0) if self.ext_help is not None else False
        ext_cancel_pressed = (self.ext_cancel.value() == 0) if self.ext_cancel is not None else False
        return self.buttons.update(sw_pressed or ext_help_pressed, ext_cancel_pressed, now_ms)

    def read_accel_ms2(self):
        if self._imu_direct and self.i2c is not None:
            try:
                raw = self.i2c.readfrom_mem(_LIS2DH12_ADDR, 0x28 | 0x80, 6)
                xr, yr, zr = struct.unpack("<hhh", raw)
                scale = 0.004 * _GRAVITY
                acc = (round((xr >> 4) * scale, 3), round((yr >> 4) * scale, 3), round((zr >> 4) * scale, 3))
                self.last_accel = acc
                return acc
            except Exception:
                pass
        if self.imu is not None:
            try:
                ax, ay, az = self.imu.acceleration
                acc = (round(float(ax), 3), round(float(ay), 3), round(float(az), 3))
                self.last_accel = acc
                return acc
            except Exception:
                pass
        return self.last_accel

    def read_environment(self):
        if self.aht is not None:
            try:
                self.last_temp = round(float(self.aht.temperature), 1)
                self.last_humi = round(float(self.aht.relative_humidity), 1)
            except Exception:
                pass
        if self.ldr is not None:
            try:
                val12 = (self.ldr.read_u16() >> 4) & 0xFFF
                self.last_lux_v = round((val12 * 3.3) / 4095.0, 2)
            except Exception:
                pass
        return {
            "temp_c": self.last_temp,
            "humi_pct": self.last_humi,
            "lux_v": self.last_lux_v,
            "is_dark": self.light.is_dark,
        }

    def read_power(self):
        if self.batt_adc is not None:
            try:
                val12 = (self.batt_adc.read_u16() >> 4) & 0xFFF
                v = ((val12 * 3.3) / 4095.0) * self._batt_divider
                self.last_voltage_v = round(v, 2)
                self.voltage_source = "ext_battery"
            except Exception:
                pass
        elif self._adcall is not None:
            try:
                v = float(self._adcall.read_core_vbat())
                if 1.5 <= v <= 4.5:
                    self.last_voltage_v = round(v, 2)
                    self.voltage_source = "stm32_vbat"
            except Exception:
                pass
        return {
            "voltage_v": self.last_voltage_v,
            "battery_pct": hp_geo.voltage_to_pct(self.last_voltage_v, self.voltage_source),
            "voltage_source": self.voltage_source,
        }
