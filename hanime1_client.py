"""Hanime1 站点抓取与解析。

只做两件事：
1. 抓作者搜索结果页（`/search?query=[作者]&sort=最新上市&page=N`）并解析成 `HanimeWork`；
2. 抓单个作品详情页（`/watch?v=ID`）补全精确日期与标签。

解析逻辑和数据模型与 IwaratownX 项目的
`search_engine.py` / `models/video.py` 保持同一套选择器，但去掉了 GUI / 缓存 /
下载依赖，改成可独立测试的纯函数，并补上了 IwaratownX 没用的
`span.subtitle-time`（相对发布时间）字段。

注意：本机直连 hanime1.me 会超时，必须走本机 Clash 代理（默认 127.0.0.1:7890）。
"""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger("astrbot")

BASE_URL = "https://hanime1.me"
SEARCH_PATH = "/search"
WATCH_PATH = "/watch"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)

# 卡片里「• 5天前」这类相对时间
_REL_PATTERN = re.compile(
    r"(\d+(?:\.\d+)?)?\s*(半)?\s*"
    r"(秒|分鐘|分钟|分|小時|小时|時|天|日|週|周|星期|個月|个月|月|年)\s*前"
)
# 不带「前」字的固定说法
_REL_FIXED = {
    "剛剛": 0,
    "刚刚": 0,
    "just now": 0,
    "半小時前": 0.5 / 24,
    "半小时前": 0.5 / 24,
    "上週": 7,
    "上周": 7,
    "上個星期": 7,
    "上个星期": 7,
    "上個月": 30,
    "上个月": 30,
    "昨天": 1,
    "前天": 2,
}
_DATE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}")
_VID_PATTERN = re.compile(r"[?&]v=(\d+)")
_BRACKET_PATTERN = re.compile(r"^\s*\[([^\]]+)\]\s*")


