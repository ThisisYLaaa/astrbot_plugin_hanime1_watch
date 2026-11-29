# Hanime1 作者更新提醒（astrbot_plugin_hanime1_watch）

每天定点检查一批 Hanime1 作者有没有发新作品，有新作品就按你自定义的格式推到指定 QQ 群/私聊。
**没有 WebUI**，作者名单、通知会话、通知格式全部用 `/hanime` 指令管理。

---

## 1. 它怎么工作

1. 到达设定时刻（默认每天 **22:00**），按作者逐个请求
   `https://hanime1.me/search?query=[作者]&sort=最新上市&page=N`；
2. 列表里**没见过的作品地址**就算新作品；第 1 页全是老作品就停止翻页（日常基本每个作者 1 个请求）；
3. 只对确认是新作品的那几条打开 `/watch?v=ID` 详情页，补全精确上架日期和标签；
4. 按 `notification_format` 渲染，发到所有已绑定的会话；
5. 全部写进 `data/plugin_data/astrbot_plugin_hanime1_watch/`。

两个特殊行为：
- **首次见到某位作者时自动建基线**：只记录、不推送，避免刚加作者就被历史作品刷屏；
- **重启补跑**：如果今天该跑的点已经过了、而今天还没跑过，启动 90 秒后补一次（可关）。

推送是「**发出去了才算推送过**」：新作品先记成 `pending`，真的发送成功后才标 `announced`。
所以没配会话、代理挂了、平台报错都不会把作品吞掉——`/hanime 状态` 里的「待推送」会一直留着，
绑定会话后的下一轮自动补推（单轮上限 `max_items_per_run`，剩下的继续排队）。

## 2. 启用

插件目录放在 `data/plugins/astrbot_plugin_hanime1_watch/` 后，**重启 AstrBot**（或从面板插件页重载）
即可加载。首次启动会在 `data/config/` 生成 `astrbot_plugin_hanime1_watch_config.json`。

> 没有 WebUI 也能配：面板「插件 → Hanime1 作者更新提醒 → 配置」里改 `target_sessions` 填 UMO，
> 就相当于永久绑定通知会话；`/hanime 通知到` 是临时给当前会话加一个，两者合并。
> 这一项默认留空；要固定接收人就在这里填自己的会话 UMO（形如 `aiocqhttp:FriendMessage:123456`）。

⚠️ 本机直连 `hanime1.me` 会超时，插件默认走 Clash 代理 `http://127.0.0.1:7890`。
代理端口变了就到面板配置里改 `proxy`。

## 3. 指令

| 指令 | 说明 |
| --- | --- |
| `/hanime` | 状态：调度、下次检查、作者数、已录入作品数、通知会话数、上次结果 |
| `/hanime 作者` | 作者名单 + 每位已录入条数（有错会标 ⚠️） |
| `/hanime 会话` | 通知会话列表 |
| `/hanime 格式` | 查看当前格式、全部占位符 |
| `/hanime 预览` | 用现有数据渲染一条通知，只回给自己（不打扰群里） |
| `/hanime 帮助` | 完整帮助 |

管理类（**仅管理员**）：

| 指令 | 说明 |
| --- | --- |
| `/hanime 添加 <作者名>` | 多个用 `,` `，` `、` 分隔；作者名里可以有空格 |
| `/hanime 删除 <作者名>` | 同时清掉该作者已录入的作品 |
| `/hanime 通知到` | 把**当前会话**设为通知目标 |
| `/hanime 通知到 <UMO>` | 指定会话，如 `aiocqhttp:GroupMessage:123456` |
| `/hanime 取消通知 [UMO]` | 移除通知目标（不带参数=移除当前会话） |
| `/hanime 格式 <模板>` | 改通知格式，换行写 `\n` |
| `/hanime 格式 重置` | 恢复默认格式 |
| `/hanime 检查 [作者]` | 立刻检查一次（会推送） |
| `/hanime 预载入 [作者]` | 只录入当前作品、不推送 |
| `/hanime 重置 <作者> 确认` | 清空该作者记录，下次检查重新建基线 |

## 4. 通知格式

每条作品渲染一次，多条之间空一行；整批消息前加 `batch_header`。

默认模板：

```
🎬 {作者} 更新了
📌 {标题}
⏱ {时长}　📅 {日期}　👁 {播放量}
🔗 {链接}
```

可用占位符（中文/英文都认）：

| 占位符 | 含义 |
| --- | --- |
| `{作者}` `{author}` | 作者名（站点显示名） |
| `{标题}` `{title}` | 标题（去掉开头的 `[作者]`） |
| `{完整标题}` `{raw_title}` | 原始标题 |
| `{时长}` `{duration}` | 如 `07:00` |
| `{日期}` `{date}` | 上架日期；详情页没抓到时带 `~` 表示估算 |
| `{相对时间}` `{relative}` | 搜索页的「5天前」 |
| `{播放量}` `{views}` | 如 `38.6万` |
| `{播放量数字}` `{views_raw}` | 如 `386000` |
| `{链接}` `{url}` | 作品地址 |
| `{视频ID}` `{vid}` | `watch?v=` 后的数字 |
| `{序号}` `{index}` | 本轮第几条 |
| `{标签}` `{tags}` | 详情页标签，顿号分隔（需开着 `detail_fetch`） |

