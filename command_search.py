"""/歌 指令搜歌与 /确认数字 音乐卡片发送模块。

特点：
1. /歌 <内容> [平台] 复用 SearchService.search_ranked_candidates（多平台搜索 + 规则打分 + 翻唱降权 + 去重 + fast_model 智能判断），
   回复不走主对话 Replyer 润色，固定纯文本返回「序号. 歌名-唱者」简洁列表；
2. /确认<数字> 根据最近 5 分钟内待确认列表直接通过 ctx.send.custom("music", ...) 发送 QQ/网易云原生音乐卡片，
   不支持卡片的平台或发送失败时优雅回退为纯文本链接提示。
"""

from __future__ import annotations

import re
import time
from typing import Any

from maibot_sdk import Command

from .search_platforms import (
    PLATFORM_ALIASES,
    PLATFORM_LABELS,
    SongCandidate,
)

SONG_COMMAND_PATTERN = r"^\s*[/／](?:歌|搜歌)(?:\s+(?P<args>[\s\S]*))?$"
SONG_CONFIRM_PATTERN = r"^\s*[/／]确认\s*(?P<index>\d+)\s*$"

_SONG_COMMAND_RE = re.compile(SONG_COMMAND_PATTERN)
_SONG_CONFIRM_RE = re.compile(SONG_CONFIRM_PATTERN)

_PENDING_TTL_SEC = 300.0
_PENDING_MAX_ENTRIES = 200

_ALL_PLATFORMS: tuple[str, ...] = ("qq", "kugou", "netease", "migu")
_PLATFORM_SHORT_TIPS: dict[str, str] = {
    "qq": "QQ音乐(qq)",
    "kugou": "酷狗音乐(kugou)",
    "netease": "网易云音乐(netease)",
    "migu": "咪咕音乐(migu)",
}


def parse_song_command_args(raw_args: str) -> tuple[str, str | None]:
    """解析 /歌 后方参数，返回 (query, platform | None)。

    规则：
    - 空白返回 ("", None)；
    - 至少 2 个空白分段且最后一段匹配平台别名时，提取为目标平台，前面拼回 query；
    - 否则整体作为 query，平台为 None（走默认平台策略）。
    """
    cleaned = str(raw_args or "").strip()
    if not cleaned:
        return "", None
    tokens = cleaned.split()
    if len(tokens) >= 2:
        maybe_platform = PLATFORM_ALIASES.get(tokens[-1].casefold())
        if maybe_platform:
            query = " ".join(tokens[:-1]).strip()
            if query:
                return query, maybe_platform
    return " ".join(tokens), None


def format_song_command_help() -> str:
    """生成 /歌 用法帮助文本。"""
    all_tips = " / ".join(_PLATFORM_SHORT_TIPS[p] for p in _ALL_PLATFORMS)
    return (
        "🎵 指令搜歌用法：/歌 <歌名/歌词/关键词> [平台]\n"
        "示例：/歌 晴天 网易云  或  /歌 晴天\n"
        "回复 /确认序号（如 /确认1）获取音乐卡片\n"
        f"可选平台：{all_tips}"
    )


def format_song_command_results(
    query: str,
    primary_platform: str,
    candidates: list[SongCandidate],
    *,
    specified_platform: bool,
    used_platforms: list[str] | None = None,
    fallback_from: str | None = None,
) -> str:
    """将搜歌结果渲染为固定纯文本「序号. 歌名-唱者」简洁列表（不输出链接与专辑杂项）。"""
    plats = [p for p in (used_platforms or []) if p] or ([primary_platform] if primary_platform else [])
    plat_desc = " / ".join(PLATFORM_LABELS.get(p, p) for p in plats) if plats else "未知平台"
    if fallback_from and fallback_from != primary_platform:
        from_label = PLATFORM_LABELS.get(fallback_from, fallback_from)
        plat_desc = f"{plat_desc}，已从{from_label}自动切换"

    lines: list[str] = [f"🎵 搜歌结果（{plat_desc}）："]
    for idx, cand in enumerate(candidates, start=1):
        artist_part = (cand.artists or "").strip() or "未知歌手"
        lines.append(f"{idx}. {cand.title}-{artist_part}")
    lines.append("回复 /确认序号（如 /确认1）获取音乐卡片")

    if not specified_platform:
        used_set = set(plats)
        other_plats = [p for p in _ALL_PLATFORMS if p not in used_set]
        if not other_plats:
            other_plats = [p for p in _ALL_PLATFORMS if p != primary_platform]
        others = " / ".join(_PLATFORM_SHORT_TIPS[p] for p in other_plats)
        lines.append(f"💡 也可指定平台：/歌 {query} 平台（可选：{others}）")

    return "\n".join(lines)


