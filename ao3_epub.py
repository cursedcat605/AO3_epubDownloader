#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ao3_epub.py -- 把 AO3 (Archive of Our Own) 作品下载为 EPUB 3 电子书。

特性:
  * 一次性抓取全部章节 (view_full_work)，缺章时自动逐章补抓
  * 保留正文原始排版 (段落 / 斜体 / 加粗 / 引用 / 分隔线 / 居中 / 图片 ...)
  * 保留作品信息: 标题、作者、分级、警告、配对、角色、附加标签、简介、作者注释、统计
  * 生成规范 EPUB 3 (nav.xhtml + toc.ncx)，阅读器可识别章节目录
  * 自动生成排版封面与标题页

用法:
    python ao3_epub.py https://archiveofourown.org/works/22024633
    python ao3_epub.py 22024633 -o D:\\Books
    python ao3_epub.py --from-html saved.html https://archiveofourown.org/works/22024633

依赖: requests, lxml, pillow (可选，用于封面与图片格式转换)
"""

from __future__ import annotations

import argparse
import copy
import glob
import html as htmllib
import io
import math
import os
import random
import re
import sys
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

import requests
from lxml import etree, html as lhtml

AO3_HOST = "archiveofourown.org"
AO3_BASE = "https://archiveofourown.org"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 AO3-EPUB-Downloader/1.0"
)
DEFAULT_DELAY = 1.2
DEFAULT_RETRIES = 4
MAX_RETRY_WAIT = 60.0
MAX_IMAGE_BYTES = 20 * 1024 * 1024
LOCAL_HTML_RE = re.compile(r"\.(?:html?|xhtml)$", re.I)

# Cloudflare 机器人拦截页 / 等候室页的特征文本（命中即视为被拦截，不再重试）
BOT_BLOCK_MARKERS = (
    "bot servers are currently overloaded",
    "may be a robot",
    "Shields are up",
    "cf-chl",
    "challenge-platform",
    "Just a moment",
    "Enable JavaScript and cookies",
    "Checking your browser",
)

_XML_INVALID = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f\ufdd0-\ufdef\ufffe\uffff]"
)


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #

def strip_invalid_xml(text: str) -> str:
    return _XML_INVALID.sub("", text)


def esc(text: str) -> str:
    return htmllib.escape(strip_invalid_xml(text or ""), quote=False)


def esc_attr(text: str) -> str:
    return htmllib.escape(strip_invalid_xml(text or ""), quote=True)


def norm_space(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()


def text_of(el: Any) -> str:
    if el is None:
        return ""
    return norm_space(el.text_content())


def classes(el: Any) -> set[str]:
    return set((el.get("class") or "").split())


def has_class(el: Any, name: str) -> bool:
    return name in classes(el)


def first(items: Iterable[Any]) -> Any | None:
    for item in items:
        return item
    return None


def add_query(url: str, **params: str) -> str:
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    for key, value in params.items():
        if value is not None:
            query[key] = [value]
    return urlunparse(parsed._replace(query=urlencode(query, doseq=True)))


def normalize_work_url(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("作品链接为空")
    if re.fullmatch(r"\d+", raw):
        return f"{AO3_BASE}/works/{raw}"
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw
    parsed = urlparse(raw)
    match = re.search(r"/works/(\d+)", parsed.path)
    if not match:
        raise ValueError(f"无法识别的 AO3 作品链接: {raw}")
    return f"{parsed.scheme or 'https'}://{parsed.netloc or AO3_HOST}/works/{match.group(1)}"


def work_id_of(url: str) -> str:
    match = re.search(r"/works/(\d+)", url)
    return match.group(1) if match else ""


# --------------------------------------------------------------------------- #
# 网络
# --------------------------------------------------------------------------- #

class FetchError(RuntimeError):
    pass


class BlockedError(FetchError):
    pass


def _decode_content(response: requests.Response) -> str:
    content_type = response.headers.get("content-type", "") or ""
    match = re.search(r"charset=([\w.-]+)", content_type, re.I)
    encoding = match.group(1) if match else "utf-8"
    try:
        return response.content.decode(encoding, "replace")
    except LookupError:
        return response.content.decode("utf-8", "replace")


def parse_retry_after(value: str) -> float | None:
    """解析 Retry-After 头，支持秒数与 HTTP 日期两种格式。"""
    value = (value or "").strip()
    if not value:
        return None
    if value.isdigit():
        return float(value)
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0.0, (moment - datetime.now(timezone.utc)).total_seconds())


class Fetcher:
    RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}

    def __init__(
        self,
        cookie: str | None = None,
        delay: float = DEFAULT_DELAY,
        timeout: float = 60.0,
        user_agent: str = DEFAULT_UA,
        debug_dir: str | None = None,
        retries: int = DEFAULT_RETRIES,
    ) -> None:
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": user_agent,
                "Accept": (
                    "text/html,application/xhtml+xml,application/xml;q=0.9,"
                    "image/avif,image/webp,image/apng,*/*;q=0.8"
                ),
                "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
            }
        )
        now = time.time()
        self.session.cookies.set("view_adult", "true", domain=AO3_HOST, path="/", expires=int(now) + 86400 * 365)
        if cookie:
            self._load_cookie(cookie)
        self.delay = max(0.0, delay)
        self.timeout = timeout
        self.retries = max(1, retries)
        self.debug_dir = Path(debug_dir) if debug_dir else None
        self._last_request = 0.0
        self._debug_index = 0

    # -- cookie ----------------------------------------------------------- #
    def _load_cookie(self, cookie: str) -> None:
        for part in cookie.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            name, value = part.split("=", 1)
            self.session.cookies.set(name.strip(), value.strip(), domain=AO3_HOST, path="/")

    # -- internals -------------------------------------------------------- #
    def _throttle(self) -> None:
        if self.delay <= 0:
            return
        wait = self.delay - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)

    def _save_debug(self, url: str, data: bytes, suffix: str) -> None:
        if not self.debug_dir:
            return
        self.debug_dir.mkdir(parents=True, exist_ok=True)
        self._debug_index += 1
        name = f"{self._debug_index:02d}_{re.sub(r'[^A-Za-z0-9]+', '_', url)[:80]}{suffix}"
        (self.debug_dir / name).write_bytes(data)

    @staticmethod
    def _block_marker(text: str) -> str:
        head = text[:20000]
        for marker in BOT_BLOCK_MARKERS:
            if marker in head:
                return marker
        return ""

    @staticmethod
    def _blocked_message(response: requests.Response, marker: str) -> str:
        retry_after = parse_retry_after(response.headers.get("retry-after", ""))
        if response.status_code == 429:
            head = "AO3 的 Cloudflare「机器人等候室」拦下了请求（HTTP 429 Too Many Requests）"
        else:
            head = f"AO3 返回了 Cloudflare 人机验证页（HTTP {response.status_code}）"
        wait_hint = f"Cloudflare 要求等待约 {int(retry_after)} 秒后再试。\n" if retry_after else ""
        return (
            f"{head}，特征: {marker}\n"
            f"{wait_hint}"
            "这通常不是网速慢或请求太快，而是当前出口 IP 被判定为机器人"
            "（VPN / 代理 / 云服务器 / 隐私浏览器最常见）。\n"
            "可行做法（任选其一）:\n"
            "  1) 浏览器打开作品页（建议加 ?view_full_work=true），Ctrl+S 存成 HTML，"
            "再用 --from-html 转换；\n"
            "  2) 从浏览器复制完整 Cookie（须含 cf_clearance，它绑定 IP，需保持同一网络）"
            "与同一个 UA，用 --cookie 传入；\n"
            "  3) 换一条未被标记的网络（关闭 VPN / 用家庭宽带）后重试。"
        )

    def _request(self, url: str, referer: str | None = None) -> requests.Response:
        headers = {"Referer": referer} if referer else {}
        last_error: Exception | None = None
        attempt = 0
        while True:
            attempt += 1
            self._throttle()
            try:
                response = self.session.get(
                    url, timeout=self.timeout, headers=headers, allow_redirects=True
                )
            except requests.RequestException as exc:
                last_error = exc
                if attempt >= self.retries:
                    break
                time.sleep(min(2 ** attempt, 16) + random.uniform(0, 0.5))
                continue
            finally:
                self._last_request = time.monotonic()

            status = response.status_code
            content_type = (response.headers.get("content-type") or "").lower()
            text = ""
            if "text" in content_type or status in (403, 429, 503):
                text = _decode_content(response)

            marker = self._block_marker(text) if text else ""
            if not marker and status == 429 and response.headers.get("cf-mitigated"):
                marker = "cf-mitigated"
            if marker:
                self._save_debug(url, response.content, ".blocked.html")
                raise BlockedError(self._blocked_message(response, marker))

            if status in self.RETRY_STATUS:
                wait = parse_retry_after(response.headers.get("retry-after", ""))
                if wait is None:
                    wait = min(2 ** attempt, 10)
                if attempt >= self.retries:
                    raise FetchError(
                        f"服务器持续返回 HTTP {status}: {url}"
                        f"（已尝试 {attempt} 次；AO3 偶发限流，建议稍后重试或改用 --from-html）"
                    )
                if wait > MAX_RETRY_WAIT:
                    raise FetchError(
                        f"服务器返回 HTTP {status} 并要求等待 {int(wait)} 秒: {url}\n"
                        "  等待过久，建议稍后重试，或改用 --from-html 转换浏览器保存的页面。"
                    )
                print(
                    f"    [!] HTTP {status}，{wait:.0f} 秒后重试 "
                    f"({attempt}/{self.retries - 1})",
                    file=sys.stderr,
                )
                time.sleep(wait + random.uniform(0, 0.5))
                continue

            if status == 404:
                raise FetchError(f"页面不存在 (HTTP 404): {url}")
            if status >= 400:
                if "only available to registered users" in text:
                    raise FetchError(
                        "该作品仅限登录用户阅读，请用 --cookie 或 cookie.txt 提供登录 Cookie。"
                    )
                raise FetchError(f"请求失败 (HTTP {status}): {url}")

            if "text/html" in content_type:
                if "only available to registered users" in text:
                    raise FetchError(
                        "该作品仅限登录用户阅读，请用 --cookie 或 cookie.txt 提供登录 Cookie。"
                    )
                if "This work could have adult content" in text:
                    raise FetchError(
                        "被 AO3 成人内容提示页拦截。请先用浏览器打开一次该作品并确认，"
                        "然后把浏览器 Cookie 通过 --cookie 传入。"
                    )
            return response
        raise FetchError(f"网络请求失败: {url} ({last_error})")

    # -- public ----------------------------------------------------------- #
    def get_text(self, url: str, referer: str | None = None) -> str:
        response = self._request(url, referer=referer)
        self._save_debug(url, response.content, ".html")
        return _decode_content(response)

    def get_binary(self, url: str, referer: str | None = None) -> tuple[bytes, str]:
        response = self._request(url, referer=referer)
        media_type = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
        return response.content, media_type


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #

@dataclass
class Chapter:
    chapter_id: str
    number: int = 0
    title: str = ""
    label: str = ""
    body_el: Any = None
    summary_el: Any = None
    notes_el: Any = None
    endnotes_el: Any = None
    body_html: str = ""
    summary_html: str = ""
    notes_html: str = ""
    endnotes_html: str = ""
    endnotes_anchor: str = ""


@dataclass
class Work:
    url: str
    work_id: str
    title: str
    authors: list[tuple[str, str]] = field(default_factory=list)
    tag_groups: list[tuple[str, list[str]]] = field(default_factory=list)
    language_name: str = "English"
    lang: str = "en"
    summary_html: str = ""
    notes_html: str = ""
    stats: list[tuple[str, str]] = field(default_factory=list)
    series: str = ""
    chapter_options: list[tuple[str, str]] = field(default_factory=list)
    chapters: list[Chapter] = field(default_factory=list)
    expected_total: int | None = None
    downloaded_at: str = ""
    image_files: list[tuple[str, str, bytes]] = field(default_factory=list)
    extra_css: str = ""
    afterword_html: str = ""

    @property
    def author_text(self) -> str:
        return ", ".join(name for name, _ in self.authors) or "Anonymous"

    @property
    def fandom(self) -> str:
        for label, values in self.tag_groups:
            if "fandom" in label.lower():
                return ", ".join(values)
        return ""


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #

LANGUAGE_MAP = {
    "english": "en",
    "español": "es", "espanol": "es",
    "français": "fr", "francais": "fr",
    "deutsch": "de",
    "русский": "ru",
    "日本語": "ja",
    "한국어": "ko",
    "italiano": "it",
    "português": "pt", "portugues": "pt",
    "nederlands": "nl",
    "polski": "pl",
    "türkçe": "tr", "turkce": "tr",
    "svenska": "sv",
    "dansk": "da",
    "norsk": "no",
    "suomi": "fi",
    "čeština": "cs", "cestina": "cs",
    "magyar": "hu",
    "română": "ro", "romana": "ro",
    "ελληνικά": "el",
    "עברית": "he",
    "العربية": "ar",
    "tiếng việt": "vi", "tieng viet": "vi",
    "ไทย": "th",
    "bahasa indonesia": "id",
    "bahasa malaysia": "ms",
    "filipino": "fil",
    "українська": "uk",
    "català": "ca", "catala": "ca",
    "latin": "la",
    "esperanto": "eo",
    "中文-普通话 國語": "zh", "中文-普通话 国语": "zh",
    "中文-广东话 粵語": "zh-HK", "中文-广东话 粤语": "zh-HK",
    "中文-其他方言": "zh",
}


def language_code(name: str) -> str:
    cleaned = norm_space(name).lower()
    if cleaned in LANGUAGE_MAP:
        return LANGUAGE_MAP[cleaned]
    if "中文" in name or "汉语" in name or "漢語" in name:
        return "zh"
    return "en"


def parse_work_page(page: str, page_url: str) -> Work:
    doc = lhtml.fromstring(page)
    work_id = work_id_of(page_url)

    title = text_of(first(doc.xpath('//h2[contains(@class,"title") and contains(@class,"heading")]')))
    if not title:
        raw_title = text_of(first(doc.xpath("//title")))
        title = re.sub(r"\s*[|\-–]\s*Archive of Our Own\s*$", "", raw_title, flags=re.I).strip()
    if not title:
        title = f"AO3 work {work_id}"

    authors: list[tuple[str, str]] = []
    byline = first(doc.xpath('//h3[contains(@class,"byline")]'))
    if byline is not None:
        for anchor in byline.xpath('.//a[@rel="author"]'):
            name = text_of(anchor)
            if name:
                authors.append((name, anchor.get("href") or ""))
        if not authors:
            name = re.sub(r"^(by|By)\s+", "", text_of(byline)).strip()
            if name:
                authors.append((name, ""))

    tag_groups: list[tuple[str, list[str]]] = []
    stats: list[tuple[str, str]] = []
    series = ""
    language_name = "English"

    meta_dl = first(doc.xpath('//dl[contains(@class,"work") and contains(@class,"meta")]'))
    if meta_dl is not None:
        current_dt = None
        for el in meta_dl:
            if not isinstance(el.tag, str):
                continue
            if el.tag == "dt":
                current_dt = el
                continue
            if el.tag != "dd" or current_dt is None:
                continue
            label = text_of(current_dt).rstrip(":").strip() or "Tags"
            dt_classes = classes(current_dt)

            if "stats" in dt_classes:
                for stat_dt in el.xpath('.//dl[contains(@class,"stats")]/dt'):
                    stat_dd = stat_dt.getnext()
                    if stat_dd is not None and stat_dd.tag == "dd":
                        stats.append((text_of(stat_dt).rstrip(":"), text_of(stat_dd)))
                continue
            if "language" in dt_classes:
                language_name = text_of(el) or language_name
                continue
            if "series" in dt_classes:
                names = [text_of(a) for a in el.xpath('.//a[contains(@href,"/series/")]')]
                names = [n for n in names if n]
                if names:
                    part = re.search(r"Part\s+(\d+)\s+of", text_of(el))
                    joined = " / ".join(names)
                    series = f"Part {part.group(1)} of {joined}" if part else joined
                continue

            values = [text_of(a) for a in el.xpath('.//a[contains(@class,"tag")]')]
            values = [v for v in values if v]
            if not values:
                raw = text_of(el)
                if raw:
                    values = [raw]
            if values:
                tag_groups.append((label, values))

    workskin = first(doc.xpath('//div[@id="workskin"]'))
    if workskin is None:
        workskin = first(doc.xpath('//div[@id="main"]'))
    preface = None
    if workskin is not None:
        preface = first(
            [
                child
                for child in workskin
                if isinstance(child.tag, str) and child.tag == "div" and has_class(child, "preface")
            ]
        )

    summary_el = notes_el = None
    if preface is not None:
        summary_el = first(preface.xpath('.//div[contains(@class,"summary")]'))
        notes_el = first(preface.xpath('.//div[contains(@class,"notes")]'))

    chapter_options: list[tuple[str, str]] = []
    for option in doc.xpath('//select[@id="selected_id"]/option'):
        value = (option.get("value") or "").strip()
        if value:
            chapter_options.append((value, text_of(option)))

    expected_total: int | None = None
    for label, value in stats:
        if label.lower().startswith("chapter"):
            match = re.search(r"/\s*(\d+)", value)
            if match:
                expected_total = int(match.group(1))
            break

    work = Work(
        url=page_url,
        work_id=work_id,
        title=title,
        authors=authors,
        tag_groups=tag_groups,
        language_name=language_name,
        lang=language_code(language_name),
        stats=stats,
        series=series,
        chapter_options=chapter_options,
        expected_total=expected_total,
        downloaded_at=datetime.now().strftime("%Y-%m-%d"),
    )
    work.summary_html = slim_element_html(summary_el)
    work.notes_html = slim_element_html(notes_el)
    return work


def parse_chapters(page: str) -> list[Chapter]:
    """从作品页或章节页中提取章节（保留原始 DOM 元素，稍后再清洗为 XHTML）。"""
    doc = lhtml.fromstring(page)
    container = first(doc.xpath('//div[@id="chapters"]'))
    if container is None:
        workskin = first(doc.xpath('//div[@id="workskin"]'))
        container = workskin

    chapters: list[Chapter] = []
    if container is None:
        return chapters

    candidates = [
        child
        for child in container
        if isinstance(child.tag, str) and child.tag == "div" and has_class(child, "chapter")
    ]
    if not candidates:
        candidates = [
            el
            for el in doc.xpath('//div[contains(@class,"chapter") and contains(@class,"preface")]/..')
            if isinstance(el.tag, str) and el.tag == "div"
        ]

    for element in candidates:
        element_id = element.get("id") or ""
        match = re.search(r"(\d+)\s*$", element_id)
        chapter_id = match.group(1) if match else ""

        preface = first(
            [
                child
                for child in element
                if isinstance(child.tag, str) and child.tag == "div" and has_class(child, "preface")
            ]
        )

        if preface is not None:
            link = first(preface.xpath('.//a[contains(@href,"/chapters/")]/@href'))
            if link:
                real_id = re.search(r"/chapters/(\d+)", link)
                if real_id:
                    chapter_id = real_id.group(1)

        title = ""
        if preface is not None:
            title_el = first(
                preface.xpath(
                    './/*[self::h1 or self::h2 or self::h3 or self::h4][contains(@class,"title")]'
                )
            )
            if title_el is None:
                title_el = first(preface.xpath(".//h1|.//h2|.//h3|.//h4"))
            title = text_of(title_el)
        title = re.sub(r"^Chapter\s+\d+\s*[:：]\s*$", "", title, flags=re.I).strip()

        body_candidates = [
            child
            for child in element
            if isinstance(child.tag, str) and child.tag == "div" and has_class(child, "userstuff")
        ]
        body = None
        for candidate in body_candidates:
            if candidate.get("role") == "article" or (candidate.get("id") or "").endswith("-text"):
                body = candidate
                break
        if body is None and body_candidates:
            body = max(body_candidates, key=lambda node: len(node.text_content()))

        summary_el = notes_el = endnotes_el = None
        if preface is not None:
            summary_el = first(preface.xpath('.//div[contains(@class,"summary")]'))
            notes_el = first(preface.xpath('.//div[contains(@class,"notes")]'))
        if body is not None:
            # 章末注释在浏览器保存页里位于正文之后的 div.chapter.preface.group 内
            # （class 含 end + notes，id 形如 chapter_2_endnotes），需要单独抓出来。
            endnotes_el = first(
                element.xpath(
                    './/div[(contains(@class,"notes") and contains(@class,"end"))'
                    ' or (contains(@class,"notes") and contains(@id,"endnotes"))]'
                )
            )

        chapters.append(
            Chapter(
                chapter_id=chapter_id,
                title=title,
                body_el=body,
                summary_el=summary_el,
                notes_el=notes_el,
                endnotes_el=endnotes_el,
                endnotes_anchor=(endnotes_el.get("id") or "") if endnotes_el is not None else "",
            )
        )
    return chapters


def chapter_label(chapter: Chapter, work: Work, total: int) -> str:
    title = norm_space(chapter.title)
    if re.match(r"^(chapter\s*\d+|第\s*[0-9一二三四五六七八九十百千]+\s*章|\d+\s*[.:：、])", title, re.I):
        return title
    if not title:
        return work.title if total <= 1 else f"Chapter {chapter.number}"
    if total > 1:
        return f"Chapter {chapter.number}: {title}"
    return title


# --------------------------------------------------------------------------- #
# AO3 下载版 HTML（作品页 Download → HTML 生成的单文件）
# --------------------------------------------------------------------------- #

DOWNLOAD_STAT_LABELS = (
    "Published", "Completed", "Words", "Chapters",
    "Comments", "Kudos", "Bookmarks", "Hits", "Collections",
)
DOWNLOAD_STATS_RE = re.compile(
    r"(?:" + "|".join(DOWNLOAD_STAT_LABELS) + r")\s*:\s*", re.I
)
SUMMARY_LABELS = {"summary", "work summary"}
NOTES_LABELS = {"notes", "author's notes", "authors notes", "author notes"}
CHAPTER_SUMMARY_LABELS = {"chapter summary", "summary"}
CHAPTER_NOTES_LABELS = {"chapter notes", "notes", "author's notes", "authors notes"}
CHAPTER_ENDNOTES_LABELS = {"chapter end notes", "end notes", "notes"}


def is_download_page(page: str) -> bool:
    """判断是否为 AO3「Download → HTML」生成的单文件。

    特征：``div#preface`` + ``div#chapters`` 平铺结构，且没有 ``div#workskin``
    （浏览器另存的网页一定有 workskin，章节也是 ``div.chapter`` 包裹）。
    """
    if 'id="preface"' not in page and "id='preface'" not in page:
        return False
    try:
        doc = lhtml.fromstring(page)
    except (etree.ParserError, ValueError):
        return False
    if doc.xpath('//div[@id="workskin"]'):
        return False
    return bool(doc.xpath('//div[@id="preface"]')) and bool(doc.xpath('//div[@id="chapters"]'))


def extract_source_css(doc: Any) -> str:
    """取出源文件 <head> 里的全部样式（下载模板样式 + 作者 workskin）。"""
    chunks = []
    for style in doc.xpath("//style"):
        text = style.text_content() or ""
        if text.strip():
            chunks.append(text)
    return "\n".join(chunks)


def parse_download_stats(element: Any) -> list[tuple[str, str]]:
    """解析下载版 ``<dd>Published: … Words: … Chapters: 42/42</dd>``。"""
    text = (element.text_content() or "").replace("\xa0", " ")
    matches = list(DOWNLOAD_STATS_RE.finditer(text))
    stats: list[tuple[str, str]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        label = match.group(0).rstrip(": ").strip()
        value = norm_space(text[match.end():end])
        if label and value:
            stats.append((label, value))
    return stats


def download_series_text(element: Any) -> str:
    names = [text_of(anchor) for anchor in element.xpath('.//a[contains(@href,"/series/")]')]
    names = [name for name in names if name]
    if not names:
        return text_of(element)
    part = re.search(r"Part\s+(\d+)\s+of", text_of(element))
    joined = " / ".join(names)
    return f"Part {part.group(1)} of {joined}" if part else joined


def find_labelled_block(scope: Any, labels: set[str]) -> Any:
    """找出 ``<p>Summary</p>``（或 ``div.summary``）后面真正的内容块。

    下载模板会写成 ``<p>Chapter Notes</p>`` + ``<blockquote class="userstuff">``，
    而 ``div.endnote-link``（"See the end of the chapter for notes"）不是内容块。
    """
    if scope is None:
        return None
    for node in scope.iter():
        if node is scope or not isinstance(node.tag, str):
            continue
        if node.tag == "div" and (has_class(node, "summary") or has_class(node, "notes")):
            return node
        if node.tag != "p":
            continue
        label = text_of(node).rstrip(":").strip().lower()
        if label not in labels:
            continue
        # 标签后面可能先跟 div.endnote-link（"See the end of the chapter for
        # notes"）再跟内容块，也可能顺序相反。按文档顺序收集，必要时合成容器。
        parts: list[Any] = []
        block = None
        sibling = node.getnext()
        while sibling is not None:
            if not isinstance(sibling.tag, str):
                sibling = sibling.getnext()
                continue
            if has_class(sibling, "endnote-link"):
                parts.append(sibling)
            elif block is None and sibling.tag in ("blockquote", "div") and "meta" not in classes(sibling):
                block = sibling
                parts.append(sibling)
            else:
                break
            sibling = sibling.getnext()
        if not parts:
            return None
        if len(parts) == 1:
            return parts[0]
        wrapper = lhtml.Element("div")
        for part in parts:
            wrapper.append(part)
        return wrapper
    return None


def wrap_block(element: Any) -> Any:
    """用一层 ``div`` 包住内容块，让渲染器保留块自身的 class（渲染只取内部 HTML）。"""
    if element is None or (element.tag == "div" and not element.get("class")):
        return element
    wrapper = lhtml.Element("div")
    wrapper.append(element)
    return wrapper


def parse_download_page(page: str, page_url: str) -> Work:
    """解析 AO3 下载版 HTML 的作品级信息（标题/作者/标签/摘要/注释/样式）。"""
    doc = lhtml.fromstring(page)
    work_id = work_id_of(page_url)
    preface = first(doc.xpath('//div[@id="preface"]'))
    meta = first(preface.xpath('.//div[contains(@class,"meta")]')) if preface is not None else None
    scope = meta if meta is not None else preface

    title = text_of(first(scope.xpath(".//h1|.//h2[contains(@class,'title')]"))) if scope is not None else ""
    if not title:
        raw_title = text_of(first(doc.xpath("//title")))
        title = re.split(r"\s+[-–|]\s+", raw_title)[0].strip()
    if not title:
        title = f"AO3 work {work_id}" if work_id else "AO3 work"

    authors: list[tuple[str, str]] = []
    byline = first(scope.xpath('.//*[contains(@class,"byline")]')) if scope is not None else None
    if byline is not None:
        for anchor in byline.xpath(".//a"):
            name = text_of(anchor)
            if name:
                authors.append((name, absolute_url(page_url, anchor.get("href") or "") or ""))
        if not authors:
            name = re.sub(r"^(by|By)\s+", "", text_of(byline)).strip()
            if name:
                authors.append((name, ""))

    tag_groups: list[tuple[str, list[str]]] = []
    stats: list[tuple[str, str]] = []
    series = ""
    language_name = "English"

    tag_list = first(scope.xpath(".//dl")) if scope is not None else None
    if tag_list is not None:
        current_dt = None
        for element in tag_list:
            if not isinstance(element.tag, str):
                continue
            if element.tag == "dt":
                current_dt = element
                continue
            if element.tag != "dd" or current_dt is None:
                continue
            label = text_of(current_dt).rstrip(":").strip()
            key = label.lower()
            if key.startswith("stat"):
                stats = parse_download_stats(element)
                continue
            if key == "language":
                language_name = text_of(element) or language_name
                continue
            if key == "series":
                series = download_series_text(element)
                continue
            values = [text_of(anchor) for anchor in element.xpath(".//a")]
            values = [value for value in values if value]
            if not values:
                raw = text_of(element)
                if raw:
                    values = [raw]
            if values:
                tag_groups.append((label or "Tags", values))

    summary_el = find_labelled_block(scope, SUMMARY_LABELS)
    notes_el = find_labelled_block(scope, NOTES_LABELS)
    afterword_el = first(doc.xpath('//div[@id="afterword"]'))

    expected_total: int | None = None
    for label, value in stats:
        if label.lower().startswith("chapter"):
            match = re.search(r"/\s*(\d+)", value)
            if match:
                expected_total = int(match.group(1))
            break

    work = Work(
        url=page_url,
        work_id=work_id,
        title=title,
        authors=authors,
        tag_groups=tag_groups,
        language_name=language_name,
        lang=language_code(language_name),
        stats=stats,
        series=series,
        expected_total=expected_total,
        downloaded_at=datetime.now().strftime("%Y-%m-%d"),
        extra_css=extract_source_css(doc),
    )
    work.summary_html = slim_element_html(wrap_block(summary_el))
    work.notes_html = slim_element_html(wrap_block(notes_el))
    work.afterword_html = slim_element_html(afterword_el)
    return work


def parse_download_chapters(page: str) -> list[Chapter]:
    """解析下载版的平铺章节结构。

    结构：``div.meta.group``（标题 + 可选 Chapter Notes）→ ``div.userstuff``（正文）
    → 可选 ``div.meta#endnotesN``（章末注释），彼此为兄弟节点。
    """
    doc = lhtml.fromstring(page)
    container = first(doc.xpath('//div[@id="chapters"]'))
    if container is None:
        return []

    chapters: list[Chapter] = []
    current: Chapter | None = None
    for child in container:
        if not isinstance(child.tag, str) or child.tag != "div":
            continue
        child_classes = classes(child)
        if "meta" in child_classes and "group" in child_classes:
            current = Chapter(chapter_id=child.get("id") or "")
            heading = first(child.xpath(".//h1|.//h2|.//h3|.//h4"))
            current.title = text_of(heading)
            current.summary_el = wrap_block(find_labelled_block(child, CHAPTER_SUMMARY_LABELS))
            current.notes_el = wrap_block(find_labelled_block(child, CHAPTER_NOTES_LABELS))
            chapters.append(current)
            continue
        if "userstuff" in child_classes:
            if current is not None and current.body_el is None:
                current.body_el = child
            continue
        if "meta" in child_classes and current is not None and current.body_el is not None:
            if current.endnotes_el is None:
                block = find_labelled_block(child, CHAPTER_ENDNOTES_LABELS)
                if block is not None:
                    current.endnotes_anchor = child.get("id") or ""
                    current.endnotes_el = wrap_block(block)
                else:
                    current.endnotes_el = wrap_block(child)

    if not chapters:
        body = first(
            [
                child
                for child in container
                if isinstance(child.tag, str) and child.tag == "div" and has_class(child, "userstuff")
            ]
        )
        if body is not None:
            chapters.append(Chapter(chapter_id=container.get("id") or "", body_el=body))
    return chapters



# --------------------------------------------------------------------------- #
# 正文清洗
# --------------------------------------------------------------------------- #

DROP_TAGS = {
    "script", "style", "iframe", "frame", "frameset", "form", "input", "button",
    "select", "textarea", "option", "optgroup", "object", "embed", "applet",
    "meta", "link", "base", "noscript", "audio", "video", "source", "track",
    "canvas", "map", "area", "template", "svg", "math", "param",
}
ALLOWED_ATTRS = {
    "class", "href", "src", "alt", "title", "style", "lang", "dir",
    "colspan", "rowspan", "id", "rel",
}
SAFE_STYLE_PROPS = {
    "color", "background-color", "font-weight", "font-style", "font-family",
    "font-size", "text-align", "text-decoration", "text-indent", "text-transform",
    "margin-left", "margin-right", "padding-left", "letter-spacing", "vertical-align",
}


def clean_style(value: str) -> str:
    declarations = []
    for declaration in (value or "").split(";"):
        if ":" not in declaration:
            continue
        prop, val = declaration.split(":", 1)
        prop = prop.strip().lower()
        val = val.strip()
        if prop not in SAFE_STYLE_PROPS or not val:
            continue
        if re.search(r"(?i)(javascript|vbscript|expression|url\s*\(|@import|behavior)", val):
            continue
        declarations.append(f"{prop}: {val}")
    return "; ".join(declarations)


# 下载模板自带的样式只管排版外壳，EPUB 里由内置 CSS 负责，直接丢弃。
TEMPLATE_CSS_TOKENS = (
    "#preface", "#afterword", "#chapters", ".toc-heading", ".message",
    ".byline", "dl.tags", ".meta", ".group", "#footer", ".landmark",
)
TEMPLATE_SELECTORS = {
    "body", "html", "head", "title", "a", "*", "dl", "dt", "dd", "h1", "h2",
    "h3", "h4", "h5", "h6", "p", "blockquote", "ul", "ol", "li", "hr", "div",
}
CSS_DANGEROUS_RE = re.compile(
    r"(?i)(javascript\s*:|vbscript\s*:|expression\s*\(|behavior\s*:|-moz-binding)"
)


def split_css_rules(css: str) -> list[str]:
    """按顶层大括号切分 CSS，@media 之类会连同内部规则一起保留。"""
    rules: list[str] = []
    buffer: list[str] = []
    depth = 0
    for char in css:
        buffer.append(char)
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth <= 0:
                depth = 0
                chunk = "".join(buffer).strip()
                if chunk:
                    rules.append(chunk)
                buffer = []
    tail = "".join(buffer).strip()
    if tail:
        rules.append(tail)
    return rules


def sanitize_source_css(css: str) -> str:
    """清洗源文件的 <style>，去掉模板外壳规则与危险声明，保留作者排版。"""
    if not css or not css.strip():
        return ""
    css = re.sub(r"(?is)/\*.*?\*/", "", css)
    kept: list[str] = []
    for rule in split_css_rules(css):
        head, _, body = rule.partition("{")
        selectors = head.strip()
        if not selectors:
            continue
        body = body.strip()
        if body.endswith("}"):
            body = body[:-1].strip()
        lowered = selectors.lower()
        if lowered.startswith(("@import", "@charset", "@page", "@namespace")):
            continue
        if lowered.startswith("@"):
            inner = sanitize_source_css(body.rsplit("}", 1)[0])
            if inner:
                kept.append(f"{selectors}{{{inner}}}")
            continue
        if CSS_DANGEROUS_RE.search(body):
            continue
        declarations = [
            part.strip()
            for part in body.strip().split(";")
            if part.strip() and "url(" not in part.lower()
        ]
        if not declarations:
            continue
        body = "; ".join(declarations)
        if "#workskin" in lowered:
            # 作者 workskin：EPUB 里没有 #workskin 容器，去掉前缀让规则直接命中
            selectors = ", ".join(
                part.strip()
                for part in re.sub(r"#workskin\b", "", selectors).split(",")
                if part.strip()
            )
            if not selectors:
                continue
        else:
            if any(token in selectors for token in TEMPLATE_CSS_TOKENS):
                continue
            if selectors.strip().lower() in TEMPLATE_SELECTORS:
                continue
        kept.append(f"{selectors}{{{body}}}")
    return "\n".join(kept)


def absolute_url(base: str, value: str) -> str | None:
    value = (value or "").strip()
    if not value:
        return None
    lowered = value.lower()
    if lowered.startswith("javascript:") or lowered.startswith("vbscript:"):
        return None
    if lowered.startswith("data:") or lowered.startswith("tel:"):
        return None
    if lowered.startswith("mailto:"):
        return value
    if value.startswith("#"):
        # 片内锚点必须保持原样，否则 prefix_ids() 无法再改写它
        return value
    return urljoin(base, value)


class ImageCollector:
    """下载正文中的图片并给出 EPUB 内部相对路径。"""

    def __init__(self, fetcher: Fetcher, work_url: str, enabled: bool = True) -> None:
        self.fetcher = fetcher
        self.work_url = work_url
        self.enabled = enabled
        self.cache: dict[str, str | None] = {}
        self.files: list[tuple[str, str, bytes]] = []
        self.counter = 0

    def localize(self, url: str) -> str | None:
        if not self.enabled:
            return None
        if url in self.cache:
            return self.cache[url]
        self.cache[url] = None
        try:
            data, media_type = self.fetcher.get_binary(url, referer=self.work_url)
        except FetchError as exc:
            print(f"    ! 图片下载失败，已保留远程链接: {url} ({exc})")
            return None
        if not data or len(data) > MAX_IMAGE_BYTES:
            return None

        normalized = normalize_image(data, media_type)
        if normalized is None:
            return None
        data, media_type, extension = normalized
        self.counter += 1
        name = f"img{self.counter:03d}.{extension}"
        self.files.append((name, media_type, data))
        href = f"../images/{name}"
        self.cache[url] = href
        print(f"    + 图片 {name} ({len(data) // 1024} KB)")
        return href


def normalize_image(data: bytes, media_type: str) -> tuple[bytes, str, str] | None:
    media_type = (media_type or "").lower()
    if media_type == "image/svg+xml":
        return data, "image/svg+xml", "svg"

    simple = {
        "image/jpeg": ("image/jpeg", "jpg"),
        "image/jpg": ("image/jpeg", "jpg"),
        "image/png": ("image/png", "png"),
        "image/gif": ("image/gif", "gif"),
    }
    if media_type in simple and media_type != "image/jpg":
        return data, simple[media_type][0], simple[media_type][1]

    try:
        from PIL import Image
    except ImportError:
        if media_type in simple:
            return data, simple[media_type][0], simple[media_type][1]
        return None

    try:
        with Image.open(io.BytesIO(data)) as image:
            fmt = (image.format or "").upper()
            if fmt == "JPEG":
                return data, "image/jpeg", "jpg"
            if fmt == "PNG":
                return data, "image/png", "png"
            if fmt == "GIF":
                return data, "image/gif", "gif"
            buffer = io.BytesIO()
            if image.mode in ("RGBA", "LA", "P"):
                image.convert("RGBA").save(buffer, format="PNG")
                return buffer.getvalue(), "image/png", "png"
            image.convert("RGB").save(buffer, format="JPEG", quality=92)
            return buffer.getvalue(), "image/jpeg", "jpg"
    except Exception:
        return None


def sanitize_element(element: Any, base_url: str, images: ImageCollector) -> None:
    """就地清洗一个 DOM 子树，使其成为合法 XHTML 片段。"""
    for node in list(element.iter()):
        if node.getparent() is None and node is not element:
            continue
        if not isinstance(node.tag, str):
            try:
                node.drop_tree()
            except Exception:
                parent = node.getparent()
                if parent is not None:
                    parent.remove(node)
            continue

        tag = node.tag.lower()
        if tag in DROP_TAGS:
            node.drop_tree()
            continue
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"} and "landmark" in classes(node):
            node.drop_tree()
            continue

        if tag == "center":
            node.tag = "div"
            node.set("class", (node.get("class") + " center").strip())
            tag = "div"
        elif tag == "font":
            color = (node.get("color") or "").strip()
            node.tag = "span"
            tag = "span"
            if re.fullmatch(r"#[0-9a-fA-F]{3,6}|[a-zA-Z]{3,20}", color):
                node.set("style", f"color: {color}")
        elif tag == "strike":
            node.tag = "s"
            tag = "s"
        elif tag == "tt":
            node.tag = "code"
            tag = "code"
        elif tag == "big":
            node.tag = "span"
            node.set("class", (node.get("class") + " big").strip())
            tag = "span"
        elif tag == "small":
            node.tag = "span"
            node.set("class", (node.get("class") + " small").strip())
            tag = "span"

        align = node.get("align")
        if align and align.lower() in {"left", "right", "center", "justify"}:
            node.set("class", (node.get("class") + f" align-{align.lower()}").strip())
        if tag == "a" and not node.get("href") and (node.get("id") or node.get("name")):
            node.tag = "span"
            if node.get("name") and not node.get("id"):
                node.set("id", node.get("name"))
            tag = "span"

        for name in list(node.attrib):
            if name not in ALLOWED_ATTRS:
                del node.attrib[name]

        if "href" in node.attrib:
            href = absolute_url(base_url, node.get("href") or "")
            if href is None:
                del node.attrib["href"]
            else:
                node.set("href", href)

        if "src" in node.attrib and tag == "img":
            src = absolute_url(base_url, node.get("src") or "")
            local = images.localize(src) if src else None
            if local:
                node.set("src", local)
            elif src:
                node.set("src", src)
            else:
                del node.attrib["src"]

        if "style" in node.attrib:
            style = clean_style(node.get("style") or "")
            if style:
                node.set("style", style)
            else:
                del node.attrib["style"]

        if "id" in node.attrib and re.search(r'\s', node.get("id") or ""):
            del node.attrib["id"]

        if tag == "img" and not node.get("alt"):
            node.set("alt", "")


BLOCK_TAGS = {
    "address", "blockquote", "br", "div", "dl", "dd", "dt", "figure", "figcaption",
    "h1", "h2", "h3", "h4", "h5", "h6", "hr", "li", "ol", "p", "pre", "section",
    "table", "tbody", "tfoot", "thead", "tr", "ul",
}

# 这些“不可见”字符是作者撑行距用的，不能当成纯空白丢弃
NOT_BLANK_MARKERS = frozenset("\xa0\u2007\u202f")


def tidy_whitespace(root: Any) -> None:
    """删除块级元素两侧纯空白的文本节点，避免阅读器渲染出多余空行。

    注意 ``&nbsp;`` 段落（``<p>\\xa0</p>``）是作者用来撑行距的，必须保留。
    """
    for node in root.iter():
        if not isinstance(node.tag, str):
            continue
        if node.text and not node.text.strip() and NOT_BLANK_MARKERS.isdisjoint(node.text):
            nxt = node[0] if len(node) else None
            if nxt is None or (isinstance(nxt.tag, str) and nxt.tag in BLOCK_TAGS):
                node.text = None
        for child in node:
            if (
                not isinstance(child.tag, str)
                or not child.tail
                or child.tail.strip()
                or not NOT_BLANK_MARKERS.isdisjoint(child.tail)
            ):
                continue
            nxt = child.getnext()
            if (
                child.tag in BLOCK_TAGS
                or nxt is None
                or (isinstance(nxt.tag, str) and nxt.tag in BLOCK_TAGS)
            ):
                child.tail = None


def prefix_ids(
    root: Any, prefix: str, known_ids: Iterable[str] | None = None
) -> None:
    """给片段内的 id 加前缀，避免多个章节合并/相邻时出现重复 id。

    ``known_ids`` 用于在多个片段之间共享同一份映射，这样正文里的 ``#endnotes5``
    仍能指向（加了同一前缀的）章末注释。
    """
    if not prefix:
        return
    renamed: dict[str, str] = {
        ident: f"{prefix}-{ident}" for ident in (known_ids or ()) if ident
    }
    for node in root.iter():
        if not isinstance(node.tag, str):
            continue
        ident = node.get("id")
        if not ident:
            continue
        renamed.setdefault(ident, f"{prefix}-{ident}")
        node.set("id", renamed[ident])
    if not renamed:
        return
    for anchor in root.iter("a"):
        href = anchor.get("href") or ""
        if href.startswith("#") and href[1:] in renamed:
            anchor.set("href", "#" + renamed[href[1:]])


def inner_xml(element: Any) -> str:
    if element is None:
        return ""
    parts: list[str] = []
    if element.text:
        parts.append(esc(element.text))
    for child in element:
        parts.append(etree.tostring(child, encoding="unicode", method="xml"))
    return strip_invalid_xml("".join(parts))


def slim_element_html(module: Any) -> str:
    """取 AO3 的 summary / notes 模块内容（优先 blockquote.userstuff），留待后续清洗。"""
    if module is None:
        return ""
    clone = copy.deepcopy(module)
    for heading in clone.xpath(".//h1|.//h2|.//h3|.//h4|.//h5|.//h6"):
        heading.drop_tree()
    return inner_xml(clone)


def render_module(
    module_el: Any,
    base_url: str,
    images: ImageCollector,
    *,
    prefix: str = "",
    ids: Iterable[str] | None = None,
) -> str:
    if module_el is None:
        return ""
    clone = copy.deepcopy(module_el)
    for heading in clone.xpath(".//h1|.//h2|.//h3|.//h4|.//h5|.//h6"):
        heading.drop_tree()
    sanitize_element(clone, base_url, images)
    tidy_whitespace(clone)
    prefix_ids(clone, prefix, ids)
    return inner_xml(clone).strip()


def render_body(
    body_el: Any,
    base_url: str,
    images: ImageCollector,
    *,
    prefix: str = "",
    ids: Iterable[str] | None = None,
) -> str:
    if body_el is None:
        return ""
    clone = copy.deepcopy(body_el)
    sanitize_element(clone, base_url, images)
    tidy_whitespace(clone)
    prefix_ids(clone, prefix, ids)
    return inner_xml(clone).strip()


def render_work_meta(work: Work) -> tuple[str, str, str]:
    """返回 (summary_html, notes_html) 的最终片段。"""
    return work.summary_html, work.notes_html


# --------------------------------------------------------------------------- #
# 抓取流程
# --------------------------------------------------------------------------- #

def resolve_chapters(
    fetcher: Fetcher,
    work: Work,
    parsed: list[Chapter],
    page_url: str,
) -> list[Chapter]:
    by_id = {chapter.chapter_id: chapter for chapter in parsed if chapter.chapter_id}
    ordered: list[tuple[str, str, Chapter | None]] = []

    if work.chapter_options:
        for chapter_id, label in work.chapter_options:
            ordered.append((chapter_id, label, by_id.get(chapter_id)))
    else:
        for chapter in parsed:
            ordered.append((chapter.chapter_id, chapter.title, chapter))

    if not ordered:
        raise FetchError("未能从页面中找到任何章节内容。")

    total = len(ordered)
    if work.expected_total and work.expected_total > total:
        print(f"  ! 页面只有 {total} 章，作品信息显示共 {work.expected_total} 章，将尝试补抓缺失章节。")

    scheme = urlparse(page_url).scheme or "https"
    netloc = urlparse(page_url).netloc or AO3_HOST

    chapters: list[Chapter] = []
    for index, (chapter_id, option_label, chapter) in enumerate(ordered, start=1):
        if chapter is None and chapter_id:
            chapter_url = f"{scheme}://{netloc}/works/{work.work_id}/chapters/{chapter_id}"
            chapter_url = add_query(chapter_url, view_adult="true")
            print(f"  补抓章节 {index}/{total}: {option_label or chapter_id}")
            page = fetcher.get_text(chapter_url, referer=work.url)
            fetched = parse_chapters(page)
            chapter = next((c for c in fetched if c.chapter_id == chapter_id), None)
            if chapter is None and fetched:
                chapter = fetched[0]
            if chapter is None:
                raise FetchError(f"无法解析章节 {chapter_url}")
        if chapter is None:
            continue
        chapter.number = index
        if not chapter.title:
            chapter.title = option_label if option_label and not re.fullmatch(r"\d+\.?\s*", option_label) else ""
        chapter.label = chapter_label(chapter, work, total)
        chapters.append(chapter)
    return chapters


def download_work(
    raw_url: str,
    options: argparse.Namespace,
    fetcher: Fetcher,
) -> Work:
    url = normalize_work_url(raw_url)
    full_url = add_query(url, view_full_work="true", view_adult="true")
    print(f"[*] 抓取作品页面: {full_url}")
    page = fetcher.get_text(full_url)
    work = parse_work_page(page, url)
    print(f"    标题: {work.title}")
    print(f"    作者: {work.author_text}")
    print(f"    语言: {work.language_name} ({work.lang})")

    parsed = parse_chapters(page)
    work.chapters = resolve_chapters(fetcher, work, parsed, url)
    print(f"[*] 共 {len(work.chapters)} 章")

    images = ImageCollector(fetcher, work.url, enabled=not options.no_images)
    for chapter in work.chapters:
        print(f"  处理章节 {chapter.number}/{len(work.chapters)}: {chapter.label}")
        prefix = f"c{chapter.number:03d}"
        chapter.body_html = render_body(chapter.body_el, work.url, images, prefix=prefix)
        chapter.summary_html = render_module(
            chapter.summary_el, work.url, images, prefix=prefix
        )
        chapter.notes_html = render_module(chapter.notes_el, work.url, images, prefix=prefix)
        chapter.endnotes_html = render_module(
            chapter.endnotes_el, work.url, images, prefix=prefix
        )
        chapter.body_el = chapter.summary_el = chapter.notes_el = chapter.endnotes_el = None

    summary_module = lhtml.fromstring(f"<div>{work.summary_html}</div>") if work.summary_html else None
    notes_module = lhtml.fromstring(f"<div>{work.notes_html}</div>") if work.notes_html else None
    work.summary_html = render_module(summary_module, work.url, images, prefix="meta")
    work.notes_html = render_module(notes_module, work.url, images, prefix="meta")

    work.image_files = images.files
    return work


# --------------------------------------------------------------------------- #
# EPUB 构建
# --------------------------------------------------------------------------- #

CSS = """@charset "utf-8";

