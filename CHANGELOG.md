# 变更记录

## v1.1.1 (2026-12-15)

### 端云真机联调修复

- 设备端 `hp_storage.py`：黑匣子日志写入改为 O(1) 追加并超限轮转；针对 EC200U `quectel.File.open(path, "a")` 初始指针停在偏移 0 的底层行为，写入前显式 `seek(0, SEEK_END)` 并通过 `tell()` 校验真实长度，防止覆盖文件头并显著缩短求助触发后的 UFS 阻塞时间。
- 设备端 `hp_app.py` / `hp_comms.py`：移除求助派发时重复发送的 `call_log` SMS 镜像；修复 `safe_guard_skip` 语音记录丢失 `event_id`；为 MQTT `client_id` 附加板卡 `unique_id` 与时间戳后缀避免公共 Broker 冲突；补全 `config_snapshot` 中缺失的 `post_lat`、`post_lon`、`tamper_enabled`、`ldr_dark_v_on`、`ldr_dark_v_off`。
- 云端 `server/help_post_engine.py`：`posts.last_seen_ts` 统一使用服务端到达时间并校验设备事件时间戳，避免 RTC 未同步或时钟漂移误判离线；局部状态更新保留已有字段；同一求助工单已签收时防止在途旧 `state` 包回退 `active_acked`；短信与语音流水增加 60 秒窗口幂等去重。
- 前端 `web/help_post.html`：修复 `renderCommLogs()` 读取字段名与后端 `contact_name`、`phone`、`text` 不一致导致列表显示为空的问题，并为快捷操作与弹窗提交补充异常提示。
- 测试与文档：在 `tests/test_help_post.py` 增加上述端云回归测试与 EC200U 追加指针行为模拟测试，在 `docs/troubleshooting.md` 补充第 7 条真机排障记录。

## v1.1.0 (2026-12-11)

### 安全与部署加固

- 新增 `server/help_post_webhook.py`：Webhook 转发要求先由服务端环境变量 `HELP_POST_WEBHOOK_URL` 精确批准 HTTPS 地址，固定解析后的公网 IP 与 TLS 主机名并禁止重定向，彻底防范 SSRF、DNS 重绑定与令牌回显泄露。
- `server/help_post_server.py` CLI 默认监听地址改为 `127.0.0.1`，补齐安全响应头、`OPTIONS` 405、`Content-Type: application/json` 与请求体大小限制。
- 前端 `web/help_post.html` 不再回显 Webhook 地址，为地图链接与日志链接化加入 `http:`/`https:` 协议白名单校验。
- `scripts/deploy_help_post_cloud.sh` 要求显式指定 `extra-broker`（`host:port` 或 `none`），同步包含 `help_post_webhook.py`，共存代理片段拒绝非 HTTPS 请求。
- 新增 `tests/test_webhook_security.py`、`tests/test_cloud_deploy_safety.py` 与 `tests/test_http_security.py`，并全量纳入 `tools/verify_help_post.py` 与 CI。

## v1.0.0 (2026-12-11)

社区无障碍求助按钮（UniKnect Help Post）首个完整可用版本，已完成桌面仿真、本地 TCP MQTT 环回测试、STM32 NUCLEO-F413ZH + QADP-EC200U 实机烧录及云端 HTTPS 调度台联调。

### 设备端固件（`micropython/help_post/`）

- 实现 6 阶段求助状态机（`IDLE`、`DEBOUNCE`、`LOCATE`、`SMS_BROADCAST`、`CALL_ROUND_ROBIN`、`IN_CALL` / `WAIT_ACK`），支持 60 毫秒按键消抖、2.0 秒长按防误触和独立取消键撤回。
- 定位拆成 4 秒短超时与 90 秒后台 GNSS 追踪两段：冷启动未锁星时先携带降级坐标发出求助，后台锁星后自动补发精准 3D 坐标与更新后的高德/Google 地图链接。
- 支持多志愿者短信通知、顺序语音轮询（22 秒超时自动挂断转下一位）以及外部志愿者回拨响铃 2 声自动 `voice.answer()` 免提对讲，支持可选白名单过滤。
- 接入板载 `LIS2DH12TR`（50 Hz / `±8g`）检测立柱倾倒（>35° 持续 3 秒）与剧烈撞击（>3.2 g），接入 `AHT20-F` 采集温湿度，接入 `GL5528` 光敏电阻按 `2.45 V / 2.15 V` 迟滞阈值联动夜间引导灯。
- 实现 `SD:`、`UFS:`、`/flash` 三级存储降级与离线重试队列，加入内存队列计数缓存消除每 250 毫秒一次的 UFS 查询，改用非阻塞 `umqtt.simple` 与 22 秒 MQTT Ping 保活，常驻运行可用 RAM 稳定在 89 KB 左右。
- 外接引脚全部改用 STM32 原生编号（`PF15`、`PE11`、`PE13`、`PC3`），避免 `Pin('D8')` 占死 `USART3` 调试串口。

### 云端调度后端与前端（`server/`、`web/`）

- 用 Python 标准库和 SQLite WAL 构建零第三方依赖后端，按 `(device_id, event_id)` 做幂等去重，自动汇总每日在线运维日报，支持私有 Mosquitto 与公网 EMQX 双 Broker 同时接入，预留可选社区网格 HTTP Webhook 转发。
- 内置 7 场景交互演练导演台，不接硬件也能演示求助全流程、误触取消、志愿者回拨自动接听、立柱倾倒/撞击防拆与夜间照明切换。
- 构建微软 Fluent 2 温暖浅色风格调度台 `web/help_post.html`，本地托管 Leaflet 资源，集成高德浅色中文底图与 GCJ-02 纠偏，支持一键受理签收播报安抚语音、远程喊话、倾角校准与志愿者通讯录编排下发。

### 工具、测试与文档（`tools/`、`scripts/`、`tests/`、`docs/`）

- 提供 Raw-Paste 流控压缩刷机脚本 `tools/deploy_help_post.py`（支持 UART Break 自动复位、旧文件清理、VfsFat 孤儿簇回收、SHA-256 校验与实机自检）及全量验活脚本 `tools/verify_help_post.py`。
- 提供 8 项自动化测试 `tests/test_help_post.py` 和无硬件终端仿真器 `server/simulate_help_post.py`。
- 补充快速上手、系统架构、硬件外场装配、云端部署、实机排障与项目复盘文档。
