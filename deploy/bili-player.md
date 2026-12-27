# B 站内嵌播放器

`bilibili-follow` 在生成 RSS 时把 BV 号、标题和封面地址签成播放链接。PowerLinux 校验后才会向 B 站请求视频，手机播放已同步的条目时无需连接 Mac。播放器只支持无需登录的单段公开 MP4。其他视频可点「在 B 站观看」。

## 预加载

嵌入播放器或独立播放页可见 350 毫秒后，会发起一次经过相同签名校验的预加载请求。浏览器报告省流量模式时跳过。PowerLinux 解析临时地址，把开头最多 1 MiB 缓存在内存中，响应正文为空。视频数据等点击后再传给阅读器。

缓存有效期为 5 分钟，最多 16 条，同时最多预加载两个视频。未命中、预加载尚未完成或失败时，点击直接按正常流程请求。命中后优先响应开头的范围请求，超出缓存的部分从同一份 MP4 续传。B 站返回重定向时只尝试其接口已给出的备用镜像。

## 部署与维护

- Mac 的 `config.yaml` 使用 `embed_player: self_hosted`。签名密钥是 `~/.config/localrss/bili-player.key` 里的 32 个随机字节。服务器上对应 `~/docker/local-rss-bili/player.key`，两份文件均仅所属用户可读写。密钥不进仓库。迁移时通过 SSH 保留原密钥，更换密钥会让已发布的签名链接失效。
- PowerLinux 的 `~/docker/local-rss-bili/` 下，`compose.yaml` 对应本目录的 `bili-player.compose.yaml`。`.env` 里的 `TAILNET_IP` 和 `HTTPS_HOST` 分别是服务器的 Tailscale IPv4 和带端口的主机名。`BVID` 对应 `output/bilibili-follow.xml` 里的单条旧试播记录，用来兼容旧链接和做健康检查。日常更新无需上传 RSS 或同步视频列表。
- 服务器的 `localrss/` 只需要 `__init__.py`、`bili_video.py`、`bili_player.py`、`bili_player.html`、`models.py` 和 `feed.py`。更新后在部署目录运行 `docker compose up -d --force-recreate`。容器使用宿主机用户 1000 读取密钥。服务仅监听回环地址，Tailscale Serve 以 `--bg --https=9443 http://127.0.0.1:8670` 提供私网访问并托管证书。
- 用 `docker compose ps` 和 `tailscale serve status` 查看状态。每天的健康检查会校验 HTTPS 和旧试播订阅。检查实际点播需要从正式 RSS 选一条带完整查询参数的链接。
- 要恢复官方播放器，将 `embed_player` 改为 `html5player` 后刷新订阅。已缓存的文章是否更新取决于阅读器。
