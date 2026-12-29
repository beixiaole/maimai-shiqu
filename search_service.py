"""歌词识曲核心服务：本地歌词本 0 延迟速查、四平台顺序搜歌、快速模型并列裁决与本地档案召回。"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .matcher import MatchScore, clean_lyric_lines, score_candidate
from .search_platforms import PLATFORM_LABELS, SongCandidate, normalize_platform_list
from .storage import _load_merged_music_records

_JSON_OBJECT_RE = re.compile(r"\{[^{}]*\}", re.DOTALL)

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


def _score_song_candidate(query: str, cand: SongCandidate, *, search_mode: str = "auto") -> ScoredCandidate:
    """结合标题衍生标记与平台原唱/翻唱元数据（如网易云 originCoverType=2）对候选歌曲打分。"""
    match = score_candidate(
        query, cand.title, cand.artists, cand.album, cand.lyric_lines, search_mode=search_mode
    )
    if cand.extra.get("origin_cover_type") == 2 and not match.is_variant:
        q_low = query.casefold()
        if "翻唱" not in q_low and "cover" not in q_low:
            match = MatchScore(
                score=round(max(0.0, match.score - 0.04), 4),
                lyric_score=match.lyric_score,
                meta_score=match.meta_score,
                matched_by=match.matched_by,
                matched_excerpt=match.matched_excerpt,
                is_variant=True,
            )
    return ScoredCandidate(candidate=cand, match=match)


def _parse_rank_response(raw_text: str, candidate_count: int) -> tuple[list[int] | None, str]:
    """解析快速模型对候选列表的 JSON 排序/置顶结果；非合法 JSON 返回 (None, '') 触发优雅降级。"""
    text = (raw_text or "").strip()
    if not text:
        return None, ""
    snippets: list[str] = [text]
    for m in _JSON_OBJECT_RE.finditer(text):
        snippet = m.group(0)
        if snippet != text:
            snippets.append(snippet)

    for snippet in snippets:
        try:
            obj = json.loads(snippet)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        reason = str(obj.get("reason") or "").strip()

        raw_order = obj.get("order")
        if isinstance(raw_order, list):
            ordered: list[int] = []
            seen: set[int] = set()
            for val in raw_order:
                if isinstance(val, bool):
                    continue
                try:
                    idx = int(val)
                except (TypeError, ValueError):
                    continue
                if 1 <= idx <= candidate_count and idx not in seen:
                    seen.add(idx)
                    ordered.append(idx)
            if ordered:
                return ordered, reason

        if "choice" in obj and not isinstance(obj["choice"], bool):
            try:
                choice = int(obj["choice"])
            except (TypeError, ValueError):
                continue
            if 1 <= choice <= candidate_count:
                return [choice], reason
    return None, ""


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

    if ("原唱" in hint_low or "原版" in hint_low) and is_variant:
        return True
    for marker in _HINT_VARIANT_KEYWORDS:
        if marker in hint_low and marker not in hay:
            return True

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


class SearchService:
    """多平台歌词识曲与本地档案召回服务。"""

    def __init__(self, host: Any) -> None:
        self._host = host

    def search_local_book(
        self,
        query: str,
        *,
        search_mode: str,
        lyrics_path: Path | None = None,
        review_path: Path | None = None,
    ) -> tuple[ScoredCandidate | None, str]:
        """0 延迟速查本地歌词本（融合听感评价），返回 (最高分命中, 对应听感评价)。"""
        paths = self._host._paths
        entries = [
            rec
            for rec in _load_merged_music_records(lyrics_path or paths.lyrics, review_path or paths.reviews)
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

        if best_scored is None or best_scored.match.score < self._host.config.search.local_book_threshold:
            return None, ""
        return best_scored, best_review

    async def judge_tied_candidates(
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
            llm_res = await self._host.ctx.llm.generate(
                prompt,
                task_name=self._host.config.search.judge_task_name,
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
            self._host._get_logger().warning("[麦麦识曲] 快速模型选歌判断失败，回退至规则择优: %s", exc)

        return tied[0], "快速模型未返回有效选项，已按歌词相似度与原版优先自动择优", False

    def format_hit(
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

    def format_not_found(self, *, query: str, trace: list[str]) -> dict[str, Any]:
        msg = (
            f"未找到与「{query}」歌词/关键词高匹配的歌曲。\n"
            f"- 已依次尝试平台：{' -> '.join(trace)}\n"
            "- 建议核对歌词字词或补充歌手/语种线索后重试。"
        )
        return {"found": False, "searched_platforms": trace, "content": msg}

    async def search_song_by_lyrics(
        self,
        query: str = "",
        hint: str = "",
        platforms: str = "",
        search_mode: str = "auto",
    ) -> dict[str, Any]:
        cleaned_query = (query or "").strip()
        if not cleaned_query:
            return {"found": False, "content": "请提供要搜索的歌词片段或关键词。"}

        mode = (search_mode or "auto").strip().lower()
        if mode not in ("auto", "lyric", "keyword"):
            mode = "auto"

        trace: list[str] = []
        cfg_search = self._host.config.search

        if not (platforms or "").strip() and cfg_search.check_local_book_first:
            local_hit, local_review = await asyncio.to_thread(
                self.search_local_book, cleaned_query, search_mode=mode
            )
            if local_hit is not None:
                if not _local_hit_conflicts_with_hint(
                    hint,
                    local_hit.candidate.title,
                    local_hit.candidate.artists,
                    local_hit.match.is_variant,
                ):
                    trace.append(f"本地歌词本(命中 {local_hit.match.score:.0%})")
                    return self.format_hit(
                        winner=local_hit,
                        others=[],
                        trace=trace,
                        local_review=local_review,
                    )
                trace.append("本地歌词本(与补充线索不符，转在线平台)")
            else:
                trace.append("本地歌词本(未高分命中)")

        order = normalize_platform_list(platforms, cfg_search.platform_order)
        limit = cfg_search.candidates_per_platform
        threshold = cfg_search.high_similarity_threshold
        tie_margin = cfg_search.tie_margin
        max_judge = cfg_search.max_judge_candidates
        client = self._host._get_search_client()

        for platform in order:
            label = PLATFORM_LABELS.get(platform, platform)
            try:
                raw_candidates = await client.search_platform(
                    platform, cleaned_query, limit=limit, search_mode=mode
                )
            except Exception as exc:
                self._host._get_logger().warning("[麦麦识曲] 平台 %s 搜索异常，切换下一平台: %s", label, exc)
                trace.append(f"{label}(请求失败)")
                continue

            if not raw_candidates:
                trace.append(f"{label}(无结果)")
                continue

            scored = [_score_song_candidate(cleaned_query, cand, search_mode=mode) for cand in raw_candidates]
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
                return self.format_hit(winner=tied[0], others=high_matches[1:], trace=trace)

            if cfg_search.enable_fast_model_judge:
                winner, reason, rejected = await self.judge_tied_candidates(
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
                return self.format_hit(winner=winner, others=others, trace=trace, judge_reason=reason)

            trace.append(f"{label}(命中 {top_score:.0%})")
            return self.format_hit(winner=tied[0], others=high_matches[1:], trace=trace)

        return self.format_not_found(query=cleaned_query, trace=trace)

    async def judge_ranked_candidates(
        self,
        *,
        query: str,
        candidates: list[ScoredCandidate],
        limit: int,
    ) -> tuple[list[ScoredCandidate], bool, str]:
        """调用快速模型对多候选进行原唱优先与意图匹配排序；任何异常或非 JSON 均无缝降级回规则排序。"""
        if len(candidates) < 2:
            return candidates, False, ""

        ctx = getattr(self._host, "_ctx", None)
        llm = getattr(ctx, "llm", None) if ctx is not None else None
        if llm is None:
            return candidates, False, ""

        max_judge = max(limit, int(self._host.config.search.max_judge_candidates), 5)
        judge_pool = candidates[: min(len(candidates), max_judge, 10)]
        remainder = candidates[len(judge_pool) :]

        lines = [
            "你是一个精准的音乐搜歌排序裁判。用户通过指令搜索歌曲，请从候选中选出最匹配用户意图与原唱录音室版本的 Top 排序。",
            "",
            f"【用户查询】{query}",
            "【候选列表】",
        ]
        for idx, item in enumerate(judge_pool, start=1):
            c = item.candidate
            m = item.match
            if m.is_variant:
                tag = "（翻唱/Live/衍生版）"
            elif c.extra.get("origin_cover_type") == 1:
                tag = "（平台标注原曲）"
            else:
                tag = "（疑似原版/标准版）"
            excerpt_part = f" | 匹配歌词：{m.matched_excerpt}" if m.matched_excerpt else ""
            lines.append(
                f"{idx}. 《{c.title}》 - {c.artists or '未知歌手'}"
                f"{f' | 专辑：{c.album}' if c.album else ''} | 平台：{c.platform_label} {tag}"
                f" | 规则分={m.score:.2f}（歌词={m.lyric_score:.2f}, 标题={m.meta_score:.2f}）{excerpt_part}"
            )
        lines.extend(
            [
                "",
                "【排序原则】",
                "1. 优先将歌名/歌手/歌词最贴合用户查询的原唱标准版排在最前（置顶）；",
                "2. 除非用户查询本身明确要求翻唱/Live/DJ/伴奏，否则原唱永远排在翻唱与衍生版前面；",
                f"3. 返回最推荐的前 {min(limit, len(judge_pool))} 个序号（1 起算，不重复）。",
                '请只输出一行严格 JSON：{"order": [最匹配序号, 次匹配序号, ...], "reason": "一句话简短理由"}',
            ]
        )
        prompt = "\n".join(lines)

        try:
            llm_res = await asyncio.wait_for(
                llm.generate(
                    prompt,
                    task_name=self._host.config.search.judge_task_name,
                    temperature=0.1,
                    max_tokens=200,
                    timeout_ms=15000,
                ),
                timeout=15.5,
            )
            if isinstance(llm_res, dict) and llm_res.get("success") and llm_res.get("response"):
                order_indices, reason = _parse_rank_response(str(llm_res["response"]), len(judge_pool))
                if order_indices:
                    reordered: list[ScoredCandidate] = []
                    picked: set[int] = set()
                    for one_based in order_indices:
                        zero_based = one_based - 1
                        if zero_based not in picked:
                            picked.add(zero_based)
                            reordered.append(judge_pool[zero_based])
                    for idx_i, item in enumerate(judge_pool):
                        if idx_i not in picked:
                            reordered.append(item)
                    reordered.extend(remainder)
                    return reordered, True, reason or "快速模型综合匹配度与原唱优先排序"
        except Exception as exc:
            self._host._get_logger().warning("[麦麦识曲] 快速模型搜歌排序失败，降级回规则排序: %s", exc)

        return candidates, False, ""

    async def search_ranked_candidates(
        self,
        query: str,
        *,
        platform: str | None = None,
        limit: int = 3,
    ) -> dict[str, Any]:
        """结构化多平台搜索 + 规则评分 + 翻唱降权 + 去重 + 快速模型智能排序（供 /歌 指令复用）。"""
        cleaned_query = (query or "").strip()
        target_limit = max(1, min(10, int(limit)))
        if not cleaned_query:
            return {
                "candidates": [],
                "used_platforms": [],
                "primary_platform": "",
                "fallback_from": None,
                "ai_judged": False,
                "judge_reason": "",
            }

        cfg_search = self._host.config.search
        default_order = normalize_platform_list(None, cfg_search.platform_order)
        specified_platform = bool(platform)

        if specified_platform:
            assert platform is not None
            try_platforms = [platform]
            default_first = platform
        else:
            cfg_default = str(self._host.config.command_search.default_platform or "auto").strip().lower()
            default_first = cfg_default if cfg_default in PLATFORM_LABELS else default_order[0]
            try_platforms = [default_first] + [p for p in default_order if p != default_first]

        client = self._host._get_search_client()
        fetch_limit = max(target_limit, int(cfg_search.candidates_per_platform))
        threshold = float(cfg_search.high_similarity_threshold)

        pooled: list[ScoredCandidate] = []

        for plat in try_platforms:
            try:
                raw_candidates = await client.search_platform(
                    plat,
                    cleaned_query,
                    limit=fetch_limit,
                    search_mode="auto",
                    fetch_lyrics=True,
                )
            except Exception as exc:
                self._host._get_logger().warning("[麦麦识曲] /歌 搜歌平台 %s 异常: %s", plat, exc)
                continue

            if not raw_candidates:
                continue

            for cand in raw_candidates:
                pooled.append(_score_song_candidate(cleaned_query, cand, search_mode="auto"))

            pooled.sort(key=_sort_key, reverse=True)
            pooled = _dedupe_scored(pooled)

            if specified_platform:
                break
            if len(pooled) >= target_limit and pooled[0].match.score >= threshold:
                break

        if not pooled:
            return {
                "candidates": [],
                "used_platforms": [],
                "primary_platform": "",
                "fallback_from": None,
                "ai_judged": False,
                "judge_reason": "",
            }

        ai_judged = False
        judge_reason = ""
        if cfg_search.enable_fast_model_judge and len(pooled) >= 2:
            pooled, ai_judged, judge_reason = await self.judge_ranked_candidates(
                query=cleaned_query,
                candidates=pooled,
                limit=target_limit,
            )

        final_candidates = [item.candidate for item in pooled[:target_limit]]
        used_platforms = list(dict.fromkeys(c.platform for c in final_candidates))
        primary_platform = final_candidates[0].platform if final_candidates else ""
        fallback_from: str | None = (
            default_first
            if (not specified_platform and used_platforms and default_first not in used_platforms)
            else None
        )

        return {
            "candidates": final_candidates,
            "used_platforms": used_platforms,
            "primary_platform": primary_platform,
            "fallback_from": fallback_from,
            "ai_judged": ai_judged,
            "judge_reason": judge_reason,
        }

    async def recall_music(self, query: str = "", days: int = 7, kind: str = "list") -> str:
        paths = self._host._paths
        entries = _load_merged_music_records(paths.lyrics, paths.reviews)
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
                blocks.append(
                    f"《{title}》\n唱者:{singer} 平台:{platform} 来源:{source}\n"
                    f"{lyrics or '（暂无歌词，可在歌词本点重抓歌词）'}"
                )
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
