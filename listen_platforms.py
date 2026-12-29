"""多平台音频拉取、异步转码、纯 JSON B站凭据构造与四平台歌词补全（B站 / 网易云音乐 + QQ/酷狗/咪咕/B站CC 补词）。"""

from __future__ import annotations

import asyncio
import base64
import html
import json
import re
import shutil
import subprocess
import tempfile
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Optional

import httpx

from .matcher import clean_lyric_lines, compute_metadata_similarity
from .search_platforms import MultiPlatformMusicClient, PLATFORM_LABELS
from .storage import _extract_credits

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Referer": "https://music.163.com/"}
SUPPORTED = ("netease", "ncm", "bilibili", "bili")
UNSUPPORTED = {"kuwo": "酷我"}
_MAIBOT_ROOT = Path(__file__).resolve().parents[2]


def _ffmpeg() -> str:
    """定位可用的 ffmpeg 可执行文件（仅依赖 imageio-ffmpeg 与系统 PATH）。"""
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).exists():
            return exe
    except Exception:
        pass
    which_exe = shutil.which("ffmpeg")
    if which_exe:
        cand = Path(which_exe)
        if cand.exists():
            return str(cand)
    return ""


def _to_audio_b64_sync(raw: bytes, max_sec: int, fmt: str = "mp3") -> tuple[str, str]:
    """将原始音频转码为轻量 MP3（首选）或 16k 单声道 WAV，返回 (base64, actual_format)。"""
    ff = _ffmpeg()
    if not ff:
        raise ValueError("缺少 ffmpeg，无法转码音频")
    target_fmt = "mp3" if str(fmt or "").strip().lower() == "mp3" else "wav"
    with tempfile.TemporaryDirectory(prefix="maimai_shiqu_") as tmpdir:
        src = Path(tmpdir) / "input.src"
        src.write_bytes(raw)
        if target_fmt == "mp3":
            out_mp3 = Path(tmpdir) / "output.mp3"
            subprocess.run(
                [
                    ff, "-y", "-i", str(src), "-t", str(max_sec),
                    "-ar", "24000", "-ac", "1", "-b:a", "64k", "-f", "mp3", str(out_mp3),
                ],
                capture_output=True,
                timeout=180,
                check=False,
            )
            if out_mp3.exists() and out_mp3.stat().st_size > 0:
                return base64.b64encode(out_mp3.read_bytes()).decode("ascii"), "mp3"
        out_wav = Path(tmpdir) / "output.wav"
        subprocess.run(
            [ff, "-y", "-i", str(src), "-t", str(max_sec), "-ar", "16000", "-ac", "1", "-f", "wav", str(out_wav)],
            capture_output=True,
            timeout=180,
            check=False,
        )
        if not out_wav.exists() or out_wav.stat().st_size == 0:
            raise ValueError("ffmpeg 转码失败")
        return base64.b64encode(out_wav.read_bytes()).decode("ascii"), "wav"


async def _to_audio_b64(raw: bytes, max_sec: int, fmt: str = "mp3") -> tuple[str, str]:
    """异步在线程池执行 ffmpeg 转码，不阻塞事件循环。"""
    return await asyncio.to_thread(_to_audio_b64_sync, raw, max_sec, fmt)


def extract_bili_credential(obj: Any) -> Any:
    """兼容直接传入 bilibili_api.Credential 或带 .credential / ._cred 属性的客户端对象。"""
    if obj is None:
        return None
    if hasattr(obj, "credential"):
        cred = getattr(obj, "credential")
        if cred is not None:
            return cred
        if hasattr(obj, "_cred"):
            return getattr(obj, "_cred")
        return None
    if hasattr(obj, "_cred"):
        return getattr(obj, "_cred")
    return obj


