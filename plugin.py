"""麦麦识曲（github.beixiaole.maimai-shiqu）：多平台歌词识曲 + /歌指令搜歌与/确认音乐卡片 + 可选音频听歌鉴赏 + 歌词本管理。

核心能力：
1. 多平台顺序识曲（本地歌词本 → QQ音乐 → 酷狗音乐 → 网易云音乐 → 咪咕音乐），多首高分并列自动交快速模型甄别；
2. /歌 前缀指令智能搜歌（保留快速模型筛选原唱，不走主对话润色，纯文本返回「歌名-唱者」列表），并支持 /确认数字 发送 QQ/网易云原生音乐卡片；
3. 可选开启真实音频听歌鉴赏（默认关闭），支持 MP3 轻量转码、单曲防重入锁、听感缓存 0 下载直出与四平台/B站CC 并发补词；
4. 统一听歌档案与歌词本托管于独立 data_dir 并支持历史数据平滑迁移，支持 WebUI 一体化管理与可选刷B站联动。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict

from maibot_sdk import MaiBotPlugin, Tool
from maibot_sdk.types import ToolParameterInfo, ToolParamType

from .appreciator import MusicAppreciator
from .bili_linkage import BiliLinkageManager
from .command_search import CommandSearchMixin
from .config import MaiShiquConfig, PLUGIN_VERSION
from .link_monitor import LinkMonitor
from .search_platforms import MultiPlatformMusicClient
from .search_service import SearchService
from .storage import (
    DataPaths,
    PLUGIN_DIR,
    migrate_legacy_data,
    run_storage_maintenance,
)
from .webui_api import WebUIAPIMixin


class MaiShiquPlugin(WebUIAPIMixin, CommandSearchMixin, MaiBotPlugin):
    """麦麦识曲：多平台歌词识曲 + /歌指令搜歌 + 可选音频听歌鉴赏 + 歌词本管理。"""

    config_model = MaiShiquConfig

    def __init__(self) -> None:
        super().__init__()
        self._paths: DataPaths = DataPaths.from_dir(PLUGIN_DIR)
        self._search_client: MultiPlatformMusicClient | None = None
        self._maintenance_task: asyncio.Task | None = None
        self._backfill_task: asyncio.Task | None = None
        self._bg_tasks: set[asyncio.Task] = set()
        self._job: str = ""
        self._operation: str = "尚未执行主动听歌"
        self._backfill_status: str = ""
        self._last_search_result: str = "尚未执行识曲测试"
        self._last_search_hit: dict[str, Any] | None = None

        self._search_service = SearchService(self)
        self._appreciator = MusicAppreciator(self)
        self._bili_linkage = BiliLinkageManager(self)
        self._link_monitor = LinkMonitor(self)

    def _spawn_bg(self, coro: Any) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _resolve_data_paths(self) -> DataPaths:
        """在 on_load 中按 ctx.paths.data_dir 初始化数据路径，并平滑迁移旧目录持久化文件。"""
        ctx_paths = getattr(self._ctx, "paths", None) if self._ctx is not None else None
        ctx_data_dir = getattr(ctx_paths, "data_dir", None) if ctx_paths is not None else None
        if ctx_data_dir:
            target_dir = Path(ctx_data_dir)
            paths = DataPaths.from_dir(target_dir)
            paths.ensure_dir()
            legacy_dirs = [
                PLUGIN_DIR,
                target_dir.parent / "local.maimai-shiqu",
                PLUGIN_DIR.parent / "local_maimai-shiqu",
            ]
            migrate_legacy_data(target_dir, legacy_dirs=legacy_dirs, logger=self._get_logger())
            self._paths = paths
        else:
            self._paths.ensure_dir()
        return self._paths

    def _get_search_client(self) -> MultiPlatformMusicClient:
        if self._search_client is None:
            self._search_client = MultiPlatformMusicClient(
                timeout_sec=self.config.search.request_timeout_sec,
                use_system_proxy=self.config.search.use_system_proxy,
            )
        return self._search_client

    # 便于测试与子组件替换的委托钩子
    async def _fetch_track(self, spec: str, bili_client: Any = None, *, fetch_lyrics: bool = True) -> dict[str, Any]:
        return await self._appreciator.fetch_track(spec, bili_client=bili_client, fetch_lyrics=fetch_lyrics)

    async def _listen(self, audio_b64: str, title: str, audio_format: str = "wav") -> str:
        return await self._appreciator.listen(audio_b64, title, audio_format=audio_format)

    def _listen_trust_env(self) -> bool:
        return self._appreciator.listen_trust_env()

    async def _listen_and_record_track(
        self,
        spec: str,
        *,
        bili_client: Any = None,
        wait_lyrics_sec: float = 6.0,
    ) -> tuple[dict[str, Any], str, bool, bool]:
        return await self._appreciator.listen_and_record_track(
            spec, bili_client=bili_client, wait_lyrics_sec=wait_lyrics_sec
        )

    def _run_storage_maintenance(self) -> dict[str, int]:
        return run_storage_maintenance(
            self._paths,
            cache_days=float(self.config.appreciate.cache_days),
            judge_cache_days=float(self.config.bili_linkage.judge_cache_days),
            logger=self._get_logger(),
        )

    async def on_load(self) -> None:
        self._resolve_data_paths()
        self._get_search_client()
        if not self.config.plugin.enabled:
            self._get_logger().info("[麦麦识曲] 配置禁用，跳过初始化")
            return
        if self.config.appreciate.dedupe_on_load:
            self._maintenance_task = asyncio.create_task(asyncio.to_thread(self._run_storage_maintenance))
        self._bili_linkage.sync_config()
        self._link_monitor.sync_config()
        self._get_logger().info(
            "[麦麦识曲] v%s 已加载 (data_dir=%s, listen_enabled=%s, command_search=%s, bili_linkage=%s, platforms=%s)",
            PLUGIN_VERSION,
            self._paths.data_dir,
            self.config.listen.enabled,
            self.config.command_search.enabled,
            self.config.bili_linkage.enabled,
            self.config.search.platform_order,
        )

    async def on_unload(self) -> None:
        self._bili_linkage.stop()
        self._link_monitor.stop()
        for task in (self._maintenance_task, self._backfill_task):
            if task is not None and not task.done():
                task.cancel()
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        self._bg_tasks.clear()
        self._maintenance_task = None
        self._backfill_task = None
        if self._search_client is not None:
            await self._search_client.close()
            self._search_client = None
        self._get_logger().info("[麦麦识曲] 已卸载")

    async def on_config_update(self, scope: str, config_data: Dict[str, Any], version: str) -> None:
        del config_data, version
        if scope != "self":
            return
        if self._search_client is not None:
            await self._search_client.close()
            self._search_client = None
        self._get_search_client()
        self._bili_linkage.sync_config()
        self._link_monitor.sync_config()
        self._get_logger().info(
            "[麦麦识曲] 配置已热重载 (listen_enabled=%s, bili_linkage=%s, command_search=%s)",
            self.config.listen.enabled,
            self._bili_linkage.is_wanted,
            self.config.command_search.enabled,
        )

    # =========================================================================
    # 对话工具声明（3 个 @Tool 薄委托）
    # =========================================================================

    @Tool(
        "search_song_by_lyrics",
        description=(
            "按歌词片段、歌名或关键词顺序识曲搜歌。默认先0延迟速查麦麦本地歌词本（命中附带历史听感），"
            "未命中则依次在 QQ音乐 → 酷狗音乐 → 网易云音乐 → 咪咕音乐搜索并核验歌词相似度；"
            "同平台多首高分并列时自动交由快速模型甄别。"
        ),
        parameters=[
            ToolParameterInfo(
                name="query",
                param_type=ToolParamType.STRING,
                description="要搜索的歌词片段、歌名或关键词",
                required=True,
            ),
            ToolParameterInfo(
                name="hint",
                param_type=ToolParamType.STRING,
                description="可选补充线索（如歌手名、语种、原唱/翻唱偏好、曲风等），用于辅助多候选判断",
                required=False,
            ),
            ToolParameterInfo(
                name="platforms",
                param_type=ToolParamType.STRING,
                description="可选指定在线平台顺序，逗号分隔（如 qq,kugou,netease,migu）；留空使用默认顺序",
                required=False,
            ),
            ToolParameterInfo(
                name="search_mode",
                param_type=ToolParamType.STRING,
                description="搜索模式：auto（默认兼顾歌词与关键词）、lyric（仅按歌词相似度）、keyword（按歌名/歌手优先）",
                required=False,
                enum_values=["auto", "lyric", "keyword"],
                default="auto",
            ),
        ],
    )
    async def handle_search_song_by_lyrics(
        self,
        query: str = "",
        hint: str = "",
        platforms: str = "",
        search_mode: str = "auto",
        **kwargs: Any,
    ) -> dict[str, Any]:
        del kwargs
        return await self._search_service.search_song_by_lyrics(
            query=query,
            hint=hint,
            platforms=platforms,
            search_mode=search_mode,
        )

    @Tool(
        "listen_music_link",
        description=(
            "仅当用户或群友明确要求你听、评价、鉴赏某首歌（如@你、喊名字、说「听一下/评价/好听吗」等）时调用；"
            "别人仅分享链接未叫你听时不要调用。需在插件配置开启模型听歌后生效；支持B站链接/BV号、网易云音乐链接/ID，"
            "以及含歌名的QQ音乐分享文案。会真实收听音频返回听感，并自动四平台补全歌词记入本地档案与歌词本，不会发B站评论。"
        ),
        parameters=[
            ToolParameterInfo(
                name="link",
                param_type=ToolParamType.STRING,
                description="B站/网易云音乐/QQ音乐分享文本、链接、短链、BV号或网易云歌曲ID",
                required=True,
            ),
        ],
    )
    async def tool_listen_music_link(self, link: str = "", **kwargs: Any) -> str:
        del kwargs
        return await self._appreciator.listen_music_link(link=link)

    @Tool(
        "music_recall",
        description=(
            "查询麦麦本地听歌档案与歌词本中听过的歌、歌词全文与听感评价（支持无歌词曲目与错字/片段模糊召回）。"
            "仅在用户询问听过什么歌、某首歌的歌词或听感评价时调用，不要凭记忆编造，别人没问不要主动调。"
        ),
        parameters=[
            ToolParameterInfo(
                name="query",
                param_type=ToolParamType.STRING,
                description="歌名、歌手或歌词片段；留空查询最近听过的歌",
                required=False,
                default="",
            ),
            ToolParameterInfo(
                name="days",
                param_type=ToolParamType.INTEGER,
                description="查询最近天数，默认 7；填 0 表示查全部历史",
                required=False,
                default=7,
            ),
            ToolParameterInfo(
                name="kind",
                param_type=ToolParamType.STRING,
                description="返回内容类型：list（歌单列表）、lyrics（歌词全文）、review（听感评价）、all（全部摘要）",
                required=False,
                enum_values=["list", "lyrics", "review", "all"],
                default="list",
            ),
        ],
    )
    async def tool_music_recall(self, query: str = "", days: int = 7, kind: str = "list", **kwargs: Any) -> str:
        del kwargs
        return await self._search_service.recall_music(query=query, days=days, kind=kind)


def create_plugin() -> MaiShiquPlugin:
    """创建麦麦识曲插件实例。"""
    return MaiShiquPlugin()