class Hanime1Error(RuntimeError):
    """抓取 hanime1 失败（HTTP 非 200、Cloudflare 拦截、网络异常等）。

    `retryable` 决定 `_request` 要不要再试：403/404 这类重试也没用的直接放弃。
    """

    def __init__(self, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass
class HanimeWork:
    """一条作品记录（搜索页能拿到的全部字段 + 详情页补全字段）。"""

    url: str
    vid: str = ""
    author: str = ""  # 站点上显示的作者（方括号里的或 subtitle 链接文本）
    title: str = ""  # 去掉 [作者] 前缀后的标题
    raw_title: str = ""  # 原始标题，形如 "[PastaPaprika] xxx"
    duration: str = ""  # "07:00"
    views: int = 0
    relative: str = ""  # "5天前"
    published_at: str = ""  # "2026-11-17"（可能是估算值）
    published_exact: bool = False
    tags: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# 解析：搜索列表
# --------------------------------------------------------------------------- #
def parse_view_count(text: str) -> int:
    """把 "38.6萬次" / "1.2億次" / "1,234次" / "58" 解析成整数。"""
    if not text:
        return 0
    cleaned = str(text).replace(",", "").replace("，", "").strip()
    match = re.search(r"(\d+(?:\.\d+)?)\s*([萬万億亿])?", cleaned)
    if not match:
        return 0
    try:
        number = float(match.group(1))
    except ValueError:
        return 0
    unit = match.group(2)
    if unit in ("萬", "万"):
        number *= 10000
    elif unit in ("億", "亿"):
        number *= 100000000
    return int(number)


def parse_relative_time(text: str, now: datetime | None = None) -> datetime | None:
    """把「• 5天前」「• 1個月前」「• 半小時前」「• 剛剛」解析成绝对时间。

    站点只给相对时间，所以这是**估算值**（月按 30 天、年按 365 天算）。
    """
    if not text:
        return None
    now = now or datetime.now()
    raw = str(text).strip().lstrip("•·").strip()
    if not raw:
        return None
    if raw in _REL_FIXED:
        days = _REL_FIXED[raw]
        if days == 0:
            return now
        return now - timedelta(days=days)
    match = _REL_PATTERN.search(raw)
    if not match:
        return None
    amount_text, half, unit = match.group(1), match.group(2), match.group(3)
    try:
        amount = float(amount_text) if amount_text else 0.5
    except ValueError:
        return None
    if half and not amount_text:
        amount = 0.5
    if unit == "秒":
        delta = timedelta(seconds=amount)
    elif unit in ("分鐘", "分钟", "分"):
        delta = timedelta(minutes=amount)
    elif unit in ("小時", "小时", "時"):
        delta = timedelta(hours=amount)
    elif unit in ("天", "日"):
        delta = timedelta(days=amount)
    elif unit in ("週", "周", "星期"):
        delta = timedelta(weeks=amount)
    elif unit in ("個月", "个月", "月"):
        delta = timedelta(days=30 * amount)
    else:  # 年
        delta = timedelta(days=365 * amount)
    return now - delta


def _norm_author(name: str) -> str:
    # NFKC 把全角括号/字母折成半角，避免「トプ（topu）」和「トプ (topu)」对不上
    text = unicodedata.normalize("NFKC", str(name or ""))
    return re.sub(r"\s+", "", text).casefold()


# 站点偶尔在作者名后追加注释：「小木凳子(Kokiboki)」「トプ (topu)」
_AUTHOR_SUFFIX_SEPARATORS = ("(", "[", "【", "/", "-", "|", "・", "·")


def author_matches(configured: str, *candidates: str) -> bool:
    """作者名匹配：忽略大小写/空白/全半角；只允许「名字 + 括号注释」这种后缀差异。

    不做子串包含 —— 否则 `nakk` 会把 `nakkuru` 的作品算进来（2026-11-22 评审提出）。
    """
    target = _norm_author(configured)
    if not target:
        return False
    for candidate in candidates:
        got = _norm_author(candidate)
        if not got:
            continue
        if got == target:
            return True
        for separator in _AUTHOR_SUFFIX_SEPARATORS:
            sep = _norm_author(separator)
            if got.startswith(target + sep) or target.startswith(got + sep):
                return True
    return False


def _parse_card(container, configured_author: str = "") -> HanimeWork | None:
    """解析一个 `div.video-item-container`；广告卡片返回 None。"""
    raw_title = (container.get("title") or "").strip()
    if not raw_title:
        return None

    link = container.select_one("a.video-link[href]") or container.select_one("a[href]")
    if link is None:
        return None
    href = str(link.get("href") or "").strip()
    if WATCH_PATH not in href:
        return None  # EROLABS 之类的赞助商广告卡片
    url = href if href.startswith("http") else urljoin(BASE_URL, href)
    vid_match = _VID_PATTERN.search(url)
    vid = vid_match.group(1) if vid_match else ""

    subtitle_link = container.select_one("div.subtitle a")
    site_author = subtitle_link.get_text(strip=True) if subtitle_link else ""
    bracket_match = _BRACKET_PATTERN.match(raw_title)
    bracket_author = bracket_match.group(1).strip() if bracket_match else ""

    if configured_author and not author_matches(
        configured_author, bracket_author, site_author
    ):
        return None

    title_node = container.select_one("div.title")
    title = title_node.get_text(strip=True) if title_node else raw_title
    if bracket_author and title.startswith(f"[{bracket_author}]"):
        title = title[len(bracket_author) + 2 :].strip()
    if not title:
        title = raw_title

    duration_node = container.select_one("div.duration")
    duration = duration_node.get_text(strip=True) if duration_node else ""

    views = 0
    for stat in container.select("div.stats-container .stat-item"):
        text = stat.get_text(" ", strip=True)
        if "次" in text:
            views = parse_view_count(text)
            break

    rel_node = container.select_one("span.subtitle-time")
    relative = rel_node.get_text(strip=True).lstrip("•· ").strip() if rel_node else ""
    published_at = ""
    if relative:
        dt = parse_relative_time(relative)
        if dt:
            published_at = dt.strftime("%Y-%m-%d")

    return HanimeWork(
        url=url,
        vid=vid,
        author=site_author or bracket_author,
        title=title,
        raw_title=raw_title,
        duration=duration,
        views=views,
        relative=relative,
        published_at=published_at,
        published_exact=False,
    )


def parse_search_page(
    html: str, configured_author: str = ""
) -> tuple[list[HanimeWork], bool]:
    """解析搜索结果页，返回 (作品列表, 是否还有下一页)。

    「是否还有下一页」优先看分页控件；站点改版把控件弄没了时，用
    「这一页接近满页（≥40 条）」兜底，避免预载入永远只录第 1 页。
    """
    soup = BeautifulSoup(html or "", "html.parser")
    works: list[HanimeWork] = []
    for container in soup.select("div.video-item-container"):
        work = _parse_card(container, configured_author)
        if work:
            works.append(work)
    has_next = bool(
        soup.select_one("ul.pagination a[rel='next']")
        or soup.select_one("ul.pagination a[aria-label='pagination.next']")
    )
    if not has_next:
        has_next = len(works) >= 40
    return works, has_next


# --------------------------------------------------------------------------- #
# 解析：作品详情页
# --------------------------------------------------------------------------- #
def parse_watch_page(html: str) -> dict:
    """从作品详情页提取精确日期、标签、播放量。解析不到的键不返回。"""
    soup = BeautifulSoup(html or "", "html.parser")
    info: dict = {}

    desc = soup.find("div", class_="video-description-panel")
    if desc is not None:
        text = desc.get_text("\n", strip=True)
        match = _DATE_PATTERN.search(text)
        if match:
            info["date"] = match.group(0)
        # "觀看次數：38.6萬次" 在描述面板里
        views_match = re.search(r"觀看次數[：:]\s*([\d.,]+\s*[萬万]?)\s*次", text)
        if views_match:
            info["views"] = parse_view_count(views_match.group(1))

    tags: list[str] = []
    for tag in soup.select(".single-video-tag a"):
        name = tag.get_text(" ", strip=True).lstrip("#").strip()
        if name and name not in tags:
            tags.append(name)
    if tags:
        info["tags"] = tags

    title_node = soup.select_one("h3.video-details-wrapper") or soup.select_one(
        "h3#shareBtn-title"
    )
    if title_node is not None:
        title = title_node.get_text(" ", strip=True)
        if title:
            info["title"] = title

    return info


# --------------------------------------------------------------------------- #
# 客户端
# --------------------------------------------------------------------------- #
class Hanime1Client:
    """带限速/重试/代理回退的异步抓取客户端。"""

    def __init__(
        self,
        proxy: str = "",
        timeout: float = 20.0,
        interval: float = 0.8,
        retries: int = 2,
        user_agent: str = DEFAULT_USER_AGENT,
        fallback_direct: bool = True,
    ) -> None:
        self.proxy = (proxy or "").strip()
        self.timeout = max(5.0, float(timeout or 20.0))
        self.interval = max(0.0, float(interval or 0.0))
        self.retries = max(0, int(retries or 0))
        self.fallback_direct = bool(fallback_direct)
        self.user_agent = user_agent or DEFAULT_USER_AGENT

        self._client: httpx.AsyncClient | None = None
        self._direct_mode = not self.proxy  # 没配代理就等于已经在直连模式
        self._last_request = 0.0

    # -- 生命周期 -----------------------------------------------------------
    async def __aenter__(self) -> "Hanime1Client":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        if self._client is not None:
            try:
                await self._client.aclose()
            except Exception:  # pragma: no cover - 关闭失败无需打扰调用方
                pass
            self._client = None

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
            "Referer": f"{BASE_URL}/",
        }

    def _build_client(self) -> httpx.AsyncClient:
        kwargs: dict = {
            "timeout": httpx.Timeout(self.timeout, connect=min(self.timeout, 15.0)),
            "follow_redirects": True,
            "trust_env": False,  # 只认本插件自己的 proxy 配置，避免被环境代理污染
            "headers": self._headers(),
        }
        if not self._direct_mode and self.proxy:
            kwargs["proxy"] = self.proxy
        return httpx.AsyncClient(**kwargs)

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = self._build_client()
        return self._client

    async def _throttle(self) -> None:
        if self.interval <= 0:
            return
        loop = asyncio.get_running_loop()
        now = loop.time()
        wait = self.interval - (now - self._last_request)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_request = loop.time()

    # -- 请求 ---------------------------------------------------------------
    async def _request(self, path: str, params: dict | None = None) -> str:
        url = path if path.startswith("http") else urljoin(BASE_URL, path)
        # 代理回退要单独留一次机会：retries=0 时也必须能试直连
        attempts = self.retries + 1
        if self.fallback_direct and self.proxy and not self._direct_mode:
            attempts += 1
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                await self._throttle()
                client = await self._get_client()
                response = await client.get(url, params=params)
                text = response.content.decode("utf-8", "replace")
                head = text[:4000].lower()
                # 只认真正的验证页；正常页面也会引用 /cdn-cgi/challenge-platform 脚本，
                # 所以不能用路径关键字判断（会误判，2026-11-22 实测踩过）。
                blocked = (
                    "<title>just a moment" in head
                    or "attention required! | cloudflare" in head
                    or "cf-error-details" in head
                    or "verifying you are human" in head
                )
                if response.status_code != 200:
                    if blocked:
                        raise Hanime1Error(
                            f"被 Cloudflare 拦截（HTTP {response.status_code}）"
                        )
                    raise Hanime1Error(
                        f"HTTP {response.status_code}",
                        retryable=response.status_code == 429
                        or response.status_code >= 500,
                    )
                if blocked:
                    raise Hanime1Error("被 Cloudflare 拦截")
                return text
            except Hanime1Error as exc:
                last_error = exc
                if not exc.retryable:
                    raise
                if attempt < attempts - 1:
                    await asyncio.sleep(min(3 + attempt * 4, 10))
            except Exception as exc:  # noqa: BLE001 - 网络异常统一转成 Hanime1Error
                last_error = exc
                can_fallback = (
                    self.fallback_direct
                    and not self._direct_mode
                    and self.proxy
                    and isinstance(
                        exc,
                        (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout),
                    )
                )
                if can_fallback:
                    logger.warning("代理 %s 连不上，本轮改用直连重试", self.proxy)
                    await self.close()
                    self._direct_mode = True
                    continue
                if attempt < attempts - 1:
                    await asyncio.sleep(min(3 + attempt * 4, 10))
        if isinstance(last_error, Hanime1Error):
            raise last_error
        raise Hanime1Error(f"{type(last_error).__name__}: {last_error}")

    # -- 业务接口 -----------------------------------------------------------
    async def search_page(
        self, author: str, page: int = 1
    ) -> tuple[list[HanimeWork], bool]:
        """抓某一页作者搜索结果。"""
        params = {
            "query": f"[{author}]",
            "type": "",
            "genre": "",
            "sort": "最新上市",
            "date": "",
            "duration": "",
            "page": str(page),
        }
        html = await self._request(SEARCH_PATH, params=params)
        return parse_search_page(html, configured_author=author)

    async def annotate_detail(self, work: HanimeWork) -> HanimeWork:
        """抓作品详情页补全精确日期与标签（失败时原样返回）。"""
        html = await self._request(work.url)
        info = parse_watch_page(html)
        if info.get("date"):
            work.published_at = info["date"]
            work.published_exact = True
        if info.get("views"):
            work.views = int(info["views"])
        if info.get("tags"):
            work.tags = list(info["tags"])
        return work


def iter_author_names(value: Iterable[str] | str) -> list[str]:
    """把作者名配置/参数解析成列表（支持英文逗号、中文逗号、顿号、分号、换行）。"""
    if isinstance(value, str):
        parts = re.split(r"[,，、;；\n\r]+", value)
    else:
        parts = list(value or [])
    result: list[str] = []
    for part in parts:
        name = str(part).strip()
        if name and name not in result:
            result.append(name)
    return result