def _build_bili_credential(
    *,
    sessdata: str = "",
    bili_jct: str = "",
    buvid3: str = "",
    dedeuserid: str = "",
    ac_time_value: str = "",
) -> Any:
    sd = str(sessdata or "").strip()
    jct = str(bili_jct or "").strip()
    b3 = str(buvid3 or "").strip()
    uid = str(dedeuserid or "").strip()
    act = str(ac_time_value or "").strip()
    if not any((sd, jct, b3, uid, act)):
        return None
    from bilibili_api import Credential

    return Credential(
        sessdata=sd or None,
        bili_jct=jct or None,
        buvid3=b3 or None,
        dedeuserid=uid or None,
        ac_time_value=act or None,
    )


async def load_optional_autopilot_credential(
    *,
    sessdata: str = "",
    bili_jct: str = "",
    buvid3: str = "",
    reuse_autopilot: bool = False,
    cred_path: Path | None = None,
) -> tuple[None, Any]:
    """纯 JSON 凭据构造入口：优先使用自有配置凭据，其次在显式允许时只读解析 autopilot credential.json。

    不修改 sys.path，不 import 任何外部插件模块。返回 (None, Credential | None)。
    """
    own_cred = _build_bili_credential(sessdata=sessdata, bili_jct=bili_jct, buvid3=buvid3)
    if own_cred is not None:
        return None, own_cred

    if not reuse_autopilot:
        return None, None

    target_path = (
        Path(cred_path)
        if cred_path is not None
        else (_MAIBOT_ROOT / "data" / "plugins" / "local.bilibili-autopilot" / "credential.json")
    )
    if not target_path.exists() or not target_path.is_file():
        return None, None

    try:
        raw = json.loads(target_path.read_text(encoding="utf-8"))
    except Exception:
        return None, None
    if not isinstance(raw, dict):
        return None, None
    source = raw.get("credential") if isinstance(raw.get("credential"), dict) else raw
    cred = _build_bili_credential(
        sessdata=str(source.get("sessdata") or ""),
        bili_jct=str(source.get("bili_jct") or ""),
        buvid3=str(source.get("buvid3") or ""),
        dedeuserid=str(source.get("dedeuserid") or ""),
        ac_time_value=str(source.get("ac_time_value") or ""),
    )
    return None, cred


async def _load_optional_autopilot_credential() -> Any:
    """仅返回只读解析的 bilibili_api.Credential 对象（找不到时返回 None）。"""
    _unused, credential = await load_optional_autopilot_credential(reuse_autopilot=True)
    return credential


