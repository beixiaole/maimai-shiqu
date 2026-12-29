"""麦麦识曲全量单元测试：覆盖配置校验、安全加固、数据目录迁移、模型听歌门控、/歌 指令搜歌、多平台识曲与 SDK 组件扫描。"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import json
import logging
import re
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from pydantic import ValidationError

PLUGIN_DIR = Path(__file__).resolve().parents[1]
PKG_NAME = "_test_github_beixiaole_maimai_shiqu"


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
cmd_search_mod = sys.modules[f"{PKG_NAME}.command_search"]


class _FakeLLM:
    def __init__(
        self,
        reply: str = '{"choice": 1, "reason": "原唱标准版"}',
        exc: Exception | None = None,
    ) -> None:
        self.reply = reply
        self.exc = exc
        self.calls: list[dict[str, Any]] = []

    async def generate(self, prompt: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"prompt": prompt, "kwargs": kwargs})
        if self.exc is not None:
            raise self.exc
        return {"success": True, "response": self.reply, "model": "fast_model"}


class _FakeSend:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.custom_sent: list[tuple[str, Any, str]] = []
        self.custom_result: bool = True
        self.custom_exc: Exception | None = None

    async def text(self, text: str, stream_id: str, **kwargs: Any) -> bool:
        del kwargs
        self.sent.append((text, stream_id))
        return True

    async def custom(self, custom_type: str, data: Any, stream_id: str, **kwargs: Any) -> bool:
        del kwargs
        self.custom_sent.append((custom_type, data, stream_id))
        if self.custom_exc is not None:
            raise self.custom_exc
        return self.custom_result


class _FakeCtx:
    def __init__(
        self,
        llm_reply: str = '{"choice": 1, "reason": "原唱标准版"}',
        data_dir: Path | None = None,
    ) -> None:
        self.llm = _FakeLLM(llm_reply)
        self.send = _FakeSend()
        self.logger = logging.getLogger("test-maimai-shiqu")
        self.paths = (
            types.SimpleNamespace(data_dir=data_dir, runtime_dir=data_dir / "_runtime")
            if data_dir is not None
            else None
        )


class _FakeSearchClient:
    def __init__(self, mapping: dict[str, list[Any]]) -> None:
        self.mapping = mapping
        self.called: list[str] = []
        self.call_details: list[dict[str, Any]] = []

    async def search_platform(
        self,
        platform: str,
        query: str,
        *,
        limit: int = 6,
        search_mode: str = "auto",
        fetch_lyrics: bool = True,
    ) -> list[Any]:
        self.called.append(platform)
        self.call_details.append(
            {
                "platform": platform,
                "query": query,
                "limit": limit,
                "search_mode": search_mode,
                "fetch_lyrics": fetch_lyrics,
            }
        )
        return list(self.mapping.get(platform, []))

    async def close(self) -> None:
        pass


def _make_plugin(
    fake_client: Any,
    *,
    llm_reply: str = '{"choice": 1, "reason": "原唱"}',
    local_first: bool = False,
    data_dir: Path | None = None,
    listen_enabled: bool = False,
) -> Any:
    p = plugin_mod.create_plugin()
    cfg = config_mod.MaiShiquConfig()
    cfg.search.check_local_book_first = local_first
    cfg.listen.enabled = listen_enabled
    p._plugin_config_instance = cfg
    p._ctx = _FakeCtx(llm_reply, data_dir=data_dir)
    if data_dir is not None:
        p._paths = storage_mod.DataPaths.from_dir(data_dir)
        p._paths.ensure_dir()
    p._search_client = fake_client
    return p


class MaiShiquTests(unittest.IsolatedAsyncioTestCase):
    # =========================================================================
    # 1. 配置默认值与范围校验
    # =========================================================================

    def test_config_defaults_and_validation(self) -> None:
        cfg = config_mod.MaiShiquConfig()
        self.assertEqual(config_mod.PLUGIN_VERSION, "1.4.0")
        self.assertEqual(cfg.plugin.config_version, "1.4.0")
        self.assertFalse(cfg.bili_linkage.enabled)
        self.assertFalse(cfg.bili_linkage.reuse_autopilot_credential)
        self.assertFalse(cfg.listen.enabled)
        self.assertTrue(cfg.command_search.enabled)
        self.assertEqual(cfg.command_search.max_results, 3)
        self.assertEqual(cfg.command_search.default_platform, "auto")

        # 边界值允许 1 和 10
        self.assertEqual(config_mod.CommandSearchSection(max_results=1).max_results, 1)
        self.assertEqual(config_mod.CommandSearchSection(max_results=10).max_results, 10)
        # 超限触发 Pydantic ValidationError
        with self.assertRaises(ValidationError):
            config_mod.CommandSearchSection(max_results=0)
        with self.assertRaises(ValidationError):
            config_mod.CommandSearchSection(max_results=11)

    # =========================================================================
    # 2. 安全加固：禁止本地文件读取
    # =========================================================================

    async def test_fetch_track_blocks_local_files(self) -> None:
        self.assertEqual(listen_plat.SUPPORTED, ("netease", "ncm", "bilibili", "bili"))
        for bad_spec in ("local:/etc/passwd", "/etc/passwd", "file:///etc/passwd", "C:\\Windows\\win.ini", ""):
            with self.assertRaises(ValueError, msg=f"应拒绝来源: {bad_spec!r}"):
                await listen_plat.fetch_track(bad_spec)

    # =========================================================================
    # 3. 数据目录持久化与平滑迁移
    # =========================================================================

    async def test_data_dir_persistence_and_smooth_migration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            legacy_dir = root / "legacy_plugin_dir"
            target_dir = root / "data" / "plugins" / "github.beixiaole.maimai-shiqu"
            legacy_dir.mkdir(parents=True, exist_ok=True)
            target_dir.mkdir(parents=True, exist_ok=True)

            legacy_payloads = {
                "music_reviews.jsonl": '{"平台":"netease","id":"1","歌名":"旧歌"}\n',
                "lyrics_book.jsonl": '{"平台":"netease","id":"1","歌名":"旧歌","歌词":"旧词"}\n',
                "appreciation_cache.json": '{"netease:1":{"ts":123,"text":"旧听感"}}',
                "song_judge_cache.json": '{"BV1":{"ts":123,"is_song":true}}',
                "link_card_seen.json": '["netease:1"]',
            }
            for fname, content in legacy_payloads.items():
                (legacy_dir / fname).write_text(content, encoding="utf-8")

            # 目标目录预先存在一个文件，迁移时绝不能被覆盖
            existing_marker = '{"preexisting": true}'
            (target_dir / "appreciation_cache.json").write_text(existing_marker, encoding="utf-8")

            migrated = storage_mod.migrate_legacy_data(
                target_dir,
                legacy_dirs=[legacy_dir],
                logger=logging.getLogger("test-migrate"),
            )
            self.assertEqual(
                set(migrated),
                {"music_reviews.jsonl", "lyrics_book.jsonl", "song_judge_cache.json", "link_card_seen.json"},
            )
            # 目标目录 5 个文件齐全，已存在文件未被覆盖，旧目录原文件保留
            for fname, content in legacy_payloads.items():
                self.assertTrue((target_dir / fname).exists())
                self.assertTrue((legacy_dir / fname).exists())
                if fname == "appreciation_cache.json":
                    self.assertEqual((target_dir / fname).read_text(encoding="utf-8"), existing_marker)
                else:
                    self.assertEqual((target_dir / fname).read_text(encoding="utf-8"), content)

            # 再次执行幂等（不会重复迁移）
            self.assertEqual(storage_mod.migrate_legacy_data(target_dir, legacy_dirs=[legacy_dir]), [])

            # on_load 读取 ctx.paths.data_dir 并将 _paths 指向目标目录
            p = plugin_mod.create_plugin()
            cfg = config_mod.MaiShiquConfig()
            cfg.appreciate.dedupe_on_load = False
            p._plugin_config_instance = cfg
            p._ctx = _FakeCtx(data_dir=target_dir)
            await p.on_load()
            try:
                self.assertEqual(p._paths.data_dir, target_dir)
                self.assertEqual(p._paths.reviews, target_dir / "music_reviews.jsonl")
                self.assertEqual(p._paths.lyrics, target_dir / "lyrics_book.jsonl")
            finally:
                await p.on_unload()

    # =========================================================================
    # 4. 咪咕歌词 URL 白名单 & 酷狗 HTTPS 校验
    # =========================================================================

    async def test_migu_url_whitelist_and_kugou_https(self) -> None:
        validate = search_plat._validate_migu_lyric_url
        self.assertTrue(validate("https://d.musicapp.migu.cn/xxx.lrc"))
        self.assertTrue(validate("https://tyqk.migu.cn/a.lrc"))
        self.assertTrue(validate("https://migu.cn/a.lrc"))
        self.assertTrue(validate("http://d.musicapp.migu.cn/a.lrc"))

        for bad in (
            "http://127.0.0.1/a.lrc",
            "https://evil.com/migu.cn/a.lrc",
            "file:///etc/passwd",
            "https://notmigu.cn/a.lrc",
            "https://user:pass@d.musicapp.migu.cn/a.lrc",
            "https://d.musicapp.migu.cn/a\\b.lrc",
            "https://d.musicapp.migu.cn/a.lrc\r\nX-Test: 1",
            "https://d.musicapp.migu.cn/a\nb.lrc",
            "https://d.musicapp.migu.cn/a\tb.lrc",
            "javascript:alert(1)",
            "",
        ):
            self.assertFalse(validate(bad), f"应拒绝不合法 URL: {bad}")

        # _fetch_migu_lyric 对非法 URL 直接返回 "" 且不发起任何网络请求
        client = search_plat.MultiPlatformMusicClient(timeout_sec=2.0)
        try:
            with mock.patch.object(client._client, "stream", side_effect=AssertionError("不应发起请求")):
                self.assertEqual(await client._fetch_migu_lyric("http://127.0.0.1/a.lrc"), "")
                self.assertEqual(await client._fetch_migu_lyric("https://notmigu.cn/a.lrc"), "")
        finally:
            await client.close()

        # 确认酷狗歌词接口已切换 HTTPS
        kugou_src = inspect.getsource(search_plat.MultiPlatformMusicClient._fetch_kugou_lyric)
        self.assertIn("https://krcs.kugou.com/search", kugou_src)
        self.assertIn("https://lyrics.kugou.com/download", kugou_src)
        self.assertNotIn("http://krcs.kugou.com", kugou_src)
        self.assertNotIn("http://lyrics.kugou.com", kugou_src)

    # =========================================================================
    # 5. _ffmpeg() 清理 Playwright 硬编码并修复空路径返回 "." 的 bug
    # =========================================================================

    def test_ffmpeg_no_playwright_and_no_dot_fallback(self) -> None:
        src = inspect.getsource(listen_plat._ffmpeg)
        self.assertNotIn("playwright", src.lower())

        orig_import = __import__

        def _block_imageio(name: str, *args: Any, **kwargs: Any):
            if name == "imageio_ffmpeg":
                raise ImportError("blocked")
            return orig_import(name, *args, **kwargs)

        with mock.patch("builtins.__import__", side_effect=_block_imageio):
            with mock.patch.object(listen_plat.shutil, "which", return_value=None):
                res = listen_plat._ffmpeg()
                self.assertEqual(res, "")
                self.assertNotEqual(res, ".")

    # =========================================================================
    # 6. 纯 JSON B站凭据构造（不修改 sys.path，自有配置优先）
    # =========================================================================

    async def test_pure_json_bili_credential_loader(self) -> None:
        import ast

        lp_source = (PLUGIN_DIR / "listen_platforms.py").read_text(encoding="utf-8")
        tree = ast.parse(lp_source)
        imported_modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_modules.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module.split(".")[0])
        self.assertNotIn("sys", imported_modules)
        self.assertNotIn("importlib", imported_modules)

        with tempfile.TemporaryDirectory() as td:
            cred_file = Path(td) / "credential.json"
            cred_file.write_text(
                json.dumps(
                    {
                        "sessdata": "file_sd",
                        "bili_jct": "file_jct",
                        "buvid3": "file_b3",
                        "dedeuserid": "12345",
                        "ac_time_value": "file_ac",
                    }
                ),
                encoding="utf-8",
            )
            before_path = list(sys.path)

            # 1) 默认 reuse_autopilot=False 且未填自有凭据 -> 返回 (None, None)
            sig = inspect.signature(listen_plat.load_optional_autopilot_credential)
            self.assertFalse(sig.parameters["reuse_autopilot"].default)
            c_obj, cred_none = await listen_plat.load_optional_autopilot_credential(
                cred_path=cred_file
            )
            self.assertIsNone(c_obj)
            self.assertIsNone(cred_none)

            # 2) reuse_autopilot=True -> 纯 JSON 构造 Credential
            c_obj2, cred_file_loaded = await listen_plat.load_optional_autopilot_credential(
                reuse_autopilot=True, cred_path=cred_file
            )
            self.assertIsNone(c_obj2)
            self.assertIsNotNone(cred_file_loaded)
            self.assertEqual(cred_file_loaded.sessdata, "file_sd")
            self.assertEqual(cred_file_loaded.bili_jct, "file_jct")
            self.assertEqual(cred_file_loaded.buvid3, "file_b3")
            self.assertEqual(cred_file_loaded.dedeuserid, "12345")

            # 3) 自有配置优先于旧文件复用
            _, cred_own = await listen_plat.load_optional_autopilot_credential(
                sessdata="own_sd",
                bili_jct="own_jct",
                buvid3="own_b3",
                reuse_autopilot=True,
                cred_path=cred_file,
            )
            self.assertIsNotNone(cred_own)
            self.assertEqual(cred_own.sessdata, "own_sd")
            self.assertEqual(cred_own.bili_jct, "own_jct")

            self.assertEqual(sys.path, before_path)

            # 4) extract_bili_credential 兼容直接 Credential / .credential / ._cred
            self.assertIs(listen_plat.extract_bili_credential(cred_own), cred_own)
            self.assertIs(listen_plat.extract_bili_credential(types.SimpleNamespace(credential=cred_own)), cred_own)
            self.assertIs(listen_plat.extract_bili_credential(types.SimpleNamespace(_cred=cred_own)), cred_own)

    # =========================================================================
    # 7. 模型听歌关闭态门控测试（默认关闭）
    # =========================================================================

    async def test_listen_disabled_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = _make_plugin(_FakeSearchClient({}), data_dir=Path(td), listen_enabled=False)
            p._last_search_hit = {"found": True, "platform": "netease", "song_id": "186016", "title": "晴天", "artists": "周杰伦"}

            async def _forbid(*args: Any, **kwargs: Any) -> Any:
                raise AssertionError("listen.enabled=False 时绝不允许触发下载或音频模型调用")

            p._fetch_track = _forbid  # type: ignore[method-assign]
            p._listen = _forbid  # type: ignore[method-assign]

            # 1) tool_listen_music_link 优雅拒绝
            tool_msg = await p.tool_listen_music_link(link="https://music.163.com/#/song?id=186016")
            self.assertIn("[listen].enabled", tool_msg)

            # 2) WebUI api_listen_submit & api_listen_last_search 返回 ok=False, error=...
            sub_res = await p.api_listen_submit(platform="netease", ident="186016")
            self.assertFalse(sub_res["ok"])
            self.assertFalse(sub_res["success"])
            self.assertIn("未开启", sub_res["error"])

            last_res = await p.api_listen_last_search()
            self.assertFalse(last_res["ok"])
            self.assertIn("未开启", last_res["error"])

            # 3) api_listen_overview 包含 listen_enabled=False
            ov = await p.api_listen_overview()
            self.assertTrue(ov["success"])
            self.assertFalse(ov["listen_enabled"])

            # 4) link_monitor & bili_linkage 均不触发下载与模型调用
            p.config.link_card.auto_listen = True
            p.config.bili_linkage.enabled = True
            self.assertFalse(p._link_monitor.is_wanted)
            self.assertFalse(p._bili_linkage.is_wanted)
            await p._link_monitor.auto_listen("netease:186016", "stream-1", intent=True)
            fake_ev = types.SimpleNamespace(text="orig", segments=[], coverage="文本")
            ev_out = await p._bili_linkage.appreciate(None, types.SimpleNamespace(bvid="BV1test123456"), fake_ev)
            self.assertIs(ev_out, fake_ev)

    # =========================================================================
    # 8. /歌 指令解析、纯文本输出与快速模型判断（不走 Replyer）测试
    # =========================================================================

    async def test_command_song_search_parse_and_execute(self) -> None:
        # 1) 参数解析单测
        self.assertEqual(cmd_search_mod.parse_song_command_args("晴天 网易云"), ("晴天", "netease"))
        self.assertEqual(cmd_search_mod.parse_song_command_args("周杰伦 晴天 qq"), ("周杰伦 晴天", "qq"))
        self.assertEqual(cmd_search_mod.parse_song_command_args("稻香 q音"), ("稻香", "qq"))
        self.assertEqual(cmd_search_mod.parse_song_command_args("晴天 ncm"), ("晴天", "netease"))
        self.assertEqual(cmd_search_mod.parse_song_command_args("晴天 酷狗"), ("晴天", "kugou"))
        self.assertEqual(cmd_search_mod.parse_song_command_args("晴天 咪咕"), ("晴天", "migu"))
        self.assertEqual(cmd_search_mod.parse_song_command_args("晴天"), ("晴天", None))
        self.assertEqual(cmd_search_mod.parse_song_command_args("   "), ("", None))

        # 正则不误抢 /点歌、/歌词 和 /歌手
        pat = re.compile(cmd_search_mod.SONG_COMMAND_PATTERN)
        self.assertIsNotNone(pat.match("/歌"))
        self.assertIsNotNone(pat.match("/歌 晴天"))
        self.assertIsNotNone(pat.match("/搜歌 晴天 网易云"))
        self.assertIsNotNone(pat.match("／歌 晴天"))
        self.assertIsNone(pat.match("/点歌 晴天"))
        self.assertIsNone(pat.match("/歌词 晴天"))
        self.assertIsNone(pat.match("/歌手 晴天"))

        # 构造 12 条模拟歌曲测试截断与纯文本格式
        qq_songs = [
            search_plat.SongCandidate(
                platform="qq",
                song_id=f"qqmid_{i}",
                title=f"晴天{i}",
                artists="周杰伦",
                album="叶惠美" if i % 2 == 1 else "",
                url=f"https://y.qq.com/n/ryqq/songDetail/qqmid_{i}",
                extra={"numeric_id": str(97770 + i)},
            )
            for i in range(1, 13)
        ]
        ne_songs = [
            search_plat.SongCandidate(
                platform="netease",
                song_id="186016",
                title="晴天",
                artists="周杰伦",
                album="叶惠美",
                url="https://music.163.com/#/song?id=186016",
            )
        ]
        mg_no_artist = [
            search_plat.SongCandidate(
                platform="migu",
                song_id="600123",
                title="无名曲",
                artists="",
                url="https://music.migu.cn/v3/music/song/600123",
            )
        ]

        client = _FakeSearchClient({"qq": qq_songs, "netease": ne_songs, "migu": mg_no_artist})
        p = _make_plugin(client, llm_reply='{"order": [1, 2, 3], "reason": "原唱优先"}', listen_enabled=False)

        # Case A: /歌 晴天 网易云 -> 指定平台，仅 1 条候选不触发 LLM，严格纯文本 歌名-唱者，无链接无专辑无“也可指定平台”
        ok, reply, intercepted = await p.handle_song_command(
            stream_id="g-100", user_id="u-1", matched_groups={"args": "晴天 网易云"}
        )
        self.assertTrue(ok)
        self.assertTrue(intercepted)
        self.assertIn("🎵 搜歌结果（网易云音乐）：", reply)
        self.assertIn("1. 晴天-周杰伦", reply)
        self.assertIn("回复 /确认序号（如 /确认1）获取音乐卡片", reply)
        self.assertNotIn("https://music.163.com", reply)
        self.assertNotIn("叶惠美", reply)
        self.assertNotIn("也可指定平台", reply)
        self.assertEqual(client.call_details[-1]["platform"], "netease")
        self.assertEqual(p.ctx.send.sent[-1], (reply, "g-100"))
        self.assertEqual(len(p.ctx.llm.calls), 0)

        # Case A2: 无唱者时统一显示 歌名-未知歌手
        ok_na, reply_na, _ = await p.handle_song_command(
            stream_id="g-100", user_id="u-1", matched_groups={"args": "无名曲 咪咕"}
        )
        self.assertTrue(ok_na)
        self.assertIn("1. 无名曲-未知歌手", reply_na)

        # Case B: /歌 周杰伦 晴天 qq -> 含空格关键词 + 默认返回 3 条截断 + 触发 fast_model 判断（绝不走 Replyer）
        ok2, reply2, intercepted2 = await p.handle_song_command(
            stream_id="g-100", user_id="u-1", matched_groups={"args": "周杰伦 晴天 qq"}
        )
        self.assertTrue(ok2)
        self.assertTrue(intercepted2)
        self.assertEqual(client.call_details[-1]["query"], "周杰伦 晴天")
        self.assertEqual(client.call_details[-1]["platform"], "qq")
        self.assertIn("1. 晴天1-周杰伦", reply2)
        self.assertIn("2. 晴天2-周杰伦", reply2)
        self.assertIn("3. 晴天3-周杰伦", reply2)
        self.assertNotIn("4. 晴天4", reply2)
        self.assertNotIn("https://y.qq.com", reply2)
        self.assertNotIn("也可指定平台", reply2)
        self.assertEqual(len(p.ctx.llm.calls), 1)
        self.assertEqual(p.ctx.llm.calls[-1]["kwargs"].get("task_name"), "fast_model")

        # Case C: /歌 晴天 -> 未指定平台，走默认 qq，必须附带“也可指定平台”提示
        ok3, reply3, intercepted3 = await p.handle_song_command(
            stream_id="g-200", user_id="u-2", matched_groups={"args": "晴天"}
        )
        self.assertTrue(ok3)
        self.assertTrue(intercepted3)
        self.assertIn("QQ音乐", reply3)
        self.assertIn("💡 也可指定平台：/歌 晴天 平台（可选：", reply3)
        self.assertIn("网易云音乐(netease)", reply3)
        self.assertEqual(p.ctx.send.sent[-1][1], "g-200")

        # Case D: 自定义 max_results=10，客户端返回 12 条 -> 严格截断至 10 条
        p.config.command_search.max_results = 10
        p.config.search.enable_fast_model_judge = False
        ok4, reply4, _ = await p.handle_song_command(
            stream_id="g-200", user_id="u-2", matched_groups={"args": "晴天 qq"}
        )
        self.assertTrue(ok4)
        self.assertIn("10. 晴天10-周杰伦", reply4)
        self.assertNotIn("11. 晴天11", reply4)

        # Case E: /歌 空参数 -> 用法提示（含 /确认 提示）
        ok5, reply5, intercepted5 = await p.handle_song_command(stream_id="g-300", matched_groups={"args": ""})
        self.assertTrue(ok5)
        self.assertTrue(intercepted5)
        self.assertIn("用法", reply5)
        self.assertIn("/歌 晴天 网易云", reply5)
        self.assertIn("/确认", reply5)

        # Case F: 默认平台无结果时自动回退后续平台
        client_fb = _FakeSearchClient({"qq": [], "kugou": [], "netease": ne_songs})
        p_fb = _make_plugin(client_fb)
        ok_fb, reply_fb, _ = await p_fb.handle_song_command(stream_id="g-400", matched_groups={"args": "晴天"})
        self.assertTrue(ok_fb)
        self.assertIn("网易云音乐", reply_fb)
        self.assertIn("自动切换", reply_fb)
        self.assertIn("💡 也可指定平台：/歌 晴天 平台", reply_fb)

        # Case G: command_search.enabled=False 时放行
        p.config.command_search.enabled = False
        ok_off, reply_off, intercepted_off = await p.handle_song_command(
            stream_id="g-500", matched_groups={"args": "晴天"}
        )
        self.assertEqual((ok_off, reply_off, intercepted_off), (False, "", False))

    # =========================================================================
    # 8.1 search_platforms 提取数字 ID 与网易云 originCoverType 单测
    # =========================================================================

    async def test_search_platforms_extract_card_ids_and_origin_cover_type(self) -> None:
        class _FakeResp:
            def __init__(self, payload: dict[str, Any]) -> None:
                self._payload = payload

            def raise_for_status(self) -> None:
                pass

            def json(self) -> dict[str, Any]:
                return self._payload

        client = search_plat.MultiPlatformMusicClient(timeout_sec=2.0)
        try:
            # 1) QQ 音乐：提取 songid -> extra["numeric_id"] 与 albummid，同时保持 song_id=songmid
            qq_payload = {
                "code": 0,
                "data": {
                    "song": {
                        "list": [
                            {
                                "songid": 97773,
                                "songmid": "0039MnYb0qxYhV",
                                "songname": "晴天",
                                "singer": [{"name": "周杰伦"}],
                                "albumname": "叶惠美",
                                "albummid": "000MkMni19ClKG",
                            },
                            {
                                "songid": "not_digits",
                                "songmid": "001BadMid",
                                "songname": "晴天(测试)",
                                "singer": [{"name": "测试"}],
                            },
                        ]
                    }
                },
            }
            with mock.patch.object(client._client, "get", new=mock.AsyncMock(return_value=_FakeResp(qq_payload))):
                qq_cands = await client._search_qq("晴天", limit=5, search_mode="song")
            self.assertEqual(len(qq_cands), 2)
            self.assertEqual(qq_cands[0].song_id, "0039MnYb0qxYhV")
            self.assertEqual(qq_cands[0].extra.get("numeric_id"), "97773")
            self.assertEqual(qq_cands[0].extra.get("albummid"), "000MkMni19ClKG")
            self.assertNotIn("numeric_id", qq_cands[1].extra)

            # 2) 网易云音乐：提取 originCoverType -> extra["origin_cover_type"]
            ne_payload = {
                "code": 200,
                "result": {
                    "songs": [
                        {
                            "id": 186016,
                            "name": "晴天",
                            "ar": [{"name": "周杰伦"}],
                            "al": {"name": "叶惠美"},
                            "originCoverType": 1,
                        },
                        {
                            "id": 999001,
                            "name": "晴天",
                            "ar": [{"name": "路人翻唱"}],
                            "al": {"name": "翻唱集"},
                            "originCoverType": 2,
                        },
                    ]
                },
            }
            with mock.patch.object(client._client, "post", new=mock.AsyncMock(return_value=_FakeResp(ne_payload))):
                ne_cands = await client._search_netease("晴天", limit=5, search_mode="song")
            self.assertEqual(len(ne_cands), 2)
            self.assertEqual(ne_cands[0].song_id, "186016")
            self.assertEqual(ne_cands[0].extra.get("origin_cover_type"), 1)
            self.assertEqual(ne_cands[1].extra.get("origin_cover_type"), 2)

            # 3) 酷狗音乐：提取 AlbumID -> extra["album_id"]
            kg_payload = {
                "data": {
                    "lists": [
                        {
                            "FileHash": "ABCDEF123456",
                            "SongName": "晴天",
                            "SingerName": "周杰伦",
                            "AlbumName": "叶惠美",
                            "AlbumID": "555111",
                        }
                    ]
                }
            }
            with mock.patch.object(client._client, "get", new=mock.AsyncMock(return_value=_FakeResp(kg_payload))):
                kg_cands = await client._search_kugou("晴天", limit=5)
            self.assertEqual(len(kg_cands), 1)
            self.assertEqual(kg_cands[0].extra.get("album_id"), "555111")

            # 4) 咪咕音乐：提取 id -> extra["migu_id"] 并保留 lyric_url
            mg_payload = {
                "songResultData": {
                    "result": [
                        {
                            "copyrightId": "60054701923",
                            "id": "1121439423",
                            "name": "晴天",
                            "singers": [{"name": "周杰伦"}],
                            "albums": [{"name": "叶惠美"}],
                            "lyricUrl": "https://d.musicapp.migu.cn/demo.lrc",
                        }
                    ]
                }
            }
            with mock.patch.object(client._client, "get", new=mock.AsyncMock(return_value=_FakeResp(mg_payload))):
                mg_cands = await client._search_migu("晴天", limit=5)
            self.assertEqual(len(mg_cands), 1)
            self.assertEqual(mg_cands[0].extra.get("migu_id"), "1121439423")
            self.assertEqual(mg_cands[0].extra.get("lyric_url"), "https://d.musicapp.migu.cn/demo.lrc")
        finally:
            await client.close()

    # =========================================================================
    # 8.2 search_ranked_candidates：翻唱降权、AI 置顶原唱与异常降级单测
    # =========================================================================

    async def test_search_ranked_candidates_ai_judge_cover_demotion_and_fallback(self) -> None:
        # 1) 网易云 originCoverType=2 翻唱自动降权到原唱之后（无需 AI 也生效）
        c_cover = search_plat.SongCandidate(
            platform="netease",
            song_id="200001",
            title="晴天",
            artists="翻唱达人",
            lyric_lines=["故事的小黄花 从出生那年就飘着"],
            extra={"origin_cover_type": 2},
        )
        c_orig = search_plat.SongCandidate(
            platform="netease",
            song_id="186016",
            title="晴天",
            artists="周杰伦",
            lyric_lines=["故事的小黄花 从出生那年就飘着"],
            extra={"origin_cover_type": 1},
        )
        client1 = _FakeSearchClient({"netease": [c_cover, c_orig]})
        p1 = _make_plugin(client1)
        p1.config.search.enable_fast_model_judge = False
        res1 = await p1._search_service.search_ranked_candidates("晴天", platform="netease", limit=3)
        self.assertFalse(res1["ai_judged"])
        self.assertEqual([c.song_id for c in res1["candidates"]], ["186016", "200001"])

        # 2) fast_model AI 判断把最匹配原唱置顶
        c_a = search_plat.SongCandidate(
            platform="qq",
            song_id="mid_a",
            title="晴天",
            artists="某翻唱歌手",
            extra={"numeric_id": "11111"},
        )
        c_b = search_plat.SongCandidate(
            platform="qq",
            song_id="mid_b",
            title="晴天",
            artists="周杰伦",
            extra={"numeric_id": "97773"},
        )
        client2 = _FakeSearchClient({"qq": [c_a, c_b]})
        p2 = _make_plugin(client2, llm_reply='{"order": [2, 1], "reason": "周杰伦为原唱"}')
        res2 = await p2._search_service.search_ranked_candidates("晴天", platform="qq", limit=3)
        self.assertTrue(res2["ai_judged"])
        self.assertEqual(res2["judge_reason"], "周杰伦为原唱")
        self.assertEqual(res2["candidates"][0].artists, "周杰伦")
        self.assertEqual(p2.ctx.llm.calls[-1]["kwargs"].get("task_name"), "fast_model")
        self.assertEqual(p2.ctx.llm.calls[-1]["kwargs"].get("timeout_ms"), 15000)

        # 3) AI 超时异常 -> 无缝降级回规则排序，绝不抛错
        p3 = _make_plugin(_FakeSearchClient({"qq": [c_a, c_b]}))
        p3.ctx.llm = _FakeLLM(exc=TimeoutError("llm timeout"))
        res3 = await p3._search_service.search_ranked_candidates("晴天", platform="qq", limit=3)
        self.assertFalse(res3["ai_judged"])
        self.assertEqual(len(res3["candidates"]), 2)

        # 4) AI 返回非 JSON -> 无缝降级回规则排序，绝不抛错
        p4 = _make_plugin(_FakeSearchClient({"qq": [c_a, c_b]}), llm_reply="抱歉，我现在不太确定 2 号是不是原唱")
        res4 = await p4._search_service.search_ranked_candidates("晴天", platform="qq", limit=3)
        self.assertFalse(res4["ai_judged"])
        self.assertEqual(res4["candidates"][0].song_id, "mid_a")

        # 5) 首位平台不足 limit 条时，自动按 platform_order 补搜后续平台
        c_only_one = search_plat.SongCandidate(
            platform="qq",
            song_id="mid_1",
            title="晴天",
            artists="周杰伦",
            extra={"numeric_id": "97773"},
        )
        c_sup1 = search_plat.SongCandidate(
            platform="kugou",
            song_id="hash_2",
            title="晴天 (Live)",
            artists="周杰伦",
        )
        c_sup2 = search_plat.SongCandidate(
            platform="kugou",
            song_id="hash_3",
            title="晴天",
            artists="其他歌手",
        )
        client5 = _FakeSearchClient({"qq": [c_only_one], "kugou": [c_sup1, c_sup2]})
        p5 = _make_plugin(client5)
        p5.config.search.enable_fast_model_judge = False
        res5 = await p5._search_service.search_ranked_candidates("晴天", limit=3)
        self.assertEqual(len(res5["candidates"]), 3)
        self.assertEqual(res5["used_platforms"], ["qq", "kugou"])
        self.assertEqual(res5["primary_platform"], "qq")
        self.assertIsNone(res5["fallback_from"])

        # 6) 默认首位平台仍在 used_platforms 中，即使 AI 将其他平台置顶也不应误标 fallback_from
        p6 = _make_plugin(
            _FakeSearchClient({"qq": [c_only_one], "kugou": [c_sup1, c_sup2]}),
            llm_reply='{"order": [2, 1, 3], "reason": "偏好酷狗候选"}',
        )
        res6 = await p6._search_service.search_ranked_candidates("晴天", limit=3)
        self.assertEqual(res6["primary_platform"], "kugou")
        self.assertIn("qq", res6["used_platforms"])
        self.assertIsNone(res6["fallback_from"])

    # =========================================================================
    # 8.3 /确认数字 发送音乐卡片、降级文本与边界场景全量单测
    # =========================================================================

    async def test_command_song_confirm_cards_fallback_and_edge_cases(self) -> None:
        # 1) 正则校验
        pat = re.compile(cmd_search_mod.SONG_CONFIRM_PATTERN)
        for good in ("/确认1", "/确认 2", "／确认3", "/确认0", "/确认12", "  /确认 1  "):
            self.assertIsNotNone(pat.match(good), f"应匹配: {good!r}")
        for bad in ("/确认", "/确认abc", "/确认1 晴天", "确认1", "/歌 1"):
            self.assertIsNone(pat.match(bad), f"不应匹配: {bad!r}")

        qq_cand = search_plat.SongCandidate(
            platform="qq",
            song_id="0039MnYb0qxYhV",
            title="晴天",
            artists="周杰伦",
            url="https://y.qq.com/n/ryqq/songDetail/0039MnYb0qxYhV",
            extra={"numeric_id": "97773"},
        )
        ne_cand = search_plat.SongCandidate(
            platform="netease",
            song_id="186016",
            title="夜曲",
            artists="周杰伦",
            url="https://music.163.com/#/song?id=186016",
        )
        kg_cand = search_plat.SongCandidate(
            platform="kugou",
            song_id="abcdef123456",
            title="稻香",
            artists="周杰伦",
            url="https://www.kugou.com/song/#hash=abcdef123456",
        )
        mg_no_url = search_plat.SongCandidate(
            platform="migu",
            song_id="60054701923",
            title="暗号",
            artists="周杰伦",
            url="",
        )
        qq_no_nid = search_plat.SongCandidate(
            platform="qq",
            song_id="001NoNumericId",
            title="花海",
            artists="周杰伦",
            url="https://y.qq.com/n/ryqq/songDetail/001NoNumericId",
            extra={},
        )

        client = _FakeSearchClient({"qq": [qq_cand, ne_cand, kg_cand, mg_no_url, qq_no_nid]})
        p = _make_plugin(client)
        p.config.search.enable_fast_model_judge = False
        p.config.command_search.max_results = 5

        # Case 1: 无记录直接 /确认1 -> 友好提示
        ok_empty, msg_empty, inter_empty = await p.handle_song_confirm(
            stream_id="g-card", user_id="u-1", matched_groups={"index": "1"}
        )
        self.assertTrue(ok_empty)
        self.assertTrue(inter_empty)
        self.assertIn("没有待确认的搜歌列表", msg_empty)

        # 先执行 /歌 填充待确认缓存
        await p.handle_song_command(stream_id="g-card", user_id="u-1", matched_groups={"args": "周杰伦 qq"})

        # Case 2: /确认1 -> QQ 歌曲调用 send.custom("music", {"type": "qq", "id": "97773"}, "g-card")
        ok_qq, msg_qq, inter_qq = await p.handle_song_confirm(
            stream_id="g-card", user_id="u-1", matched_groups={"index": "1"}
        )
        self.assertTrue(ok_qq)
        self.assertTrue(inter_qq)
        self.assertEqual(msg_qq, "已发送音乐卡片：晴天-周杰伦")
        self.assertEqual(p.ctx.send.custom_sent[-1], ("music", {"type": "qq", "id": "97773"}, "g-card"))

        # Case 3: 紧接着 /确认 2 -> 缓存保留，网易云歌曲调用 send.custom("music", {"type": "163", "id": "186016"}, "g-card")
        ok_ne, msg_ne, inter_ne = await p.handle_song_confirm(
            stream_id="g-card", user_id="u-1", text="/确认 2"
        )
        self.assertTrue(ok_ne)
        self.assertTrue(inter_ne)
        self.assertEqual(msg_ne, "已发送音乐卡片：夜曲-周杰伦")
        self.assertEqual(p.ctx.send.custom_sent[-1], ("music", {"type": "163", "id": "186016"}, "g-card"))

        # Case 4: /确认3 -> 酷狗歌曲不调 send.custom，优雅回退 send.text 附链接
        before_custom_cnt = len(p.ctx.send.custom_sent)
        ok_kg, msg_kg, _ = await p.handle_song_confirm(
            stream_id="g-card", user_id="u-1", matched_groups={"index": "3"}
        )
        self.assertTrue(ok_kg)
        self.assertEqual(len(p.ctx.send.custom_sent), before_custom_cnt)
        self.assertIn("稻香-周杰伦", msg_kg)
        self.assertIn("酷狗音乐", msg_kg)
        self.assertIn("暂不支持该平台音乐卡片", msg_kg)
        self.assertIn("🔗 https://www.kugou.com/song/#hash=abcdef123456", msg_kg)

        # Case 5: /确认4 -> 咪咕歌曲无 url 时省略链接行，且不提示“已附上链接”
        ok_mg, msg_mg, _ = await p.handle_song_confirm(
            stream_id="g-card", user_id="u-1", matched_groups={"index": "4"}
        )
        self.assertTrue(ok_mg)
        self.assertEqual(msg_mg, "🎵 暗号-周杰伦（咪咕音乐，当前适配器暂不支持该平台音乐卡片）")
        self.assertNotIn("已附上链接", msg_mg)
        self.assertNotIn("🔗", msg_mg)

        # Case 6: /确认5 -> QQ 缺失 numeric_id 时自动回退文本链接
        ok_no_nid, msg_no_nid, _ = await p.handle_song_confirm(
            stream_id="g-card", user_id="u-1", matched_groups={"index": "5"}
        )
        self.assertTrue(ok_no_nid)
        self.assertEqual(len(p.ctx.send.custom_sent), before_custom_cnt)
        self.assertIn("花海-周杰伦", msg_no_nid)
        self.assertIn("🔗 https://y.qq.com/n/ryqq/songDetail/001NoNumericId", msg_no_nid)

        # Case 7: send.custom 返回 False -> 优雅回退 send.text 附链接
        p.ctx.send.custom_result = False
        ok_false, msg_false, _ = await p.handle_song_confirm(
            stream_id="g-card", user_id="u-1", matched_groups={"index": "1"}
        )
        self.assertTrue(ok_false)
        self.assertIn("晴天-周杰伦", msg_false)
        self.assertIn("🔗 https://y.qq.com/n/ryqq/songDetail/0039MnYb0qxYhV", msg_false)
        p.ctx.send.custom_result = True

        # Case 8: send.custom 抛 NotImplementedError -> 优雅回退 send.text
        p.ctx.send.custom_exc = NotImplementedError("no custom card")
        ok_nie, msg_nie, _ = await p.handle_song_confirm(
            stream_id="g-card", user_id="u-1", matched_groups={"index": "2"}
        )
        self.assertTrue(ok_nie)
        self.assertIn("夜曲-周杰伦", msg_nie)
        self.assertIn("🔗 https://music.163.com/#/song?id=186016", msg_nie)
        p.ctx.send.custom_exc = None

        # Case 9: send.custom 抛未知异常（如超时）-> 不重发，发送状态未知提示，返回 (False, ..., True)
        p.ctx.send.custom_exc = TimeoutError("rpc timeout")
        cnt_before_err = len(p.ctx.send.custom_sent)
        ok_err, msg_err, inter_err = await p.handle_song_confirm(
            stream_id="g-card", user_id="u-1", matched_groups={"index": "1"}
        )
        self.assertFalse(ok_err)
        self.assertTrue(inter_err)
        self.assertEqual(len(p.ctx.send.custom_sent), cnt_before_err + 1)
        self.assertIn("状态未知", msg_err)
        p.ctx.send.custom_exc = None

        # Case 10: 越界序号（/确认0、/确认9）-> 友好提示
        for bad_idx in ("0", "9"):
            ok_bad, msg_bad, inter_bad = await p.handle_song_confirm(
                stream_id="g-card", user_id="u-1", matched_groups={"index": bad_idx}
            )
            self.assertTrue(ok_bad)
            self.assertTrue(inter_bad)
            self.assertIn("序号无效", msg_bad)
            self.assertIn("1 ~ 5", msg_bad)

        # Case 11: 同群不同用户优先读自己的记录，其他群友可回退群最近记录
        p._save_pending_candidates("g-card", "u-other", "单独", [ne_cand])
        ok_u1, msg_u1, _ = await p.handle_song_confirm(
            stream_id="g-card", user_id="u-1", matched_groups={"index": "1"}
        )
        self.assertTrue(ok_u1)
        self.assertEqual(msg_u1, "已发送音乐卡片：晴天-周杰伦")
        ok_u3, msg_u3, _ = await p.handle_song_confirm(
            stream_id="g-card", user_id="u-third", matched_groups={"index": "1"}
        )
        self.assertTrue(ok_u3)
        self.assertEqual(msg_u3, "已发送音乐卡片：夜曲-周杰伦")

        # Case 12: 缓存过期（> 300s）-> 友好提示已过期
        store = p._get_pending_store()
        for rec in store.values():
            rec["ts"] = time.time() - 301.0
        ok_exp, msg_exp, inter_exp = await p.handle_song_confirm(
            stream_id="g-card", user_id="u-1", matched_groups={"index": "1"}
        )
        self.assertTrue(ok_exp)
        self.assertTrue(inter_exp)
        self.assertIn("已过期", msg_exp)

        # Case 13: command_search.enabled=False -> 放行
        p.config.command_search.enabled = False
        self.assertEqual(
            await p.handle_song_confirm(stream_id="g-card", user_id="u-1", matched_groups={"index": "1"}),
            (False, "", False),
        )

    # =========================================================================
    # 9. SDK 组件扫描、Schema、Manifest 与 WebUI 合约校验 + 无循环导入检查
    # =========================================================================

    def test_sdk_components_manifest_schema_and_architecture(self) -> None:
        # 1) 实例化时不访问 self.ctx
        p = plugin_mod.create_plugin()
        self.assertIsNone(p._ctx)
        self.assertTrue(type(p).has_config_model())

        # 2) get_components() 完整注册 3 Tool + 10 API + 2 Command，无重名冲突
        raw_comps = p.get_components()
        names = [c["name"] for c in raw_comps]
        self.assertEqual(len(names), len(set(names)), f"组件重名冲突: {names}")

        by_type: dict[str, set[str]] = {}
        for c in raw_comps:
            by_type.setdefault(c["type"], set()).add(c["name"])

        self.assertEqual(by_type.get("TOOL"), {"search_song_by_lyrics", "listen_music_link", "music_recall"})
        self.assertEqual(by_type.get("COMMAND"), {"song_search", "song_confirm"})
        expected_apis = {
            "music_search_state",
            "music_search_test",
            "music_listen_last_search",
            "music_listen_overview",
            "music_lyrics_book",
            "music_lyric_save",
            "music_lyric_refetch",
            "music_backfill_lyrics",
            "music_lyric_delete",
            "music_listen_submit",
        }
        self.assertEqual(by_type.get("API"), expected_apis)

        # 校验 3 个 Tool 的 SDK 2.x 结构化元数据
        comps = {c["name"]: c for c in raw_comps}
        for tool_name in ("search_song_by_lyrics", "listen_music_link", "music_recall"):
            meta = comps[tool_name]["metadata"]
            desc = str(meta.get("description") or "")
            self.assertTrue(len(desc) >= 20, f"{tool_name} description 过短")
            self.assertNotIn("\n\n", desc)
            self.assertFalse(meta.get("parameters_raw"))

        listen_params = {param["name"]: param for param in comps["listen_music_link"]["metadata"]["parameters"]}
        self.assertTrue(listen_params["link"]["required"])

        search_params = {param["name"]: param for param in comps["search_song_by_lyrics"]["metadata"]["parameters"]}
        self.assertEqual(search_params["search_mode"]["enum_values"], ["auto", "lyric", "keyword"])
        self.assertEqual(search_params["search_mode"]["default"], "auto")

        recall_params = {param["name"]: param for param in comps["music_recall"]["metadata"]["parameters"]}
        self.assertEqual(recall_params["kind"]["enum_values"], ["list", "lyrics", "review", "all"])
        self.assertEqual(recall_params["kind"]["default"], "list")

        # 3) MaiShiquConfig JSON Schema 生成正常
        json_schema = config_mod.MaiShiquConfig.model_json_schema()
        self.assertIn("properties", json_schema)
        self.assertIn("command_search", json_schema["properties"])
        webui_schema = type(p).build_config_schema(
            plugin_id="github.beixiaole.maimai-shiqu",
            plugin_name="麦麦识曲",
            plugin_version="1.4.0",
        )
        self.assertIn("sections", webui_schema)

        # 4) _manifest.json 与 webui.json 校验
        manifest = json.loads((PLUGIN_DIR / "_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["id"], "github.beixiaole.maimai-shiqu")
        self.assertEqual(manifest["version"], "1.4.0")
        self.assertEqual(manifest["author"]["name"], "beixiaole")
        self.assertIn("send.text", manifest["capabilities"])
        self.assertIn("send.custom", manifest["capabilities"])
        self.assertEqual(
            set(manifest["capabilities"]),
            {
                "llm.generate",
                "chat.get_group_streams",
                "message.get_recent",
                "maisaka.context.append",
                "send.text",
                "send.custom",
            },
        )
        self.assertIn("Gemini Neon / Google Antigravity", manifest["description"])
        for url_key in ("repository", "homepage", "documentation", "issues"):
            self.assertTrue(str(manifest["urls"].get(url_key, "")).startswith("https://github.com/beixiaole/maimai-shiqu"))

        webui = json.loads((PLUGIN_DIR / "webui.json").read_text(encoding="utf-8"))
        referenced_apis: set[str] = set()
        for page in webui.get("pages", []):
            for q in (page.get("queries") or {}).values():
                if isinstance(q, dict) and q.get("api"):
                    referenced_apis.add(q["api"])
            for a in (page.get("actions") or {}).values():
                if isinstance(a, dict) and a.get("api"):
                    referenced_apis.add(a["api"])
        self.assertTrue(referenced_apis.issubset(expected_apis), f"webui.json 引用了未注册 API: {referenced_apis - expected_apis}")

        # 5) 严格单向依赖校验：所有下层子模块不得 import .plugin
        submodules = (
            "config.py",
            "storage.py",
            "matcher.py",
            "search_platforms.py",
            "listen_platforms.py",
            "search_service.py",
            "appreciator.py",
            "bili_linkage.py",
            "link_monitor.py",
            "webui_api.py",
            "command_search.py",
        )
        for fname in submodules:
            src = (PLUGIN_DIR / fname).read_text(encoding="utf-8")
            self.assertIsNone(
                re.search(r"^\s*(?:from\s+\.plugin\s+import|from\s+\.\s+import\s+plugin|import\s+plugin\b)", src, re.M),
                f"{fname} 存在反向导入 plugin 的循环依赖风险",
            )

    # =========================================================================
    # 10. 原有核心业务全量回归测试
    # =========================================================================

    async def test_local_book_fast_hit_and_fuzzy_recall(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            now = time.time()
            (td_path / "lyrics_book.jsonl").write_text(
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
            (td_path / "music_reviews.jsonl").write_text(
                json.dumps(
                    {"平台": "bilibili", "id": "BV1test123456", "bvid": "BV1test123456", "歌名": "青花瓷", "评价": "古筝和人声特别清透"},
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

            client = _FakeSearchClient({})
            p = _make_plugin(client, local_first=True, data_dir=td_path)
            res = await p.handle_search_song_by_lyrics(query="天青色等烟雨而我在等着你")
            self.assertTrue(res["found"])
            self.assertEqual(res["platform"], "local_book")
            self.assertIn("古筝", res["local_review"])
            self.assertEqual(client.called, [])

            rec = await p.tool_music_recall(query="天青色等烟雨而我在等着你", days=0, kind="review")
            self.assertIn("青花瓷", rec)
            self.assertIn("古筝", rec)

    async def test_local_book_hint_does_not_falsely_reject_generic_preference(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            (td_path / "lyrics_book.jsonl").write_text(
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
            (td_path / "music_reviews.jsonl").write_text("", encoding="utf-8")

            client = _FakeSearchClient({})
            p = _make_plugin(client, local_first=True, data_dir=td_path)
            res_ok = await p.handle_search_song_by_lyrics(query="故事的小黄花 从出生那年就飘着", hint="要原唱")
            self.assertTrue(res_ok["found"])
            self.assertEqual(res_ok["platform"], "local_book")
            self.assertEqual(client.called, [])

            res_singer = await p.handle_search_song_by_lyrics(query="故事的小黄花 从出生那年就飘着", hint="林俊杰")
            self.assertFalse(res_singer["found"])
            self.assertEqual(client.called, ["qq", "kugou", "netease", "migu"])

            client2 = _FakeSearchClient({})
            p2 = _make_plugin(client2, local_first=True, data_dir=td_path)
            res_cover = await p2.handle_search_song_by_lyrics(query="故事的小黄花 从出生那年就飘着", hint="要翻唱")
            self.assertFalse(res_cover["found"])
            self.assertEqual(client2.called, ["qq", "kugou", "netease", "migu"])

    async def test_sequential_search_tie_judge_and_not_found(self) -> None:
        c1 = search_plat.SongCandidate(platform="netease", song_id="1", title="青花瓷(翻唱)", artists="路人", lyric_lines=["天青色等烟雨 而我在等你"])
        c2 = search_plat.SongCandidate(platform="netease", song_id="2", title="青花瓷", artists="周杰伦", lyric_lines=["天青色等烟雨 而我在等你"])
        client = _FakeSearchClient({"netease": [c1, c2]})
        p = _make_plugin(client, llm_reply='{"choice": 1, "reason": "周杰伦原唱"}', local_first=False)
        res = await p.handle_search_song_by_lyrics(query="天青色等烟雨 而我在等你")
        self.assertTrue(res["found"])
        self.assertEqual(res["artists"], "周杰伦")
        self.assertEqual(len(p.ctx.llm.calls), 1)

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

    async def test_dedupe_upsert_cache_prune_and_standalone_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ly_path = td_path / "lyrics_book.jsonl"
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

            p = _make_plugin(_FakeSearchClient({}), local_first=False, data_dir=td_path)
            self.assertFalse(p.config.bili_linkage.enabled)
            await p.on_load()
            self.assertIsNone(p._bili_linkage._mount_task)
            if p._maintenance_task is not None:
                await p._maintenance_task

            ly_rows = storage_mod._load_lyrics_entries(ly_path)
            self.assertEqual(len(ly_rows), 1)
            self.assertEqual(ly_rows[0]["歌名"], "新标题")

            c_data = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertEqual(list(c_data.keys()), ["BVnew"])
            j_data = json.loads(judge_path.read_text(encoding="utf-8"))
            self.assertEqual(list(j_data.keys()), ["BVnew"])

            replaced = storage_mod._upsert_jsonl_record(
                ly_path, {"平台": "netease", "id": "1001", "歌名": "最新标题", "歌词": "", "ts": now}
            )
            self.assertTrue(replaced)
            ly_rows2 = storage_mod._load_lyrics_entries(ly_path)
            self.assertEqual(len(ly_rows2), 1)
            self.assertEqual(ly_rows2[0]["歌名"], "最新标题")
            self.assertEqual(ly_rows2[0]["歌词"], "新歌词")
            await p.on_unload()

    async def test_explicit_id_cache_hit_skips_fetch_track_completely(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            now = time.time()
            (td_path / "music_reviews.jsonl").write_text(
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
            (td_path / "lyrics_book.jsonl").write_text("", encoding="utf-8")

            p = _make_plugin(_FakeSearchClient({}), local_first=False, data_dir=td_path, listen_enabled=True)

            self.assertFalse(p._listen_trust_env())
            p.config.listen.provider = "openrouter"
            self.assertTrue(p._listen_trust_env())
            p.config.listen.provider = "dashscope"

            rec = await p.tool_music_recall(query="纯档案旧歌", days=0, kind="review")
            self.assertIn("纯档案旧歌", rec)
            self.assertIn("弦乐铺底", rec)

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

                t2, txt2, c2, _bg2 = await p._listen_and_record_track("netease:998877")
                self.assertTrue(c2)
                self.assertEqual(fetch_calls, 1)
                self.assertEqual(listen_calls, 1)
                self.assertEqual(txt2, txt1)
                self.assertEqual(t2["title"], "测试单曲")
                self.assertEqual(t2["lyrics"], "并发补全测试歌词")
            finally:
                listen_plat.enrich_track_lyrics = orig_enrich

    async def test_cross_platform_same_id_isolation_in_save_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ly_path = td_path / "lyrics_book.jsonl"
            rv_path = td_path / "music_reviews.jsonl"
            now = time.time()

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

            p = _make_plugin(_FakeSearchClient({}), local_first=False, data_dir=td_path)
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
            after_ly = storage_mod._load_lyrics_entries(ly_path)
            after_rv = storage_mod._load_lyrics_entries(rv_path)
            qq_ly = next(r for r in after_ly if r["平台"] == "qq")
            qq_rv = next(r for r in after_rv if r["平台"] == "qq")
            ne_rv = next(r for r in after_rv if r["平台"] == "netease")
            self.assertEqual(qq_ly["歌名"], "QQ歌曲")
            self.assertEqual(qq_rv["评价"], "QQ评价")
            self.assertEqual(ne_rv["评价"], "网易新评价")

            res_del = await p.api_lyric_delete(id="12345", platform="netease")
            self.assertTrue(res_del["success"])
            rem_ly = storage_mod._load_lyrics_entries(ly_path)
            rem_rv = storage_mod._load_lyrics_entries(rv_path)
            self.assertEqual(len(rem_ly), 1)
            self.assertEqual(rem_ly[0]["平台"], "qq")
            self.assertEqual(len(rem_rv), 1)
            self.assertEqual(rem_rv[0]["平台"], "qq")

    async def test_browse_listen_exclude_words_and_episode_regex(self) -> None:
        p = _make_plugin(_FakeSearchClient({}), local_first=False)
        p.config.bili_linkage.browse_listen_mode = "strict"
        p.config.bili_linkage.browse_listen_judge = False

        p._bili_linkage._info_cache["BV1huaqi00001"] = ("原创单曲", 28)
        p._bili_linkage._info_cache["BV1qidai00002"] = ("原创单曲", 28)
        p._bili_linkage._info_cache["BV1bangy00003"] = ("原创单曲", 28)
        p._bili_linkage._info_cache["BV1ep12000004"] = ("音乐合集", 28)
        p._bili_linkage._info_cache["BV1ep03000005"] = ("音乐合集", 28)
        p._bili_linkage._info_cache["BV1rank000006"] = ("榜单", 28)

        mk = lambda bvid, title: types.SimpleNamespace(bvid=bvid, title=title, duration=210, description="", topic="")

        self.assertTrue(await p._bili_linkage.is_music(None, mk("BV1huaqi00001", "《花期》原创曲")))
        self.assertTrue(await p._bili_linkage.is_music(None, mk("BV1qidai00002", "《期待》正式MV")))
        self.assertTrue(await p._bili_linkage.is_music(None, mk("BV1bangy00003", "《榜样》翻唱")))
        self.assertFalse(await p._bili_linkage.is_music(None, mk("BV1ep12000004", "华语好歌推荐 第12期")))
        self.assertFalse(await p._bili_linkage.is_music(None, mk("BV1ep03000005", "翻唱精选 第 3 期")))
        self.assertFalse(await p._bili_linkage.is_music(None, mk("BV1rank000006", "2026音乐周榜Top10")))

    async def test_delete_clears_cache_and_cache_preserves_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ly_path = td_path / "lyrics_book.jsonl"
            rv_path = td_path / "music_reviews.jsonl"
            cache_path = td_path / "appreciation_cache.json"
            ly_path.write_text("", encoding="utf-8")
            rv_path.write_text("", encoding="utf-8")

            p = _make_plugin(_FakeSearchClient({}), local_first=False, data_dir=td_path, listen_enabled=True)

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
                await p._listen_and_record_track("netease:556677")
                self.assertEqual(fetch_calls, 1)
                cache_data = json.loads(cache_path.read_text(encoding="utf-8"))
                self.assertIn("netease:556677", cache_data)
                self.assertEqual(cache_data["netease:556677"]["title"], "夜曲")
                self.assertEqual(cache_data["netease:556677"]["artist"], "周杰伦")
                self.assertEqual(cache_data["netease:556677"]["url"], "https://music.163.com/#/song?id=556677")

                cache_data["qq:556677"] = {"ts": time.time(), "text": "QQ其他曲", "title": "他曲", "artist": "歌手X"}
                cache_path.write_text(json.dumps(cache_data, ensure_ascii=False), encoding="utf-8")

                ly_path.write_text("", encoding="utf-8")
                rv_path.write_text("", encoding="utf-8")
                t_cached, txt_cached, from_cache, _bg = await p._listen_and_record_track("netease:556677")
                self.assertTrue(from_cache)
                self.assertEqual(fetch_calls, 1)
                self.assertEqual(t_cached["title"], "夜曲")
                self.assertEqual(t_cached["artist"], "周杰伦")
                self.assertIn("吉他", txt_cached)
                self.assertEqual(len(storage_mod._load_lyrics_entries(rv_path)), 1)

                del_res = await p.api_lyric_delete(id="556677", platform="netease")
                self.assertTrue(del_res["success"])
                cache_after = json.loads(cache_path.read_text(encoding="utf-8"))
                self.assertNotIn("netease:556677", cache_after)
                self.assertIn("qq:556677", cache_after)
            finally:
                listen_plat.enrich_track_lyrics = orig_enrich

    async def test_v140_polish_review_items(self) -> None:
        # 1) appreciator & link_monitor: 网易云曲目在 lyrics_bili_fallback=True 时传入 get_bili_credential()
        with tempfile.TemporaryDirectory() as td:
            p = _make_plugin(_FakeSearchClient({}), data_dir=Path(td), listen_enabled=True)
            fake_cred = object()
            captured_creds: list[Any] = []

            async def _fake_get_cred() -> Any:
                return fake_cred

            async def _fake_listen_and_record(spec: str, *, bili_client: Any = None, wait_lyrics_sec: float = 6.0):
                del spec, wait_lyrics_sec
                captured_creds.append(bili_client)
                return (
                    {"platform": "netease", "id": "186016", "title": "晴天", "artist": "周杰伦", "lyrics": "词", "lyrics_source": "B站CC"},
                    "好听",
                    False,
                    False,
                )

            p._appreciator.get_bili_credential = _fake_get_cred  # type: ignore[method-assign]
            p._appreciator.listen_and_record_track = _fake_listen_and_record  # type: ignore[method-assign]

            p.config.appreciate.lyrics_bili_fallback = True
            await p._appreciator.listen_spec_job("netease:186016", "netease")
            await p._appreciator.listen_music_link("https://music.163.com/#/song?id=186016")
            await p._link_monitor.auto_listen("netease:186016", "g-1", intent=False)
            self.assertEqual(captured_creds, [fake_cred, fake_cred, fake_cred])

            captured_creds.clear()
            p.config.appreciate.lyrics_bili_fallback = False
            await p._appreciator.listen_spec_job("netease:186016", "netease")
            await p._appreciator.listen_music_link("https://music.163.com/#/song?id=186016")
            await p._link_monitor.auto_listen("netease:186016", "g-1", intent=False)
            self.assertEqual(captured_creds, [None, None, None])

        # 2) bili_linkage.unmount() 幂等判重并清空引用
        p2 = _make_plugin(_FakeSearchClient({}))

        class _DummyBiliClient:
            async def understand(self, item: Any, max_chars: int) -> Any:
                return item, max_chars

        orig_fn = _DummyBiliClient.understand
        # 未挂载时调用 unmount 不报错且不影响类属性
        p2._bili_linkage.unmount()
        self.assertIs(_DummyBiliClient.understand, orig_fn)

        # 模拟已挂载 -> unmount 还原并清空引用 -> 再次调用完全幂等
        async def _wrapped(self: Any, item: Any, max_chars: int) -> Any:
            return item, max_chars

        _DummyBiliClient.understand = _wrapped  # type: ignore[method-assign]
        p2._bili_linkage._client_cls = _DummyBiliClient
        p2._bili_linkage._original_understand = orig_fn
        p2._bili_linkage._mounted = True
        p2._bili_linkage.unmount()
        self.assertIs(_DummyBiliClient.understand, orig_fn)
        self.assertFalse(p2._bili_linkage._mounted)
        self.assertIsNone(p2._bili_linkage._client_cls)
        self.assertIsNone(p2._bili_linkage._original_understand)
        p2._bili_linkage.unmount()
        self.assertIs(_DummyBiliClient.understand, orig_fn)

        # 3) plugin._resolve_data_paths() legacy_dirs 包含第三顺位 local_maimai-shiqu 兜底
        with tempfile.TemporaryDirectory() as td:
            target_dir = Path(td) / "data" / "plugins" / "github.beixiaole.maimai-shiqu"
            p3 = _make_plugin(_FakeSearchClient({}), data_dir=None)
            p3._ctx = _FakeCtx(data_dir=target_dir)
            seen_legacy: list[Path] = []

            def _capture_migrate(tdir: Path, *, legacy_dirs: Any = None, logger: Any = None) -> list[str]:
                del tdir, logger
                seen_legacy.extend(legacy_dirs or [])
                return []

            with mock.patch.object(plugin_mod, "migrate_legacy_data", side_effect=_capture_migrate):
                p3._resolve_data_paths()
            self.assertEqual(
                seen_legacy,
                [
                    plugin_mod.PLUGIN_DIR,
                    target_dir.parent / "local.maimai-shiqu",
                    plugin_mod.PLUGIN_DIR.parent / "local_maimai-shiqu",
                ],
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
