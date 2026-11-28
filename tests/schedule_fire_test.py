"""调度实测：把 schedule_time 设成「1 分钟后」，看 _scheduler_loop 会不会自己跑一轮。

只写临时目录，不碰真实 plugin_data。
跑法：cd backend/app; PYTHONPATH 带上 app 与 Astrbot root；内嵌解释器执行本文件。
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
ASTRBOT_ROOT = PLUGIN_DIR.parents[2]
APP_DIR = ASTRBOT_ROOT.parents[1] / "backend" / "app"
for path in (str(APP_DIR), str(ASTRBOT_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

m = importlib.import_module("data.plugins.astrbot_plugin_hanime1_watch.main")
Store = importlib.import_module("data.plugins.astrbot_plugin_hanime1_watch.store").Store


class FakeContext:
    async def send_message(self, umo, chain):  # noqa: ANN001
        return True


async def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        # 用插件自己的时区算目标，别直接吃本机 naive 时间（换台机器就不是 +8 了）
        tz = timezone(timedelta(hours=8))
        target = datetime.now(tz) + timedelta(minutes=1)
        cfg = {
            "enable": True,
            "schedule_time": target.strftime("%H:%M"),
            "timezone_offset": 8.0,
            "catch_up": False,
            "proxy": "http://127.0.0.1:7890",
            "request_timeout": 25.0,
            "request_interval_ms": 400,
            "retry_times": 1,
            "check_max_pages": 1,
            "preload_max_pages": 1,
            "detail_fetch": False,
            "notification_format": "{作者} - {标题}",
            "batch_header": "",
            "batch_footer": "",
        }
        plugin = m.Hanime1WatchPlugin(context=FakeContext(), config=dict(cfg))
        plugin._data_dir = lambda: Path(tmp)  # type: ignore[method-assign]
        seed = Store(tmp)
        seed.add_author("yeepp")
        plugin._store = seed

        print(f"now={datetime.now():%H:%M:%S} 计划={target:%H:%M}")
        await plugin.initialize()
        started = time.time()
        fired = False
        while time.time() - started < 150:
            await asyncio.sleep(2)
            state = plugin.store.state
            if state.get("last_run_at"):
                fired = True
                print(f"触发了！last_run_at={state['last_run_at']} trigger={state.get('last_trigger')}")
                break
        await plugin.terminate()
        print("后台任务已取消:", plugin._task is None)
        print("库里录入:", plugin.store.count_of("yeepp"))
        if not fired:
            print("❌ 150 秒内没触发")
            return 1
        print("✅ 调度链路正常")
        return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