html {
  font-size: 100%;
}

body {
  margin: 0 5%;
  padding: 0;
  color: #1b1b1b;
  background: #ffffff;
  font-family: Georgia, "Noto Serif", "Songti SC", "SimSun", "Times New Roman", serif;
  line-height: 1.75;
  text-align: justify;
  -webkit-hyphens: auto;
  hyphens: auto;
  widows: 2;
  orphans: 2;
}

h1, h2, h3, h4, h5, h6 {
  font-family: Georgia, "Noto Serif", "Songti SC", "SimSun", serif;
  color: #111111;
  line-height: 1.35;
  text-align: left;
  page-break-after: avoid;
  break-after: avoid;
}

a {
  color: #7a1f1f;
  text-decoration: none;
}

p {
  margin: 0 0 0.85em 0;
}

em, i { font-style: italic; }
strong, b { font-weight: bold; }
s, strike, del { text-decoration: line-through; }
u { text-decoration: underline; }
code, kbd, samp, pre {
  font-family: "Courier New", monospace;
  font-size: 0.92em;
}
pre {
  white-space: pre-wrap;
  margin: 1em 0;
  padding: 0.7em 0.9em;
  background: #f6f4f0;
  border-left: 2px solid #d8c9b8;
}

.big { font-size: 1.15em; }
.small { font-size: 0.85em; }