async def download_bili_audio_b64(
    bvid: str,
    *,
    credential: Any = None,
    max_sec: int = 300,
    audio_format: str = "mp3",
    trust_env: bool = False,
) -> tuple[str, str]:
    """拉取 B 站视频 DASH 音频流并异步转码，返回 (audio_b64, actual_format)。"""
    from bilibili_api import Credential, video

    resolved_cred = extract_bili_credential(credential)
    cred = resolved_cred if resolved_cred is not None else Credential()
    v = video.Video(bvid=bvid, credential=cred)
    play = await v.get_download_url(page_index=0)
    aud = ((play or {}).get("dash") or {}).get("audio") or []
    if not aud:
        raise ValueError("B站无可用音频流")
    url = aud[0].get("baseUrl") or aud[0].get("base_url")
    async with httpx.AsyncClient(timeout=150, follow_redirects=True, trust_env=trust_env) as hc:
        r = await hc.get(url, headers={"Referer": "https://www.bilibili.com", "User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        raw = r.content
    return await _to_audio_b64(raw, max_sec, fmt=audio_format)


fetch_bili_audio = download_bili_audio_b64


async def _netease_search(keyword: str, limit: int = 5, *, trust_env: bool = False) -> list[dict[str, Any]]:
    for attempt in range(2):
        async with httpx.AsyncClient(timeout=20, headers=UA, follow_redirects=True, trust_env=trust_env) as hc:
            r = await hc.get(
                "https://music.163.com/api/search/get/web",
                params={"s": keyword, "type": 1, "limit": limit},
            )
            r.raise_for_status()
            j = r.json()
            if j.get("code") == 405:
                await asyncio.sleep(4 * (attempt + 1))
                continue
            songs = ((j.get("result") or {}).get("songs")) or []
            return [
                {
                    "id": s["id"],
                    "name": s["name"],
                    "artist": "/".join(a["name"] for a in s.get("artists", [])),
                }
                for s in songs
            ]
    return []


BV_RE = re.compile(r"BV[0-9A-Za-z]{10}")
SHORT_RE = re.compile(r"https?://(?:b23\.tv|bili2233\.cn|acg\.tv)/[0-9A-Za-z]+")


async def parse_bvid(text: str, *, trust_env: bool = False) -> str:
    """从群消息/链接/小程序卡片文本里提取 BV 号；短链自动解析跳转。"""
    text = text or ""
    m = BV_RE.search(text)
    if m:
        return m.group(0)
    for sm in SHORT_RE.finditer(text):
        try:
            async with httpx.AsyncClient(
                timeout=15,
                follow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0"},
                trust_env=trust_env,
            ) as hc:
                r = await hc.get(sm.group(0))
                bm = BV_RE.search(str(r.url))
                if bm:
                    return bm.group(0)
        except Exception:
            continue
    return ""


NETEASE_URL_RE = re.compile(
    r"https?://(?:163cn\.tv|music\.163\.com|y\.music\.163\.com|st\.music\.163\.com)/[^\s)）]+", re.I
)
QQ_URL_RE = re.compile(r"https?://(?:[A-Za-z0-9-]+\.)*y\.qq\.com/[^\s)）]+", re.I)
NETEASE_ID_RE = re.compile(r"[?&]id=(\d+)|/song/(\d+)")
SHARE_SONG_RE = re.compile(r"分享(.+?)的单曲《(.+?)》")
QQ_SHARE_RE = re.compile(r"《([^》]+)》\s*[-—–]\s*([^\s(@（\n]+)")


async def parse_share(text: str, *, trust_env: bool = False) -> Optional[dict[str, Any]]:
    """从分享文本/链接识别平台与歌曲标识。返回 {platform, ident, title, artist} 或 None。"""
    text = text or ""
    m_share = SHARE_SONG_RE.search(text)
    share_artist = m_share.group(1).strip() if m_share else ""
    share_title = m_share.group(2).strip() if m_share else ""
    if not share_title:
        m_qq_txt = QQ_SHARE_RE.search(text)
        if m_qq_txt:
            share_title = m_qq_txt.group(1).strip()
            share_artist = m_qq_txt.group(2).strip()

    # 1) B站
    bvid = await parse_bvid(text, trust_env=trust_env)
    if bvid:
        return {"platform": "bilibili", "ident": bvid, "title": share_title, "artist": share_artist}

    # 2) 网易云音乐直链里的 id
    m_id = NETEASE_ID_RE.search(text)
    if m_id:
        return {
            "platform": "netease",
            "ident": m_id.group(1) or m_id.group(2),
            "title": share_title,
            "artist": share_artist,
        }

    # 3) 网易云音乐短链/域名
    for um in NETEASE_URL_RE.finditer(text):
        url = um.group(0).rstrip(".,;!?，。；！？")
        try:
            async with httpx.AsyncClient(
                timeout=15, follow_redirects=True, headers=UA, trust_env=trust_env
            ) as hc:
                r = await hc.get(url)
            m2 = NETEASE_ID_RE.search(str(r.url))
            if m2:
                return {
                    "platform": "netease",
                    "ident": m2.group(1) or m2.group(2),
                    "title": share_title,
                    "artist": share_artist,
                }
        except Exception:
            continue

    # 4) QQ 音乐链接：若含歌名则自动跨平台转为网易云音乐检索，否则返回 qq 供提示
    m_qq = QQ_URL_RE.search(text)
    if m_qq:
        if share_title:
            return {
                "platform": "netease",
                "ident": f"search:{share_title} {share_artist}".strip(),
                "title": share_title,
                "artist": share_artist,
                "from_platform": "qq",
            }
        return {
            "platform": "qq",
            "ident": m_qq.group(0).rstrip(".,;!?，。；！？"),
            "title": share_title,
            "artist": share_artist,
        }

    # 5) 分享文本兜底：歌名+歌手搜网易云音乐
    if share_title:
        return {
            "platform": "netease",
            "ident": f"search:{share_title} {share_artist}".strip(),
            "title": share_title,
            "artist": share_artist,
        }
    return None


def _clean_title(title: str) -> str:
    t = re.sub(r"【[^】]*】|\[[^\]]*\]|（[^）]*）|\([^)]*\)", "", title or "")
    return re.sub(r"\s+", " ", t).strip()


def _song_core(title: str) -> str:
    m = re.search(r"《([^》]+)》", title or "")
    if m:
        return m.group(1).strip()
    return _clean_title(title)


async def _netease_lyric(
    sid: int,
    *,
    search_client: MultiPlatformMusicClient | None = None,
    trust_env: bool = False,
) -> str:
    """拉取网易云音乐歌词（含翻译歌词 tlyric）；传入 search_client 时复用其长连接。"""
    if search_client is not None and hasattr(search_client, "fetch_netease_lyric"):
        return await search_client.fetch_netease_lyric(str(sid))
    async with httpx.AsyncClient(timeout=20, headers=UA, follow_redirects=True, trust_env=trust_env) as hc:
        r = await hc.get(
            "https://music.163.com/api/song/lyric",
            params={"id": sid, "lv": 1, "kv": 1, "tv": -1},
        )
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, dict):
            return ""
        lrc = (data.get("lrc") or {}).get("lyric") or ""
        tlyric = (data.get("tlyric") or {}).get("lyric") or ""
        return f"{lrc}\n{tlyric}".strip()


async def _netease_audio(sid: int, *, trust_env: bool = False) -> bytes:
    async with httpx.AsyncClient(timeout=120, headers=UA, follow_redirects=True, trust_env=trust_env) as hc:
        r = await hc.get(f"https://music.163.com/song/media/outer/url?id={sid}.mp3")
        if r.status_code == 200 and len(r.content) > 20000 and "audio" in r.headers.get("content-type", ""):
            return r.content
        r2 = await hc.get(
            "https://music.163.com/api/song/enhance/player/url",
            params={"id": sid, "ids": f"[{sid}]", "br": 320000},
        )
        data = (r2.json().get("data") or [{}])[0]
        url = data.get("url")
        if not url:
            raise ValueError("网易云音乐该歌曲无可用播放链接（VIP/下架/需cookie）")
        r3 = await hc.get(url)
        r3.raise_for_status()
        return r3.content


async def _netease_detail(sid: int, *, trust_env: bool = False) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=20, headers=UA, follow_redirects=True, trust_env=trust_env) as hc:
        r = await hc.get("https://music.163.com/api/song/detail/", params={"ids": f"[{sid}]"})
        songs = r.json().get("songs") or []
        if not songs:
            return {}
        s = songs[0]
        return {
            "duration_s": (s.get("duration") or 0) / 1000.0,
            "artists": "/".join(a["name"] for a in s.get("artists", [])),
            "album": (s.get("album") or {}).get("name", ""),
        }


