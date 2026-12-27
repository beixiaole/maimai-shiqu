"""歌词清洗、文本规范化与多维相似度评分模块。"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from difflib import SequenceMatcher

# LRC 时间戳，如 [00:12.34]、[01:02.345]、<00:12.34>
_LRC_TIMESTAMP_RE = re.compile(r"\[(?:\d{1,3}:\d{2}(?:[.:]\d{1,3})?)\]|<\d{1,3}:\d{2}(?:[.:]\d{1,3})?>")
# LRC 元信息标签，如 [ti:青花瓷]、[ar:周杰伦]、[offset:0]
_LRC_META_TAG_RE = re.compile(r"^\[[a-zA-Z]+:[^\]]*\]$")
# 常见歌词头部制作人员行（避免把“作词：方文山”误算进歌词正文）
_CREDIT_LINE_RE = re.compile(
    r"^\s*(?:作词|词|作曲|曲|编曲|演唱|歌手|制作人?|混音|母带|录音|和声|吉他|贝斯|鼓|弦乐|监制|出品|发行|OP|SP|Lyrics?|Composed?|Arranged?|Produced?)\s*[:：\-]",
    re.IGNORECASE,
)
# 常见非原唱/衍生版本标记
_VARIANT_MARKERS = (
    "cover",
    "remix",
    "dj",
    "dj版",
    "live",
    "instrumental",
    "karaoke",
    "bootleg",
    "nightcore",
    "翻唱",
    "翻调",
    "弹唱",
    "清唱",
    "女生版",
    "男生版",
    "女声版",
    "男声版",
    "烟嗓",
    "吉他版",
    "钢琴版",
    "唢呐",
    "戏腔",
    "高燃",
    "人声版",
    "纯享",
    "0.8x",
    "0.8倍",
    "1.2x",
    "伴奏",
    "纯音乐",
    "现场",
    "戏曲版",
    "广场舞",
    "加速",
    "降速",
    "片段",
    "铃声",
    "串烧",
    "合唱版",
)
# 括号内容
_BRACKET_RE = re.compile(r"[\(（\[【《「『][^\)）\]】》」』]*[\)）\]】》」』]")
# HTML 标签（酷狗/QQ 偶有 <em> 高亮标签）
_HTML_TAG_RE = re.compile(r"<[^>]+>")


@dataclass
class MatchScore:
    """单首候选歌曲的相似度评分结果。"""

    score: float  # 综合匹配分 0.0–1.0
    lyric_score: float  # 歌词相似度 0.0–1.0
    meta_score: float  # 歌名/歌手关键词相似度 0.0–1.0
    matched_by: str  # "lyric" | "metadata" | "none"
    matched_excerpt: str  # 最匹配的歌词片段（用于展示和快速模型判断）
    is_variant: bool  # 是否疑似翻唱/Live/DJ/伴奏等非原版


def strip_html(text: str) -> str:
    """移除 HTML 标签并反转义实体。"""
    if not text:
        return ""
    return html.unescape(_HTML_TAG_RE.sub("", text)).strip()


def normalize_text(text: str) -> str:
    """将文本统一为去标点、去空白的小写字母数字/汉字序列。"""
    if not text:
        return ""
    cleaned = strip_html(text).casefold()
    # 仅保留字母、数字与中日韩等文字字符，移除所有标点与空白
    return "".join(ch for ch in cleaned if ch.isalnum())


def clean_lyric_lines(raw_lyric: str) -> list[str]:
    """将 LRC 或原始歌词清洗为纯净的歌词行列表。"""
    if not raw_lyric:
        return []
    text = strip_html(raw_lyric).lstrip("\ufeff")
    lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _LRC_META_TAG_RE.match(line):
            continue
        line = _LRC_TIMESTAMP_RE.sub("", line).strip()
        if not line:
            continue
        if _CREDIT_LINE_RE.match(line):
            continue
        # 过滤纯符号行
        if not normalize_text(line):
            continue
        lines.append(line)
    return lines


def is_variant_version(title: str, query: str) -> bool:
    """判断歌曲标题是否带翻唱/DJ/Live/伴奏等标记（而用户查询本身并未要求这些版本）。"""
    t_low = title.casefold()
    q_low = query.casefold()
    return any(marker in t_low and marker not in q_low for marker in _VARIANT_MARKERS)


def _bigram_recall(query_norm: str, target_norm: str) -> float:
    """计算查询在目标文本中的二元组/字符覆盖率，防止短句在长文中失真。"""
    if not query_norm or not target_norm:
        return 0.0
    if len(query_norm) < 2:
        return 1.0 if query_norm in target_norm else 0.0
    q_bigrams = [query_norm[i : i + 2] for i in range(len(query_norm) - 1)]
    t_set = {target_norm[i : i + 2] for i in range(len(target_norm) - 1)}
    hit = sum(1 for bg in q_bigrams if bg in t_set)
    return hit / len(q_bigrams)


def _best_window_similarity(query_norm: str, target_norm: str) -> float:
    """在较长目标串中找到与 query_norm 最相似的局部窗口得分（0.0–1.0）。"""
    if not query_norm or not target_norm:
        return 0.0
    if query_norm in target_norm:
        return 1.0

    qlen = len(query_norm)
    tlen = len(target_norm)

    if tlen <= qlen + 4:
        seq = SequenceMatcher(None, query_norm, target_norm).ratio()
        rec = _bigram_recall(query_norm, target_norm)
        return max(seq, 0.7 * seq + 0.3 * rec)

    # 先基于公共子串锚点定位高概率窗口，避免长歌词 O(N^2) 扫描
    matcher = SequenceMatcher(None, query_norm, target_norm, autojunk=False)
    blocks = [b for b in matcher.get_matching_blocks() if b.size >= 2]
    if not blocks:
        # 退化到单字覆盖率
        char_hits = sum(1 for ch in set(query_norm) if ch in target_norm)
        return min(0.35, (char_hits / max(len(set(query_norm)), 1)) * 0.35)

    best = 0.0
    seen_starts: set[int] = set()
    # 取最长的若干匹配块作为中心展开窗口
    blocks.sort(key=lambda b: b.size, reverse=True)
    for blk in blocks[:12]:
        est_start = max(0, blk.b - blk.a)
        for delta in (-2, 0, 2):
            start = max(0, est_start + delta)
            if start in seen_starts:
                continue
            seen_starts.add(start)
            end = min(tlen, start + qlen + 4)
            window = target_norm[start:end]
            seq = SequenceMatcher(None, query_norm, window, autojunk=False).ratio()
            rec = _bigram_recall(query_norm, window)
            val = 0.65 * seq + 0.35 * rec
            if val > best:
                best = val
                if best >= 0.99:
                    return 1.0
    return best


def compute_lyric_similarity(query: str, lyric_lines: list[str]) -> tuple[float, str]:
    """计算查询歌词与清洗后歌词行的最高相似度，并返回最匹配片段。

    同时支持：
    1. 连续整句/跨行匹配（1–3 行滑动窗口 + 全文局部对齐）；
    2. 多分句非相邻记忆匹配（如空格/逗号隔开的两句副歌）。
    """
    query_norm = normalize_text(query)
    if not query_norm or not lyric_lines:
        return 0.0, ""

    norm_lines = [normalize_text(line) for line in lyric_lines]
    joined_norm = "".join(norm_lines)

    # 1. 滑动行窗口（1~3 行）定位最匹配片段
    best_line_score = 0.0
    best_idx = 0
    best_span = 1

    n = len(lyric_lines)
    for i in range(n):
        for span in (1, 2, 3):
            if i + span > n:
                break
            chunk_norm = "".join(norm_lines[i : i + span])
            if not chunk_norm:
                continue
            sc = _best_window_similarity(query_norm, chunk_norm)
            if sc > best_line_score:
                best_line_score = sc
                best_idx = i
                best_span = span
                if best_line_score >= 1.0:
                    break
        if best_line_score >= 1.0:
            break

    # 2. 如果查询包含多个空格/标点分隔的片段，额外检查各分句在全文中的平均命中率
    raw_clauses = [c.strip() for c in re.split(r"[\s,，。！？!?/、;；\n]+", query) if c.strip()]
    clause_norms = [normalize_text(c) for c in raw_clauses if len(normalize_text(c)) >= 2]
    clause_score = 0.0
    if len(clause_norms) >= 2:
        per_clause = [_best_window_similarity(cn, joined_norm) for cn in clause_norms]
        clause_score = sum(per_clause) / len(per_clause)
        # 略微折减非相邻拼接（0.95），让真正连续命中优先
        clause_score *= 0.95

    final_score = max(best_line_score, clause_score)

    # 构造可读歌词摘录（围绕最佳行取前后各 1 行，最多 4 行）
    start_i = max(0, best_idx - 1)
    end_i = min(n, best_idx + best_span + 1)
    excerpt = " / ".join(lyric_lines[start_i:end_i])
    if len(excerpt) > 180:
        excerpt = excerpt[:177] + "..."
    return round(min(1.0, max(0.0, final_score)), 4), excerpt


def compute_metadata_similarity(query: str, title: str, artists: str, album: str = "") -> float:
    """计算查询与歌名/歌手之间的关键词匹配相似度（用于歌名或歌手+歌名搜歌）。"""
    q_norm = normalize_text(query)
    if not q_norm:
        return 0.0

    title_raw = strip_html(title)
    title_base = _BRACKET_RE.sub("", title_raw).strip() or title_raw
    t_norm = normalize_text(title_base)
    t_full_norm = normalize_text(title_raw)
    a_norm = normalize_text(artists)

    if not t_norm:
        return 0.0

    # 完全命中歌名
    if q_norm == t_norm or q_norm == t_full_norm:
        return 1.0

    # 组合 “歌手+歌名” 或 “歌名+歌手”
    combined_1 = a_norm + t_norm
    combined_2 = t_norm + a_norm
    if a_norm and (q_norm == combined_1 or q_norm == combined_2):
        return 1.0

    # 分词检查：如“周杰伦 青花瓷”同时命中歌手和歌名
    tokens = [normalize_text(tok) for tok in re.split(r"[\s,，\-—/·]+", query) if normalize_text(tok)]
    if len(tokens) >= 2 and a_norm:
        hit_title = any(tok == t_norm or (len(tok) >= 2 and tok in t_norm) for tok in tokens)
        hit_artist = any(tok == a_norm or (len(tok) >= 2 and tok in a_norm) for tok in tokens)
        if hit_title and hit_artist:
            return 0.96

    # 单纯歌名高度相似
    ratio_title = SequenceMatcher(None, q_norm, t_norm).ratio()
    ratio_comb = max(
        SequenceMatcher(None, q_norm, combined_1).ratio() if a_norm else 0.0,
        SequenceMatcher(None, q_norm, combined_2).ratio() if a_norm else 0.0,
    )
    # 若歌名被完整包含在较短的查询里（且查询不像是长歌词）
    contain_score = 0.0
    if len(t_norm) >= 2 and t_norm in q_norm and len(q_norm) <= len(t_norm) + len(a_norm) + 4:
        contain_score = 0.85

    return round(min(1.0, max(ratio_title, ratio_comb, contain_score)), 4)


def score_candidate(
    query: str,
    title: str,
    artists: str,
    album: str,
    lyric_lines: list[str],
    *,
    search_mode: str = "auto",
) -> MatchScore:
    """综合歌词与元数据计算单首候选歌曲的最终匹配结果。"""
    lyric_score, excerpt = compute_lyric_similarity(query, lyric_lines)
    meta_score = compute_metadata_similarity(query, title, artists, album)
    variant = is_variant_version(title, query)

    if search_mode == "lyric":
        # 强制歌词模式：严格以歌词相似度为准
        score = lyric_score
        matched_by = "lyric" if lyric_score > 0 else "none"
    elif search_mode == "keyword":
        # 关键词模式：歌名/歌手与歌词取高分
        if meta_score >= lyric_score:
            score = meta_score
            matched_by = "metadata" if meta_score > 0 else "none"
        else:
            score = lyric_score
            matched_by = "lyric" if lyric_score > 0 else "none"
    else:
        # auto 模式：优先歌词相似度；若查询像歌名/歌手且元数据高度匹配，也允许元数据命中
        if lyric_score >= meta_score:
            score = lyric_score
            matched_by = "lyric" if lyric_score > 0 else "none"
        else:
            # 只有元数据明显高于歌词时采用元数据
            score = meta_score
            matched_by = "metadata" if meta_score > 0 else "none"

    # 疑似翻唱/Live/DJ/伴奏等非原版轻微降权（保留在并列容差内以便必要时由快速模型复核）
    if variant and score > 0:
        score = max(0.0, score - 0.04)

    return MatchScore(
        score=round(score, 4),
        lyric_score=lyric_score,
        meta_score=meta_score,
        matched_by=matched_by,
        matched_excerpt=excerpt,
        is_variant=variant,
    )
