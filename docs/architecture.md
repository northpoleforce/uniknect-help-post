# 系统架构与通信协议

系统由路边求助桩、Python 调度后端和单文件 Web 看板组成。设备通过 4G MQTT 与后端双向通信；后端提供 HTTP REST 接口，数据保存在 SQLite 中。

## 总体拓扑

```mermaid
flowchart LR
    subgraph Device["路边求助桩 (STM32 NUCLEO-F413ZH + EC200U-CNAA)"]
        BTN["大按钮 PF15 / SW\n取消键 PE11"]
        SENS["LIS2DH12TR (0x19)\nAHT20-F (0x38)\nGL5528 (PC5)"]
        APP["hp_app.py\n主控状态机与远程指令"]
        FB["hp_feedback.py\nTTS 分句 / 三色灯 / 警闪 / 夜灯"]
        COM["hp_comms.py\nGNSS / SMS / Voice / MQTT"]
        STO["hp_storage.py\nSD -> UFS -> /flash"]
        BTN --> APP
        SENS --> APP
        APP --> FB
        APP --> COM
        APP --> STO
    end

    subgraph Broker["MQTT Broker 层"]
        MQ1["主 Broker (自建 Mosquitto 或 EMQX)"]
        MQ2["备用 Broker (可选)"]
    end

    subgraph Backend["调度台后端 (Python 标准库)"]
        BR["HelpPostMQTTBridge\n双 Broker 订阅与指令下发"]
        ENG["HelpPostStore\nSQLite WAL / 幂等去重 / 运维日报"]
        DIR["HelpPostDemoDirector\n7 场景演练导演台"]
        HTTP["ThreadingHTTPServer\nREST API + 静态托管"]
        BR <--> ENG
        DIR <--> ENG
        HTTP <--> ENG
        HTTP <--> BR
        HTTP <--> DIR
    end

    WEB["Web 守望台\nweb/help_post.html"]
    HOOK["社区网格 HTTP Webhook\n(管理员按需配置)"]

    COM <-->|"4G Cat.1 MQTT"| MQ1
    COM -.->|"主 Broker 不可达自动切换"| MQ2
    MQ1 <--> BR
    MQ2 <--> BR
    HTTP <-->|"HTTP / HTTPS"| WEB
    ENG -.->|"异步 POST JSON"| HOOK
```

## 6 阶段无障碍求助状态机

设备端主循环以两种节奏运行：`step_fast()` 每 40 毫秒扫一次按键、三轴加速度、TTS 播放队列与声光状态灯；`step_slow()` 每 250 毫秒处理语音状态机与回拨接听、GNSS 补发、MQTT 收发、光敏照明、离线队列退避重传和运维心跳。

```mermaid
stateDiagram-v2
    [*] --> IDLE: 开机自检、倾角校准、连网
    IDLE --> DEBOUNCE: 按下大按钮 (SW / PF15)
    DEBOUNCE --> IDLE: 未满 2.0 秒松手，语音提示请长按
    DEBOUNCE --> LOCATE: 持续按满 2.0 秒确认求助
    LOCATE --> SMS_BROADCAST: 4 秒内锁星或超时带降级坐标先发求助中
    SMS_BROADCAST --> CALL_ROUND_ROBIN: 向启用的志愿者群发含地图链接短信
    CALL_ROUND_ROBIN --> IN_CALL: 某位志愿者接通进入免提对讲
    CALL_ROUND_ROBIN --> WAIT_ACK: 全部顺位无人接听
    IN_CALL --> WAIT_ACK: 通话结束但工单尚未结案
    IDLE --> IN_CALL: 外部志愿者回拨响铃满 2 声自动接听
    LOCATE --> IDLE: 按取消键撤回误触并补发取消短信
    SMS_BROADCAST --> IDLE: 按取消键撤回误触
    CALL_ROUND_ROBIN --> IDLE: 按取消键或调度台结案
    WAIT_ACK --> IDLE: 调度台签收结案
```

定位按新鲜度与可靠度从高到低选择来源：`gnss_live`（实时 3D 锁星）、`gnss_cached`（上次有效卫星缓存，附带位置年龄秒数）、`lbs`（若固件支持 `quectel.LBS` 时的基站位置）、`site_fixed`（预置在 `hp_config.py` 里的求助桩固定坐标和文字地标）。每次定位都会把来源字段 `loc_source` 原样带到短信和云端报文里，值班员不会误把固定预设坐标当成实时卫星定位。

## MQTT 主题与报文契约

默认主题前缀为 `uniknect/help_post`，每个设备按 `<prefix>/<device_id>/<kind>` 收发 JSON。

### 上行主题（设备 -> 云端）