def _corroborates(expect_artist: str, duration: Any, detail: dict[str, Any]) -> bool:
    if not detail:
        return False
    tokens = [t for t in re.split(r"[/、&,，\s]+", expect_artist or "") if len(t) >= 2]
    hay = f"{detail.get('artists', '')} {detail.get('album', '')}".lower()
    if any(t.lower() in hay for t in tokens):
        return True
    if duration and detail.get("duration_s") and abs(float(duration) - float(detail["duration_s"])) <= 5:
        return True
    return False


async def _lyrics_for_title(
    title: str,
    artist: str,
    duration: Any = None,
    strict: bool = False,
    loose: bool = False,
    search_client: MultiPlatformMusicClient | None = None,
    multiplatform_fallback: bool = True,
    trust_env: bool = False,
) -> tuple[str, int, bool, str]:
    """返回 (歌词, 网易云id, 是否同版本佐证, 歌词来源标注)。

    先查网易云音乐；若无词且开启 multiplatform_fallback，依次通过酷狗音乐 / QQ音乐 / 咪咕音乐补全歌词。
    """
    netease_label = PLATFORM_LABELS["netease"]
    clean = _clean_title(title)
    core = _song_core(title)
    core = re.split(r"[/｜|feat\.?|ft\.?]", core, flags=re.I)[0].strip()
    kws = [core, f"{core} {artist}".strip()][:2]
    seen: set[str] = set()
    fallback = ("", 0)

    for kw in kws:
        if not kw or kw in seen:
            continue
        seen.add(kw)
        await asyncio.sleep(0.4)
        try:
            hits = await _netease_search(kw, 5, trust_env=trust_env)
        except Exception:
            continue
        for hit in hits:
            name = hit["name"]
            if name not in clean and clean not in name and core not in name and name not in core:
                continue
            if strict:
                try:
                    detail = await _netease_detail(hit["id"], trust_env=trust_env)
                except Exception:
                    continue
                if not _corroborates(artist, duration, detail):
                    if loose and not fallback[0]:
                        try:
                            ly = await _netease_lyric(hit["id"], search_client=search_client, trust_env=trust_env)
                        except Exception:
                            ly = ""
                        if ly:
                            fallback = (ly, hit["id"])
                    continue
            try:
                ly = await _netease_lyric(hit["id"], search_client=search_client, trust_env=trust_env)
            except Exception:
                continue
            if ly:
                return ly, hit["id"], True, f"同版本({netease_label})"
        if strict and not loose:
            break

    if loose and fallback[0]:
        return fallback[0], fallback[1], False, f"原曲对照({netease_label})"

    # 多平台歌词补全：依次尝试酷狗音乐、QQ音乐、咪咕音乐
    if multiplatform_fallback and core:
        own_client = search_client is None
        client = search_client or MultiPlatformMusicClient(timeout_sec=8.0, use_system_proxy=trust_env)
        try:
            query_str = f"{core} {artist}".strip() if artist else core
            for plat in ("kugou", "qq", "migu"):
                try:
                    cands = await client.search_platform(plat, query_str, limit=4, search_mode="keyword")
                except Exception:
                    continue
                best_cand = None
                best_meta = 0.0
                for c in cands:
                    if not c.lyric_lines:
                        continue
                    meta = compute_metadata_similarity(core, c.title, c.artists, c.album)
                    if meta > best_meta:
                        best_meta = meta
                        best_cand = c
                if best_cand and best_meta >= 0.72:
                    raw_ly = "\n".join(best_cand.lyric_lines)
                    if clean_lyric_lines(raw_ly):
                        label = PLATFORM_LABELS.get(plat, plat)
                        exact_match = bool(artist and artist.lower() in best_cand.artists.lower())
                        src_label = f"同版本({label})" if exact_match else f"多平台补全({label})"
                        return raw_ly, 0, exact_match, src_label
        finally:
            if own_client:
                await client.close()

    return "", 0, False, ""


