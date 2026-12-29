"""麦麦识曲插件强类型配置：多平台识曲 / 指令搜歌 / 可选模型听歌 / 歌词本与 B 站可选联动。"""

from __future__ import annotations

from typing import List, Literal

from maibot_sdk import Field, PluginConfigBase

PLUGIN_VERSION = "1.4.0"


class PluginSection(PluginConfigBase):
    __ui_label__ = "基本设置"
    __ui_order__ = 0

    enabled: bool = Field(
        default=True,
        description="启用麦麦识曲插件（包含多平台识曲、/歌 指令搜歌、歌词本与可选模型听歌鉴赏）",
        json_schema_extra={"label": "启用插件", "hint": "独立运行，不依赖刷B站插件；关闭后不再提供识曲、搜歌与听歌服务。"},
    )
    config_version: str = Field(
        default=PLUGIN_VERSION,
        description="配置格式版本",
        json_schema_extra={"label": "配置格式版本（无需修改）", "disabled": True},
    )


class ListenSection(PluginConfigBase):
    __ui_label__ = "听歌模型（服务商）"
    __ui_order__ = 1

    enabled: bool = Field(
        default=False,
        description="是否启用模型听歌（音频鉴赏）；默认关闭",
        json_schema_extra={
            "label": "启用模型听歌（音频鉴赏）",
            "hint": "默认关闭。开启并填写支持音频输入的模型 API Key 后，才允许下载音频并调用音频大模型听歌鉴赏；关闭时仅提供识曲、指令搜歌与歌词本功能。",
        },
    )
    provider: Literal["dashscope", "token-plan", "siliconflow", "openrouter", "custom"] = Field(
        default="dashscope",
        description="选择服务商，自动套用对应 base_url；custom 用下方自定义地址",
        json_schema_extra={"label": "服务商", "hint": "dashscope=百炼(推荐 omni)；token-plan=千问订阅；siliconflow/openrouter=聚合；custom=自定义。"},
    )
    api_key: str = Field(
        default="",
        description="所选服务商的 API Key",
        json_schema_extra={"label": "API Key", "widget": "password", "placeholder": "sk-..."},
    )
    model: str = Field(
        default="qwen3.5-omni-plus",
        description="音频理解模型 id（需支持 input_audio）",
        json_schema_extra={"label": "模型 ID", "hint": "听曲调/感情需 omni/audio 类，如 qwen3.5-omni-plus、qwen3-omni-flash；ASR 模型不行。"},
    )
    base_url: str = Field(
        default="",
        description="自定义 base_url（留空=用服务商预设；provider=custom 时必填）",
        json_schema_extra={"label": "自定义 Base URL（可选）", "placeholder": "https://.../v1"},
    )
    audio_format: Literal["mp3", "wav"] = Field(
        default="mp3",
        description="上传给音频模型的音频编码格式：mp3 体积小约 75% 上传更快（编码失败自动回退 wav）",
        json_schema_extra={"label": "上传音频格式", "hint": "百炼/千问 omni 均支持 mp3，显著降低内存与超时风险。"},
    )
    proxy_mode: Literal["auto", "direct", "system"] = Field(
        default="auto",
        description="调用听歌模型时的代理策略：auto=国内服务商直连/海外走系统代理，direct=强制直连，system=走系统代理",
        json_schema_extra={"label": "听歌模型代理策略", "hint": "推荐 auto：避免阿里云百炼等国内大音频请求绕境外代理导致超时。"},
    )


