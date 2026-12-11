# 社区无障碍求助按钮（UniKnect Help Post）

> **安全风险：**本项目是求助原型，不能替代公共急救电话或现场应急设施。HTTP API 没有内建身份认证；默认公共 MQTT 使用明文连接，其他人可能读取或伪造求助信息。不要用真实求助和位置数据进行公开演示；部署前须自行配置访问控制、MQTT 认证、主题权限和加密通道。

> 免责声明：本项目是基于移远 UniKnect Gen1 Pro 开发套件的概念验证原型（PoC），未经过医疗、消防或无障碍应急设施认证，不能替代 110、120 等公共急救电话。

老旧小区附近的街心公园和无障碍绿道往往没有 WiFi。老人坐在长椅上腿软站不起来，轮椅卡在坡道接缝里，或是出门忘了带手机时，想及时找人帮忙并不容易。

这个求助桩原型使用 4G Cat.1 开发板，设想安装在公园长椅旁。长按防水大按钮 2 秒后，设备播放清晰响亮的中文安抚语音，同时通过 4G 发送带高德或 Google 地图链接的求助信息，并按顺位拨打社区网格员和志愿者的电话。志愿者回拨时，设备在响铃 2 声后自动接通免提通话。

硬件平台为 STM32 NUCLEO-F413ZH 主控叠加移远 QADP-EC200UCNAA-Arduino 扩展板。设备端运行 MicroPython，调度后端只依赖 Python 标准库和 SQLite，网页看板采用微软 Fluent 2 温暖浅色设计风格，Leaflet 地图库托管在仓库本地，拉下代码就能直接跑。

## 它能做什么

求助键可使用板载 `SW` 或外接防水蘑菇头开关（`PF15`）。按键经过 60 毫秒消抖，持续按满 2.0 秒才会触发；短按时，设备会提示“如需帮助请长按两秒”。触发后按绿色取消键（`PE11`，桌面测试没有外接键时可短按 `SW`），设备会挂断呼叫、恢复待机，并向志愿者补发取消通知。

求助触发后，设备立即播放分句中文安抚语音、点亮红灯，并进入 4 秒定位窗口。如果树荫遮挡或 GNSS 冷启动尚未锁星，设备会先用缓存 GNSS、基站 LBS 或预设的固定桩位发送“求助中”，并在消息中标明位置来源。后台继续以非阻塞方式追踪 GNSS，最长持续 90 秒；拿到 3D 定位后，再补发坐标和更新的高德或 Google 地图链接。

通知志愿者分两步走：先按顺位给启用的联系人发求助短信，接着逐个拨打语音电话。第一位 22 秒没人接就自动挂断转下一位，只要有人接通或者值班员在网页点击“受理签收”，后续拨号立即停止。另外设备端常驻 `quectel.Voice` 来电监听，志愿者事后回拨求助桩号码，响铃满 2 声自动调用 `voice.answer()` 接通免提对讲，后台也可以打开白名单防止骚扰来电。

待机期间，板载 `LIS2DH12TR` 持续盯着立柱姿态，偏斜超过 35° 并维持 3 秒或遭遇超过 3.2 g 的剧烈撞击会立刻上报防拆告警。傍晚光线变暗后，`GL5528` 光敏电阻按 `2.45 V` 开、`2.15 V` 关的迟滞阈值自动点亮夜间引导灯（`PC3`），避免临界光线反复闪烁。板载 `AHT20-F` 顺带记录公园温湿度，每天汇总成在线运维日报；遇到弱网时事件先写入 `SD:`、`UFS:` 或 `/flash` 三级本地队列，网络恢复后按 `(device_id, event_id)` 补传并在后端幂等去重。

## 三种运行方式

| 运行方式 | 适合场景 | 需要准备 |
| :--- | :--- | :--- |
| 零硬件本地演练 | 首次体验看板、演示全状态机、二次开发前端 | 一台装有 Python 3.8+ 的电脑 |
| 命令行虚拟设备联调 | 没有板子但想跑真实的设备端状态机和 MQTT 协议 | 一台装有 Python 3.8+ 的电脑 |
| 真机刷写与云端部署 | STM32 + EC200U 实机联调、公园外场测试或公网 HTTPS 上线 | UniKnect Gen1 Pro 套件 + 可选 Linux 服务器 |

