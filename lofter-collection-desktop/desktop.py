"""LOFTER 合集 Windows 桌面入口。"""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import winreg
from pathlib import Path

from werkzeug.serving import make_server

from collection_app import create_app
from downloader.browser import BrowserManager

TITLE = "LOFTER 合集"
logger = logging.getLogger(__name__)


def _data_dir() -> Path:
    custom = os.getenv("LOFTER_DESKTOP_DATA_DIR")
    if custom:
        return Path(custom).resolve()
    return Path(os.environ["LOCALAPPDATA"]) / "LOFTER Collections"


def _downloads_dir() -> Path:
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            value = winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")[0]
            return Path(os.path.expandvars(value))
    except OSError:
        return Path.home() / "Downloads"


def _prepare_profile(path: Path) -> None:
    profile = path / "Default"
    profile.mkdir()
    preferences = {
        "download": {"default_directory": str(_downloads_dir()), "prompt_for_download": False},
        "browser": {"check_default_browser": False},
    }
    (profile / "Preferences").write_text(json.dumps(preferences), encoding="utf-8")


def _run_window(executable: Path, url: str, extra_args: tuple[str, ...]) -> int:
    with tempfile.TemporaryDirectory(prefix="lofter-window-", ignore_cleanup_errors=True) as path:
        profile = Path(path)
        _prepare_profile(profile)
        process = subprocess.Popen(
            [
                str(executable),
                f"--app={url}",
                f"--user-data-dir={profile}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-mode",
                "--disable-sync",
                "--disable-extensions",
                "--disable-background-networking",
                "--no-proxy-server",
                "--disable-search-engine-choice-screen",
                "--window-size=1050,850",
                *extra_args,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return process.wait()


def _window(executable: Path, url: str) -> None:
    result = _run_window(executable, url, ())
    if result & 0xFFFFFFFF == 0x80000003:
        logger.info("桌面窗口图形进程启动失败，切换为兼容模式")
        # This window only displays the app's local interface. The official
        # sign-in runs in a separate browser and never opens inside this window.
        result = _run_window(executable, url, ("--no-sandbox",))
    if result:
        raise RuntimeError(f"桌面窗口启动失败（退出代码 {result}）")


async def _chromium_path(browser: BrowserManager) -> str:
    return browser.chromium_executable()


def main() -> None:
    data = _data_dir()
    data.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=data / "app.log", encoding="utf-8", level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Keep the one-time bootstrap address out of the log.
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    if getattr(sys, "frozen", False):
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(Path(sys._MEIPASS) / "browsers")
    browser = BrowserManager(headless=True)
    app = None
    try:
        browser.start()
        key = secrets.token_urlsafe(32)
        app = create_app(browser, data / "session.json", key)
        browser_path = Path(browser.submit(_chromium_path(browser)))
        if "--verify-package" in sys.argv:
            from verify_package import verify_package

            verify_package(app, browser, browser_path, key)
            logger.info("Standalone package verification passed")
            return

        server = make_server("127.0.0.1", 0, app, threaded=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            _window(browser_path, f"http://127.0.0.1:{server.server_port}/start/{key}")
        finally:
            server.shutdown()
            server.server_close()
    finally:
        if app is not None:
            app.extensions["collection_cleanup"].cancel()
        browser.stop()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logger.exception("应用启动失败")
        if "--verify-package" not in sys.argv:
            ctypes.windll.user32.MessageBoxW(
                None, f"软件启动失败。日志位置：\n{_data_dir() / 'app.log'}", TITLE, 0x10
            )
        raise SystemExit(1)