def _match_norm(text: str) -> str:
    s = html.unescape(str(text or ""))
    s = re.sub(r"<[^>]+>", "", s).lower()
    return re.sub(r"[^\w]+", "", s, flags=re.UNICODE)


def _search_song_name(title: str) -> str:
    raw = _clean_title(_song_core(title or ""))
    for sep in ("｜", "|", "／", "/"):
        if sep in raw:
            raw = raw.split(sep, 1)[0]
    return _match_norm(raw)


async def _bili_lyrics_fallback(
    title: str,
    artist: str,
    bili_client: Any = None,
    *,
    reuse_autopilot_credential: bool = False,
    trust_env: bool = False,
) -> tuple[str, dict[str, Any], str]:
    """主流平台无歌词时，按歌名搜索 B 站并取中文 CC 字幕。返回 (lyrics, credits, bvid)。"""
    credential = extract_bili_credential(bili_client)
    if credential is None and reuse_autopilot_credential:
        credential = await _load_optional_autopilot_credential()
    keyword = _search_song_name(title)
    if not keyword:
        return "", {}, ""
    try:
        from bilibili_api import Credential, search, video

        if credential is None:
            credential = Credential()
        res = await search.search_by_type(keyword, search.SearchObjectType.VIDEO, page=1)
    except Exception:
        return "", {}, ""
    items = res.get("result") if isinstance(res, dict) else None
    if not isinstance(items, list):
        return "", {}, ""

    core_norm = keyword
    artist_tokens: list[str] = []
    for tok in re.split(r"[/／、,，&＆;；|\s]+", str(artist or "")):
        n = _match_norm(tok)
        if n and n not in artist_tokens:
            artist_tokens.append(n)
    scored: list[tuple[float, str]] = []
    for pos, it in enumerate(items):
        if not isinstance(it, dict):
            continue
        bvid = str(it.get("bvid") or "")
        if not bvid:
            continue
        title_plain = html.unescape(re.sub(r"<[^>]+>", "", str(it.get("title") or "")))
        cand_norm = _match_norm(title_plain)
        if not cand_norm:
            continue
        author_norm = _match_norm(str(it.get("author") or ""))
        author_hit = bool(author_norm) and any(
            tok and (tok in author_norm or author_norm in tok) for tok in artist_tokens
        )
        contains_core = bool(core_norm) and core_norm in cand_norm
        sim = SequenceMatcher(None, core_norm, cand_norm).ratio() if core_norm else 0.0
        if not (contains_core or (author_hit and sim >= 0.45)):
            continue
        score = (100.0 if contains_core else 0.0) + (20.0 if author_hit else 0.0) + sim * 50.0 - pos * 0.01
        scored.append((score, bvid))
    scored.sort(key=lambda x: x[0], reverse=True)
    candidates: list[str] = []
    for _score, bvid in scored:
        if bvid not in candidates:
            candidates.append(bvid)
        if len(candidates) >= 3:
            break
    if not candidates:
        return "", {}, ""

    for bvid in candidates:
        try:
            v = video.Video(bvid=bvid, credential=credential)
            info = await v.get_info()
            if not isinstance(info, dict):
                continue
            cid = info.get("cid")
            if not cid and info.get("pages"):
                cid = (info["pages"][0] or {}).get("cid")
            if not cid:
                continue
            sub = await v.get_subtitle(cid=cid)
            subtitles = (sub or {}).get("subtitles") if isinstance(sub, dict) else None
            if not isinstance(subtitles, list):
                continue
            zh_subs = []
            for idx, s in enumerate(subtitles):
                if not isinstance(s, dict):
                    continue
                lan = str(s.get("lan") or "").lower()
                if lan.startswith("zh"):
                    zh_subs.append((0, idx, s))
                elif lan.startswith("ai-zh"):
                    zh_subs.append((1, idx, s))
            if not zh_subs:
                continue
            zh_subs.sort(key=lambda x: (x[0], x[1]))
            sub_url = str(zh_subs[0][2].get("subtitle_url") or "").strip()
            if not sub_url:
                continue
            if sub_url.startswith("//"):
                sub_url = "https:" + sub_url
            elif not sub_url.startswith(("http://", "https://")):
                sub_url = "https://" + sub_url.lstrip("/")
            async with httpx.AsyncClient(
                timeout=20,
                follow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com/"},
                trust_env=trust_env,
            ) as hc:
                sr = await hc.get(sub_url)
                sr.raise_for_status()
                data = sr.json()
            lines = []
            for item in data.get("body") or []:
                if not isinstance(item, dict):
                    continue
                content = str(item.get("content") or "").strip()
                if not content or not re.sub(r"[♪♫♬♩\s]+", "", content):
                    continue
                lines.append(content)
            lyrics = "\n".join(lines).strip()
            if not lyrics:
                continue
            desc = str(info.get("desc") or "")
            video_title = str(info.get("title") or title or "")
            credits = _extract_credits(video_title, desc)
            return lyrics, credits, bvid
        except Exception:
            continue
    return "", {}, ""


