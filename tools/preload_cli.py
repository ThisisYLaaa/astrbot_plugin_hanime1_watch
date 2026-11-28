"""Hanime1 更新提醒 —— 命令行预载入 / 检查工具（插件自带）。

用途：AstrBot 还没重启、插件还没加载时，先用它把作者当前已发布的作品录入
plugin_data（等价于聊天里的 `/hanime 预载入`），或者做一次检查看看有没有新作品。

用法（必须用 AstrBot 的内嵌解释器，路径按自己的安装位置替换）：
    & "<ASTRBOT_DIR>\\backend\\python\\python.exe" preload_cli.py preload
    & "<ASTRBOT_DIR>\\backend\\python\\python.exe" preload_cli.py check
    & "<ASTRBOT_DIR>\\backend\\python\\python.exe" preload_cli.py preload 作者名

说明：命令行版只写数据、不推送；推送由插件在 AstrBot 里做。
⚠️ 它和运行中的插件**跨进程没有文件锁**，两边同时写 works.json 会互相覆盖，
所以请在 AstrBot 停着（或插件未加载）的时候跑。
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = PLUGIN_DIR.parents[2] / "data" / "plugin_data" / PLUGIN_DIR.name
sys.path.insert(0, str(PLUGIN_DIR))

from hanime1_client import Hanime1Client, Hanime1Error  # noqa: E402
from store import STATE_BASELINE, STATE_PENDING, Store  # noqa: E402

PROXY = "http://127.0.0.1:7890"
INTERVAL = 0.8
TIMEOUT = 25.0


async def run(mode: str, only: str | None = None) -> int:
    store = Store(DATA_DIR)
    authors = store.authors
    if only:
        resolved = store.resolve_author(only) or only
        authors = [a for a in authors if a == resolved]
        if not authors:
            print(f"名单里没有「{only}」")
            return 2
    if not authors:
        print("作者名单为空")
        return 2

    preload = mode == "preload"
    max_pages = 10 if preload else 3
    started = time.time()
    total_new = 0
    total_pages = 0
    failures: list[str] = []

    async with Hanime1Client(
        proxy=PROXY, interval=INTERVAL, timeout=TIMEOUT, retries=2
    ) as client:
        for index, author in enumerate(authors, 1):
            known = store.urls_of(author)
            baseline = not known
            collected = []
            pages = 0
            try:
                for page in range(1, max_pages + 1):
                    works, has_next = await client.search_page(author, page)
                    pages = page
                    if not works:
                        break
                    fresh = [w for w in works if w.url not in known]
                    for work in fresh:
                        known.add(work.url)
                    collected.extend(fresh)
                    if not has_next or (not fresh and not preload):
                        break
            except (Hanime1Error, Exception) as exc:  # noqa: BLE001
                failures.append(f"{author}: {exc}")
                print(f"[{index}/{len(authors)}] {author}: ❌ {exc}")
                continue

            now_iso = time.strftime("%Y-%m-%dT%H:%M:%S")
            for work in collected:
                store.upsert(
                    work.url,
                    {
                        "url": work.url,
                        "author": author,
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
                        "state": STATE_BASELINE if (preload or baseline) else STATE_PENDING,
                    },
                )
            store.save_works()
            store.update_author_state(
                author,
                last_checked=now_iso,
                last_error="",
                last_new=0 if (preload or baseline) else len(collected),
                total_known=store.count_of(author),
            )
            store.save_state()
            total_new += len(collected)
            total_pages += pages
            print(
                f"[{index}/{len(authors)}] {author}: {pages} 页，新增 {len(collected)} 条"
                f"（库内共 {store.count_of(author)} 条）"
                + ("  [基线]" if baseline else "")
            )

    elapsed = time.time() - started
    store.state["last_run_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    store.state["last_trigger"] = mode
    store.state["last_summary"] = {
        "trigger": mode,
        "authors": len(authors),
        "new": total_new,
        "errors": len(failures),
        "sent_messages": 0,
    }
    store.save_state()
    print(
        f"\n{'预载入' if preload else '检查'}完成：{len(authors)} 位作者 / {total_pages} 页 / "
        f"新增 {total_new} 条 / 库内共 {len(store.works)} 条 / 用时 {elapsed:.1f}s"
    )
    if failures:
        print(f"失败 {len(failures)} 位：")
        for item in failures:
            print("  -", item)
        return 1
    return 0


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "preload"
    only = sys.argv[2] if len(sys.argv) > 2 else None
    if mode not in ("preload", "check"):
        print(__doc__)
        return 2
    return asyncio.run(run(mode, only))


if __name__ == "__main__":
    raise SystemExit(main())
