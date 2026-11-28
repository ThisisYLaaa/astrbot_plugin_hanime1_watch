"""通知文案渲染。

用户配置的模板里用 `{键}` 占位，键支持中文与英文别名（见 `ALIASES`），
未识别的占位符会**原样保留**，方便发现拼错的键。

示例（默认模板）：

    🎬 {作者} 更新了
    📌 {标题}
    ⏱ {时长}　📅 {日期}　👁 {播放量}
    🔗 {链接}

一条作品渲染一次，多条之间用 `item_separator` 连接；整批消息前面加
`batch_header`、末尾加 `batch_footer`（这两个用批级键：{更新数} {作者数} {今日} {当前时间}）。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Iterable, Mapping

DEFAULT_ITEM_FORMAT = (
    "🎬 {作者} 更新了\n"
    "📌 {标题}\n"
    "⏱ {时长}　📅 {日期}　👁 {播放量}\n"
    "🔗 {链接}"
)

DEFAULT_BATCH_HEADER = "📺 Hanime1 作者更新 · {今日}（{更新数} 部 / {作者数} 位作者）"

DEFAULT_BATCH_FOOTER = ""

# 键 -> 规范键；中文、繁体、英文都收
ALIASES: dict[str, str] = {
    # 作品
    "作者": "author",
    "作者名": "author",
    "社团": "author",
    "社團": "author",
    "author": "author",
    "作品": "title",
    "作品名": "title",
    "标题": "title",
    "標題": "title",
    "title": "title",
    "完整标题": "raw_title",
    "原始标题": "raw_title",
    "raw_title": "raw_title",
    "时长": "duration",
    "時長": "duration",
    "时间": "duration",
    "時間": "duration",
    "duration": "duration",
    "日期": "date",
    "发布": "date",
    "發布": "date",
    "上架": "date",
    "发布日期": "date",
    "date": "date",
    "相对时间": "relative",
    "相對時間": "relative",
    "多久前": "relative",
    "relative": "relative",
    "播放量": "views",
    "播放": "views",
    "观看": "views",
    "觀看": "views",
    "播放次数": "views",
    "views": "views",
    "播放量数字": "views_raw",
    "播放数": "views_raw",
    "views_raw": "views_raw",
    "链接": "url",
    "連結": "url",
    "地址": "url",
    "url": "url",
    "link": "url",
    "视频id": "vid",
    "视频ID": "vid",
    "id": "vid",
    "vid": "vid",
    "序号": "index",
    "序號": "index",
    "index": "index",
    "no": "index",
    "标签": "tags",
    "標籤": "tags",
    "tags": "tags",
    "tag": "tags",
    # 批级
    "今日": "today",
    "今天": "today",
    "today": "today",
    "更新数": "total",
    "更新數": "total",
    "总数": "total",
    "總數": "total",
    "total": "total",
    "count": "total",
    "作者数": "author_count",
    "作者數": "author_count",
    "author_count": "author_count",
    "当前时间": "now",
    "當前時間": "now",
    "现在": "now",
    "now": "now",
}

_PLACEHOLDER = re.compile(r"\{([^{}\n]{1,40})\}")

# 供 `/hanime 格式` 里展示
KEY_TABLE: tuple[tuple[str, str], ...] = (
    ("{作者}", "作者名（站点显示名，取不到时用名单里的写法）"),
    ("{标题}", "标题（已去掉开头的 [作者]）"),
    ("{完整标题}", "站点上的原始标题"),
    ("{时长}", "时长，形如 07:00"),
    ("{日期}", "上架日期；详情页没抓到时会带 ~ 表示估算"),
    ("{相对时间}", "搜索页上的「5天前」"),
    ("{播放量}", "播放量，形如 38.6万"),
    ("{播放量数字}", "播放量的纯数字"),
    ("{链接}", "作品地址"),
    ("{视频ID}", "hanime1 的 v= 数字"),
    ("{序号}", "本条在本轮里的序号（从 1 开始）"),
    ("{标签}", "详情页标签，逗号分隔（需开启 detail_fetch）"),
)

BATCH_KEY_TABLE: tuple[tuple[str, str], ...] = (
    ("{今日}", "今天日期 YYYY-MM-DD"),
    ("{更新数}", "本轮更新条数"),
    ("{作者数}", "本轮有更新的作者数"),
    ("{当前时间}", "本次推送的时刻 HH:MM"),
)


def humanize_views(count: int) -> str:
    """386000 -> 38.6万；1234 -> 1234。"""
    try:
        value = int(count or 0)
    except (TypeError, ValueError):
        return "0"
    if value < 0:
        value = 0
    if value >= 10000:
        text = f"{value / 10000:.1f}".rstrip("0").rstrip(".")
        return f"{text}万"
    return str(value)


def render_template(template: str, values: Mapping[str, object]) -> str:
    """替换 {键}；未知键原样保留。`{{` / `}}` 可以转义成花括号。"""
    if not template:
        return ""

    def _replace(match: re.Match[str]) -> str:
        raw_key = match.group(1).strip()
        key = ALIASES.get(raw_key, raw_key)
        if key in values:
            value = values[key]
            return "" if value is None else str(value)
        return match.group(0)

    return _PLACEHOLDER.sub(_replace, template)


def _date_text(record: Mapping[str, object]) -> str:
    date = str(record.get("published") or "").strip()
    if not date:
        return ""
    if record.get("published_exact"):
        return date
    return f"~{date}"


def item_values(
    record: Mapping[str, object],
    index: int = 1,
    total: int = 1,
    now: datetime | None = None,
) -> dict[str, object]:
    """一条作品记录 -> 模板键值表。"""
    now = now or datetime.now()
    tags = record.get("tags") or []
    if isinstance(tags, str):
        tags_text = tags
    else:
        tags_text = "、".join(str(t) for t in tags if str(t).strip())
    author = str(record.get("author") or record.get("author_site") or "").strip()
    return {
        "author": author,
        "title": str(record.get("title") or "").strip(),
        "raw_title": str(record.get("raw_title") or "").strip(),
        "duration": str(record.get("duration") or "").strip(),
        "date": _date_text(record),
        "relative": str(record.get("relative") or "").strip(),
        "views": humanize_views(int(record.get("views") or 0)),
        "views_raw": int(record.get("views") or 0),
        "url": str(record.get("url") or record.get("direct_url") or "").strip(),
        "vid": str(record.get("vid") or "").strip(),
        "index": index,
        "tags": tags_text,
        "today": now.strftime("%Y-%m-%d"),
        "total": total,
        "now": now.strftime("%H:%M"),
    }


def batch_values(
    works: Iterable[Mapping[str, object]],
    now: datetime | None = None,
) -> dict[str, object]:
    now = now or datetime.now()
    works = list(works)
    authors = {str(w.get("author") or "").strip().casefold() for w in works}
    authors.discard("")
    return {
        "today": now.strftime("%Y-%m-%d"),
        "total": len(works),
        "author_count": len(authors),
        "now": now.strftime("%H:%M"),
    }


def build_item_text(
    record: Mapping[str, object],
    template: str,
    index: int = 1,
    total: int = 1,
    now: datetime | None = None,
) -> str:
    text = render_template(template or DEFAULT_ITEM_FORMAT, item_values(record, index, total, now))
    return text.strip("\n")


def build_messages(
    works: list[Mapping[str, object]],
    *,
    item_template: str = DEFAULT_ITEM_FORMAT,
    header: str = DEFAULT_BATCH_HEADER,
    footer: str = DEFAULT_BATCH_FOOTER,
    separator: str = "\n\n",
    max_items_per_message: int = 8,
    max_chars_per_message: int = 1800,
    now: datetime | None = None,
) -> list[str]:
    """把一批作品渲染成若干条消息。

    同时受两个上限约束：单条最多 `max_items_per_message` 部作品、
    整条消息不超过 `max_chars_per_message` 字符（给批头/批尾预留空间）。
    """
    now = now or datetime.now()
    works = list(works)
    if not works:
        return []

    per_message = max(1, int(max_items_per_message or 8))
    max_chars = max(300, int(max_chars_per_message or 1800))
    values = batch_values(works, now)

    header_text = render_template(header or "", values).strip()
    footer_text = render_template(footer or "", values).strip()
    separators = separator if separator is not None else "\n\n"

    items = [
        build_item_text(work, item_template, i + 1, len(works), now)
        for i, work in enumerate(works)
    ]

    # 先按「条数 + 字符数」切块；批头/批尾占掉的空间按 200 字符预留
    chunks: list[list[str]] = []
    current: list[str] = []
    current_len = 0
    for item in items:
        extra = len(item) + (len(separators) if current else 0)
        too_long = current_len + extra > max_chars - 200
        if current and (len(current) >= per_message or too_long):
            chunks.append(current)
            current, current_len = [], 0
            extra = len(item)
        current.append(item)
        current_len += extra
    if current:
        chunks.append(current)

    messages: list[str] = []
    for index, chunk in enumerate(chunks):
        parts: list[str] = []
        if index == 0 and header_text:
            parts.append(header_text)
        parts.append(separators.join(chunk))
        if index == len(chunks) - 1 and footer_text:
            parts.append(footer_text)
        text = "\n\n".join(p for p in parts if p)
        if text.strip():
            messages.append(text.strip())
    return messages