.center, .align-center { text-align: center; text-indent: 0; }
.right, .align-right { text-align: right; text-indent: 0; }
.left, .align-left { text-align: left; }
.indent { text-indent: 2em; }

.chapter-title {
  margin: 1.1em 0 1.6em 0;
  padding-bottom: 0.65em;
  border-bottom: 1px solid #d8c9b8;
  font-size: 1.65em;
  font-weight: normal;
  text-align: left;
  letter-spacing: 0.01em;
}

.chapter-body {
  margin-top: 0.4em;
}

.chapter-body p {
  margin: 0 0 0.9em 0;
}

.chapter-body blockquote {
  margin: 1.3em 1.6em;
  padding-left: 1em;
  border-left: 2px solid #ddd6cc;
  font-style: italic;
}

blockquote.userstuff {
  margin: 0;
  padding: 0;
  border: 0;
  font-style: normal;
}

/* AO3 正文里的「(See the end of the chapter for notes.)」小链接 */
.endnote-link,
p.endnote-link {
  margin: 0.6em 0 1em 0;
  font-size: 0.84em;
  color: #6b6157;
}

.endnote-link a {
  color: #8a6a45;
  text-decoration: none;
}

/* ---------- 章末翻页 ---------- */

.pager {
  margin: 2.4em 0 1em 0;
  padding-top: 1em;
  border-top: 1px solid #e6ded3;
  font-size: 0.86em;
  text-align: center;
  page-break-inside: avoid;
  break-inside: avoid;
}