async def enrich_track_lyrics(
    track: dict[str, Any],
    *,
    bili_client: Any = None,
    loose: bool = True,
    bili_fallback: bool = True,
    search_client: MultiPlatformMusicClient | None = None,
    multiplatform_fallback: bool = True,
    reuse_autopilot_credential: bool = False,
    trust_env: bool = False,
) -> dict[str, Any]:
    """独立为歌曲补全歌词（网易云音乐 → 酷狗音乐 → QQ音乐 → 咪咕音乐 → B站CC），支持并发与历史补词。"""
    platform = str(track.get("platform") or "").strip().lower()
    title = str(track.get("title") or "").strip()
    artist = str(track.get("artist") or "").strip()
    info = track.get("info") if isinstance(track.get("info"), dict) else {}
    duration = info.get("duration") if isinstance(info, dict) else None
    lyrics = ""
    lyrics_source = ""
    ncm_id = int(track.get("ncm_id") or 0)
    exact = True

    if platform == "netease":
        try:
            sid = int(str(track.get("id") or "0"))
        except ValueError:
            sid = ncm_id
        if sid:
            ncm_id = sid
            try:
                lyrics = await _netease_lyric(sid, search_client=search_client, trust_env=trust_env)
            except Exception:
                lyrics = ""
            if lyrics:
                lyrics_source = f"同版本({PLATFORM_LABELS['netease']})"
        if not lyrics and multiplatform_fallback and title:
            mp_ly, mp_nid, mp_exact, mp_src = await _lyrics_for_title(
                title,
                artist,
                strict=False,
                loose=loose,
                search_client=search_client,
                multiplatform_fallback=True,
                trust_env=trust_env,
            )
            if mp_ly:
                lyrics = mp_ly
                lyrics_source = mp_src
                exact = mp_exact
                if mp_nid:
                    ncm_id = mp_nid
    elif title:
        lyrics, ncm_id, exact, lyrics_source = await _lyrics_for_title(
            title,
            artist,
            duration=duration,
            strict=(platform == "bilibili"),
            loose=loose,
            search_client=search_client,
            multiplatform_fallback=multiplatform_fallback,
            trust_env=trust_env,
        )

    track["lyrics"] = lyrics
    track["lyrics_source"] = lyrics_source
    track["ncm_id"] = ncm_id
    track["lyrics_exact"] = exact

    # B站CC回退按自身开关独立工作，不依赖 lyrics_loose
    if not lyrics and bili_fallback and title:
        try:
            fb_lyrics, fb_credits, fb_bvid = await _bili_lyrics_fallback(
                title,
                artist,
                bili_client,
                reuse_autopilot_credential=reuse_autopilot_credential,
                trust_env=trust_env,
            )
        except Exception:
            fb_lyrics, fb_credits, fb_bvid = "", {}, ""
        if fb_lyrics:
            track["lyrics"] = fb_lyrics
            track["lyrics_source"] = "B站CC"
            track["lyrics_exact"] = False
            track["bili_fallback"] = fb_bvid
            track["credits"] = fb_credits or {}
    return track


