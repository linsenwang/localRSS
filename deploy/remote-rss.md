# 远端抓取、归档和告警

## 三台机器的分工

- rmsh 的 `~/local_rss` 每小时第 06、21、36、51 分钟由 cron 调用 `deploy/linux-refresh.sh`。抓取程序按计划选择源，Docker Compose 在 Tailscale 地址的 8666 和 8667 端口提供 RSS 和 Hub。配置用 `python3 deploy/linux-config.py "$(tailscale ip -4)"` 从 Mac 的配置生成，输出应写到独立文件，核对后再安装到服务器。服务器需要自己的 Python 虚拟环境、Chrome 和登录配置。
- Mac 上 `mirror_ssh: rmsh` 的源通过 SSH 和 rsync 同步。定时同步比服务器晚一分钟，校验 XML 和状态中的 GUID，保留 Mac 原订阅地址。若上一轮尚未结束，下一轮继续同步。微信抓取、归档和推送留在 Mac。
- alsh 的 FreshRSS 直接订阅 rmsh 的十个源和 Mac 的微信源。迁移时保留原订阅 ID 和分类，在新 Hub 确认回调后注销旧回调。迁移前的数据库和 WebSub 备份在 alsh 的 `~/.local/share/local-rss-backup/20261229-232645/`。

## 日常检查

在 Mac 执行 `./main.sh` 可立即刷新全部源，也可以指定源 ID。`./main.sh ping ithome` 只通知对应 Hub。服务器收到通知和阅读器确认投递分为两步。检查远端回执时查看下列命令输出中的 `delivery`，预期为「已确认」。

手动刷新最多等待远端抓取 10 分钟。部分源失败时，rmsh 将成功的源 ID 返回给 Mac。Mac 只同步这些源，其余源保留上次订阅，本轮仍返回失败状态。SSH 断开或缺少可靠的成功清单时不会用旧缓存冒充刷新成功。

~~~sh
./main.sh schedule
ssh rmsh 'cd ~/local_rss && docker compose ps && .venv/bin/python rss.py --status --json'
ssh rmsh 'cd ~/local_rss && tail -50 logs/refresh-$(date +%F).log'
ssh alsh 'journalctl --user -u localrss-watch.service -n 20 --no-pager'
~~~

## 归档与恢复

Mac 的 `archive/.before-rmsh-20261229/` 保留迁移快照。日常归档继续放在 `archive/`。Mac 在线时每隔至少六小时，在下次定时同步时增量复制服务器的 JSONL、压缩分段和 B 站观看历史。同步不删除本地独有的文件，同名文件按远端版本更新。备份成功时间见 `state/.mirror/rmsh/archive.synced`。微信归档由 Mac 直接维护。

rmsh 另存一份备份，目录为 `~/.local/share/local-rss-backup/`，独立于项目工作目录。

- `before-rmsh-20261229/` 是迁移前的非微信归档快照。
- `latest.tar.gz` 包含十个远端源的归档和 B 站观看历史。定时任务每隔至少六小时执行一次打包，即使 Mac 离线也可以更新。压缩包通过 gzip 检验和 tar 文件比对后再替换上一份，失败时通过心跳报告错误。
- `mac/` 接收 Mac 定时备份时上传的公众号文章归档。只有微信源的 `options.archive_backup_ssh` 与镜像主机一致时才上传。数据库、缓存和登录信息留在本机。

恢复前先暂停相应机器的调度，另存现有文件。将备份解压到空目录，按源核对分段后恢复。也可从 Mac 的日常归档或迁移快照恢复。当前窗口可从 Mac 镜像中的 `state/<id>.json` 恢复，随后在服务器运行 `./deploy/linux-refresh.sh -- <id>` 重新生成带远端地址的订阅。用 `./main.sh archive` 检查归档，并核对回执后恢复调度。浏览器登录信息和 Hub 回调密钥不在归档内。

## 重新登录

服务器通过 Playwright 操作真实 Chrome。需要重新登录时在 Mac 运行下面的命令，B 站将末尾的 `zhihu` 换成 `bilibili`。

~~~sh
ssh -T -o ExitOnForwardFailure=yes -L 127.0.0.1:15988:/home/yangqian/local_rss/.display/web.sock rmsh 'cd ~/local_rss && ./deploy/linux-login.sh zhihu'
~~~

等到出现提示后，打开[本机登录窗口](http://127.0.0.1:15988/vnc.html?autoconnect=true&resize=scale)。登录完成后关闭远端 Chrome 窗口。临时会话最长 15 分钟。服务器的 `.display/` 包含 TigerVNC、Openbox 和 noVNC，虚拟环境提供 websockify。独立安装在 `.chrome-release/` 下的 Chrome 需手动更新。

## RSS 运行提醒

alsh 上的 `localrss-watch.timer` 每五分钟检查一次 rmsh。检查项包括 RSS、Hub、定时任务心跳（32 分钟）、各源上次成功抓取（80 分钟）、抓取退出码、归档待写和推送回执。增减源时同步调整 `deploy/watch/watch.py` 中预期的源数量。

连续两次出现同一异常会新增一条提醒，故障不变时不重复发布，恢复后再发一条。提醒由 alsh 的 `localrss-alert-feed.service` 在 Tailscale 的 8668 端口提供，事件变化时直接调用本机 FreshRSS 刷新。若 alsh 或 FreshRSS 自身离线，提醒无法实时送达。
