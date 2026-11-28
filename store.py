"""插件数据持久化。

四个文件全部落在 `data/plugin_data/astrbot_plugin_hanime1_watch/`：

    authors.json  作者名单（纯字符串数组，可以手改；也兼容 {"authors": [...]}）
    works.json    已录入作品库，键是作品地址，值是一条记录
    targets.json  通知会话列表（UMO）
    state.json    运行状态（上次检查时间、每位作者最近一次结果）

作品记录里的 `state` 是三态：
    baseline   首次见到该作者时建基线 / 预载入，**永不推送**
    pending    日常检查新发现，**等待推送**（推送成功才变 announced）
    announced  已成功推送过

写入一律「临时文件 + os.replace」原子替换，避免进程被杀时留下半个 JSON。
读失败时会把损坏文件改名备份而不是直接覆盖，避免把 899 条记录写成空表。
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("astrbot")

WORK_FIELDS = (
    "url",
    "author",
    "author_site",
    "title",
    "raw_title",
    "duration",
    "views",
    "relative",
    "published",
    "published_exact",
    "vid",
    "tags",
    "first_seen",
    "state",
)

STATE_BASELINE = "baseline"
STATE_PENDING = "pending"
STATE_ANNOUNCED = "announced"


def norm_author(name: str) -> str:
    """作者名归一化：去空白 + casefold，用于大小写不敏感的比对。"""
    return "".join(str(name or "").split()).casefold()


class Store:
    """插件数据的读写门面（同步、轻量，单进程内使用）。"""

    def __init__(self, data_dir: str | os.PathLike[str]) -> None:
        self.dir = Path(data_dir)
        self.authors_path = self.dir / "authors.json"
        self.works_path = self.dir / "works.json"
        self.targets_path = self.dir / "targets.json"
        self.state_path = self.dir / "state.json"

        self.authors: list[str] = []
        self.works: dict[str, dict] = {}
        self.targets: list[dict] = []
        self.state: dict = {}

        self.dir.mkdir(parents=True, exist_ok=True)
        self.load()

    # -- 基础 ---------------------------------------------------------------
    @staticmethod
    def _read_json(path: Path, default: Any) -> tuple[Any, bool]:
        """读 JSON。返回 (数据, 是否读取成功)。

        文件存在但解析失败时，把原文件改名成 `<name>.corrupt-<时间>` 再返回默认值，
        这样后续的 save 不会把损坏内容（往往就是全部记录）无声覆盖掉。
        """
        if not path.exists():
            return default, True
        try:
            with open(path, "r", encoding="utf-8-sig") as handle:
                return json.load(handle), True
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            backup = path.with_name(f"{path.name}.corrupt-{datetime.now():%Y%m%d-%H%M%S}")
            try:
                path.replace(backup)
            except OSError:
                backup = None
            logger.error(
                "读取 %s 失败（%s），已备份到 %s", path.name, exc, backup or "（备份失败）"
            )
            return default, False

    @staticmethod
    def _write_json(path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)

    def load(self) -> None:
        self._load_authors()
        self._load_works()
        self._load_targets()
        self._load_state()

    def _load_authors(self) -> None:
        raw, ok = self._read_json(self.authors_path, {"authors": []})
        names = raw.get("authors") if isinstance(raw, dict) else raw
        result: list[str] = []
        seen: set[str] = set()
        for item in names or []:
            name = str(item).strip()
            key = norm_author(name)
            if name and key not in seen:
                seen.add(key)
                result.append(name)
        self.authors = result

    def _load_works(self) -> None:
        raw, ok = self._read_json(self.works_path, {"works": {}})
        works = raw.get("works") if isinstance(raw, dict) else raw
        self.works = works if isinstance(works, dict) else {}

        # 迁移老记录：补 url（早期版本没写，导致 {链接} 渲染为空）+ announced -> state
        changed = False
        for url, record in list(self.works.items()):
            if not isinstance(record, dict):
                self.works.pop(url, None)
                changed = True
                continue
            if not record.get("url"):
                record["url"] = url
                changed = True
            if "state" not in record:
                record["state"] = (
                    STATE_ANNOUNCED if record.get("announced") else STATE_BASELINE
                )
                record.pop("announced", None)
                changed = True
        if changed and ok:
            self.save_works()

    def _load_targets(self) -> None:
        raw, _ok = self._read_json(self.targets_path, {"targets": []})
        targets = raw.get("targets") if isinstance(raw, dict) else raw
        self.targets = [t for t in (targets or []) if isinstance(t, dict) and t.get("umo")]

    def _load_state(self) -> None:
        raw, _ok = self._read_json(self.state_path, {})
        self.state = raw if isinstance(raw, dict) else {}
        self.state.setdefault("authors", {})

    # -- 作者 ---------------------------------------------------------------
    def save_authors(self) -> None:
        self._write_json(self.authors_path, {"authors": self.authors})

    def has_author(self, name: str) -> bool:
        key = norm_author(name)
        return any(norm_author(a) == key for a in self.authors)

    def resolve_author(self, name: str) -> str | None:
        """按用户输入找出名单里的正式写法（大小写/空白不敏感）。"""
        key = norm_author(name)
        for author in self.authors:
            if norm_author(author) == key:
                return author
        return None

    def add_author(self, name: str) -> bool:
        name = str(name).strip()
        if not name or self.has_author(name):
            return False
        self.authors.append(name)
        self.save_authors()
        return True

    def remove_author(self, name: str) -> bool:
        actual = self.resolve_author(name)
        if not actual:
            return False
        self.authors = [a for a in self.authors if norm_author(a) != norm_author(actual)]
        self.save_authors()
        # 同步清掉这位作者的记录与状态，避免下次重新加回来时被旧数据挡住
        self.drop_works_of(actual)
        self.state.get("authors", {}).pop(norm_author(actual), None)
        self.save_state()
        return True

    # -- 作品 ---------------------------------------------------------------
    def save_works(self) -> None:
        self._write_json(self.works_path, {"works": self.works})

    def works_of(self, author: str) -> list[dict]:
        key = norm_author(author)
        return [rec for rec in self.works.values() if norm_author(rec.get("author", "")) == key]

    def urls_of(self, author: str) -> set[str]:
        key = norm_author(author)
        return {
            url
            for url, rec in self.works.items()
            if norm_author(rec.get("author", "")) == key
        }

    def count_of(self, author: str) -> int:
        key = norm_author(author)
        return sum(1 for rec in self.works.values() if norm_author(rec.get("author", "")) == key)

    def upsert(self, url: str, record: dict) -> None:
        data = {k: record[k] for k in WORK_FIELDS if k in record}
        data.setdefault("url", url)
        data.setdefault("state", STATE_PENDING)
        self.works[url] = data

    def drop_works_of(self, author: str) -> int:
        key = norm_author(author)
        victims = [u for u, rec in self.works.items() if norm_author(rec.get("author", "")) == key]
        for url in victims:
            self.works.pop(url, None)
        if victims:
            self.save_works()
        return len(victims)

    def pending(self) -> list[dict]:
        """所有等着推送的记录（含上一轮没推出去的积压）。"""
        return [rec for rec in self.works.values() if rec.get("state") == STATE_PENDING]

    def mark_announced(self, urls) -> int:  # noqa: ANN001 - 可迭代的 url
        changed = 0
        for url in urls:
            record = self.works.get(url)
            if record and record.get("state") != STATE_ANNOUNCED:
                record["state"] = STATE_ANNOUNCED
                changed += 1
        if changed:
            self.save_works()
        return changed

    # -- 通知会话 -----------------------------------------------------------
    def save_targets(self) -> None:
        self._write_json(self.targets_path, {"targets": self.targets})

    def target_umos(self) -> list[str]:
        return [t["umo"] for t in self.targets]

    def has_target(self, umo: str) -> bool:
        return any(t["umo"] == umo for t in self.targets)

    def add_target(self, umo: str, label: str = "") -> bool:
        umo = (umo or "").strip()
        if not umo or self.has_target(umo):
            return False
        self.targets.append(
            {
                "umo": umo,
                "label": label or "",
                "added_at": datetime.now().isoformat(timespec="seconds"),
            }
        )
        self.save_targets()
        return True

    def remove_target(self, umo: str) -> bool:
        before = len(self.targets)
        self.targets = [t for t in self.targets if t["umo"] != (umo or "").strip()]
        if len(self.targets) != before:
            self.save_targets()
            return True
        return False

    # -- 状态 ---------------------------------------------------------------
    def save_state(self) -> None:
        self._write_json(self.state_path, self.state)

    def author_state(self, author: str) -> dict:
        """取/建该作者的运行状态（写侧用）。"""
        return self.state.setdefault("authors", {}).setdefault(norm_author(author), {})

    def get_author_state(self, author: str) -> dict:
        """只读取，不在 state.json 里新建条目（展示用）。"""
        return self.state.get("authors", {}).get(norm_author(author), {})

    def update_author_state(self, author: str, **fields: Any) -> None:
        entry = self.author_state(author)
        entry.update({k: v for k, v in fields.items() if v is not None})
