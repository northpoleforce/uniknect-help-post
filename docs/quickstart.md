# 快速上手指南

不管你手头有没有开发板，都可以按手上的条件挑一条路径先跑起来。

## 环境要求

- 运行调度台后端和网页看板：Python 3.8 或更高版本，不依赖任何第三方库。
- 刷写开发板与运行自动化测试：额外安装 `pyserial` 和 `pytest`（`pip install -r requirements.txt`）。
- 校验前端内嵌 JS 语法（可选）：Node.js 18+。

先执行体检脚本确认本机环境与串口：

```bash
./scripts/help_post.sh doctor
```

## 路径一：零硬件体验调度看板

直接拉起本地调度台，默认监听 `http://127.0.0.1:8092`，同时会注入一台演示求助桩 `demo_park_post_03`：

```bash
./scripts/help_post.sh start
```

如果你的网络不允许出站访问 `1883` 端口，或者只想离线看页面效果，加上 `--no-mqtt`：

```bash
./scripts/help_post.sh start --no-mqtt
```

浏览器打开 `http://127.0.0.1:8092/`，顶部“场景演练”工具栏可以直接触发 7 个完整流程：

1. 一键求助全流程：演示 2 秒长按确认、4 秒短超时先携带固定桩位发出求助、多志愿者短信镜像、1 号志愿者超时自动转拨 2 号接通免提对讲，以及后台 3D GNSS 锁星后的坐标补发和地图虚线跃迁。
2. 误触撤回取消：演示触发求助后 3 秒内按下取消键，撤回工单并向志愿者补发取消短信。
3. 志愿者回拨自动接听：演示外部志愿者回拨求助桩，响铃第 2 声自动接听进入双向免提对讲。
4. 立柱倾倒防拆 / 立柱撞击告警：演示柱体倾斜 46.8° 或遭受 4.15 g 撞击后的防拆上报。
5. 夜间照明联动：演示光敏电阻采样升至 2.94 V（天黑）自动点亮引导灯，回落至 1.12 V 自动熄灭。

## 路径二：命令行仿真器跑真实 MQTT 协议

在保持 `./scripts/help_post.sh start` 运行的前提下，新开一个终端启动虚拟设备：

```bash
./scripts/help_post.sh sim
```

仿真器复用 `micropython/help_post/hp_app.py` 里的设备端真实状态机，只是把底层传感器和蜂窝模块替换成可控的模拟对象。进入 `sim>` 提示符后输入单个字母回车即可操作：

- `h`：长按触发求助状态机
- `c`：按下取消键撤回误触
- `g`：注入一条新鲜的 3D GNSS 9 星坐标，触发后台精准坐标补发
- `b`：模拟志愿者连续振铃 2 次，触发自动免提接听
- `t`：模拟立柱倾倒 48° 触发防拆告警
- `n`：切换昼夜光照电压，观察夜间引导灯迟滞开关
- `q`：安全退出

你也可以在网页端对这台虚拟桩点击“远程 TTS 喊话安抚”“远程巡检 Ping”或修改志愿者联系人列表，在终端里能实时看到设备端收到下行 MQTT 指令后的打印输出。

## 路径三：真机组装、刷机与实测

### 1. 硬件接线与拨码核对

将 QADP-EC200UCNAA-Arduino 扩展板对准针脚插到 STM32 NUCLEO-F413ZH 底板上，然后检查四处连接：

- `J101` 接口拧紧 4G 胶棒天线，`J102` 接口接上无源 GNSS 天线。
- `J402` 接口接好 8 欧 1 瓦腔体扬声器（开机和求助安抚语音从这里播出）。
- 拨码开关 `S201` 拨至 `DC/USB`，`S502` 拨至 `MCU/ARDU`；桌面默认用板载物联网卡跑 4G MQTT，保持 `S501` 在 `ESIM` 位置即可（如需真机发蜂窝短信与打真实语音电话，切至 `USIM` 并插卡，见 [hardware-and-field-guide.md](hardware-and-field-guide.md)）。
- 用 Micro-USB 线把底板顶部 ST-LINK 接口 `CN1` 连到电脑，确认出现 `/dev/ttyACM0`（macOS 为 `/dev/cu.usbmodem*`，Windows 为 `COMx`）。

### 2. 自定义设备编号与 Broker（可选）

如果多块开发板同时连在公共测试服务器 `broker.emqx.io` 上，建议先修改 `micropython/help_post/hp_config.py` 中的 `device_id`、`post_name` 和固定桩位坐标 `post_lat`、`post_lon`，避免和别人的演示板共用 `help_post_01`。如果已经自建了私有 Mosquitto，把 `mqtt_broker` 改成你的服务器 IP 或域名。

### 3. 一键压缩刷机、硬件自检并自动启动

```bash
pip install -r requirements.txt
./scripts/help_post.sh flash
```

若串口不是 `/dev/ttyACM0`，通过环境变量指定：

```bash
HELP_POST_SERIAL=/dev/ttyACM1 ./scripts/help_post.sh flash
```

刷机脚本会依次完成以下动作：等待串口空闲、自动发 UART Break 复位进入 Raw REPL、清理旧残留 `.py` 文件、检测并自动修复 VfsFat 孤儿簇泄漏、用 `tokenize` 去除注释压缩代码、通过 Raw-Paste 分片写入并逐个校验 SHA-256，随后执行一次真机自检，打印出包含 I2C 地址、加速度、温湿度、光敏、电压、4G IP、RSRP/SINR 和剩余 Flash/RAM 的 `SELF_TEST_JSON`，最后软重启自动拉起主程序。

想持续查看串口输出可以运行：

```bash
./scripts/help_post.sh monitor
```

### 4. 安全模式入口

如果自己改动代码后导致上电异常、无法进入 REPL，在板卡通电或按 RESET 时持续按住板载蓝色按键 `SW`（`PC13`）超过 0.6 秒，`boot.py` 会跳过 `main.py` 直接停在 MicroPython REPL 提示符。

## 运行全量自动化校验

```bash
./scripts/help_post.sh verify
```

如果已部署公网 HTTPS 服务，可以一并传入地址做公网健康检查：

```bash
./scripts/help_post.sh verify https://your-domain.example/help/
```
