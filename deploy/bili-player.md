# B 站内嵌播放器

`bilibili-follow` 在生成 RSS 时把 BV 号、标题和封面地址签成播放链接。PowerLinux 校验后才会向 B 站请求视频，手机播放已同步的条目时无需连接 Mac。播放器只支持无需登录的单段公开 MP4。其他视频可点「在 B 站观看」。

## 本机试播

在项目根目录运行 `python3 -m localrss.bili_player --feed output/bilibili-follow.xml --port 0`，按终端显示的本机地址打开。可将 `--feed` 换成自定义输出文件，省略 `--port` 时使用 8668。访问 `/trial.xml` 可以查看最近五条视频的试播订阅。服务按文件版本缓存视频列表，替换 XML 后下次请求自动重新读取。浏览器打开播放页会触发预加载。

## 设备直连和预加载

正式订阅的播放页可见 350 毫秒后，设备向 PowerLinux 的同源接口 `/direct/` 请求临时地址。接口校验 RSS 签名，只返回已验证域名的公开 MP4 地址，响应禁止缓存。地址不会写入 RSS。设备尝试直接向 B 站 CDN 请求前两个字节。若浏览器能跨域读取 206 响应，点击后就直接从 CDN 播放，PowerLinux 无需中转视频。播放器最多使用这份地址 5 分钟来起播，正在播放时不会定时换线。

如果 Mac 本机取流节点已就绪，会和直连探测并行预加载开头最多 1 MiB。其他设备在 CDN 拒绝请求、浏览器不允许跨域读取或探测超过 1.8 秒时，才由 PowerLinux 预加载。旧版无签名试播页只走预加载。省流量模式下跳过点击前的直连探测和预加载。点击时如果探测尚未完成，就立即用已就绪的线路播放。稍后探测成功的线路只在当前线路出错或卡顿时启用。

媒体出错时立即尝试下一条可用线路。起播、拖动进度或播放中连续等待 3 秒也会尝试换线，尽量保留当前位置和倍速。主动暂停会取消计时。每条线路只自动尝试一次，全部失败后可手动重试。

常规线路都失败或卡顿时，播放器会通过独立的 `/lite/` 地址尝试 B 站公开的低码率 MP4。仍然优先使用已就绪的 Mac 本机服务，再尝试 PowerLinux。如果只剩同一台服务器的低码率版本，首次连接尚未收到视频元数据时，单纯等待不会触发降画质。两种码率分别缓存解析结果，不会混用文件片段。

缓存有效期为 5 分钟，最多 16 条，同时最多预加载两个视频。预加载和点播会复用同一视频正在进行的解析。未命中、预加载尚未完成或失败时，点击直接按正常流程请求。命中后优先响应开头的范围请求，超出缓存的部分从同一份 MP4 续传。B 站返回重定向时只尝试其接口已给出的备用镜像。

## Mac 本机取流（可选）

如果浏览器不能直连，Mac 可以通过本机服务从 B 站取流。PowerLinux 只向匹配 Tailscale 客户端 IP 的签名播放页下发本机服务地址。播放器还会检查 Mac 平台和触控能力，避免 iPad 的桌面模式误用这条线路。探测或取流失败时回退到 PowerLinux。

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
