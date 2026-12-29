"""模型听歌鉴赏管线：听歌开关门控、单曲防重入锁、听感缓存 0 下载直出、并发补词与档案落盘。"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Callable

import httpx

from . import listen_platforms
from .storage import (
    STORAGE_LOCK,
    _atomic_write_many,
    _extract_credits,
    _extract_singer,
    _extract_tuner,
    _load_merged_music_records,
    _matches_record,
    _prune_cache_dict,
    _upsert_jsonl_record,
)

_DOMESTIC_LISTEN_PROVIDERS = {"dashscope", "token-plan", "siliconflow"}

PROVIDER_BASE = {
    "dashscope": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "token-plan": "https://token-plan.maas.qianwenaiapi.com/compatible-mode/v1",
    "siliconflow": "https://api.siliconflow.cn/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "custom": "",
}

LISTEN_DISABLED_MSG = "模型听歌功能未开启（默认关闭），请在插件配置 [listen] 中开启后再试"


class MusicAppreciator:
    """负责真实音频下载转码、音频大模型 SSE 鉴赏、并发补词与听歌档案落盘。"""

    def __init__(self, host: Any) -> None:
        self._host = host
        self._inflight_locks: dict[str, asyncio.Lock] = {}

    def is_listen_enabled(self) -> bool:
        return bool(self._host.config.listen.enabled)

    def get_song_lock(self, key: str) -> asyncio.Lock:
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
    def cache_key(platform: str, ident: str) -> str:
        plat = str(platform or "").strip().lower()
        rid = str(ident or "").strip()
        if plat == "bilibili":
            return rid
        return f"{plat}:{rid}"

    @staticmethod
    def parse_explicit_spec(spec: str) -> tuple[str, str] | None:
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

    def listen_trust_env(self) -> bool:
        mode = str(getattr(self._host.config.listen, "proxy_mode", "auto") or "auto").strip().lower()
        if mode == "direct":
            return False
        if mode == "system":
            return True
        provider = str(self._host.config.listen.provider or "").strip().lower()
        return provider not in _DOMESTIC_LISTEN_PROVIDERS

    def base_url(self) -> str:
        listen = self._host.config.listen
        return (listen.base_url or "").strip() or PROVIDER_BASE.get(listen.provider, "")

    def cache(self) -> dict[str, Any]:
        cache_path = self._host._paths.appreciation_cache
        with STORAGE_LOCK:
            try:
                raw = json.loads(cache_path.read_text(encoding="utf-8"))
            except Exception:
                raw = {}
        cleaned, _ = _prune_cache_dict(raw, float(self._host.config.appreciate.cache_days))
        return cleaned

    def save_cache(self, data: dict[str, Any]) -> None:
        cache_path = self._host._paths.appreciation_cache
        cleaned, _ = _prune_cache_dict(data, float(self._host.config.appreciate.cache_days))
        with STORAGE_LOCK:
            _atomic_write_many([(cache_path, json.dumps(cleaned, ensure_ascii=False))])

    def lookup_valid_cache_entry(self, ckey: str) -> dict[str, Any] | None:
        days = float(self._host.config.appreciate.cache_days)
        if days <= 0:
            return None
        hit = self.cache().get(ckey)
        if isinstance(hit, dict) and time.time() - float(hit.get("ts", 0) or 0) < days * 86400:
            if str(hit.get("text") or "").strip():
                return hit
        return None

    def lookup_valid_cache(self, ckey: str) -> str:
        hit = self.lookup_valid_cache_entry(ckey)
        return str(hit.get("text") or "").strip() if hit else ""

    def write_cache_entry(self, ckey: str, appreciation: str, track: dict[str, Any]) -> None:
        with STORAGE_LOCK:
            cache = self.cache()
            cache[ckey] = {
                "ts": time.time(),
                "text": appreciation,
                "title": str(track.get("title") or ""),
                "artist": str(track.get("artist") or ""),
                "url": str(track.get("url") or ""),
            }
            self.save_cache(cache)

    def build_cached_track(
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
        paths = self._host._paths
        for rec in _load_merged_music_records(paths.lyrics, paths.reviews):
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

    async def get_bili_credential(self) -> Any:
        """按配置优先级获取 B 站 Credential（自有配置优先，其次在显式开启时只读 JSON 解析）。"""
        bl = self._host.config.bili_linkage
        _unused, cred = await listen_platforms.load_optional_autopilot_credential(
            sessdata=str(getattr(bl, "bili_sessdata", "") or ""),
            bili_jct=str(getattr(bl, "bili_jct", "") or ""),
            buvid3=str(getattr(bl, "bili_buvid3", "") or ""),
            reuse_autopilot=bool(bl.reuse_autopilot_credential),
        )
        return cred

    async def fetch_track(
        self,
        spec: str,
        bili_client: Any = None,
        *,
        fetch_lyrics: bool = True,
    ) -> dict[str, Any]:
        return await listen_platforms.fetch_track(
            spec,
            bili_client=bili_client,
            max_sec=int(self._host.config.appreciate.max_audio_seconds),
            loose=bool(self._host.config.appreciate.lyrics_loose),
            bili_fallback=bool(self._host.config.appreciate.lyrics_bili_fallback),
            search_client=self._host._get_search_client(),
            multiplatform_fallback=bool(self._host.config.appreciate.lyrics_multiplatform_fallback),
            reuse_autopilot_credential=bool(self._host.config.bili_linkage.reuse_autopilot_credential),
            trust_env=bool(self._host.config.search.use_system_proxy),
            audio_format=str(getattr(self._host.config.listen, "audio_format", "mp3") or "mp3"),
            fetch_lyrics=fetch_lyrics,
        )

    async def enrich_track_lyrics(self, track: dict[str, Any], *, bili_client: Any = None) -> dict[str, Any]:
        return await listen_platforms.enrich_track_lyrics(
            track,
            bili_client=bili_client,
            loose=bool(self._host.config.appreciate.lyrics_loose),
            bili_fallback=bool(self._host.config.appreciate.lyrics_bili_fallback),
            search_client=self._host._get_search_client(),
            multiplatform_fallback=bool(self._host.config.appreciate.lyrics_multiplatform_fallback),
            reuse_autopilot_credential=bool(self._host.config.bili_linkage.reuse_autopilot_credential),
            trust_env=bool(self._host.config.search.use_system_proxy),
        )

    async def listen(self, audio_b64: str, title: str, audio_format: str = "wav") -> str:
        if not self.is_listen_enabled():
            raise RuntimeError(LISTEN_DISABLED_MSG)
        listen = self._host.config.listen
        base = self.base_url()
        if not base:
            raise ValueError("未配置 base_url（custom 服务商必填）")
        limit = int(self._host.config.appreciate.appreciate_max_chars)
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
        out: list[str] = []
        async with httpx.AsyncClient(timeout=300, trust_env=self.listen_trust_env()) as hc:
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

    async def record_review(
        self,
        client_self: Any,
        item: Any,
        appreciation: str,
        track: dict[str, Any] | None = None,
        video_desc_tid_fn: Callable[..., Any] | None = None,
    ) -> None:
        if not self._host.config.appreciate.save_reviews:
            return
        paths = self._host._paths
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
            desc = ""
            if video_desc_tid_fn is not None:
                desc, _tid = await video_desc_tid_fn(client_self, item)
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
            replaced = await asyncio.to_thread(_upsert_jsonl_record, paths.reviews, entry)
            self._host._get_logger().info(
                "[麦麦识曲] 听歌档案已%s: %s / 唱者=%s / 平台=%s",
                "去重更新" if replaced else "记录",
                title,
                entry["唱者"],
                platform,
            )
        except Exception as exc:
            self._host._get_logger().warning("[麦麦识曲] 写听歌档案失败: %s", exc)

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
                replaced_ly = await asyncio.to_thread(_upsert_jsonl_record, paths.lyrics, lyric_entry)
                self._host._get_logger().info(
                    "[麦麦识曲] 歌词本已%s: %s（%d 字符，来源:%s）",
                    "去重更新" if replaced_ly else "收录",
                    title,
                    len(lyrics),
                    lyrics_source_value,
                )
            except Exception as exc:
                self._host._get_logger().warning("[麦麦识曲] 写歌词本失败: %s", exc)

    @staticmethod
    def _merge_lyric_fields(dst: dict[str, Any], src: dict[str, Any]) -> None:
        for field_name in ("lyrics", "lyrics_source", "ncm_id", "lyrics_exact", "bili_fallback", "credits"):
            if field_name in src:
                dst[field_name] = src[field_name]

    async def listen_and_enrich_track(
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
        if not self.is_listen_enabled():
            raise RuntimeError(LISTEN_DISABLED_MSG)
        lyric_track = dict(track)
        lyric_task = asyncio.create_task(self.enrich_track_lyrics(lyric_track, bili_client=bili_client))
        try:
            appreciation = await self._host._listen(audio_b64, track["title"], audio_format=audio_fmt)
        except BaseException:
            lyric_task.cancel()
            raise

        try:
            await asyncio.to_thread(self.write_cache_entry, ckey, appreciation, track)
        except Exception as exc:
            self._host._get_logger().warning("[麦麦识曲] 写入听感缓存失败: %s", exc)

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

        await self.record_review(bili_client, item, appreciation, track=track)

        if lyrics_pending_bg:
            base_snapshot = dict(track)

            async def _finish_lyrics_bg() -> None:
                try:
                    await lyric_task
                    if str(lyric_track.get("lyrics") or "").strip():
                        self._merge_lyric_fields(base_snapshot, lyric_track)
                        await self.record_review(bili_client, item, appreciation, track=base_snapshot)
                except Exception as bg_exc:
                    self._host._get_logger().warning("[麦麦识曲] 后台补歌词落盘失败: %s", bg_exc)

            self._host._spawn_bg(_finish_lyrics_bg())

        return appreciation, lyrics_pending_bg

    async def listen_and_record_track(
        self,
        spec: str,
        *,
        bili_client: Any = None,
        wait_lyrics_sec: float = 6.0,
    ) -> tuple[dict[str, Any], str, bool, bool]:
        """统一实听管道：听歌开关门控 + 单曲锁 + 显式 ID 缓存 0 下载直出 + 音频鉴赏与补歌词并发。"""
        if not self.is_listen_enabled():
            raise RuntimeError(LISTEN_DISABLED_MSG)
        explicit = self.parse_explicit_spec(spec)
        lock_key = f"{explicit[0]}:{explicit[1]}" if explicit else (spec or "").strip().lower()
        async with self.get_song_lock(lock_key):
            if explicit is not None:
                pre_ckey = self.cache_key(*explicit)
                cache_entry = self.lookup_valid_cache_entry(pre_ckey)
                if cache_entry is not None:
                    cached_text = str(cache_entry.get("text") or "").strip()
                    cached_track, found_in_records = self.build_cached_track(*explicit, cache_entry=cache_entry)
                    if not found_in_records:
                        await self.record_review(bili_client, None, cached_text, track=cached_track)
                    self._host._get_logger().info(
                        "[麦麦识曲] 命中听感缓存（跳过音频下载与转码）: %s 《%s》", pre_ckey, cached_track["title"]
                    )
                    return cached_track, cached_text, True, False

            track = await self._host._fetch_track(spec, bili_client=bili_client, fetch_lyrics=False)
            ckey = self.cache_key(track["platform"], track["id"])
            if explicit is None:
                cache_entry = self.lookup_valid_cache_entry(ckey)
                if cache_entry is not None:
                    cached_text = str(cache_entry.get("text") or "").strip()
                    found_in_records = False
                    paths = self._host._paths
                    for rec in _load_merged_music_records(paths.lyrics, paths.reviews):
                        if _matches_record(rec, str(track["id"]), str(track["platform"])):
                            found_in_records = True
                            if str(rec.get("歌词", "") or "").strip():
                                track["lyrics"] = rec["歌词"]
                                track["lyrics_source"] = rec.get("歌词来源", "")
                            break
                    if not found_in_records:
                        await self.record_review(bili_client, None, cached_text, track=track)
                    self._host._get_logger().info(
                        "[麦麦识曲] 命中听感缓存，跳过重复调用音频模型: %s 《%s》", ckey, track["title"]
                    )
                    return track, cached_text, True, False

            appreciation, lyrics_pending_bg = await self.listen_and_enrich_track(
                track,
                track["audio_b64"],
                str(track.get("audio_format") or "wav"),
                ckey=ckey,
                bili_client=bili_client,
                wait_lyrics_sec=wait_lyrics_sec,
            )
            return track, appreciation, False, lyrics_pending_bg

    async def listen_spec_job(self, spec: str, platform: str) -> None:
        try:
            client = (
                await self.get_bili_credential()
                if (platform == "bilibili" or self._host.config.appreciate.lyrics_bili_fallback)
                else None
            )
            track, _appreciation, from_cache, pending_bg = await self.listen_and_record_track(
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
            self._host._operation = f"听完《{track['title']}》（{track['platform']}）{tag}；{lmsg}"
            self._host._get_logger().info("[麦麦识曲] 主动听歌完成: %s", self._host._operation)
        except Exception as exc:
            self._host._operation = f"听歌失败: {type(exc).__name__}: {exc}"
            self._host._get_logger().warning("[麦麦识曲] %s", self._host._operation)
        finally:
            self._host._job = ""

    async def listen_music_link(self, link: str = "") -> str:
        if not self.is_listen_enabled():
            return "当前未开启模型听歌（音频鉴赏）功能（默认关闭），可在插件配置 [listen].enabled 中开启后再使用。"
        if not self._host.config.link_card.tool_enabled:
            return "链接听歌功能已在配置中关闭"

        trust_env = bool(self._host.config.search.use_system_proxy)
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
            cred = (
                await self.get_bili_credential()
                if (platform == "bilibili" or self._host.config.appreciate.lyrics_bili_fallback)
                else None
            )
            spec = f"{platform}:{ident}"
            track, appreciation, from_cache, pending_bg = await self.listen_and_record_track(
                spec, bili_client=cred, wait_lyrics_sec=5.0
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
