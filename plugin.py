"""麦麦识曲（github.beixiaole.maimai-shiqu）：多平台歌词识曲 + 音频真实听歌鉴赏 + 歌词本管理。

核心能力：
1. 多平台顺序识曲（本地歌词本 → QQ音乐 → 酷狗音乐 → 网易云音乐 → 咪咕音乐），多首高分并列自动交快速模型甄别；
2. 真实音频听歌鉴赏，支持 MP3 轻量转码、单曲防重入锁、听感缓存 0 下载直出，以及音频鉴赏与四平台/B站CC 并发补词；
3. 统一听歌档案与歌词本模糊召回，支持 WebUI 主动听歌、在线识曲测试、歌词本浏览/编辑/重抓与历史批量补词；
4. 可选开启与 bilibili-autopilot 的刷B站听歌联动，独立模式下零耦合运行。
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict

import httpx
from maibot_sdk import API, MaiBotPlugin, Tool
from maibot_sdk.types import ToolParameterInfo, ToolParamType

from .config import MaiShiquConfig, PLUGIN_VERSION
from .matcher import MatchScore, clean_lyric_lines, score_candidate
from .search_platforms import (
    MultiPlatformMusicClient,
    PLATFORM_LABELS,
    SongCandidate,
    normalize_platform_list,
)
from .storage import (
    STORAGE_LOCK,
    VOCALISTS,
    _atomic_write_many,
    _dedupe_jsonl_file,
    _extract_credits,
    _extract_singer,
    _extract_tuner,
    _find_lyric_index,
    _jsonl_text,
    _load_lyrics_entries as _storage_load_lyrics_entries,
    _load_merged_music_records as _storage_load_merged_music_records,
    _matches_record,
    _prune_cache_dict,
    _upsert_jsonl_record,
)

PLUGIN_DIR = Path(__file__).resolve().parent
REVIEW_PATH = PLUGIN_DIR / "music_reviews.jsonl"
LYRICS_PATH = PLUGIN_DIR / "lyrics_book.jsonl"
JUDGE_CACHE_PATH = PLUGIN_DIR / "song_judge_cache.json"

_JSON_OBJECT_RE = re.compile(r"\{[^{}]*\}", re.DOTALL)
_EPISODE_EXCLUDE_RE = re.compile(r"第\s*\d+\s*期")
_DOMESTIC_LISTEN_PROVIDERS = {"dashscope", "token-plan", "siliconflow"}
_INFO_CACHE_MAX = 500
_SEEN_LINKS_MAX = 2000

_HINT_VARIANT_KEYWORDS = (
    "翻唱", "cover", "live", "现场", "dj", "remix", "伴奏", "纯音乐",
    "清唱", "弹唱", "钢琴版", "吉他版", "戏腔", "女声版", "男声版",
    "女生版", "男生版", "合唱版", "翻调", "加速版", "降速版",
)
_HINT_GENERIC_TERMS = (
    "原唱版", "原唱", "原版", "标准版", "录音室版", "官方版", "官方",
    "完整版", "高清", "无损", "中文", "国语", "华语", "普通话",
    "日文", "日语", "英文", "英语", "粤语", "韩语", "韩文",
    "纯音乐", "现场", "live", "女声", "男声", "女生", "男生",
    "抒情", "摇滚", "古风", "民谣", "电音", "二次元", "动漫",
    "bgm", "插曲", "主题曲", "片尾曲", "片头曲", "老歌", "新歌",
    "音乐", "歌曲", "翻唱", "cover",
)
_HINT_FILLER_RE = re.compile(r"^(?:只要|想要|想听|找|求|要|偏|偏好|希望是|应该是|是)|(?:版本|版|唱的|的歌|这首|的)$")

PROVIDER_BASE = {
    "dashscope": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "token-plan": "https://token-plan.maas.qianwenaiapi.com/compatible-mode/v1",
    "siliconflow": "https://api.siliconflow.cn/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "custom": "",
}


def _load_lyrics_entries(path: Path | None = None) -> list[dict[str, Any]]:
    return _storage_load_lyrics_entries(path or LYRICS_PATH)


def _load_merged_music_records(
    lyrics_path: Path | None = None,
    review_path: Path | None = None,
) -> list[dict[str, Any]]:
    return _storage_load_merged_music_records(lyrics_path or LYRICS_PATH, review_path or REVIEW_PATH)


@dataclass
class ScoredCandidate:
    """带相似度评分的歌曲候选。"""

    candidate: SongCandidate
    match: MatchScore


def _sort_key(item: ScoredCandidate) -> tuple[float, int, float, float]:
    return (
        item.match.score,
        0 if item.match.is_variant else 1,
        item.match.lyric_score,
        item.match.meta_score,
    )


def _dedupe_scored(items: list[ScoredCandidate]) -> list[ScoredCandidate]:
    deduped: list[ScoredCandidate] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        key = (
            item.candidate.title.casefold().strip(),
            item.candidate.artists.casefold().strip(),
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


def _parse_judge_response(raw_text: str, candidate_count: int) -> tuple[int | None, str]:
    text = (raw_text or "").strip()
    if not text:
        return None, ""
    candidates_json: list[str] = [text]
    for match in _JSON_OBJECT_RE.finditer(text):
        candidates_json.append(match.group(0))
    for snippet in candidates_json:
        try:
            obj = json.loads(snippet)
        except Exception:
            continue
        if isinstance(obj, dict) and "choice" in obj:
            try:
                choice = int(obj["choice"])
            except (TypeError, ValueError):
                continue
            reason = str(obj.get("reason") or "").strip()
            if 0 <= choice <= candidate_count:
                return choice, reason
    m = re.search(r"\b(\d+)\b", text)
    if m:
        choice = int(m.group(1))
        if 0 <= choice <= candidate_count:
            return choice, ""
    return None, ""


def _local_hit_conflicts_with_hint(hint: str, title: str, artists: str, is_variant: bool) -> bool:
    """判断本地歌词本高分命中是否与用户补充线索存在实质冲突（避免通用偏好词误拒本地命中）。"""
    hint_low = (hint or "").strip().lower()
    if not hint_low:
        return False
    hay = f"{title} {artists}".lower()

    # 1. 显式版本偏好冲突检查
    if ("原唱" in hint_low or "原版" in hint_low) and is_variant:
        return True
    for marker in _HINT_VARIANT_KEYWORDS:
        if marker in hint_low and marker not in hay:
            return True

    # 2. 剥离通用偏好词与口语修饰词后，仅对明确实体线索（如歌手名）做冲突校验
    specific_tokens: list[str] = []
    for raw_tok in re.split(r"[\s,，、/；;|+]+", hint_low):
        tok = raw_tok.strip()
        if not tok:
            continue
        for _ in range(3):
            cleaned = _HINT_FILLER_RE.sub("", tok).strip()
            if cleaned == tok:
                break
            tok = cleaned
        for g in _HINT_GENERIC_TERMS:
            tok = tok.replace(g, "").strip()
        for _ in range(2):
            tok = _HINT_FILLER_RE.sub("", tok).strip()
        if len(tok) >= 2:
            specific_tokens.append(tok)

    if not specific_tokens:
        return False
    return not any(tok in hay for tok in specific_tokens)


class MaiShiquPlugin(MaiBotPlugin):
    """麦麦识曲：多平台歌词识曲 + 真实音频听歌鉴赏 + 歌词本管理。"""

    config_model = MaiShiquConfig

    def __init__(self) -> None:
        super().__init__()
        self._original_understand = None
        self._client_cls = None
        self._mount_task: asyncio.Task | None = None
        self._link_task: asyncio.Task | None = None
        self._maintenance_task: asyncio.Task | None = None
        self._backfill_task: asyncio.Task | None = None
        self._bg_tasks: set[asyncio.Task] = set()
        self._mounted = False
        self._cache_path = PLUGIN_DIR / "appreciation_cache.json"
        self._auto_cooldown: dict[str, float] = {}
        self._inflight_locks: dict[str, asyncio.Lock] = {}
        self._search_client: MultiPlatformMusicClient | None = None
        self._job = ""
        self._operation = "尚未执行主动听歌"
        self._backfill_status = ""
        self._last_search_result = "尚未执行识曲测试"
        self._last_search_hit: dict[str, Any] | None = None
        self._info_cache: dict[str, tuple[str, int]] = {}

    def _spawn_bg(self, coro: Any) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _get_song_lock(self, key: str) -> asyncio.Lock:
        lock = self._inflight_locks.get(key)
        if lock is None:
            if len(self._inflight_locks) > 256:
                for k in list(self._inflight_locks.keys())[:128]:
                    if not self._inflight_locks[k].locked():
                        self._inflight_locks.pop(k, None)
            lock = asyncio.Lock()
            self._inflight_locks[key] = lock
        return lock

    @staticmethod
    def _cache_key(platform: str, ident: str) -> str:
        plat = str(platform or "").strip().lower()
        rid = str(ident or "").strip()
        if plat == "bilibili":
            return rid
        return f"{plat}:{rid}"

    @staticmethod
    def _parse_explicit_spec(spec: str) -> tuple[str, str] | None:
        """从 spec 中提取可提前确定缓存键的显式 (platform, id)；search: 等动态检索返回 None。"""
        s = (spec or "").strip()
        if not s:
            return None
        if ":" in s and not s[1:3] == ":\\":
            plat, ident = s.split(":", 1)
            plat = plat.strip().lower()
            ident = ident.strip()
        elif s.upper().startswith("BV"):
            plat, ident = "bilibili", s
        else:
            return None
        if plat in ("bilibili", "bili") and ident.upper().startswith("BV"):
            return "bilibili", ident
        if plat in ("netease", "ncm") and ident.isdigit():
            return "netease", ident
        return None

    def _build_cached_track(
        self,
        platform: str,
        ident: str,
        cache_entry: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """缓存命中时优先从本地合并档案构造 track，其次使用缓存条目内元信息；返回 (track, found_in_records)。"""
        default_url = (
            f"https://www.bilibili.com/video/{ident}"
            if platform == "bilibili"
            else (f"https://music.163.com/#/song?id={ident}" if platform == "netease" else "")
        )
        c_title = str((cache_entry or {}).get("title") or "").strip()
        c_artist = str((cache_entry or {}).get("artist") or "").strip()
        c_url = str((cache_entry or {}).get("url") or "").strip()
        track: dict[str, Any] = {
            "platform": platform,
            "id": ident,
            "title": c_title or ident,
            "artist": c_artist,
            "lyrics": "",
            "lyrics_source": "",
            "ncm_id": int(ident) if platform == "netease" and ident.isdigit() else 0,
            "url": c_url or default_url,
        }
        found_in_records = False
        for rec in _load_merged_music_records():
            if _matches_record(rec, ident, platform):
                found_in_records = True
                if str(rec.get("歌名", "") or "").strip():
                    track["title"] = str(rec["歌名"]).strip()
                if str(rec.get("唱者", "") or "").strip():
                    track["artist"] = str(rec["唱者"]).strip()
                if str(rec.get("url", "") or "").strip():
                    track["url"] = str(rec["url"]).strip()
                if str(rec.get("歌词", "") or "").strip():
                    track["lyrics"] = str(rec["歌词"])
                    track["lyrics_source"] = str(rec.get("歌词来源", "") or "")
                break
        return track, found_in_records

    def _listen_trust_env(self) -> bool:
        mode = str(getattr(self.config.listen, "proxy_mode", "auto") or "auto").strip().lower()
        if mode == "direct":
            return False
        if mode == "system":
            return True
        provider = str(self.config.listen.provider or "").strip().lower()
        return provider not in _DOMESTIC_LISTEN_PROVIDERS

    def _get_search_client(self) -> MultiPlatformMusicClient:
        if self._search_client is None:
            self._search_client = MultiPlatformMusicClient(
                timeout_sec=self.config.search.request_timeout_sec,
                use_system_proxy=self.config.search.use_system_proxy,
            )
        return self._search_client

    async def on_load(self) -> None:
        self._get_search_client()
        if not self.config.plugin.enabled:
            self.ctx.logger.info("[麦麦识曲] 配置禁用，跳过初始化")
            return
        if self.config.appreciate.dedupe_on_load:
            self._maintenance_task = asyncio.create_task(asyncio.to_thread(self._run_storage_maintenance))
        if self.config.bili_linkage.enabled:
            self._mount_task = asyncio.create_task(self._mount_when_ready())
        if self.config.link_card.auto_listen:
            self._link_task = asyncio.create_task(self._auto_link_loop())
        self.ctx.logger.info(
            "[麦麦识曲] v%s 已加载 (独立模式=%s, B站联动=%s, platforms=%s, local_first=%s, listen_model=%s)",
            PLUGIN_VERSION,
            not self.config.bili_linkage.enabled,
            self.config.bili_linkage.enabled,
            self.config.search.platform_order,
            self.config.search.check_local_book_first,
            self.config.listen.model,
        )

    def _run_storage_maintenance(self) -> dict[str, int]:
        """启动维护：对歌词本/听歌档案去重，并清理过期听感与语义判定缓存。"""
        ly_before, ly_after = _dedupe_jsonl_file(LYRICS_PATH)
        rv_before, rv_after = _dedupe_jsonl_file(REVIEW_PATH)
        pruned_app = 0
        pruned_judge = 0
        try:
            with STORAGE_LOCK:
                if self._cache_path.exists():
                    raw_c = json.loads(self._cache_path.read_text(encoding="utf-8"))
                    cleaned_c, pruned_app = _prune_cache_dict(raw_c, float(self.config.appreciate.cache_days))
                    if pruned_app > 0:
                        _atomic_write_many([(self._cache_path, json.dumps(cleaned_c, ensure_ascii=False))])
        except Exception:
            pass
        try:
            with STORAGE_LOCK:
                if JUDGE_CACHE_PATH.exists():
                    raw_j = json.loads(JUDGE_CACHE_PATH.read_text(encoding="utf-8"))
                    cleaned_j, pruned_judge = _prune_cache_dict(raw_j, float(self.config.bili_linkage.judge_cache_days))
                    if pruned_judge > 0:
                        _atomic_write_many([(JUDGE_CACHE_PATH, json.dumps(cleaned_j, ensure_ascii=False))])
        except Exception:
            pass
        if (ly_before != ly_after) or (rv_before != rv_after) or pruned_app or pruned_judge:
            self.ctx.logger.info(
                "[麦麦识曲] 存储维护完成: 歌词本 %d->%d，听歌档案 %d->%d，清理过期缓存 听感=%d / 判定=%d",
                ly_before, ly_after, rv_before, rv_after, pruned_app, pruned_judge,
            )
        return {
            "lyrics_removed": ly_before - ly_after,
            "reviews_removed": rv_before - rv_after,
            "appreciation_cache_pruned": pruned_app,
            "judge_cache_pruned": pruned_judge,
        }

    async def on_unload(self) -> None:
        for task in (self._mount_task, self._link_task, self._maintenance_task, self._backfill_task):
            if task is not None and not task.done():
                task.cancel()
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        self._bg_tasks.clear()
        self._mount_task = None
        self._link_task = None
        self._maintenance_task = None
        self._backfill_task = None
        self._unmount()
        if self._search_client is not None:
            await self._search_client.close()
            self._search_client = None
        self.ctx.logger.info("[麦麦识曲] 已卸载")

    async def on_config_update(self, scope: str, config_data: Dict[str, Any], version: str) -> None:
        del config_data, version
        if scope != "self":
            return
        if self._search_client is not None:
            await self._search_client.close()
            self._search_client = None
        self._get_search_client()
        want_mount = bool(self.config.plugin.enabled and self.config.bili_linkage.enabled)
        if want_mount and not self._mounted and (self._mount_task is None or self._mount_task.done()):
            self._mount_task = asyncio.create_task(self._mount_when_ready())
        elif not want_mount:
            if self._mount_task is not None and not self._mount_task.done():
                self._mount_task.cancel()
            self._mount_task = None
            if self._mounted:
                self._unmount()
        if self.config.plugin.enabled and self.config.link_card.auto_listen:
            if self._link_task is None or self._link_task.done():
                self._link_task = asyncio.create_task(self._auto_link_loop())
        elif self._link_task is not None:
            if not self._link_task.done():
                self._link_task.cancel()
            self._link_task = None
        self.ctx.logger.info("[麦麦识曲] 配置已热重载 (B站联动=%s)", want_mount)

    # =========================================================================
    # 一、多平台歌词识曲核心（本地歌词本速查 + 四平台顺序搜歌 + 快速模型甄别）
    # =========================================================================

    def _search_local_book(
        self,
        query: str,
        *,
        search_mode: str,
        lyrics_path: Path | None = None,
        review_path: Path | None = None,
    ) -> tuple[ScoredCandidate | None, str]:
        """0 延迟速查本地歌词本（融合听感评价），返回 (最高分命中, 对应听感评价)。"""
        entries = [
            rec
            for rec in _load_merged_music_records(lyrics_path, review_path)
            if str(rec.get("歌词", "") or "").strip()
        ]
        if not entries:
            return None, ""
        best_scored: ScoredCandidate | None = None
        best_review = ""
        for entry in entries:
            title = str(entry.get("歌名", "") or "").strip()
            singer = str(entry.get("唱者", "") or "").strip()
            raw_ly = str(entry.get("歌词", "") or "")
            if not title and not raw_ly:
                continue
            ly_lines = clean_lyric_lines(raw_ly)
            match = score_candidate(query, title, singer, "", ly_lines, search_mode=search_mode)
            cand = SongCandidate(
                platform="local_book",
                song_id=str(entry.get("id", "") or ""),
                title=title,
                artists=singer,
                album=f"原平台:{entry.get('平台', '')}",
                url=str(entry.get("url", "") or ""),
                lyric_lines=ly_lines,
            )
            scored = ScoredCandidate(candidate=cand, match=match)
            if best_scored is None or _sort_key(scored) > _sort_key(best_scored):
                best_scored = scored
                best_review = str(entry.get("评价", "") or "")

        if best_scored is None or best_scored.match.score < self.config.search.local_book_threshold:
            return None, ""
        return best_scored, best_review

    async def _judge_tied_candidates(
        self,
        *,
        query: str,
        hint: str,
        platform_label: str,
        tied: list[ScoredCandidate],
    ) -> tuple[ScoredCandidate | None, str, bool]:
        lines = [
            "你是一个精准的找歌裁判。用户给出了一段歌词或关键词线索，当前音乐平台返回了多首高相似度候选歌曲，请选出最符合用户意图的一首。",
            "",
            f"【用户查询】{query}",
        ]
        if hint:
            lines.append(f"【补充线索】{hint}")
        lines.append(f"【当前平台】{platform_label}")
        lines.append("【候选列表】")
        for idx, item in enumerate(tied, start=1):
            c = item.candidate
            m = item.match
            tag = "（翻唱/Live/衍生版）" if m.is_variant else "（疑似原版/标准版）"
            excerpt = m.matched_excerpt or "无歌词摘录"
            lines.append(
                f"{idx}. 《{c.title}》 - {c.artists or '未知歌手'}"
                f"{f' | 专辑：{c.album}' if c.album else ''} {tag}\n"
                f"   相似度={m.score:.2f}（歌词={m.lyric_score:.2f}, 标题={m.meta_score:.2f}）\n"
                f"   匹配歌词：{excerpt}"
            )
        lines.extend(
            [
                "",
                "【判断原则】",
                "1. 优先选择歌词内容与用户查询及补充线索最贴合的歌曲；",
                "2. 如果多首歌歌词完全相同（例如原唱与翻唱/Live/DJ版），除非用户线索指定翻唱或现场版，否则优先选原唱/标准录音室版本；",
                "3. 只有当所有候选明显都不是用户要找的歌时，才输出 choice=0。",
                '请只输出一行严格 JSON：{"choice": 序号整数(0表示都不匹配), "reason": "一句话简短理由"}',
            ]
        )
        prompt = "\n".join(lines)

        try:
            llm_res = await self.ctx.llm.generate(
                prompt,
                task_name=self.config.search.judge_task_name,
                temperature=0.1,
                max_tokens=200,
            )
            if llm_res.get("success") and llm_res.get("response"):
                choice, reason = _parse_judge_response(str(llm_res["response"]), len(tied))
                if choice == 0:
                    return None, reason or "快速模型判定候选均不匹配", True
                if choice is not None:
                    return tied[choice - 1], reason or "快速模型综合歌词与版本选定", False
        except Exception as exc:
            self.ctx.logger.warning("[麦麦识曲] 快速模型选歌判断失败，回退至规则择优: %s", exc)

        return tied[0], "快速模型未返回有效选项，已按歌词相似度与原版优先自动择优", False

    def _format_hit(
        self,
        *,
        winner: ScoredCandidate,
        others: list[ScoredCandidate],
        trace: list[str],
        judge_reason: str = "",
        local_review: str = "",
    ) -> dict[str, Any]:
        c = winner.candidate
        m = winner.match
        plat_name = "本地歌词本(麦麦听过)" if c.platform == "local_book" else c.platform_label
        lines = [
            f"在【{plat_name}】找到高匹配歌曲：",
            f"- 歌名：{c.title}",
            f"- 歌手：{c.artists or '未知'}",
        ]
        if c.album:
            lines.append(f"- 专辑/来源：{c.album}")
        lines.append(f"- 相似度：{m.score:.0%}（歌词 {m.lyric_score:.0%} / 标题 {m.meta_score:.0%}）")
        if m.matched_excerpt:
            lines.append(f"- 匹配歌词：{m.matched_excerpt}")
        if local_review:
            lines.append(f"- 麦麦历史听感：{local_review[:180]}")
        if c.url:
            lines.append(f"- 链接：{c.url}")
        if judge_reason:
            lines.append(f"- 甄别说明：{judge_reason}")
        if others:
            alt_text = "；".join(
                f"《{o.candidate.title}》-{o.candidate.artists}({o.match.score:.0%})" for o in others[:3]
            )
            lines.append(f"- 同平台其他高分候选：{alt_text}")
        lines.append(f"- 搜索路径：{' -> '.join(trace)}")

        return {
            "found": True,
            "platform": c.platform,
            "platform_name": plat_name,
            "song_id": c.song_id,
            "title": c.title,
            "artists": c.artists,
            "album": c.album,
            "url": c.url,
            "similarity": m.score,
            "lyric_similarity": m.lyric_score,
            "matched_excerpt": m.matched_excerpt,
            "judge_reason": judge_reason,
            "local_review": local_review,
            "searched_platforms": trace,
            "content": "\n".join(lines),
        }

    def _format_not_found(self, *, query: str, trace: list[str]) -> dict[str, Any]:
        msg = (
            f"未找到与「{query}」歌词/关键词高匹配的歌曲。\n"
            f"- 已依次尝试平台：{' -> '.join(trace)}\n"
            "- 建议核对歌词字词或补充歌手/语种线索后重试。"
        )
        return {"found": False, "searched_platforms": trace, "content": msg}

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
        cleaned_query = (query or "").strip()
        if not cleaned_query:
            return {"found": False, "content": "请提供要搜索的歌词片段或关键词。"}

        mode = (search_mode or "auto").strip().lower()
        if mode not in ("auto", "lyric", "keyword"):
            mode = "auto"

        trace: list[str] = []

        # 0) 未显式指定在线平台且开启本地优先时，先 0 延迟速查本地歌词本
        if not (platforms or "").strip() and self.config.search.check_local_book_first:
            local_hit, local_review = await asyncio.to_thread(
                self._search_local_book, cleaned_query, search_mode=mode
            )
            if local_hit is not None:
                if not _local_hit_conflicts_with_hint(
                    hint,
                    local_hit.candidate.title,
                    local_hit.candidate.artists,
                    local_hit.match.is_variant,
                ):
                    trace.append(f"本地歌词本(命中 {local_hit.match.score:.0%})")
                    return self._format_hit(
                        winner=local_hit,
                        others=[],
                        trace=trace,
                        local_review=local_review,
                    )
                trace.append("本地歌词本(与补充线索不符，转在线平台)")
            else:
                trace.append("本地歌词本(未高分命中)")

        order = normalize_platform_list(platforms, self.config.search.platform_order)
        limit = self.config.search.candidates_per_platform
        threshold = self.config.search.high_similarity_threshold
        tie_margin = self.config.search.tie_margin
        max_judge = self.config.search.max_judge_candidates
        client = self._get_search_client()

        for platform in order:
            label = PLATFORM_LABELS.get(platform, platform)
            try:
                raw_candidates = await client.search_platform(
                    platform, cleaned_query, limit=limit, search_mode=mode
                )
            except Exception as exc:
                self.ctx.logger.warning("[麦麦识曲] 平台 %s 搜索异常，切换下一平台: %s", label, exc)
                trace.append(f"{label}(请求失败)")
                continue

            if not raw_candidates:
                trace.append(f"{label}(无结果)")
                continue

            scored = [
                ScoredCandidate(
                    candidate=cand,
                    match=score_candidate(
                        cleaned_query, cand.title, cand.artists, cand.album, cand.lyric_lines, search_mode=mode
                    ),
                )
                for cand in raw_candidates
            ]
            scored.sort(key=_sort_key, reverse=True)
            scored = _dedupe_scored(scored)

            high_matches = [item for item in scored if item.match.score >= threshold]
            if not high_matches:
                best_score = scored[0].match.score if scored else 0.0
                trace.append(f"{label}(相似度偏低，最高{best_score:.0%})")
                continue

            top_score = high_matches[0].match.score
            tied = [item for item in high_matches if (top_score - item.match.score) <= tie_margin][:max_judge]

            if len(tied) == 1:
                trace.append(f"{label}(命中 {top_score:.0%})")
                return self._format_hit(winner=tied[0], others=high_matches[1:], trace=trace)

            if self.config.search.enable_fast_model_judge:
                winner, reason, rejected = await self._judge_tied_candidates(
                    query=cleaned_query,
                    hint=(hint or "").strip(),
                    platform_label=label,
                    tied=tied,
                )
                if rejected or winner is None:
                    trace.append(f"{label}(多候选被快速模型排除)")
                    continue
                trace.append(f"{label}(多候选经快速模型选定 {winner.match.score:.0%})")
                others = [item for item in high_matches if item.candidate.song_id != winner.candidate.song_id]
                return self._format_hit(winner=winner, others=others, trace=trace, judge_reason=reason)

            trace.append(f"{label}(命中 {top_score:.0%})")
            return self._format_hit(winner=tied[0], others=high_matches[1:], trace=trace)

        return self._format_not_found(query=cleaned_query, trace=trace)

    # =========================================================================
    # 二、WebUI 管理 API（主动听歌 + 歌词识曲 + 歌词本）
    # =========================================================================

    @API("music_search_state", description="识曲测试页状态", version="1", public=True)
    async def api_search_state(self) -> Dict[str, Any]:
        return {"success": True, "last_result": self._last_search_result}

    @API("music_search_test", description="WebUI 在线识曲测试", version="1", public=True)
    async def api_search_test(self, query: str = "", hint: str = "", platforms: str = "") -> Dict[str, Any]:
        res = await self.handle_search_song_by_lyrics(query=query, hint=hint, platforms=platforms)
        self._last_search_result = str(res.get("content") or "")
        self._last_search_hit = res if res.get("found") else None
        return {"success": True, "found": bool(res.get("found")), "message": self._last_search_result}

    @API("music_listen_last_search", description="让麦麦直接实听最近一次识曲命中的歌曲", version="1", public=True)
    async def api_listen_last_search(self) -> Dict[str, Any]:
        hit = self._last_search_hit
        if not hit or not hit.get("found"):
            return {"success": False, "message": "暂无可听的识曲命中记录，请先在上方完成一次歌词识曲"}
        plat = str(hit.get("platform") or "").lower()
        sid = str(hit.get("song_id") or "").strip()
        title = str(hit.get("title") or "").strip()
        artists = str(hit.get("artists") or "").strip()
        if plat == "netease" and sid.isdigit():
            return await self.api_listen_submit(platform="netease", ident=sid)
        if plat == "bilibili" and sid.upper().startswith("BV"):
            return await self.api_listen_submit(platform="bilibili", ident=sid)
        if title:
            return await self.api_listen_submit(platform="netease", ident=f"search:{title} {artists}".strip())
        return {"success": False, "message": "最近识曲结果缺少歌名，无法提交听歌"}

    @API("music_listen_overview", description="主动听歌管理页概览", version="1", public=True)
    async def api_listen_overview(self) -> Dict[str, Any]:
        reviews = []
        lines: list[str] = []
        try:
            lines = [ln for ln in REVIEW_PATH.read_text(encoding="utf-8").splitlines() if ln.strip()]
            for line in lines[-20:][::-1]:
                r = json.loads(line)
                reviews.append(
                    {
                        "time": time.strftime("%m-%d %H:%M", time.localtime(r.get("ts", 0))),
                        "title": r.get("歌名", ""),
                        "singer": r.get("唱者", ""),
                        "platform": r.get("平台", "bilibili"),
                        "tuner": r.get("调教", "") or "无",
                        "review": (r.get("评价", "") or "")[:60],
                    }
                )
        except Exception:
            pass
        lyrics_count = 0
        try:
            lyrics_count = len([ln for ln in LYRICS_PATH.read_text(encoding="utf-8").splitlines() if ln.strip()])
        except Exception:
            pass
        op_text = self._operation
        if self._backfill_status:
            op_text = f"{op_text} | {self._backfill_status}" if op_text else self._backfill_status
        return {
            "success": True,
            "listened": len(lines),
            "lyrics": lyrics_count,
            "job": self._job or ("批量补词中" if self._backfill_task and not self._backfill_task.done() else "空闲"),
            "operation": op_text,
            "recent": reviews,
        }

    @API("music_lyrics_book", description="歌词本内容（支持切换查看全部已听档案与缺歌词条目）", version="1", public=True)
    async def api_lyrics_book(self, search: str = "", include_missing: bool = True) -> Dict[str, Any]:
        entries = _load_merged_music_records()
        if not include_missing:
            entries = [r for r in entries if str(r.get("歌词", "") or "").strip()]
        keyword = (search or "").strip().lower()
        if keyword:
            entries = [
                r
                for r in entries
                if keyword in str(r.get("歌名", "") or "").lower()
                or keyword in str(r.get("唱者", "") or "").lower()
                or keyword in str(r.get("歌词", "") or "").lower()
                or keyword in str(r.get("评价", "") or "").lower()
            ]

        def _ts(r: dict[str, Any]) -> float:
            try:
                return float(r.get("ts", 0) or 0)
            except (TypeError, ValueError):
                return 0.0

        entries.sort(key=_ts, reverse=True)
        rows = []
        lyrics_count = 0
        missing_count = 0
        for r in entries:
            ident = str(r.get("id", "") or "")
            platform = str(r.get("平台", "") or "")
            lyrics_text = str(r.get("歌词", "") or "")
            has_lyrics = bool(lyrics_text.strip())
            if has_lyrics:
                lyrics_count += 1
            else:
                missing_count += 1
            rows.append(
                {
                    "time": time.strftime("%m-%d %H:%M", time.localtime(_ts(r))),
                    "title": str(r.get("歌名", "") or ""),
                    "singer": str(r.get("唱者", "") or ""),
                    "platform": platform,
                    "source": str(r.get("歌词来源", "") or ""),
                    "id": ident,
                    "lyrics": lyrics_text,
                    "has_lyrics": has_lyrics,
                    "review": str(r.get("评价", "") or ""),
                    "url": str(r.get("url", "") or ""),
                }
            )
        return {
            "success": True,
            "count": len(rows),
            "lyrics_count": lyrics_count,
            "missing_count": missing_count,
            "text": f"共 {len(rows)} 首（有歌词 {lyrics_count} / 缺歌词 {missing_count}）",
            "rows": rows,
        }

    @API("music_lyric_save", description="保存歌词本与听歌档案条目修改（支持清空非标题字段及为缺词档案补充歌词）", version="1", public=True)
    async def api_lyric_save(
        self,
        id: str = "",
        platform: str = "",
        title: str | None = None,
        singer: str | None = None,
        source: str | None = None,
        lyrics: str | None = None,
        review: str | None = None,
    ) -> Dict[str, Any]:
        ident = str(id or "").strip()
        if not ident:
            return {"success": False, "message": "缺少歌曲 id"}
        plat = str(platform or "").strip().lower()
        def _save_sync() -> Dict[str, Any]:
            with STORAGE_LOCK:
                ly_raw = LYRICS_PATH.read_text(encoding="utf-8") if LYRICS_PATH.exists() else ""
                ly_lines = ly_raw.splitlines()
                parsed = []
                for idx, line in enumerate(ly_lines):
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(obj, dict):
                        parsed.append((idx, obj))
                target = _find_lyric_index([o for _i, o in parsed], ident, plat)

                lyric_changed = False
                lyric_obj: dict[str, Any] | None = None
                new_ly_lines = list(ly_lines)
                if target >= 0:
                    line_index, lyric_obj = parsed[target]
                    if title is not None and str(title).strip() and lyric_obj.get("歌名") != str(title).strip():
                        lyric_obj["歌名"] = str(title).strip()
                        lyric_changed = True
                    for key, val in (("唱者", singer), ("歌词来源", source), ("歌词", lyrics)):
                        if val is not None:
                            nv = str(val)
                            if lyric_obj.get(key) != nv:
                                lyric_obj[key] = nv
                                lyric_changed = True
                    if lyric_changed:
                        new_ly_lines[line_index] = json.dumps(lyric_obj, ensure_ascii=False)
                elif lyrics is not None and str(lyrics).strip():
                    lyric_obj = {
                        "平台": plat or ("bilibili" if ident.upper().startswith("BV") else "netease"),
                        "id": ident,
                        "url": (
                            f"https://www.bilibili.com/video/{ident}"
                            if (plat == "bilibili" or ident.upper().startswith("BV"))
                            else (f"https://music.163.com/#/song?id={ident}" if ident.isdigit() else "")
                        ),
                        "歌名": str(title or "").strip(),
                        "唱者": str(singer or "").strip(),
                        "网易云id": int(ident) if plat == "netease" and ident.isdigit() else 0,
                        "歌词来源": str(source or "").strip() or "手动修正",
                        "歌词": str(lyrics),
                        "ts": time.time(),
                    }
                    new_ly_lines.append(json.dumps(lyric_obj, ensure_ascii=False))
                    lyric_changed = True

                eff_plat = (str(lyric_obj.get("平台", "") or "").strip().lower() if lyric_obj else "") or plat
                review_changed_entries = 0
                review_text = None
                saved_title = str((lyric_obj or {}).get("歌名", "") or (title or "")).strip()
                if REVIEW_PATH.exists():
                    r_raw = REVIEW_PATH.read_text(encoding="utf-8")
                    r_lines = r_raw.splitlines()
                    r_changed = False
                    for i, line in enumerate(r_lines):
                        if not line.strip():
                            continue
                        try:
                            ro = json.loads(line)
                        except Exception:
                            continue
                        if not isinstance(ro, dict) or not _matches_record(ro, ident, eff_plat):
                            continue
                        entry_changed = False
                        if title is not None and str(title).strip() and ro.get("歌名") != str(title).strip():
                            ro["歌名"] = str(title).strip()
                            entry_changed = True
                        for key, val in (("唱者", singer), ("评价", review)):
                            if val is not None:
                                nv = str(val)
                                if ro.get(key) != nv:
                                    ro[key] = nv
                                    entry_changed = True
                        if not saved_title:
                            saved_title = str(ro.get("歌名", "") or "")
                        if entry_changed:
                            r_lines[i] = json.dumps(ro, ensure_ascii=False)
                            r_changed = True
                            review_changed_entries += 1
                    if r_changed:
                        review_text = _jsonl_text(r_raw, r_lines)

                if target < 0 and not lyric_changed and review_changed_entries == 0:
                    return {"success": False, "message": f"歌词本与听歌档案中均未找到该条目：{ident}"}

                writes = []
                if lyric_changed:
                    writes.append((LYRICS_PATH, _jsonl_text(ly_raw or "\n", new_ly_lines)))
                if review_text is not None:
                    writes.append((REVIEW_PATH, review_text))
                if writes:
                    _atomic_write_many(writes)
                msg = f"已保存《{saved_title or ident}》的修改"
                if review_changed_entries:
                    msg += f"，同步更新听歌档案 {review_changed_entries} 条"
                if not writes:
                    msg += "（内容无变化）"
                return {"success": True, "message": msg}

        try:
            return await asyncio.to_thread(_save_sync)
        except Exception as exc:
            return {"success": False, "message": f"保存失败：{type(exc).__name__}: {exc}"}

    @API("music_lyric_refetch", description="按歌名/唱者重新在线多平台抓取并覆盖歌词", version="1", public=True)
    async def api_lyric_refetch(
        self,
        id: str = "",
        platform: str = "",
        title: str = "",
        singer: str = "",
    ) -> Dict[str, Any]:
        ident = str(id or "").strip()
        if not ident:
            return {"success": False, "message": "缺少歌曲 id"}
        plat = str(platform or "").strip().lower()
        merged = _load_merged_music_records()
        rec = next((item for item in merged if _matches_record(item, ident, plat)), None)
        eff_title = (title or (rec.get("歌名", "") if rec else "")).strip()
        eff_singer = (singer or (rec.get("唱者", "") if rec else "")).strip()
        eff_plat = plat or (str(rec.get("平台", "")).lower() if rec else "netease")
        eff_url = str(rec.get("url", "") or "") if rec else ""
        if not eff_title:
            return {"success": False, "message": "缺少歌名，无法在线补抓歌词"}

        client = await self._bili_client() if (eff_plat == "bilibili" or self.config.appreciate.lyrics_bili_fallback) else None
        track: dict[str, Any] = {
            "platform": eff_plat,
            "id": ident,
            "title": eff_title,
            "artist": eff_singer,
            "url": eff_url,
            "ncm_id": int(ident) if eff_plat == "netease" and ident.isdigit() else 0,
        }
        await self._enrich_track_lyrics(track, bili_client=client)
        new_lyrics = str(track.get("lyrics") or "").strip()
        if not new_lyrics:
            return {"success": False, "message": f"四平台与B站CC均未找到《{eff_title}》的歌词"}

        lsrc = str(track.get("lyrics_source") or "多平台补全")
        lyric_entry: dict[str, Any] = {
            "平台": eff_plat,
            "id": ident,
            "url": eff_url,
            "歌名": eff_title,
            "唱者": eff_singer,
            "网易云id": int(track.get("ncm_id") or 0),
            "歌词来源": lsrc,
            "歌词": new_lyrics,
            "ts": time.time(),
        }
        if track.get("bili_fallback"):
            lyric_entry["B站CC"] = str(track["bili_fallback"])
        await asyncio.to_thread(_upsert_jsonl_record, LYRICS_PATH, lyric_entry)
        return {
            "success": True,
            "source": lsrc,
            "lyrics": new_lyrics,
            "message": f"已重抓《{eff_title}》歌词（{len(new_lyrics)} 字，来源：{lsrc}）",
        }

    @API("music_backfill_lyrics", description="后台批量为历史听歌档案中缺失歌词的歌曲补全歌词", version="1", public=True)
    async def api_backfill_lyrics(self, limit: int = 30) -> Dict[str, Any]:
        if self._backfill_task is not None and not self._backfill_task.done():
            return {"success": False, "message": f"历史补歌词正在进行中：{self._backfill_status}"}
        merged = _load_merged_music_records()
        missing = [r for r in merged if not str(r.get("歌词", "") or "").strip() and str(r.get("歌名", "") or "").strip()]
        if not missing:
            self._backfill_status = "所有历史已听歌曲均已有歌词"
            return {"success": True, "message": self._backfill_status}
        batch_n = max(1, min(int(limit or 30), len(missing)))
        targets = missing[:batch_n]
        self._backfill_status = f"准备为 {batch_n}/{len(missing)} 首缺词歌曲后台补歌词…"
        self._backfill_task = asyncio.create_task(self._run_backfill_lyrics(targets, len(missing)))
        return {"success": True, "message": f"已启动后台补歌词（本批 {batch_n} 首，共缺词 {len(missing)} 首），可在页面查看进度"}

    async def _run_backfill_lyrics(self, targets: list[dict[str, Any]], total_missing: int) -> None:
        ok = 0
        fail = 0
        bili_client = await self._bili_client()
        try:
            for idx, rec in enumerate(targets, start=1):
                title = str(rec.get("歌名", "") or "").strip()
                singer = str(rec.get("唱者", "") or "").strip()
                plat = str(rec.get("平台", "") or "bilibili").strip().lower()
                ident = str(rec.get("id", "") or "").strip()
                self._backfill_status = f"批量补词进度 {idx}/{len(targets)}（成功 {ok} / 未找到 {fail}）：《{title[:18]}》"
                track: dict[str, Any] = {
                    "platform": plat,
                    "id": ident,
                    "title": title,
                    "artist": singer,
                    "url": str(rec.get("url", "") or ""),
                    "ncm_id": int(ident) if plat == "netease" and ident.isdigit() else 0,
                }
                try:
                    await self._enrich_track_lyrics(track, bili_client=bili_client)
                    ly = str(track.get("lyrics") or "").strip()
                    if ly:
                        lsrc = str(track.get("lyrics_source") or "多平台补全")
                        lyric_entry: dict[str, Any] = {
                            "平台": plat,
                            "id": ident,
                            "url": str(rec.get("url", "") or ""),
                            "歌名": title,
                            "唱者": singer,
                            "网易云id": int(track.get("ncm_id") or 0),
                            "歌词来源": lsrc,
                            "歌词": ly,
                            "ts": float(rec.get("ts", 0) or time.time()),
                        }
                        if track.get("bili_fallback"):
                            lyric_entry["B站CC"] = str(track["bili_fallback"])
                        await asyncio.to_thread(_upsert_jsonl_record, LYRICS_PATH, lyric_entry)
                        ok += 1
                    else:
                        fail += 1
                except Exception:
                    fail += 1
                await asyncio.sleep(1.0)
            remain = max(0, total_missing - ok)
            self._backfill_status = f"本批补词完成：成功 {ok} 首，未找到 {fail} 首（剩余缺词约 {remain} 首）"
            self.ctx.logger.info("[麦麦识曲] %s", self._backfill_status)
        except asyncio.CancelledError:
            self._backfill_status = f"批量补词已取消（已完成 {ok} 首）"
            raise
        except Exception as exc:
            self._backfill_status = f"批量补词异常终止：{exc}"

    @API("music_lyric_delete", description="删除歌词本条目及对应听歌档案", version="1", public=True)
    async def api_lyric_delete(self, id: str = "", platform: str = "") -> Dict[str, Any]:
        ident = str(id or "").strip()
        if not ident:
            return {"success": False, "message": "缺少歌曲 id"}
        plat = str(platform or "").strip().lower()
        def _delete_sync() -> Dict[str, Any]:
            with STORAGE_LOCK:
                writes: list[tuple[Path, str]] = []
                removed_lyrics = 0
                title = ""
                eff_plat = plat
                if LYRICS_PATH.exists():
                    raw = LYRICS_PATH.read_text(encoding="utf-8")
                    lines = raw.splitlines()
                    parsed = []
                    for idx, line in enumerate(lines):
                        if not line.strip():
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        if isinstance(obj, dict):
                            parsed.append((idx, obj))
                    target = _find_lyric_index([o for _i, o in parsed], ident, plat)
                    if target >= 0:
                        line_index, obj = parsed[target]
                        new_lines = [ln for i, ln in enumerate(lines) if i != line_index]
                        title = str(obj.get("歌名", "") or "")
                        eff_plat = str(obj.get("平台", "") or "").strip().lower() or plat
                        writes.append((LYRICS_PATH, _jsonl_text(raw, new_lines)))
                        removed_lyrics = 1
                removed_reviews = 0
                if REVIEW_PATH.exists():
                    r_raw = REVIEW_PATH.read_text(encoding="utf-8")
                    kept = []
                    for line in r_raw.splitlines():
                        if not line.strip():
                            kept.append(line)
                            continue
                        try:
                            ro = json.loads(line)
                        except Exception:
                            kept.append(line)
                            continue
                        if isinstance(ro, dict) and _matches_record(ro, ident, eff_plat):
                            if not title:
                                title = str(ro.get("歌名", "") or "")
                            if not eff_plat:
                                eff_plat = str(ro.get("平台", "") or "").strip().lower()
                            removed_reviews += 1
                        else:
                            kept.append(line)
                    if removed_reviews:
                        writes.append((REVIEW_PATH, _jsonl_text(r_raw, kept)))
                if not writes:
                    return {"success": False, "message": f"未找到该条目：{ident}"}

                # 同步清理对应听感缓存，避免删除后再次听歌仍命中旧缓存
                removed_cache = 0
                if self._cache_path.exists():
                    try:
                        cache_data = json.loads(self._cache_path.read_text(encoding="utf-8"))
                        if isinstance(cache_data, dict):
                            keys_to_drop = (
                                [self._cache_key(eff_plat, ident)]
                                if eff_plat
                                else [ident, f"netease:{ident}", f"bilibili:{ident}"]
                            )
                            for ck in keys_to_drop:
                                if ck in cache_data:
                                    cache_data.pop(ck, None)
                                    removed_cache += 1
                            if removed_cache:
                                cleaned_c, _ = _prune_cache_dict(cache_data, float(self.config.appreciate.cache_days))
                                writes.append((self._cache_path, json.dumps(cleaned_c, ensure_ascii=False)))
                    except Exception:
                        pass

                _atomic_write_many(writes)
                extra = "（已同步清理听感缓存）" if removed_cache else ""
                return {
                    "success": True,
                    "message": f"已删除《{title or ident}》：歌词本{removed_lyrics}条+听歌档案{removed_reviews}条{extra}",
                }

        try:
            return await asyncio.to_thread(_delete_sync)
        except Exception as exc:
            return {"success": False, "message": f"删除失败：{type(exc).__name__}: {exc}"}

    @API("music_listen_submit", description="提交主动听歌任务", version="1", public=True)
    async def api_listen_submit(self, platform: str = "auto", ident: str = "") -> Dict[str, Any]:
        ident = (ident or "").strip()
        if not ident:
            return {"success": False, "message": "请填写链接/BV号/网易云ID或搜索词"}
        if self._job:
            return {"success": False, "message": "已有听歌任务在进行，请等待完成"}
        platform = (platform or "auto").strip().lower() or "auto"
        from . import listen_platforms

        trust_env = bool(self.config.search.use_system_proxy)
        looks_like_share = (
            "http://" in ident.lower()
            or "https://" in ident.lower()
            or bool(listen_platforms.SHARE_SONG_RE.search(ident))
            or bool(listen_platforms.QQ_SHARE_RE.search(ident))
        )
        share = None
        if platform == "auto" or looks_like_share:
            share = await listen_platforms.parse_share(ident, trust_env=trust_env)
        if share:
            sp = str(share.get("platform") or "").lower()
            sid = str(share.get("ident") or "").strip()
            if sp == "qq":
                return {
                    "success": False,
                    "message": "该 QQ 音乐纯链接不含歌名，无法跨平台拉取音频；可粘贴完整分享文案或改用网易云音乐/B站链接（识曲搜索已支持 QQ 音乐）",
                }
            if sp in ("bilibili", "netease") and sid:
                platform = sp
                ident = sid
        if platform == "auto":
            if ident.isdigit():
                platform = "netease"
            elif ident[:2].upper() == "BV":
                platform = "bilibili"
            elif ident.lower().startswith("search:"):
                platform = "netease"
            elif ident.lower().startswith(("netease:", "ncm:")):
                platform = "netease"
                ident = ident.split(":", 1)[1].strip()
            elif ident.lower().startswith("bilibili:"):
                platform = "bilibili"
                ident = ident.split(":", 1)[1].strip()
            else:
                return {
                    "success": False,
                    "message": "没识别到平台：请粘贴B站/网易云音乐/QQ音乐分享文本或链接，或填写BV号、网易云ID、search:歌名",
                }
        if platform == "bilibili":
            bvid = await listen_platforms.parse_bvid(ident, trust_env=trust_env)
            if not bvid:
                return {"success": False, "message": "没解析到B站视频（链接/短链/卡片/BV号）"}
            spec = f"bilibili:{bvid}"
        elif platform in ("netease", "ncm"):
            spec = f"netease:{ident}"
        else:
            return {"success": False, "message": "平台仅支持 auto / bilibili / netease"}

        self._job = f"{platform}:{ident[:40]}"
        self._operation = f"已开始后台实听 {self._job}"
        self._spawn_bg(self._listen_spec(spec, platform))
        return {"success": True, "message": self._operation}

    # =========================================================================
    # 三、真实听歌鉴赏、B站 Autopilot 挂载与歌词本工具
    # =========================================================================

    async def _fetch_track(
        self,
        spec: str,
        bili_client: Any = None,
        *,
        fetch_lyrics: bool = True,
    ) -> dict[str, Any]:
        from . import listen_platforms

        return await listen_platforms.fetch_track(
            spec,
            bili_client=bili_client,
            max_sec=int(self.config.appreciate.max_audio_seconds),
            loose=bool(self.config.appreciate.lyrics_loose),
            bili_fallback=bool(self.config.appreciate.lyrics_bili_fallback),
            search_client=self._get_search_client(),
            multiplatform_fallback=bool(self.config.appreciate.lyrics_multiplatform_fallback),
            reuse_autopilot_credential=bool(self.config.bili_linkage.reuse_autopilot_credential),
            trust_env=bool(self.config.search.use_system_proxy),
            audio_format=str(getattr(self.config.listen, "audio_format", "mp3") or "mp3"),
            fetch_lyrics=fetch_lyrics,
        )

    def _lookup_valid_cache_entry(self, ckey: str) -> dict[str, Any] | None:
        days = float(self.config.appreciate.cache_days)
        if days <= 0:
            return None
        hit = self._cache().get(ckey)
        if isinstance(hit, dict) and time.time() - float(hit.get("ts", 0) or 0) < days * 86400:
            if str(hit.get("text") or "").strip():
                return hit
        return None

    def _lookup_valid_cache(self, ckey: str) -> str:
        hit = self._lookup_valid_cache_entry(ckey)
        return str(hit.get("text") or "").strip() if hit else ""

    def _write_cache_entry(self, ckey: str, appreciation: str, track: dict[str, Any]) -> None:
        with STORAGE_LOCK:
            cache = self._cache()
            cache[ckey] = {
                "ts": time.time(),
                "text": appreciation,
                "title": str(track.get("title") or ""),
                "artist": str(track.get("artist") or ""),
                "url": str(track.get("url") or ""),
            }
            self._save_cache(cache)

    async def _enrich_track_lyrics(self, track: dict[str, Any], *, bili_client: Any = None) -> dict[str, Any]:
        from . import listen_platforms

        return await listen_platforms.enrich_track_lyrics(
            track,
            bili_client=bili_client,
            loose=bool(self.config.appreciate.lyrics_loose),
            bili_fallback=bool(self.config.appreciate.lyrics_bili_fallback),
            search_client=self._get_search_client(),
            multiplatform_fallback=bool(self.config.appreciate.lyrics_multiplatform_fallback),
            reuse_autopilot_credential=bool(self.config.bili_linkage.reuse_autopilot_credential),
            trust_env=bool(self.config.search.use_system_proxy),
        )

    @staticmethod
    def _merge_lyric_fields(dst: dict[str, Any], src: dict[str, Any]) -> None:
        for field in ("lyrics", "lyrics_source", "ncm_id", "lyrics_exact", "bili_fallback", "credits"):
            if field in src:
                dst[field] = src[field]

    async def _listen_and_enrich_track(
        self,
        track: dict[str, Any],
        audio_b64: str,
        audio_fmt: str,
        *,
        ckey: str,
        bili_client: Any = None,
        item: Any = None,
        wait_lyrics_sec: float = 6.0,
    ) -> tuple[str, bool]:
        """并发执行音频鉴赏与四平台/B站CC顺序补词，写缓存并落盘听歌档案与歌词本。"""
        lyric_track = dict(track)
        lyric_task = asyncio.create_task(self._enrich_track_lyrics(lyric_track, bili_client=bili_client))
        try:
            appreciation = await self._listen(audio_b64, track["title"], audio_format=audio_fmt)
        except BaseException:
            lyric_task.cancel()
            raise

        try:
            await asyncio.to_thread(self._write_cache_entry, ckey, appreciation, track)
        except Exception as exc:
            self.ctx.logger.warning("[麦麦识曲] 写入听感缓存失败: %s", exc)

        lyrics_pending_bg = False
        if not lyric_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(lyric_task), timeout=max(0.5, wait_lyrics_sec))
            except asyncio.TimeoutError:
                lyrics_pending_bg = True
            except Exception:
                pass
        else:
            try:
                await lyric_task
            except Exception:
                pass

        if not lyrics_pending_bg:
            self._merge_lyric_fields(track, lyric_track)

        await self._record_review(bili_client, item, appreciation, track=track)

        if lyrics_pending_bg:
            base_snapshot = dict(track)

            async def _finish_lyrics_bg() -> None:
                try:
                    await lyric_task
                    if str(lyric_track.get("lyrics") or "").strip():
                        self._merge_lyric_fields(base_snapshot, lyric_track)
                        await self._record_review(bili_client, item, appreciation, track=base_snapshot)
                except Exception as bg_exc:
                    self.ctx.logger.warning("[麦麦识曲] 后台补歌词落盘失败: %s", bg_exc)

            self._spawn_bg(_finish_lyrics_bg())

        return appreciation, lyrics_pending_bg

    async def _listen_and_record_track(
        self,
        spec: str,
        *,
        bili_client: Any = None,
        wait_lyrics_sec: float = 6.0,
    ) -> tuple[dict[str, Any], str, bool, bool]:
        """统一实听管道：单曲锁 + 显式 ID 缓存 0 下载直出 + 音频鉴赏与补歌词并发。

        返回 (track, appreciation, from_cache, lyrics_pending_bg)。
        """
        explicit = self._parse_explicit_spec(spec)
        lock_key = f"{explicit[0]}:{explicit[1]}" if explicit else (spec or "").strip().lower()
        async with self._get_song_lock(lock_key):
            # 1) 显式 ID 在下载/转码音频前先查缓存，命中时 0 下载 0 转码 0 模型调用
            if explicit is not None:
                pre_ckey = self._cache_key(*explicit)
                cache_entry = self._lookup_valid_cache_entry(pre_ckey)
                if cache_entry is not None:
                    cached_text = str(cache_entry.get("text") or "").strip()
                    cached_track, found_in_records = self._build_cached_track(*explicit, cache_entry=cache_entry)
                    if not found_in_records:
                        await self._record_review(bili_client, None, cached_text, track=cached_track)
                    self.ctx.logger.info(
                        "[麦麦识曲] 命中听感缓存（跳过音频下载与转码）: %s 《%s》", pre_ckey, cached_track["title"]
                    )
                    return cached_track, cached_text, True, False

            # 2) 未命中缓存或 search: 无法提前确定 ID 时拉取音频
            track = await self._fetch_track(spec, bili_client=bili_client, fetch_lyrics=False)
            ckey = self._cache_key(track["platform"], track["id"])
            if explicit is None:
                cache_entry = self._lookup_valid_cache_entry(ckey)
                if cache_entry is not None:
                    cached_text = str(cache_entry.get("text") or "").strip()
                    found_in_records = False
                    for rec in _load_merged_music_records():
                        if _matches_record(rec, str(track["id"]), str(track["platform"])):
                            found_in_records = True
                            if str(rec.get("歌词", "") or "").strip():
                                track["lyrics"] = rec["歌词"]
                                track["lyrics_source"] = rec.get("歌词来源", "")
                            break
                    if not found_in_records:
                        await self._record_review(bili_client, None, cached_text, track=track)
                    self.ctx.logger.info("[麦麦识曲] 命中听感缓存，跳过重复调用音频模型: %s 《%s》", ckey, track["title"])
                    return track, cached_text, True, False

            # 3) 音频鉴赏与多平台/B站CC 顺序补词并发执行
            appreciation, lyrics_pending_bg = await self._listen_and_enrich_track(
                track,
                track["audio_b64"],
                str(track.get("audio_format") or "wav"),
                ckey=ckey,
                bili_client=bili_client,
                wait_lyrics_sec=wait_lyrics_sec,
            )
            return track, appreciation, False, lyrics_pending_bg

    async def _listen_spec(self, spec: str, platform: str) -> None:
        try:
            client = await self._bili_client() if platform == "bilibili" else None
            track, _appreciation, from_cache, pending_bg = await self._listen_and_record_track(
                spec, bili_client=client, wait_lyrics_sec=25.0
            )
            if track.get("lyrics"):
                lsrc = str(track.get("lyrics_source") or "")
                lmsg = f"歌词已收录（来源:{lsrc}）" if lsrc else "歌词已收录"
            elif pending_bg:
                lmsg = "听感已保存，歌词正在后台继续补全"
            elif from_cache:
                lmsg = "暂未收录歌词"
            else:
                lmsg = "各平台均未找到对应版本歌词，已仅保存听感"
            tag = "（复用缓存）" if from_cache else ""
            self._operation = f"听完《{track['title']}》（{track['platform']}）{tag}；{lmsg}"
            self.ctx.logger.info("[麦麦识曲] 主动听歌完成: %s", self._operation)
        except Exception as exc:
            self._operation = f"听歌失败: {type(exc).__name__}: {exc}"
            self.ctx.logger.warning("[麦麦识曲] %s", self._operation)
        finally:
            self._job = ""

    def _unmount(self) -> None:
        if self._client_cls is not None and self._original_understand is not None:
            self._client_cls.understand = self._original_understand
            self.ctx.logger.info("[麦麦识曲] 已还原 bilibili-autopilot BiliClient.understand")
        self._mounted = False

    async def _mount_when_ready(self) -> None:
        for _ in range(60):
            if not (self.config.plugin.enabled and self.config.bili_linkage.enabled):
                return
            client_mod = None
            for key, mod in list(sys.modules.items()):
                if re.search(r"bilibili[-_]autopilot\.client$", key) and hasattr(mod, "BiliClient"):
                    client_mod = mod
                    break
            if client_mod is not None:
                self._client_cls = client_mod.BiliClient
                self._original_understand = self._client_cls.understand
                plugin = self

                async def understand_wrapper(client_self: Any, item: Any, max_chars: int) -> Any:
                    item2, ev = await plugin._original_understand(client_self, item, max_chars)
                    try:
                        if (
                            plugin.config.plugin.enabled
                            and plugin.config.bili_linkage.enabled
                            and await plugin._is_music(client_self, item2)
                        ):
                            ev = await plugin._appreciate(client_self, item2, ev)
                    except Exception as exc:
                        plugin.ctx.logger.warning("[麦麦识曲] 听后感失败 %s: %s", getattr(item2, "bvid", ""), exc)
                    return item2, ev

                self._client_cls.understand = understand_wrapper
                self._mounted = True
                self.ctx.logger.info("[麦麦识曲] 已开启联动：挂载到 bilibili-autopilot BiliClient.understand")
                return
            await asyncio.sleep(2)
        self.ctx.logger.warning("[麦麦识曲] 已开启B站联动，但未检测到 bilibili-autopilot 运行，保持独立模式")

    def _base_url(self) -> str:
        listen = self.config.listen
        return (listen.base_url or "").strip() or PROVIDER_BASE.get(listen.provider, "")

    async def _video_desc_tid(self, client_self: Any, item: Any) -> tuple[str, int]:
        if item.bvid in self._info_cache:
            return self._info_cache[item.bvid]
        desc = getattr(item, "description", "") or ""
        tid = 0
        try:
            from bilibili_api import video

            info = await video.Video(bvid=item.bvid, credential=getattr(client_self, "credential", None)).get_info()
            desc = (info or {}).get("desc") or desc
            tid = int((info or {}).get("tid") or 0)
        except Exception as exc:
            self.ctx.logger.warning("[麦麦识曲] 拉取视频简介失败 %s: %s", item.bvid, exc)
        if len(self._info_cache) >= _INFO_CACHE_MAX:
            for old_key in list(self._info_cache.keys())[: _INFO_CACHE_MAX // 4]:
                self._info_cache.pop(old_key, None)
        self._info_cache[item.bvid] = (desc, tid)
        return desc, tid

    def _song_like_heuristic(self, title: str) -> bool:
        title_low = str(title or "").lower()
        song_words = ["feat", "ft.", "cover", "翻唱", "原创曲", "演奏", "乐器", "钢琴", "吉他", "小提琴", "现场", "live", "mv"]
        return (
            ("《" in title and "》" in title)
            or any(w in title_low for w in song_words)
            or any(v.lower() in title_low for v in VOCALISTS)
        )

    async def _judge_song(self, client_self: Any, item: Any) -> bool:
        try:
            cache = json.loads(JUDGE_CACHE_PATH.read_text(encoding="utf-8"))
            if not isinstance(cache, dict):
                cache = {}
        except Exception:
            cache = {}
        days = float(self.config.bili_linkage.judge_cache_days)
        cache, _ = _prune_cache_dict(cache, days)
        bvid = str(getattr(item, "bvid", "") or "")
        title = str(getattr(item, "title", "") or "")
        hit = cache.get(bvid)
        if isinstance(hit, dict) and time.time() - float(hit.get("ts", 0) or 0) < days * 86400:
            return bool(hit.get("is_song"))
        desc, tid = await self._video_desc_tid(client_self, item)
        system = (
            "你是视频内容分类器。只根据标题、简介、时长与分区信息判断该B站投稿是否『以歌曲/音乐表演为主体』："
            "原创曲/翻唱/翻调/器乐演奏/演唱现场/歌曲MV/纯音乐 算；"
            "周榜/排行榜/盘点/合集/串烧合集/解说/教程/教学/reaction/测评/访谈/幕后/花絮/直播录播/"
            "手书/动画/MMD舞蹈/杂谈/广告/资讯 不算。"
            '输出严格JSON：{"is_song":bool,"kind":"歌曲|非歌曲","reason":"一句话"}。'
        )
        try:
            duration = int(float(getattr(item, "duration", 0) or 0))
        except (TypeError, ValueError):
            duration = 0
        music_tids = set(self.config.bili_linkage.music_tids or [])
        in_music_tid = tid in music_tids
        prompt = [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": (
                    f"标题：{title}\n简介：{str(desc or '')[:500]}\n"
                    f"时长：{duration}秒\n分区tid：{tid}（{'音乐分区' if in_music_tid else '非音乐分区'}）"
                ),
            },
        ]
        is_song = False
        kind = ""
        reason = ""
        parsed_ok = False
        err = ""
        try:
            res = await self.ctx.llm.generate(
                prompt,
                task_name=self.config.bili_linkage.judge_task,
                timeout_ms=30000,
            )
            text = str((res or {}).get("response") or "") if isinstance(res, dict) else ""
            for cand in re.findall(r"\{[^{}]*\}", text, re.S):
                try:
                    data = json.loads(cand)
                except Exception:
                    continue
                if isinstance(data, dict) and isinstance(data.get("is_song"), bool):
                    is_song = data["is_song"]
                    kind = str(data.get("kind") or ("歌曲" if is_song else "非歌曲"))
                    reason = str(data.get("reason") or "")
                    parsed_ok = True
                    break
            if not parsed_ok:
                err = "模型返回无法解析为含 is_song 的 JSON"
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
        if not parsed_ok:
            is_song = self._song_like_heuristic(title)
            kind = "歌曲" if is_song else "非歌曲"
            reason = f"LLM判定失败({err or '空响应'})，回退启发式"
        cache[bvid] = {"ts": time.time(), "is_song": is_song, "kind": kind, "reason": reason}
        try:
            with STORAGE_LOCK:
                _atomic_write_many([(JUDGE_CACHE_PATH, json.dumps(cache, ensure_ascii=False))])
        except Exception:
            pass
        return is_song

    async def _is_music(self, client_self: Any, item: Any) -> bool:
        bl = self.config.bili_linkage
        mode = str(bl.browse_listen_mode or "strict").lower()
        if mode == "off":
            return False
        kws = bl.music_keywords or []
        tids = set(bl.music_tids or [])
        desc, tid = await self._video_desc_tid(client_self, item)
        title = str(getattr(item, "title", "") or "")
        if mode == "loose":
            if tid and tid in tids:
                return True
            hay = f"{title} {getattr(item, 'topic', '')} {desc}".lower()
            return any(str(k).lower() in hay for k in kws)
        title_low = title.lower()
        if any(str(w).lower() in title_low for w in (bl.browse_listen_exclude or []) if str(w)):
            return False
        if _EPISODE_EXCLUDE_RE.search(title):
            return False
        try:
            duration = float(getattr(item, "duration", 0) or 0)
        except (TypeError, ValueError):
            return False
        if duration < int(bl.browse_listen_min_seconds) or duration > int(bl.browse_listen_max_seconds):
            return False
        if tid not in tids and duration < 120:
            return False
        if bl.browse_listen_judge:
            return await self._judge_song(client_self, item)
        core_tids = {28, 31, 30, 59, 29, 193}
        if tid in core_tids:
            return True
        return tid in tids and self._song_like_heuristic(title)

    def _cache(self) -> Dict[str, Any]:
        with STORAGE_LOCK:
            try:
                raw = json.loads(self._cache_path.read_text(encoding="utf-8"))
            except Exception:
                raw = {}
        cleaned, _ = _prune_cache_dict(raw, float(self.config.appreciate.cache_days))
        return cleaned

    def _save_cache(self, data: Dict[str, Any]) -> None:
        cleaned, _ = _prune_cache_dict(data, float(self.config.appreciate.cache_days))
        with STORAGE_LOCK:
            _atomic_write_many([(self._cache_path, json.dumps(cleaned, ensure_ascii=False))])

    async def _fetch_audio_b64(self, client_self: Any, item: Any) -> tuple[str, str]:
        from . import listen_platforms

        return await listen_platforms.download_bili_audio_b64(
            item.bvid,
            credential=getattr(client_self, "credential", None),
            max_sec=int(self.config.appreciate.max_audio_seconds),
            audio_format=str(getattr(self.config.listen, "audio_format", "mp3") or "mp3"),
            trust_env=bool(self.config.search.use_system_proxy),
        )

    async def _listen(self, audio_b64: str, title: str, audio_format: str = "wav") -> str:
        listen = self.config.listen
        base = self._base_url()
        if not base:
            raise ValueError("未配置 base_url（custom 服务商必填）")
        limit = int(self.config.appreciate.appreciate_max_chars)
        prompt = (
            f"你是资深音乐鉴赏者。下面是一段歌曲《{title}》的音频。请直接听音频，"
            f"写一段听后感：曲调走向/情绪/编曲/人声或演奏/亮点与不足，口语化、有个人感受，"
            f"不超过{limit}字。不要罗列歌词，不要客套。"
        )
        fmt = "mp3" if str(audio_format or "").strip().lower() == "mp3" else "wav"
        mime = "audio/mpeg" if fmt == "mp3" else "audio/wav"
        body = {
            "model": listen.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_audio",
                            "input_audio": {"data": f"data:{mime};base64," + audio_b64, "format": fmt},
                        },
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
            "modalities": ["text"],
            "stream": True,
        }
        out = []
        async with httpx.AsyncClient(timeout=300, trust_env=self._listen_trust_env()) as hc:
            async with hc.stream(
                "POST",
                base + "/chat/completions",
                json=body,
                headers={"Authorization": "Bearer " + listen.api_key},
            ) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if line.startswith("data:"):
                        payload = line[5:].strip()
                        if payload in ("", "[DONE]"):
                            continue
                        try:
                            d = json.loads(payload)
                            out.append((d.get("choices") or [{}])[0].get("delta", {}).get("content") or "")
                        except Exception:
                            continue
        text = "".join(out).strip()
        if not text:
            raise ValueError("音频模型未返回听后感")
        return text

    async def _record_review(
        self,
        client_self: Any,
        item: Any,
        appreciation: str,
        track: dict[str, Any] | None = None,
    ) -> None:
        if not self.config.appreciate.save_reviews:
            return
        lyrics_source = ""
        bili_fallback = ""
        track_credits: dict[str, Any] = {}
        if track is not None:
            title = track["title"]
            desc = (track.get("info") or {}).get("desc", "") if track.get("info") else ""
            up = track.get("artist", "")
            platform, tid, url = track["platform"], track["id"], track["url"]
            lyrics = track.get("lyrics", "")
            ncm_id = track.get("ncm_id", 0)
            exact = track.get("lyrics_exact", True)
            lyrics_source = str(track.get("lyrics_source") or "")
            bili_fallback = str(track.get("bili_fallback") or "")
            if isinstance(track.get("credits"), dict):
                track_credits = track["credits"]
        else:
            desc, _tid = await self._video_desc_tid(client_self, item)
            title = item.title
            up = getattr(item, "up_name", "") or ""
            platform, tid, url = "bilibili", item.bvid, f"https://www.bilibili.com/video/{item.bvid}"
            lyrics, ncm_id, exact = "", 0, True

        credits = _extract_credits(title, desc)
        for ck, cv in track_credits.items():
            if not isinstance(cv, str) or not cv.strip():
                continue
            if ck in credits and credits[ck] != cv:
                parts = [p.strip() for p in str(credits[ck]).split(" / ") if p.strip()]
                for part in [p.strip() for p in cv.split(" / ") if p.strip()]:
                    if part not in parts:
                        parts.append(part)
                credits[ck] = " / ".join(parts)
            else:
                credits[ck] = cv
        lyrics_source_value = lyrics_source or ("同版本" if exact else "原曲对照(宽松)")
        entry: dict[str, Any] = {
            "bvid": tid if platform == "bilibili" else "",
            "平台": platform,
            "id": tid,
            "url": url,
            "歌名": title,
            "唱者": _extract_singer(title, desc, up),
            "调教": credits.get("调教") or _extract_tuner(title, desc),
            "制作": credits,
            "评价": appreciation,
            "简介": desc,
            "ts": time.time(),
        }
        if bili_fallback:
            entry["B站CC"] = bili_fallback
        try:
            replaced = await asyncio.to_thread(_upsert_jsonl_record, REVIEW_PATH, entry)
            self.ctx.logger.info(
                "[麦麦识曲] 听歌档案已%s: %s / 唱者=%s / 平台=%s",
                "去重更新" if replaced else "记录",
                title,
                entry["唱者"],
                platform,
            )
        except Exception as exc:
            self.ctx.logger.warning("[麦麦识曲] 写听歌档案失败: %s", exc)

        if lyrics:
            try:
                lyric_entry: dict[str, Any] = {
                    "平台": platform,
                    "id": tid,
                    "url": url,
                    "歌名": title,
                    "唱者": entry["唱者"],
                    "网易云id": ncm_id,
                    "歌词来源": lyrics_source_value,
                    "歌词": lyrics,
                    "ts": time.time(),
                }
                if bili_fallback:
                    lyric_entry["B站CC"] = bili_fallback
                replaced_ly = await asyncio.to_thread(_upsert_jsonl_record, LYRICS_PATH, lyric_entry)
                self.ctx.logger.info(
                    "[麦麦识曲] 歌词本已%s: %s（%d 字符，来源:%s）",
                    "去重更新" if replaced_ly else "收录",
                    title,
                    len(lyrics),
                    lyrics_source_value,
                )
            except Exception as exc:
                self.ctx.logger.warning("[麦麦识曲] 写歌词本失败: %s", exc)

    @Tool(
        "listen_music_link",
        description=(
            "仅当用户或群友明确要求你听、评价、鉴赏某首歌（如@你、喊名字、说「听一下/评价/好听吗」等）时调用；"
            "别人仅分享链接未叫你听时不要调用。支持B站链接/BV号、网易云音乐链接/ID，以及含歌名的QQ音乐分享文案。"
            "会真实收听音频返回听感，并自动四平台补全歌词记入本地档案与歌词本，不会发B站评论。"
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
        if not self.config.link_card.tool_enabled:
            return "链接听歌功能已在配置中关闭"
        from . import listen_platforms

        trust_env = bool(self.config.search.use_system_proxy)
        share = await listen_platforms.parse_share(link, trust_env=trust_env)
        if not share:
            return "没从链接/卡片里解析到歌曲信息"
        platform = str(share.get("platform") or "").lower()
        ident = str(share.get("ident") or "")
        if platform == "qq":
            return "该 QQ 音乐纯链接不含歌名，暂无法直接拉取音频；可把带歌名的分享文案发我，或用 search_song_by_lyrics 查歌词"
        if platform not in ("bilibili", "netease") or not ident:
            return "暂不支持该平台音频拉取，请用网易云音乐、B站或带歌名的分享文本"
        try:
            if platform == "bilibili":
                client = await self._bili_client()
                spec = f"bilibili:{ident}"
            else:
                client = None
                spec = f"netease:{ident}"
            track, appreciation, from_cache, pending_bg = await self._listen_and_record_track(
                spec, bili_client=client, wait_lyrics_sec=5.0
            )
        except Exception as exc:
            return f"听歌失败: {exc}"
        if track.get("lyrics"):
            lsrc = str(track.get("lyrics_source") or "")
            extra = f"歌词已收录歌词本（来源:{lsrc}）" if lsrc else "歌词已收录歌词本"
        elif pending_bg:
            extra = "听感已保存，歌词正在后台补全收录"
        elif from_cache:
            extra = "暂未收录歌词"
        else:
            extra = "各平台均未找到对应版本歌词，已保存听感"
        if from_cache:
            extra = "复用近期听感缓存；" + extra
        artist_str = str(track.get("artist") or "").strip()
        singer_part = f" 唱者/UP：{artist_str}" if artist_str else ""
        return f"《{track['title']}》{singer_part}。听感：{appreciation}（{extra}）"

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
        entries = _load_merged_music_records()
        total = len(entries)

        def _ts(r: dict[str, Any]) -> float:
            try:
                return float(r.get("ts", 0) or 0)
            except (TypeError, ValueError):
                return 0.0

        entries.sort(key=_ts, reverse=True)
        try:
            days_n = float(days)
        except (TypeError, ValueError):
            days_n = 7.0
        if days_n > 0:
            cutoff = time.time() - days_n * 86400
            entries = [r for r in entries if _ts(r) >= cutoff]

        keyword = str(query or "").strip()
        if keyword:
            kw_low = keyword.lower()
            exact_hits = [
                r
                for r in entries
                if kw_low in str(r.get("歌名", "") or "").lower()
                or kw_low in str(r.get("唱者", "") or "").lower()
                or kw_low in str(r.get("歌词", "") or "").lower()
                or kw_low in str(r.get("评价", "") or "").lower()
            ]
            if exact_hits:
                entries = exact_hits
            else:
                fuzzy_scored: list[tuple[float, dict[str, Any]]] = []
                for r in entries:
                    title = str(r.get("歌名", "") or "")
                    singer = str(r.get("唱者", "") or "")
                    ly_lines = clean_lyric_lines(str(r.get("歌词", "") or ""))
                    ms = score_candidate(keyword, title, singer, "", ly_lines, search_mode="auto")
                    if ms.score >= 0.62:
                        fuzzy_scored.append((ms.score, r))
                fuzzy_scored.sort(key=lambda x: x[0], reverse=True)
                entries = [r for _sc, r in fuzzy_scored]

        matched = len(entries)
        if not entries:
            return f"本地听歌档案与歌词本里没找到匹配记录（共{total}首；如想全网找歌可改用 search_song_by_lyrics）"
        kind = str(kind or "list").strip().lower()
        if kind not in ("list", "lyrics", "review", "all"):
            kind = "list"
        limit = 10 if kind in ("list", "all") else 3
        shown = entries[:limit]
        blocks = []
        for r in shown:
            title = str(r.get("歌名", "") or "")
            singer = str(r.get("唱者", "") or "")
            platform = str(r.get("平台", "") or "")
            source = str(r.get("歌词来源", "") or "") or ("无歌词" if not str(r.get("歌词", "") or "").strip() else "")
            lyrics = str(r.get("歌词", "") or "")
            review = str(r.get("评价", "") or "")
            line = (
                f"{time.strftime('%m-%d %H:%M', time.localtime(_ts(r)))} "
                f"《{title}》 唱者:{singer} 平台:{platform} 歌词:{source}"
            )
            if kind == "list":
                blocks.append(line)
            elif kind == "lyrics":
                blocks.append(f"《{title}》\n唱者:{singer} 平台:{platform} 来源:{source}\n{lyrics or '（暂无歌词，可在歌词本点重抓歌词）'}")
            elif kind == "review":
                blocks.append(f"《{title}》 唱者:{singer}\n{review or '（暂无听感评价）'}")
            else:
                blocks.append(
                    f"{line}\n  歌词摘要: {lyrics[:80] or '（暂无歌词）'}\n  听感摘要: {review[:120] or '（暂无听感评价）'}"
                )
        out = "\n".join(blocks)
        if matched > limit:
            out += f"\n\n共{matched}条，仅显示前{limit}，可用 query 缩小"
        return out

    async def _bili_client(self) -> Any:
        """可选复用 bilibili-autopilot 登录客户端；独立模式下找不到时返回 None。"""
        if not self.config.bili_linkage.reuse_autopilot_credential:
            return None
        from . import listen_platforms

        client, _credential = await listen_platforms.load_optional_autopilot_credential()
        return client

    async def _auto_link_loop(self) -> None:
        from . import listen_platforms

        seen_path = PLUGIN_DIR / "link_card_seen.json"
        try:
            raw_seen = json.loads(seen_path.read_text(encoding="utf-8"))
            seen_order = [str(x) for x in raw_seen if x] if isinstance(raw_seen, list) else []
        except Exception:
            seen_order = []
        seen = set(seen_order)

        def _remember_seen(*keys_to_add: str) -> None:
            changed = False
            for k in keys_to_add:
                if k and k not in seen:
                    seen.add(k)
                    seen_order.append(k)
                    changed = True
            if len(seen_order) > _SEEN_LINKS_MAX:
                drop = seen_order[:-_SEEN_LINKS_MAX]
                del seen_order[:-_SEEN_LINKS_MAX]
                for dk in drop:
                    seen.discard(dk)
                changed = True
            if changed:
                try:
                    _atomic_write_many([(seen_path, json.dumps(seen_order, ensure_ascii=False))])
                except Exception:
                    pass

        while True:
            cfg = self.config.link_card
            await asyncio.sleep(max(15, int(cfg.poll_seconds)))
            if not (self.config.plugin.enabled and cfg.auto_listen):
                continue
            try:
                streams = await self.ctx.call_capability("chat.get_group_streams", platform="qq")
            except Exception:
                continue
            for s in streams or []:
                sid = s.get("session_id") if isinstance(s, dict) else None
                if not sid:
                    continue
                try:
                    recent = await self.ctx.call_capability(
                        "message.get_recent",
                        chat_id=sid,
                        hours=max(0.02, int(cfg.poll_seconds) * 2 / 3600),
                    )
                except Exception:
                    continue
                msgs = recent.get("messages") if isinstance(recent, dict) else recent
                for m in msgs or []:
                    if not isinstance(m, dict):
                        continue
                    mid = str(m.get("message_id") or "")
                    text = str(m.get("processed_plain_text") or m.get("content") or "")
                    if mid and mid in seen:
                        continue
                    share = await listen_platforms.parse_share(
                        text, trust_env=bool(self.config.search.use_system_proxy)
                    )
                    if not share:
                        continue
                    platform = str(share.get("platform") or "").lower()
                    ident = str(share.get("ident") or "")
                    if not ident:
                        continue
                    if platform not in ("bilibili", "netease"):
                        _remember_seen(mid)
                        continue
                    key = f"{platform}:{ident}"
                    keys = (key, ident) if platform == "bilibili" else (key,)
                    if any(k in seen for k in keys):
                        _remember_seen(mid)
                        continue
                    sender_raw = m.get("sender")
                    sender_nested = sender_raw.get("user_id") if isinstance(sender_raw, dict) else sender_raw
                    sender = str(m.get("user_id") or sender_nested or m.get("author_id") or "")
                    intent = any(name in text for name in (cfg.auto_listen_names or []) if name) or any(
                        kw in text for kw in (cfg.auto_listen_keywords or []) if kw
                    )
                    admin = sender in (cfg.auto_listen_admins or [])
                    cooldown = float(cfg.auto_listen_cooldown_seconds or 0)
                    last = self._auto_cooldown.get(sid, 0.0)
                    should_listen = (
                        (not cfg.auto_listen_intent_only or intent or admin)
                        and (not cfg.auto_listen_admin_only or admin)
                        and (cooldown <= 0 or time.time() - last >= cooldown)
                    )
                    if not should_listen:
                        _remember_seen(mid)
                        continue
                    _remember_seen(mid, *keys)
                    self._auto_cooldown[sid] = time.time()
                    self._spawn_bg(self._auto_listen(key, sid, intent))

    async def _auto_listen(self, spec: str, stream_id: str, intent: bool = False) -> None:
        try:
            platform = str(spec or "").split(":", 1)[0].lower()
            client = await self._bili_client() if platform == "bilibili" else None
            track, appreciation, _from_cache, _pending_bg = await self._listen_and_record_track(
                spec, bili_client=client, wait_lyrics_sec=12.0
            )
            if intent and self.config.link_card.inject_context and stream_id:
                await self.ctx.call_capability(
                    "maisaka.context.append",
                    stream_id=stream_id,
                    segments=[{"type": "text", "text": f"[歌曲听感] 《{track['title']}》({spec})：{appreciation}"}],
                )
            self.ctx.logger.info("[麦麦识曲] 群内主动听歌完成: %s 《%s》 intent=%s", spec, track["title"], intent)
        except Exception as exc:
            self.ctx.logger.warning("[麦麦识曲] 群内主动听歌失败 %s: %s", spec, exc)

    async def _appreciate(self, client_self: Any, item: Any, ev: Any) -> Any:
        async with self._get_song_lock(f"bilibili:{item.bvid}"):
            appreciation = self._lookup_valid_cache(item.bvid)
            if not appreciation:
                desc, _tid = await self._video_desc_tid(client_self, item)
                track: dict[str, Any] = {
                    "platform": "bilibili",
                    "id": item.bvid,
                    "title": item.title,
                    "artist": getattr(item, "up_name", "") or "",
                    "url": f"https://www.bilibili.com/video/{item.bvid}",
                    "lyrics": "",
                    "lyrics_source": "",
                    "ncm_id": 0,
                    "lyrics_exact": False,
                    "info": {"desc": desc, "duration": getattr(item, "duration", None)},
                }
                audio_b64, audio_fmt = await self._fetch_audio_b64(client_self, item)
                appreciation, _pending = await self._listen_and_enrich_track(
                    track,
                    audio_b64,
                    audio_fmt,
                    ckey=item.bvid,
                    bili_client=client_self,
                    item=item,
                    wait_lyrics_sec=10.0,
                )
        if not appreciation:
            return ev
        block = f"\n\n【歌曲听后感（实际收听音频）】\n{appreciation}"
        new_ev = replace(
            ev,
            text=(ev.text or "") + block,
            segments=list(ev.segments or [])
            + [{"source": "music-appreciation", "text": appreciation, "from": 0, "to": 0}],
            coverage="文本+音频听感",
        )
        self.ctx.logger.info("[麦麦识曲] %s 听后感已注入证据", item.bvid)
        return new_ev


def create_plugin() -> MaiShiquPlugin:
    """创建麦麦识曲插件实例。"""
    return MaiShiquPlugin()
