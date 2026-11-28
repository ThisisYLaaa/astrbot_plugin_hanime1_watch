"""Hanime1 作者更新提醒插件。

功能：
- 每天固定时刻（默认 22:00）检查名单里的作者是否发布了新作品；
- 新作品按用户自定义模板（`{作者}` `{标题}` `{时长}` ……）推送到指定会话；
- 没有 WebUI，全部通过 `/hanime` 指令管理：作者名单、通知会话、通知格式、
  立即检查、预载入基线、预览。

数据落在 `data/plugin_data/astrbot_plugin_hanime1_watch/`：
    authors.json / works.json / targets.json / state.json（见 `store.py`）

设计要点（踩坑后的结论）：
1. **必须走代理**：本机直连 hanime1.me 超时，默认代理 `http://127.0.0.1:7890`；
   httpx 一律 `trust_env=False`，避免被环境里的 `NO_PROXY=[::1]` 之类的脏变量打死。
2. **只有搜索页有「发布时间」**（`span.subtitle-time`，形如「5天前」），作品详情页才有
   精确日期；所以日常检查只翻搜索页（1 页/作者），只有确认是新作品时才去抓详情页。
3. **首次见到某作者时自动建基线**（只记录不推送），避免刚加作者就被历史作品刷屏。
4. 调度用 `asyncio` 自己算「下一个 22:00」，不用 apscheduler；进程重启后按
   `last_run_date` 补跑当天漏掉的一次。
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.platform.message_session import MessageSession

from .formatter import (
    BATCH_KEY_TABLE,
    DEFAULT_BATCH_FOOTER,
    DEFAULT_BATCH_HEADER,
    DEFAULT_ITEM_FORMAT,
    KEY_TABLE,
    build_messages,
)
from .hanime1_client import Hanime1Client, Hanime1Error, HanimeWork, iter_author_names
from .store import STATE_BASELINE, STATE_PENDING, Store

PLUGIN_NAME = "astrbot_plugin_hanime1_watch"

# 指令 -> 规范动作
ACTION_ALIASES: dict[str, str] = {
    "": "status",
    "状态": "status",
    "狀態": "status",
    "status": "status",
    "作者": "authors",
    "作者列表": "authors",
    "列表": "authors",
    "list": "authors",
    "authors": "authors",
    "添加": "add",
    "新增": "add",
    "add": "add",
    "删除": "del",
    "移除": "del",
    "del": "del",
    "rm": "del",
    "remove": "del",
    "通知到": "bind",
    "绑定": "bind",
    "bind": "bind",
    "取消通知": "unbind",
    "解绑": "unbind",
    "unbind": "unbind",
    "会话": "targets",
    "目标": "targets",
    "targets": "targets",
    "格式": "format",
    "模板": "format",
    "format": "format",
    "预览": "preview",
    "preview": "preview",
    "检查": "check",
    "立即检查": "check",
    "check": "check",
    "预载入": "preload",
    "预加载": "preload",
    "preload": "preload",
    "重置": "reset",
    "reset": "reset",
    "帮助": "help",
    "说明": "help",
    "help": "help",
    "?": "help",
    "？": "help",
}


def _chunk_text(text: str, limit: int = 1500) -> list[str]:
    """按行切分长文本，避免单条消息过长被平台截断。"""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    buffer: list[str] = []
    size = 0
    for line in text.split("\n"):
        if size + len(line) + 1 > limit and buffer:
            chunks.append("\n".join(buffer))
            buffer, size = [], 0
        buffer.append(line)
        size += len(line) + 1
    if buffer:
        chunks.append("\n".join(buffer))
    return chunks


def _short(text: Any, limit: int = 120) -> str:
    value = str(text or "").replace("\n", " ").strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _fmt_ts(value: str) -> str:
    """把 ISO 时间戳（2026-11-22T13:52:53）显示成 2026-11-22 13:52。"""
    text = (value or "").strip()
    if not text:
        return ""
    try:
        stamp = datetime.fromisoformat(text)
        return stamp.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return text


class Hanime1WatchPlugin(Star):
    """Hanime1 作者更新提醒。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context, config)
        self.config = config if config is not None else {}
        self._store: Store | None = None
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._lock = asyncio.Lock()
        self._started_at = time.time()

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    async def initialize(self) -> None:
        self._stop = asyncio.Event()
        self._store = Store(self._data_dir())
        self._sync_authors_from_config()
        self.logger.info(
            "Hanime1 更新提醒已启动：%s 位作者 / %s 条已录入作品 / %s 个通知会话（配置 %s） / 每天 %s",
            len(self._store.authors),
            len(self._store.works),
            len(self._all_targets()),
            len(self._config_targets()),
            self._cfg_str("schedule_time", "22:00"),
        )
        if not self._store.authors:
            self.logger.warning("作者名单为空，请用 /hanime 添加 <作者名> 或直接编辑 authors.json")
        self._task = asyncio.create_task(self._scheduler_loop())
        self._task.add_done_callback(self._on_task_done)

    async def terminate(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        self.logger.info("Hanime1 更新提醒已停止")

    def _on_task_done(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self.logger.error("调度任务异常退出：%s", exc, exc_info=exc)

    # ------------------------------------------------------------------ #
    # 配置读取
    # ------------------------------------------------------------------ #
    def _cfg(self, key: str, default: Any = None) -> Any:
        try:
            value = self.config.get(key, default)
        except Exception:  # pragma: no cover - 配置对象异常时退回默认值
            return default
        return default if value is None else value

    def _cfg_str(self, key: str, default: str = "") -> str:
        return str(self._cfg(key, default)).strip()

    def _cfg_bool(self, key: str, default: bool = False) -> bool:
        value = self._cfg(key, default)
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)

    def _cfg_int(self, key: str, default: int) -> int:
        try:
            return int(float(self._cfg(key, default)))
        except (TypeError, ValueError):
            return default

    def _cfg_float(self, key: str, default: float) -> float:
        try:
            return float(self._cfg(key, default))
        except (TypeError, ValueError):
            return default

    def _data_dir(self) -> Path:
        return Path(StarTools.get_data_dir(PLUGIN_NAME))

    def _config_authors(self) -> list[str]:
        """配置里 `authors` 指定的作者名单（面板可以直接编辑）。"""
        raw = self._cfg("authors", [])
        if isinstance(raw, str):
            items = re.split(r"[,，、;；\n\r]+", raw)
        elif isinstance(raw, (list, tuple, set)):
            items = [str(item) for item in raw]
        else:
            items = []
        result: list[str] = []
        seen: set[str] = set()
        for item in items:
            name = str(item).strip()
            key = name.casefold()
            if name and key not in seen:
                seen.add(key)
                result.append(name)
        return result

    def _sync_authors_from_config(self) -> None:
        """面板里的作者名单是「可编辑的镜像」，启动时同步到 authors.json。

        - 配置里填了 → 以配置为准（删掉的人也会从库里移除）；
        - 配置里是空的 → 把 authors.json 的名单回填进配置，方便面板直接改。
        """
        store = self.store
        config_authors = self._config_authors()
        if config_authors:
            if [a.casefold() for a in store.authors] != [
                a.casefold() for a in config_authors
            ]:
                store.authors = list(config_authors)
                store.save_authors()
                self.logger.info("作者名单已按配置同步：%s 位", len(store.authors))
            return
        if store.authors:
            self.config["authors"] = list(store.authors)
            self._save_config()
            self.logger.info("已把 authors.json 的 %s 位作者回填到配置", len(store.authors))

    def _sync_author_to_config(self, name: str, add: bool) -> None:
        """指令增删作者时，同步维护配置里的名单。"""
        origin = self._config_authors()
        key = name.casefold()
        if add:
            if key in {n.casefold() for n in origin}:
                return
            updated = [*origin, name]
        else:
            updated = [n for n in origin if n.casefold() != key]
            if len(updated) == len(origin):
                return
        self.config["authors"] = updated
        self._save_config()

    def _config_targets(self) -> list[str]:
        """配置里 `target_sessions` 指定的会话（无 WebUI 也能靠改配置推送）。"""
        raw = self._cfg("target_sessions", [])
        if isinstance(raw, str):
            items = re.split(r"[,，;；\s]+", raw)
        elif isinstance(raw, (list, tuple, set)):
            items = [str(item) for item in raw]
        else:
            items = []
        result: list[str] = []
        for item in items:
            umo = str(item).strip()
            if not umo or umo in result:
                continue
            if umo.count(":") < 2:
                warned = getattr(self, "_warned_targets", set())
                if umo not in warned:
                    warned.add(umo)
                    self._warned_targets = warned
                    self.logger.warning("配置 target_sessions 里的 UMO 格式不对，已忽略：%s", umo)
                continue
            result.append(umo)
        return result

    def _all_targets(self) -> list[str]:
        """配置里的会话 + `/hanime 通知到` 绑定的会话，去重合并。"""
        merged: list[str] = []
        for umo in [*self._config_targets(), *self.store.target_umos()]:
            if umo not in merged:
                merged.append(umo)
        return merged

    @property
    def store(self) -> Store:
        if self._store is None:
            self._store = Store(self._data_dir())
        return self._store

    # ------------------------------------------------------------------ #
    # 时间与调度
    # ------------------------------------------------------------------ #
    def _tz(self) -> timezone:
        return timezone(timedelta(hours=self._cfg_float("timezone_offset", 8.0)))

    def _now(self) -> datetime:
        return datetime.now(self._tz())

    def _schedule_hm(self) -> tuple[int, int]:
        raw = self._cfg_str("schedule_time", "22:00")
        match = re.match(r"^\s*(\d{1,2})\s*[:：]\s*(\d{1,2})\s*$", raw)
        if not match:
            self.logger.warning("schedule_time 格式非法（%s），已回退到 22:00", raw)
            return 22, 0
        hour, minute = int(match.group(1)), int(match.group(2))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            self.logger.warning("schedule_time 超出范围（%s），已回退到 22:00", raw)
            return 22, 0
        return hour, minute

    def _next_run_at(self, now: datetime | None = None) -> datetime:
        now = now or self._now()
        hour, minute = self._schedule_hm()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return target

    def _next_run_text(self) -> str:
        target = self._next_run_at()
        delta = target - self._now()
        minutes = int(delta.total_seconds() // 60)
        if minutes < 60:
            span = f"{minutes} 分钟后"
        elif minutes < 60 * 24:
            span = f"{minutes // 60} 小时 {minutes % 60} 分钟后"
        else:
            span = f"{minutes // (60 * 24)} 天后"
        return f"{target.strftime('%Y-%m-%d %H:%M')}（{span}）"

    async def _sleep_until(self, target: datetime) -> None:
        """睡到 target；每 30 秒内醒一次，保证 terminate 能及时退出。

        注意：这里必须对着**固定下来的 target** 比，不能每轮重新算
        `_next_run_at()`——那样一旦跨过目标时刻，重算结果会直接跳到明天，
        今天的检查就被吞掉了（2026-11-22 实测踩过）。
        """
        while not self._stop.is_set() and self._now() < target:
            remaining = (target - self._now()).total_seconds()
            try:
                await asyncio.wait_for(
                    self._stop.wait(), timeout=max(0.5, min(remaining, 30.0))
                )
            except asyncio.TimeoutError:
                continue

    async def _scheduler_loop(self) -> None:
        await self._maybe_catch_up()
        while not self._stop.is_set():
            target = self._next_run_at()
            await self._sleep_until(target)
            if self._stop.is_set():
                break
            if not self._cfg_bool("enable", True):
                self.logger.info("定时检查被跳过：enable=false")
                await self._sleep_until(self._now() + timedelta(seconds=61))
                continue
            try:
                summary = await self._run_once(trigger="schedule")
                if summary.get("skipped"):
                    # 极端情况下（正好有手动检查在跑）等一分钟再补一次，别把这一天吞了
                    self.logger.warning("定时检查被跳过（有任务在运行），60 秒后重试")
                    await self._sleep_until(self._now() + timedelta(seconds=60))
                    if self._stop.is_set():
                        break
                    await self._run_once(trigger="schedule")
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger.exception("定时检查失败")
            await self._sleep_until(self._now() + timedelta(seconds=5))

    async def _maybe_catch_up(self) -> None:
        """进程重启后补跑当天漏掉的一次（今天已跑过 / 还没到点 / 总开关关着 则不补）。"""
        if not self._cfg_bool("catch_up", True):
            return
        if not self._cfg_bool("enable", True):
            self.logger.info("补跑被跳过：enable=false")
            return
        now = self._now()
        hour, minute = self._schedule_hm()
        today_target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now < today_target:
            return
        last_run_date = str(self.store.state.get("last_run_date") or "")
        if last_run_date == now.strftime("%Y-%m-%d"):
            return
        self.logger.info("检测到今天 %02d:%02d 的检查还没跑，90 秒后补跑", hour, minute)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._stop.wait(), timeout=90)
        if self._stop.is_set():
            return
        await self._run_once(trigger="catchup")

    # ------------------------------------------------------------------ #
    # 抓取与检查
    # ------------------------------------------------------------------ #
    def _build_client(self) -> Hanime1Client:
        return Hanime1Client(
            proxy=self._cfg_str("proxy", "http://127.0.0.1:7890"),
            timeout=self._cfg_float("request_timeout", 20.0),
            interval=self._cfg_int("request_interval_ms", 800) / 1000.0,
            retries=self._cfg_int("retry_times", 2),
            user_agent=self._cfg_str("user_agent", "") or "",
            fallback_direct=self._cfg_bool("fallback_direct", True),
        )

    async def _fetch_author(
        self, client: Hanime1Client, author: str, preload: bool = False
    ) -> dict:
        """翻页抓一位作者，返回 {author, baseline, new, pages, empty}。"""
        max_pages = (
            self._cfg_int("preload_max_pages", 10)
            if preload
            else self._cfg_int("check_max_pages", 3)
        )
        max_pages = max(1, max_pages)

        known = self.store.urls_of(author)
        baseline = not known
        collected: list[HanimeWork] = []
        pages = 0

        for page in range(1, max_pages + 1):
            works, has_next = await client.search_page(author, page)
            pages = page
            if not works:
                if page == 1:
                    return {
                        "author": author,
                        "baseline": baseline,
                        "new": [],
                        "pages": 1,
                        "empty": True,
                    }
                break
            fresh = [w for w in works if w.url not in known]
            for work in fresh:
                known.add(work.url)
            collected.extend(fresh)
            if not has_next:
                break
            if not fresh and not preload:
                break  # 这一页全是老作品，再往后不会有新的了

        # 只有确认是新作品时才去详情页补精确日期/标签（预载入不抓，省请求）
        if collected and not preload and self._cfg_bool("detail_fetch", True):
            limit = max(0, self._cfg_int("detail_max_items", 20))
            for work in collected[:limit]:
                try:
                    await client.annotate_detail(work)
                except Exception as exc:  # noqa: BLE001 - 详情页失败不影响主流程
                    self.logger.debug("详情页补全失败 %s：%s", work.url, _short(exc))

        return {
            "author": author,
            "baseline": baseline,
            "new": collected,
            "pages": pages,
            "empty": False,
        }

    async def _run_once(
        self,
        trigger: str = "manual",
        authors: list[str] | None = None,
        preload: bool = False,
    ) -> dict:
        """跑一轮：检查（或预载入）所有作者，必要时推送。"""
        summary: dict[str, Any] = {
            "trigger": trigger,
            "preload": preload,
            "skipped": False,
            "started_at": self._now().isoformat(timespec="seconds"),
            "authors": 0,
            "pages": 0,
            "new": 0,
            "recorded": 0,
            "pending": 0,
            "baseline": 0,
            "errors": [],
            "empty": [],
            "sent_messages": 0,
            "targets": 0,
            "capped": 0,
        }
        if self._lock.locked():
            summary["skipped"] = True
            summary["reason"] = "已有任务在运行中"
            return summary

        async with self._lock:
            started = time.time()
            store = self.store
            selected = [a for a in (authors or store.authors)]
            summary["authors"] = len(selected)
            if not selected:
                summary["reason"] = "作者名单为空"
                return summary

            client = self._build_client()
            results: list[dict] = []
            try:
                async with client:
                    for index, author in enumerate(selected, 1):
                        try:
                            result = await self._fetch_author(client, author, preload=preload)
                        except Hanime1Error as exc:
                            self.logger.warning("检查作者 %s 失败：%s", author, exc)
                            summary["errors"].append(f"{author}: {_short(exc)}")
                            store.update_author_state(
                                author,
                                last_checked=self._now().isoformat(timespec="seconds"),
                                last_error=_short(exc),
                            )
                            continue
                        except Exception as exc:  # noqa: BLE001 - 单作者失败不拖垮整轮
                            self.logger.exception("检查作者 %s 时出现未知错误", author)
                            summary["errors"].append(f"{author}: {_short(exc)}")
                            store.update_author_state(
                                author,
                                last_checked=self._now().isoformat(timespec="seconds"),
                                last_error=_short(exc),
                            )
                            continue

                        results.append(result)
                        summary["pages"] += result["pages"]
                        if result["empty"]:
                            summary["empty"].append(author)
                            store.update_author_state(
                                author,
                                last_checked=self._now().isoformat(timespec="seconds"),
                                last_error="搜索结果为空",
                            )
                            continue
                        if result["baseline"] and result["new"]:
                            summary["baseline"] += 1
                        silent = preload or result["baseline"]
                        summary["recorded"] += self._record_works(
                            result, state=STATE_BASELINE if silent else STATE_PENDING
                        )
                        if not silent:
                            summary["new"] += len(result["new"])
                        store.update_author_state(
                            author,
                            last_checked=self._now().isoformat(timespec="seconds"),
                            last_error="",
                            last_new=0 if (preload or result["baseline"]) else len(result["new"]),
                            total_known=store.count_of(author),
                        )
                        self.logger.info(
                            "[%s/%s] %s：%s 页，新增 %s 条%s",
                            index,
                            len(selected),
                            author,
                            result["pages"],
                            len(result["new"]),
                            "（基线，不推送）" if result["baseline"] else "",
                        )
            finally:
                store.save_works()
                store.save_state()

            # 待推送 = 本轮新发现 + 之前没推出去的积压（都靠 state=pending 标记）
            pending = store.pending()
            pending.sort(
                key=lambda rec: (
                    str(rec.get("published") or ""),
                    str(rec.get("first_seen") or ""),
                ),
                reverse=True,
            )
            summary["pending"] = len(pending)

            cap = max(1, self._cfg_int("max_items_per_run", 20))
            to_send = pending[:cap]
            summary["capped"] = max(0, len(pending) - len(to_send))

            targets = self._all_targets()
            summary["targets"] = len(targets)

            if to_send and targets:
                sent = await self._push_works(to_send, targets)
                summary["sent_messages"] = sent
                if sent:
                    # 只有真的发出去了才标 announced；失败/没目标都留 pending，下次补推
                    store.mark_announced([str(rec.get("url") or "") for rec in to_send])
            elif to_send and not targets:
                self.logger.warning(
                    "有 %s 条待推送的作品，但没有配置通知会话，先留着等绑定", len(to_send)
                )

            if not pending and not preload and self._cfg_bool("notify_empty", False) and targets:
                text = f"📺 Hanime1 作者更新 · {self._now().strftime('%Y-%m-%d')}\n今天检查了 {len(selected)} 位作者，没有新作品。"
                summary["sent_messages"] += await self._push_text(text, targets)

            if summary["errors"] and len(summary["errors"]) == len(selected):
                if self._cfg_bool("send_error_alert", True) and targets:
                    await self._push_text(
                        "⚠️ Hanime1 更新检查全部失败：\n" + "\n".join(summary["errors"][:5]),
                        targets,
                    )

            summary["elapsed"] = round(time.time() - started, 1)
            summary["finished_at"] = self._now().isoformat(timespec="seconds")

            # 全部作者都失败时不记 last_run_date，好让下一次启动还能补跑
            all_failed = bool(summary["errors"]) and len(summary["errors"]) == len(selected)
            if trigger in ("schedule", "catchup") and not all_failed:
                store.state["last_run_date"] = self._now().strftime("%Y-%m-%d")
            store.state["last_run_at"] = summary["finished_at"]
            store.state["last_trigger"] = trigger
            store.state["last_summary"] = {
                "trigger": trigger,
                "authors": summary["authors"],
                "new": summary["new"],
                "errors": len(summary["errors"]),
                "sent_messages": summary["sent_messages"],
            }
            store.save_state()
            return summary

    def _record_works(self, result: dict, state: str) -> int:
        store = self.store
        now_iso = self._now().isoformat(timespec="seconds")
        for work in result["new"]:
            store.upsert(
                work.url,
                {
                    "url": work.url,
                    "author": result["author"],
                    "author_site": work.author,
                    "title": work.title,
                    "raw_title": work.raw_title,
                    "duration": work.duration,
                    "views": work.views,
                    "relative": work.relative,
                    "published": work.published_at,
                    "published_exact": work.published_exact,
                    "vid": work.vid,
                    "tags": work.tags,
                    "first_seen": now_iso,
                    "state": state,
                },
            )
        return len(result["new"])

    # ------------------------------------------------------------------ #
    # 推送
    # ------------------------------------------------------------------ #
    def _render_messages(self, records: list[dict]) -> list[str]:
        raw_separator = self._cfg("item_separator", "\n\n")
        separator = str(raw_separator if raw_separator is not None else "\n\n").replace("\\n", "\n")
        if not separator:
            separator = "\n\n"
        raw_header = self._cfg("batch_header", None)
        raw_footer = self._cfg("batch_footer", None)
        return build_messages(
            records,
            item_template=self._cfg_str("notification_format", "") or DEFAULT_ITEM_FORMAT,
            header=DEFAULT_BATCH_HEADER if raw_header is None else str(raw_header),
            footer=DEFAULT_BATCH_FOOTER if raw_footer is None else str(raw_footer),
            separator=separator,
            max_items_per_message=max(1, self._cfg_int("max_items_per_message", 8)),
            now=self._now(),
        )

    async def _push_works(self, records: list[dict], targets: list[str]) -> int:
        messages = self._render_messages(records)
        if not messages:
            return 0
        sent = 0
        for umo in targets:
            for text in messages:
                try:
                    ok = await self.context.send_message(umo, MessageChain().message(text))
                    sent += 1 if ok else 0
                except Exception:  # noqa: BLE001 - 单条失败不终止整轮
                    self.logger.exception("推送到 %s 失败", umo)
        return sent

    async def _push_text(self, text: str, targets: list[str]) -> int:
        sent = 0
        for umo in targets:
            for chunk in _chunk_text(text):
                try:
                    ok = await self.context.send_message(umo, MessageChain().message(chunk))
                    sent += 1 if ok else 0
                except Exception:  # noqa: BLE001
                    self.logger.exception("推送到 %s 失败", umo)
        return sent

    # ------------------------------------------------------------------ #
    # 指令
    # ------------------------------------------------------------------ #
    @filter.command("hanime", alias={"hanime1"})
    async def hanime(self, event: AstrMessageEvent):
        """Hanime1 作者更新提醒：/hanime 帮助"""
        raw = (event.message_str or "").strip()
        raw = re.sub(r"^(?:@\S+\s+)+", "", raw).strip()  # 去掉可能的 @机器人 前缀
        parts = re.split(r"\s+", raw, maxsplit=1)
        args = parts[1].strip() if len(parts) > 1 else ""
        action_raw, _, rest = args.partition(" ")
        action = ACTION_ALIASES.get(action_raw.strip().lower(), None)
        if action is None:
            action = ACTION_ALIASES.get(action_raw.strip())
        if action is None:
            yield event.plain_result(
                f"未知子命令「{action_raw}」。\n{self._help_text()}"
            )
            return
        rest = rest.strip()

        handlers = {
            "status": self._cmd_status,
            "authors": self._cmd_authors,
            "add": self._cmd_add,
            "del": self._cmd_del,
            "bind": self._cmd_bind,
            "unbind": self._cmd_unbind,
            "targets": self._cmd_targets,
            "format": self._cmd_format,
            "preview": self._cmd_preview,
            "check": self._cmd_check,
            "preload": self._cmd_preload,
            "reset": self._cmd_reset,
            "help": self._cmd_help,
        }
        handler = handlers[action]
        result = await handler(event, rest)
        if result is not None:
            yield result

    def _require_admin(self, event: AstrMessageEvent) -> str | None:
        if event.is_admin():
            return None
        return "⛔ 该操作仅限管理员。"

    # -- 状态 / 列表 --------------------------------------------------------
    async def _cmd_status(self, event: AstrMessageEvent, _rest: str):
        store = self.store
        hour, minute = self._schedule_hm()
        known_total = len(store.works)
        last_at = _fmt_ts(str(store.state.get("last_run_at") or "")) or "—"
        last_trigger = str(store.state.get("last_trigger") or "")
        last_summary = store.state.get("last_summary") or {}
        trigger_text = {"schedule": "定时", "manual": "手动", "catchup": "补跑", "preload": "预载入"}.get(
            last_trigger, last_trigger
        )
        last_text = last_at
        if last_at != "—" and trigger_text:
            last_text += f"（{trigger_text}）"
        if last_summary:
            last_text += f" → 新增 {last_summary.get('new', 0)} 条"
        busy = "正在检查…" if self._lock.locked() else "空闲"
        config_targets = self._config_targets()
        bound_targets = store.target_umos()
        targets = self._all_targets()
        pending = len(store.pending())
        lines = [
            "📺 Hanime1 作者更新提醒",
            f"· 调度：每天 {hour:02d}:{minute:02d}（UTC{self._tz_text()}）"
            + ("" if self._cfg_bool("enable", True) else "【已关闭自动检查】"),
            f"· 下次检查：{self._next_run_text()}",
            f"· 作者：{len(store.authors)} 位 · 已录入 {known_total} 条作品",
            f"· 通知会话：{len(targets)} 个"
            + (
                f"（配置 {len(config_targets)} + 指令 {len(bound_targets)}）"
                if targets
                else "（未配置，检查结果不会推送）"
            ),
        ]
        if pending:
            lines.append(f"· 待推送：{pending} 条（绑定会话后会自动补推）")
        lines.append(f"· 上次检查：{last_text}")
        lines.append(f"· 状态：{busy}")
        return event.plain_result("\n".join(lines))

    def _tz_text(self) -> str:
        offset = self._cfg_float("timezone_offset", 8.0)
        sign = "+" if offset >= 0 else "-"
        value = abs(offset)
        hours = int(value)
        minutes = int(round((value - hours) * 60))
        return f"{sign}{hours:02d}:{minutes:02d}"

    async def _cmd_authors(self, event: AstrMessageEvent, _rest: str):
        store = self.store
        if not store.authors:
            return event.plain_result("作者名单为空。用 /hanime 添加 <作者名> 添加。")
        lines = [f"👥 作者名单（{len(store.authors)} 位）"]
        for index, author in enumerate(store.authors, 1):
            state = store.get_author_state(author)
            line = f"{index}. {author}（{store.count_of(author)} 条）"
            if state.get("last_error"):
                line += f" ⚠️ {state['last_error']}"
            lines.append(line)
        lines.append("（面板配置里的「作者名单」也能改，改完重载插件生效；指令增删是即时的）")
        return event.plain_result("\n".join(lines))

    # -- 作者增删 -----------------------------------------------------------
    async def _cmd_add(self, event: AstrMessageEvent, rest: str):
        denied = self._require_admin(event)
        if denied:
            return event.plain_result(denied)
        names = iter_author_names(rest)
        if not names:
            return event.plain_result("用法：/hanime 添加 <作者名>（多个用逗号分隔）")
        added, existed = [], []
        for name in names:
            (added if self.store.add_author(name) else existed).append(name)
        for name in added:
            self._sync_author_to_config(name, True)
        store = self.store
        store.save_state()
        lines = []
        if added:
            lines.append("✅ 已添加：" + "、".join(added))
        if existed:
            lines.append("ℹ️ 已存在：" + "、".join(existed))
        if len(names) == 1 and " " in names[0]:
            lines.append(
                "ℹ️ 作者名里有空格，按「一个作者」处理了；要一次加多个请用逗号分隔。"
            )
        lines.append("提示：首次检查会自动建立基线（只记录、不推送）。")
        if not self._all_targets():
            lines.append("⚠️ 还没配置通知会话，用 /hanime 通知到 绑定当前会话。")
        return event.plain_result("\n".join(lines))

    async def _cmd_del(self, event: AstrMessageEvent, rest: str):
        denied = self._require_admin(event)
        if denied:
            return event.plain_result(denied)
        if not rest:
            return event.plain_result("用法：/hanime 删除 <作者名>")
        actual = self.store.resolve_author(rest)
        if not actual:
            return event.plain_result(f"名单里没有「{rest}」。用 /hanime 作者 查看。")
        dropped = self.store.drop_works_of(actual)
        self.store.remove_author(actual)
        self._sync_author_to_config(actual, False)
        return event.plain_result(f"🗑 已删除作者「{actual}」，同时清掉 {dropped} 条已录入作品。")

    # -- 通知会话 -----------------------------------------------------------
    async def _cmd_bind(self, event: AstrMessageEvent, rest: str):
        denied = self._require_admin(event)
        if denied:
            return event.plain_result(denied)
        umo = rest.strip() or event.unified_msg_origin
        try:
            session = MessageSession.from_str(umo)
        except (ValueError, TypeError):
            return event.plain_result(
                "UMO 格式不对，应为 <平台>:<消息类型>:<会话ID>，"
                "例如 aiocqhttp:GroupMessage:123456（消息类型只能是 "
                "GroupMessage / FriendMessage / OtherMessage 等）。"
            )
        if not session.platform_name or not session.session_id:
            return event.plain_result("UMO 里平台或会话 ID 是空的，检查一下。")
        known = self._platform_ids()
        if known and session.platform_name not in known:
            return event.plain_result(
                f"平台「{session.platform_name}」不在当前适配器里，现有：{'、'.join(known)}"
            )
        if self.store.add_target(umo):
            return event.plain_result(f"✅ 已把通知会话绑定为：{umo}")
        return event.plain_result(f"ℹ️ 该会话已在列表里：{umo}")

    def _platform_ids(self) -> list[str]:
        manager = getattr(self.context, "platform_manager", None)
        if manager is None:
            return []
        try:
            return [platform.meta().id for platform in manager.get_insts()]
        except Exception:  # noqa: BLE001 - 取不到就不做平台校验
            return []

    async def _cmd_unbind(self, event: AstrMessageEvent, rest: str):
        denied = self._require_admin(event)
        if denied:
            return event.plain_result(denied)
        umo = rest.strip() or event.unified_msg_origin
        removed = self.store.remove_target(umo)
        if umo in self._config_targets():
            return event.plain_result(
                ("✅ 已移除指令绑定。" if removed else "")
                + f"但配置 target_sessions 里也有这个会话，要彻底不推得去配置里删掉：{umo}"
            )
        if removed:
            return event.plain_result(f"✅ 已移除通知会话：{umo}")
        return event.plain_result(f"ℹ️ 该会话不在列表里：{umo}")

    async def _cmd_targets(self, event: AstrMessageEvent, _rest: str):
        config_targets = self._config_targets()
        bound = self.store.targets
        lines = [f"📨 通知会话（去重后 {len(self._all_targets())} 个）"]
        if config_targets:
            lines.append("· 配置 target_sessions：")
            lines.extend(f"    {umo}" for umo in config_targets)
        if bound:
            lines.append("· 指令 /hanime 通知到 绑定：")
            lines.extend(f"    {target.get('umo')}" for target in bound)
        if not config_targets and not bound:
            lines.append(
                "还没有配置通知会话：在目标群/私聊发 /hanime 通知到，"
                "或在面板配置里填 target_sessions。"
            )
        return event.plain_result("\n".join(lines))

    # -- 通知格式 -----------------------------------------------------------
    async def _cmd_format(self, event: AstrMessageEvent, rest: str):
        current = self._cfg_str("notification_format", "") or DEFAULT_ITEM_FORMAT
        if not rest:
            lines = ["✏️ 当前通知格式（每条作品渲染一次）：", "```", current, "```", "", "可用占位符："]
            lines += [f"  {key} - {desc}" for key, desc in KEY_TABLE]
            lines += ["", "整批消息头/尾可用："]
            lines += [f"  {key} - {desc}" for key, desc in BATCH_KEY_TABLE]
            lines += [
                "",
                "修改：/hanime 格式 <模板>（换行写 \\n）",
                "恢复默认：/hanime 格式 重置",
                "预览：/hanime 预览",
            ]
            return event.plain_result("\n".join(lines))

        denied = self._require_admin(event)
        if denied:
            return event.plain_result(denied)

        if rest in ("重置", "reset", "默认", "default"):
            self.config["notification_format"] = DEFAULT_ITEM_FORMAT
            self._save_config()
            return event.plain_result("✅ 通知格式已恢复默认：\n```\n" + DEFAULT_ITEM_FORMAT + "\n```")

        template = rest.replace("\\n", "\n")
        if "{" not in template:
            return event.plain_result("模板里至少要有一个 {占位符}，否则每条通知长得都一样。")
        self.config["notification_format"] = template
        self._save_config()
        return event.plain_result("✅ 通知格式已更新：\n```\n" + template + "\n```")

    def _save_config(self) -> None:
        try:
            if hasattr(self.config, "save_config"):
                self.config.save_config()
        except Exception:  # noqa: BLE001 - 保存失败不影响内存里的配置
            self.logger.exception("保存插件配置失败")

    # -- 预览 ---------------------------------------------------------------
    async def _cmd_preview(self, event: AstrMessageEvent, rest: str):
        records = self._sample_records(rest.strip())
        messages = self._render_messages(records)
        if not messages:
            return event.plain_result("没有可预览的数据。先用 /hanime 预载入 建立基线。")
        for chunk in _chunk_text("\n\n——— 分条 ———\n\n".join(messages)):
            await event.send(MessageChain().message(chunk))
        return None

    def _sample_records(self, author: str = "") -> list[dict]:
        store = self.store
        if author:
            actual = store.resolve_author(author) or author
            records = store.works_of(actual)
        else:
            records = list(store.works.values())
        records.sort(key=lambda rec: str(rec.get("published") or ""), reverse=True)
        records = records[:2]
        if records:
            return records
        # 没有任何数据时给两份示例，保证预览可用
        now = self._now().strftime("%Y-%m-%d")
        base = {
            "author": "PastaPaprika",
            "duration": "07:00",
            "views": 386000,
            "relative": "5天前",
            "published": now,
            "published_exact": True,
            "tags": ["絕區零", "同人作品"],
        }
        return [
            {
                **base,
                "title": "示例作品标题 ANIMATION (4K)",
                "raw_title": "[PastaPaprika] 示例作品标题 ANIMATION (4K)",
                "url": "https://hanime1.me/watch?v=000000",
                "vid": "000000",
            },
            {
                **base,
                "author": "aung15",
                "title": "另一条示例标题",
                "raw_title": "[aung15] 另一条示例标题",
                "url": "https://hanime1.me/watch?v=000001",
                "vid": "000001",
            },
        ]

    # -- 检查 / 预载入 -------------------------------------------------------
    async def _cmd_check(self, event: AstrMessageEvent, rest: str):
        denied = self._require_admin(event)
        if denied:
            return event.plain_result(denied)
        authors = None
        if rest:
            actual = self.store.resolve_author(rest)
            if not actual:
                return event.plain_result(f"名单里没有「{rest}」。")
            authors = [actual]
        await event.send(MessageChain().message("⏳ 开始检查，请稍候…"))
        summary = await self._run_once(trigger="manual", authors=authors)
        return event.plain_result(self._summary_text(summary))

    async def _cmd_preload(self, event: AstrMessageEvent, rest: str):
        denied = self._require_admin(event)
        if denied:
            return event.plain_result(denied)
        authors = None
        if rest:
            actual = self.store.resolve_author(rest)
            if not actual:
                return event.plain_result(f"名单里没有「{rest}」。")
            authors = [actual]
        await event.send(MessageChain().message("📥 开始预载入（只录入、不推送），请稍候…"))
        summary = await self._run_once(trigger="preload", authors=authors, preload=True)
        return event.plain_result(self._summary_text(summary))

    async def _cmd_reset(self, event: AstrMessageEvent, rest: str):
        denied = self._require_admin(event)
        if denied:
            return event.plain_result(denied)
        if not rest:
            return event.plain_result("用法：/hanime 重置 <作者名> 确认")
        confirm = rest.endswith("确认")
        name = rest[:-2].strip() if confirm else rest
        actual = self.store.resolve_author(name)
        if not actual:
            return event.plain_result(f"名单里没有「{name}」。")
        if not confirm:
            count = self.store.count_of(actual)
            return event.plain_result(
                f"⚠️ 这会清掉「{actual}」的 {count} 条已录入记录，下次检查会重新建基线。\n"
                f"确认请发：/hanime 重置 {actual} 确认"
            )
        dropped = self.store.drop_works_of(actual)
        self.store.update_author_state(actual, last_error="", last_new=0, total_known=0)
        self.store.save_state()
        return event.plain_result(f"🗑 已清空「{actual}」的 {dropped} 条记录。")

    # -- 帮助 ---------------------------------------------------------------
    def _help_text(self) -> str:
        hour, minute = self._schedule_hm()
        return (
            "📺 Hanime1 作者更新提醒\n"
            f"每天 {hour:02d}:{minute:02d} 自动检查名单里的作者，有新作品就按模板推送到指定会话。\n"
            "\n"
            "【查看】\n"
            "  /hanime           状态\n"
            "  /hanime 作者       作者名单与已录入条数\n"
            "  /hanime 会话       通知会话列表\n"
            "  /hanime 格式       查看当前通知格式与可用占位符\n"
            "  /hanime 预览       用现有数据预览一条通知（只回给自己）\n"
            "\n"
            "【管理（仅管理员）】\n"
            "  /hanime 添加 <作者名>     多个用逗号分隔\n"
            "  /hanime 删除 <作者名>\n"
            "  /hanime 通知到            把当前会话设为通知目标\n"
            "  /hanime 通知到 <UMO>      指定 UMO（如 aiocqhttp:GroupMessage:123456）\n"
            "  /hanime 取消通知 [UMO]\n"
            "  /hanime 格式 <模板>       自定义格式，换行写 \\n\n"
            "  /hanime 格式 重置\n"
            "  /hanime 检查 [作者]       立即检查一次（会推送）\n"
            "  /hanime 预载入 [作者]     只录入当前作品、不推送（新作者自动基线）\n"
            "  /hanime 重置 <作者> 确认  清空该作者的记录，下次重新建基线"
        )

    async def _cmd_help(self, event: AstrMessageEvent, _rest: str):
        return event.plain_result(self._help_text())

    # ------------------------------------------------------------------ #
    # 文本汇总
    # ------------------------------------------------------------------ #
    def _summary_text(self, summary: dict) -> str:
        if summary.get("skipped"):
            return f"⏭ 跳过：{summary.get('reason', '任务正在运行')}"
        if summary.get("reason") and not summary.get("authors"):
            return f"⚠️ 没有执行：{summary['reason']}"
        elapsed = summary.get("elapsed", 0)
        if summary.get("preload"):
            lines = [
                f"📥 预载入完成（{elapsed} 秒）",
                f"· 作者 {summary['authors']} 位 · 请求 {summary['pages']} 页",
            ]
            if summary.get("baseline"):
                lines.append(f"· 新建立基线 {summary['baseline']} 位")
            lines.append(f"· 本次录入新记录 {summary.get('recorded', 0)} 条（不推送）")
        else:
            lines = [
                f"✅ 检查完成（{elapsed} 秒）",
                f"· 作者 {summary['authors']} 位 · 请求 {summary['pages']} 页",
                f"· 新作品 {summary['new']} 条",
            ]
            if summary.get("baseline"):
                lines.append(f"· 首次见到、只建基线：{summary['baseline']} 位作者")
            pending = summary.get("pending", 0)
            if pending:
                lines.append(f"· 待推送 {pending} 条（含之前没推出去的积压）")
            if summary.get("targets") == 0:
                if pending:
                    lines.append("· ⚠️ 没有配置通知会话，这些记录先留着，绑定后会补推")
                else:
                    lines.append("· ⚠️ 没有配置通知会话，未推送")
            else:
                lines.append(
                    f"· 已推送 {summary['sent_messages']} 条消息到 {summary['targets']} 个会话"
                )
            if summary.get("capped"):
                lines.append(f"· 超出单轮推送上限，还有 {summary['capped']} 条留到下次")
        if summary.get("empty"):
            lines.append("· ⚠️ 搜索为空：" + "、".join(summary["empty"][:5]))
        if summary.get("errors"):
            lines.append(f"· ❌ 失败 {len(summary['errors'])} 位：" + "；".join(summary["errors"][:5]))
        return "\n".join(lines)
