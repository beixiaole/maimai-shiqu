# 麦麦识曲（github.beixiaole.maimai-shiqu）

面向 MaiBot SDK 2.x 的一体化**多平台歌词识曲 + 真实音频听歌鉴赏 + 歌词本管理**插件。独立运行、零强依赖，并支持在配置中可选开启与 `bilibili-autopilot` 的刷B站听歌联动。

> 本插件由 [beixiaole](https://github.com/beixiaole) 开发并发布，开发及社区规范适配过程由 **Gemini Neon（Google Antigravity）** 协助完成。

## 核心特性

- **多平台顺序识曲**：默认优先 0 延迟模糊速查本地歌词本（命中直接附带历史听感），未命中再依次在 **QQ音乐 → 酷狗音乐 → 网易云音乐 → 咪咕音乐** 搜索并核验完整歌词相似度；同平台多首高分并列时自动交由快速模型甄别原唱与翻唱/Live 版本。
- **真实音频听歌鉴赏**：调用支持 `input_audio` 的多模态音频模型（如百炼 `qwen3.5-omni-plus`、`qwen3-omni-flash`）真实收听歌曲曲调、编曲与人声情感，默认轻量 MP3 异步转码，降低内存占用与上传超时风险。
- **单曲锁 + 缓存直出**：显式歌曲 ID 命中有效听感缓存时直接复用本地档案，**0 音频下载、0 转码、0 模型调用**，防止重复扣费。
- **听歌同时并发补词**：听歌同时并发执行四平台/B站CC 顺序补词（网易云音乐 → 酷狗音乐 → QQ音乐 → 咪咕音乐 → B站中文CC字幕），支持对历史无词曲目一键批量补全。
- **统一档案与模糊召回**：听歌档案（`music_reviews.jsonl`）与歌词本（`lyrics_book.jsonl`）按 `(平台, id)` 幂等去重融合，支持错别字与断句模糊召回。
- **WebUI 一体化管理**：提供「主动听歌」「歌词识曲」「歌词本」三个管理页面，支持页内查看、编辑、在线重抓、批量补词与删除。

## 暴露工具（Tools）

| 工具名 | 说明 |
| --- | --- |
| `search_song_by_lyrics` | 按歌词片段、歌名或关键词顺序识曲搜歌（本地歌词本 → QQ音乐 → 酷狗 → 网易云 → 咪咕），支持 `auto` / `lyric` / `keyword` 三种模式。 |
| `listen_music_link` | 在用户明确要求听歌/评价时，实听 B站链接/BV号、网易云音乐链接/ID 或含歌名的 QQ音乐分享文案，记录听感并补全歌词。 |
| `music_recall` | 从本地合并听歌档案与歌词本召回听过的歌、歌词全文或听感评价，支持精确与模糊匹配（`list` / `lyrics` / `review` / `all`）。 |

## WebUI 管理页面

1. **主动听歌**：粘贴 B站 / 网易云音乐 / QQ音乐分享文本、链接、BV号、网易云ID 或 `search:歌名`，一键后台实听或批量补全历史缺词，并展示最近听歌记录。
2. **歌词识曲**：在线测试多平台歌词识曲，支持指定补充线索与平台顺序，并可一键实听刚搜到的歌曲。
3. **歌词本**：查看、筛选（有歌词 / 全部已听 / 缺歌词）、忽略标点模糊搜索全部已听曲目与歌词，支持在线重抓歌词、页内编辑（同步听歌档案）与删除。

## 配置说明

插件使用强类型 `MaiShiquConfig`，可在 MaiBot WebUI 插件配置页直接修改并热重载：

- **`[plugin]`**：总开关与配置版本（`1.3.0`）。
- **`[listen]`**：听歌音频模型服务商（`dashscope` / `token-plan` / `siliconflow` / `openrouter` / `custom`）、`api_key`、`model`、`audio_format`（推荐 `mp3`）及 `proxy_mode`（推荐 `auto`，国内服务商直连、海外走系统代理）。
- **`[appreciate]`**：最长收听秒数、听后感字数上限、听感缓存天数、启动自动去重清缓存、歌词宽松模式、四平台补歌词、B站CC歌词回退（独立生效）。
- **`[search]`**：平台搜索顺序（默认 `["qq", "kugou", "netease", "migu"]`）、本地歌词本优先开关与阈值、候选上限、相似度阈值、并列容差、快速模型裁决开关及平台请求代理策略。
- **`[link_card]`**：`listen_music_link` 工具开关，以及可选的群内主动听歌、意图词/称呼/管理员过滤、同群冷却与上下文注入。
- **`[bili_linkage]`**：可选与 `bilibili-autopilot` 刷B站联动（默认关闭，登录凭据复用也默认关闭，按需手动开启），含严格/宽松判定、音乐分区号、排除词（已内置正则排除 `第N期` 分期节目）与语义判定缓存。

## 安装与使用

### 方式一：通过 MaiBot 插件中心安装（推荐）

在 MaiBot WebUI 插件中心搜索 **「麦麦识曲」**（`github.beixiaole.maimai-shiqu`）一键安装。

### 方式二：手动安装

1. 将本仓库克隆或解压到 MaiBot 的 `plugins/github_beixiaole_maimai-shiqu` 目录下。
2. 确保环境已安装依赖：`bilibili-api-python>=17.4.0,<18`、`httpx>=0.27,<1`、`imageio-ffmpeg>=0.4`。
3. 在 MaiBot WebUI 插件配置页填写 `[listen]` 下的音频模型 `api_key`（如阿里云百炼 `qwen3.5-omni-plus`）。
4. 重启 MaiBot 后即可通过对话工具或 WebUI 侧栏「麦麦识曲」使用。

## 注意事项

- 音频鉴赏需要支持 `input_audio` 的多模态模型（如 `qwen3.5-omni-plus` / `qwen3-omni-flash`），纯文本模型或纯 ASR 模型无法生成音乐鉴赏听感。
- 网易云音乐 VIP/无版权单曲可能无法直接获取免费音频流，可改用 B站视频链接实听，或先用「歌词识曲」定位歌曲信息。
- 数据文件 `lyrics_book.jsonl`、`music_reviews.jsonl`、`appreciation_cache.json`、`song_judge_cache.json`、`link_card_seen.json` 保存在插件目录内，**手动覆盖升级插件时请注意提前备份保留**。
