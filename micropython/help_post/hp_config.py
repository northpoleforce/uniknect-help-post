# hp_config.py - 社区无障碍求助按钮默认配置、校验与常量定义

STATE_IDLE = "IDLE"
STATE_DEBOUNCE = "DEBOUNCE"
STATE_LOCATE = "LOCATE"
STATE_SMS_BROADCAST = "SMS_BROADCAST"
STATE_CALL_ROUND_ROBIN = "CALL_ROUND_ROBIN"
STATE_IN_CALL = "IN_CALL"
STATE_WAIT_ACK = "WAIT_ACK"
STATE_CANCELLED = "CANCELLED"

DEFAULT_CONFIG = {
    "device_id": "help_post_01",
    "post_name": "中山公园东门无障碍长椅 03 号桩",
    "post_zone": "长宁区中山公园东门无障碍步道",
    "post_landmark": "东门无障碍通道西侧第2张长椅旁",
    # 固定桩位基准坐标（仅在 GNSS 与 LBS 均未获取时作为兜底，并显式标明 site_fixed）
    "post_lat": 31.221912,
    "post_lon": 121.416780,
    # 4G MQTT 主备连接配置（默认公共测试 Broker，可按需替换为自建私有 Mosquitto IP/域名）
    "mqtt_broker": "broker.emqx.io",
    "mqtt_port": 1883,
    "mqtt_backup_broker": "",
    "mqtt_backup_port": 1883,
    "mqtt_topic_prefix": "uniknect/help_post",
    "mqtt_user": "",
    "mqtt_password": "",
    # 无障碍触发与防误触参数
    "trigger_hold_ms": 2000,      # 长按 2.0 秒触发求助，防止路人误碰
    "debounce_ms": 60,            # 机械按键消抖时间
    "cancel_window_s": 5,         # 触发后 5 秒内按取消键可立即撤回误触
    # 短超时定位与后台补发参数（防 GNSS 冷启动卡死）
    "locate_timeout_s": 4,        # 按下后最多先等 4 秒抓新鲜 GNSS，超时立即先发“求助中”
    "gnss_followup_timeout_s": 90,# 发出求助后后台继续追踪 GNSS 90 秒，拿到锁星立即补发
    "gnss_bg_poll_s": 30,         # 待机后台刷新 GNSS 缓存间隔
    "enable_gnss": True,
    "enable_lbs": True,
    "map_link_mode": "amap",      # amap(高德GCJ-02) / google(WGS-84) / both
    # 短信与语音呼叫策略（需 S501=USIM 插入开通语音短信的手机卡；默认安全关闭真实外呼防误拨占位号）
    "enable_sms": True,
    "enable_real_sms": False,
    "sms_followup_on_gnss": True,
    "sms_on_cancel": True,
    "enable_voice_round_robin": True,
    "enable_real_voice": False,
    "call_ring_timeout_s": 22,    # 单个志愿者无人接听超时自动挂断切下一位
    "auto_answer_enabled": True,  # 外部志愿者回拨自动接听对讲（电梯紧急对讲机制）
    "auto_answer_rings": 2,       # 振铃 2 次后自动 answer() 接通免提对讲
    "auto_answer_whitelist_only": False,
    # 社区志愿者/网格员紧急联系人列表（按 priority 顺序轮询）
    "contacts": [
        {
            "name": "陈阿姨（社区网格员）",
            "role": "网格值守",
            "phone": "13800138001",
            "sms": True,
            "voice": True,
            "priority": 1,
        },
        {
            "name": "林工（公园无障碍志愿队）",
            "role": "机动志愿者",
            "phone": "13800138002",
            "sms": True,
            "voice": True,
            "priority": 2,
        },
        {
            "name": "物业24h总值班室",
            "role": "兜底值班",
            "phone": "13800138003",
            "sms": True,
            "voice": True,
            "priority": 3,
        },
    ],
    # 立柱倾倒与暴力破坏检测（板载 LIS2DH12TR 0x19）
    "tamper_enabled": True,
    "tilt_alarm_deg": 35.0,       # 偏离正常立柱姿态超过 35°
    "tilt_hold_s": 3.0,           # 持续倾斜 3 秒判定倾倒，过滤短暂扶靠
    "shock_alarm_g": 3.2,         # 瞬时冲击超过 3.2g 判定疑似撞击/破坏
    "tamper_cooldown_s": 25,
    # 夜间引导照明联动（板载 GL5528 PC5 光敏电阻，下臂分压，越暗电压越高）
    "night_light_enabled": True,
    "ldr_dark_v_on": 2.45,
    "ldr_dark_v_off": 2.15,
    "ldr_high_is_dark": True,
    # 语音无障碍反馈设置
    "language_mode": "zh",        # zh(中文) / bilingual(中英双语)
    "day_speaker_vol": 5,         # 0~5 级
    "night_speaker_vol": 4,       # 夜间常规提醒降 1 级，求助播报依然清晰
    "tts_volume": 78,             # 0~100
    "tts_speed": 48,              # 0~100，略缓便于老人听清
    # 硬件外设映射（使用 STM32 原生引脚名，规避 Pin('D8') 误占 USART3 REPL）
    "ext_help_pin": "PF15",       # Arduino D2 外接防水蘑菇头大按钮（上拉，按下接地）
    "ext_cancel_pin": "PE11",     # Arduino D5 外接绿色取消误触按钮（上拉，按下接地）
    "ext_strobe_pin": "PE13",     # Arduino D3 外接警闪灯/蜂鸣器/振动提示同步输出
    "night_lamp_pin": "PC3",      # Arduino A2 外接夜间引导照明 LED
    "batt_adc_pin": "",           # 可选太阳能/外部电池分压 ADC 引脚
    "batt_divider_ratio": 2.0,
    # 运维心跳与低功耗巡检模式
    "heartbeat_interval_s": 60,   # 演示默认 60s；野外可调至 3600s 或 86400s 日报模式
    "low_power_daily_mode": False,
    "sim_offline": False,
}

