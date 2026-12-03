"""API 请求/响应模型。

刻意与 ORM 模型分开：ORM 字段随迁移演进，API 契约不能跟着内部重构一起变。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


class SiteCreate(BaseModel):
    domain: str = Field(min_length=3, examples=["example.com"])
    markets: list[str] = Field(default_factory=lambda: ["base"])


class SiteOut(BaseModel):
    id: int
    domain: str
    markets: list[str]
    is_active: bool


class ScanRequest(BaseModel):
    """触发一次扫描。

    ``url`` 省略时用 ``scheme://domain`` 作种子。
    """

    url: Optional[str] = None
    max_pages: int = Field(default=100, ge=1, le=5000)
    max_depth: int = Field(default=6, ge=0, le=20)
    per_domain_rps: float = Field(default=3.0, gt=0, le=50)
    markets: Optional[list[str]] = None
    incremental: bool = False
    checkpoint_dir: Optional[str] = None
    respect_robots: bool = True
    render_js: bool = False


class JobOut(BaseModel):
    id: int
    site_id: int
    status: str
    url_count: int
    pages_crawled: int
    health_score: Optional[float] = None
    error: Optional[str] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None


class IssueOut(BaseModel):
    id: int
    code: str
    severity: str
    scope: str
    url: Optional[str] = None
    title: str
    fingerprint: Optional[str] = None
    status: str
    occurrences: int = 1
    # 「可执行改法」三件套：问题清单/Top 5 要能直接照着改，
    # 不给改法的清单只是报病不开药。
    description: str = ""
    impact: str = ""
    fix_hint: str = ""
    fix_example: Optional[str] = None
    # 仅 top_actions 条目携带：该问题影响的页面数（排「先做」的核心输入）。
    affected_pages: Optional[int] = None


class IssueStatusIn(BaseModel):
    """改一条问题的状态（「这条我改了」）。

    ⚠️ 用 Literal 约束取值而不是裸 str：写错 ``"fixed "``（带空格）或
    ``"done"`` 时，应当在**校验层**就 422，而不是掉进 SQL 才炸成 500。
    状态拼错还静默写进去，比直接报错难查得多。
    """

    status: Literal["open", "acknowledged", "fixed", "ignored", "false_positive"]


class IssueBulkStatusIn(BaseModel):
    """按根因批量改状态（「这一类我都处理了」）。

    ⚠️ ``fingerprint`` 必填且**没有**全选兜底：全站 200 条一起标「已修」
    是个极容易点错的操作，而点错了没法从状态反推回来（没有 undo）。
    要批量就得指明根因。
    """

    fingerprint: str = Field(min_length=1, max_length=64)
    status: Literal["open", "acknowledged", "fixed", "ignored", "false_positive"]


class IssuePage(BaseModel):
    total: int
    items: list[IssueOut]
    has_next: bool


class ScorePoint(BaseModel):
    """一轮扫描的分数快照 —— 趋势线上的一个点。"""

    job_id: int
    score: Optional[float] = None
    pages_crawled: int
    status: str
    finished_at: Optional[datetime] = None


class ScoreTrend(BaseModel):
    """一个站点的分数变化。

    ⚠️ ``points`` 按时间**升序**（旧的在前）：前端直接连线即得趋势图，
    不必再自己反转发���。倒序取的是 DB 里的默认序（id desc），
    每加一次绘制就得多写一次 reverse —— 那是最容易漏的一步。
    """

    site_id: int
    domain: str
    points: list[ScorePoint]


# --------------------------------------------------------------------------
# P2 智能层：关键词 / Brief / AI 总结
#
# ⚠️ 为什么单开一段而不是塞进前面：前面三类是「事实」（爬虫抓到什么就
# 报什么），这三类是「推断」。混在一起会让调用方分不清哪些结论有证据、
# 哪些是模型猜的 —— 而用户对后者理应有完全不同的信任度。
# --------------------------------------------------------------------------


class KeywordOut(BaseModel):
    id: int
    term: str
    market: str = "base"
    intent: Optional[str] = None
    cluster_id: Optional[int] = None
    score: Optional[float] = None
    source: Optional[str] = None


class KeywordPage(BaseModel):
    total: int
    items: list[KeywordOut]
    has_next: bool


class KeywordExpandIn(BaseModel):
    """触发一次关键词扩展 + 聚类。

    ⚠️ ``seeds`` 必填且不能为空：**无种子的共现等于把全站词两两配对，
    噪声远大于信号**（与 cli.py 里的同一道门槛保持一致口径）。
    """

    seeds: list[str] = Field(min_length=1, max_length=50)
    market: str = "base"
    max_candidates: int = Field(default=50, ge=1, le=200)
    min_pages: int = Field(default=2, ge=1, le=50)


class KeywordExpandOut(BaseModel):
    """扩展结果。

    ⚠️ ``status`` 显式三态，不靠「返回空列表」让调用方自己猜：

    - ``ok``    —— 真扩展了
    - ``skipped_no_corpus`` / ``skipped_no_seeds`` —— **诚实地说不出结论**，
      而不是硬凑一个空结果让人以为「没有可扩展的词」
    """

    status: str
    candidates: int = 0
    clusters: int = 0
    reason: Optional[str] = None


class BriefIn(BaseModel):
    keyword: str = Field(min_length=1, max_length=120)
    target_url: str = Field(min_length=1)
    # 白名单而不是裸 str：非法市场以前会在 m.Market(...) 处抛 ValueError，
    # 端点直接 500 —— 参数错误必须是 422，不能是服务不可用。
    market: str = Field(default="google", pattern="^(base|google|baidu|cnh_eco)$")
    intent: Optional[str] = None


class BriefOut(BaseModel):
    id: Optional[int] = None
    keyword: str
    target_url: str
    market: str
    intent: Optional[str] = None
    page_type: str = ""
    title_candidates: list[str] = Field(default_factory=list)
    serp_common: dict[str, Any] = Field(default_factory=dict)
    own_length_baseline: dict[str, Any] = Field(default_factory=dict)
    #: 我方当前排名（来源 rank_history）。available=False 时 reason 说明
    #: 为什么没有 —— 「不知道排第几」不等于「排在最后」。
    own_rank: dict[str, Any] = Field(default_factory=dict)
    opportunities: list[dict[str, Any]] = Field(default_factory=list)
    not_available: list[str] = Field(default_factory=list)
    #: 明确写出哪些输入缺失导致结论受限 —— 缺 SERP 数据时不该让用户
    #: 以为这份 Brief 是基于竞品全貌得出的。
    caveats: list[str] = Field(default_factory=list)


class SummaryOut(BaseModel):
    """报告 AI 总结。

    ⚠️ ``summary=None`` + ``reason`` 必须成对出现。AI 总结是锦上添花，
    规则引擎的报告才是主结果 —— 任何失败都只让这里变成 null，**绝不让
    整份报告消失**（那是把可选功能变成单点故障）。
    """

    summary: Optional[str] = None
    reason: Optional[str] = None
    model: Optional[str] = None


class RankDropRequest(BaseModel):
    """排名跌幅告警的查询条件。

    ⚠️ 三道门槛**显式暴露给调用方**，不藏在代码默认值里：按天盯排名
    的人若每跌 2 名收一条提醒，一周七条然后全部忽略 —— 告警一多就不叫
    告警了。阈值该由「多吵才算吵」决定，那是使用场景的事，不是代码的事。
    """

    window_days: int = Field(default=30, ge=2, le=365)
    min_drop: float = Field(default=5.0, ge=0.0, le=1000.0)
    min_impressions: int = Field(default=10, ge=0, le=1_000_000)
    min_days: int = Field(default=4, ge=2, le=90)
    #: 只返回还没被标记过「已看过」的。默认 False —— 全量返回才是
    #: 「这个位置现在有哪些跌落」的诚实答案；要「有什么新动静」才开。
    only_new: bool = False


class RankAlertAckIn(BaseModel):
    """标记若干条告警为已看过。

    ⚠️ 由**用户动作**驱动，不在查询时自动标记：「我算了但没人看」
    不等于「看过了」，自动标记等于这声告警根本没发过。
    """

    alert_keys: list[str] = Field(min_length=1, max_length=200)


class RankAlertOut(BaseModel):
    """一条排名跌幅告警。

    ⚠️ ``message`` 是人话结论，直接可发给用户。不给这个的话，通知里塞
    一堆数字等于让用户自己解读 —— 而用户看不出「10→20」是好是坏。
    """

    url: str
    from_position: float
    to_position: float
    drop: float
    from_date: str
    to_date: str
    message: str
    evidence: dict[str, Any] = Field(default_factory=dict)
    #: 稳定标识这一场跌落，用于 ack。
    alert_key: str = ""


class QuotaOut(BaseModel):
    used: int
    #: None = 不限量（单机模式）
    limit: Optional[int] = None
    enforced: bool = False


class MeOut(BaseModel):
    owner: str
    auth_enabled: bool
    quota: QuotaOut


class ApiKeyOut(BaseModel):
    id: int
    name: str
    key_prefix: str
    created_at: str
    last_used_at: Optional[str] = None
    revoked: bool = False


class ApiKeyCreated(BaseModel):
    """⚠️ **明文只在这里出现一次**，之后库里只有哈希，丢了只能重发。"""

    key: str
    key_prefix: str
    name: str
    warning: str


class VerificationOut(BaseModel):
    status: str
    token: Optional[str] = None
    dns_instructions: Optional[str] = None
    meta_instructions: Optional[str] = None
    verified_at: Optional[str] = None
    verify_method: Optional[str] = None


class UsageOut(BaseModel):
    """某站点的计量汇总。

    ⚠️ ``by_kind`` 是 ``SUM`` 出来的，不是「读出来累加」—— 追加写的
    意义就是数字随时能被复算，一旦开始读出来累加，两条口径必然分叉，
    而计费数字分叉的下场是对不上账。
    """

    site_id: int
    by_kind: dict[str, int] = Field(default_factory=dict)
    total: int = 0


class ReportSummary(BaseModel):
    domain: str
    pages_crawled: int
    counts: dict[str, int]
    health_score: Optional[float] = None
    # Top 5 优先做：服务端按「严重度 × 影响面」排好（scoring.top_actions），
    # 网页/MCP/报告同一个口径。affected_pages = 该问题影响的页面数。
    top_actions: list[IssueOut] = Field(default_factory=list)
    issues: list[IssueOut]


#: 单次请求的量上限。结构化入口（rows / captures）与原始文本入口
#: （:class:`RankRawIn` / :class:`SerpRawIn`）**共用同一份数**：超过就该客户端
#: 分批送，而不是让一个请求把事务占住。两处各写一个数，早晚有一个先撑不住，
#: 而「同一个 API 两种上限」是最难查的那种不一致。
MAX_RANK_ROWS_PER_REQUEST = 5000
MAX_SERP_CAPTURES_PER_REQUEST = 50
#: 原始文本入口的体积上限（字符）。5000 行 GSC 导出约 500KB，留足余量；
#: 再大就该分批，而不是让一次上传吃掉整个请求体解析。
MAX_RAW_IMPORT_CHARS = 2_000_000
#: 坏行原因的返回条数上限。逐行报号是底线，但 5000 行全坏时把 5000 条原因
#: 塞进响应没有意义；截断必须**说明截了多少**，静默省略等于骗人。
MAX_IMPORT_ERROR_MESSAGES = 200


class RankPointIn(BaseModel):
    """一行日级排名数据（程序化接入：GSC API / BigQuery / 排名跟踪器）。

    ⚠️ 字段校验规则只有一份，在 :func:`seoclaw.rankdata.row_from_fields`——
    CSV 导入与 API 接入共用。schema 这里只管形状，不复制业务校验。
    ``position`` 留空表示「当天没有排名数据」，不是「排最后」。
    """

    date: str = Field(examples=["2026-10-01"])
    url: str
    position: Optional[float] = None
    clicks: int = 0
    impressions: int = 0
    ctr: Optional[float] = None
    keyword: Optional[str] = None


class RankingsIn(BaseModel):
    rows: list[RankPointIn] = Field(
        min_length=1, max_length=MAX_RANK_ROWS_PER_REQUEST
    )


class RankRawIn(BaseModel):
    """把**原始导出文本**交上来，由服务器解析（界面的「选文件 / 粘贴」走这里）。

    ⚠️ 刻意不在前端写 CSV 解析：列别名（``page`` / ``average position`` /
    ``网址``……）、坏行规则、日期格式这些口径在
    :func:`seoclaw.rankdata.parse_rank_csv` 里只有一份，CLI 与 API 已经共用了
    半年。界面再写一套，就是同一份数据两处判——最典型的收场是「CLI 导进去
    没事、网页导进去报一堆行号」，而用户无从知道哪套是对的。
    """

    text: str = Field(min_length=1, max_length=MAX_RAW_IMPORT_CHARS)


class RankingsOut(BaseModel):
    upserted: int
    skipped: int = 0
    errors: list[str] = Field(default_factory=list)


class RankPointOut(BaseModel):
    date: str
    url: str
    position: Optional[float] = None
    clicks: int = 0
    impressions: int = 0
    ctr: Optional[float] = None


class RankingsPage(BaseModel):
    items: list[RankPointOut]
    count: int


class SerpEntryIn(BaseModel):
    """SERP 里的一条结果。校验规则在 ``serpdata.result_from_fields``，
    这里只管形状 —— 两份校验迟早分叉（见该模块文档）。"""

    url: str
    position: int
    title: str = ""
    snippet: Optional[str] = None
    features: list[str] = Field(default_factory=list)


class SerpCaptureIn(BaseModel):
    """一个关键词的一次抓取（一份 Top N 快照）。"""

    keyword: str
    market: Optional[str] = Field(default=None, examples=["google"])
    captured_at: Optional[str] = Field(
        default=None, examples=["2026-10-21T09:00:00Z"],
        description="ISO8601；留空 = 与顶层 captured_at 相同，都没有则记为今天 00:00 UTC",
    )
    entries: list[SerpEntryIn] = Field(min_length=1, max_length=100)


class SerpIngestIn(BaseModel):
    """批量上报 SERP 快照。

    上限按「行数」而不是「组数」来理解：50 组 × 100 条 = 5000 条，
    与 ``/rankings`` 的单次 5000 行一致 —— 超过就该分批送，
    而不是让一个请求把事务占住。
    """

    market: Optional[str] = None
    captured_at: Optional[str] = None
    captures: list[SerpCaptureIn] = Field(
        min_length=1, max_length=MAX_SERP_CAPTURES_PER_REQUEST
    )


class SerpRawIn(BaseModel):
    """原始 SERP 导出（CSV 或 JSON）直接入库 —— 界面的上传入口。

    与 :class:`RankRawIn` 同一个理由：解析只在
    :func:`seoclaw.serpdata.parse_serp_csv` / :func:`parse_serp_json` 里有
    一份。``format`` 留空时由 :func:`seoclaw.serpdata.detect_format` 判，
    CLI 用的是同一个函数。

    ⚠️ 与 CLI 那条一致：**不自动推断站点域名**。SERP 里多数结果是竞品页面，
    按「URL 出现最多的域名」匹配会把数据灌到竞品名下，所以这里必须打在
    已有的 ``site_id`` 上（路径参数），站点不存在就是 404。
    """

    text: str = Field(min_length=1, max_length=MAX_RAW_IMPORT_CHARS)
    format: Optional[Literal["csv", "json"]] = None


class SerpIngestOut(BaseModel):
    keywords_created: int
    keywords_existing: int
    snapshots_inserted: int
    snapshots_updated: int
    #: ⚠️ 这是**兜底时刻**，不是「这批数据的抓取时刻」：带了抓取时间的那几组
    #: 按文件里的时刻落库，没带的才按这里返回的值。界面与文档别把它写成
    #: 「本批抓取时间」——那会把 10-20 的快照说成 10-22。
    captured_at: str
    skipped: int = 0
    errors: list[str] = Field(default_factory=list)
    #: 不是错误但必须让用户知道的事（例如「一组结果里一条标题都没有」——
    #: 位次进了库，可 Brief 的「Top10 标题共性」算不出来）。CLI 是打到
    #: stderr 的 ``ℹ️``，界面与 API 没有 stderr，只能靠这个字段说。
    warnings: list[str] = Field(default_factory=list)


class SerpEntryOut(BaseModel):
    keyword: str
    market: str
    captured_at: Optional[str] = None
    position: int
    url: str
    title: str = ""
    snippet: Optional[str] = None
    features: list[str] = Field(default_factory=list)


class SerpPage(BaseModel):
    items: list[SerpEntryOut]
    count: int
    keyword: Optional[str] = None
    captured_at: Optional[str] = None


#: 托管定时复扫的最小间隔（秒）。为什么是 1 小时：一次扫描本身就要
#: 几分钟到几十分钟，间隔小于扫描耗时只会让队列里永远耥着一条任务；
#: 而且这是对目标站的持续负载，下限属于「爬虫礼仪」不是技术参数。
MIN_SCHEDULE_INTERVAL_S = 3600


class ScheduleUpdate(BaseModel):
    """开启 / 停用托管定时复扫。

    ``interval_s`` 传 null（或不传）= 停用；传整数 = 开启，首个周期
    立即到期（提交即安排第一次复扫）。其余字段是定时扫描的执行参数，
    **提交这一刻定格**成快照，后续改站点设置不影响已托管的复扫。
    """

    interval_s: Optional[int] = Field(
        default=None, ge=MIN_SCHEDULE_INTERVAL_S, le=90 * 86400
    )
    url: Optional[str] = None
    max_pages: int = Field(default=30, ge=1, le=500)
    max_depth: int = Field(default=6, ge=0, le=20)
    markets: Optional[list[str]] = None
    respect_robots: bool = True
    render_js: bool = False


class ScheduleOut(BaseModel):
    enabled: bool
    interval_s: Optional[int] = None
    next_scan_at: Optional[datetime] = None
    params: dict[str, Any] = Field(default_factory=dict)
