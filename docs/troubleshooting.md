# 实机排障与踩坑手册

以下记录了 STM32 NUCLEO-F413ZH + QADP-EC200UCNAA-Arduino 真机调试中遇到的 7 个问题，文末还有常见异常速查表。

## 真机调试中遇到的问题

### 1. 使用 `Pin('D8')` 导致串口 REPL 彻底失联

按照 Arduino 扩展板丝印把外部引脚写成 `machine.Pin("D8")` 或 `Pin("D2")` 时，NUCLEO-F413ZH 的 MicroPython 固件把 `'D8'` 解析成了芯片的 `PD8` 引脚，也就是板载 ST-LINK 的 `USART3_TX`。只要初始化为输出，USB 虚拟串口立刻断连。

外接 GPIO 应使用 STM32 芯片原生引脚名：`PF15`（D2）、`PE11`（D5）、`PE13`（D3）、`PC3`（A2）。万一自己改动引脚不小心锁死串口，上电或按 RESET 时持续按住板载蓝色键 `SW`（`PC13`）超过 0.6 秒，进入 `boot.py` 安全模式跳过 `main.py` 即可救回。

### 2. MicroPython 缺少 `str.isalnum()` 与 `.splitlines()`

电脑端 Python 3 跑 `pytest` 全部通过，但第一次刷进 STM32 执行到生成高德链接时抛出 `AttributeError: 'str' object has no attribute 'isalnum'`。后续排查整个固件发现，`.splitlines()` 在不同 MicroPython 构建上也存在兼容差异。

解决办法是 `hp_geo.py` 用 `ord(ch)` ASCII 区间判断合法字符，`hp_clock.py` 和 `hp_storage.py` 统一改用 `replace("\r\n", "\n").split("\n")` 拆分行。仓库的 GitHub Actions CI 已加入静态检查，防止以后误引回来。

### 3. 主循环每 250 毫秒读 UFS 与 `umqtt.robust` 同步重连卡死

早期实机常驻运行几分钟后出现心跳中断且 `Ctrl-C` 无响应。给主循环加逐阶段耗时统计后发现两个叠加原因：一是 `step_slow()` 每 250 毫秒调一次 `self.storage.queue_size()`，每次都向 EC200U 发 `AT+QFOPEN="hp_queue.jsonl",2`，每秒 4 次 AT 文件操作既拖慢主循环又导致堆内存持续下降（每轮少约 1.3 KB）；二是 `umqtt.robust` 遇到 4G NAT 闪断时会进入同步死循环 `reconnect()`，直接把按键扫描堵死。

解决办法有三步：在 `hp_storage.py` 里增加内存队列计数 `_queue_count`，只在初始化与队列实际变更时读写文件；在 `hp_comms.py` 里换回非阻塞的 `umqtt.simple`，配合 22 秒主动 `mqtt.ping()` 保活和外层 10 秒非阻塞重试；在 `hp_app.py` 的低频步进尾部调用 `gc.collect()`。改完后设备稳态可用内存从 27 KB 提升并保持在 89 KB 左右。

### 4. `MQTTLiteClient.publish()` 返回 `None` 导致下发记录为空

云端看板向设备发远程 `ping` 指令时，虽然消息已经发出，但接口返回的 `delivered_brokers` 却是空数组。排查 `server/mqtt_lite.py` 发现 `publish()` 成功时不返回值（返回 `None`），失败才抛异常，而调用处用了 `if cli.connected and cli.publish(...)` 来判断是否成功。改成 `try/except` 捕获异常后正常返回送达的 Broker 列表。

### 5. EC200U TTS 单次超 160 字节报错 `-3` 与并发写 UFS 偶发 `EIO`

播报较长的中文安抚语时，EC200U 底层 `tts_play()` 在 UTF-8 字节数超过约 160 字节后会返回 `-3` 拒绝播放；另外一边播 TTS 一边通过 `quectel.File` 写 `UFS:` 时，AT 串口偶发返回 `[Errno 5] EIO`。

解决办法是 `hp_feedback.py` 中的 `split_tts_chunks()` 强制按中文标点把文本拆成每段不超过 36 个字符且不超过 110 字节，段间留 180 毫秒间隔；`hp_storage.py` 则实现 `SD:`、`UFS:`、`/flash` 三级降级，并且读取 `quectel.File` 前先用 `seek(0, SEEK_END) + tell()` 拿到准确长度，避免多读一次 EOF 导致 AT 通道卡住。

### 6. 旧版板载固件缺少 `quectel.SMS` / `quectel.LBS`

实机检查 `dir(quectel)` 时发现，部分出厂的 `1.27.0-preview` 固件已经包含 `Audio`、`Voice`、`GNSS`、`Network`、`File`，但没有编入新版 `v1.6.0` 的 `SMS` 和 `LBS`。固件改成了启动时动态探测这两个模块：存在且插 USIM 时直接原生调用；缺失时自动回退到 4G MQTT 把短信原文镜像到 Web 调度台，并在网页“桩体体检”页签里如实显示各个模块的就绪状态。

### 7. EC200U `quectel.File.open(path, "a")` 指针停在偏移 0

为降低黑匣子写入耗时，把 `hp_blackbox.jsonl` 从全量重写改为追加写后，实机读取 UFS 文件发现新写入的内容覆盖了文件开头，把第一行 JSON 截成了残缺片段。单独在开发板上用 `f.tell()` 测试确认：EC200U 底层 `File.open(path, "a")` 打开已有文件时不会截断文件，但文件指针停在偏移 `0`，不会自动跳到文件末尾。

解决办法是在 `_QuectelFileBackend.append_line()` 打开文件后立即调用 `f.seek(0, File.SEEK_END)` 并用 `f.tell()` 读取当前真实长度：未超过上限时直接从文件尾 O(1) 追加，超过上限或发生异常时关闭文件再执行轮转重写。这样既消除了反复全量读写的阻塞，也避免了黑匣子文件被从头覆盖。

## 常见异常速查表

| 现象 | 常见原因 | 处理方式 |
| :--- | :--- | :--- |
| 刷机报 `OSError: 28 (ENOSPC)` | `/flash` 里有旧项目残留或 FatFs 孤儿簇泄漏 | 直接运行 `python3 tools/deploy_help_post.py`，脚本会自动清理旧 `.py` 并在孤儿簇过多时重建 VfsFat |
| 刷机卡在连接串口 | 上一个串口监视进程未退出，或系统权限不足 | 关闭占用 `/dev/ttyACM0` 的终端，Linux 用户加入 `dialout` 组后重新登录 |
| 开机后长时间不上线 | 4G 天线未拧紧、`S501` 拨码错位或出站 1883 端口被防火墙拦截 | 核对 `J101` 天线和 `S501=ESIM`，先用 `./scripts/help_post.sh monitor` 看 `net_online` 与 `active_broker` 日志 |
| 室内一直显示“固定求助桩位预设坐标” | 室内无卫星信号，GNSS 无法完成 3D 锁星 | 属于正常降级表现；将 `J102` 无源天线移至窗外或室外空旷处等待 30 到 90 秒观察自动补发 |
| 网页打开后地图空白或打不开 | 静态库路径未同步或浏览器屏蔽第三方瓦片 | 检查 `web/vendor/leaflet.min.js` 是否存在；如高德瓦片在海外网络加载失败，等待 5 个瓦片错误后会自动切换 OpenStreetMap |
| 播报有破音或板子一发声就重启 | USB 供电电流不足 | 换用带 5V/2A 供电的适配器或短粗数据线，避免从供电偏弱的前置 USB 口取电 |
