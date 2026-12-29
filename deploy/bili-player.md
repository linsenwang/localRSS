# B 站内嵌播放器

`bilibili-follow` 在生成 RSS 时把 BV 号、标题和封面地址签成播放链接。PowerLinux 校验后才会向 B 站请求视频，手机播放已同步的条目时无需连接 Mac。播放器只支持无需登录的单段公开 MP4。其他视频可点「在 B 站观看」。

## 本机试播

在项目根目录运行 `python3 -m localrss.bili_player --feed output/bilibili-follow.xml --port 0`，按终端显示的本机地址打开。可将 `--feed` 换成自定义输出文件，省略 `--port` 时使用 8668。访问 `/trial.xml` 可以查看最近五条视频的试播订阅。服务按文件版本缓存视频列表，替换 XML 后下次请求自动重新读取。浏览器打开播放页会触发预加载。

## 预加载

嵌入播放器或独立播放页可见 350 毫秒后，会发起一次经过相同签名校验的预加载请求。浏览器报告省流量模式时跳过。PowerLinux 解析临时地址，把开头最多 1 MiB 缓存在内存中，响应正文为空。视频数据等点击后再传给阅读器。

缓存有效期为 5 分钟，最多 16 条，同时最多预加载两个视频。预加载和点播会复用同一视频正在进行的解析。未命中、预加载尚未完成或失败时，点击直接按正常流程请求。命中后优先响应开头的范围请求，超出缓存的部分从同一份 MP4 续传。B 站返回重定向时只尝试其接口已给出的备用镜像。

## Mac 本机取流（可选）

当 Mac 到 PowerLinux 需要中继时，可以让 Mac 直接从 B 站取流。RSS 链接、播放页和其他设备仍由 PowerLinux 提供。仅为匹配 Tailscale 客户端 IP 的签名播放页下发备用地址。播放器还会检查 Mac 平台和触控能力，避免 iPad 的桌面模式误用这条线路。探测或取流失败时回退到 PowerLinux。起播、拖动进度或播放中出现等待，连续 4.5 秒无法继续时也会切回主线路，并尽量保留当前位置和倍速。主动暂停会取消等待计时。

1. 在已配置 RSS 密钥的 Mac 上运行 `python3 deploy/install-bili-mac.py --page-origin https://<PowerLinux 的完整域名>:9443`。脚本将代码复制到用户的 Application Support 目录并安装 `com.localrss.bili-media` 登录任务。更新取流代码时重新运行。服务只监听本机 8670 端口，不读订阅文件。
2. 确认 Mac 上 8443 端口未被其他服务使用后运行 `tailscale serve --bg --https=8443 http://127.0.0.1:8670`。保留 Tailscale Serve 的客户端 IP 转发，不要开放公网访问。
3. 将脚本输出的 `BILI_MAC_ORIGIN` 和 `BILI_MAC_CLIENTS` 写入 PowerLinux 部署目录的 `.env`，同步播放器代码和 Compose 配置后重建容器。其他设备无需修改 RSS 或代理配置。
4. 停用时先从 PowerLinux 的 `.env` 移除这两项并重建容器。Mac 上运行 `tailscale serve --https=8443 off` 和 `launchctl bootout gui/$(id -u)/com.localrss.bili-media`，再移除 `~/Library/LaunchAgents/com.localrss.bili-media.plist`。

## 部署与维护

- Mac 的 `config.yaml` 使用 `embed_player: self_hosted`。签名密钥是 `~/.config/localrss/bili-player.key` 里的 32 个随机字节。服务器上对应 `~/docker/local-rss-bili/player.key`，两份文件均仅所属用户可读写。密钥不进仓库。迁移时通过 SSH 保留原密钥，更换密钥会让已发布的签名链接失效。
- PowerLinux 的 `~/docker/local-rss-bili/` 下，`compose.yaml` 对应本目录的 `bili-player.compose.yaml`。`.env` 里的 `TAILNET_IP` 和 `HTTPS_HOST` 分别是服务器的 Tailscale IPv4 和带端口的主机名。`BVID` 对应 `output/bilibili-follow.xml` 里的单条旧试播记录，用来兼容旧链接和做健康检查。日常更新无需上传 RSS 或同步视频列表。
- 服务器的 `localrss/` 只需要 `__init__.py`、`atomic.py`、`http_server.py`、`bili_video.py`、`bili_player.py`、`bili_player.html`、`models.py` 和 `feed.py`。更新后在部署目录运行 `docker compose up -d --force-recreate`。容器使用宿主机用户 1000 读取密钥。服务仅监听回环地址，Tailscale Serve 以 `--bg --https=9443 http://127.0.0.1:8670` 提供私网访问并托管证书。
- 用 `docker compose ps` 和 `tailscale serve status` 查看状态。每天的健康检查会校验 HTTPS 和旧试播订阅。检查实际点播需要从正式 RSS 选一条带完整查询参数的链接。
- 要恢复官方播放器，将 `embed_player` 改为 `html5player` 后刷新订阅。已缓存的文章是否更新取决于阅读器。
