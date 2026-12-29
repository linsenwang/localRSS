"""config.yaml 的解析。"""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

import yaml

from .bridge import DEFAULT_BROWSER, DEFAULT_URL


@dataclass
class FeedConfig:
    id: str
    type: str
    title: str = ""
    description: str = ""
    site_url: str = ""
    file: str = ""
    enabled: bool = True
    history: int | None = None  # 覆盖 output.history；None 表示用全局默认
    hub_url: str = ""  # 覆盖 output.hub_url；空字符串表示用全局默认
    #: 覆盖 output.archive；None 表示用全局默认
    archive: bool | None = None
    options: dict = field(default_factory=dict)
    #: 该源额外的关键词过滤，叠加在顶层 exclude_keywords 之上（只对本源生效）
    exclude_keywords: list[str] = field(default_factory=list)

    mirror_ssh: str = ""

    @property
    def filename(self) -> str:
        return self.file or f"{self.id}.xml"


@dataclass
class Config:
    path: Path
    base_dir: Path
    bridge_url: str
    session: str
    group_title: str
    #: 浏览器没窗口（扩展掉线）时自动打开的应用名，空字符串 = 不自动开
    browser: str
    output_dir: Path
    state_dir: Path
    log_dir: Path
    #: 持续归档：滚出 history 窗口的条目追加到 archive_dir/<feed-id>.jsonl，一直留着
    archive_dir: Path
    archive: bool
    #: 单个归档文件超过这么多 MB 就压缩轮转；0 = 不轮转
    archive_rotate_mb: int
    history: int
    base_url: str
    hub_url: str
    close_session: bool
    exclude_keywords: list[str]
    #: 把每轮被过滤掉的条目写一份清单（logs/<feed-id>.dropped.log，覆盖写）
    dropped_log: bool
    #: 抓完有新内容时发一条 macOS 通知（terminal-notifier，退回 osascript）
    notify: bool
    #: 点通知时打开的应用（应用名或 .app 路径）；空字符串 = 点击不做事
    notify_app: str
    #: 同时抓几个源；1 = 串行。并发按站点分组，见 cli._group_key
    concurrency: int
    feeds: list[FeedConfig]
    refresh_nnw: bool = False
    adaptive_schedule: bool = False
    chrome_profiles: bool = False

    @cached_property
    def feed_paths(self) -> dict[str, Path]:
        return {f.id: self.output_dir / f.filename for f in self.feeds}

    @property
    def archive_rotate_bytes(self) -> int:
        return max(0, self.archive_rotate_mb) * 1024 * 1024

    def enabled_feeds(self, only: list[str] | None = None) -> list[FeedConfig]:
        feeds = [f for f in self.feeds if f.enabled]
        if not only:
            return feeds
        wanted = set(only)
        selected = [f for f in feeds if f.id in wanted]
        missing = wanted - {f.id for f in selected}
        if missing:
            raise ValueError(f"config 里没有这些源: {', '.join(sorted(missing))}")
        return selected


def _browser_name(value) -> str:
    """config 里的 bridge.browser 归一成应用名；None/false/空串都算「不自动开」。"""
    if value in (None, False):
        return ""
    return str(value).strip()


class _Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """普通 safe_load 会悄悄接受重复字段，只留下最后一个值。"""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key, _ in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.tag == "tag:yaml.org,2002:merge":
                continue
            name = (key.tag, key.value)
            if name in seen:
                raise ValueError(f"第 {key.start_mark.line + 1} 行有重复字段 {key.value!r}")
            seen.add(name)
        return super().construct_mapping(node, deep=deep)


