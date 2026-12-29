"""主流音乐平台异步搜索与歌词抓取客户端（默认顺序：QQ音乐 → 酷狗音乐 → 网易云音乐 → 咪咕音乐）。"""

from __future__ import annotations

import asyncio
import base64
import logging
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from .matcher import clean_lyric_lines, strip_html

logger = logging.getLogger(__name__)

_MAX_MIGU_LYRIC_BYTES = 2 * 1024 * 1024  # 2MB
_MAX_MIGU_REDIRECTS = 2

PLATFORM_LABELS: dict[str, str] = {
    "qq": "QQ音乐",
    "kugou": "酷狗音乐",
    "netease": "网易云音乐",
    "migu": "咪咕音乐",
}

PLATFORM_ALIASES: dict[str, str] = {
    "qq": "qq",
    "qqmusic": "qq",
    "qq音乐": "qq",
    "q音": "qq",
    "kugou": "kugou",
    "kg": "kugou",
    "酷狗": "kugou",
    "酷狗音乐": "kugou",
    "netease": "netease",
    "ncm": "netease",
    "163": "netease",
    "wy": "netease",
    "wyy": "netease",
    "网易": "netease",
    "网易云": "netease",
    "网易云音乐": "netease",
    "migu": "migu",
    "mg": "migu",
    "咪咕": "migu",
    "咪咕音乐": "migu",
}

_COMMON_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass
class SongCandidate:
    """单个平台返回的一条歌曲候选及其歌词。"""

    platform: str
    song_id: str
    title: str
    artists: str
    album: str = ""
    url: str = ""
    lyric_lines: list[str] = field(default_factory=list)
    inline_lyric_lines: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def platform_label(self) -> str:
        return PLATFORM_LABELS.get(self.platform, self.platform)


def _validate_migu_lyric_url(url: str) -> bool:
    """校验咪咕歌词 URL 合法性：仅允许无 userinfo 的 http/https 且域名属于 migu.cn 白名单。"""
    raw_in = str(url or "")
    if any(ch in raw_in for ch in ("\\", "\r", "\n", "\t")):
        return False
    raw = raw_in.strip()
    if not raw:
        return False
    try:
        parsed = urlparse(raw)
    except Exception:
        return False
    if parsed.scheme not in ("https", "http"):
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    return host == "migu.cn" or host.endswith(".migu.cn")


def normalize_platform_list(raw: str | list[str] | None, default_order: list[str]) -> list[str]:
    """将用户输入或配置中的平台别名规范化为去重后的标准平台 ID 列表。"""
    if raw is None or raw == "":
        items = list(default_order)
    elif isinstance(raw, str):
        items = [seg.strip() for seg in raw.replace("，", ",").split(",") if seg.strip()]
    else:
        items = [str(seg).strip() for seg in raw if str(seg).strip()]

    resolved: list[str] = []
    for item in items:
        key = PLATFORM_ALIASES.get(item.casefold())
        if key and key not in resolved:
            resolved.append(key)
    return resolved or ["qq", "kugou", "netease", "migu"]


