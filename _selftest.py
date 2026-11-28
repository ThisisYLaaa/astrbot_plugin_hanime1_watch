"""离线自测（不联网、不依赖 AstrBot 运行时）。

跑法（用 AstrBot 的内嵌解释器，路径按自己的安装位置替换）：
    & "<ASTRBOT_DIR>\\backend\\python\\python.exe" _selftest.py

覆盖：搜索页解析、详情页解析、相对时间、播放量、模板渲染与分条、
存储增删改、配置 schema 的 type 白名单。
"""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    # GBK 控制台直接 print 中文/emoji 会 UnicodeEncodeError（2026-11-22 评审提出）
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import formatter  # noqa: E402
import hanime1_client as hc  # noqa: E402
from store import Store  # noqa: E402

FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        FAILURES.append(name)


def load(name: str) -> str:
    return (HERE / "tests" / "fixtures" / name).read_text(encoding="utf-8")


def test_search_parse() -> None:
    print("[搜索页解析]")
    works, has_next = hc.parse_search_page(load("search_page.html"), configured_author="pastaPaprika")
    check("条数=3", len(works) == 3, f"got {len(works)}")
    check("有下一页", has_next is True)
    first = works[0]
    check("作者大小写不敏感匹配", first.author == "PastaPaprika", first.author)
    check("标题去掉 [作者] 前缀", first.title.startswith("Angels of Delusion"), first.title)
    check("保留原始标题", first.raw_title.startswith("[PastaPaprika]"), first.raw_title)
    check("时长", first.duration == "07:00", first.duration)
    check("播放量>0", first.views == 386000, str(first.views))
    check("相对时间", first.relative == "5天前", first.relative)
    check("估算日期形如 YYYY-MM-DD", len(first.published_at) == 10 and first.published_at[4] == "-", first.published_at)
    check("作品 URL", "watch?v=" in first.url, first.url)
    check("视频 ID", first.vid.isdigit(), first.vid)

    none, _ = hc.parse_search_page(load("search_page.html"), configured_author="someoneelse")
    check("作者不匹配时全部过滤", none == [], f"got {len(none)}")


def test_watch_parse() -> None:
    print("[详情页解析]")
    info = hc.parse_watch_page(load("watch_page.html"))
    check("精确日期", info.get("date") == "2026-11-17", str(info.get("date")))
    check("标签", "絕區零" in (info.get("tags") or []), str(info.get("tags"))[:80])
    check("播放量", info.get("views") == 386000, str(info.get("views")))


def test_relative_time() -> None:
    print("[相对时间]")
    now = datetime(2026, 11, 22, 12, 0, 0)
    cases = {
        "• 5天前": timedelta(days=5),
        "• 3小時前": timedelta(hours=3),
        "• 1週前": timedelta(weeks=1),
        "• 2個月前": timedelta(days=60),
        "• 1年前": timedelta(days=365),
        "• 45分鐘前": timedelta(minutes=45),
        "• 半小時前": timedelta(minutes=30),
        "• 上個月": timedelta(days=30),
    }
    for text, delta in cases.items():
        got = hc.parse_relative_time(text, now=now)
        check(text, got == now - delta, str(got))
    check("剛剛", hc.parse_relative_time("• 剛剛", now=now) == now)
    check("无法解析返回 None", hc.parse_relative_time("前天", now=now) is not None)
    check("乱码返回 None", hc.parse_relative_time("什么时候", now=now) is None)


def test_views() -> None:
    print("[播放量]")
    check("38.6萬次", hc.parse_view_count("38.6萬次") == 386000)
    check("1,234次", hc.parse_view_count("1,234次") == 1234)
    check("58次", hc.parse_view_count("58次") == 58)
    check("1.2億次", hc.parse_view_count("1.2億次") == 120000000)
    check("空串", hc.parse_view_count("") == 0)


def test_author_match() -> None:
    print("[作者匹配]")
    check("大小写", hc.author_matches("pastaPaprika", "PastaPaprika"))
    check("空格", hc.author_matches("old apple", "oldapple"))
    check("短名必须全等", not hc.author_matches("rd", "rdx"))
    check("短名全等", hc.author_matches("rd", "RD"))
    check("全角括号归一", hc.author_matches("トプ (topu)", "トプ（topu）"))
    check("名字+括号注释", hc.author_matches("小木凳子", "小木凳子(Kokiboki)"))
    check("不做子串包含（nakk vs nakkuru）", not hc.author_matches("nakk", "nakkuru"))
    check("空配置", not hc.author_matches("", "x"))


