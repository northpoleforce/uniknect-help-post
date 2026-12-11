# 云端 HTTPS 部署指南

将 `server/` 和 `web/` 部署到公网 Linux 服务器后，社区志愿者便可以通过 HTTPS 在手机或电脑上打开调度看板。服务端依赖 Python 3 标准库和 SQLite，可在 1 核、1 GB 内存的轻量主机上运行。

## 服务器前置条件

1. 一台具备公网 IPv4 和域名的 Linux 服务器（以 Ubuntu 22.04 / Debian 12 为例），安全组放行 `80`、`443`（HTTPS）和 `1883`（MQTT）。
2. 安装基础组件：

```bash
sudo apt update
sudo apt install -y python3 nginx mosquitto rsync
```

3. 配置好域名的 HTTPS 证书（可用 Let's Encrypt `certbot --nginx` 自动签发），并允许 Mosquitto 监听 `1883` 端口（建议按你的实际需求开启用户名密码鉴权，并在设备端 `hp_config.py` 中同步填写 `mqtt_user` 与 `mqtt_password`）。
4. 在你的 Nginx 站点 `server { ... }` 块里预留一行子配置引入（支持多个物联网项目挂在同一域名下互不干扰）：

```nginx
include /etc/nginx/snippets/quectel-coexist-*.conf;
```

## 一键部署脚本

仓库自带的 `scripts/deploy_help_post_cloud.sh` 会自动完成本地语法校验、`rsync` 同步代码与本地 Leaflet 静态资源、创建 `systemd` 守护服务、生成独立的 `/etc/nginx/snippets/quectel-coexist-help-post.conf`（`nginx -t` 失败时自动回滚）并做公网健康检查。

执行部署命令：

```bash
./scripts/deploy_help_post_cloud.sh root@your-server.example help.example.com
```

命令参数说明：

- 第 1 个参数：SSH 登录目标，例如 `root@203.0.113.10` 或你本地 `~/.ssh/config` 里的主机别名。
- 第 2 个参数：对外提供 HTTPS 访问的域名，部署完成后看板地址为 `https://<域名>/help/`。
- 第 3 个参数（可选）：附加监听的第二个 MQTT Broker，默认同时桥接本机 `127.0.0.1:1883` 和公共 `broker.emqx.io:1883`；如果只允许私有 Broker 接入，传 `none` 关闭公共 Broker 桥接。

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

如需接入社区现有的微信机器人、飞书群机器人或网格工单系统，在网页看板“桩体策略与远程配置”页签底部填写 Webhook URL。后端收到求助或防拆事件时会异步 POST 一份标准 JSON；留空则不发送外部请求。
