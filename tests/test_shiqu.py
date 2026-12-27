"""麦麦识曲单元测试：覆盖本地歌词本速查、四平台顺序搜歌、缓存0下载直出、跨平台隔离与工具元数据校验。"""

from __future__ import annotations

import importlib
import importlib.util
import json
import logging
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from typing import Any

PLUGIN_DIR = Path(__file__).resolve().parents[1]
PKG_NAME = "_test_local_maimai_shiqu"


def _load_pkg():
    if PKG_NAME in sys.modules:
        return sys.modules[PKG_NAME]
    spec = importlib.util.spec_from_file_location(
        PKG_NAME,
        PLUGIN_DIR / "__init__.py",
        submodule_search_locations=[str(PLUGIN_DIR)],
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[PKG_NAME] = mod
    spec.loader.exec_module(mod)
    return mod


pkg = _load_pkg()
config_mod = sys.modules[f"{PKG_NAME}.config"]
plugin_mod = sys.modules[f"{PKG_NAME}.plugin"]
storage_mod = sys.modules[f"{PKG_NAME}.storage"]
search_plat = sys.modules[f"{PKG_NAME}.search_platforms"]
listen_plat = importlib.import_module(f"{PKG_NAME}.listen_platforms")


class _FakeLLM:
    def __init__(self, reply: str = '{"choice": 1, "reason": "原唱标准版"}') -> None:
        self.reply = reply
        self.calls: list[dict[str, Any]] = []

    async def generate(self, prompt: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"prompt": prompt, "kwargs": kwargs})
        return {"success": True, "response": self.reply, "model": "fast_model"}


class _FakeCtx:
    def __init__(self, llm_reply: str = '{"choice": 1, "reason": "原唱标准版"}') -> None:
        self.llm = _FakeLLM(llm_reply)
        self.logger = logging.getLogger("test-maimai-shiqu")


class _FakeSearchClient:
    def __init__(self, mapping: dict[str, list[Any]]) -> None:
        self.mapping = mapping
        self.called: list[str] = []

    async def search_platform(self, platform: str, query: str, *, limit: int = 6, search_mode: str = "auto") -> list[Any]:
        del query, limit, search_mode
        self.called.append(platform)
        return self.mapping.get(platform, [])

    async def close(self) -> None:
        pass


def _make_plugin(fake_client: Any, llm_reply: str = '{"choice": 1, "reason": "原唱"}', local_first: bool = False) -> Any:
    p = plugin_mod.create_plugin()
    cfg = config_mod.MaiShiquConfig()
    cfg.search.check_local_book_first = local_first
    p._plugin_config_instance = cfg
    p._ctx = _FakeCtx(llm_reply)
    p._search_client = fake_client
    return p


class MaiShiquTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_book_fast_hit_and_fuzzy_recall(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ly_path = Path(td) / "lyrics_book.jsonl"
            rv_path = Path(td) / "music_reviews.jsonl"
            now = time.time()
            ly_path.write_text(
                json.dumps(
                    {
                        "平台": "bilibili",
                        "id": "BV1test123456",
                        "url": "https://www.bilibili.com/video/BV1test123456",
                        "歌名": "青花瓷",
                        "唱者": "周杰伦",
                        "歌词来源": "同版本(QQ音乐)",
                        "歌词": "[01:02.15]天青色等烟雨 而我在等你\n[01:06.20]炊烟袅袅升起 隔江千万里",
                        "ts": now,
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            rv_path.write_text(
                json.dumps(
                    {"平台": "bilibili", "id": "BV1test123456", "bvid": "BV1test123456", "歌名": "青花瓷", "评价": "古筝和人声特别清透"},
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

            orig_ly, orig_rv = plugin_mod.LYRICS_PATH, plugin_mod.REVIEW_PATH
            plugin_mod.LYRICS_PATH, plugin_mod.REVIEW_PATH = ly_path, rv_path
            try:
                client = _FakeSearchClient({})
                p = _make_plugin(client, local_first=True)
                # 带错别字查询也能 0 网络开销命中本地歌词本并带出听感
                res = await p.handle_search_song_by_lyrics(query="天青色等烟雨而我在等着你")
                self.assertTrue(res["found"])
                self.assertEqual(res["platform"], "local_book")
                self.assertIn("古筝", res["local_review"])
                self.assertEqual(client.called, [])

                # music_recall 同样支持错别字模糊召回
                rec = await p.tool_music_recall(query="天青色等烟雨而我在等着你", days=0, kind="review")
                self.assertIn("青花瓷", rec)
                self.assertIn("古筝", rec)
            finally:
                plugin_mod.LYRICS_PATH, plugin_mod.REVIEW_PATH = orig_ly, orig_rv

    async def test_local_book_hint_does_not_falsely_reject_generic_preference(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ly_path = Path(td) / "lyrics_book.jsonl"
            rv_path = Path(td) / "music_reviews.jsonl"
            ly_path.write_text(
                json.dumps(
                    {
                        "平台": "netease",
                        "id": "186016",
                        "url": "https://music.163.com/#/song?id=186016",
                        "歌名": "晴天",
                        "唱者": "周杰伦",
                        "歌词来源": "同版本(网易云音乐)",
                        "歌词": "故事的小黄花 从出生那年就飘着",
                        "ts": time.time(),
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            rv_path.write_text("", encoding="utf-8")

            orig_ly, orig_rv = plugin_mod.LYRICS_PATH, plugin_mod.REVIEW_PATH
            plugin_mod.LYRICS_PATH, plugin_mod.REVIEW_PATH = ly_path, rv_path
            try:
                client = _FakeSearchClient({})
                p = _make_plugin(client, local_first=True)
                # 通用偏好词（如“要原唱”“中文”）不应误拒本地原唱高分命中
                res_ok = await p.handle_search_song_by_lyrics(query="故事的小黄花 从出生那年就飘着", hint="要原唱")
                self.assertTrue(res_ok["found"])
                self.assertEqual(res_ok["platform"], "local_book")
                self.assertEqual(client.called, [])

                # 明确指定不同歌手或翻唱版本时，才跳过本地转在线搜索
                res_singer = await p.handle_search_song_by_lyrics(query="故事的小黄花 从出生那年就飘着", hint="林俊杰")
                self.assertFalse(res_singer["found"])
                self.assertEqual(client.called, ["qq", "kugou", "netease", "migu"])

                client2 = _FakeSearchClient({})
                p2 = _make_plugin(client2, local_first=True)
                res_cover = await p2.handle_search_song_by_lyrics(query="故事的小黄花 从出生那年就飘着", hint="要翻唱")
                self.assertFalse(res_cover["found"])
                self.assertEqual(client2.called, ["qq", "kugou", "netease", "migu"])
            finally:
                plugin_mod.LYRICS_PATH, plugin_mod.REVIEW_PATH = orig_ly, orig_rv

    async def test_sequential_search_tie_judge_and_not_found(self) -> None:
        c1 = search_plat.SongCandidate(platform="netease", song_id="1", title="青花瓷(翻唱)", artists="路人", lyric_lines=["天青色等烟雨 而我在等你"])
        c2 = search_plat.SongCandidate(platform="netease", song_id="2", title="青花瓷", artists="周杰伦", lyric_lines=["天青色等烟雨 而我在等你"])
        client = _FakeSearchClient({"netease": [c1, c2]})
        p = _make_plugin(client, llm_reply='{"choice": 1, "reason": "周杰伦原唱"}', local_first=False)
        res = await p.handle_search_song_by_lyrics(query="天青色等烟雨 而我在等你")
        self.assertTrue(res["found"])
        self.assertEqual(res["artists"], "周杰伦")
        self.assertEqual(len(p.ctx.llm.calls), 1)

        # 全平台未命中（默认顺序：qq -> kugou -> netease -> migu）
        client_empty = _FakeSearchClient({})
        p2 = _make_plugin(client_empty, local_first=False)
        res2 = await p2.handle_search_song_by_lyrics(query="火星不存在歌词999")
        self.assertFalse(res2["found"])
        self.assertEqual(client_empty.called, ["qq", "kugou", "netease", "migu"])
        self.assertEqual(search_plat.normalize_platform_list("invalid_only", []), ["qq", "kugou", "netease", "migu"])

    async def test_qq_share_cross_platform_parse(self) -> None:
        share = await listen_plat.parse_share("分享周杰伦的单曲《青花瓷》 https://c6.y.qq.com/base/fcgi-bin/u?__=abc")
        self.assertIsNotNone(share)
        self.assertEqual(share["platform"], "netease")
        self.assertEqual(share["from_platform"], "qq")
        self.assertIn("青花瓷", share["ident"])
        with self.assertRaises(ValueError):
            await listen_plat.fetch_track("local:/etc/passwd")
        with self.assertRaises(ValueError):
            await listen_plat.fetch_track("/etc/passwd")

    async def test_component_registration_metadata(self) -> None:
        p = plugin_mod.create_plugin()
        self.assertTrue(type(p).has_config_model())
        comps = {c["name"]: c for c in p.get_components()}
        self.assertTrue({"search_song_by_lyrics", "listen_music_link", "music_recall"}.issubset(comps.keys()))

        # 校验 3 个 Tool 的 SDK 2.x 结构化元数据：link 为 required，枚举参数齐全，且无重复描述
        for tool_name in ("search_song_by_lyrics", "listen_music_link", "music_recall"):
            meta = comps[tool_name]["metadata"]
            desc = str(meta.get("description") or "")
            self.assertTrue(len(desc) >= 20, f"{tool_name} description 过短")
            self.assertNotIn("\n\n", desc, f"{tool_name} 不应拼接重复的 brief/detailed 描述")
            self.assertFalse(meta.get("parameters_raw"), f"{tool_name} 应全部使用 list[ToolParameterInfo]")

        listen_params = {param["name"]: param for param in comps["listen_music_link"]["metadata"]["parameters"]}
        self.assertTrue(listen_params["link"]["required"])

        search_params = {param["name"]: param for param in comps["search_song_by_lyrics"]["metadata"]["parameters"]}
        self.assertEqual(search_params["search_mode"]["enum_values"], ["auto", "lyric", "keyword"])
        self.assertEqual(search_params["search_mode"]["default"], "auto")

        recall_params = {param["name"]: param for param in comps["music_recall"]["metadata"]["parameters"]}
        self.assertEqual(recall_params["kind"]["enum_values"], ["list", "lyrics", "review", "all"])
        self.assertEqual(recall_params["kind"]["default"], "list")

    async def test_dedupe_upsert_cache_prune_and_standalone_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ly_path = td_path / "lyrics_book.jsonl"
            rv_path = td_path / "music_reviews.jsonl"
            cache_path = td_path / "appreciation_cache.json"
            judge_path = td_path / "song_judge_cache.json"
            now = time.time()

            ly_path.write_text(
                "\n".join(
                    [
                        json.dumps({"平台": "netease", "id": "1001", "歌名": "旧标题", "歌词": "旧歌词", "ts": now - 100}, ensure_ascii=False),
                        json.dumps({"平台": "netease", "id": "1001", "歌名": "新标题", "歌词": "新歌词", "ts": now - 10}, ensure_ascii=False),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            cache_path.write_text(
                json.dumps(
                    {
                        "BVold": {"ts": now - 20 * 86400, "text": "过期听感"},
                        "BVnew": {"ts": now - 3600, "text": "新鲜听感"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            judge_path.write_text(
                json.dumps(
                    {
                        "BVold": {"ts": now - 15 * 86400, "is_song": True},
                        "BVnew": {"ts": now - 100, "is_song": False},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            orig_ly, orig_rv, orig_jg = plugin_mod.LYRICS_PATH, plugin_mod.REVIEW_PATH, plugin_mod.JUDGE_CACHE_PATH
            plugin_mod.LYRICS_PATH, plugin_mod.REVIEW_PATH, plugin_mod.JUDGE_CACHE_PATH = ly_path, rv_path, judge_path
            try:
                p = _make_plugin(_FakeSearchClient({}), local_first=False)
                p._cache_path = cache_path
                self.assertFalse(p.config.bili_linkage.enabled)
                self.assertFalse(p.config.bili_linkage.reuse_autopilot_credential)
                await p.on_load()
                self.assertIsNone(p._mount_task)
                if p._maintenance_task is not None:
                    await p._maintenance_task

                ly_rows = plugin_mod._load_lyrics_entries(ly_path)
                self.assertEqual(len(ly_rows), 1)
                self.assertEqual(ly_rows[0]["歌名"], "新标题")

                c_data = json.loads(cache_path.read_text(encoding="utf-8"))
                self.assertEqual(list(c_data.keys()), ["BVnew"])
                j_data = json.loads(judge_path.read_text(encoding="utf-8"))
                self.assertEqual(list(j_data.keys()), ["BVnew"])

                replaced = plugin_mod._upsert_jsonl_record(
                    ly_path, {"平台": "netease", "id": "1001", "歌名": "最新标题", "歌词": "", "ts": now}
                )
                self.assertTrue(replaced)
                ly_rows2 = plugin_mod._load_lyrics_entries(ly_path)
                self.assertEqual(len(ly_rows2), 1)
                self.assertEqual(ly_rows2[0]["歌名"], "最新标题")
                self.assertEqual(ly_rows2[0]["歌词"], "新歌词")
                await p.on_unload()
            finally:
                plugin_mod.LYRICS_PATH, plugin_mod.REVIEW_PATH, plugin_mod.JUDGE_CACHE_PATH = orig_ly, orig_rv, orig_jg

    async def test_explicit_id_cache_hit_skips_fetch_track_completely(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ly_path = td_path / "lyrics_book.jsonl"
            rv_path = td_path / "music_reviews.jsonl"
            cache_path = td_path / "appreciation_cache.json"
            now = time.time()

            rv_path.write_text(
                json.dumps(
                    {
                        "平台": "bilibili",
                        "id": "BV1onlyreview1",
                        "bvid": "BV1onlyreview1",
                        "歌名": "纯档案旧歌",
                        "唱者": "诗岸",
                        "评价": "弦乐铺底非常惊艳",
                        "ts": now,
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            ly_path.write_text("", encoding="utf-8")

            orig_ly, orig_rv = plugin_mod.LYRICS_PATH, plugin_mod.REVIEW_PATH
            plugin_mod.LYRICS_PATH, plugin_mod.REVIEW_PATH = ly_path, rv_path
            try:
                p = _make_plugin(_FakeSearchClient({}), local_first=False)
                p._cache_path = cache_path

                # 1. 国内音频服务商默认直连，海外走系统代理
                self.assertFalse(p._listen_trust_env())
                p.config.listen.provider = "openrouter"
                self.assertTrue(p._listen_trust_env())
                p.config.listen.provider = "dashscope"

                # 2. music_recall 能召回只在 music_reviews.jsonl 里的歌曲
                rec = await p.tool_music_recall(query="纯档案旧歌", days=0, kind="review")
                self.assertIn("纯档案旧歌", rec)
                self.assertIn("弦乐铺底", rec)

                # 3. 统一听歌管道：二次命中缓存时 _fetch_track 调用次数严格为 1（0 下载 0 转码）
                fetch_calls = 0
                listen_calls = 0

                async def fake_fetch(spec: str, bili_client: Any = None, *, fetch_lyrics: bool = True) -> dict[str, Any]:
                    nonlocal fetch_calls
                    del spec, bili_client, fetch_lyrics
                    fetch_calls += 1
                    return {
                        "platform": "netease",
                        "id": "998877",
                        "title": "测试单曲",
                        "artist": "测试歌手",
                        "audio_b64": "AAAA",
                        "audio_format": "mp3",
                        "lyrics": "",
                        "lyrics_source": "",
                        "url": "https://music.163.com/#/song?id=998877",
                    }

                async def fake_listen(audio_b64: str, title: str, audio_format: str = "wav") -> str:
                    nonlocal listen_calls
                    del audio_b64, title
                    self.assertEqual(audio_format, "mp3")
                    listen_calls += 1
                    return "节奏利落，副歌情绪张力很足"

                async def fake_enrich(track: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
                    del kwargs
                    track["lyrics"] = "并发补全测试歌词"
                    track["lyrics_source"] = "同版本(QQ音乐)"
                    return track

                p._fetch_track = fake_fetch  # type: ignore[method-assign]
                p._listen = fake_listen  # type: ignore[method-assign]
                orig_enrich = listen_plat.enrich_track_lyrics
                listen_plat.enrich_track_lyrics = fake_enrich
                try:
                    t1, txt1, c1, _bg1 = await p._listen_and_record_track("netease:998877")
                    self.assertFalse(c1)
                    self.assertEqual(fetch_calls, 1)
                    self.assertEqual(listen_calls, 1)
                    self.assertEqual(t1["lyrics"], "并发补全测试歌词")

                    # 第二次相同显式 ID：必须完全跳过 _fetch_track（fetch_calls 仍为 1）
                    t2, txt2, c2, _bg2 = await p._listen_and_record_track("netease:998877")
                    self.assertTrue(c2)
                    self.assertEqual(fetch_calls, 1)
                    self.assertEqual(listen_calls, 1)
                    self.assertEqual(txt2, txt1)
                    self.assertEqual(t2["title"], "测试单曲")
                    self.assertEqual(t2["lyrics"], "并发补全测试歌词")
                finally:
                    listen_plat.enrich_track_lyrics = orig_enrich
            finally:
                plugin_mod.LYRICS_PATH, plugin_mod.REVIEW_PATH = orig_ly, orig_rv

    async def test_cross_platform_same_id_isolation_in_save_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ly_path = td_path / "lyrics_book.jsonl"
            rv_path = td_path / "music_reviews.jsonl"
            now = time.time()

            # 两个不同平台拥有相同的数字 id="12345"
            ly_rows = [
                {"平台": "netease", "id": "12345", "歌名": "网易歌曲", "唱者": "歌手A", "歌词": "网易歌词", "ts": now},
                {"平台": "qq", "id": "12345", "歌名": "QQ歌曲", "唱者": "歌手B", "歌词": "QQ歌词", "ts": now},
            ]
            rv_rows = [
                {"平台": "netease", "id": "12345", "歌名": "网易歌曲", "唱者": "歌手A", "评价": "网易评价", "ts": now},
                {"平台": "qq", "id": "12345", "歌名": "QQ歌曲", "唱者": "歌手B", "评价": "QQ评价", "ts": now},
            ]
            ly_path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in ly_rows) + "\n", encoding="utf-8")
            rv_path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rv_rows) + "\n", encoding="utf-8")

            orig_ly, orig_rv = plugin_mod.LYRICS_PATH, plugin_mod.REVIEW_PATH
            plugin_mod.LYRICS_PATH, plugin_mod.REVIEW_PATH = ly_path, rv_path
            try:
                p = _make_plugin(_FakeSearchClient({}), local_first=False)

                # 1) 修改 netease:12345，绝不修改 qq:12345
                res_save = await p.api_lyric_save(
                    id="12345",
                    platform="netease",
                    title="网易歌曲-新",
                    singer="歌手A",
                    source="手动修正",
                    lyrics="网易新歌词",
                    review="网易新评价",
                )
                self.assertTrue(res_save["success"])
                after_ly = plugin_mod._load_lyrics_entries(ly_path)
                after_rv = plugin_mod._load_lyrics_entries(rv_path)
                qq_ly = next(r for r in after_ly if r["平台"] == "qq")
                qq_rv = next(r for r in after_rv if r["平台"] == "qq")
                ne_rv = next(r for r in after_rv if r["平台"] == "netease")
                self.assertEqual(qq_ly["歌名"], "QQ歌曲")
                self.assertEqual(qq_rv["评价"], "QQ评价")
                self.assertEqual(ne_rv["评价"], "网易新评价")

                # 2) 删除 netease:12345，绝不误删 qq:12345
                res_del = await p.api_lyric_delete(id="12345", platform="netease")
                self.assertTrue(res_del["success"])
                rem_ly = plugin_mod._load_lyrics_entries(ly_path)
                rem_rv = plugin_mod._load_lyrics_entries(rv_path)
                self.assertEqual(len(rem_ly), 1)
                self.assertEqual(rem_ly[0]["平台"], "qq")
                self.assertEqual(len(rem_rv), 1)
                self.assertEqual(rem_rv[0]["平台"], "qq")
            finally:
                plugin_mod.LYRICS_PATH, plugin_mod.REVIEW_PATH = orig_ly, orig_rv

    async def test_browse_listen_exclude_words_and_episode_regex(self) -> None:
        p = _make_plugin(_FakeSearchClient({}), local_first=False)
        p.config.bili_linkage.browse_listen_mode = "strict"
        p.config.bili_linkage.browse_listen_judge = False

        # 预填 _info_cache，避免访问真实 B站 API（tid=28 为原创音乐核心区）
        p._info_cache["BV1huaqi00001"] = ("原创单曲", 28)
        p._info_cache["BV1qidai00002"] = ("原创单曲", 28)
        p._info_cache["BV1bangy00003"] = ("原创单曲", 28)
        p._info_cache["BV1ep12000004"] = ("音乐合集", 28)
        p._info_cache["BV1ep03000005"] = ("音乐合集", 28)
        p._info_cache["BV1rank000006"] = ("榜单", 28)

        mk = lambda bvid, title: types.SimpleNamespace(bvid=bvid, title=title, duration=210, description="", topic="")

        # “花期”“期待”“榜样”不再被单字“期”“榜”误杀
        self.assertTrue(await p._is_music(None, mk("BV1huaqi00001", "《花期》原创曲")))
        self.assertTrue(await p._is_music(None, mk("BV1qidai00002", "《期待》正式MV")))
        self.assertTrue(await p._is_music(None, mk("BV1bangy00003", "《榜样》翻唱")))

        # “第12期”“第 3 期”和“周榜”能够精确排除
        self.assertFalse(await p._is_music(None, mk("BV1ep12000004", "华语好歌推荐 第12期")))
        self.assertFalse(await p._is_music(None, mk("BV1ep03000005", "翻唱精选 第 3 期")))
        self.assertFalse(await p._is_music(None, mk("BV1rank000006", "2026音乐周榜Top10")))

    async def test_delete_clears_cache_and_cache_preserves_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ly_path = td_path / "lyrics_book.jsonl"
            rv_path = td_path / "music_reviews.jsonl"
            cache_path = td_path / "appreciation_cache.json"
            ly_path.write_text("", encoding="utf-8")
            rv_path.write_text("", encoding="utf-8")

            orig_ly, orig_rv = plugin_mod.LYRICS_PATH, plugin_mod.REVIEW_PATH
            plugin_mod.LYRICS_PATH, plugin_mod.REVIEW_PATH = ly_path, rv_path
            try:
                p = _make_plugin(_FakeSearchClient({}), local_first=False)
                p._cache_path = cache_path

                fetch_calls = 0

                async def fake_fetch(spec: str, bili_client: Any = None, *, fetch_lyrics: bool = True) -> dict[str, Any]:
                    nonlocal fetch_calls
                    del spec, bili_client, fetch_lyrics
                    fetch_calls += 1
                    return {
                        "platform": "netease",
                        "id": "556677",
                        "title": "夜曲",
                        "artist": "周杰伦",
                        "audio_b64": "AAAA",
                        "audio_format": "mp3",
                        "lyrics": "",
                        "lyrics_source": "",
                        "url": "https://music.163.com/#/song?id=556677",
                    }

                async def fake_listen(audio_b64: str, title: str, audio_format: str = "wav") -> str:
                    del audio_b64, title, audio_format
                    return "前奏吉他非常抓耳"

                async def fake_enrich(track: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
                    del kwargs
                    track["lyrics"] = "一群嗜血的蚂蚁被腐肉所吸引"
                    track["lyrics_source"] = "同版本(网易云音乐)"
                    return track

                p._fetch_track = fake_fetch  # type: ignore[method-assign]
                p._listen = fake_listen  # type: ignore[method-assign]
                orig_enrich = listen_plat.enrich_track_lyrics
                listen_plat.enrich_track_lyrics = fake_enrich
                try:
                    # 1. 首次听歌落盘缓存，校验缓存保留 title / artist / url
                    await p._listen_and_record_track("netease:556677")
                    self.assertEqual(fetch_calls, 1)
                    cache_data = json.loads(cache_path.read_text(encoding="utf-8"))
                    self.assertIn("netease:556677", cache_data)
                    self.assertEqual(cache_data["netease:556677"]["title"], "夜曲")
                    self.assertEqual(cache_data["netease:556677"]["artist"], "周杰伦")
                    self.assertEqual(cache_data["netease:556677"]["url"], "https://music.163.com/#/song?id=556677")

                    # 同时写入另一个平台同 ID 的缓存，确保删除不会误伤
                    cache_data["qq:556677"] = {"ts": time.time(), "text": "QQ其他曲", "title": "他曲", "artist": "歌手X"}
                    cache_path.write_text(json.dumps(cache_data, ensure_ascii=False), encoding="utf-8")

                    # 2. 清空本地档案后再次命中缓存，仍能通过缓存元信息还原歌名/歌手且不调 _fetch_track
                    ly_path.write_text("", encoding="utf-8")
                    rv_path.write_text("", encoding="utf-8")
                    t_cached, txt_cached, from_cache, _bg = await p._listen_and_record_track("netease:556677")
                    self.assertTrue(from_cache)
                    self.assertEqual(fetch_calls, 1)
                    self.assertEqual(t_cached["title"], "夜曲")
                    self.assertEqual(t_cached["artist"], "周杰伦")
                    self.assertIn("吉他", txt_cached)
                    # 且已自动补回听歌档案，不会出现有缓存无档案
                    self.assertEqual(len(plugin_mod._load_lyrics_entries(rv_path)), 1)

                    # 3. api_lyric_delete 删除后同步清除 appreciation_cache.json 对应键（不误删 qq:556677）
                    del_res = await p.api_lyric_delete(id="556677", platform="netease")
                    self.assertTrue(del_res["success"])
                    cache_after = json.loads(cache_path.read_text(encoding="utf-8"))
                    self.assertNotIn("netease:556677", cache_after)
                    self.assertIn("qq:556677", cache_after)
                finally:
                    listen_plat.enrich_track_lyrics = orig_enrich
            finally:
                plugin_mod.LYRICS_PATH, plugin_mod.REVIEW_PATH = orig_ly, orig_rv


if __name__ == "__main__":
    unittest.main(verbosity=2)