| 主题后缀 | 触发时机 | 关键字段 |
| :--- | :--- | :--- |
| `state` | 启动完成、状态机切换、远程指令响应、周期巡检 | `post_name`, `post_zone`, `post_landmark`, `fsm_state`, `active_event_id`, `call_state`, `current_phone`, `tamper_active`, `tilt_deg`, `mag_g`, `lat`, `lon`, `gcj_lat`, `gcj_lon`, `amap_url`, `google_url`, `loc_source`, `satellites`, `temp_c`, `humi_pct`, `lux_v`, `is_dark`, `night_lamp_on`, `voltage_v`, `battery_pct`, `rsrp`, `sinr`, `ip`, `storage_media`, `offline_queue`, `capabilities`, `config_snapshot`, `mem_free`, `ts` |
| `help` | 确认求助发起，或现场按取消键撤回 | `event_id`, `type`（`help_request` 或 `help_cancelled`）, `trigger`, `lat`, `lon`, `amap_url`, `google_url`, `loc_source`, `sms_records`, `temp_c`, `humi_pct`, `voltage_v`, `rsrp`, `ts` |
| `location` | 求助后 90 秒内后台 GNSS 拿到 3D 锁星补发 | `event_id`, `lat`, `lon`, `gcj_lat`, `gcj_lon`, `amap_url`, `google_url`, `loc_source`, `satellites`, `hdop`, `location_age_s`, `sms_records`, `ts` |
| `tamper` | 立柱倾倒超阈值满 3 秒，或撞击超过 3.2 g | `event_id`, `type`（`tamper_tilt` 或 `tamper_shock`）, `tilt_deg`, `shock_g`, `detail`, `lat`, `lon`, `amap_url`, `sms_records`, `ts` |
| `call_log` | 顺序外呼拨打/超时/接通/挂断，或外部回拨振铃/自动接听 | `event_id`, `channel`（`voice` 或 `sms`）, `record`（含 `action`, `name`, `phone`, `ok`, `mode`, `text`, `ts`） |
| `heartbeat` | 按 `heartbeat_interval_s` 或低功耗日报周期上报 | `voltage_v`, `battery_pct`, `rsrp`, `sinr`, `temp_c`, `humi_pct`, `lux_v`, `night_lamp_on`, `tilt_deg`, `loc_source`, `storage_media`, `reason`, `ts` |

### 下行指令主题（云端 -> 设备：`<prefix>/<device_id>/cmd`）

| `action` | 参数示例 | 设备端行为 |
| :--- | :--- | :--- |
| `ack_help` | `{"action":"ack_help","event_id":"...","operator":"陈阿姨","voice_note":"三分钟内赶到"}` | 停止后续语音轮询，播报安抚语音，进入签收态 |
| `resolve_help` | `{"action":"resolve_help","event_id":"...","operator":"陈阿姨"}` | 挂断通话、停止 GNSS 追踪并恢复 `IDLE` 待机 |
| `cancel_help` | `{"action":"cancel_help","event_id":"...","reason":"dispatch_cancel"}` | 撤回当前求助并恢复 `IDLE` |
| `tts_announce` | `{"action":"tts_announce","text":"志愿者已在赶来路上"}` | 分段安全播报现场安抚语音 |
| `update_contacts` | `{"action":"update_contacts","contacts":[...]}` | 校验顺位列表并持久化至存储介质 |
| `update_config` | `{"action":"update_config","config":{...}}` | 按安全上下界校验并热更新参数，持久化落盘 |
| `calibrate_tilt` | `{"action":"calibrate_tilt"}` | 以当前静止加速度矢量重建正常立柱基准 |
| `ping_test` | `{"action":"ping_test"}` | 播报巡检提示并立即上报一条 `state` |
| `hangup_call` | `{"action":"hangup_call"}` | 挂断当前语音通话 |
| `simulate_help` | `{"action":"simulate_help"}` | 远程触发一次完整求助流程（供联调测试） |

## 后端 HTTP REST API

所有接口均以相对路径暴露，可直接挂载在根路径 `/` 或任意子路径（如 `/help/`）：

| 方法与路径 | 说明 |
| :--- | :--- |
| `GET /` | 返回单文件前端页面 `web/help_post.html` |
| `GET /vendor/<file>` | 托管本地静态库（`leaflet.min.js`、`leaflet.min.css`） |
| `GET /api/health` | 健康检查，返回 MQTT 双 Broker 状态与在线汇总 |
| `GET /api/overview` | 返回全部桩位、最近 60 条工单、80 条通信流水、30 条指令、每日运维日报和 Webhook 启用状态（不返回地址） |
| `POST /api/incidents/<id>/ack` | 受理签收工单，并下发 `ack_help` 附带自定义安抚语音 |
| `POST /api/incidents/<id>/resolve` | 结案工单，下发 `resolve_help` 让桩体恢复待机 |
| `POST /api/incidents/<id>/cancel` | 撤回误触工单，下发 `cancel_help` |
| `POST /api/posts/<device_id>/contacts` | 更新并下发志愿者联系人列表 |
| `POST /api/posts/<device_id>/config` | 更新并下发桩体策略配置 |
| `POST /api/posts/<device_id>/announce` | 向指定求助桩下发远程 TTS 语音喊话 |
| `POST /api/posts/<device_id>/calibrate` | 下发立柱倾角基准校准指令 |
| `POST /api/posts/<device_id>/ping` | 下发远程巡检 Ping |
| `POST /api/posts/<device_id>/hangup` | 下发挂断通话指令 |
| `POST /api/posts/<device_id>/simulate_help` | 下发远程模拟求助测试 |
| `POST /api/demo/scenario` | 触发内置演练导演台（7 个场景名见 `help_post_server.py`） |
| `POST /api/settings/webhook` | 设置服务器环境变量批准的 HTTPS Webhook 地址，或清空并关闭转发；详见云端部署指南 |

## SQLite 存储结构

`server/help_post_engine.py` 开启了 SQLite WAL 模式，包含 6 张表：

- `posts`：以 `device_id` 为主键保存每台求助桩的最新状态、经纬度、传感读数、能力探测结果与配置快照。
- `incidents`：保存求助与防拆工单，以 `UNIQUE(device_id, event_id)` 保证离线队列重发时的幂等去重（重复报文仅累加 `dup_count`），同时分开记录初始坐标（`initial_lat`、`initial_lon`）和后台补发后的精准坐标，方便地图绘制跃迁虚线。
- `comm_logs`：记录每一条短信镜像、顺序拨号、外部回拨自动接听、远程喊话和 Webhook 推送流水。
- `heartbeats`：保存历史心跳样本，用于按天聚合每台设备的最低电压、平均 RSRP 和最大倾角。
- `commands`：记录调度台下发的所有远程指令与送达的 Broker 列表。
- `settings`：保存系统级键值配置（如可选 `grid_webhook_url`）。