def _mapping(value, name: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{name} 必须是映射")
    return value


def _list(value, name: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{name} 必须是列表")
    return value


def _boolean(value, name: str) -> bool:
    # 避免 bool("false") 反过来启用通知、归档或某个源。
    switch = str(value).strip().lower()
    if switch in {"true", "yes", "on", "1"}:
        return True
    if switch in {"false", "no", "off", "0"}:
        return False
    raise ValueError(f"{name} 必须是 true 或 false")


def _number(value, name: str, minimum: int = 1) -> int:
    if isinstance(value, (int, str)) and not isinstance(value, bool):
        try:
            number = int(value)
        except ValueError:
            pass
        else:
            if number >= minimum:
                return number
    raise ValueError(f"{name} 必须是不小于 {minimum} 的整数")


def _relative_name(value, name: str, *, allow_dirs: bool = False) -> str:
    # id 同时用作 JSON、归档和过滤清单的文件名；file 可以带相对目录。
    if (not isinstance(value, str) or not value.strip() or value != value.strip()
            or "\\" in value or (not allow_dirs and "/" in value)
            or any(part in {"", ".", ".."} for part in value.split("/"))
            or any(ord(ch) < 32 for ch in value)):
        raise ValueError(f"{name} 必须是有效的相对{'路径' if allow_dirs else '文件名'}")
    return value


def _unique(value: str, used: set[str], name: str) -> None:
    # 常见 macOS 文件系统忽略大小写与 Unicode 组合形式。
    key = unicodedata.normalize("NFC", value).casefold()
    if key in used:
        raise ValueError(f"{name} 与已有名称重复或冲突: {value}")
    used.add(key)


def _keywords(value, name: str) -> list[str]:
    return [str(k) for k in _list(value, name) if k is not None and str(k).strip()]


_SWITCHES = {
    "bilibili": ("backup_history", "lightweight", "filter_self_repost", "filter_image_only",
                 "fulltext", "show_avatar"),
    "bilibili_notify": ("lightweight", "prefetch"),
    "zhihu": ("lightweight", "prefetch", "fulltext", "batch_answers", "dedupe_by_content"),
    "latepost": ("fulltext",),
    "xiaomi_shop": ("crowdfunding",),
}


def _options(value, name: str, provider: str) -> dict:
    # 仅转换已知的开关，保留自定义源的原始选项。复制后再改，避免影响 YAML 锚点。
    options = dict(_mapping(value, name))
    for key in _SWITCHES.get(provider, ()):
        if options.get(key) is not None:
            options[key] = _boolean(options[key], f"{name}.{key}")
    return options


def _validate_locations(cfg: Config) -> None:
    """同一目录可以复用，但文件之间不可互相覆盖，子目录不可指向输出目录外。"""
    output = cfg.output_dir.resolve()
    state = cfg.state_dir.resolve()
    archive = cfg.archive_dir.resolve()
    logs = cfg.log_dir.resolve()
    # run.sh 的整轮锁跟项目走，即使 -c 选择了不同目录的配置也不能覆盖它。
    lock_dir = Path(os.environ.get("LOCAL_RSS_LOCK_DIR") or
                    Path(__file__).resolve().parents[1] / "state/.locks").resolve()
    files: set[str] = set()
    directories = {output, state, archive, logs, lock_dir, state / ".locks", state / ".pending",
                   state / ".schedule"}
    for fixed in (cfg.path, state / "hub.json", lock_dir / "refresh.lock", lock_dir / "refresh.lock.gate"):
        _unique(str(fixed), files, "配置文件、Hub 状态或刷新锁")
    for f in cfg.feeds:
        target = (output / f.filename).resolve()
        if not target.is_relative_to(output):
            raise ValueError(f"[{f.id}] file 超出输出目录")
        directories.update(target.parents)
        for path in (target, state / f"{f.id}.json", state / ".locks" / f"{f.id}.json",
                     state / ".schedule" / f"{f.id}.json",
                     state / ".pending" / f"{f.id}.websub",
                     state / ".pending" / f"{f.id}.archive.json",
                     archive / f"{f.id}.jsonl", archive / f"{f.id}.jsonl.rotating",
                     archive / f".{f.id}.archive.lock", archive / f".{f.id}.tail.json",
                     logs / f"{f.id}.dropped.log"):
            _unique(str(path), files, f"[{f.id}] 文件路径")
    for directory in directories:
        if unicodedata.normalize("NFC", str(directory)).casefold() in files:
            raise ValueError(f"文件与目录路径冲突: {directory}")


def load_config(path: str | Path) -> Config:
    path = Path(path).resolve()
    try:
        raw = _mapping(yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader), "配置根节点")
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"找不到配置文件: {path}") from exc
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f"第 {mark.line + 1} 行，第 {mark.column + 1} 列" if mark else ""
        raise ValueError(f"YAML 格式错误（{path} {where}）") from exc

    base_dir = path.parent
    bridge_cfg = _mapping(raw.get("bridge"), "bridge")
    output_cfg = _mapping(raw.get("output"), "output")

    def resolve(key: str, default: str) -> Path:
        value = output_cfg.get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"output.{key} 必须是目录路径")
        return base_dir / (value or default)

    feeds: list[FeedConfig] = []
    ids = {"hub"}  # state/hub.json 属于本地 WebSub Hub。
    for i, entry in enumerate(_list(raw.get("feeds"), "feeds")):
        name = f"feeds[{i}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{name} 必须是映射")
        feed_id = entry.get("id")
        if type(feed_id) is int:
            feed_id = str(feed_id)
        feed_id = _relative_name(feed_id, f"{name}.id")
        _unique(feed_id, ids, f"{name}.id")
        name += f" ({feed_id})"
        type_name = entry.get("type")
        if not isinstance(type_name, str) or not type_name.strip():
            raise ValueError(f"{name} 缺少 type")
        filename = entry.get("file")
        if filename not in (None, ""):
            _relative_name(filename, f"{name}.file", allow_dirs=True)
        history = entry.get("history")
        archive = entry.get("archive")
        mirror = entry.get("mirror_ssh", "")
        if not isinstance(mirror, str) or (mirror and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", mirror)):
            raise ValueError(f"{name}.mirror_ssh 必须是 SSH 主机别名")
        feeds.append(
            FeedConfig(
                id=feed_id,
                mirror_ssh=mirror,
                type=type_name.strip(),
                title=str(entry.get("title") or feed_id),
                description=str(entry.get("description") or ""),
                site_url=str(entry.get("site_url") or ""),
                file=filename or "",
                enabled=_boolean(entry.get("enabled", True), f"{name}.enabled"),
                history=_number(history, f"{name}.history") if history is not None else None,
                hub_url=str(entry.get("hub") or "").rstrip("/"),
                archive=_boolean(archive, f"{name}.archive") if archive is not None else None,
                options=_options(entry.get("options"), f"{name}.options", type_name.strip()),
                exclude_keywords=_keywords(entry.get("exclude_keywords"), f"{name}.exclude_keywords"),
            )
        )

    cfg = Config(
        path=path,
        base_dir=base_dir,
        bridge_url=str(bridge_cfg.get("url") or DEFAULT_URL),
        session=str(bridge_cfg.get("session") or "local-rss"),
        group_title=str(bridge_cfg.get("group_title") or "本地 RSS"),
        browser=_browser_name(bridge_cfg.get("browser", DEFAULT_BROWSER)),
        output_dir=resolve("dir", "output"),
        state_dir=resolve("state_dir", "state"),
        log_dir=resolve("log_dir", "logs"),
        archive_dir=resolve("archive_dir", "archive"),
        archive=_boolean(output_cfg.get("archive", True), "output.archive"),
        archive_rotate_mb=_number(output_cfg.get("archive_rotate_mb", 100), "output.archive_rotate_mb", 0),
        history=_number(output_cfg.get("history", 300), "output.history"),
        base_url=str(output_cfg.get("base_url") or "").rstrip("/"),
        hub_url=str(output_cfg.get("hub_url") or "").rstrip("/"),
        close_session=_boolean(bridge_cfg.get("close_session", True), "bridge.close_session"),
        dropped_log=_boolean(output_cfg.get("dropped_log", False), "output.dropped_log"),
        notify=_boolean(output_cfg.get("notify", True), "output.notify"),
        notify_app=str(output_cfg.get("notify_app") or "").strip(),
        refresh_nnw=_boolean(output_cfg.get("refresh_nnw", False), "output.refresh_nnw"),
        concurrency=_number(raw.get("concurrency", 1), "concurrency"),
        exclude_keywords=_keywords(raw.get("exclude_keywords"), "exclude_keywords"),
        chrome_profiles=_boolean(bridge_cfg.get("chrome_profiles", False), "bridge.chrome_profiles"),
        adaptive_schedule=_boolean(raw.get("adaptive_schedule", False), "adaptive_schedule"),
        feeds=feeds,
    )
    try:
        _validate_locations(cfg)
    except RuntimeError as exc:
        raise ValueError("配置路径存在循环链接") from exc
    return cfg
