"""离线验收测试。由打包流程通过 --verify-package 调用。"""

from __future__ import annotations

import asyncio
import io
import threading
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from werkzeug.serving import make_server

import collection_app
from PIL import Image

_CHAPTERS = [
    {"title": "第二章", "url": "https://example.lofter.com/post/second", "published_at": "1769904000000"},
    {"title": "第一章", "url": "https://example.lofter.com/post/first", "published_at": "1769817600000"},
]


async def _list(_pipeline, author_id, context):
    assert author_id == "example"
    return _CHAPTERS, "示例作者"


async def _post(_pipeline, url, context):
    chapter = next(item for item in _CHAPTERS if item["url"] == url)
    return [{
        **chapter,
        "content_html": '<p>示例正文</p><img src="https://img.lf127.net/sample.png">',
    }]


async def _image(_client, _url):
    buffer = io.BytesIO()
    Image.new("RGB", (2, 2)).save(buffer, format="PNG")
    return buffer.getvalue()


async def _signed_in(_context):
    return True


async def _login(_service, visitor):
    visitor.storage = {"cookies": [], "origins": []}
    return {"status": "waiting"}, 200


async def _exercise(browser, app_url: str):
    # Confirm the bundled browser can also open a headed login window.
    headed, _, login_page = await browser.launch_headed()
    try:
        await login_page.goto("about:blank")
        assert login_page.url == "about:blank"
    finally:
        await headed.close()

    context = await browser.new_context()
    try:
        page = await context.new_page()
        await page.goto(app_url)
        await page.get_by_label("作者 ID").fill("https://example.lofter.com/")
        await page.get_by_role("button", name="加载文章").click()
        await page.get_by_role("heading", name="示例作者").wait_for(timeout=18000)
        await page.get_by_label("搜索标题").fill("第一")
        await page.get_by_role("button", name="全选筛选结果").click()
        await page.get_by_label("搜索标题").fill("")
        await page.get_by_role("checkbox", name="第二章", exact=False).check()
        await page.get_by_role("button", name="下载 EPUB 合集").click()
        link = page.get_by_role("link", name="保存 EPUB")
        await link.wait_for(timeout=18000)
        async with page.expect_download(timeout=15000) as event:
            await link.click()
        download = await event.value
        assert download.suggested_filename == "示例作者 - 文章合集.epub"
        with ZipFile(await download.path()) as book:
            assert book.read("mimetype") == b"application/epub+zip"
            toc = book.read("EPUB/nav.xhtml").decode()
            assert toc.index("第一章") < toc.index("第二章")
            assert book.read("EPUB/images/image-1.png").startswith(b"\x89PNG")
    finally:
        await context.close()
    await asyncio.sleep(0)


def verify_package(app, browser, executable: Path, key: str) -> None:
    assert executable.is_file(), "Bundled Chromium executable is missing"
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert app.test_client().get("/", base_url="http://127.0.0.1").status_code == 403
        with (
            patch.object(collection_app, "verify_session", _signed_in),
            patch.object(collection_app.CollectionService, "login_start", _login),
            patch.object(collection_app.DownloadPipeline, "collect_blog_items", _list),
            patch.object(collection_app.DownloadPipeline, "run_post", _post),
            patch("downloader.collection._fetch_image", _image),
        ):
            browser.submit(
                _exercise(browser, f"http://127.0.0.1:{server.server_port}/start/{key}"),
                timeout=90,
            )
    finally:
        server.shutdown()
        server.server_close()