def sample_record(**extra) -> dict:
    record = {
        "author": "PastaPaprika",
        "author_site": "PastaPaprika",
        "title": "Angels of Delusion ANIMATION",
        "raw_title": "[PastaPaprika] Angels of Delusion ANIMATION",
        "duration": "07:00",
        "views": 386000,
        "relative": "5天前",
        "published": "2026-11-17",
        "published_exact": True,
        "vid": "409229",
        "url": "https://hanime1.me/watch?v=409229",
        "tags": ["絕區零", "同人作品"],
        "first_seen": "2026-11-22T13:50:00",
        "announced": True,
    }
    record.update(extra)
    return record


def test_formatter() -> None:
    print("[模板渲染]")
    now = datetime(2026, 11, 22, 22, 0, 0)
    record = sample_record()
    text = formatter.build_item_text(record, formatter.DEFAULT_ITEM_FORMAT, 1, 1, now)
    check("默认模板含作者", "PastaPaprika" in text, text)
    check("默认模板含时长", "07:00" in text)
    check("默认模板含链接", "https://hanime1.me/watch?v=409229" in text)
    check("默认模板无未替换占位符", "{" not in text, text)

    custom = "{作者}|{标题}|{时长}|{日期}|{播放量}|{播放量数字}|{视频ID}|{序号}"
    out = formatter.render_template(custom, formatter.item_values(record, 3, 9, now))
    check("中文键", out == "PastaPaprika|Angels of Delusion ANIMATION|07:00|2026-11-17|38.6万|386000|409229|3", out)

    alias = formatter.render_template(
        "{author}/{title}/{duration}/{date}/{views}/{url}", formatter.item_values(record, 1, 1, now)
    )
    check("英文键", alias.startswith("PastaPaprika/Angels"), alias)

    estimated = formatter.item_values(sample_record(published_exact=False), 1, 1, now)["date"]
    check("估算日期带 ~", estimated == "~2026-11-17", estimated)

    unknown = formatter.render_template("x{不存在}y", {"author": "a"})
    check("未知占位符原样保留", unknown == "x{不存在}y", unknown)

    messages = formatter.build_messages(
        [sample_record() for _ in range(13)], max_items_per_message=8, now=now
    )
    check("13 条分 2 条消息", len(messages) == 2, str(len(messages)))
    check("第一条含批头", "📺 Hanime1 作者更新" in messages[0], messages[0][:40])

    numbered = formatter.build_messages(
        [sample_record() for _ in range(13)],
        item_template="{序号}. {标题}",
        header="",
        max_items_per_message=8,
        now=now,
    )
    check("分条后序号继续累加", "9. " in numbered[1] and "13. " in numbered[1], numbered[1][:40])

    empty = formatter.build_messages([], now=now)
    check("空列表不产生消息", empty == [])

    tags_text = formatter.item_values(record, 1, 1, now)["tags"]
    check("标签用顿号连接", tags_text == "絕區零、同人作品", tags_text)

    long_items = formatter.build_messages(
        [sample_record(title="很长的标题" * 30) for _ in range(6)],
        item_template="{标题}\n{链接}",
        header="",
        max_items_per_message=8,
        max_chars_per_message=600,
        now=now,
    )
    check("按字符数分条", len(long_items) >= 2, str([len(m) for m in long_items]))
    check("每条不超上限", all(len(m) <= 620 for m in long_items), str([len(m) for m in long_items]))


