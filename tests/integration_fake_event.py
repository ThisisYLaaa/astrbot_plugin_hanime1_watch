"""插件级联调（用假 event / 假 context，不起 AstrBot、也不往真实会话发消息）。

验证：指令分发、通知渲染与推送调用、_run_once 的基线路径（后者会真联网抓 yeepp）。

跑法（必须用 AstrBot 的内嵌解释器，并且让它能 import 到 astrbot 与 data.plugins；
下面路径按自己的安装位置替换）：
    cd "<ASTRBOT_DIR>\\backend\\app"
    $env:ASTRBOT_ROOT = "<ASTRBOT_DIR>\\Astrbot_Env\\<env_name>"
    $env:PYTHONPATH = "<ASTRBOT_DIR>\\backend\\app;<ASTRBOT_DIR>\\Astrbot_Env\\<env_name>"
    & "<ASTRBOT_DIR>\\backend\\python\\python.exe" <本文件路径>
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import tempfile
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
ASTRBOT_ROOT = PLUGIN_DIR.parents[2]
APP_DIR = ASTRBOT_ROOT.parents[1] / "backend" / "app"
for path in (str(APP_DIR), str(ASTRBOT_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

m = importlib.import_module("data.plugins.astrbot_plugin_hanime1_watch.main")
Store = importlib.import_module("data.plugins.astrbot_plugin_hanime1_watch.store").Store

CONFIG = {
    "enable": True,
    "schedule_time": "22:00",
    "timezone_offset": 8.0,
    "target_sessions": [],
    "authors": [],
    "proxy": "http://127.0.0.1:7890",
    "request_timeout": 25.0,
    "request_interval_ms": 500,
    "retry_times": 1,
    "check_max_pages": 3,
    "preload_max_pages": 3,
    "detail_fetch": True,
    "detail_max_items": 5,
    "notification_format": "🎬 {作者} 更新了\n📌 {标题}\n⏱ {时长}　📅 {日期}　👁 {播放量}\n🔗 {链接}",
    "batch_header": "📺 Hanime1 作者更新 · {今日}（{更新数} 部 / {作者数} 位作者）",
    "batch_footer": "",
    "item_separator": "\n\n",
    "max_items_per_message": 8,
    "max_items_per_run": 20,
    "notify_empty": False,
    "catch_up": False,
    "send_error_alert": True,
}

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  {detail}"))
    if not cond:
        FAILS.append(name)


class FakeChain:
    def __init__(self, text: str) -> None:
        self.text = text


def chain_text(chain) -> str:  # noqa: ANN001
    parts = getattr(chain, "chain", None)
    if parts:
        return "".join(getattr(p, "text", "") for p in parts)
    return getattr(chain, "text", str(chain))


class FakeEvent:
    def __init__(self, message: str, admin: bool = True, umo: str = "aiocqhttp:GroupMessage:123") -> None:
        self.message_str = message
        self.unified_msg_origin = umo
        self._admin = admin
        self.sent: list[str] = []

    def is_admin(self) -> bool:
        return self._admin

    def plain_result(self, text: str) -> str:
        return text

    async def send(self, chain) -> None:  # noqa: ANN001
        self.sent.append(chain_text(chain))


class FakeContext:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send_message(self, umo: str, chain) -> bool:  # noqa: ANN001
        self.sent.append((umo, chain_text(chain)))
        return True


async def collect(gen) -> list[str]:
    out = []
    async for item in gen:
        out.append(item)
    return out


async def test_commands(plugin, tmp) -> None:
    print("[指令分发]")
    plugin._store = Store(tmp)

    event = FakeEvent("/hanime")
    replies = await collect(plugin.hanime(event))
    check("状态", replies and "Hanime1 作者更新提醒" in replies[0], str(replies)[:100])

    event = FakeEvent("/hanime 帮助")
    replies = await collect(plugin.hanime(event))
    check("帮助含预载入", replies and "预载入" in replies[0])

    event = FakeEvent("/hanime 添加 lueluelue, 测试作者")
    replies = await collect(plugin.hanime(event))
    check("添加两个作者", plugin.store.authors == ["lueluelue", "测试作者"], str(plugin.store.authors))
    check("添加回复", replies and "已添加" in replies[0], str(replies)[:120])

    event = FakeEvent("/hanime 作者")
    replies = await collect(plugin.hanime(event))
    check("作者列表", replies and "lueluelue" in replies[0])

    # 真实框架会把 wake_prefix（"/"）剥掉，handler 看到的是 "hanime 作者"
    event = FakeEvent("hanime 作者")
    replies = await collect(plugin.hanime(event))
    check("无前缀形态也能解析", replies and "lueluelue" in replies[0], str(replies)[:80])

    event = FakeEvent("/hanime 添加 lueluelue")
    replies = await collect(plugin.hanime(event))
    check("重复添加提示", replies and "已存在" in replies[0], str(replies)[:80])

    event = FakeEvent("/hanime 通知到")
    replies = await collect(plugin.hanime(event))
    check("绑定当前会话", plugin.store.target_umos() == ["aiocqhttp:GroupMessage:123"], str(plugin.store.target_umos()))
    check("绑定回复", replies and "已把通知会话绑定" in replies[0], str(replies)[:80])

    event = FakeEvent("/hanime 会话")
    replies = await collect(plugin.hanime(event))
    check("会话列表", replies and "aiocqhttp:GroupMessage:123" in replies[0])

    event = FakeEvent("/hanime 格式")
    replies = await collect(plugin.hanime(event))
    check("格式说明含占位符表", replies and "{标题}" in replies[0] and "{播放量}" in replies[0])

    event = FakeEvent("/hanime 格式 <b>{作者}</b>\\n{custom}")
    replies = await collect(plugin.hanime(event))
    check("改格式", plugin.config["notification_format"] == "<b>{作者}</b>\n{custom}", str(plugin.config["notification_format"]))

    event = FakeEvent("/hanime 格式 重置")
    replies = await collect(plugin.hanime(event))
    check("重置格式", plugin.config["notification_format"] == m.DEFAULT_ITEM_FORMAT)

    event = FakeEvent("/hanime 预览")
    replies = await collect(plugin.hanime(event))
    check("预览有输出", bool(event.sent), str(event.sent)[:80])
    check("预览含示例", event.sent and "示例作品标题" in event.sent[0], str(event.sent)[:120])

    event = FakeEvent("/hanime 添加 非管理员", admin=False)
    replies = await collect(plugin.hanime(event))
    check("非管理员被拦", replies and "仅限管理员" in replies[0], str(replies)[:80])

    event = FakeEvent("/hanime 未知子命令 xyz")
    replies = await collect(plugin.hanime(event))
    check("未知子命令", replies and "未知子命令" in replies[0], str(replies)[:80])

    event = FakeEvent("/hanime 删除 测试作者")
    replies = await collect(plugin.hanime(event))
    check("删除作者", plugin.store.authors == ["lueluelue"], str(plugin.store.authors))

    event = FakeEvent("/hanime 重置 lueluelue")
    replies = await collect(plugin.hanime(event))
    check("重置要二次确认", replies and "确认请发" in replies[0], str(replies)[:100])


async def test_push(plugin, tmp) -> None:
    print("[推送]")
    plugin._store = Store(tmp)
    plugin._store.add_author("PastaPaprika")
    plugin._store.add_target("aiocqhttp:GroupMessage:123")
    plugin.context = FakeContext()
    records = [
        {
            "author": "PastaPaprika",
            "title": "新作品 A",
            "duration": "05:00",
            "views": 120000,
            "published": "2026-11-22",
            "published_exact": True,
            "url": "https://hanime1.me/watch?v=1",
            "vid": "1",
            "tags": [],
        },
        {
            "author": "rd",
            "title": "新作品 B",
            "duration": "03:00",
            "views": 500,
            "published": "2026-11-21",
            "published_exact": False,
            "url": "https://hanime1.me/watch?v=2",
            "vid": "2",
            "tags": [],
        },
    ]
    sent = await plugin._push_works(records, ["aiocqhttp:GroupMessage:123"])
    check("发送条数", sent == 1, str(sent))
    text = plugin.context.sent[0][1]
    check("推送含两位作者", "PastaPaprika" in text and "rd" in text, text[:120])
    check("推送含批头", text.startswith("📺 Hanime1 作者更新"), text[:40])
    check("估算日期带 ~", "~2026-11-21" in text, text)


async def test_run_once_baseline(plugin, tmp) -> None:
    print("[_run_once 基线路径]")
    plugin._store = Store(tmp)
    plugin._store.add_author("yeepp")
    summary = await plugin._run_once(trigger="manual")
    check("无异常", not summary["errors"], str(summary["errors"]))
    check("识别为基线", summary["baseline"] == 1, str(summary["baseline"]))
    check("录入若干条", summary["recorded"] >= 1, str(summary["recorded"]))
    check("不推送", summary["sent_messages"] == 0, str(summary["sent_messages"]))
    check("库里已有记录", plugin.store.count_of("yeepp") >= 1, str(plugin.store.count_of("yeepp")))
    check(
        "基线记录不会被当成待推送",
        all(r["state"] == "baseline" for r in plugin.store.works.values()),
        str({r["state"] for r in plugin.store.works.values()}),
    )
    check("没有待推送积压", plugin.store.pending() == [], str(len(plugin.store.pending())))
    # 再跑一次应该 0 新增
    summary2 = await plugin._run_once(trigger="manual")
    check("二次检查 0 新增", summary2["new"] == 0 and summary2["recorded"] == 0, str(summary2))


async def test_pending_lifecycle(plugin, tmp) -> None:
    """新作品先 pending；没有通知会话时不丢；绑定后补推并转 announced。"""
    print("[待推送生命周期]")
    plugin._store = Store(tmp)
    plugin._store.add_author("测试作者")
    plugin._store.upsert(
        "https://hanime1.me/watch?v=old",
        {
            "author": "测试作者",
            "title": "老作品",
            "url": "https://hanime1.me/watch?v=old",
            "published": "2026-11-01",
            "state": "baseline",
        },
    )
    work = m.HanimeWork(
        url="https://hanime1.me/watch?v=new",
        vid="new",
        author="测试作者",
        title="新作品 W1",
        raw_title="[测试作者] 新作品 W1",
        duration="03:00",
        views=100,
        relative="1小時前",
        published_at="2026-11-22",
        published_exact=True,
    )
    calls = {"n": 0}

    async def fake_fetch(client, author, preload=False):  # noqa: ANN001
        calls["n"] += 1
        new = [work] if calls["n"] == 1 else []
        return {"author": author, "baseline": False, "new": new, "pages": 1, "empty": False}

    plugin._fetch_author = fake_fetch  # type: ignore[method-assign]
    plugin.context = FakeContext()

    first = await plugin._run_once(trigger="manual")
    check("第一次发现 1 条", first["new"] == 1, str(first["new"]))
    check("没有会话时先不发", first["sent_messages"] == 0, str(first["sent_messages"]))
    check("记录保持 pending", plugin.store.works["https://hanime1.me/watch?v=new"]["state"] == "pending")

    plugin.store.add_target("aiocqhttp:GroupMessage:123")
    second = await plugin._run_once(trigger="manual")
    check("第二次没有新作品", second["new"] == 0, str(second["new"]))
    check("积压被补推", second["sent_messages"] == 1, str(second["sent_messages"]))
    check("推送内容含标题", plugin.context.sent and "新作品 W1" in plugin.context.sent[0][1])
    check(
        "推完转 announced",
        plugin.store.works["https://hanime1.me/watch?v=new"]["state"] == "announced",
    )
    check("积压清空", plugin.store.pending() == [], str(plugin.store.pending()))

    third = await plugin._run_once(trigger="manual")
    check("不会重复推送", third["sent_messages"] == 0, str(third["sent_messages"]))


async def test_config_targets(plugin, tmp) -> None:
    """配置里的 target_sessions 与指令绑定合并；非法 UMO 被过滤。"""
    print("[配置通知会话]")
    plugin._store = Store(tmp)
    plugin._store.add_author("PastaPaprika")
    plugin.context = FakeContext()

    plugin.config["target_sessions"] = ["aiocqhttp:GroupMessage:999"]
    check("只有配置会话", plugin._all_targets() == ["aiocqhttp:GroupMessage:999"], str(plugin._all_targets()))

    plugin.store.add_target("aiocqhttp:GroupMessage:123")
    check(
        "配置与指令合并",
        plugin._all_targets() == ["aiocqhttp:GroupMessage:999", "aiocqhttp:GroupMessage:123"],
        str(plugin._all_targets()),
    )

    plugin.config["target_sessions"] = ["bad-umo", "aiocqhttp:GroupMessage:999"]
    check(
        "非法 UMO 被过滤",
        plugin._all_targets() == ["aiocqhttp:GroupMessage:999", "aiocqhttp:GroupMessage:123"],
        str(plugin._all_targets()),
    )

    plugin.config["target_sessions"] = "aiocqhttp:FriendMessage:1, aiocqhttp:GroupMessage:2"
    check(
        "字符串按逗号拆分",
        plugin._all_targets()[:2] == ["aiocqhttp:FriendMessage:1", "aiocqhttp:GroupMessage:2"],
        str(plugin._all_targets()),
    )

    # 只配了配置会话、targets.json 为空时，也要能发出去
    plugin.config["target_sessions"] = ["aiocqhttp:GroupMessage:999"]
    plugin.store.remove_target("aiocqhttp:GroupMessage:123")
    records = [{"author": "PastaPaprika", "title": "配置推送", "url": "https://hanime1.me/watch?v=x",
                "duration": "01:00", "views": 1, "published": "2026-11-22", "published_exact": True}]
    sent = await plugin._push_works(records, plugin._all_targets())
    check("配置会话能收到", sent == 1 and plugin.context.sent[-1][0] == "aiocqhttp:GroupMessage:999", str(plugin.context.sent))

    event = FakeEvent("/hanime 会话")
    replies = await collect(plugin.hanime(event))
    check("会话列表标出配置来源", replies and "配置 target_sessions" in replies[0], str(replies)[:120])

    plugin.config["target_sessions"] = []


async def test_config_authors(plugin, tmp) -> None:
    """面板配置里的作者名单：空则回填、非空则以它为准；指令增删同步维护。"""
    print("[配置作者名单]")
    plugin._store = Store(tmp)
    plugin._store.add_author("旧作者")
    plugin.config["authors"] = []
    plugin._sync_authors_from_config()
    check("空配置时回填 authors.json", plugin.config["authors"] == ["旧作者"], str(plugin.config["authors"]))

    plugin.config["authors"] = ["作者A", "作者B"]
    plugin._sync_authors_from_config()
    check("非空配置以它为准", plugin.store.authors == ["作者A", "作者B"], str(plugin.store.authors))
    check("authors.json 已落盘", Store(tmp).authors == ["作者A", "作者B"], str(Store(tmp).authors))

    plugin._sync_author_to_config("作者C", True)
    check("指令加作者同步到配置", plugin.config["authors"] == ["作者A", "作者B", "作者C"], str(plugin.config["authors"]))
    plugin._sync_author_to_config("作者A", False)
    check("指令删作者同步到配置", plugin.config["authors"] == ["作者B", "作者C"], str(plugin.config["authors"]))


async def main() -> int:
    plugin = m.Hanime1WatchPlugin(context=FakeContext(), config=dict(CONFIG))
    with tempfile.TemporaryDirectory() as tmp:
        await test_commands(plugin, tmp)
    with tempfile.TemporaryDirectory() as tmp:
        await test_push(plugin, tmp)
    with tempfile.TemporaryDirectory() as tmp:
        await test_run_once_baseline(plugin, tmp)
    with tempfile.TemporaryDirectory() as tmp:
        await test_pending_lifecycle(plugin, tmp)
    with tempfile.TemporaryDirectory() as tmp:
        await test_config_targets(plugin, tmp)
    with tempfile.TemporaryDirectory() as tmp:
        await test_config_authors(plugin, tmp)
    print()
    if FAILS:
        print(f"❌ {len(FAILS)} 项失败: {FAILS}")
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
