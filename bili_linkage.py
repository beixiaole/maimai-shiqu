"""B站刷视频（bilibili-autopilot）可选联动：音乐视频判定、语义分类缓存与听感证据注入。"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from dataclasses import replace
from typing import Any

from . import listen_platforms
from .storage import STORAGE_LOCK, VOCALISTS, _atomic_write_many, _prune_cache_dict

_EPISODE_EXCLUDE_RE = re.compile(r"第\s*\d+\s*期")
_INFO_CACHE_MAX = 500


class BiliLinkageManager:
    """管理与 bilibili-autopilot 的可选运行时联动挂载与音乐视频判定。"""

    def __init__(self, host: Any) -> None:
        self._host = host
        self._original_understand: Any = None
        self._client_cls: Any = None
        self._mount_task: asyncio.Task | None = None
        self._mounted: bool = False
        self._info_cache: dict[str, tuple[str, int]] = {}

    @property
    def is_wanted(self) -> bool:
        cfg = self._host.config
        return bool(cfg.plugin.enabled and cfg.listen.enabled and cfg.bili_linkage.enabled)

    def sync_config(self) -> None:
        if self.is_wanted:
            if not self._mounted and (self._mount_task is None or self._mount_task.done()):
                self._mount_task = asyncio.create_task(self.mount_when_ready())
        else:
            if self._mount_task is not None and not self._mount_task.done():
                self._mount_task.cancel()
            self._mount_task = None
            if self._mounted:
                self.unmount()

    def stop(self) -> None:
        if self._mount_task is not None and not self._mount_task.done():
            self._mount_task.cancel()
        self._mount_task = None
        self.unmount()

    def unmount(self) -> None:
        if not self._mounted:
            return
        if self._client_cls is not None and self._original_understand is not None:
            self._client_cls.understand = self._original_understand
            self._host._get_logger().info("[麦麦识曲] 已还原 bilibili-autopilot BiliClient.understand")
        self._client_cls = None
        self._original_understand = None
        self._mounted = False

    async def mount_when_ready(self) -> None:
        for _ in range(60):
            if not self.is_wanted:
                return
            client_mod = None
            for key, mod in list(sys.modules.items()):
                if re.search(r"bilibili[-_]autopilot\.client$", key) and hasattr(mod, "BiliClient"):
                    client_mod = mod
                    break
            if client_mod is not None:
                self._client_cls = client_mod.BiliClient
                self._original_understand = self._client_cls.understand
                mgr = self

                async def understand_wrapper(client_self: Any, item: Any, max_chars: int) -> Any:
                    item2, ev = await mgr._original_understand(client_self, item, max_chars)
                    try:
                        if mgr.is_wanted and await mgr.is_music(client_self, item2):
                            ev = await mgr.appreciate(client_self, item2, ev)
                    except Exception as exc:
                        mgr._host._get_logger().warning(
                            "[麦麦识曲] 听后感失败 %s: %s", getattr(item2, "bvid", ""), exc
                        )
                    return item2, ev

                self._client_cls.understand = understand_wrapper
                self._mounted = True
                self._host._get_logger().info("[麦麦识曲] 已开启联动：挂载到 bilibili-autopilot BiliClient.understand")
                return
            await asyncio.sleep(2)
        self._host._get_logger().warning("[麦麦识曲] 已开启B站联动，但未检测到 bilibili-autopilot 运行，保持独立模式")

    async def video_desc_tid(self, client_self: Any, item: Any) -> tuple[str, int]:
        if item.bvid in self._info_cache:
            return self._info_cache[item.bvid]
        desc = getattr(item, "description", "") or ""
        tid = 0
        try:
            from bilibili_api import video

            cred = listen_platforms.extract_bili_credential(client_self)
            info = await video.Video(bvid=item.bvid, credential=cred).get_info()
            desc = (info or {}).get("desc") or desc
            tid = int((info or {}).get("tid") or 0)
        except Exception as exc:
            self._host._get_logger().warning("[麦麦识曲] 拉取视频简介失败 %s: %s", item.bvid, exc)
        if len(self._info_cache) >= _INFO_CACHE_MAX:
            for old_key in list(self._info_cache.keys())[: _INFO_CACHE_MAX // 4]:
                self._info_cache.pop(old_key, None)
        self._info_cache[item.bvid] = (desc, tid)
        return desc, tid

    def song_like_heuristic(self, title: str) -> bool:
        title_low = str(title or "").lower()
        song_words = [
            "feat", "ft.", "cover", "翻唱", "原创曲", "演奏", "乐器", "钢琴", "吉他", "小提琴", "现场", "live", "mv",
        ]
        return (
            ("《" in title and "》" in title)
            or any(w in title_low for w in song_words)
            or any(v.lower() in title_low for v in VOCALISTS)
        )

    async def judge_song(self, client_self: Any, item: Any) -> bool:
        judge_path = self._host._paths.judge_cache
        try:
            cache = json.loads(judge_path.read_text(encoding="utf-8"))
            if not isinstance(cache, dict):
                cache = {}
        except Exception:
            cache = {}
        days = float(self._host.config.bili_linkage.judge_cache_days)
        cache, _ = _prune_cache_dict(cache, days)
        bvid = str(getattr(item, "bvid", "") or "")
        title = str(getattr(item, "title", "") or "")
        hit = cache.get(bvid)
        if isinstance(hit, dict) and time.time() - float(hit.get("ts", 0) or 0) < days * 86400:
            return bool(hit.get("is_song"))
        desc, tid = await self.video_desc_tid(client_self, item)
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
        music_tids = set(self._host.config.bili_linkage.music_tids or [])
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
            res = await self._host.ctx.llm.generate(
                prompt,
                task_name=self._host.config.bili_linkage.judge_task,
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
            is_song = self.song_like_heuristic(title)
            kind = "歌曲" if is_song else "非歌曲"
            reason = f"LLM判定失败({err or '空响应'})，回退启发式"
        cache[bvid] = {"ts": time.time(), "is_song": is_song, "kind": kind, "reason": reason}
        try:
            with STORAGE_LOCK:
                _atomic_write_many([(judge_path, json.dumps(cache, ensure_ascii=False))])
        except Exception:
            pass
        return is_song

    async def is_music(self, client_self: Any, item: Any) -> bool:
        bl = self._host.config.bili_linkage
        mode = str(bl.browse_listen_mode or "strict").lower()
        if mode == "off":
            return False
        kws = bl.music_keywords or []
        tids = set(bl.music_tids or [])
        desc, tid = await self.video_desc_tid(client_self, item)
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
            return await self.judge_song(client_self, item)
        core_tids = {28, 31, 30, 59, 29, 193}
        if tid in core_tids:
            return True
        return tid in tids and self.song_like_heuristic(title)

    async def fetch_audio_b64(self, client_self: Any, item: Any) -> tuple[str, str]:
        return await listen_platforms.download_bili_audio_b64(
            item.bvid,
            credential=listen_platforms.extract_bili_credential(client_self),
            max_sec=int(self._host.config.appreciate.max_audio_seconds),
            audio_format=str(getattr(self._host.config.listen, "audio_format", "mp3") or "mp3"),
            trust_env=bool(self._host.config.search.use_system_proxy),
        )

    async def appreciate(self, client_self: Any, item: Any, ev: Any) -> Any:
        if not self._host.config.listen.enabled:
            return ev
        appreciator = self._host._appreciator
        async with appreciator.get_song_lock(f"bilibili:{item.bvid}"):
            appreciation = appreciator.lookup_valid_cache(item.bvid)
            if not appreciation:
                desc, _tid = await self.video_desc_tid(client_self, item)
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
                audio_b64, audio_fmt = await self.fetch_audio_b64(client_self, item)
                appreciation, _pending = await appreciator.listen_and_enrich_track(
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
        self._host._get_logger().info("[麦麦识曲] %s 听后感已注入证据", item.bvid)
        return new_ev