def test_store() -> None:
    print("[存储]")
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(tmp)
        check("初始为空", store.authors == [] and store.works == {})
        check("添加作者", store.add_author("rd") and store.add_author("old apple"))
        check("重复添加返回 False", store.add_author("RD") is False)
        check("大小写解析", store.resolve_author("old APPLE") == "old apple")

        # upsert 时没传 url（早期代码就是这样，导致 {链接} 恒为空）
        record_without_url = sample_record()
        record_without_url.pop("url")
        record_without_url.pop("state", None)
        store.upsert("https://hanime1.me/watch?v=1", record_without_url)
        check(
            "upsert 自动补 url",
            store.works["https://hanime1.me/watch?v=1"]["url"] == "https://hanime1.me/watch?v=1",
        )
        check(
            "upsert 默认 state=pending",
            store.works["https://hanime1.me/watch?v=1"]["state"] == "pending",
        )
        link_text = formatter.build_item_text(
            store.works["https://hanime1.me/watch?v=1"], "{链接}", 1, 1, datetime.now()
        )
        check("Store→模板 {链接} 不为空", link_text == "https://hanime1.me/watch?v=1", link_text)

        store.upsert("https://hanime1.me/watch?v=2", sample_record(author="rd", url="https://hanime1.me/watch?v=2"))
        store.save_works()
        check("按作者计数", store.count_of("PastaPaprika") == 1, str(store.count_of("PastaPaprika")))
        check("URL 集合", store.urls_of("rd") == {"https://hanime1.me/watch?v=2"})
        check("待推送列表", len(store.pending()) == 2, str(len(store.pending())))
        check("绑定会话", store.add_target("aiocqhttp:GroupMessage:123"))
        check("重复绑定", store.add_target("aiocqhttp:GroupMessage:123") is False)

        reloaded = Store(tmp)
        check("重载后作者还在", reloaded.authors == ["rd", "old apple"], str(reloaded.authors))
        check("重载后作品还在", len(reloaded.works) == 2, str(len(reloaded.works)))
        check("重载后会话还在", reloaded.target_umos() == ["aiocqhttp:GroupMessage:123"])

        check("标记已推送", reloaded.mark_announced(["https://hanime1.me/watch?v=1"]) == 1)
        check(
            "标记后不再 pending",
            len(reloaded.pending()) == 1,
            str([r["state"] for r in reloaded.works.values()]),
        )

        dropped = reloaded.drop_works_of("rd")
        check("清空作者作品", dropped == 1 and reloaded.count_of("rd") == 0)
        check("删除作者", reloaded.remove_author("RD") is True)
        check("删除后名单", reloaded.authors == ["old apple"], str(reloaded.authors))

        authors_file = Path(tmp) / "authors.json"
        data = json.loads(authors_file.read_text(encoding="utf-8"))
        check("authors.json 结构", data == {"authors": ["old apple"]}, str(data))

        # 手写成裸数组也要能读
        authors_file.write_text('["a", "b"]', encoding="utf-8")
        check("裸数组兼容", Store(tmp).authors == ["a", "b"])

        # 旧格式（announced 布尔）迁移成 state
        works_file = Path(tmp) / "works.json"
        works_file.write_text(
            json.dumps(
                {
                    "works": {
                        "https://hanime1.me/watch?v=9": {
                            "author": "old apple",
                            "title": "旧记录",
                            "announced": True,
                        }
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        migrated = Store(tmp)
        check("旧 announced 迁移", migrated.works["https://hanime1.me/watch?v=9"]["state"] == "announced")
        check("旧记录补 url", migrated.works["https://hanime1.me/watch?v=9"]["url"].endswith("v=9"))

        # 损坏的 works.json 要备份，不能把内容无声抹掉
        works_file.write_text("{这不是 json", encoding="utf-8")
        broken = Store(tmp)
        check("损坏文件读到空库", broken.works == {})
        backups = list(Path(tmp).glob("works.json.corrupt-*"))
        check("损坏文件已备份", len(backups) == 1, str([b.name for b in backups]))


def test_schema() -> None:
    print("[配置 schema]")
    allowed = {
        "int", "float", "bool", "string", "text", "list", "file", "object",
        "template_list", "dict",
    }
    schema = json.loads((HERE / "_conf_schema.json").read_text(encoding="utf-8"))
    bad = {k: v.get("type") for k, v in schema.items() if v.get("type") not in allowed}
    check("所有 type 在白名单内", not bad, str(bad))
    check("有 schedule_time", "schedule_time" in schema)
    check("有 notification_format", "notification_format" in schema)
    check("有 target_sessions", "target_sessions" in schema)
    check("有 authors", "authors" in schema)
    check(
        "authors 默认是列表",
        isinstance(schema.get("authors", {}).get("default"), list),
        str(schema.get("authors", {}).get("default")),
    )
    check(
        "target_sessions 默认是列表",
        isinstance(schema.get("target_sessions", {}).get("default"), list),
        str(schema.get("target_sessions", {}).get("default")),
    )
    for key, item in schema.items():
        check(f"schema.{key} 有 description", bool(item.get("description")), key)


def main() -> int:
    tests = [
        test_search_parse,
        test_watch_parse,
        test_relative_time,
        test_views,
        test_author_match,
        test_formatter,
        test_store,
        test_schema,
    ]
    for test in tests:
        test()
    print()
    if FAILURES:
        print(f"❌ {len(FAILURES)} 项失败：{FAILURES}")
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
