# 云端 HTTPS 部署指南

> **部署边界：**云脚本要求每次显式选择附加 Broker：指定 `host:port` 或用 `none` 关闭；省略会在远程操作前失败。本机 Broker 仍为 `127.0.0.1:1883`（SOS 可通过环境变量修改）。升级前请核对现有服务和设备使用的 Broker，选择 `none` 可能导致仍依赖原附加 Broker 的设备断联；使用公共 Broker 时只能传输无敏感信息的模拟数据。设备固件可能仍有公共 Broker 默认值，需单独检查并修改。HTTP API 没有内建身份认证，HTTPS 和环回后端并不提供访问控制；仅在可信网络或 VPN 中使用，公开访问前须另行配置并验证认证、授权和 MQTT 安全通道。共存代理片段拒绝 Nginx 接收到的明文 HTTP；若 TLS 在上游终止，需自行设计并验证安全的代理配置。部署脚本会修改远端配置、重启服务并重载 Nginx，请先检查现有站点及备份。


> **安全风险：**本项目是求助原型，不能替代公共急救电话或现场应急设施。HTTP API 没有内建身份认证；默认公共 MQTT 使用明文连接，其他人可能读取或伪造求助信息。不要用真实求助和位置数据进行公开演示；部署前须自行配置访问控制、MQTT 认证、主题权限和加密通道。

将 `server/` 和 `web/` 部署到公网 Linux 服务器后，社区志愿者便可以通过 HTTPS 在手机或电脑上打开调度看板。服务端依赖 Python 3 标准库和 SQLite，可在 1 核、1 GB 内存的轻量主机上运行。

## 服务器前置条件

1. 一台具备公网 IPv4 和域名的 Linux 服务器（以 Ubuntu 22.04 / Debian 12 为例）。证书申请和续期可能需要 `80`、`443`；MQTT 仅向经过授权的设备网络开放。
2. 安装基础组件：

```bash
sudo apt update
sudo apt install -y python3 nginx mosquitto rsync
```

3. 配置域名的 HTTPS 证书，并为 MQTT 配置设备凭据、主题 ACL 和加密通道。现有示例尚未提供经过验证的完整公网安全配置；完成适配前仅在隔离网络中使用模拟数据。
4. 在你的 Nginx 站点 `server { ... }` 块里预留一行子配置引入（支持多个物联网项目挂在同一域名下互不干扰）：

```nginx
include /etc/nginx/snippets/quectel-coexist-*.conf;
```

## 一键部署脚本

仓库自带的 `scripts/deploy_help_post_cloud.sh` 会自动完成本地语法校验、`rsync` 同步代码与本地 Leaflet 静态资源、创建 `systemd` 守护服务、生成独立的 `/etc/nginx/snippets/quectel-coexist-help-post.conf`（`nginx -t` 失败时自动回滚）并做公网健康检查。

执行部署命令：

```bash
./scripts/deploy_help_post_cloud.sh root@your-server.example help.example.com none
```

命令参数说明：

- 第 1 个参数：SSH 登录目标，例如 `root@203.0.113.10` 或你本地 `~/.ssh/config` 里的主机别名。
- 第 2 个参数：对外提供 HTTPS 访问的域名，部署完成后看板地址为 `https://<域名>/help/`。
- 第 3 个参数（可选）：附加监听的第二个 MQTT Broker，必须指定：填写 `host:port` 连接，`none` 表示关闭。

如果同一域名下还有其他服务，可以通过 `COEXIST_HEALTH_URLS` 指定健康检查地址。脚本重载 Nginx 后会检查这些地址：

```bash
COEXIST_HEALTH_URLS="https://help.example.com/api/health" \
  ./scripts/deploy_help_post_cloud.sh root@your-server.example help.example.com none
```

## 部署后的服务端布局

| 路径 / 项 | 说明 |
| :--- | :--- |
| `/opt/quectel-help-post/` | 独立运行目录，包含 `server/`、`web/`、`micropython/help_post/` 与持久化数据库 `data/help_post.db` |
| `127.0.0.1:8092` | 后端仅绑定本地回环端口，对外统一由 Nginx 终止 TLS |
| `quectel-help-post.service` | `systemd` 服务，进程退出 3 秒后自动拉起 |
| `/etc/nginx/snippets/quectel-coexist-help-post.conf` | `/help` 301 跳转至 `/help/`，`/help/` 反代至 `http://127.0.0.1:8092/` |

前端 `web/help_post.html` 中的全部接口请求通过 `new URL(rel, window.location.href)` 解析相对路径，Leaflet 资源同样使用相对路径 `vendor/leaflet.min.*`，因此服务既能在 `/help/` 子路径下运行，也可以直接挂在根路径 `/` 使用，不需要修改 HTML 代码。

## 开发板指向自有服务器

部署完成后，打开设备端 `micropython/help_post/hp_config.py`，将 `mqtt_broker` 改成你的服务器公网 IP 或域名，保留 `mqtt_backup_broker` 作为备用（或留空），再重新执行 `./scripts/help_post.sh flash` 刷入板卡即可。

## 常用运维与日志排查

登录服务器后查看服务状态和实时日志：

```bash
sudo systemctl status quectel-help-post
sudo journalctl -u quectel-help-post -f -n 80
```

确认云端健康接口返回 JSON 且 `mqtt.connected` 为 `true`：

```bash
curl -fsS https://help.example.com/help/api/health
```

Webhook 默认关闭，包括升级前已保存的地址。要启用，服务器管理员先通过受保护的服务配置将环境变量 `HELP_POST_WEBHOOK_URL` 设置为唯一批准的完整 HTTPS URL（包括路径和查询参数），重启服务，再在看板填写完全相同的地址。留空保存可关闭转发；撤销或修改环境变量也会阻止旧地址发送。URL 可能含令牌，应保护服务配置及数据库，避免写入仓库、命令历史或公开日志。

后端只向批准的地址异步 POST 求助或防拆事件 JSON，解析得到的所有地址必须是公网地址，连接固定到经验证的地址，TLS 校验原域名，不跟随重定向，也不使用代理。私网目标、HTTP 地址及依赖重定向的网关不受支持。概览与新通信日志不会返回地址或令牌；旧数据库及历史日志仍可能包含敏感地址，应按需清理和轮换令牌。

该服务的管理 API 本身没有身份认证；公网部署必须在反向代理或网络层限制访问并启用认证。事件数据将发送给批准的第三方，管理员应验证接收方并控制网络出口。