class MultiPlatformMusicClient:
    """多平台搜索 + 歌词拉取客户端，全部基于公开接口，无需登录态。"""

    def __init__(self, *, timeout_sec: float = 8.0, use_system_proxy: bool = False) -> None:
        self._timeout = httpx.Timeout(timeout_sec, connect=min(timeout_sec, 6.0))
        self._client = httpx.AsyncClient(
            timeout=self._timeout,
            follow_redirects=True,
            trust_env=use_system_proxy,
            headers={"User-Agent": _COMMON_UA},
        )
        self._lyric_sem = asyncio.Semaphore(5)

    async def close(self) -> None:
        await self._client.aclose()

    async def search_platform(
        self,
        platform: str,
        query: str,
        *,
        limit: int = 6,
        search_mode: str = "auto",
        fetch_lyrics: bool = True,
    ) -> list[SongCandidate]:
        """在指定平台上搜索歌曲；fetch_lyrics=True 时并行拉取完整歌词，False 时仅返回元数据。"""
        if platform == "netease":
            candidates = await self._search_netease(query, limit=limit, search_mode=search_mode)
        elif platform == "kugou":
            candidates = await self._search_kugou(query, limit=limit)
        elif platform == "qq":
            candidates = await self._search_qq(query, limit=limit, search_mode=search_mode)
        elif platform == "migu":
            candidates = await self._search_migu(query, limit=limit)
        else:
            raise ValueError(f"不支持的音乐平台: {platform}")

        if not candidates or not fetch_lyrics:
            return candidates

        await asyncio.gather(*(self._populate_lyrics(cand) for cand in candidates), return_exceptions=True)
        return candidates

    async def _populate_lyrics(self, cand: SongCandidate) -> None:
        """为候选歌曲抓取完整歌词，失败时保留搜索接口附带的内联歌词片段。"""
        async with self._lyric_sem:
            try:
                if cand.platform == "netease":
                    raw = await self.fetch_netease_lyric(cand.song_id)
                elif cand.platform == "kugou":
                    raw = await self._fetch_kugou_lyric(
                        file_hash=cand.song_id,
                        title=cand.title,
                        artists=cand.artists,
                    )
                elif cand.platform == "qq":
                    raw = await self._fetch_qq_lyric(cand.song_id)
                elif cand.platform == "migu":
                    raw = await self._fetch_migu_lyric(str(cand.extra.get("lyric_url") or ""))
                else:
                    raw = ""
            except Exception:
                raw = ""

        lines = clean_lyric_lines(raw)
        if lines:
            cand.lyric_lines = lines
        elif cand.inline_lyric_lines:
            cand.lyric_lines = list(cand.inline_lyric_lines)

    # ===== 1. 网易云音乐 =====

    async def _search_netease(
        self,
        query: str,
        *,
        limit: int,
        search_mode: str,
    ) -> list[SongCandidate]:
        headers = {"Referer": "https://music.163.com/"}
        results: list[SongCandidate] = []
        seen: set[str] = set()

        async def _query_type(search_type: str, req_limit: int) -> list[SongCandidate]:
            items: list[SongCandidate] = []
            # 优先 cloudsearch（能直接返回歌词匹配行），失败回退 search/get/web
            data: dict[str, Any] = {}
            try:
                resp = await self._client.post(
                    "https://music.163.com/api/cloudsearch/pc",
                    data={"s": query, "type": search_type, "limit": str(req_limit), "offset": "0"},
                    headers=headers,
                )
                resp.raise_for_status()
                parsed = resp.json()
                if isinstance(parsed, dict) and parsed.get("code") == 200:
                    data = parsed
            except Exception:
                data = {}

            if not data:
                resp = await self._client.get(
                    "https://music.163.com/api/search/get/web",
                    params={"s": query, "type": search_type, "limit": str(req_limit), "offset": "0"},
                    headers=headers,
                )
                resp.raise_for_status()
                parsed = resp.json()
                if isinstance(parsed, dict) and parsed.get("code") == 200:
                    data = parsed

            songs = (data.get("result") or {}).get("songs") or []
            if not isinstance(songs, list):
                return []

            for song in songs:
                if not isinstance(song, dict):
                    continue
                sid = str(song.get("id") or "").strip()
                title = strip_html(str(song.get("name") or ""))
                if not sid or not title:
                    continue
                ar_list = song.get("ar") or song.get("artists") or []
                artists = ", ".join(
                    strip_html(str(a.get("name") or ""))
                    for a in ar_list
                    if isinstance(a, dict) and a.get("name")
                )
                al = song.get("al") or song.get("album") or {}
                album = strip_html(str(al.get("name") or "")) if isinstance(al, dict) else ""

                inline_raw = song.get("lyrics")
                inline_lines: list[str] = []
                if isinstance(inline_raw, list):
                    inline_lines = clean_lyric_lines("\n".join(str(x) for x in inline_raw))
                elif isinstance(inline_raw, dict) and inline_raw.get("txt"):
                    inline_lines = clean_lyric_lines(str(inline_raw.get("txt")))

                extra: dict[str, Any] = {}
                origin_cover_type = song.get("originCoverType")
                if origin_cover_type is not None:
                    try:
                        extra["origin_cover_type"] = int(origin_cover_type)
                    except (TypeError, ValueError):
                        pass

                items.append(
                    SongCandidate(
                        platform="netease",
                        song_id=sid,
                        title=title,
                        artists=artists,
                        album=album,
                        url=f"https://music.163.com/#/song?id={sid}",
                        inline_lyric_lines=inline_lines,
                        extra=extra,
                    )
                )
            return items

        def _append_unique(batch: list[SongCandidate]) -> None:
            for cand in batch:
                if cand.song_id not in seen and len(results) < limit:
                    seen.add(cand.song_id)
                    results.append(cand)

        if search_mode == "song":
            _append_unique(await _query_type("1", limit))
        elif search_mode == "keyword":
            _append_unique(await _query_type("1", limit))
            if len(results) < limit:
                _append_unique(await _query_type("1006", limit))
        elif search_mode == "lyric":
            _append_unique(await _query_type("1006", limit))
            if len(results) < 2:
                _append_unique(await _query_type("1", limit))
        else:
            lyric_hits = await _query_type("1006", limit)
            _append_unique(lyric_hits[: max(4, limit - 2)])
            if len(results) < limit:
                song_hits = await _query_type("1", limit)
                _append_unique(song_hits)
            if len(results) < limit:
                _append_unique(lyric_hits)

        return results[:limit]

    async def fetch_netease_lyric(self, song_id: str) -> str:
        """抓取网易云音乐完整歌词（含翻译歌词 tlyric），复用长连接池。"""
        resp = await self._client.get(
            "https://music.163.com/api/song/lyric",
            params={"id": song_id, "lv": "1", "kv": "1", "tv": "-1"},
            headers={"Referer": "https://music.163.com/"},
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            return ""
        lrc = (data.get("lrc") or {}).get("lyric") or ""
        tlyric = (data.get("tlyric") or {}).get("lyric") or ""
        return f"{lrc}\n{tlyric}".strip()

    # ===== 2. 酷狗音乐 =====

    async def _search_kugou(self, query: str, *, limit: int) -> list[SongCandidate]:
        results: list[SongCandidate] = []
        seen: set[str] = set()

        try:
            resp = await self._client.get(
                "https://songsearch.kugou.com/song_search_v2",
                params={"keyword": query, "page": "1", "pagesize": str(limit), "platform": "WebFilter"},
            )
            resp.raise_for_status()
            data = resp.json()
            lists = (data.get("data") or {}).get("lists") or []
            for item in lists:
                if not isinstance(item, dict):
                    continue
                fhash = str(item.get("FileHash") or item.get("HQFileHash") or "").strip().lower()
                title = strip_html(str(item.get("SongName") or item.get("FileName") or ""))
                artists = strip_html(str(item.get("SingerName") or ""))
                album = strip_html(str(item.get("AlbumName") or ""))
                album_id = str(item.get("AlbumID") or "").strip()
                if not fhash or not title or fhash in seen:
                    continue
                seen.add(fhash)
                url = (
                    f"https://www.kugou.com/song/#hash={fhash}&album_id={album_id}"
                    if album_id
                    else f"https://www.kugou.com/song/#hash={fhash}"
                )
                results.append(
                    SongCandidate(
                        platform="kugou",
                        song_id=fhash,
                        title=title,
                        artists=artists,
                        album=album,
                        url=url,
                        extra={"album_id": album_id} if album_id else {},
                    )
                )
                if len(results) >= limit:
                    break
        except Exception:
            results = []

        if results:
            return results

        # 实测 mobilecdn.kugou.com 使用腾讯云 CDN 证书（CN=*.cdn.myqcloud.com）与域名不匹配，
        # 作为 https://songsearch.kugou.com/song_search_v2 之后的第二回退保留 http://。
        resp = await self._client.get(
            "http://mobilecdn.kugou.com/api/v3/search/song",
            params={"format": "json", "keyword": query, "page": "1", "pagesize": str(limit)},
        )
        resp.raise_for_status()
        data = resp.json()
        info = (data.get("data") or {}).get("info") or []
        for item in info:
            if not isinstance(item, dict):
                continue
            fhash = str(item.get("hash") or "").strip().lower()
            title = strip_html(str(item.get("songname") or ""))
            artists = strip_html(str(item.get("singername") or ""))
            album = strip_html(str(item.get("album_name") or ""))
            album_id = str(item.get("album_id") or "").strip()
            if not fhash or not title or fhash in seen:
                continue
            seen.add(fhash)
            url = (
                f"https://www.kugou.com/song/#hash={fhash}&album_id={album_id}"
                if album_id
                else f"https://www.kugou.com/song/#hash={fhash}"
            )
            results.append(
                SongCandidate(
                    platform="kugou",
                    song_id=fhash,
                    title=title,
                    artists=artists,
                    album=album,
                    url=url,
                    extra={"album_id": album_id} if album_id else {},
                )
            )
            if len(results) >= limit:
                break
        return results

    async def _fetch_kugou_lyric(self, *, file_hash: str, title: str, artists: str) -> str:
        kw = f"{artists} - {title}".strip(" -")
        r_search = await self._client.get(
            "https://krcs.kugou.com/search",
            params={
                "ver": "1",
                "man": "yes",
                "client": "mobi",
                "hash": file_hash,
                "keyword": kw,
            },
        )
        r_search.raise_for_status()
        sdata = r_search.json()
        cands = sdata.get("candidates") or []
        if not cands or not isinstance(cands, list):
            return ""
        best = cands[0]
        lid = best.get("id")
        akey = best.get("accesskey")
        if not lid or not akey:
            return ""
        r_dl = await self._client.get(
            "https://lyrics.kugou.com/download",
            params={
                "ver": "1",
                "client": "pc",
                "id": str(lid),
                "accesskey": str(akey),
                "fmt": "lrc",
                "charset": "utf8",
            },
        )
        r_dl.raise_for_status()
        ddata = r_dl.json()
        b64 = ddata.get("content") or ""
        if not b64:
            return ""
        return base64.b64decode(b64).decode("utf-8", errors="ignore")

    # ===== 3. QQ音乐 =====

    async def _search_qq(
        self,
        query: str,
        *,
        limit: int,
        search_mode: str,
    ) -> list[SongCandidate]:
        headers = {"Referer": "https://y.qq.com/"}
        results: list[SongCandidate] = []
        seen: set[str] = set()

        async def _query_t(t_val: str, req_limit: int) -> list[SongCandidate]:
            resp = await self._client.get(
                "https://shc6.y.qq.com/soso/fcgi-bin/client_search_cp",
                params={"w": query, "t": t_val, "p": "1", "n": str(req_limit), "format": "json"},
                headers=headers,
            )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict) or data.get("code") != 0:
                return []
            body = data.get("data") or {}
            lst = ((body.get("lyric") or {}).get("list")) or ((body.get("song") or {}).get("list")) or []
            items: list[SongCandidate] = []
            for item in lst:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("songmid") or item.get("mid") or "").strip()
                title = strip_html(str(item.get("songname") or item.get("name") or ""))
                if not mid or not title:
                    continue
                singers = item.get("singer") or []
                artists = ", ".join(
                    strip_html(str(s.get("name") or ""))
                    for s in singers
                    if isinstance(s, dict) and s.get("name")
                )
                album = strip_html(str(item.get("albumname") or ""))
                inline_content = str(item.get("content") or "")
                inline_lines = clean_lyric_lines(inline_content.replace("\\n", "\n")) if inline_content else []
                extra: dict[str, Any] = {}
                raw_songid = item.get("songid")
                if raw_songid is None:
                    raw_songid = item.get("id")
                songid_str = str(raw_songid).strip() if raw_songid is not None else ""
                if songid_str and songid_str.isascii() and songid_str.isdecimal():
                    extra["numeric_id"] = songid_str
                albummid = str(item.get("albummid") or "").strip()
                if albummid:
                    extra["albummid"] = albummid
                items.append(
                    SongCandidate(
                        platform="qq",
                        song_id=mid,
                        title=title,
                        artists=artists,
                        album=album,
                        url=f"https://y.qq.com/n/ryqq/songDetail/{mid}",
                        inline_lyric_lines=inline_lines,
                        extra=extra,
                    )
                )
            return items

        def _append_unique(batch: list[SongCandidate]) -> None:
            for cand in batch:
                if cand.song_id not in seen and len(results) < limit:
                    seen.add(cand.song_id)
                    results.append(cand)

        if search_mode == "song":
            _append_unique(await _query_t("0", limit))
        elif search_mode == "keyword":
            _append_unique(await _query_t("0", limit))
            if len(results) < limit:
                _append_unique(await _query_t("7", limit))
        elif search_mode == "lyric":
            _append_unique(await _query_t("7", limit))
            if len(results) < 2:
                _append_unique(await _query_t("0", limit))
        else:
            lyric_hits = await _query_t("7", limit)
            _append_unique(lyric_hits[: max(4, limit - 2)])
            if len(results) < limit:
                song_hits = await _query_t("0", limit)
                _append_unique(song_hits)
            if len(results) < limit:
                _append_unique(lyric_hits)

        return results[:limit]

    async def _fetch_qq_lyric(self, songmid: str) -> str:
        resp = await self._client.get(
            "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg",
            params={"songmid": songmid, "format": "json", "nobase64": "1"},
            headers={"Referer": "https://y.qq.com/"},
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or data.get("code") != 0:
            return ""
        lrc = str(data.get("lyric") or "")
        trans = str(data.get("trans") or "")
        return f"{lrc}\n{trans}".strip()

    # ===== 4. 咪咕音乐 =====

    async def _search_migu(self, query: str, *, limit: int) -> list[SongCandidate]:
        resp = await self._client.get(
            "https://pd.musicapp.migu.cn/MIGUM3.0/v1.0/content/search_all.do",
            params={
                "text": query,
                "pageNo": "1",
                "pageSize": str(limit),
                "searchSwitch": '{"song":1}',
            },
            headers={"channel": "0146921"},
        )
        resp.raise_for_status()
        data = resp.json()
        songs = ((data.get("songResultData") or {}).get("result")) or []
        results: list[SongCandidate] = []
        seen: set[str] = set()
        for item in songs:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("copyrightId") or item.get("id") or "").strip()
            title = strip_html(str(item.get("name") or ""))
            if not cid or not title or cid in seen:
                continue
            seen.add(cid)
            singers = item.get("singers") or []
            artists = ", ".join(
                strip_html(str(s.get("name") or ""))
                for s in singers
                if isinstance(s, dict) and s.get("name")
            )
            albums = item.get("albums") or []
            album = strip_html(str(albums[0].get("name") or "")) if albums and isinstance(albums[0], dict) else ""
            lyric_url = str(item.get("lyricUrl") or "").strip()
            extra: dict[str, Any] = {"lyric_url": lyric_url}
            raw_migu_id = item.get("id")
            migu_id = str(raw_migu_id).strip() if raw_migu_id is not None else ""
            if migu_id:
                extra["migu_id"] = migu_id
            results.append(
                SongCandidate(
                    platform="migu",
                    song_id=cid,
                    title=title,
                    artists=artists,
                    album=album,
                    url=f"https://music.migu.cn/v3/music/song/{cid}",
                    extra=extra,
                )
            )
            if len(results) >= limit:
                break
        return results

    async def _fetch_migu_lyric(self, lyric_url: str) -> str:
        current_url = str(lyric_url or "").strip()
        if not current_url:
            return ""
        for hop in range(_MAX_MIGU_REDIRECTS + 1):
            if not _validate_migu_lyric_url(current_url):
                logger.warning("[麦麦识曲] 拒绝非咪咕域名白名单歌词 URL: %s", current_url)
                return ""
            async with self._client.stream("GET", current_url, follow_redirects=False) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = str(resp.headers.get("location") or "").strip()
                    if not location or hop >= _MAX_MIGU_REDIRECTS:
                        logger.warning("[麦麦识曲] 咪咕歌词重定向超限或缺少 Location: %s", current_url)
                        return ""
                    next_url = urljoin(current_url, location)
                    if not _validate_migu_lyric_url(next_url):
                        logger.warning("[麦麦识曲] 拒绝咪咕歌词跨站重定向目标: %s", next_url)
                        return ""
                    current_url = next_url
                    continue
                resp.raise_for_status()
                content_length = str(resp.headers.get("content-length") or "").strip()
                if content_length.isdigit() and int(content_length) > _MAX_MIGU_LYRIC_BYTES:
                    logger.warning("[麦麦识曲] 咪咕歌词响应体积超过 2MB 上限，已拒绝: %s", current_url)
                    return ""
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > _MAX_MIGU_LYRIC_BYTES:
                        logger.warning("[麦麦识曲] 咪咕歌词流体积超过 2MB 上限，已中止: %s", current_url)
                        return ""
                    chunks.append(chunk)
                encoding = resp.encoding or "utf-8"
                return b"".join(chunks).decode(encoding, errors="ignore")
        return ""