批级占位符（只用在 `batch_header` / `batch_footer` 里）：`{今日}` `{更新数}` `{作者数}` `{当前时间}`。

未识别的占位符会原样保留（方便发现拼错），可以用 `{` 之外的文字包住它。

示例——只要一行：

```
/hanime 格式 【{作者}】{标题}（{时长}）\n{链接}
```

## 5. 配置项（`data/config/astrbot_plugin_hanime1_watch_config.json` 或面板）

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `enable` | true | 自动检查总开关（关掉后手动 `/hanime 检查` 仍可用） |
| `target_sessions` | `[]` | **默认通知会话**（UMO 列表）。和 `/hanime 通知到` 是合并关系，两边都发；留空则只发指令绑定的 |
| `authors` | 空 | **作者名单**，面板里加/删作者。非空时以它为准并同步写回 `authors.json`；`/hanime 添加\|删除` 也会同步改这一项 |
| `schedule_time` | `22:00` | 每天几点检查 |
| `timezone_offset` | `8.0` | 按哪个时区算 22:00 |
| `proxy` | `http://127.0.0.1:7890` | 必须走代理，留空=直连 |
| `fallback_direct` | true | 代理不通时回退直连一次 |
| `request_timeout` | 20 | 单请求超时（秒） |
| `request_interval_ms` | 800 | 请求间隔，防封 |
| `retry_times` | 2 | 失败重试次数 |
| `check_max_pages` | 3 | 日常检查最多翻几页 |
| `preload_max_pages` | 10 | 预载入最多翻几页 |
| `detail_fetch` | true | 新作品是否抓详情页补精确日期/标签 |
| `detail_max_items` | 20 | 单轮最多补几条详情 |
| `notification_format` | 见上 | 每条作品的模板 |
| `batch_header` / `batch_footer` | 见上 | 整批的开头/结尾 |
| `item_separator` | 空行 | 条目之间的分隔 |
| `max_items_per_message` | 8 | 超过就分条发送 |
| `max_items_per_run` | 20 | 单轮最多推几条，其余只记录 |
| `notify_empty` | false | 没更新也发一条 |
| `catch_up` | true | 重启后补跑当天漏掉的一次 |
| `send_error_alert` | true | 全部失败时往会话发告警 |

## 6. 数据文件（`data/plugin_data/astrbot_plugin_hanime1_watch/`）

| 文件 | 内容 |
| --- | --- |
| `authors.json` | `{"authors": ["作者A", ...]}`；面板配置里的「作者名单」是它的可编辑镜像（配置非空时以配置为准） |
| `works.json` | 已录入作品：键是作品地址，值是标题/时长/播放量/日期/标签/首次见到时间/`state`（baseline·pending·announced） |
| `targets.json` | 通知会话（UMO）列表 |
| `state.json` | 上次检查时间、每位作者最近结果 |

全部是「临时文件 + 原子替换」写入，进程被杀不会留下半个 JSON。

> 手改 `authors.json` 后要重载插件（或重启 AstrBot）才生效；用 `/hanime 添加|删除` 则是即时生效的。

## 7. 常见问题

- **没有推送**：`/hanime 状态` 看「通知会话」是不是 0；是 0 就在目标群里发 `/hanime 通知到`。
  如果那里显示「待推送：N 条」，说明作品已经在库里等着，绑定后下一轮就会补推。
- **某位作者一直 ⚠️**：`/hanime 作者` 会显示错误原因；多半是代理没开或作者名写错。
- **日期带 `~`**：说明这条的精确日期没抓到（详情页失败或关了 `detail_fetch`），日期是按「5天前」这类相对时间估的。
- **`/hanime 检查` 没反应**：如果正好在跑定时检查，会回「已有任务在运行」。
- **改了 `schedule_time` / `enable` 不生效**：这两项在插件启动时读进内存，改完要重载插件（或重启）。

## 8. 开发者

测试与自检脚本都在作者本地保留，**本仓库不含 `_selftest.py` / `tests/`**，clone 下来没有这些文件是正常的：

- `_selftest.py`：离线单测（解析 / 模板 / 存储 / schema），把 `astrbot` 打桩后直接跑解析函数，不联网；
- `tests/integration_fake_event.py`：假 event / 假 context 跑一遍指令与推送（其中一条要真联网抓指定作者，需代理）；
- `tests/schedule_fire_test.py`：把 `schedule_time` 设成 1 分钟后，实测调度真的会触发（约 2 分钟）。

想自己复刻这套测试，注意两点：用 AstrBot 的内嵌解释器，路径按自己的安装位置替换；夹具 HTML 用合成页面就行，只要保持站点的选择器结构。
- `tools/preload_cli.py`：不启动 AstrBot 也能预载入/检查（写同一份数据，不推送）
- 解析选择器沿用另一个独立项目 IwaratownX 的 `search_engine.py` / `models/video.py`（不在本仓库内），补了 `span.subtitle-time`。
