"""持久化存储、去重维护与歌曲制作信息抽取工具。"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

PLUGIN_DIR = Path(__file__).resolve().parent
REVIEW_PATH = PLUGIN_DIR / "music_reviews.jsonl"
LYRICS_PATH = PLUGIN_DIR / "lyrics_book.jsonl"
STORAGE_LOCK = threading.RLock()

VOCALISTS = [
    "诗岸", "洛天依", "乐正绫", "星尘", "海伊", "赤羽", "苍穹", "牧心", "永夜", "Minus",
    "初音未来", "镜音铃", "镜音连", "巡音流歌", "MEIKO", "KAITO", "重音テト", "重音Teto",
    "可不", "花谱", "理芽", "春猿火", "异世界情绪", "幸祜", "小春六花", "知声", "琴叶茜", "琴叶葵",
    "弦卷真纪", "追傩酱", "京町セイカ", "东北俊子", "俊达萌", "春日部つむぎ", "雨晴はう", "波音リツ",
    "玄野武宏", "白上虎太郎", "青山龍星", "冥鸣ヒマリ", "ANRI", "Rune", "夏色花梨", "花隈千冬",
]
TUNER_PATTERNS = [
    re.compile(r"调教[:：∶]\s*([^\s,，/【】:：∶]+)"),
    re.compile(r"调教\s*by\s*([^\s,，/【】:：∶]+)", re.I),
    re.compile(r"([A-Za-z0-9_@\-一-龥]{2,20})\s*调教"),
]
TUNER_ROLE_PREFIX = (
    "混音", "作词", "作曲", "编曲", "母带", "pv", "翻唱", "演唱", "本家", "扒谱", "策划", "吉他", "虚拟歌手",
)
CREDIT_ROLES = [
    ("作词", ["作词", "填词", "中文填词", "词"]),
    ("作曲", ["作曲", "曲"]),
    ("编曲", ["编曲", "arrangement"]),
    ("调教", ["调教", "调校", "tuning", "翻调"]),
    ("演唱", ["演唱", "唱", "vocal", "vo"]),
    ("混音", ["混音", "mix", "mixing"]),
    ("母带", ["母带", "master", "mastering"]),
    ("PV", ["pv", "视频", "动画", "映像"]),
    ("曲绘", ["曲绘", "插画", "绘", "画"]),
    ("扒谱", ["扒谱", "记谱"]),
    ("策划", ["策划", "企划"]),
    ("出品", ["出品", "社团", "制作", "厂牌"]),
]
_CREDIT_ALIAS_TO_KEY = {alias.lower(): key for key, aliases in CREDIT_ROLES for alias in aliases}
_CREDIT_ALIASES = [a for _key, aliases in CREDIT_ROLES for a in aliases]
_CREDIT_RE = re.compile(
    r"(" + "|".join(re.escape(a) for a in _CREDIT_ALIASES) + r")[:：∶]\s*([^:\n]+?)(?=\s*(?:"
    + "|".join(re.escape(a) for a in _CREDIT_ALIASES) + r")[:：∶]|$)",
    re.I,
)


def _extract_credits(title: str, desc: str) -> dict[str, str]:
    credits: dict[str, str] = {}
    for line in f"{title}\n{desc}".splitlines():
        for m in _CREDIT_RE.finditer(line):
            key = _CREDIT_ALIAS_TO_KEY.get(m.group(1).lower())
            val = m.group(2).strip().strip("/、&,， ").strip()
            if not key or not val or len(val) > 60:
                continue
            if key in credits:
                if val not in credits[key]:
                    credits[key] = credits[key] + " / " + val
            else:
                credits[key] = val
    return credits


def _extract_singer(title: str, desc: str, up_name: str) -> str:
    hay = f"{title} {desc}"
    for v in VOCALISTS:
        if v.lower() in hay.lower():
            return v
    return up_name or ""


def _extract_tuner(title: str, desc: str) -> str:
    for line in f"{title}\n{desc}".splitlines():
        for pat in TUNER_PATTERNS:
            m = pat.search(line)
            if not m:
                continue
            name = m.group(1).strip()
            low = name.lower()
            if len(name) < 2 or low in ("无", "未知"):
                continue
            if any(low.startswith(r) for r in TUNER_ROLE_PREFIX):
                continue
            return name
    return ""


def _record_key(obj: dict[str, Any]) -> tuple[str, str]:
    """统一歌曲去重键：(平台.lower(), id)，兼容早期仅有 bvid 的记录。"""
    plat = str(obj.get("平台", "") or "").strip().lower()
    rid = str(obj.get("id", "") or "").strip()
    bvid = str(obj.get("bvid", "") or "").strip()
    if not rid and bvid:
        rid = bvid
    if not plat and bvid:
        plat = "bilibili"
    return plat, rid


def _matches_record(obj: dict[str, Any], ident: str, eff_plat: str) -> bool:
    """严格按 (平台, id) 匹配记录；仅当任一方缺少平台字段（极老历史数据）时兜底按 id/bvid 匹配。"""
    rplat = str(obj.get("平台", "") or "").strip().lower()
    rid = str(obj.get("id", "") or "").strip()
    rbvid = str(obj.get("bvid", "") or "").strip()
    if not rplat and rbvid:
        rplat = "bilibili"
    plat = str(eff_plat or "").strip().lower()
    if plat and rplat:
        return rplat == plat and (rid == ident or (plat == "bilibili" and rbvid == ident))
    return rbvid == ident or rid == ident


def _merge_record(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """合并同一首歌的新旧记录：新字段优先，若新记录缺失歌词/评价则保留旧值。"""
    merged = dict(old)
    merged.update(new)
    for keep_key in ("歌词", "评价", "唱者", "调教", "url"):
        if not str(new.get(keep_key, "") or "").strip() and str(old.get(keep_key, "") or "").strip():
            merged[keep_key] = old[keep_key]
    return merged


def _replace_with_retry(src: str, dst: str, *, retries: int = 8) -> None:
    """Windows 下抗杀毒软件瞬时占用锁的原子替换（重试 WinError 5 / 32）。"""
    last_exc: BaseException | None = None
    for attempt in range(retries):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last_exc = exc
            time.sleep(0.05 * (attempt + 1))
        except OSError as exc:
            if getattr(exc, "winerror", None) in (5, 32):
                last_exc = exc
                time.sleep(0.05 * (attempt + 1))
                continue
            raise
    if last_exc is not None:
        raise last_exc


def _atomic_write_many(files: list[tuple[Path, str]]) -> None:
    staged: list[tuple[str, Path]] = []
    try:
        for path, text in files:
            fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            staged.append((tmp_name, path))
        for tmp_name, path in staged:
            _replace_with_retry(tmp_name, str(path))
    except BaseException:
        for tmp_name, _path in staged:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def _jsonl_text(raw: str, lines: list[str]) -> str:
    text = "\n".join(lines)
    if lines and raw.endswith("\n"):
        text += "\n"
    return text


def _find_lyric_index(objs: list[dict[str, Any]], ident: str, platform: str) -> int:
    plat = str(platform or "").strip().lower()
    if plat:
        for i, o in enumerate(objs):
            rplat = str(o.get("平台", "") or "").strip().lower()
            rid = str(o.get("id", "") or "").strip()
            rbvid = str(o.get("bvid", "") or "").strip()
            if not rplat and rbvid:
                rplat = "bilibili"
            if rplat == plat and (rid == ident or (plat == "bilibili" and rbvid == ident)):
                return i
        # 仅兜底无平台字段的极老历史记录，避免跨平台同 ID 误匹配
        for i, o in enumerate(objs):
            rplat = str(o.get("平台", "") or "").strip().lower()
            rbvid = str(o.get("bvid", "") or "").strip()
            if rplat or rbvid:
                continue
            if str(o.get("id", "") or "").strip() == ident:
                return i
        return -1
    for i, o in enumerate(objs):
        if str(o.get("bvid", "") or "").strip() == ident:
            return i
    for i, o in enumerate(objs):
        if str(o.get("id", "") or "").strip() == ident:
            return i
    return -1


def _load_lyrics_entries(path: Path | None = None) -> list[dict[str, Any]]:
    target = path or LYRICS_PATH
    entries: list[dict[str, Any]] = []
    if not target.exists():
        return entries
    try:
        for line in target.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if isinstance(obj, dict):
                entries.append(obj)
    except Exception:
        pass
    return entries


def _upsert_jsonl_record(path: Path, entry: dict[str, Any]) -> bool:
    """按 (平台, id) 幂等更新 JSONL 记录并原子落盘；返回是否覆盖了已有记录。"""
    key = _record_key(entry)
    with STORAGE_LOCK:
        entries = _load_lyrics_entries(path) if path.exists() else []
        replaced = False
        kept: list[dict[str, Any]] = []
        merged_entry = dict(entry)
        for item in entries:
            if key[1] and _record_key(item) == key:
                merged_entry = _merge_record(item, merged_entry)
                replaced = True
                continue
            kept.append(item)
        kept.append(merged_entry)
        text = "\n".join(json.dumps(x, ensure_ascii=False) for x in kept) + "\n"
        _atomic_write_many([(path, text)])
        return replaced


def _dedupe_jsonl_file(path: Path) -> tuple[int, int]:
    """对历史 JSONL 按 (平台, id) 去重（保留最新一条并补齐非空字段）。返回 (原条数, 去重后条数)。"""
    with STORAGE_LOCK:
        if not path.exists():
            return 0, 0
        entries = _load_lyrics_entries(path)
        before = len(entries)
        if before <= 1:
            return before, before
        order: list[tuple[str, str]] = []
        by_key: dict[tuple[str, str], dict[str, Any]] = {}
        unkeyed: list[dict[str, Any]] = []
        for item in entries:
            key = _record_key(item)
            if not key[1]:
                unkeyed.append(item)
                continue
            if key in by_key:
                old_ts = float(by_key[key].get("ts", 0) or 0)
                new_ts = float(item.get("ts", 0) or 0)
                if new_ts >= old_ts:
                    by_key[key] = _merge_record(by_key[key], item)
                else:
                    by_key[key] = _merge_record(item, by_key[key])
                order.remove(key)
                order.append(key)
            else:
                by_key[key] = item
                order.append(key)
        deduped = unkeyed + [by_key[k] for k in order]
        after = len(deduped)
        if after < before:
            bak = path.with_suffix(path.suffix + ".bak-dedupe")
            if not bak.exists():
                shutil.copy2(path, bak)
            text = "\n".join(json.dumps(x, ensure_ascii=False) for x in deduped) + "\n"
            _atomic_write_many([(path, text)])
        return before, after


def _prune_cache_dict(data: dict[str, Any], ttl_days: float) -> tuple[dict[str, Any], int]:
    """清理超过 ttl_days 天的缓存项（ttl_days<=0 时不清理）。返回 (清理后字典, 清理数量)。"""
    if ttl_days <= 0 or not isinstance(data, dict):
        return (data if isinstance(data, dict) else {}), 0
    cutoff = time.time() - float(ttl_days) * 86400.0
    kept: dict[str, Any] = {}
    removed = 0
    for k, v in data.items():
        ts = float(v.get("ts", 0) or 0) if isinstance(v, dict) else 0.0
        if ts >= cutoff:
            kept[k] = v
        else:
            removed += 1
    return kept, removed


def _load_merged_music_records(
    lyrics_path: Path | None = None,
    review_path: Path | None = None,
) -> list[dict[str, Any]]:
    """合并读取听歌档案与歌词本，按 (平台, id) 去重融合，确保所有听过的歌曲都能被召回与管理。"""
    ly_entries = _load_lyrics_entries(lyrics_path or LYRICS_PATH)
    rv_entries = _load_lyrics_entries(review_path or REVIEW_PATH)

    merged_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    unkeyed: list[dict[str, Any]] = []

    def _safe_ts(obj: dict[str, Any]) -> float:
        try:
            return float(obj.get("ts", 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    for rv in rv_entries:
        key = _record_key(rv)
        rec = {
            "平台": str(rv.get("平台", "") or (key[0] if key[0] else "")),
            "id": str(rv.get("id", "") or rv.get("bvid", "") or ""),
            "bvid": str(rv.get("bvid", "") or ""),
            "url": str(rv.get("url", "") or ""),
            "歌名": str(rv.get("歌名", "") or ""),
            "唱者": str(rv.get("唱者", "") or ""),
            "调教": str(rv.get("调教", "") or ""),
            "歌词来源": "",
            "歌词": "",
            "评价": str(rv.get("评价", "") or ""),
            "ts": _safe_ts(rv),
        }
        if not key[1]:
            unkeyed.append(rec)
            continue
        if key in merged_by_key:
            old = merged_by_key[key]
            if rec["ts"] >= old["ts"]:
                merged_by_key[key] = _merge_record(old, rec)
            else:
                merged_by_key[key] = _merge_record(rec, old)
        else:
            merged_by_key[key] = rec

    for ly in ly_entries:
        key = _record_key(ly)
        rec = {
            "平台": str(ly.get("平台", "") or (key[0] if key[0] else "")),
            "id": str(ly.get("id", "") or ly.get("bvid", "") or ""),
            "bvid": str(ly.get("bvid", "") or ""),
            "url": str(ly.get("url", "") or ""),
            "歌名": str(ly.get("歌名", "") or ""),
            "唱者": str(ly.get("唱者", "") or ""),
            "调教": "",
            "歌词来源": str(ly.get("歌词来源", "") or ""),
            "歌词": str(ly.get("歌词", "") or ""),
            "评价": "",
            "ts": _safe_ts(ly),
        }
        if not key[1]:
            unkeyed.append(rec)
            continue
        if key in merged_by_key:
            base = merged_by_key[key]
            combined = dict(base)
            for f in ("歌名", "唱者", "url", "平台", "id", "bvid"):
                if str(rec.get(f, "") or "").strip() and (
                    rec["ts"] >= base["ts"] or not str(base.get(f, "") or "").strip()
                ):
                    combined[f] = rec[f]
            if str(rec.get("歌词", "") or "").strip():
                combined["歌词"] = rec["歌词"]
                combined["歌词来源"] = rec.get("歌词来源", "") or combined.get("歌词来源", "")
            combined["ts"] = max(base["ts"], rec["ts"])
            merged_by_key[key] = combined
        else:
            merged_by_key[key] = rec

    out = list(merged_by_key.values()) + unkeyed
    out.sort(key=_safe_ts, reverse=True)
    return out