.pager a {
  display: inline-block;
  margin: 0 0.55em;
  color: #8a6a45;
  text-decoration: none;
}

/* ---------- 目录页 ---------- */

body.contents { text-align: left; }

.contents-page .contents-count {
  margin: -0.6em 0 1.6em 0;
  font-size: 0.8em;
  letter-spacing: 0.08em;
  color: #8a6a45;
  text-indent: 0;
}

.toc-list {
  margin: 0;
  padding: 0;
  list-style: none;
}

.toc-list li {
  margin: 0;
  padding: 0.42em 0;
  border-bottom: 1px solid #efe8df;
  font-size: 0.98em;
  line-height: 1.4;
}

.toc-list a {
  color: #1b1b1b;
  text-decoration: none;
}

.block {
  margin: 1.7em 0;
  padding: 0.85em 1.1em;
  background-color: #faf7f2;
  border-left: 3px solid #b08a5a;
  font-size: 0.94em;
  color: #3a3a3a;
  text-align: left;
}

.block .block-title {
  margin: 0 0 0.5em 0;
  font-size: 0.8em;
  font-weight: bold;
  letter-spacing: 0.09em;
  text-transform: uppercase;
  color: #8a6a45;
}

.block p { margin-bottom: 0.6em; }
.block p:last-child { margin-bottom: 0; }
.block blockquote { margin: 0; padding: 0; border: 0; font-style: normal; }