class AppreciateSection(PluginConfigBase):
    __ui_label__ = "听感、歌词与缓存维护"
    __ui_order__ = 2

    max_audio_seconds: int = Field(
        default=300,
        ge=15,
        le=600,
        description="每首歌最多听多少秒",
        json_schema_extra={"label": "最长收听秒数", "hint": "控制音频模型成本，建议 180–300 秒。"},
    )
    appreciate_max_chars: int = Field(
        default=700,
        ge=80,
        le=2000,
        description="听后感字数上限",
        json_schema_extra={"label": "听后感字数上限"},
    )
    cache_days: int = Field(
        default=7,
        ge=0,
        le=90,
        description="同一首歌听后感缓存天数（0 表示关闭缓存，超期自动清理）",
        json_schema_extra={"label": "听感缓存天数", "hint": "命中有效缓存时跳过音频下载、转码与模型调用。"},
    )
    save_reviews: bool = Field(
        default=True,
        description="把听过的歌曲按歌名/唱者/调教/评价/歌词落盘保存（同曲自动去重更新）",
        json_schema_extra={"label": "保存听歌档案与歌词本"},
    )
    dedupe_on_load: bool = Field(
        default=True,
        description="启动时自动对歌词本与听歌档案按同曲去重，并清理过期缓存",
        json_schema_extra={"label": "启动自动去重与清缓存"},
    )
    lyrics_loose: bool = Field(
        default=True,
        description="宽松模式：同名但版本佐证不足时收原曲歌词并标注对照",
        json_schema_extra={"label": "歌词宽松模式"},
    )
    lyrics_multiplatform_fallback: bool = Field(
        default=True,
        description="网易云音乐无歌词时，依次通过酷狗音乐、QQ音乐、咪咕音乐补全歌词",
        json_schema_extra={"label": "四平台自动补歌词", "hint": "显著提高版权曲/冷门翻唱的歌词收录率。"},
    )
    lyrics_bili_fallback: bool = Field(
        default=True,
        description="主流音乐平台均无歌词时回退到B站中文CC字幕（独立生效，不依赖歌词宽松模式）",
        json_schema_extra={"label": "B站CC歌词回退", "hint": "开启后，即使关闭歌词宽松模式，主流平台无词时仍可尝试拉取B站中文CC字幕。"},
    )


class SearchSection(PluginConfigBase):
    __ui_label__ = "多平台歌词识曲"
    __ui_order__ = 3

    platform_order: List[str] = Field(
        default_factory=lambda: ["qq", "kugou", "netease", "migu"],
        description="按顺序尝试的音乐平台列表：qq（QQ音乐）、kugou（酷狗音乐）、netease（网易云音乐）、migu（咪咕音乐）",
        json_schema_extra={"label": "平台搜索顺序", "hint": "默认 QQ音乐 → 酷狗 → 网易云 → 咪咕，主流原唱版权更全且减少翻唱截胡。"},
    )
    check_local_book_first: bool = Field(
        default=True,
        description="在线搜歌前先用模糊相似度速查本地歌词本（0延迟，已听过的歌直接附带听感命中）",
        json_schema_extra={"label": "优先速查本地歌词本"},
    )
    local_book_threshold: float = Field(
        default=0.84,
        ge=0.5,
        le=1.0,
        description="本地歌词本直接命中的高相似度阈值（0.50–1.00）",
        json_schema_extra={"label": "本地直出阈值"},
    )
    candidates_per_platform: int = Field(
        default=6,
        ge=1,
        le=15,
        description="每个平台拉取并核验歌词的最大候选数量（1–15）",
        json_schema_extra={"label": "单平台候选上限"},
    )
    high_similarity_threshold: float = Field(
        default=0.72,
        ge=0.3,
        le=1.0,
        description="判定为高相似度命中的阈值（0.30–1.00），低于此阈值自动切换下一平台",
        json_schema_extra={"label": "高相似度阈值"},
    )
    tie_margin: float = Field(
        default=0.06,
        ge=0.0,
        le=0.3,
        description="高分并列容差：与最高分差距在此范围内的多首候选交由快速模型甄别",
        json_schema_extra={"label": "并列容差"},
    )
    max_judge_candidates: int = Field(
        default=5,
        ge=2,
        le=10,
        description="送交快速模型甄别的并列候选上限（2–10）",
        json_schema_extra={"label": "裁决候选上限"},
    )
    judge_task_name: str = Field(
        default="fast_model",
        description="多首候选相似度并列时调用的麦麦模型任务名（默认 fast_model）",
        json_schema_extra={"label": "快速模型任务名"},
    )
    enable_fast_model_judge: bool = Field(
        default=True,
        description="多首歌相似度一样高时是否交由快速模型判断",
        json_schema_extra={"label": "启用快速模型裁决"},
    )
    request_timeout_sec: float = Field(
        default=8.0,
        ge=2.0,
        le=30.0,
        description="单个音乐平台 HTTP 请求超时时间（秒）",
        json_schema_extra={"label": "平台请求超时(秒)"},
    )
    use_system_proxy: bool = Field(
        default=False,
        description="所有音乐/B站平台抓取请求是否走系统代理（听歌 AI 模型代理请见上方听歌模型设置）",
        json_schema_extra={"label": "音乐/B站接口走系统代理", "hint": "默认关闭，直连国内音乐与B站接口更稳更快。"},
    )