## 快速开始

### 1. 零硬件试跑调度看板（1 分钟）

后端仅使用 Python 标准库，克隆仓库后无需 `pip install` 即可直接启动：

```bash
git clone https://github.com/northpoleforce/uniknect-help-post.git
cd uniknect-help-post
./scripts/help_post.sh start
```

浏览器打开 `http://127.0.0.1:8092/`，页面顶部带有交互演练栏，可以一键回放“完整求助闭环”“误触撤回”“志愿者回拨自动接听”“立柱倾倒/撞击防拆”和“夜间照明联动”共 7 个场景。

### 2. 用虚拟设备跑一遍真实 MQTT 闭环

另开一个终端运行仿真器，它直接加载 `micropython/help_post/hp_app.py` 里的设备端状态机，并连接到与后端相同的 MQTT Broker（默认公共测试服务器 `broker.emqx.io`）：

```bash
./scripts/help_post.sh sim
```

在交互终端里输入 `h` 触发求助、`g` 注入 3D GNSS 锁星、`b` 模拟志愿者回拨 2 声自动接听、`t` 模拟立柱倾倒，网页看板会实时同步状态跃迁。

### 3. 连接开发板烧录固件并执行实机自检

安装宿主机刷机和测试依赖：

```bash
pip install -r requirements.txt
```

把 STM32 NUCLEO-F413ZH 与 QADP-EC200UCNAA-Arduino 叠插好，接上 `J101` 4G 天线、`J102` 无源 GNSS 天线、`J402` 8 欧 1 瓦扬声器，将 `CN1` USB 口连到电脑后执行：

```bash
./scripts/help_post.sh flash
```

脚本会自动通过 UART Break 复位开发板、清理旧项目残留、使用 `tokenize` 压缩源码、以 Raw-Paste 流控协议写入 10 个模块并做逐文件 SHA-256 校验，最后运行实机传感器与 4G MQTT 自检并重启上线。

### 4. 运行自动化验收

修改代码前可以先运行检查，确认 Python 和前端内嵌 JS 语法，以及 8 项单元测试和本地 TCP MQTT 环回集成测试的结果：

```bash
./scripts/help_post.sh verify
```

## 目录结构

```text
uniknect-help-post/
├── micropython/help_post/         # STM32 + EC200U 设备端 MicroPython 固件（10 个模块）
│   ├── boot.py                    # 安全模式引导（上电按住 SW 直达 REPL）与底层日志静默
│   ├── main.py                    # 上电自启入口（预留 1.5 秒调试中断窗口）
│   ├── hp_config.py               # 默认参数、联系人列表、STM32 原生引脚与范围校验
│   ├── hp_clock.py                # STM32 2000 纪元兼容与纯 ASCII HTTP Date 校时
│   ├── hp_geo.py                  # WGS-84 转 GCJ-02 纠偏、高德/Google 地图链接、射频电量换算
│   ├── hp_storage.py              # SD / UFS / Flash 三级持久存储与离线队列计数缓存
│   ├── hp_sensors.py              # 按键防误触、LIS2DH12TR(50Hz/±8g) 防拆、AHT20 与 GL5528
│   ├── hp_feedback.py             # EC200U 安全分句 TTS、三色灯、警闪输出与夜间引导灯
│   ├── hp_comms.py                # 非阻塞 GNSS 追踪、SMS/Voice 轮询与回拨自动接听、MQTT
│   └── hp_app.py                  # 6 阶段求助状态机、离线补传与远程指令处理
├── server/                        # 零第三方依赖调度后端与仿真器（Python 标准库 + SQLite）
│   ├── mqtt_lite.py               # 纯标准库 MQTT 3.1.1 客户端
│   ├── help_post_engine.py        # SQLite WAL 存储、幂等去重、每日运维日报与可选 Webhook
│   ├── help_post_server.py        # REST API、双 Broker 桥接与 7 场景演练导演台
│   └── simulate_help_post.py      # 命令行无硬件仿真器
├── web/                           # 微软 Fluent 2 温暖浅色风格调度台
│   ├── help_post.html             # 单文件前端页面（高德浅色底图 + GCJ-02 轨迹跃迁）
│   └── vendor/                    # 本地托管的 Leaflet 静态库
├── tools/                         # 刷机与全量验收工具
│   ├── deploy_help_post.py        # Raw-Paste 压缩上传、VfsFat 修复、SHA-256 校验与自检
│   └── verify_help_post.py        # 语法校验、pytest 套件与可选云端 HTTPS 验活
├── scripts/                       # 统一运维与云端部署脚本
│   ├── help_post.sh               # 本地 CLI（doctor / flash / start / sim / monitor / verify）
│   └── deploy_help_post_cloud.sh  # Linux 服务器 systemd + Nginx HTTPS 共存部署脚本
├── tests/                         # 单元测试与本地 TCP MQTT 3.1.1 环回集成测试
│   └── test_help_post.py
└── docs/                          # 分主题可读、易维护的技术文档
```

