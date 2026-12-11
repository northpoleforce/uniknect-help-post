# 变更记录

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