class CommandSearchSection(PluginConfigBase):
    __ui_label__ = "指令搜歌（/歌 & /确认）"
    __ui_order__ = 4

    enabled: bool = Field(
        default=True,
        description="启用 /歌 指令搜歌与 /确认数字 音乐卡片发送（搜索保留快速模型判断，回复不走主对话润色）",
        json_schema_extra={
            "label": "启用指令搜歌",
            "hint": "开启后支持 /歌 <歌名/歌词> [平台] 智能搜歌（保留快速模型筛选原唱，不走主对话 Replyer 润色），纯文本返回「歌名-唱者」列表；回复 /确认数字（如 /确认1）可发送 QQ/网易云原生音乐卡片，酷狗/咪咕自动回退链接。",
        },
    )
    max_results: int = Field(
        default=3,
        ge=1,
        le=10,
        description="每次 /歌 指令最多返回的歌曲条数（1–10）",
        json_schema_extra={
            "label": "搜歌返回条数",
            "hint": "每次 /歌 指令最多返回的歌曲条数（默认 3，最高 10）。",
        },
    )
    default_platform: Literal["auto", "qq", "kugou", "netease", "migu"] = Field(
        default="auto",
        description="未指定平台时优先使用的音乐平台；auto 表示使用 [search].platform_order 的首个平台",
        json_schema_extra={
            "label": "默认搜歌平台",
            "hint": "未指定平台时优先使用的音乐平台；auto 表示使用 [search].platform_order 的首个平台。",
        },
    )


class LinkCardSection(PluginConfigBase):
    __ui_label__ = "群链接/卡片听歌"
    __ui_order__ = 5

    tool_enabled: bool = Field(
        default=True,
        description="暴露 listen_music_link 工具供麦麦调用（实际听歌仍需开启 [listen].enabled）",
        json_schema_extra={"label": "启用链接听歌工具"},
    )
    auto_listen: bool = Field(
        default=False,
        description="群里出现歌曲链接/卡片时主动后台实听（需同时开启 [listen].enabled）",
        json_schema_extra={"label": "群内主动听"},
    )
    auto_listen_intent_only: bool = Field(
        default=True,
        description="仅当消息@麦麦/喊名字/带听歌意图词才触发",
        json_schema_extra={"label": "仅意图触发", "hint": "仅开启群内主动听时生效。"},
    )
    auto_listen_names: List[str] = Field(
        default_factory=lambda: ["麦麦"],
        description="视为喊名字的称呼",
        json_schema_extra={"label": "触发称呼", "hint": "仅开启群内主动听时生效。"},
    )
    auto_listen_keywords: List[str] = Field(
        default_factory=lambda: ["听", "听听", "听一下", "评价", "鉴赏", "怎么样", "好听吗", "锐评"],
        description="听歌意图关键词",
        json_schema_extra={"label": "意图关键词", "hint": "仅开启群内主动听时生效。"},
    )
    auto_listen_admin_only: bool = Field(
        default=False,
        description="仅管理员分享才触发",
        json_schema_extra={"label": "仅管理员触发", "hint": "仅开启群内主动听时生效。"},
    )
    auto_listen_admins: List[str] = Field(
        default_factory=list,
        description="管理员QQ号列表",
        json_schema_extra={"label": "管理员QQ", "hint": "仅开启群内主动听时生效。"},
    )
    auto_listen_cooldown_seconds: int = Field(
        default=600,
        ge=0,
        le=86400,
        description="同群两次主动听最小间隔秒（0–86400）",
        json_schema_extra={"label": "同群冷却(秒)", "hint": "仅开启群内主动听时生效。"},
    )
    poll_seconds: int = Field(
        default=60,
        ge=15,
        le=3600,
        description="主动听扫描间隔秒（15–3600）",
        json_schema_extra={"label": "扫描间隔(秒)", "hint": "仅开启群内主动听时生效。"},
    )
    inject_context: bool = Field(
        default=True,
        description="主动听后把听感注入该群上下文",
        json_schema_extra={"label": "听感注入群上下文", "hint": "仅开启群内主动听时生效。"},
    )


