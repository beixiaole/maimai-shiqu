"""群内歌曲链接/分享卡片后台轮询与主动听歌监控。"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from . import listen_platforms
from .storage import _atomic_write_many

_SEEN_LINKS_MAX = 2000


class LinkMonitor:
    """扫描群内新出现的歌曲链接或分享卡片并在开启模型听歌时触发后台实听。"""

    def __init__(self, host: Any) -> None:
        self._host = host
        self._link_task: asyncio.Task | None = None
        self._auto_cooldown: dict[str, float] = {}

    @property
    def is_wanted(self) -> bool:
        cfg = self._host.config
        return bool(cfg.plugin.enabled and cfg.listen.enabled and cfg.link_card.auto_listen)

    def sync_config(self) -> None:
        if self.is_wanted:
            if self._link_task is None or self._link_task.done():
                self._link_task = asyncio.create_task(self.auto_link_loop())
        elif self._link_task is not None:
            if not self._link_task.done():
                self._link_task.cancel()
            self._link_task = None

    def stop(self) -> None:
        if self._link_task is not None and not self._link_task.done():
            self._link_task.cancel()
        self._link_task = None

    async def auto_link_loop(self) -> None:
        seen_path = self._host._paths.link_card_seen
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
            cfg = self._host.config.link_card
            await asyncio.sleep(max(15, int(cfg.poll_seconds)))
            if not self.is_wanted:
                continue
            try:
                streams = await self._host.ctx.call_capability("chat.get_group_streams", platform="qq")
            except Exception:
                continue
            for s in streams or []:
                sid = s.get("session_id") if isinstance(s, dict) else None
                if not sid:
                    continue
                try:
                    recent = await self._host.ctx.call_capability(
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
                        text, trust_env=bool(self._host.config.search.use_system_proxy)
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
                    self._host._spawn_bg(self.auto_listen(key, sid, intent))

    async def auto_listen(self, spec: str, stream_id: str, intent: bool = False) -> None:
        if not self._host.config.listen.enabled:
            return
        try:
            platform = str(spec or "").split(":", 1)[0].lower()
            cred = (
                await self._host._appreciator.get_bili_credential()
                if (platform == "bilibili" or self._host.config.appreciate.lyrics_bili_fallback)
                else None
            )
            track, appreciation, _from_cache, _pending_bg = await self._host._appreciator.listen_and_record_track(
                spec, bili_client=cred, wait_lyrics_sec=12.0
            )
            if intent and self._host.config.link_card.inject_context and stream_id:
                await self._host.ctx.call_capability(
                    "maisaka.context.append",
                    stream_id=stream_id,
                    segments=[{"type": "text", "text": f"[歌曲听感] 《{track['title']}》({spec})：{appreciation}"}],
                )
            self._host._get_logger().info("[麦麦识曲] 群内主动听歌完成: %s 《%s》 intent=%s", spec, track["title"], intent)
        except Exception as exc:
            self._host._get_logger().warning("[麦麦识曲] 群内主动听歌失败 %s: %s", spec, exc)