## 实机测试参考

在 STM32 NUCLEO-F413ZH + QADP-EC200UCNAA-Arduino 真机上刷入完整固件并连接 4G 网络后的实测数据：

- Flash 占用：10 个压缩后模块共占 `115,991` 字节，STM32 `/flash` 总计 `227,840` 字节，剩余 `109,056` 字节；EC200U `UFS` 可用 `585,008` 字节。
- 运行内存：消除高频 UFS 轮询并启用周期 GC 后，常驻运行可用 RAM 稳定在 `89,088` 字节左右。
- 板载传感器：I2C1 扫出 `0x19`（LIS2DH12TR）和 `0x38`（AHT20-F）；静置加速度 `[-0.157, -0.157, 9.767] m/s²`（`1.00 g`，倾角 `0.0°`）；室内温湿度 `26.6 °C / 47.3 %RH`；`GL5528` 室内分压 `1.04 V`；内核电压 `3.28 ~ 3.29 V`。
- 蜂窝与声光：4G 获 IP 后实测 `RSRP = -86 dBm`、`SINR = 15.5 dB`；本地 TTS 语音发声清晰；从云端 HTTPS 调度台下发 `ping` 指令，真机 4 秒内返回响应。

## 文档导航

| 文档 | 内容说明 |
| :--- | :--- |
| [docs/README.md](docs/README.md) | 按使用角色整理的文档索引 |
| [docs/quickstart.md](docs/quickstart.md) | 硬件物料、拨码核对、本地试跑、仿真联调与刷机自检步骤 |
| [docs/architecture.md](docs/architecture.md) | 系统拓扑、6 阶段状态机、MQTT 主题 JSON 契约、HTTP API 与数据库表结构 |
| [docs/hardware-and-field-guide.md](docs/hardware-and-field-guide.md) | STM32 原生引脚接线、USIM 真实短信通话开启步骤、太阳能供电与外场装配建议 |
| [docs/cloud-deployment.md](docs/cloud-deployment.md) | 在自有 Linux 服务器上部署 Mosquitto、systemd 与 Nginx HTTPS 反向代理 |
| [docs/troubleshooting.md](docs/troubleshooting.md) | 实机开发踩过的 6 个工程问题及常见报错速查表 |
| [docs/project-story.md](docs/project-story.md) | 从场景设想到实机联调上线的完整项目复盘 |
| [CONTRIBUTING.md](CONTRIBUTING.md) | 代码分层、MicroPython 5 条开发红线与提交前检查 |
| [CHANGELOG.md](CHANGELOG.md) | 版本与改动历史 |

## 上游参考与开源协议

- 移远 UniKnect 官方 MicroPython 底层 SDK 仓库：[quectel-develop/uniknect-micropython](https://github.com/quectel-develop/uniknect-micropython)
- 本仓库代码采用 [MIT License](LICENSE) 协议开源。