async def fetch_track(
    spec: str,
    bili_client: Any = None,
    max_sec: int = 300,
    loose: bool = False,
    bili_fallback: bool = True,
    search_client: MultiPlatformMusicClient | None = None,
    multiplatform_fallback: bool = True,
    reuse_autopilot_credential: bool = False,
    trust_env: bool = False,
    audio_format: str = "mp3",
    fetch_lyrics: bool = True,
) -> dict[str, Any]:
    """拉取网易云音乐或 B 站音频流并转码；严格禁止读取服务器本地文件。"""
    spec = (spec or "").strip()
    if not spec:
        raise ValueError("音频来源不能为空；仅支持 netease / bilibili")
    if ":" in spec:
        platform, ident = spec.split(":", 1)
    elif spec.upper().startswith("BV"):
        platform, ident = "bilibili", spec
    else:
        raise ValueError(f"不支持的音频来源 {spec!r}；仅支持 netease / bilibili")
    platform = platform.lower().strip()
    ident = ident.strip()
    if platform in UNSUPPORTED:
        raise ValueError(f"{UNSUPPORTED[platform]} 暂不支持音频拉取，仅支持 netease / bilibili")
    if platform not in SUPPORTED:
        raise ValueError(f"不支持的平台 {platform!r}；仅支持 netease / bilibili")

    if platform in ("netease", "ncm"):
        if ident.startswith("search:"):
            hits = await _netease_search(ident[7:], 5, trust_env=trust_env)
            if not hits:
                raise ValueError("网易云音乐搜索无结果")
            sid = hits[0]["id"]
            title, artist = hits[0]["name"], hits[0]["artist"]
        else:
            sid = int(ident)
            async with httpx.AsyncClient(timeout=20, headers=UA, follow_redirects=True, trust_env=trust_env) as hc:
                r = await hc.get("https://music.163.com/api/song/detail/", params={"ids": f"[{sid}]"})
                songs = r.json().get("songs") or []
                if not songs:
                    raise ValueError("网易云音乐歌曲不存在")
                title = songs[0]["name"]
                artist = "/".join(a["name"] for a in songs[0].get("artists", []))
        raw = await _netease_audio(sid, trust_env=trust_env)
        audio_b64, actual_fmt = await _to_audio_b64(raw, max_sec, fmt=audio_format)
        track: dict[str, Any] = {
            "platform": "netease",
            "id": str(sid),
            "title": title,
            "artist": artist,
            "audio_b64": audio_b64,
            "audio_format": actual_fmt,
            "lyrics": "",
            "lyrics_source": "",
            "ncm_id": sid,
            "url": f"https://music.163.com/#/song?id={sid}",
        }
        if fetch_lyrics:
            await enrich_track_lyrics(
                track,
                bili_client=bili_client,
                loose=loose,
                bili_fallback=bili_fallback,
                search_client=search_client,
                multiplatform_fallback=multiplatform_fallback,
                reuse_autopilot_credential=reuse_autopilot_credential,
                trust_env=trust_env,
            )
        return track

    if platform in ("bilibili", "bili"):
        from bilibili_api import Credential, video

        credential = extract_bili_credential(bili_client)
        if credential is None and reuse_autopilot_credential:
            credential = await _load_optional_autopilot_credential()
        if credential is None:
            credential = Credential()
        v = video.Video(bvid=ident, credential=credential)
        info = await v.get_info()
        audio_b64, actual_fmt = await download_bili_audio_b64(
            ident,
            credential=credential,
            max_sec=max_sec,
            audio_format=audio_format,
            trust_env=trust_env,
        )
        title = info["title"]
        artist = info["owner"]["name"]
        track = {
            "platform": "bilibili",
            "id": ident,
            "title": title,
            "artist": artist,
            "audio_b64": audio_b64,
            "audio_format": actual_fmt,
            "lyrics": "",
            "lyrics_source": "",
            "ncm_id": 0,
            "lyrics_exact": False,
            "url": f"https://www.bilibili.com/video/{ident}",
            "info": info,
        }
        if fetch_lyrics:
            await enrich_track_lyrics(
                track,
                bili_client=bili_client,
                loose=loose,
                bili_fallback=bili_fallback,
                search_client=search_client,
                multiplatform_fallback=multiplatform_fallback,
                reuse_autopilot_credential=reuse_autopilot_credential,
                trust_env=trust_env,
            )
        return track

    raise ValueError(f"不支持的平台 {platform!r}；仅支持 netease / bilibili")