# 允许远程热更新的安全边界
_NUM_LIMITS = {
    "trigger_hold_ms": (300, 6000),
    "debounce_ms": (20, 300),
    "cancel_window_s": (0, 20),
    "locate_timeout_s": (1, 20),
    "gnss_followup_timeout_s": (15, 180),
    "gnss_bg_poll_s": (10, 600),
    "call_ring_timeout_s": (8, 60),
    "auto_answer_rings": (1, 8),
    "tilt_alarm_deg": (15.0, 80.0),
    "tilt_hold_s": (1.0, 15.0),
    "shock_alarm_g": (1.8, 7.5),
    "tamper_cooldown_s": (5, 300),
    "ldr_dark_v_on": (0.5, 3.2),
    "ldr_dark_v_off": (0.3, 3.1),
    "day_speaker_vol": (1, 5),
    "night_speaker_vol": (1, 5),
    "tts_volume": (20, 100),
    "tts_speed": (20, 80),
    "heartbeat_interval_s": (15, 86400),
    "post_lat": (-90.0, 90.0),
    "post_lon": (-180.0, 180.0),
}


def clone_default_config():
    cfg = {}
    for k, v in DEFAULT_CONFIG.items():
        if isinstance(v, list):
            cfg[k] = [dict(item) if isinstance(item, dict) else item for item in v]
        else:
            cfg[k] = v
    return cfg


def sanitize_contacts(raw_contacts):
    if not isinstance(raw_contacts, list):
        return []
    cleaned = []
    for idx, item in enumerate(raw_contacts):
        if not isinstance(item, dict):
            continue
        phone = str(item.get("phone", "")).strip()
        if not phone:
            continue
        cleaned.append(
            {
                "name": str(item.get("name", "志愿者%d" % (idx + 1))).strip()[:32],
                "role": str(item.get("role", "社区志愿者")).strip()[:24],
                "phone": phone[:24],
                "sms": bool(item.get("sms", True)),
                "voice": bool(item.get("voice", True)),
                "priority": int(item.get("priority", idx + 1)),
            }
        )
    cleaned.sort(key=lambda c: c.get("priority", 99))
    return cleaned[:8]


def merge_and_validate_config(base_cfg, patch):
    cfg = dict(base_cfg)
    if not isinstance(patch, dict):
        return cfg

    for k, v in patch.items():
        if k not in DEFAULT_CONFIG:
            continue
        if k == "contacts":
            cfg["contacts"] = sanitize_contacts(v)
            continue
        if k in _NUM_LIMITS:
            lo, hi = _NUM_LIMITS[k]
            try:
                num = float(v) if isinstance(DEFAULT_CONFIG[k], float) else int(float(v))
                if num < lo:
                    num = lo
                elif num > hi:
                    num = hi
                cfg[k] = num
            except Exception:
                pass
            continue
        if isinstance(DEFAULT_CONFIG[k], bool):
            cfg[k] = bool(v)
            continue
        if k == "language_mode":
            if str(v) in ("zh", "bilingual"):
                cfg[k] = str(v)
            continue
        if k == "map_link_mode":
            if str(v) in ("amap", "google", "both"):
                cfg[k] = str(v)
            continue
        if isinstance(DEFAULT_CONFIG[k], str):
            cfg[k] = str(v).strip()[:96]

    # 保证滞回阈值方向合理（高阻暗环境下 on >= off + 0.1）
    if cfg.get("ldr_high_is_dark", True):
        if cfg["ldr_dark_v_off"] >= cfg["ldr_dark_v_on"] - 0.1:
            cfg["ldr_dark_v_off"] = round(max(0.3, cfg["ldr_dark_v_on"] - 0.3), 2)
    return cfg
