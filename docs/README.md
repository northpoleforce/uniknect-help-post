# 文档目录

仓库里的文档按主题拆成 6 篇，按当前手头的任务选一篇打开就行：

- 第一次接触项目或手头暂时没有板子，从 [快速上手指南](quickstart.md) 开始，1 分钟就能把本地看板和演练场景跑起来。
- 外接防水按钮、切 USIM 测真实通话和太阳能供电，查 [硬件接线与外场装配指南](hardware-and-field-guide.md)。
- 改状态机、加 MQTT 字段或者对接社区网格系统，看 [系统架构与通信协议](architecture.md) 和 [CONTRIBUTING.md](../CONTRIBUTING.md)。
- 要部署到公网 Linux 服务器开 HTTPS，照着 [云端 HTTPS 部署指南](cloud-deployment.md) 走。
- 碰到刷机空间不足、串口没输出或定位拿不到坐标，翻 [实机排障与踩坑手册](troubleshooting.md)。
- 想了解方案权衡和完整开发经过，看 [项目复盘](project-story.md)。

## 文档清单

| 文件 | 适用场景 |
| :--- | :--- |
| [quickstart.md](quickstart.md) | 本地演练、仿真联调、硬件准备、一键刷机与验收命令 |
| [architecture.md](architecture.md) | 硬件与系统拓扑图、6 阶段状态机、MQTT 主题规范、REST API 与 SQLite 表结构 |
| [hardware-and-field-guide.md](hardware-and-field-guide.md) | STM32 原生引脚映射、拨码检查、USIM 开通、电源选型与无障碍合规说明 |
| [cloud-deployment.md](cloud-deployment.md) | Mosquitto、systemd 守护进程、Nginx 子路径反代与共存配置 |
| [troubleshooting.md](troubleshooting.md) | 开发期真实踩过的 6 个工程问题与常见异常排查表 |
| [project-story.md](project-story.md) | 场景来由、方案权衡、实测数据与后续外场待办 |
