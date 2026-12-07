"""独立的 LOFTER 作者合集网页服务。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from flask import Flask, abort, jsonify, redirect, request, send_file

from config import REQUEST_INTERVAL
from downloader.auth import LOGIN_TIMEOUT, URL_HOME, URL_LOGIN, verify_session
from downloader.browser import BrowserManager
from downloader.collection import CollectionBook, is_lofter_url, safe_collection_filename
from downloader.exceptions import LoginRequiredError, NetworkError
from downloader.pipeline import DownloadPipeline

COOKIE = "lofter_collection"
SESSION_TTL = 2 * 60 * 60
MAX_VISITORS = 100
MAX_ACTIVE_JOBS = 3
LOCAL_ZONE = timezone(timedelta(hours=8))
AUTHOR_ID = re.compile(r"[0-9]{1,24}|[a-zA-Z][a-zA-Z0-9-]{0,62}")
WEB_DIR = Path(__file__).parent / "web" / "collection"
logger = logging.getLogger(__name__)


@dataclass
class Job:
    id: str = field(default_factory=lambda: secrets.token_urlsafe(18))
    status: str = "running"
    current: int = 0
    total: int = 0
    message: str = ""
    error: str = ""
    result: dict = field(default_factory=dict)
    file: Path | None = None
    filename: str = ""

    def public(self) -> dict:
        return {
            "id": self.id, "status": self.status, "current": self.current,
            "total": self.total, "message": self.message, "error": self.error,
            "result": self.result,
        }


@dataclass
class Visitor:
    touched: float = field(default_factory=time.monotonic)
    storage: dict | None = None
    login_browser: object | None = None
    login_context: object | None = None
    login_page: object | None = None
    login_started: float = 0
    login_busy: bool = False
    job: Job | None = None
    items: list[dict] = field(default_factory=list)
    author: str = ""
    list_id: str = ""


def _published_at(item: dict) -> int | None:
    try:
        value = int(item["published_at"])
        return value if 0 < value < 10**14 else None
    except (KeyError, TypeError, ValueError):
        return None


def _display_date(item: dict) -> str:
    stamp = _published_at(item)
    if stamp is None:
        return ""
    return datetime.fromtimestamp(stamp / 1000, LOCAL_ZONE).strftime("%Y-%m-%d")


def _error(message: str, status: int, *, code: str = "") -> tuple:
    return {"error": message, "code": code}, status


def _author_id(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if AUTHOR_ID.fullmatch(text):
        return text
    try:
        url = urlsplit(text if "://" in text else f"https://{text}")
        if url.scheme not in ("http", "https") or url.username or url.password or url.port:
            return ""
        hostname = url.hostname or ""
        if hostname == "www.lofter.com" and url.path.startswith("/blog/"):
            name = url.path.removeprefix("/blog/").strip("/")
        elif hostname.endswith(".lofter.com") and hostname != "www.lofter.com" and url.path in ("", "/"):
            name = hostname.removesuffix(".lofter.com")
        else:
            return ""
        return name if AUTHOR_ID.fullmatch(name) else ""
    except ValueError:
        return ""


async def _restrict_browser(route) -> None:
    url = route.request.url
    if is_lofter_url(url, images=True):
        await route.continue_()
    else:
        await route.abort()


class CollectionService:
    """访客和任务状态只在 Playwright 的后台事件循环读写。"""

    def __init__(self, browser: BrowserManager, directory: Path, session_file: Path) -> None:
        self.browser = browser
        self.directory = directory
        self.session_file = session_file
        self.visitors: dict[str, Visitor] = {}
        self.active_jobs = 0

    async def expire_visitors(self) -> None:
        while True:
            await asyncio.sleep(30)
            now = time.monotonic()
            for key, visitor in list(self.visitors.items()):
                if visitor.login_busy or (visitor.job and visitor.job.status == "running"):
                    continue
                if now - visitor.touched >= SESSION_TTL:
                    self.visitors.pop(key)
                    self._discard_job(visitor)
                    await self._close_login(visitor)
                elif visitor.login_context and now - visitor.login_started >= LOGIN_TIMEOUT:
                    await self._close_login(visitor)

    async def visit(self, key: str | None, *, create: bool = False) -> str | None:
        visitor = self.visitors.get(key or "")
        if visitor is not None:
            visitor.touched = time.monotonic()
            return key
        if create and len(self.visitors) < MAX_VISITORS:
            key = secrets.token_urlsafe(32)
            try:
                storage = json.loads(self.session_file.read_text(encoding="utf-8"))
                if not isinstance(storage, dict) or not isinstance(storage.get("cookies"), list):
                    storage = None
            except (OSError, ValueError):
                storage = None
            self.visitors[key] = Visitor(storage=storage)
            return key
        return None

    async def _context(self, storage: dict | None = None):
        context = await self.browser.new_context(storage_state=storage, service_workers="block")
        try:
            await context.route("**/*", _restrict_browser)
            return context
        except BaseException:
            await context.close()
            raise

    async def _close_login(self, visitor: Visitor) -> None:
        browser = visitor.login_browser
        visitor.login_browser = visitor.login_context = visitor.login_page = None
        visitor.login_started = 0
        if browser:
            try:
                await browser.close()
            except Exception:
                logger.debug("关闭登录窗口失败", exc_info=True)

    async def login_start(self, visitor: Visitor) -> tuple:
        if visitor.login_busy or (visitor.job and visitor.job.status == "running"):
            return _error("请等当前操作完成", 409)
        visitor.login_busy = True
        try:
            await self._close_login(visitor)
            visitor.storage = None
            browser, context, page = await self.browser.launch_headed()
            visitor.login_browser, visitor.login_context, visitor.login_page = browser, context, page
            await page.goto(URL_LOGIN, wait_until="domcontentloaded", timeout=25000)
            visitor.login_started = time.monotonic()
            return {"status": "waiting"}, 200
        except Exception as exc:
            logger.warning("打开 LOFTER 登录窗口失败（%s）", type(exc).__name__)
            await self._close_login(visitor)
            return _error("打不开 LOFTER 登录窗口，请检查网络后重试", 502)
        finally:
            visitor.login_busy = False

    async def login_status(self, visitor: Visitor) -> tuple:
        if visitor.login_busy:
            return {"status": "waiting"}, 200
        if visitor.storage is not None:
            return {"status": "signed_in"}, 200
        page = visitor.login_page
        if page is None or page.is_closed() or time.monotonic() - visitor.login_started >= LOGIN_TIMEOUT:
            await self._close_login(visitor)
            return {"status": "expired"}, 200
        url = urlsplit(page.url)
        if not is_lofter_url(page.url) or url.path.startswith(("/front/login", "/front/register")):
            return {"status": "waiting"}, 200
        visitor.login_busy = True
        try:
            if not await verify_session(visitor.login_context):
                return {"status": "waiting"}, 200
            storage = await visitor.login_context.storage_state()
            temp = self.session_file.with_name(f"{secrets.token_hex(8)}.tmp")
            try:
                temp.write_text(json.dumps(storage), encoding="utf-8")
                temp.replace(self.session_file)
            except OSError:
                logger.warning("无法记住登录状态，本次仍可继续使用", exc_info=True)
            visitor.storage = storage
            await self._close_login(visitor)
            return {"status": "signed_in"}, 200
        finally:
            visitor.login_busy = False

    async def list_articles(self, visitor: Visitor, data: dict) -> tuple:
        author_id = _author_id(data.get("author_id"))
        if not author_id:
            return _error("请输入有效的 LOFTER 作者 ID 或主页链接", 400)
        return self._start_job(visitor, self._list_articles, author_id)

    async def export(self, visitor: Visitor, data: dict) -> tuple:
        ids = data.get("ids")
        if data.get("list_id") != visitor.list_id or not visitor.list_id:
            return _error("文章清单已更新，请重新加载", 409)
        if not isinstance(ids, list) or not ids or any(
            type(index) is not int or not 0 <= index < len(visitor.items) for index in ids
        ):
            return _error("请至少勾选一篇文章", 400)
        chosen = [visitor.items[index] for index in sorted(set(ids), reverse=True)]
        chosen.sort(key=lambda item: (_published_at(item) is None, _published_at(item) or 0))
        return self._start_job(visitor, self._export, chosen)

    def _discard_job(self, visitor: Visitor) -> None:
        if visitor.job and visitor.job.file:
            try:
                visitor.job.file.unlink(missing_ok=True)
            except OSError:
                logger.debug("暂时无法删除合集临时文件", exc_info=True)
        visitor.job = None

    def _start_job(self, visitor: Visitor, work, argument) -> tuple:
        if visitor.storage is None:
            return _error("请先登录 LOFTER", 401, code="login_required")
        if visitor.job and visitor.job.status == "running":
            return _error("请等当前任务完成", 409)
        if self.active_jobs >= MAX_ACTIVE_JOBS:
            return _error("当前下载人数较多，请稍后重试", 503)
        self._discard_job(visitor)
        visitor.job = job = Job()
        self.active_jobs += 1
        asyncio.create_task(self._run_job(visitor, job, work, argument))
        return {"job_id": job.id}, 202

    async def _run_job(self, visitor: Visitor, job: Job, work, argument) -> None:
        context = None
        try:
            job.message = "正在连接 LOFTER"
            context = await self._context(visitor.storage)
            if not await verify_session(context):
                raise LoginRequiredError("登录已失效")
            await work(visitor, job, context, argument)
            job.status = "completed"
        except LoginRequiredError:
            visitor.storage = None
            job.status = "login_required"
            job.error = "登录已失效，请重新登录"
        except (asyncio.TimeoutError, NetworkError):
            job.status = "failed"
            job.error = "LOFTER 响应超时，请稍后重试"
        except NoArticlesError as exc:
            job.status = "failed"
            job.error = str(exc)
        except Exception:
            logger.exception("合集任务失败")
            job.status = "failed"
            job.error = "处理失败，请稍后重试"
        finally:
            self.active_jobs -= 1
            visitor.touched = time.monotonic()
            if context:
                await context.close()

    async def _list_articles(self, visitor: Visitor, job: Job, context, author_id: str) -> None:
        job.message = "正在加载作者文章"
        pipeline = DownloadPipeline(self.browser)
        items, author = await asyncio.wait_for(
            pipeline.collect_blog_items(author_id, context=context), timeout=20 * 60
        )
        # 只使用本次清单中 LOFTER 提供的文章地址。
        items = [
            item for item in items
            if is_lofter_url(item["url"]) and urlsplit(item["url"]).path.startswith("/post/")
        ]
        visitor.items, visitor.author = items, author
        visitor.list_id = secrets.token_urlsafe(18)
        job.result = {
            "list_id": visitor.list_id, "author": author,
            "items": [
                {"id": index, "title": item.get("title") or f"无标题文章 {index + 1}",
                 "date": _display_date(item), "published_at": _published_at(item)}
                for index, item in enumerate(items)
            ],
        }

    async def _export(self, visitor: Visitor, job: Job, context, items: list[dict]) -> None:
        job.total = len(items)
        pipeline = DownloadPipeline(self.browser)
        book = CollectionBook(visitor.author)
        failed = []
        async with httpx.AsyncClient(
            timeout=15, headers={"Referer": URL_HOME}, trust_env=False
        ) as client:
            for index, item in enumerate(items):
                title = item.get("title") or item["url"]
                job.message = title
                try:
                    posts = await asyncio.wait_for(
                        pipeline.run_post(item["url"], context=context), timeout=100
                    )
                    if not posts:
                        if not await verify_session(context):
                            raise LoginRequiredError("登录已失效")
                        raise NoArticlesError("文章不可访问")
                    post = dict(posts[0], url=item["url"])
                    if not post.get("publish_date"):
                        post["publish_date"] = _display_date(item)
                    await asyncio.wait_for(book.add_post(client, post), timeout=120)
                except LoginRequiredError:
                    raise
                except Exception:
                    logger.warning("跳过无法导出的合集文章", exc_info=True)
                    failed.append(title)
                job.current = index + 1
                if job.current < job.total:
                    await asyncio.sleep(REQUEST_INTERVAL)
        job.result = {
            "succeeded": len(book.chapters), "failed": failed,
            "image_failures": book.image_failures,
        }
        if not book.chapters:
            raise NoArticlesError("所选文章均未能下载")
        job.message = "正在生成 EPUB"
        path = self.directory / f"{job.id}.epub"
        job.file = path
        job.filename = safe_collection_filename(book.title)
        await asyncio.to_thread(book.write, path)

    async def job_status(self, visitor: Visitor, data: dict) -> tuple:
        job = visitor.job
        if job is None or job.id != data["job_id"]:
            return _error("任务已失效，请重试", 404)
        return job.public(), 200

    async def epub_file(self, visitor: Visitor, data: dict) -> tuple:
        job = visitor.job
        if job is None or job.id != data["job_id"] or job.status != "completed" or not job.file:
            return _error("合集文件不可用，请重新生成", 404)
        try:
            return (job.file.open("rb"), job.filename), 200
        except OSError:
            return _error("合集文件已过期，请重新生成", 404)


class NoArticlesError(Exception):
    pass


def create_app(browser: BrowserManager, session_file: Path, start_key: str) -> Flask:
    app = Flask(__name__, static_folder=str(WEB_DIR), static_url_path="/assets")
    app.config.update(
        MAX_CONTENT_LENGTH=256 * 1024,
        TRUSTED_HOSTS=["127.0.0.1"],
    )
    workspace = tempfile.TemporaryDirectory(prefix="lofter-collections-")
    app.extensions["collection_workspace"] = workspace
    service = CollectionService(browser, Path(workspace.name), session_file)
    app.extensions["collection_cleanup"] = browser.submit_async(service.expire_visitors())

    @app.after_request
    def set_headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' blob:; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        return response

    async def run_for_visitor(action, key: str | None, args: tuple):
        if await service.visit(key) is None:
            return _error("网页会话已失效，请刷新页面", 401, code="session_expired")
        return await action(service.visitors[key], *args)

    def call(action, *args, timeout: int = 10):
        result, status = browser.submit(
            run_for_visitor(action, request.cookies.get(COOKIE), args), timeout=timeout
        )
        if isinstance(result, tuple):
            file, filename = result
            return send_file(
                file, mimetype="application/epub+zip",
                as_attachment=True, download_name=filename, conditional=False,
            )
        return jsonify(result), status

    def json_data() -> dict:
        payload = request.get_json()
        return payload if isinstance(payload, dict) else {}

    @app.get("/start/<key>")
    def start(key: str):
        if not secrets.compare_digest(key.encode(), start_key.encode()):
            abort(404)
        key = browser.submit(service.visit(request.cookies.get(COOKIE), create=True))
        if not key:
            return "目前访客较多，请稍后刷新页面", 503
        response = redirect("/")
        response.set_cookie(
            COOKIE, key, httponly=True, samesite="Strict",
        )
        return response

    @app.get("/")
    def index():
        if not browser.submit(service.visit(request.cookies.get(COOKIE))):
            abort(403)
        return send_file(WEB_DIR / "index.html")

    @app.post("/api/login")
    def login_start():
        json_data()
        return call(service.login_start, timeout=60)

    @app.get("/api/login")
    def login_status():
        return call(service.login_status, timeout=20)

    @app.post("/api/articles")
    def articles():
        return call(service.list_articles, json_data())

    @app.post("/api/epub")
    def export():
        return call(service.export, json_data())

    @app.get("/api/jobs/<job_id>")
    def job_status(job_id: str):
        return call(service.job_status, {"job_id": job_id})

    @app.get("/api/jobs/<job_id>/epub")
    def epub_file(job_id: str):
        return call(service.epub_file, {"job_id": job_id})

    return app