hr {
  width: 28%;
  margin: 2em auto;
  border: 0;
  border-top: 1px solid #c9b79f;
}

img {
  max-width: 100%;
  height: auto;
}

table {
  border-collapse: collapse;
  margin: 1.2em auto;
  max-width: 100%;
  font-size: 0.95em;
}

th, td {
  border: 1px solid #cccccc;
  padding: 0.35em 0.6em;
  vertical-align: top;
}

ul, ol { margin: 0.6em 0 1em 1.3em; padding: 0; }
li { margin-bottom: 0.35em; }

/* ---------- 封面 ---------- */

body.cover {
  margin: 0;
  padding: 0;
  background: #111111;
  text-align: center;
}

.cover-svg {
  margin: 0;
  padding: 0;
}

/* ---------- 标题页 ---------- */

body.titlepage { text-align: left; }

.titlepage {
  margin-top: 6%;
}

.kicker {
  margin: 0 0 2.2em 0;
  font-size: 0.72em;
  letter-spacing: 0.28em;
  text-transform: uppercase;
  color: #8a6a45;
}

.fandom {
  margin: 0 0 0.4em 0;
  font-size: 0.92em;
  letter-spacing: 0.06em;
  text-transform: uppercase;
  color: #6b6b6b;
}

.book-title {
  margin: 0.25em 0 0.55em 0;
  padding: 0;
  border: 0;
  font-size: 2em;
  line-height: 1.28;
  color: #1a1a1a;
}

.byline {
  margin: 0;
  font-size: 1.08em;
  color: #333333;
}

.series {
  margin: 0.8em 0 0 0;
  font-style: italic;
  color: #666666;
}

.titlepage-rule {
  width: 4em;
  margin: 1.6em 0;
  border: 0;
  border-top: 2px solid #9b2c2c;
}

