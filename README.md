# local_rss

把网站动态、通知和本地记录整理成 RSS 2.0。每个源保留一个最近条目的窗口，滚出窗口的记录可以继续留在本地归档。阅读器既能定期拉取，也能通过 WebSub 接收更新。

## 先试一个源

建议用 Python 3.11 或更高版本，运行环境为 macOS 或 Linux。基础抓取需要 PyYAML，Linux 上使用独立 Chrome 会话还需要 Playwright。订阅服务和 Hub 只用标准库。以下命令从项目根目录运行。

~~~sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python rss.py -c config.example.yaml --check
.venv/bin/python rss.py -c config.example.yaml news
RSS_OUTPUT_DIR="$PWD/.example-rss/output" PORT=18666 ./serve.sh
~~~

打开 [本机订阅目录](http://127.0.0.1:18666/)，将 [news.xml](http://127.0.0.1:18666/news.xml) 添加到阅读器。点标题可看 XML，按标题或文件名筛选后可以导出当前列表的 OPML。复制和导出的地址沿用打开目录时的主机与端口。在其他设备上使用时，请从那台设备能够访问的地址打开目录。

[示例配置](config.example.yaml) 只请求 IT之家公开列表的第一页，关闭浏览器、Hub 和桌面提醒相关流程。所有试用数据写到 `.example-rss/`，不覆盖现有配置。按 Ctrl-C 停止前台订阅服务。

## 日常命令

`main.sh` 默认使用项目根目录的 `config.yaml`。虚拟环境可以用 `export PYTHON="$PWD/.venv/bin/python"` 指定。下面的 `<id>` 代表配置里的源 ID。

| 命令 | 用途 |
| --- | --- |
| `./main.sh check [<id>]` | 离线检查配置和源的必填项，不打开网站、不创建数据目录 |
| `./main.sh list`、`python3 rss.py --list-types` | 分别列出已配置的源、已实现的类型 |
| `./main.sh schedule [<id>]` | 预览各源今天的抓取时刻和运行位置 |
| `./main.sh status` | 查看调度、常驻服务和订阅文件概况 |
| `./main.sh status --json [<id>]` | 只读本地文件，输出条数、GUID 异常、归档大小、待补写标记和 WebSub 状态 |
| `./main.sh [<id> ...]` | 增量刷新，省略 ID 时处理全部启用源 |
| `./main.sh force [<id> ...]` | 忽略抓取阶段的已知 ID，仍保留状态、全文和去重指纹 |
| `./main.sh ping [<id> ...]` | 通知已配置的 Hub 重新取现有 XML，不抓取网站 |
| `./main.sh archive` | 统计各源归档文件、大小、条数和时间范围，可能需要读取压缩包 |
| `./main.sh archive dump <id> --grep 关键词 --limit 20 --json` | 从归档末尾取最近 20 条匹配记录，按归档顺序输出 JSONL |
| `./main.sh clean` | 清理 WebBridge 登记在本项目会话里的标签页 |
| `./main.sh log 50` | 查看最近 50 行定时抓取日志 |

`python3 rss.py -c <路径>` 支持独立配置。直接调用 Python 会跳过 shell 的整轮互斥和按需启动 WebBridge 的授权。自定义目录按配置文件所在目录解析。需要机器可读的状态时使用 `python3 rss.py -c <路径> --status --json`。

## 配置和订阅服务

- 每个 `feeds` 条目至少填写 `id` 和 `type`。ID 同时用作状态和归档文件名，`hub` 留给本地 Hub。用 `file` 自定义订阅相对路径。ID 和路径要避开大小写、Unicode 组合形式相同的名称。
- `ithome`、`xiaomi_shop`、`latepost` 可直接访问。IT之家默认每 20 条合成一个合集，`options.digest_size: 0` 改为逐条输出。晚点的 `options.tls_verify: auto` 仅在缺本地签发证书且没有指定 CA 时允许降级重试，严格校验请用 `true` 或配置 `ca_file`。
- `zhihu`、`bilibili` 和 `bilibili_notify` 可使用 WebBridge 会话或通过 `bridge.chrome_profiles` 使用 Playwright 驱动的 Chrome，依赖相应站点的登录状态。`wechat_mp` 使用已有的本地数据库配置。离线检查不会验证登录、接口可用性或实际访问权限。
- `concurrency` 限制并行抓取组数。浏览器源按站点分组，同组串行。直连和本地源可以先执行。若 IT之家使用 `options.dedupe_feed` 依赖另一个同时刷新的源，生成合集前会等待对方完成。只刷新 IT之家时使用磁盘上已有的文件。
- `output.history` 默认 300，单源可覆盖。`exclude_keywords` 在全局和源级都可设置，每次重新筛选窗口内的内容。`output.dropped_log` 开启时会在日志目录写入最近一轮的过滤清单。
- `./serve.sh` 默认读取 `output/` 并监听 `127.0.0.1:8666`。可用 `RSS_OUTPUT_DIR`、`HOST` 和 `PORT` 覆盖。修改生成目录时要同步修改服务的读取目录，`output.base_url` 则填阅读器实际使用的订阅根地址。
- 两个服务都使用 `PYTHON` 指定的解释器，支持 `--bind`、`--port`，命令行参数优先。临时预览可用 `./serve.sh -d .example-rss/output -p 0`，从启动日志打开自动分配的端口。长期订阅请用固定端口，并与 `output.base_url` 保持一致。`./hub.sh --help` 可查看状态文件和租期配置。

订阅服务只开放普通的 `.xml`、`.rss` 和 `.atom` 文件，跳过隐藏路径和符号链接。阅读器可用 GET、HEAD、ETag、Last-Modified 和 gzip。服务没有登录验证，目录会列出输出目录中所有符合条件的文件，包括已停用源留下的文件。请只在可信网络中使用，把配置、日志、状态和私有归档放在输出目录之外。

## 突发更新与历史窗口

如果近期更新多于一次能抓取的页数，B 站和知乎的动态、通知会在已有历史边界时保存补查进度。后续增量刷新先检查首页，再用剩余页数补查。建议 `options.max_pages` 至少设为 2。只允许一页时没有额外的补查额度。首次抓取和 `force` 仍受页数限制，无法保证取回站点已经删除或不再返回的内容。

`status --json` 中的 `state.pending_scans` 是尚未接上历史的位置数，`held` 是暂缓发布的条目数，`unreported` 是上次提交 XML 失败后待重新发布的条目数。补查或补全文期间优先等下一轮增量刷新。多轮不前进时再检查日志、登录状态和页数限制。

- `history` 控制最近条目的保留范围。待补全文、待合并条目和合集成员可能额外占用状态空间。正文过滤也会减少最终 RSS 的条数。
- 晚点的全文抓取连续失败时，最多保留 `limit × max_pages` 条待补文章。超过容量会先发最旧文章的摘要。IT之家切换为逐条输出时隐藏旧合集，重新启用合集会复用保留的合集标识。
- 知乎回答优先使用动态列表中明确标注为完整、版本相符的普通回答正文。缺少正文时再请求详情页。如果浏览器打开详情页收到 403 或 429，该源本轮停止请求详情，未补全的条目留待后续刷新。
- 本地时间按抓取机器的时区解释。迁移没有时区标记的旧状态时，建议让新旧机器使用相同时区。

## WebSub

设置 `output.hub_url`，或在单个源上填写 `hub`。发布端需要能够访问 Hub，Hub 需要能够访问 `output.base_url` 指向的 XML 和阅读器回调。运行 `./hub.sh` 默认监听 `127.0.0.1:8667`，访问其根路径可检查订阅和剩余租期。可通过 `HUB_HOST`、`HUB_PORT` 和 `HUB_STATE` 覆盖。自定义目录时，让本地 Hub 状态指向抓取程序的 `<state_dir>/hub.json`，便于核对回执。

Hub 返回 204 表示接受通知。它在后台投递，每个回调单独记录已确认的内容摘要。同一源的重复通知会合并，投递失败时下一轮只补发缺少确认的回调。默认租期 7 天。有效期内以同一回调和密钥续订会保留回执，密钥变化或到期后重订会重新推送当前版本。本地订阅全部确认后，`status` 会显示「已确认」。远程 Hub 缺少本地状态时只能核对 HTTP 是否受理。

更新时先记录最新版本的通知意图。即使抓取失败，下轮也能用最后一次成功发布的 XML 重试。恢复投递不会再发一次桌面新增提醒。`output.refresh_nnw` 用于在后台等待确认并请求 NetNewsWire 刷新，需要已有的 Hammerspoon 环境。

## 文件与恢复

| 默认目录 | 内容 |
| --- | --- |
| `output/` | 供阅读器访问的订阅文件，内容不变时保留原修改时间 |
| `state/` | 每源的最近条目、全文、去重指纹，以及 Hub 订阅和确认摘要 |
| `state/.pending/` | 尚未归档的记录、待确认的 WebSub 通知 |
| `state/.locks/` | 每个源的提交锁及脚本的整轮刷新锁，文件存在不代表任务正在运行 |
| `archive/` | 按源追加的 JSONL，默认满 100 MiB 后压缩轮转，设 `archive_rotate_mb: 0` 可关闭轮转 |
| `logs/` | PM2 日志、可选的过滤清单和阅读器日志 |

每个源先写好临时 XML，再在同一源的锁内提交归档、状态和最终文件。各文件分别原子替换，进程中断时仍可能短暂不同步。归档目录暂不可用时先暂存待写内容，后续刷新会重试。重试只检查近期完全相同的归档记录，保留同一 ID 的不同版本。损坏的状态或重复 ID 会阻止覆盖，请先备份原文件并核对或从备份恢复。日常重抓使用 `force`，避免删除 `state/`。

RSS 输出的 GUID 为空或重复时，该源会保留上一次成功发布的文件。`./main.sh archive` 扫描全部归档，遇到无效记录或损坏的压缩段时仍会统计可读部分，向标准错误输出受影响的行数和文件数，并返回退出码 1。导出命令同样报告实际读取范围内的异常，带 `--json` 时标准输出仍可按 JSONL 解析。此时先备份相关分段，再核对归档。日常 `status` 只读取归档文件大小。

压缩轮转时，条目足够的分段会在归档目录生成 `.<id>.tail.json`，每个源仅保留一份，记录最近 64 个 ID。它用于排除肯定没出现过的 ID。遇到可能相同的版本仍会核对正文。索引丢失或失效会回到读取压缩包的流程，备份时以 `.jsonl`、`.jsonl.gz` 及未完成的 `.rotating` 为准。

B 站观看历史仅在配置启用且由定时刷新触发时备份，写入 `archive/bilibili-history/`，不进入订阅页。中途退出后下次备份会先完成上次未提交的文件。[播放器部署和更新](deploy/bili-player.md) 独立于 RSS 抓取。

## 自动调度和远端运行

启用 `adaptive_schedule` 后，每个源根据最近 42 天的活跃时段单独排程。近 14 天权重较高，工作日和周末分开加权。同一刻度一天只计一次，减少突发刷屏的影响。发布时间向后留出至少 5 分钟再对齐到下一刻度，例如 12:00 的定时稿会计入 12:06。小米和晚点的时间精度不足，按首次发现时段学习。偏移用于学习计划，手动刷新仍可立即抓取。

历史不足 7 天时每半小时检查一次。之后按预计等待时间和请求次数选择时刻，通常间隔 15 至 60 分钟，通知源最长 30 分钟。待重试任务可提前执行。调度记录保存在 `state/.schedule/`。

当前由 rmsh 抓取十个非微信源，Mac 抓微信并保留远端镜像，alsh 运行 FreshRSS 和独立告警。维护步骤见[远端抓取、归档和告警](deploy/remote-rss.md)。

## macOS 定时运行和更新

首次部署需要已安装 PM2、可被启动环境找到的 Python 和依赖。`./main.sh start` 会安装 launchd 配置并启动三个 PM2 任务，可能立即抓取。之后每小时第 07、22、37、52 分钟检查一次，唤醒后短时间内的重复调度会跳过。`./main.sh stop` 会停用调度和这些服务。

- 只更新抓取代码时，下轮任务会读取新代码。
- 已运行的常驻进程需要单独加载新代码。空闲时执行 `pm2 restart local-rss-http` 和 `pm2 restart local-rss-hub`。Hub 重启会中断正在处理的回调。
- 修改了 PM2 配置或 launchd 模板时，`./main.sh restart` 会重装调度并重新启动全部任务，可能立即抓取。

### 标签页清理

手动刷新默认优先，可以接管已经在执行的抓取。希望忙时跳过可用 `LOCAL_RSS_TAKEOVER=0 ./main.sh`。第一次中断会请求停止，等待当前调用返回并关闭本轮会话。强制终止可能留下标签页。`./main.sh clean` 只能清理 WebBridge 已登记的标签页，回读时仍有残留会返回 1。只读命令不会接管正在运行的刷新。

脚本的整轮刷新锁默认放在项目根目录的 `state/.locks/`，不随 `TMPDIR` 或自定义配置变化。项目目录只读，或多份项目使用同一组浏览器会话时，在手动和定时运行环境中把 `LOCAL_RSS_LOCK_DIR` 设为同一个可写的私有目录。首次升级若检测到旧锁仍被持有，本次会跳过。

## 验证和排查

~~~sh
python3 -m unittest discover -s tests -q
python3 tools/benchmark_rss.py --rounds 7
python3 rss.py --check
python3 rss.py --status --json
~~~

性能自测只用标准库和临时数据。它对比 200 篇合成文章的两种编码方式，再测文件比较、归档末尾查询和 WebSub 回执核对。加 `--json` 可保存机器可读的结果。用时取多轮中位数，另跑一轮测量 Python 分配的峰值内存，不含样本准备和整个进程的常驻内存。

测试使用临时目录、模拟响应和回环端口，无需登录个人账号或启动常驻服务。刷新退出码 0 表示成功，1 表示部分失败或没有待处理源，2 表示参数或配置错误，3 表示本轮全部依赖的浏览器服务不可用，130 表示主动中断。手动 `ping` 时，启用 Hub 的源缺少 RSS 文件或通知未被受理会返回 1。检查更新异常时先看 `status --json` 的 `errors`、`pending_archive` 和 `delivery`。RSS 修改时间只反映内容最后一次变化，最近的抓取时间见日志。
