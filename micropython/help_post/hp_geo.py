# hp_geo.py - WGS-84 转 GCJ-02 纠偏、地图直达链接生成与射频/电压指标换算

import math

_PI = 3.1415926535897932384626
_A = 6378245.0
_EE = 0.00669342162296594323


def _out_of_china(lat, lon):
    return not (72.004 <= lon <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _transform_lat(x, y):
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * _PI) + 40.0 * math.sin(y / 3.0 * _PI)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * _PI) + 320.0 * math.sin(y * _PI / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x, y):
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * _PI) + 40.0 * math.sin(x / 3.0 * _PI)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * _PI) + 300.0 * math.sin(x / 30.0 * _PI)) * 2.0 / 3.0
    return ret


def wgs84_to_gcj02(lat, lon):
    """将卫星原始 WGS-84 坐标纠偏为国内高德/腾讯地图可用的 GCJ-02 坐标。"""
    lat = float(lat)
    lon = float(lon)
    if _out_of_china(lat, lon):
        return round(lat, 6), round(lon, 6)
    dlat = _transform_lat(lon - 105.0, lat - 35.0)
    dlon = _transform_lon(lon - 105.0, lat - 35.0)
    radlat = lat / 180.0 * _PI
    magic = math.sin(radlat)
    magic = 1.0 - _EE * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1.0 - _EE)) / (magic * sqrtmagic) * _PI)
    dlon = (dlon * 180.0) / (_A / sqrtmagic * math.cos(radlat) * _PI)
    return round(lat + dlat, 6), round(lon + dlon, 6)


def _is_safe_label_char(ch):
    o = ord(ch)
    return (48 <= o <= 57) or (65 <= o <= 90) or (97 <= o <= 122) or ch in ("-", "_")


def build_amap_url(lat, lon, label="HelpPost"):
    """生成高德地图直达链接（经度在前，纬度在后，已做 GCJ-02 纠偏，不依赖未验证短链）。"""
    if lat is None or lon is None:
        return ""
    glat, glon = wgs84_to_gcj02(lat, lon)
    safe = "".join(ch for ch in str(label) if _is_safe_label_char(ch))[:24] or "HelpPost"
    return "https://uri.amap.com/marker?position=%.6f,%.6f&name=%s" % (glon, glat, safe)


def build_google_maps_url(lat, lon):
    """生成标准国际地图直达链接（WGS-84 纬度,经度，不依赖未验证短链）。"""
    if lat is None or lon is None:
        return ""
    return "https://maps.google.com/?q=%.6f,%.6f" % (float(lat), float(lon))


def haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1 = math.radians(float(lat1))
    p2 = math.radians(float(lat2))
    dp = math.radians(float(lat2) - float(lat1))
    dl = math.radians(float(lon2) - float(lon1))
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return round(2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a))), 1)


def parse_gnss_datetime(date_str, utc_time_str):
    """将 EC200U GNSS 返回的 ddmmyy 与 hhmmss.ss 转为 (year, month, day, hh, mm, ss)。"""
    try:
        ds = str(date_str).strip()
        ts = str(utc_time_str).strip().split(".")[0]
        if len(ds) != 6 or len(ts) < 6:
            return None
        day = int(ds[0:2])
        month = int(ds[2:4])
        year = 2000 + int(ds[4:6])
        hh = int(ts[0:2])
        mm = int(ts[2:4])
        ss = int(ts[4:6])
        if 2024 <= year <= 2099 and 1 <= month <= 12 and 1 <= day <= 31:
            return (year, month, day, hh, mm, ss)
    except Exception:
        pass
    return None


def sinr_raw_to_db(raw):
    try:
        v = float(raw)
        if v > 30.0:
            return round(v / 2.0 - 23.5, 1)
        return round(v, 1)
    except Exception:
        return None


def voltage_to_pct(voltage_v, source="stm32_vbat"):
    """按供电来源区分内核 3.3V 稳压轨与外接 1S 锂电/太阳能电池分压，避免 USB 供电误报 0%。"""
    if voltage_v is None:
        return None
    v = float(voltage_v)
    if source == "stm32_vbat":
        lo, hi = 2.80, 3.30
    else:
        lo, hi = 3.30, 4.20
    pct = int(round((v - lo) * 100.0 / (hi - lo)))
    if pct < 0:
        return 0
    if pct > 100:
        return 100
    return pct


def loc_source_cn(source):
    table = {
        "gnss_live": "GNSS 实时卫星定位",
        "gnss_cached": "GNSS 缓存定位",
        "lbs": "4G 基站 LBS 辅助定位",
        "lbs_cached": "4G 基站缓存定位",
        "site_fixed": "固定求助桩位预设坐标",
        "locating": "正在搜星定位中",
    }
    return table.get(str(source), str(source))