.section-title {
  margin: 1.9em 0 0.6em 0;
  padding: 0;
  border: 0;
  font-size: 0.85em;
  font-weight: bold;
  letter-spacing: 0.1em;
  text-transform: uppercase;
  color: #8a6a45;
}

dl.work-meta { margin: 0; }
dl.work-meta dt {
  margin-top: 0.9em;
  font-size: 0.78em;
  font-weight: bold;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: #8a6a45;
}
dl.work-meta dd {
  margin: 0.25em 0 0 0;
  color: #2a2a2a;
}
.tags { margin: 0; color: #2a2a2a; }

.stat-line { margin: 0 0 0.35em 0; }
.stat-label { color: #8a6a45; }

.source {
  margin-top: 2.6em;
  padding-top: 0.9em;
  border-top: 1px solid #e2dbd1;
  font-size: 0.78em;
  line-height: 1.5;
  color: #777777;
  text-align: left;
  word-break: break-all;
}
"""


def xhtml_page(title: str, body: str, *, css_href: str, lang: str, body_class: str = "", extra_head: str = "") -> str:
    return f"""<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="{esc_attr(lang)}" lang="{esc_attr(lang)}">
<head>
<meta charset="utf-8"/>
<title>{esc(title)}</title>
<link rel="stylesheet" type="text/css" href="{esc_attr(css_href)}"/>
{extra_head}
</head>
<body class="{esc_attr(body_class)}">
{body}
</body>
</html>
"""


def render_contents(work: Work) -> str:
    parts = ['<section class="contents-page" id="contents" epub:type="frontmatter">']
    parts.append('<h1 class="section-title">目录 · Contents</h1>')
    parts.append(f'<p class="contents-count">{len(work.chapters)} chapter(s)</p>')
    parts.append('<ol class="toc-list">')
    for chapter in work.chapters:
        parts.append(
            f'<li><a href="chapter{chapter.number:03d}.xhtml">{esc(chapter.label)}</a></li>'
        )
    parts.append("</ol>")
    parts.append("</section>")
    return "\n".join(parts)


def render_titlepage(work: Work) -> str:
    fandom = work.fandom
    parts = ['<section class="titlepage" epub:type="frontmatter">']
    parts.append('<p class="kicker">Archive of Our Own</p>')
    if fandom:
        parts.append(f'<p class="fandom">{esc(fandom)}</p>')
    parts.append(f'<h1 class="book-title">{esc(work.title)}</h1>')
    authors = []
    for name, href in work.authors:
        if href:
            authors.append(f'<a href="{esc_attr(absolute_url(work.url, href) or href)}">{esc(name)}</a>')
        else:
            authors.append(esc(name))
    parts.append(f'<p class="byline">by {" &amp; ".join(authors) if authors else "Anonymous"}</p>')
    if work.series:
        parts.append(f'<p class="series">{esc(work.series)}</p>')
    parts.append('<hr class="titlepage-rule"/>')
    parts.append("</section>")

    if work.tag_groups:
        parts.append('<section class="work-info">')
        parts.append('<h2 class="section-title">标签 · Tags</h2>')
        parts.append('<dl class="work-meta">')
        for label, values in work.tag_groups:
            parts.append(f"<dt>{esc(label)}</dt>")
            parts.append(f'<dd class="tags">{esc(" · ".join(values))}</dd>')
        parts.append("</dl>")
        parts.append("</section>")

    if work.summary_html:
        parts.append('<section class="work-summary">')
        parts.append('<h2 class="section-title">摘要 · Summary</h2>')
        parts.append(work.summary_html)
        parts.append("</section>")

    if work.notes_html:
        parts.append('<section class="work-notes">')
        parts.append('<h2 class="section-title">作者注释 · Author Notes</h2>')
        parts.append(work.notes_html)
        parts.append("</section>")

    stat_lines = list(work.stats)
    if work.language_name:
        stat_lines.append(("Language", work.language_name))
    if stat_lines:
        parts.append('<section class="work-stats">')
        parts.append('<h2 class="section-title">统计 · Statistics</h2>')
        for label, value in stat_lines:
            parts.append(
                f'<p class="stat-line"><span class="stat-label">{esc(label)}:</span> {esc(value)}</p>'
            )
        parts.append("</section>")

    parts.append('<section class="work-source">')
    parts.append('<h2 class="section-title">来源 · Source</h2>')
    parts.append(
        f'<p class="source">Work: <a href="{esc_attr(work.url)}">{esc(work.url)}</a><br/>'
        f'Downloaded {esc(work.downloaded_at)} · {len(work.chapters)} chapter(s)</p>'
    )
    parts.append("</section>")
    return "\n".join(parts)


def render_chapter(work: Work, chapter: Chapter) -> str:
    total = len(work.chapters)
    parts = [f'<section class="chapter" id="chapter-{chapter.number}" epub:type="chapter">']
    parts.append(f'<h1 class="chapter-title">{esc(chapter.label)}</h1>')
    if chapter.summary_html:
        parts.append('<div class="block chapter-summary">')
        parts.append('<h2 class="block-title">本章摘要 · Chapter Summary</h2>')
        parts.append(chapter.summary_html)
        parts.append("</div>")
    if chapter.notes_html:
        parts.append('<div class="block chapter-notes">')
        parts.append('<h2 class="block-title">本章注释 · Chapter Notes</h2>')
        parts.append(chapter.notes_html)
        parts.append("</div>")
    parts.append('<div class="chapter-body userstuff">')
    parts.append(chapter.body_html or "<p></p>")
    parts.append("</div>")
    if chapter.endnotes_html:
        anchor = ""
        if chapter.endnotes_anchor:
            anchor = f' id="c{chapter.number:03d}-{esc_attr(chapter.endnotes_anchor)}"'
        parts.append(f'<div class="block chapter-endnotes"{anchor}>')
        parts.append('<h2 class="block-title">章末注释 · Chapter End Notes</h2>')
        parts.append(chapter.endnotes_html)
        parts.append("</div>")
    parts.append(render_pager(work, chapter, total))
    parts.append("</section>")
    return "\n".join(parts)


def render_afterword(work: Work) -> str:
    parts = ['<section class="chapter afterword" id="afterword" epub:type="afterword">']
    parts.append('<h1 class="chapter-title">后记 · Afterword</h1>')
    parts.append('<div class="chapter-body userstuff">')
    parts.append(work.afterword_html or "<p></p>")
    parts.append("</div>")
    pager = ['<div class="pager">']
    if work.chapters:
        last = work.chapters[-1]
        pager.append(
            f'<a class="pager-prev" href="chapter{last.number:03d}.xhtml">← 上一章</a>'
        )
    pager.append('<a class="pager-toc" href="contents.xhtml">目录</a>')
    pager.append("</div>")
    parts.append("".join(pager))
    parts.append("</section>")
    return "\n".join(parts)


def render_pager(work: Work, chapter: Chapter, total: int) -> str:
    items: list[str] = []
    if chapter.number > 1:
        prev = work.chapters[chapter.number - 2]
        items.append(
            f'<a class="pager-prev" href="chapter{prev.number:03d}.xhtml">← 上一章</a>'
        )
    items.append('<a class="pager-toc" href="contents.xhtml">目录</a>')
    if chapter.number < total:
        nxt = work.chapters[chapter.number]
        items.append(
            f'<a class="pager-next" href="chapter{nxt.number:03d}.xhtml">下一章 →</a>'
        )
    return '<div class="pager">' + "".join(items) + "</div>"


def cover_page_xhtml() -> str:
    body = """<div class="cover-svg">
<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" version="1.1"
     width="100%" height="100%" viewBox="0 0 1200 1800" preserveAspectRatio="xMidYMid meet">
  <image width="1200" height="1800" xlink:href="../images/cover.png"/>
</svg>
</div>"""
    return xhtml_page(
        "Cover",
        body,
        css_href="../css/style.css",
        lang="en",
        body_class="cover",
        extra_head='<meta name="viewport" content="width=1200, height=1800"/>',
    )


def build_nav(
    work: Work,
    entries: list[tuple[str, str]],
    *,
    has_cover: bool,
    body_href: str,
    afterword_href: str = "",
) -> str:
    items = "\n".join(f'      <li><a href="{esc_attr(href)}">{esc(label)}</a></li>' for href, label in entries)
    landmarks = ['      <li><a epub:type="toc" href="nav.xhtml#toc">目录 · Contents</a></li>']
    if has_cover:
        landmarks.insert(0, '      <li><a epub:type="cover" href="text/cover.xhtml">封面 · Cover</a></li>')
    landmarks.append(
        f'      <li><a epub:type="bodymatter" href="{esc_attr(body_href)}">正文开始 · Start of Content</a></li>'
    )
    if afterword_href:
        landmarks.append(
            f'      <li><a epub:type="afterword" href="{esc_attr(afterword_href)}">后记 · Afterword</a></li>'
        )
    body = f"""<nav epub:type="toc" id="toc">
    <h1>目录 · Contents</h1>
    <ol>
{items}
    </ol>
  </nav>
  <nav epub:type="landmarks" id="landmarks" hidden="hidden">
    <h2>导航 · Landmarks</h2>
    <ol>
{chr(10).join(landmarks)}
    </ol>
  </nav>"""
    return xhtml_page(
        f"{work.title} — Contents",
        body,
        css_href="css/style.css",
        lang=work.lang,
    )


def build_ncx(work: Work, entries: list[tuple[str, str]], uid: str) -> str:
    points = []
    for index, (href, label) in enumerate(entries, start=1):
        points.append(
            f"""    <navPoint id="navpoint-{index}" playOrder="{index}">
      <navLabel><text>{esc(label)}</text></navLabel>
      <content src="{esc_attr(href)}"/>
    </navPoint>"""
        )
    return f"""<?xml version="1.0" encoding="utf-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1" xml:lang="{esc_attr(work.lang)}">
  <head>
    <meta name="dtb:uid" content="{esc_attr(uid)}"/>
    <meta name="dtb:depth" content="1"/>
    <meta name="dtb:totalPageCount" content="0"/>
    <meta name="dtb:maxPageNumber" content="0"/>
  </head>
  <docTitle><text>{esc(work.title)}</text></docTitle>
  <docAuthor><text>{esc(work.author_text)}</text></docAuthor>
  <navMap>
{chr(10).join(points)}
  </navMap>
</ncx>
"""


def build_opf(
    work: Work,
    *,
    uid: str,
    modified: str,
    manifest: list[tuple[str, str, str, str]],
    spine: list[str],
    has_cover: bool,
) -> str:
    metadata = [
        f'    <dc:identifier id="bookid">{esc(uid)}</dc:identifier>',
        f"    <dc:title>{esc(work.title)}</dc:title>",
    ]
    for name, _ in work.authors:
        metadata.append(f"    <dc:creator>{esc(name)}</dc:creator>")
    if not work.authors:
        metadata.append("    <dc:creator>Anonymous</dc:creator>")
    metadata.append(f"    <dc:language>{esc(work.lang)}</dc:language>")
    metadata.append(f'    <dc:source>{esc(work.url)}</dc:source>')
    published = next((value for label, value in work.stats if label.lower().startswith("published")), "")
    if published:
        metadata.append(f"    <dc:date>{esc(published)}</dc:date>")
    summary_text = norm_space(re.sub(r"<[^>]+>", " ", work.summary_html))
    if summary_text:
        metadata.append(f"    <dc:description>{esc(summary_text)}</dc:description>")
    seen: set[str] = set()
    for _, values in work.tag_groups:
        for value in values:
            if value not in seen:
                seen.add(value)
                metadata.append(f"    <dc:subject>{esc(value)}</dc:subject>")
    metadata.append(f'    <meta property="dcterms:modified">{esc(modified)}</meta>')

    match = re.match(r"^Part\s+(\d+)\s+of\s+(.+)$", norm_space(work.series), re.I)
    if match:
        metadata.append('    <meta property="belongs-to-collection" id="series">'
                        f"{esc(match.group(2))}</meta>")
        metadata.append('    <meta refines="#series" property="collection-type">series</meta>')
        metadata.append(f'    <meta refines="#series" property="group-position">{esc(match.group(1))}</meta>')

    manifest_xml = "\n".join(
        f'    <item id="{esc_attr(item_id)}" href="{esc_attr(href)}" '
        f'media-type="{esc_attr(media_type)}"{f" properties={chr(34)}{properties}{chr(34)}" if properties else ""}/>'
        for item_id, href, media_type, properties in manifest
    )
    spine_xml = "\n".join(f'    <itemref idref="{esc_attr(item_id)}"/>' for item_id in spine)

    guide = []
    if has_cover:
        guide.append('    <reference type="cover" title="Cover" href="text/cover.xhtml"/>')
    guide.append('    <reference type="toc" title="Contents" href="nav.xhtml"/>')
    guide.append('    <reference type="text" title="Beginning" href="text/titlepage.xhtml"/>')

    return f"""<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" xml:lang="{esc_attr(work.lang)}">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
{chr(10).join(metadata)}
  </metadata>
  <manifest>
{manifest_xml}
  </manifest>
  <spine toc="ncx">
{spine_xml}
  </spine>
  <guide>
{chr(10).join(guide)}
  </guide>
</package>
"""


def container_xml() -> str:
    return """<?xml version="1.0" encoding="utf-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""


def write_epub(path: Path, files: dict[str, bytes]) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with zipfile.ZipFile(tmp_path, "w") as archive:
        info = zipfile.ZipInfo("mimetype")
        info.compress_type = zipfile.ZIP_STORED
        info.external_attr = 0o644 << 16
        archive.writestr(info, "application/epub+zip")
        for name, data in files.items():
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, data)
    os.replace(tmp_path, path)


def build_epub(work: Work, output_path: Path, *, cover: bool = True) -> Path:
    uid = f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, work.url)}"
    modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    cover_png: bytes | None = None
    if cover:
        cover_png = make_cover(work)
        if cover_png is None:
            print("  ! 未能生成封面（Pillow 不可用），将跳过封面。")

    files: dict[str, bytes] = {}
    files["META-INF/container.xml"] = container_xml().encode("utf-8")
    style = CSS
    extra_css = sanitize_source_css(work.extra_css)
    if extra_css:
        style = f"{CSS.rstrip()}\n\n/* 源文件样式（作品 workskin） */\n{extra_css}\n"
    files["OEBPS/css/style.css"] = style.encode("utf-8")

    manifest: list[tuple[str, str, str, str]] = [
        ("nav", "nav.xhtml", "application/xhtml+xml", "nav"),
        ("ncx", "toc.ncx", "application/x-dtbncx+xml", ""),
        ("css", "css/style.css", "text/css", ""),
    ]

    spine: list[str] = []
    entries: list[tuple[str, str]] = []

    if cover_png:
        files["OEBPS/images/cover.png"] = cover_png
        files["OEBPS/text/cover.xhtml"] = cover_page_xhtml().encode("utf-8")
        manifest.append(("cover-image", "images/cover.png", "image/png", "cover-image"))
        manifest.append(("cover", "text/cover.xhtml", "application/xhtml+xml", "svg"))
        spine.append("cover")

    titlepage = xhtml_page(
        work.title,
        render_titlepage(work),
        css_href="../css/style.css",
        lang=work.lang,
        body_class="titlepage",
    )
    files["OEBPS/text/titlepage.xhtml"] = titlepage.encode("utf-8")
    manifest.append(("titlepage", "text/titlepage.xhtml", "application/xhtml+xml", ""))
    spine.append("titlepage")
    entries.append(("text/titlepage.xhtml", "作品信息 · Title Page"))

    contents = xhtml_page(
        f"{work.title} — Contents",
        render_contents(work),
        css_href="../css/style.css",
        lang=work.lang,
        body_class="contents",
    )
    files["OEBPS/text/contents.xhtml"] = contents.encode("utf-8")
    manifest.append(("contents", "text/contents.xhtml", "application/xhtml+xml", ""))
    spine.append("contents")
    entries.append(("text/contents.xhtml", "目录 · Contents"))

    first_chapter_href = "text/contents.xhtml"
    for chapter in work.chapters:
        file_name = f"chapter{chapter.number:03d}.xhtml"
        href = f"text/{file_name}"
        if chapter.number == 1:
            first_chapter_href = href
        content = xhtml_page(
            f"{work.title} — {chapter.label}",
            render_chapter(work, chapter),
            css_href="../css/style.css",
            lang=work.lang,
            body_class="chapter",
        )
        files[f"OEBPS/{href}"] = content.encode("utf-8")
        item_id = f"ch{chapter.number:03d}"
        manifest.append((item_id, href, "application/xhtml+xml", ""))
        spine.append(item_id)
        entries.append((href, chapter.label))

    image_files: list[tuple[str, str, bytes]] = getattr(work, "image_files", [])
    for index, (name, media_type, data) in enumerate(image_files, start=1):
        href = f"images/{name}"
        files[f"OEBPS/{href}"] = data
        manifest.append((f"img{index:03d}", href, media_type, ""))

    afterword_href = ""
    if work.afterword_html:
        afterword_href = "text/afterword.xhtml"
        content = xhtml_page(
            f"{work.title} — 后记",
            render_afterword(work),
            css_href="../css/style.css",
            lang=work.lang,
            body_class="chapter",
        )
        files[f"OEBPS/{afterword_href}"] = content.encode("utf-8")
        manifest.append(("afterword", afterword_href, "application/xhtml+xml", "afterword"))
        spine.append("afterword")
        entries.append((afterword_href, "后记 · Afterword"))

    has_cover = bool(cover_png)
    files["OEBPS/nav.xhtml"] = build_nav(
        work,
        entries,
        has_cover=has_cover,
        body_href=first_chapter_href,
        afterword_href=afterword_href,
    ).encode("utf-8")
    files["OEBPS/toc.ncx"] = build_ncx(work, entries, uid).encode("utf-8")
    files["OEBPS/content.opf"] = build_opf(
        work,
        uid=uid,
        modified=modified,
        manifest=manifest,
        spine=spine,
        has_cover=bool(cover_png),
    ).encode("utf-8")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    write_epub(output_path, files)
    return output_path


