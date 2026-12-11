# 参与维护与开发约定

如果你打算修改固件逻辑、调整前端看板或适配新的传感器，先花两分钟看一遍这里的模块边界和硬件红线，可以少踩几轮真机排障的坑。

## 代码分层

仓库分成四块，彼此尽量保持单向依赖：

1. `micropython/help_post/` 是跑在 STM32 MicroPython 上的设备端代码。里面的纯逻辑模块（`hp_config.py`、`hp_clock.py`、`hp_geo.py`、`hp_app.py` 的核心状态机）同时也被电脑端的后端、仿真器和单元测试直接复用，改动时要兼顾标准 Python 3 与 MicroPython 1.27。
2. `server/` 是调度台后端与命令行仿真器，保持零第三方依赖（只用 Python 3.8+ 标准库和 SQLite），方便直接在任意 Linux 机器上起服务。
3. `web/help_post.html` 是单文件前端，不引入打包构建链。修改页面时直接编辑该文件，并保留相对路径 `apiUrl()` 与 `vendor/leaflet.min.*` 引用，这样根路径和 `/help/` 子路径部署都能正常工作。
4. `tools/`、`scripts/` 和 `tests/` 负责刷机、本地运维和回归测试。

## 修改固件时的 5 条硬红线

这几条都在真实开发板上出过故障，CI 也会做静态拦截：

1. 不要在 `micropython/help_post/` 中调用 `str.isalnum()` 或 `str.splitlines()`。STM32 MicroPython 字符串对象缺少这些方法，判断字符范围用 `ord(ch)`，按行拆分用 `replace("\r\n", "\n").split("\n")`。
2. 不要使用 `machine.Pin("D8")`、`Pin("D2")` 这类 Arduino 别名。在 NUCLEO-F413ZH 固件里 `'D8'` 映射到了 `PD8`（ST-LINK `USART3_TX`），一旦操作就会把调试串口锁死。所有外接 GPIO 一律写 STM32 芯片原生引脚名，例如 `PF15`、`PE11`、`PE13`、`PC3`。
3. 不要在 `step_fast()` 或 `step_slow()` 的高频循环里反复打开 `UFS:` 文件。每 250 毫秒发一次 `AT+QFOPEN` 会拖慢主循环并引发内存抖动，状态计数放内存缓存，只在真正发生写入时落盘。
4. 不要把 `hp_comms.py` 切回 `umqtt.robust`。它的 `reconnect()` 在 4G 抖动时会进入同步死循环，卡死物理按键扫描；保持 `umqtt.simple` 配合外层非阻塞重连与 22 秒 Ping 保活。
5. 发往 EC200U `tts_play()` 的单段文本不要超过 36 个字符或 110 个 UTF-8 字节，否则模组底层会返回 `-3`。新增提示词请继续走 `hp_feedback.py` 的自动分句队列。

## 提交前的自检流程

改完代码后，在仓库根目录跑完以下两步再提交：

```bash
pip install -r requirements.txt
python3 tools/verify_help_post.py
```

`verify_help_post.py` 会依次检查所有 Python 文件编译语法、`web/help_post.html` 内嵌 JS 语法（调用 `node --check`）以及 `tests/test_help_post.py` 全部 8 项单元测试与本地 TCP MQTT 3.1.1 环回集成测试。

如果改动涉及传感器、串口、TTS 或网络底层，接上开发板再跑一次实机烧录与自检：

```bash
./scripts/help_post.sh flash
```

## 安全与脱敏提醒

公开提交前请确认代码中没有混入真实手机号码、个人云服务器 IP、SSH 别名、MQTT 密码或业务 Webhook Token。`hp_config.py` 中的 `enable_real_sms` 和 `enable_real_voice` 默认应保持 `False`，避免新用户未改占位号码就直接触发真实外呼。
