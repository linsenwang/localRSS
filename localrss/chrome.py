"""Linux 抓取专用 Chrome。每个站点独立用户目录，无需开放远程调试端口。"""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .bridge import Bridge, BridgeError, StopRequested


class ChromeBridge(Bridge):
    def __init__(self, folder: Path, site: str, stop):
        super().__init__(session=site, stop=stop)
        if site not in {"www.bilibili.com", "www.zhihu.com"}:
            raise BridgeError(f"Chrome 未配置此站点：{site}")
        self.folder = folder / site
        # 抓取和主线程收尾都要回到创建 Playwright 的同一线程。
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="chrome")
        self.driver = self.context = self.page = None

    def _open(self):
        from playwright.sync_api import sync_playwright
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.driver:
            self.driver = sync_playwright().start()
        self.context = self.driver.chromium.launch_persistent_context(
            str(self.folder), channel="chrome", executable_path=os.environ.get("LOCAL_RSS_CHROME"),
            chromium_sandbox=True, headless=True,
            locale="zh-CN", timeout=30000)
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()

    def _execute(self, action, args):
        if action == "list_tabs":
            return {"tabs": [{"url": self.page.url}] if self.page else []}
        if action == "find_tab":
            if self.page and self.page.url == args["url"]:
                return {"url": self.page.url}
            return None
        if action == "navigate":
            if not self.context:
                self._open()
            self.page.goto(args["url"], wait_until="domcontentloaded", timeout=30000)
            return {"url": self.page.url}
        if action == "evaluate" and self.page:
            return {"value": self.page.evaluate(args["code"])}
        raise BridgeError(f"Chrome 无法执行 {action}")

    def try_call(self, action, args=None, *, timeout=None):
        self._check_stop()
        try:
            return self.worker.submit(self._execute, action, args or {}).result()
        except (StopRequested, BridgeError):
            raise
        except Exception as exc:
            raise BridgeError(f"Chrome {action} 失败：{str(exc).splitlines()[0]}") from exc

    def _close(self):
        try:
            if self.context:
                self.context.close()
        finally:
            if self.driver:
                self.driver.stop()

    def close_session(self, verify_attempts=3, delay_s=2.0):
        try:
            self.worker.submit(self._close).result()
            return int(self.page is not None), []
        except Exception as exc:
            return 0, [{"title": f"Chrome 关闭失败 {type(exc).__name__}"}]
        finally:
            self.worker.shutdown()