# --------------------------------------------------------------------------- #
# 封面
# --------------------------------------------------------------------------- #

FONT_CANDIDATES = [
    r"C:\Windows\Fonts\georgiab.ttf",
    r"C:\Windows\Fonts\georgia.ttf",
    r"C:\Windows\Fonts\timesbd.ttf",
    r"C:\Windows\Fonts\cambriab.ttf",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\msyh.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Georgia Bold.ttf",
]
CJK_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/System/Library/Fonts/PingFang.ttc",
]


def _load_font(size: int, cjk: bool = False):
    from PIL import ImageFont

    for path in (CJK_FONT_CANDIDATES if cjk else FONT_CANDIDATES) + FONT_CANDIDATES:
        if path and os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _wrap_text(text: str, font, max_width: int, draw) -> list[str]:
    tokens = list(text) if re.search(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]", text) else text.split()
    lines: list[str] = []
    current = ""
    for token in tokens:
        candidate = token if not current else (current + ("" if token in "，。！？；：、）》」』" else " ") + token)
        if not current:
            candidate = token
        if draw.textlength(candidate, font=font) <= max_width:
            current = candidate
            continue
        if current:
            lines.append(current)
        if draw.textlength(token, font=font) > max_width:
            for char in token:
                if current and draw.textlength(current + char, font=font) > max_width:
                    lines.append(current)
                    current = char
                else:
                    current += char
        else:
            current = token
    if current:
        lines.append(current)
    return lines or [""]