def format_song_command_not_found(query: str, target_platform: str | None) -> str:
    all_tips = " / ".join(_PLATFORM_SHORT_TIPS[p] for p in _ALL_PLATFORMS)
    if target_platform:
        plat_label = PLATFORM_LABELS.get(target_platform, target_platform)
        return (
            f"🎵 未在「{plat_label}」找到与「{query}」相关的歌曲。\n"
            f"💡 可换其他平台重试：/歌 {query} 平台（可选：{all_tips}）"
        )
    return f"🎵 各音乐平台均未找到与「{query}」相关的歌曲。\n💡 可检查关键词或指定平台重试（可选：{all_tips}）"


def resolve_music_card_payload(cand: SongCandidate) -> tuple[str, str] | None:
    """判定候选歌曲是否可直发标准音乐卡片，返回 (card_type, numeric_id) 或 None。

    遵循 QQ/网易云标准卡片规范：
    - qq -> extra["numeric_id"]（纯 ASCII 数字）-> ("qq", numeric_id)
    - netease -> song_id（纯 ASCII 数字）-> ("163", numeric_id)
    - 其他平台（kugou / migu）或缺失纯数字 ID -> None
    """
    if cand.platform == "qq":
        nid = str(cand.extra.get("numeric_id") or "").strip()
        if nid and nid.isascii() and nid.isdecimal():
            return "qq", nid
        return None
    if cand.platform == "netease":
        nid = str(cand.song_id or "").strip()
        if nid and nid.isascii() and nid.isdecimal():
            return "163", nid
        return None
    return None


def _extract_user_id(kwargs: dict[str, Any]) -> str:
    """从 Command 回调参数中提取发送者用户 ID（兼容多种 SDK 字段）。"""
    for key in ("user_id", "sender_id"):
        val = kwargs.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    msg = kwargs.get("message")
    if msg is not None:
        for attr in ("user_id", "sender_id"):
            val = getattr(msg, attr, None)
            if val is not None and str(val).strip():
                return str(val).strip()
        user_info = getattr(msg, "user_info", None)
        if user_info is not None:
            val = getattr(user_info, "user_id", None)
            if val is not None and str(val).strip():
                return str(val).strip()
    return ""


