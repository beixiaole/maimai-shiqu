"""WebUI 管理 API Mixin：承载全部 WebUI @API 路由与历史缺词后台批量补全任务。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Dict

from maibot_sdk import API

from . import listen_platforms
from .appreciator import LISTEN_DISABLED_MSG
from .storage import (
    STORAGE_LOCK,
    _atomic_write_many,
    _find_lyric_index,
    _jsonl_text,
    _load_merged_music_records,
    _matches_record,
    _prune_cache_dict,
    _upsert_jsonl_record,
)


def _listen_disabled_response() -> Dict[str, Any]:
    return {
        "ok": False,
        "success": False,
        "error": LISTEN_DISABLED_MSG,
        "message": LISTEN_DISABLED_MSG,
    }


class WebUIAPIMixin:
    """承载 WebUI 主动听歌、歌词识曲、歌词本与历史补词相关的全部 @API 路由。"""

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
        if not self.config.listen.enabled:
            return _listen_disabled_response()
        hit = self._last_search_hit
        if not hit or not hit.get("found"):
            return {"ok": False, "success": False, "message": "暂无可听的识曲命中记录，请先在上方完成一次歌词识曲"}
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
        return {"ok": False, "success": False, "message": "最近识曲结果缺少歌名，无法提交听歌"}

    @API("music_listen_overview", description="主动听歌管理页概览", version="1", public=True)
    async def api_listen_overview(self) -> Dict[str, Any]:
        paths = self._paths
        reviews = []
        lines: list[str] = []
        try:
            lines = [ln for ln in paths.reviews.read_text(encoding="utf-8").splitlines() if ln.strip()]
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
            lyrics_count = len([ln for ln in paths.lyrics.read_text(encoding="utf-8").splitlines() if ln.strip()])
        except Exception:
            pass
        op_text = self._operation
        if self._backfill_status:
            op_text = f"{op_text} | {self._backfill_status}" if op_text else self._backfill_status
        return {
            "success": True,
            "listen_enabled": bool(self.config.listen.enabled),
            "listened": len(lines),
            "lyrics": lyrics_count,
            "job": self._job or ("批量补词中" if self._backfill_task and not self._backfill_task.done() else "空闲"),
            "operation": op_text,
            "recent": reviews,
        }

    @API("music_lyrics_book", description="歌词本内容（支持切换查看全部已听档案与缺歌词条目）", version="1", public=True)
    async def api_lyrics_book(self, search: str = "", include_missing: bool = True) -> Dict[str, Any]:
        paths = self._paths
        entries = _load_merged_music_records(paths.lyrics, paths.reviews)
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
        paths = self._paths

        def _save_sync() -> Dict[str, Any]:
            with STORAGE_LOCK:
                ly_raw = paths.lyrics.read_text(encoding="utf-8") if paths.lyrics.exists() else ""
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
                if paths.reviews.exists():
                    r_raw = paths.reviews.read_text(encoding="utf-8")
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

                writes: list[tuple[Path, str]] = []
                if lyric_changed:
                    writes.append((paths.lyrics, _jsonl_text(ly_raw or "\n", new_ly_lines)))
                if review_text is not None:
                    writes.append((paths.reviews, review_text))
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
        paths = self._paths
        merged = _load_merged_music_records(paths.lyrics, paths.reviews)
        rec = next((item for item in merged if _matches_record(item, ident, plat)), None)
        eff_title = (title or (rec.get("歌名", "") if rec else "")).strip()
        eff_singer = (singer or (rec.get("唱者", "") if rec else "")).strip()
        eff_plat = plat or (str(rec.get("平台", "")).lower() if rec else "netease")
        eff_url = str(rec.get("url", "") or "") if rec else ""
        if not eff_title:
            return {"success": False, "message": "缺少歌名，无法在线补抓歌词"}

        cred = (
            await self._appreciator.get_bili_credential()
            if (eff_plat == "bilibili" or self.config.appreciate.lyrics_bili_fallback)
            else None
        )
        track: dict[str, Any] = {
            "platform": eff_plat,
            "id": ident,
            "title": eff_title,
            "artist": eff_singer,
            "url": eff_url,
            "ncm_id": int(ident) if eff_plat == "netease" and ident.isdigit() else 0,
        }
        await self._appreciator.enrich_track_lyrics(track, bili_client=cred)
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
        await asyncio.to_thread(_upsert_jsonl_record, paths.lyrics, lyric_entry)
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
        paths = self._paths
        merged = _load_merged_music_records(paths.lyrics, paths.reviews)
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
        cred = await self._appreciator.get_bili_credential()
        paths = self._paths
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
                    await self._appreciator.enrich_track_lyrics(track, bili_client=cred)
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
                        await asyncio.to_thread(_upsert_jsonl_record, paths.lyrics, lyric_entry)
                        ok += 1
                    else:
                        fail += 1
                except Exception:
                    fail += 1
                await asyncio.sleep(1.0)
            remain = max(0, total_missing - ok)
            self._backfill_status = f"本批补词完成：成功 {ok} 首，未找到 {fail} 首（剩余缺词约 {remain} 首）"
            self._get_logger().info("[麦麦识曲] %s", self._backfill_status)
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
        paths = self._paths

        def _delete_sync() -> Dict[str, Any]:
            with STORAGE_LOCK:
                writes: list[tuple[Path, str]] = []
                removed_lyrics = 0
                title = ""
                eff_plat = plat
                if paths.lyrics.exists():
                    raw = paths.lyrics.read_text(encoding="utf-8")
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
                        writes.append((paths.lyrics, _jsonl_text(raw, new_lines)))
                        removed_lyrics = 1
                removed_reviews = 0
                if paths.reviews.exists():
                    r_raw = paths.reviews.read_text(encoding="utf-8")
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
                        writes.append((paths.reviews, _jsonl_text(r_raw, kept)))
                if not writes:
                    return {"success": False, "message": f"未找到该条目：{ident}"}

                removed_cache = 0
                if paths.appreciation_cache.exists():
                    try:
                        cache_data = json.loads(paths.appreciation_cache.read_text(encoding="utf-8"))
                        if isinstance(cache_data, dict):
                            keys_to_drop = (
                                [self._appreciator.cache_key(eff_plat, ident)]
                                if eff_plat
                                else [ident, f"netease:{ident}", f"bilibili:{ident}"]
                            )
                            for ck in keys_to_drop:
                                if ck in cache_data:
                                    cache_data.pop(ck, None)
                                    removed_cache += 1
                            if removed_cache:
                                cleaned_c, _ = _prune_cache_dict(cache_data, float(self.config.appreciate.cache_days))
                                writes.append((paths.appreciation_cache, json.dumps(cleaned_c, ensure_ascii=False)))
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
        if not self.config.listen.enabled:
            return _listen_disabled_response()
        ident = (ident or "").strip()
        if not ident:
            return {"ok": False, "success": False, "message": "请填写链接/BV号/网易云ID或搜索词"}
        if self._job:
            return {"ok": False, "success": False, "message": "已有听歌任务在进行，请等待完成"}
        platform = (platform or "auto").strip().lower() or "auto"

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
                    "ok": False,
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
                    "ok": False,
                    "success": False,
                    "message": "没识别到平台：请粘贴B站/网易云音乐/QQ音乐分享文本或链接，或填写BV号、网易云ID、search:歌名",
                }
        if platform == "bilibili":
            bvid = await listen_platforms.parse_bvid(ident, trust_env=trust_env)
            if not bvid:
                return {"ok": False, "success": False, "message": "没解析到B站视频（链接/短链/卡片/BV号）"}
            spec = f"bilibili:{bvid}"
        elif platform in ("netease", "ncm"):
            spec = f"netease:{ident}"
        else:
            return {"ok": False, "success": False, "message": "平台仅支持 auto / bilibili / netease"}

        self._job = f"{platform}:{ident[:40]}"
        self._operation = f"已开始后台实听 {self._job}"
        self._spawn_bg(self._appreciator.listen_spec_job(spec, platform))
        return {"ok": True, "success": True, "message": self._operation}