def make_cover(work: Work) -> bytes | None:
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None

    width, height = 1200, 1800
    image = Image.new("RGB", (width, height), (18, 22, 30))
    draw = ImageDraw.Draw(image)

    top = (30, 36, 48)
    bottom = (12, 14, 19)
    for y in range(height):
        ratio = y / (height - 1)
        color = tuple(int(top[i] + (bottom[i] - top[i]) * ratio) for i in range(3))
        draw.line([(0, y), (width, y)], fill=color)

    accent = (176, 64, 64)
    cream = (242, 236, 226)
    muted = (168, 170, 178)

    draw.rectangle([(70, 70), (width - 70, height - 70)], outline=(78, 84, 98), width=2)
    draw.rectangle([(86, 86), (width - 86, height - 86)], outline=(44, 50, 62), width=1)

    has_cjk = bool(re.search(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]", work.title + work.author_text))
    small_font = _load_font(26, cjk=has_cjk)
    kicker = "A R C H I V E   O F   O U R   O W N"
    draw.text((width / 2, 190), kicker, font=small_font, fill=accent, anchor="mm")

    max_text_width = width - 260
    title = work.title.strip() or "Untitled"
    chosen = None
    for size in range(112, 40, -6):
        font = _load_font(size, cjk=has_cjk)
        lines = _wrap_text(title, font, max_text_width, draw)
        line_height = int(size * 1.28)
        if len(lines) * line_height <= 640 and all(
            draw.textlength(line, font=font) <= max_text_width for line in lines
        ):
            chosen = (font, lines, line_height)
            break
    if chosen is None:
        font = _load_font(44, cjk=has_cjk)
        chosen = (font, _wrap_text(title, font, max_text_width, draw), 58)
    font, lines, line_height = chosen
    total_height = len(lines) * line_height
    start_y = 760 - total_height / 2
    for index, line in enumerate(lines):
        draw.text((width / 2, start_y + index * line_height + line_height / 2), line, font=font, fill=cream, anchor="mm")

    rule_y = start_y + total_height + 70
    draw.line([(width / 2 - 90, rule_y), (width / 2 + 90, rule_y)], fill=accent, width=3)

    author_font = _load_font(42, cjk=has_cjk)
    author_lines = _wrap_text(work.author_text, author_font, max_text_width, draw)
    author_y = rule_y + 70
    for index, line in enumerate(author_lines):
        draw.text((width / 2, author_y + index * 56), line, font=author_font, fill=(214, 210, 202), anchor="mm")

    if work.fandom:
        fandom_font = _load_font(24, cjk=has_cjk)
        fandom_lines = _wrap_text(work.fandom, fandom_font, max_text_width, draw)
        fandom_y = height - 190 - (len(fandom_lines) - 1) * 34
        for index, line in enumerate(fandom_lines):
            draw.text((width / 2, fandom_y + index * 34), line, font=fandom_font, fill=muted, anchor="mm")

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


# --------------------------------------------------------------------------- #
# 命令行
# --------------------------------------------------------------------------- #

def safe_filename(name: str, limit: int = 120) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = "AO3_work"
    if re.fullmatch(r"(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\..*)?", name, re.I):
        name = "_" + name
    return name[:limit].rstrip(" .")


def unique_path(directory: Path, base: str, suffix: str = ".epub") -> Path:
    candidate = directory / f"{base}{suffix}"
    index = 2
    while candidate.exists():
        candidate = directory / f"{base} ({index}){suffix}"
        index += 1
    return candidate


def read_cookie(args: argparse.Namespace) -> str | None:
    if args.cookie:
        return args.cookie
    env_cookie = os.environ.get("AO3_COOKIE")
    if env_cookie:
        return env_cookie
    cookie_file = Path(args.cookie_file) if args.cookie_file else Path("cookie.txt")
    if cookie_file.exists():
        return cookie_file.read_text(encoding="utf-8").strip()
    return None


def url_from_html(page: str) -> str:
    doc = lhtml.fromstring(page)
    for xpath in (
        '//link[@rel="canonical"]/@href',
        '//meta[@property="og:url"]/@content',
        '//meta[@name="twitter:url"]/@content',
        '//div[@id="preface"]//p[contains(@class,"message")]//a[contains(@href,"/works/")]/@href',
    ):
        value = first(doc.xpath(xpath))
        if value and re.search(r"/works/\d+", value):
            return normalize_work_url(value)
    return ""


def resolve_local_url(path: Path, page: str, explicit: str = "") -> str:
    """确定本地 HTML 对应的作品链接；确实找不到时退回一个占位 URN。"""
    raw = (explicit or "").strip() or url_from_html(page)
    if raw:
        try:
            return normalize_work_url(raw)
        except ValueError:
            pass
    return f"urn:local:{safe_filename(path.stem, 80)}"


def work_from_html_file(
    path: Path, explicit_url: str, options: argparse.Namespace, fetcher: Fetcher
) -> Work:
    page = path.read_text(encoding="utf-8", errors="replace")
    url = resolve_local_url(path, page, explicit_url)
    download_style = is_download_page(page)
    kind = "AO3 下载版 HTML" if download_style else "浏览器保存的作品页"
    print(f"[*] 从本地 HTML 解析（{kind}）: {path}")

    if download_style:
        work = parse_download_page(page, url)
        work.chapters = parse_download_chapters(page)
    else:
        work = parse_work_page(page, url)
        parsed = parse_chapters(page)
        if not parsed:
            raise FetchError(
                "未能从页面中找到章节内容：既不是 AO3「Download → HTML」单文件，"
                "也不是完整的作品页。"
            )
        work.chapters = resolve_chapters(fetcher, work, parsed, url)

    print(f"    标题: {work.title}")
    print(f"    作者: {work.author_text}")
    total = len(work.chapters)
    if not total:
        raise FetchError("未能从页面中找到章节内容。")
    for index, chapter in enumerate(work.chapters, start=1):
        chapter.number = index
        if not chapter.label:
            chapter.label = chapter_label(chapter, work, total)
    if work.expected_total and work.expected_total > total:
        print(f"  ! 页面里只有 {total} 章，作品信息显示共 {work.expected_total} 章。")
    print(f"[*] 共 {total} 章")

    images = ImageCollector(fetcher, work.url, enabled=not options.no_images)
    render_work(work, images, work.url)
    return work


def render_work(work: Work, images: ImageCollector, base_url: str) -> None:
    """把解析出的 DOM 渲染成 XHTML 片段。"""
    total = len(work.chapters)
    for chapter in work.chapters:
        print(f"  处理章节 {chapter.number}/{total}: {chapter.label}")
        prefix = f"c{chapter.number:03d}"
        # 同一章的正文 / 章前注释 / 章末注释共用一份 id 映射，片内锚点才不会断
        ids = collect_ids(
            chapter.body_el, chapter.summary_el, chapter.notes_el, chapter.endnotes_el
        )
        if chapter.endnotes_anchor:
            ids.add(chapter.endnotes_anchor)
        chapter.body_html = render_body(
            chapter.body_el, base_url, images, prefix=prefix, ids=ids
        )
        chapter.summary_html = render_module(
            chapter.summary_el, base_url, images, prefix=prefix, ids=ids
        )
        chapter.notes_html = render_module(
            chapter.notes_el, base_url, images, prefix=prefix, ids=ids
        )
        chapter.endnotes_html = render_module(
            chapter.endnotes_el, base_url, images, prefix=prefix, ids=ids
        )
        chapter.body_el = chapter.summary_el = chapter.notes_el = chapter.endnotes_el = None

    for attribute, prefix in (
        ("summary_html", "meta"),
        ("notes_html", "meta"),
        ("afterword_html", "after"),
    ):
        value = getattr(work, attribute)
        if value:
            fragment = lhtml.fromstring(f"<div>{value}</div>")
            setattr(work, attribute, render_module(fragment, base_url, images, prefix=prefix))
    work.image_files = images.files


def collect_ids(*elements: Any) -> set[str]:
    found: set[str] = set()
    for element in elements:
        if element is None:
            continue
        for node in element.iter():
            if isinstance(node.tag, str):
                ident = node.get("id")
                if ident:
                    found.add(ident)
    return found


def run(args: argparse.Namespace) -> int:
    cookie = read_cookie(args)
    fetcher = Fetcher(
        cookie=cookie,
        delay=args.delay,
        timeout=args.timeout,
        user_agent=args.user_agent,
        debug_dir=args.debug_dir,
        retries=args.retries,
    )
    output_dir = Path(args.output)
    failures = 0

    local_jobs: list[tuple[Path, str]] = []
    remote_inputs: list[str] = []
    if args.from_html:
        for match in sorted(glob.glob(args.from_html)) or [args.from_html]:
            local_jobs.append((Path(match), ""))
    for raw in args.urls:
        if re.match(r"^https?://", raw, re.I) or not LOCAL_HTML_RE.search(raw):
            remote_inputs.append(raw)
        else:
            # Windows 下 PowerShell 不会替原生程序展开通配符，这里自己展开
            matches = sorted(glob.glob(raw)) if any(ch in raw for ch in "*?[") else []
            local_jobs.extend((Path(match), "") for match in matches or [raw])

    # 本地文件不存在时不要退化成「无法识别的作品链接」，直接报文件缺失
    missing: list[Path] = []
    existing: list[tuple[Path, str]] = []
    for path, explicit in local_jobs:
        if path.is_file():
            existing.append((path, explicit))
        else:
            missing.append(path)
    local_jobs = existing

    if not local_jobs and not remote_inputs and not missing:
        print("[x] 请提供 AO3 作品链接、work id，或本地 HTML 文件。", file=sys.stderr)
        return 1

    failures += len(missing)
    for path in missing:
        print(f"[x] 文件不存在: {path}", file=sys.stderr)
        hint = output_dir / path.name
        if hint.is_file():
            print(f'    → 在 {hint} 找到同名文件，改用：python ao3_epub.py "{hint}"', file=sys.stderr)

    works: list[Work] = []
    for index, (path, explicit) in enumerate(local_jobs):
        # --from-html 时第一个位置参数就是该文件的作品链接
        if not explicit and args.from_html and index == 0 and remote_inputs:
            explicit = remote_inputs.pop(0)
        try:
            works.append(work_from_html_file(path, explicit, args, fetcher))
        except BlockedError:
            raise
        except (FetchError, ValueError, OSError) as exc:
            failures += 1
            print(f"[x] {path}: {exc}", file=sys.stderr)

    for raw_url in remote_inputs:
        try:
            works.append(download_work(raw_url, args, fetcher))
        except BlockedError:
            raise
        except (FetchError, ValueError) as exc:
            failures += 1
            print(f"[x] {raw_url}: {exc}", file=sys.stderr)

    for work in works:
        base = f"{safe_filename(work.title)} - {safe_filename(work.author_text)}"
        if args.overwrite:
            output_path = output_dir / f"{base}.epub"
        else:
            output_path = unique_path(output_dir, base)
        try:
            build_epub(work, output_path, cover=not args.no_cover)
        except OSError as exc:
            failures += 1
            print(f"[x] 写入失败 {output_path}: {exc}", file=sys.stderr)
            continue
        print(f"[√] 已生成: {output_path.resolve()}")

    return 1 if failures else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ao3_epub.py",
        description=(
            "把 AO3 作品转换为 EPUB 3 电子书（保留标签、注释、原始排版与章节目录）。"
            "支持在线抓取，也支持直接转换本地 HTML 文件"
            "（AO3「Download → HTML」单文件或浏览器另存的作品页）。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""示例:
  python ao3_epub.py https://archiveofourown.org/works/22024633
  python ao3_epub.py 22024633 -o D:\\Books
  python ao3_epub.py 22024633 --cookie "_otwarchive_session=..."
  python ao3_epub.py Undefined_Variable.html
  python ao3_epub.py downloads\\*.html -o D:\\Books
  python ao3_epub.py --from-html saved.html 22024633
""",
    )
    parser.add_argument(
        "urls",
        nargs="*",
        help="作品链接 / work id，或本地 .html 文件路径（可多个，可混用）",
    )
    parser.add_argument("-o", "--output", default="downloads", help="输出目录（默认 downloads）")
    parser.add_argument("--cookie", help='登录 Cookie，例如 "_otwarchive_session=...; view_adult=true"')
    parser.add_argument("--cookie-file", default="cookie.txt", help="Cookie 文件路径（默认 cookie.txt）")
    parser.add_argument("--delay", type=float, default=DEFAULT_DELAY, help="请求间隔秒数（默认 1.2）")
    parser.add_argument(
        "--retries",
        type=int,
        default=DEFAULT_RETRIES,
        help=f"单个请求最多尝试次数（默认 {DEFAULT_RETRIES}）",
    )
    parser.add_argument("--timeout", type=float, default=60, help="单次请求超时秒数（默认 60）")
    parser.add_argument("--user-agent", default=DEFAULT_UA, help="自定义 User-Agent")
    parser.add_argument("--no-images", action="store_true", help="不下载正文图片，保留远程链接")
    parser.add_argument("--no-cover", action="store_true", help="不生成封面")
    parser.add_argument("--overwrite", action="store_true", help="同名文件直接覆盖（默认自动改名）")
    parser.add_argument(
        "--from-html",
        help=(
            "从本地 HTML 构建（被 Cloudflare 拦截、或想直接转换 AO3 下载版 HTML 时用）；"
            "会自动识别格式"
        ),
    )
    parser.add_argument("--debug-dir", help="保存抓取到的原始 HTML，便于排查")
    return parser



def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace", line_buffering=True)
            except Exception:
                pass
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return run(args)
    except KeyboardInterrupt:
        print("\n[!] 已取消。", file=sys.stderr)
        return 130
    except BlockedError as exc:
        print(f"[x] {exc}", file=sys.stderr)
        return 2
    except FetchError as exc:
        print(f"[x] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
