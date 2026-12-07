"""将选中的 LOFTER 文章合成一本可离线阅读的 EPUB。"""

from __future__ import annotations

import asyncio
import io
import logging
import re
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

import httpx
from bs4 import BeautifulSoup
from ebooklib import epub
from PIL import Image

logger = logging.getLogger(__name__)

_IMAGE_LIMIT = 12 * 1024 * 1024
_BOOK_LIMIT = 150 * 1024 * 1024
_ALLOWED_TAGS = frozenset(
    "a b blockquote br code dd div dl dt em figcaption figure h1 h2 h3 h4 "
    "h5 h6 hr i img li ol p pre s span strong sub sup table tbody td th "
    "thead tr u ul".split()
)


def safe_collection_filename(title: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title)[:100].strip(". ")
    return (name or "LOFTER 文章合集") + ".epub"


def is_lofter_url(url: str, *, images: bool = False) -> bool:
    """只接受 LOFTER 与其图片 CDN 上的 HTTPS URL。"""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        suffixes = (".lofter.com", ".lf127.net", ".126.net") if images else (".lofter.com",)
        return (
            parsed.scheme == "https"
            and parsed.username is None
            and parsed.port in (443, None)
            and host.endswith(suffixes)
        )
    except ValueError:
        return False


async def _fetch_image(client: httpx.AsyncClient, url: str) -> bytes | None:
    try:
        for _ in range(4):
            if not is_lofter_url(url, images=True):
                return None
            async with client.stream("GET", url) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["location"])
                    continue
                response.raise_for_status()
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > _IMAGE_LIMIT:
                        return None
                return bytes(data)
    except (httpx.HTTPError, KeyError, ValueError):
        logger.debug("合集图片获取失败", exc_info=True)
    return None


def _epub_image(data: bytes) -> tuple[bytes, str, str]:
    with Image.open(io.BytesIO(data)) as image:
        if image.width * image.height > 25_000_000:
            raise ValueError("图片尺寸超限")
        if image.format in {"PNG", "JPEG", "GIF"}:
            image.verify()
            extension, media = {
                "PNG": (".png", "image/png"),
                "JPEG": (".jpg", "image/jpeg"),
                "GIF": (".gif", "image/gif"),
            }[image.format]
            return data, extension, media
        buffer = io.BytesIO()
        image.convert("RGBA").save(buffer, format="PNG")
        return buffer.getvalue(), ".png", "image/png"


class CollectionBook:
    def __init__(self, author: str) -> None:
        self.book = epub.EpubBook()
        self.title = f"{author} - 文章合集"
        self.book.set_identifier(f"urn:uuid:{uuid4()}")
        self.book.set_title(self.title)
        self.book.set_language("zh-CN")
        self.book.add_author(author)
        self.chapters: list[epub.EpubHtml] = []
        self.images: dict[str, str | None] = {}
        self.image_failures = 0
        self.size = 0

    async def add_post(self, client: httpx.AsyncClient, post: dict) -> None:
        title = post.get("title") or "无标题"
        soup = BeautifulSoup(post.get("content_html") or "", "lxml")
        body = soup.body
        if body is None:
            body = soup.new_tag("body")
            plain_text = post.get("content_markdown", "")
            for line in plain_text.splitlines():
                if line.strip():
                    paragraph = soup.new_tag("p", string=line)
                    body.append(paragraph)
        for tag in body.find_all(["script", "style", "iframe", "object", "svg", "form"]):
            tag.decompose()
        content_size = len(body.encode())
        if self.size + content_size > _BOOK_LIMIT:
            raise ValueError("合集超过导出大小上限")
        self.size += content_size

        for tag in body.find_all(True):
            attrs = tag.attrs
            tag.attrs = {}
            if tag.name not in _ALLOWED_TAGS:
                tag.unwrap()
            elif tag.name == "img":
                source = attrs.get("src") or attrs.get("data-src") or ""
                url = urljoin(post["url"], source) if source else ""
                path = await self._image_path(client, url)
                if path:
                    tag["src"] = path
                    tag["alt"] = attrs.get("alt") or ""
                else:
                    self.image_failures += 1
                    tag.replace_with("[图片未能嵌入]")
            elif tag.name == "a":
                href = urljoin(post["url"], attrs.get("href") or "")
                if href.startswith(("https://", "http://")):
                    tag["href"] = href

        if not body.get_text(strip=True) and not body.find("img"):
            self.size -= content_size
            raise ValueError("文章正文为空")
        heading = soup.new_tag("h1", string=title)
        if body.find(["h1", "h2", "h3"], string=title) is None:
            body.insert(0, heading)
        source = soup.new_tag("a", href=post["url"], string="查看原文")
        metadata = soup.new_tag("p")
        if post.get("publish_date"):
            metadata.append(f"{post['publish_date']} · ")
        metadata.append(source)
        body.append(metadata)
        chapter = epub.EpubHtml(
            title=title, file_name=f"chapter-{len(self.chapters) + 1}.xhtml", lang="zh-CN"
        )
        chapter.content = body.decode_contents(formatter="minimal")
        self.book.add_item(chapter)
        self.chapters.append(chapter)

    async def _image_path(self, client: httpx.AsyncClient, url: str) -> str | None:
        if url in self.images:
            return self.images[url]
        data = await _fetch_image(client, url) if url and self.size < _BOOK_LIMIT else None
        path = None
        if data is not None:
            try:
                data, extension, media = await asyncio.to_thread(_epub_image, data)
                if len(data) <= _IMAGE_LIMIT and self.size + len(data) <= _BOOK_LIMIT:
                    path = f"images/image-{len(self.images) + 1}{extension}"
                    self.book.add_item(epub.EpubImage(file_name=path, media_type=media, content=data))
                    self.size += len(data)
            except (OSError, ValueError, Image.DecompressionBombError):
                logger.debug("合集图片解码失败", exc_info=True)
        self.images[url] = path
        return path

    def write(self, path: Path) -> None:
        self.book.toc = self.chapters
        self.book.spine = ["nav", *self.chapters]
        self.book.add_item(epub.EpubNav())
        self.book.add_item(epub.EpubNcx())
        epub.write_epub(str(path), self.book, {"raise_exceptions": True})
        if not path.is_file() or not path.stat().st_size:
            raise OSError("EPUB 写入失败")
