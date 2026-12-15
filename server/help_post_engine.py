# help_post_engine.py - 社区无障碍求助按钮 SQLite 调度与运维引擎（幂等去重、坐标跃迁、短信/语音日志、每日在线日报）

import json
import os
import sqlite3
import sys
import threading
import time

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
MP_HP_DIR = os.path.abspath(os.path.join(SERVER_DIR, "..", "micropython", "help_post"))
if MP_HP_DIR not in sys.path:
    sys.path.insert(0, MP_HP_DIR)

import hp_config
import hp_geo
from help_post_webhook import approved_url, post_webhook


def _now_ts():
    return int(time.time())


def _safe_event_ts(raw_ts):
    now = _now_ts()
    try:
        v = int(raw_ts)
        if 1700000000 <= v <= now + 86400:
            return v
    except Exception:
        pass
    return now


def _local_day(ts=None):
    return time.strftime("%Y-%m-%d", time.localtime(ts or time.time()))


def _local_time_str(ts=None):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts or time.time()))


class HelpPostStore:
    """线程安全的社区无障碍求助调度数据库。"""

    def __init__(self, db_path):
        self.db_path = db_path
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._init_schema()

    def _init_schema(self):
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS posts (
                device_id TEXT PRIMARY KEY,
                post_name TEXT DEFAULT '',
                post_zone TEXT DEFAULT '',
                post_landmark TEXT DEFAULT '',
                fsm_state TEXT DEFAULT 'IDLE',
                active_event_id TEXT,
                active_acked INTEGER DEFAULT 0,
                active_acked_by TEXT DEFAULT '',
                call_state TEXT DEFAULT 'IDLE',
                current_phone TEXT DEFAULT '',
                tamper_active INTEGER DEFAULT 0,
                tilt_deg REAL DEFAULT 0.0,
                mag_g REAL DEFAULT 1.0,
                lat REAL,
                lon REAL,
                gcj_lat REAL,
                gcj_lon REAL,
                amap_url TEXT DEFAULT '',
                google_url TEXT DEFAULT '',
                loc_source TEXT DEFAULT 'site_fixed',
                loc_source_cn TEXT DEFAULT '',
                location_age_s INTEGER,
                satellites INTEGER DEFAULT 0,
                temp_c REAL,
                humi_pct REAL,
                lux_v REAL,
                is_dark INTEGER DEFAULT 0,
                night_lamp_on INTEGER DEFAULT 0,
                voltage_v REAL,
                battery_pct INTEGER,
                voltage_source TEXT DEFAULT 'stm32_vbat',
                rsrp INTEGER,
                sinr REAL,
                net_online INTEGER DEFAULT 0,
                mqtt_online INTEGER DEFAULT 0,
                active_broker TEXT DEFAULT '',
                ip TEXT DEFAULT '',
                storage_media TEXT DEFAULT 'UFS',
                offline_queue INTEGER DEFAULT 0,
                mem_free INTEGER,
                capabilities_json TEXT DEFAULT '{}',
                config_json TEXT DEFAULT '{}',
                stats_json TEXT DEFAULT '{}',
                is_demo INTEGER DEFAULT 0,
                last_seen_ts INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS incidents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                dup_count INTEGER DEFAULT 1,
                type TEXT NOT NULL,
                status TEXT DEFAULT 'active',
                trigger TEXT DEFAULT '',
                post_name TEXT DEFAULT '',
                post_landmark TEXT DEFAULT '',
                initial_lat REAL,
                initial_lon REAL,
                initial_loc_source TEXT DEFAULT '',
                lat REAL,
                lon REAL,
                gcj_lat REAL,
                gcj_lon REAL,
                amap_url TEXT DEFAULT '',
                google_url TEXT DEFAULT '',
                loc_source TEXT DEFAULT '',
                loc_source_cn TEXT DEFAULT '',
                location_age_s INTEGER,
                satellites INTEGER DEFAULT 0,
                gnss_upgraded INTEGER DEFAULT 0,
                temp_c REAL,
                humi_pct REAL,
                voltage_v REAL,
                tilt_deg REAL,
                shock_g REAL,
                acked_by TEXT DEFAULT '',
                acked_ts INTEGER,
                resolved_by TEXT DEFAULT '',
                resolved_note TEXT DEFAULT '',
                resolved_ts INTEGER,
                cancel_reason TEXT DEFAULT '',
                queued_retry INTEGER DEFAULT 0,
                created_ts INTEGER NOT NULL,
                updated_ts INTEGER NOT NULL,
                raw_json TEXT DEFAULT '{}',
                UNIQUE(device_id, event_id)
            );

            CREATE TABLE IF NOT EXISTS comm_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT NOT NULL,
                event_id TEXT DEFAULT '',
                channel TEXT NOT NULL,
                action TEXT NOT NULL,
                contact_name TEXT DEFAULT '',
                phone TEXT DEFAULT '',
                mode TEXT DEFAULT '',
                ok INTEGER DEFAULT 0,
                text TEXT DEFAULT '',
                detail_json TEXT DEFAULT '{}',
                ts INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS heartbeats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT NOT NULL,
                day TEXT NOT NULL,
                voltage_v REAL,
                battery_pct INTEGER,
                rsrp INTEGER,
                sinr REAL,
                temp_c REAL,
                humi_pct REAL,
                lux_v REAL,
                night_lamp_on INTEGER DEFAULT 0,
                tilt_deg REAL,
                loc_source TEXT DEFAULT '',
                storage_media TEXT DEFAULT '',
                offline_queue INTEGER DEFAULT 0,
                reason TEXT DEFAULT 'periodic',
                ts INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS commands (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT NOT NULL,
                action TEXT NOT NULL,
                payload_json TEXT DEFAULT '{}',
                delivered_brokers TEXT DEFAULT '',
                ts INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_incidents_ts ON incidents(created_ts DESC);
            CREATE INDEX IF NOT EXISTS idx_comm_logs_ts ON comm_logs(ts DESC);
            CREATE INDEX IF NOT EXISTS idx_heartbeats_day ON heartbeats(device_id, day, ts DESC);
            """
        )
        self._conn.commit()

    def close(self):
        with self._lock:
            self._conn.close()

    def get_setting(self, key, default=""):
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return row["value"] if row else default

    def set_setting(self, key, value):
        with self._lock:
            self._conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value or "")),
            )
            self._conn.commit()

    def _enrich_geo(self, data):
        lat = data.get("lat")
        lon = data.get("lon")
        gcj_lat = data.get("gcj_lat")
        gcj_lon = data.get("gcj_lon")
        amap_url = data.get("amap_url") or ""
        google_url = data.get("google_url") or ""
        label = data.get("device_id") or "HelpPost"
        if lat is not None and lon is not None:
            if gcj_lat is None or gcj_lon is None:
                gcj_lat, gcj_lon = hp_geo.wgs84_to_gcj02(lat, lon)
            if not amap_url:
                amap_url = hp_geo.build_amap_url(lat, lon, label=label)
            if not google_url:
                google_url = hp_geo.build_google_maps_url(lat, lon)
        return lat, lon, gcj_lat, gcj_lon, amap_url, google_url

    def upsert_post_state(self, device_id, data, is_demo=False):
        seen_ts = _now_ts()
        lat, lon, gcj_lat, gcj_lon, amap_url, google_url = self._enrich_geo(data)
        with self._lock:
            existing = self._conn.execute("SELECT * FROM posts WHERE device_id=?", (device_id,)).fetchone()
            base_cfg = hp_config.clone_default_config()
            if existing and existing["config_json"]:
                try:
                    base_cfg = hp_config.merge_and_validate_config(base_cfg, json.loads(existing["config_json"]))
                except Exception:
                    pass
            if isinstance(data.get("config_snapshot"), dict):
                base_cfg = hp_config.merge_and_validate_config(base_cfg, data["config_snapshot"])
            if data.get("post_name"):
                base_cfg["post_name"] = data["post_name"]
            if data.get("post_zone"):
                base_cfg["post_zone"] = data["post_zone"]
            if data.get("post_landmark"):
                base_cfg["post_landmark"] = data["post_landmark"]

            caps = data.get("capabilities")
            if caps is None and existing and existing["capabilities_json"]:
                try:
                    caps = json.loads(existing["capabilities_json"])
                except Exception:
                    caps = {}
            stats = data.get("stats_today")
            if stats is None and existing and existing["stats_json"]:
                try:
                    stats = json.loads(existing["stats_json"])
                except Exception:
                    stats = {}

            def _keep_bool(key, default):
                if key in data:
                    return 1 if data[key] else 0
                return int(existing[key]) if existing is not None else (1 if default else 0)

            loc_src = data.get("loc_source") or (existing["loc_source"] if existing else "site_fixed")
            loc_src_cn = data.get("loc_source_cn") or hp_geo.loc_source_cn(loc_src)
            demo_flag = int(is_demo) if existing is None else (int(existing["is_demo"]) if not is_demo else 1)
            if not is_demo and existing is not None and existing["is_demo"] == 1:
                # 真实硬件以相同 device_id 上线时取消 demo 标记
                demo_flag = 0

            fsm_val = data.get("fsm_state") or (existing["fsm_state"] if existing else hp_config.STATE_IDLE)
            active_eid = data["active_event_id"] if "active_event_id" in data else (existing["active_event_id"] if existing else None)
            call_st = data.get("call_state") or (existing["call_state"] if existing else "IDLE")
            cur_phone = data["current_phone"] if "current_phone" in data else (existing["current_phone"] if existing else "")
            acked_by = data["active_acked_by"] if "active_acked_by" in data else (existing["active_acked_by"] if existing else "")
            loc_age = data["location_age_s"] if "location_age_s" in data else (existing["location_age_s"] if existing else None)
            sats = int(data["satellites"] or 0) if "satellites" in data else (int(existing["satellites"] or 0) if existing else 0)
            v_src = data.get("voltage_source") or (existing["voltage_source"] if existing else "stm32_vbat")
            s_media = data.get("storage_media") or (existing["storage_media"] if existing else "UFS")
            off_q = int(data["offline_queue"] or 0) if "offline_queue" in data else (int(existing["offline_queue"] or 0) if existing else 0)

            active_acked_val = _keep_bool("active_acked", False)
            if (
                existing is not None
                and active_eid
                and existing["active_event_id"] == active_eid
                and int(existing["active_acked"] or 0) == 1
                and active_acked_val == 0
            ):
                active_acked_val = 1
                if not acked_by:
                    acked_by = existing["active_acked_by"] or ""

            self._conn.execute(
                """
                INSERT INTO posts (
                    device_id, post_name, post_zone, post_landmark, fsm_state, active_event_id,
                    active_acked, active_acked_by, call_state, current_phone, tamper_active,
                    tilt_deg, mag_g, lat, lon, gcj_lat, gcj_lon, amap_url, google_url,
                    loc_source, loc_source_cn, location_age_s, satellites,
                    temp_c, humi_pct, lux_v, is_dark, night_lamp_on,
                    voltage_v, battery_pct, voltage_source, rsrp, sinr,
                    net_online, mqtt_online, active_broker, ip, storage_media, offline_queue,
                    mem_free, capabilities_json, config_json, stats_json, is_demo, last_seen_ts
                ) VALUES (
                    ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
                )
                ON CONFLICT(device_id) DO UPDATE SET
                    post_name=COALESCE(NULLIF(excluded.post_name,''), posts.post_name),
                    post_zone=COALESCE(NULLIF(excluded.post_zone,''), posts.post_zone),
                    post_landmark=COALESCE(NULLIF(excluded.post_landmark,''), posts.post_landmark),
                    fsm_state=excluded.fsm_state,
                    active_event_id=excluded.active_event_id,
                    active_acked=excluded.active_acked,
                    active_acked_by=excluded.active_acked_by,
                    call_state=excluded.call_state,
                    current_phone=excluded.current_phone,
                    tamper_active=excluded.tamper_active,
                    tilt_deg=COALESCE(excluded.tilt_deg, posts.tilt_deg),
                    mag_g=COALESCE(excluded.mag_g, posts.mag_g),
                    lat=COALESCE(excluded.lat, posts.lat),
                    lon=COALESCE(excluded.lon, posts.lon),
                    gcj_lat=COALESCE(excluded.gcj_lat, posts.gcj_lat),
                    gcj_lon=COALESCE(excluded.gcj_lon, posts.gcj_lon),
                    amap_url=COALESCE(NULLIF(excluded.amap_url,''), posts.amap_url),
                    google_url=COALESCE(NULLIF(excluded.google_url,''), posts.google_url),
                    loc_source=excluded.loc_source,
                    loc_source_cn=excluded.loc_source_cn,
                    location_age_s=excluded.location_age_s,
                    satellites=excluded.satellites,
                    temp_c=COALESCE(excluded.temp_c, posts.temp_c),
                    humi_pct=COALESCE(excluded.humi_pct, posts.humi_pct),
                    lux_v=COALESCE(excluded.lux_v, posts.lux_v),
                    is_dark=excluded.is_dark,
                    night_lamp_on=excluded.night_lamp_on,
                    voltage_v=COALESCE(excluded.voltage_v, posts.voltage_v),
                    battery_pct=COALESCE(excluded.battery_pct, posts.battery_pct),
                    voltage_source=excluded.voltage_source,
                    rsrp=COALESCE(excluded.rsrp, posts.rsrp),
                    sinr=COALESCE(excluded.sinr, posts.sinr),
                    net_online=excluded.net_online,
                    mqtt_online=excluded.mqtt_online,
                    active_broker=COALESCE(NULLIF(excluded.active_broker,''), posts.active_broker),
                    ip=COALESCE(NULLIF(excluded.ip,''), posts.ip),
                    storage_media=excluded.storage_media,
                    offline_queue=excluded.offline_queue,
                    mem_free=COALESCE(excluded.mem_free, posts.mem_free),
                    capabilities_json=excluded.capabilities_json,
                    config_json=excluded.config_json,
                    stats_json=excluded.stats_json,
                    is_demo=excluded.is_demo,
                    last_seen_ts=excluded.last_seen_ts
                """,
                (
                    device_id,
                    data.get("post_name") or base_cfg.get("post_name", device_id),
                    data.get("post_zone") or base_cfg.get("post_zone", ""),
                    data.get("post_landmark") or base_cfg.get("post_landmark", ""),
                    fsm_val,
                    active_eid,
                    active_acked_val,
                    acked_by,
                    call_st,
                    cur_phone,
                    _keep_bool("tamper_active", False),
                    data.get("tilt_deg"),
                    data.get("mag_g"),
                    lat, lon, gcj_lat, gcj_lon, amap_url, google_url,
                    loc_src, loc_src_cn, loc_age, sats,
                    data.get("temp_c"), data.get("humi_pct"), data.get("lux_v"),
                    _keep_bool("is_dark", False),
                    _keep_bool("night_lamp_on", False),
                    data.get("voltage_v"), data.get("battery_pct"),
                    v_src,
                    data.get("rsrp"), data.get("sinr"),
                    _keep_bool("net_online", True),
                    _keep_bool("mqtt_online", True),
                    data.get("active_broker") or "",
                    data.get("ip") or "",
                    s_media,
                    off_q,
                    data.get("mem_free"),
                    json.dumps(caps or {}, ensure_ascii=False),
                    json.dumps(base_cfg, ensure_ascii=False),
                    json.dumps(stats or {}, ensure_ascii=False),
                    demo_flag,
                    seen_ts,
                ),
            )
            self._conn.commit()

    def record_help_or_tamper(self, device_id, data, default_type="help_request"):
        now = _safe_event_ts(data.get("ts"))
        seen_ts = _now_ts()
        etype = str(data.get("type") or default_type)
        event_id = str(data.get("event_id") or f"{etype}_{device_id}_{now}")

        # 误触取消事件直接更新原求助工单状态
        if etype == "help_cancelled":
            reason = str(data.get("reason") or "user_cancel")
            with self._lock:
                self._conn.execute(
                    """
                    UPDATE incidents
                    SET status='cancelled', cancel_reason=?, updated_ts=?
                    WHERE device_id=? AND event_id=?
                    """,
                    (reason, now, device_id, event_id),
                )
                self._conn.execute(
                    "UPDATE posts SET fsm_state='IDLE', active_event_id=NULL, call_state='IDLE', last_seen_ts=? WHERE device_id=?",
                    (seen_ts, device_id),
                )
                for rec in (data.get("sms_records") or []):
                    self._insert_comm_log_unlocked(device_id, event_id, "sms", "help_cancel", rec)
                self._conn.commit()
            return {"event_id": event_id, "status": "cancelled", "deduplicated": False}

        lat, lon, gcj_lat, gcj_lon, amap_url, google_url = self._enrich_geo(data)
        loc_src = str(data.get("loc_source") or "site_fixed")
        loc_src_cn = str(data.get("loc_source_cn") or hp_geo.loc_source_cn(loc_src))
        is_dup = False

        with self._lock:
            row = self._conn.execute(
                "SELECT id, dup_count FROM incidents WHERE device_id=? AND event_id=?",
                (device_id, event_id),
            ).fetchone()
            if row is not None:
                is_dup = True
                self._conn.execute(
                    "UPDATE incidents SET dup_count=dup_count+1, updated_ts=? WHERE id=?",
                    (now, row["id"]),
                )
                inc_id = row["id"]
            else:
                cur = self._conn.execute(
                    """
                    INSERT INTO incidents (
                        device_id, event_id, dup_count, type, status, trigger,
                        post_name, post_landmark,
                        initial_lat, initial_lon, initial_loc_source,
                        lat, lon, gcj_lat, gcj_lon, amap_url, google_url,
                        loc_source, loc_source_cn, location_age_s, satellites, gnss_upgraded,
                        temp_c, humi_pct, voltage_v, tilt_deg, shock_g,
                        queued_retry, created_ts, updated_ts, raw_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        device_id, event_id, 1, etype, "active", str(data.get("trigger") or ""),
                        str(data.get("post_name") or device_id), str(data.get("post_landmark") or ""),
                        lat, lon, loc_src,
                        lat, lon, gcj_lat, gcj_lon, amap_url, google_url,
                        loc_src, loc_src_cn, data.get("location_age_s"), int(data.get("satellites") or 0), 0,
                        data.get("temp_c"), data.get("humi_pct"), data.get("voltage_v"),
                        data.get("tilt_deg"), data.get("shock_g"),
                        1 if data.get("queued_retry") else 0, now, now,
                        json.dumps(data, ensure_ascii=False),
                    ),
                )
                inc_id = cur.lastrowid
                for rec in (data.get("sms_records") or []):
                    self._insert_comm_log_unlocked(device_id, event_id, "sms", rec.get("kind", "help_initial"), rec)
            self._conn.commit()

        if not is_dup:
            self._dispatch_optional_webhook(device_id, etype, event_id, data)
        return {"id": inc_id, "event_id": event_id, "deduplicated": is_dup}

    def record_location_followup(self, device_id, data):
        now = int(data.get("ts") or _now_ts())
        event_id = str(data.get("event_id") or "")
        lat, lon, gcj_lat, gcj_lon, amap_url, google_url = self._enrich_geo(data)
        loc_src = str(data.get("loc_source") or "gnss_live")
        loc_src_cn = str(data.get("loc_source_cn") or hp_geo.loc_source_cn(loc_src))

        with self._lock:
            if event_id:
                self._conn.execute(
                    """
                    UPDATE incidents
                    SET lat=?, lon=?, gcj_lat=?, gcj_lon=?, amap_url=?, google_url=?,
                        loc_source=?, loc_source_cn=?, location_age_s=?, satellites=?,
                        gnss_upgraded=1, updated_ts=?
                    WHERE device_id=? AND event_id=?
                    """,
                    (
                        lat, lon, gcj_lat, gcj_lon, amap_url, google_url,
                        loc_src, loc_src_cn, int(data.get("location_age_s") or 0),
                        int(data.get("satellites") or 0), now, device_id, event_id,
                    ),
                )
            self._conn.execute(
                """
                UPDATE posts
                SET lat=?, lon=?, gcj_lat=?, gcj_lon=?, amap_url=?, google_url=?,
                    loc_source=?, loc_source_cn=?, location_age_s=?, satellites=?, last_seen_ts=?
                WHERE device_id=?
                """,
                (
                    lat, lon, gcj_lat, gcj_lon, amap_url, google_url,
                    loc_src, loc_src_cn, int(data.get("location_age_s") or 0),
                    int(data.get("satellites") or 0), _now_ts(), device_id,
                ),
            )
            for rec in (data.get("sms_records") or []):
                self._insert_comm_log_unlocked(device_id, event_id, "sms", "help_followup", rec)
            self._conn.commit()

    def _insert_comm_log_unlocked(self, device_id, event_id, channel, action, rec):
        if not isinstance(rec, dict):
            return
        eid = str(event_id or rec.get("event_id") or "")
        ch = str(channel)
        act = str(action or rec.get("action") or rec.get("kind") or "event")
        phone = str(rec.get("phone") or "")
        ts_val = _safe_event_ts(rec.get("ts"))
        if eid and act not in ("incoming_ring",):
            dup = self._conn.execute(
                """
                SELECT id FROM comm_logs
                WHERE device_id=? AND event_id=? AND channel=? AND action=? AND phone=? AND ABS(ts - ?) <= 60
                LIMIT 1
                """,
                (device_id, eid, ch, act, phone, ts_val),
            ).fetchone()
            if dup is not None:
                return
        self._conn.execute(
            """
            INSERT INTO comm_logs (
                device_id, event_id, channel, action, contact_name, phone, mode, ok, text, detail_json, ts
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                device_id,
                eid,
                ch,
                act,
                str(rec.get("name") or rec.get("contact_name") or ""),
                phone,
                str(rec.get("mode") or ""),
                1 if rec.get("ok") else 0,
                str(rec.get("text") or rec.get("err") or ""),
                json.dumps(rec, ensure_ascii=False),
                ts_val,
            ),
        )

    def record_comm_payload(self, device_id, data):
        channel = str(data.get("channel") or "voice")
        event_id = str(data.get("event_id") or "")
        with self._lock:
            if isinstance(data.get("records"), list):
                for rec in data["records"]:
                    self._insert_comm_log_unlocked(device_id, event_id, channel, rec.get("kind") or rec.get("action"), rec)
            elif isinstance(data.get("record"), dict):
                rec = data["record"]
                self._insert_comm_log_unlocked(device_id, event_id, channel, rec.get("action") or rec.get("kind"), rec)
            self._conn.commit()

    def record_heartbeat(self, device_id, data):
        now = _safe_event_ts(data.get("ts"))
        seen_ts = _now_ts()
        day = str(data.get("day") or _local_day(now))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO heartbeats (
                    device_id, day, voltage_v, battery_pct, rsrp, sinr,
                    temp_c, humi_pct, lux_v, night_lamp_on, tilt_deg,
                    loc_source, storage_media, offline_queue, reason, ts
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    device_id, day, data.get("voltage_v"), data.get("battery_pct"),
                    data.get("rsrp"), data.get("sinr"),
                    data.get("temp_c"), data.get("humi_pct"), data.get("lux_v"),
                    1 if data.get("night_lamp_on") else 0, data.get("tilt_deg"),
                    str(data.get("loc_source") or ""), str(data.get("storage_media") or ""),
                    int(data.get("offline_queue") or 0), str(data.get("reason") or "periodic"), now,
                ),
            )
            self._conn.execute(
                """
                UPDATE posts
                SET voltage_v=COALESCE(?, voltage_v), battery_pct=COALESCE(?, battery_pct),
                    rsrp=COALESCE(?, rsrp), sinr=COALESCE(?, sinr),
                    temp_c=COALESCE(?, temp_c), humi_pct=COALESCE(?, humi_pct),
                    lux_v=COALESCE(?, lux_v), night_lamp_on=?,
                    tilt_deg=COALESCE(?, tilt_deg), last_seen_ts=?
                WHERE device_id=?
                """,
                (
                    data.get("voltage_v"), data.get("battery_pct"),
                    data.get("rsrp"), data.get("sinr"),
                    data.get("temp_c"), data.get("humi_pct"),
                    data.get("lux_v"), 1 if data.get("night_lamp_on") else 0,
                    data.get("tilt_deg"), seen_ts, device_id,
                ),
            )
            self._conn.commit()

    def record_command(self, device_id, action, payload, delivered_brokers=""):
        with self._lock:
            self._conn.execute(
                "INSERT INTO commands(device_id, action, payload_json, delivered_brokers, ts) VALUES(?,?,?,?,?)",
                (device_id, action, json.dumps(payload, ensure_ascii=False), str(delivered_brokers), _now_ts()),
            )
            self._conn.commit()

    def ack_incident(self, inc_id, operator="社区网格员"):
        now = _now_ts()
        with self._lock:
            row = self._conn.execute("SELECT * FROM incidents WHERE id=?", (inc_id,)).fetchone()
            if not row:
                return None
            self._conn.execute(
                "UPDATE incidents SET status='acked', acked_by=?, acked_ts=?, updated_ts=? WHERE id=?",
                (operator, now, now, inc_id),
            )
            self._conn.execute(
                "UPDATE posts SET active_acked=1, active_acked_by=? WHERE device_id=? AND active_event_id=?",
                (operator, row["device_id"], row["event_id"]),
            )
            self._conn.commit()
            return dict(self._conn.execute("SELECT * FROM incidents WHERE id=?", (inc_id,)).fetchone())

    def resolve_incident(self, inc_id, operator="社区网格员", note="志愿者已到场妥善协助"):
        now = _now_ts()
        with self._lock:
            row = self._conn.execute("SELECT * FROM incidents WHERE id=?", (inc_id,)).fetchone()
            if not row:
                return None
            self._conn.execute(
                "UPDATE incidents SET status='resolved', resolved_by=?, resolved_note=?, resolved_ts=?, updated_ts=? WHERE id=?",
                (operator, note, now, now, inc_id),
            )
            self._conn.execute(
                "UPDATE posts SET fsm_state='IDLE', active_event_id=NULL, active_acked=0, call_state='IDLE', tamper_active=0 WHERE device_id=?",
                (row["device_id"],),
            )
            self._conn.commit()
            return dict(self._conn.execute("SELECT * FROM incidents WHERE id=?", (inc_id,)).fetchone())

    def cancel_incident(self, inc_id, reason="dispatch_cancel"):
        now = _now_ts()
        with self._lock:
            row = self._conn.execute("SELECT * FROM incidents WHERE id=?", (inc_id,)).fetchone()
            if not row:
                return None
            self._conn.execute(
                "UPDATE incidents SET status='cancelled', cancel_reason=?, updated_ts=? WHERE id=?",
                (reason, now, inc_id),
            )
            self._conn.execute(
                "UPDATE posts SET fsm_state='IDLE', active_event_id=NULL, active_acked=0, call_state='IDLE' WHERE device_id=?",
                (row["device_id"],),
            )
            self._conn.commit()
            return dict(self._conn.execute("SELECT * FROM incidents WHERE id=?", (inc_id,)).fetchone())

    def update_post_config_local(self, device_id, patch):
        with self._lock:
            row = self._conn.execute("SELECT config_json FROM posts WHERE device_id=?", (device_id,)).fetchone()
            base = hp_config.clone_default_config()
            if row and row["config_json"]:
                try:
                    base = hp_config.merge_and_validate_config(base, json.loads(row["config_json"]))
                except Exception:
                    pass
            merged = hp_config.merge_and_validate_config(base, patch)
            if row is None:
                self.upsert_post_state(device_id, {"post_name": merged["post_name"], "config_snapshot": merged}, is_demo=False)
            else:
                self._conn.execute(
                    """
                    UPDATE posts
                    SET post_name=?, post_zone=?, post_landmark=?, config_json=?
                    WHERE device_id=?
                    """,
                    (
                        merged["post_name"],
                        merged["post_zone"],
                        merged["post_landmark"],
                        json.dumps(merged, ensure_ascii=False),
                        device_id,
                    ),
                )
                self._conn.commit()
            return merged

    def _dispatch_optional_webhook(self, device_id, etype, event_id, payload):
        """仅当管理员显式配置了社区网格/微信/短信网关 Webhook URL 时异步推送（绝不编造第三方 URL）。"""
        url = self.get_setting("grid_webhook_url", "").strip()
        if not approved_url(url):
            return

        def _send():
            ok = False
            detail = ""
            try:
                body = json.dumps(
                    {
                        "source": "uniknect_community_help_post",
                        "device_id": device_id,
                        "type": etype,
                        "event_id": event_id,
                        "payload": payload,
                        "ts": _now_ts(),
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                status = post_webhook(url, body)
                ok = 200 <= status < 300
                detail = f"HTTP {status}"
            except Exception:
                detail = "Webhook 发送失败"
            with self._lock:
                self._insert_comm_log_unlocked(
                    device_id,
                    event_id,
                    "webhook",
                    "grid_gateway_push",
                    {"name": "社区网格网关", "phone": "", "mode": "http_webhook", "ok": ok, "text": detail},
                )
                self._conn.commit()

        threading.Thread(target=_send, daemon=True).start()

    def get_overview(self):
        now = _now_ts()
        today = _local_day(now)
        with self._lock:
            posts = []
            for r in self._conn.execute("SELECT * FROM posts ORDER BY is_demo ASC, last_seen_ts DESC").fetchall():
                d = dict(r)
                for jf, target in (("capabilities_json", "capabilities"), ("config_json", "config"), ("stats_json", "stats_today")):
                    try:
                        d[target] = json.loads(d.pop(jf) or "{}")
                    except Exception:
                        d[target] = {}
                d["online"] = bool(d.get("is_demo") or (d.get("last_seen_ts") and (now - int(d["last_seen_ts"])) <= 180))
                d["last_seen_str"] = _local_time_str(d["last_seen_ts"]) if d.get("last_seen_ts") else "--"
                posts.append(d)

            incidents = []
            for r in self._conn.execute("SELECT * FROM incidents ORDER BY created_ts DESC LIMIT 60").fetchall():
                d = dict(r)
                d.pop("raw_json", None)
                d["created_str"] = _local_time_str(d["created_ts"])
                d["updated_str"] = _local_time_str(d["updated_ts"])
                d["acked_str"] = _local_time_str(d["acked_ts"]) if d.get("acked_ts") else ""
                d["resolved_str"] = _local_time_str(d["resolved_ts"]) if d.get("resolved_ts") else ""
                incidents.append(d)

            comm_logs = []
            for r in self._conn.execute("SELECT * FROM comm_logs ORDER BY ts DESC, id DESC LIMIT 80").fetchall():
                d = dict(r)
                try:
                    d["detail"] = json.loads(d.pop("detail_json") or "{}")
                except Exception:
                    d["detail"] = {}
                if d.get("channel") == "webhook":
                    old = d["detail"]
                    d["phone"] = ""
                    d["text"] = ""
                    d["detail"] = {"name": "社区网格网关", "phone": "", "mode": "http_webhook", "ok": bool(old.get("ok")) if isinstance(old, dict) else False, "text": ""}
                d["time_str"] = _local_time_str(d["ts"])
                comm_logs.append(d)

            commands = []
            for r in self._conn.execute("SELECT * FROM commands ORDER BY ts DESC LIMIT 30").fetchall():
                d = dict(r)
                d["time_str"] = _local_time_str(d["ts"])
                commands.append(d)

            # 每日运维在线日报统计
            daily_rows = self._conn.execute(
                """
                SELECT device_id, day, COUNT(*) AS hb_count,
                       MIN(voltage_v) AS min_v, AVG(rsrp) AS avg_rsrp,
                       MAX(tilt_deg) AS max_tilt, MAX(ts) AS last_ts
                FROM heartbeats
                GROUP BY device_id, day
                ORDER BY day DESC, last_ts DESC
                LIMIT 20
                """
            ).fetchall()
            daily_report = []
            for r in daily_rows:
                d = dict(r)
                d["avg_rsrp"] = round(float(d["avg_rsrp"]), 1) if d["avg_rsrp"] is not None else None
                d["min_v"] = round(float(d["min_v"]), 2) if d["min_v"] is not None else None
                d["max_tilt"] = round(float(d["max_tilt"]), 1) if d["max_tilt"] is not None else None
                d["last_time_str"] = _local_time_str(d["last_ts"])
                daily_report.append(d)

            active_incidents = sum(1 for i in incidents if i["status"] == "active")
            today_helps = sum(1 for i in incidents if i["type"] == "help_request" and i["created_str"].startswith(today))
            webhook_url = self.get_setting("grid_webhook_url", "")

        return {
            "server_time": _local_time_str(now),
            "server_ts": now,
            "summary": {
                "total_posts": len(posts),
                "online_posts": sum(1 for p in posts if p["online"]),
                "active_incidents": active_incidents,
                "today_helps": today_helps,
                "tamper_active_posts": sum(1 for p in posts if p["tamper_active"]),
                "night_lamp_on_posts": sum(1 for p in posts if p["night_lamp_on"]),
            },
            "posts": posts,
            "incidents": incidents,
            "comm_logs": comm_logs,
            "daily_report": daily_report,
            "commands": commands,
            "webhook_url": "",
            "webhook_configured": bool(webhook_url),
            "webhook_enabled": approved_url(webhook_url),
        }