class CommandSearchMixin:
    """承载 /歌 指令搜歌与 /确认数字 音乐卡片发送的 @Command 处理器。"""

    def _get_pending_store(self) -> dict[tuple[str, str], dict[str, Any]]:
        store = getattr(self, "_pending_song_choices", None)
        if store is None:
            store = {}
            setattr(self, "_pending_song_choices", store)
        return store

    def _prune_pending_store(self, now: float | None = None) -> dict[tuple[str, str], dict[str, Any]]:
        store = self._get_pending_store()
        ts_now = time.time() if now is None else now
        expired_keys = [
            key
            for key, rec in store.items()
            if (ts_now - float(rec.get("ts", 0.0))) > _PENDING_TTL_SEC
        ]
        for key in expired_keys:
            store.pop(key, None)
        if len(store) > _PENDING_MAX_ENTRIES:
            sorted_keys = sorted(store.keys(), key=lambda k: float(store[k].get("ts", 0.0)))
            overflow = len(store) - _PENDING_MAX_ENTRIES
            for key in sorted_keys[:overflow]:
                store.pop(key, None)
        return store

    def _save_pending_candidates(
        self,
        stream_id: str,
        user_id: str,
        query: str,
        candidates: list[SongCandidate],
    ) -> None:
        if not candidates:
            return
        now = time.time()
        store = self._prune_pending_store(now)
        payload = {"ts": now, "query": query, "candidates": list(candidates)}
        if user_id:
            store[(stream_id, user_id)] = payload
        store[(stream_id, "")] = payload
        self._prune_pending_store(now)

    def _load_pending_candidates(self, stream_id: str, user_id: str) -> list[SongCandidate] | None:
        store = self._prune_pending_store()
        if user_id:
            rec = store.get((stream_id, user_id))
            if rec and rec.get("candidates"):
                return list(rec["candidates"])
        rec_stream = store.get((stream_id, ""))
        if rec_stream and rec_stream.get("candidates"):
            return list(rec_stream["candidates"])
        return None

    async def _send_command_reply(self, reply: str, stream_id: str) -> None:
        if not stream_id:
            return
        try:
            await self.ctx.send.text(reply, stream_id)
        except Exception as exc:
            self._get_logger().warning("[麦麦识曲] 指令发送文本回复失败 (stream_id=%s): %s", stream_id, exc)

    @Command(
        "song_search",
        description="使用 /歌 <关键词/歌词> [平台] 智能搜歌，纯文本返回「歌名-唱者」列表并支持 /确认数字 发送音乐卡片",
        pattern=SONG_COMMAND_PATTERN,
    )
    async def handle_song_command(self, stream_id: str = "", **kwargs: Any) -> tuple[bool, str, bool]:
        if not (self.config.plugin.enabled and self.config.command_search.enabled):
            return False, "", False

        matched_groups = kwargs.get("matched_groups")
        raw_args = ""
        if isinstance(matched_groups, dict) and "args" in matched_groups:
            raw_args = str(matched_groups.get("args") or "")
        elif "args" in kwargs and kwargs.get("args") is not None:
            raw_args = str(kwargs.get("args") or "")
        else:
            raw_text = str(kwargs.get("text") or "")
            m = _SONG_COMMAND_RE.match(raw_text)
            if m is not None:
                raw_args = str(m.group("args") or "")

        query, target_platform = parse_song_command_args(raw_args)
        if not query:
            reply = format_song_command_help()
            await self._send_command_reply(reply, stream_id)
            return True, reply, True

        limit = max(1, min(10, int(self.config.command_search.max_results)))
        user_id = _extract_user_id(kwargs)

        ranked = await self._search_service.search_ranked_candidates(
            query,
            platform=target_platform,
            limit=limit,
        )
        candidates: list[SongCandidate] = list(ranked.get("candidates") or [])

        if candidates:
            self._save_pending_candidates(stream_id, user_id, query, candidates)
            reply = format_song_command_results(
                query,
                str(ranked.get("primary_platform") or candidates[0].platform),
                candidates,
                specified_platform=bool(target_platform),
                used_platforms=list(ranked.get("used_platforms") or []),
                fallback_from=ranked.get("fallback_from"),
            )
        else:
            reply = format_song_command_not_found(query, target_platform)

        await self._send_command_reply(reply, stream_id)
        return True, reply, True

    @Command(
        "song_confirm",
        description="使用 /确认<数字>（如 /确认1）从最近搜歌结果中发送 QQ/网易云音乐卡片（不支持的平台自动回退链接）",
        pattern=SONG_CONFIRM_PATTERN,
    )
    async def handle_song_confirm(self, stream_id: str = "", **kwargs: Any) -> tuple[bool, str, bool]:
        if not (self.config.plugin.enabled and self.config.command_search.enabled):
            return False, "", False

        matched_groups = kwargs.get("matched_groups")
        raw_index = ""
        if isinstance(matched_groups, dict) and "index" in matched_groups:
            raw_index = str(matched_groups.get("index") or "")
        elif "index" in kwargs and kwargs.get("index") is not None:
            raw_index = str(kwargs.get("index") or "")
        else:
            raw_text = str(kwargs.get("text") or "")
            m = _SONG_CONFIRM_RE.match(raw_text)
            if m is not None:
                raw_index = str(m.group("index") or "")

        user_id = _extract_user_id(kwargs)
        candidates = self._load_pending_candidates(stream_id, user_id)
        if not candidates:
            reply = "🎵 当前没有待确认的搜歌列表（或已过期），请先发送 /歌 <内容> [平台] 搜歌。"
            await self._send_command_reply(reply, stream_id)
            return True, reply, True

        try:
            idx = int(raw_index.strip())
        except (TypeError, ValueError):
            idx = -1

        if idx < 1 or idx > len(candidates):
            reply = f"🎵 序号无效，请输入 1 ~ {len(candidates)}（例如 /确认1）。"
            await self._send_command_reply(reply, stream_id)
            return True, reply, True

        cand = candidates[idx - 1]
        artist_part = (cand.artists or "").strip() or "未知歌手"
        plat_label = PLATFORM_LABELS.get(cand.platform, cand.platform)
        card_payload = resolve_music_card_payload(cand)

        if card_payload is None:
            if cand.url:
                reply = (
                    f"🎵 {cand.title}-{artist_part}（{plat_label}，当前适配器暂不支持该平台音乐卡片，已附上链接）\n"
                    f"🔗 {cand.url}"
                )
            else:
                reply = f"🎵 {cand.title}-{artist_part}（{plat_label}，当前适配器暂不支持该平台音乐卡片）"
            await self._send_command_reply(reply, stream_id)
            return True, reply, True

        card_type, numeric_id = card_payload
        try:
            sent = await self.ctx.send.custom(
                "music",
                {"type": card_type, "id": numeric_id},
                stream_id,
            )
        except NotImplementedError:
            sent = False
        except Exception as exc:
            self._get_logger().warning(
                "[麦麦识曲] /确认 发送音乐卡片异常 (stream_id=%s, type=%s, id=%s): %s",
                stream_id,
                card_type,
                numeric_id,
                exc,
            )
            err_reply = "🎵 音乐卡片发送状态未知，请查看聊天记录或稍后重试。"
            await self._send_command_reply(err_reply, stream_id)
            return False, err_reply, True

        if sent:
            return True, f"已发送音乐卡片：{cand.title}-{artist_part}", True

        lines = [f"🎵 {cand.title}-{artist_part}（{plat_label}，音乐卡片发送失败，已回退链接）"]
        if cand.url:
            lines.append(f"🔗 {cand.url}")
        fallback_reply = "\n".join(lines)
        await self._send_command_reply(fallback_reply, stream_id)
        return True, fallback_reply, True