class BiliLinkageSection(PluginConfigBase):
    __ui_label__ = "B站刷视频联动（可选）"
    __ui_order__ = 6

    enabled: bool = Field(
        default=False,
        description="手动开启与 bilibili-autopilot（刷B站）插件的听歌联动；关闭时麦麦识曲完全独立运行",
        json_schema_extra={"label": "开启与刷B站联动", "hint": "默认关闭（独立插件模式）。需同时开启 [listen].enabled 才会在刷B站遇到音乐视频时自动实听并注入听后感。"},
    )
    bili_sessdata: str = Field(
        default="",
        description="可选自有 B 站 Cookie SESSDATA（留空则匿名访问；填写后优先使用，无需依赖其他插件）",
        json_schema_extra={
            "label": "自有 B站 SESSDATA（可选）",
            "widget": "password",
            "placeholder": "留空则匿名访问",
            "hint": "填写自有 B 站登录凭据后将优先使用，用于拉取高码率音频或 CC 字幕。",
        },
    )
    bili_jct: str = Field(
        default="",
        description="可选自有 B 站 Cookie bili_jct",
        json_schema_extra={"label": "自有 B站 bili_jct（可选）", "widget": "password", "placeholder": "可选"},
    )
    bili_buvid3: str = Field(
        default="",
        description="可选自有 B 站 Cookie buvid3",
        json_schema_extra={"label": "自有 B站 buvid3（可选）", "widget": "password", "placeholder": "可选"},
    )
    reuse_autopilot_credential: bool = Field(
        default=False,
        description="自有 B 站凭据未填时，是否只读解析 bilibili-autopilot 的 credential.json 构造凭据（默认关闭）",
        json_schema_extra={
            "label": "复用刷B站登录凭据（只读 JSON）",
            "hint": "默认关闭。仅在上方自有 B 站凭据未填写且手动开启时，以纯只读 JSON 方式读取 data/plugins/local.bilibili-autopilot/credential.json，不导入外部插件代码。",
        },
    )
    browse_listen_mode: Literal["strict", "loose", "off"] = Field(
        default="strict",
        description="联动刷B站时的听歌判定模式",
        json_schema_extra={"label": "浏览听歌判定", "hint": "strict=收紧/loose=宽判定/off=仅手动"},
    )
    music_keywords: List[str] = Field(
        default_factory=lambda: [
            "歌", "曲", "MV", "翻唱", "原创", "演奏", "纯音乐", "歌词",
            "单曲", "专辑", "音乐", "唱", "song", "cover", "music", "翻调",
        ],
        description="命中标题/简介/topic 任一即判为歌曲类视频（不区分大小写）",
        json_schema_extra={"label": "歌曲判定关键词"},
    )
    music_tids: List[int] = Field(
        default_factory=lambda: [3, 28, 31, 30, 59, 29, 130, 193],
        description="B站音乐区分区号（3音乐/28原创/31翻唱/30V家/59演奏/29现场/130综合/193MV）",
        json_schema_extra={"label": "音乐分区号(tid)"},
    )
    browse_listen_exclude: List[str] = Field(
        default_factory=lambda: [
            "周榜", "排行榜", "新歌榜", "热歌榜", "月榜", "盘点", "合集", "串烧",
            "教程", "教学", "解说", "reaction", "反应", "测评", "访谈", "幕后",
            "花絮", "直播", "录播", "参考文献", "整活", "恶搞", "鬼畜", "音MAD",
            "特写", "切片", "谈话", "独白", "地震", "遇难", "受伤", "新闻", "资讯", "事故", "灾害",
        ],
        description="标题命中任一排除词（或匹配「第N期」分期节目）即不听",
        json_schema_extra={"label": "排除词", "hint": "已内置正则自动排除「第N期」分期合集，无需填单字「期」或「榜」。"},
    )
    browse_listen_min_seconds: int = Field(
        default=30,
        ge=5,
        le=3600,
        description="浏览听歌时长下限（5–3600 秒）",
        json_schema_extra={"label": "时长下限秒"},
    )
    browse_listen_max_seconds: int = Field(
        default=900,
        ge=30,
        le=7200,
        description="浏览听歌时长上限（30–7200 秒）",
        json_schema_extra={"label": "时长上限秒"},
    )
    browse_listen_judge: bool = Field(
        default=True,
        description="strict 模式下用语义判定决定是否听",
        json_schema_extra={"label": "语义判定"},
    )
    judge_task: str = Field(
        default="fast_model",
        description="语义判定使用的 LLM 任务名",
        json_schema_extra={"label": "判定模型任务"},
    )
    judge_cache_days: int = Field(
        default=7,
        ge=0,
        le=90,
        description="同一视频语义判定结果缓存天数（0–90，超期自动清理）",
        json_schema_extra={"label": "判定缓存天数"},
    )


class MaiShiquConfig(PluginConfigBase):
    """麦麦识曲根配置。"""

    plugin: PluginSection = Field(default_factory=PluginSection)
    listen: ListenSection = Field(default_factory=ListenSection)
    appreciate: AppreciateSection = Field(default_factory=AppreciateSection)
    search: SearchSection = Field(default_factory=SearchSection)
    command_search: CommandSearchSection = Field(default_factory=CommandSearchSection)
    link_card: LinkCardSection = Field(default_factory=LinkCardSection)
    bili_linkage: BiliLinkageSection = Field(default_factory=BiliLinkageSection)
