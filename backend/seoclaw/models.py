"""
领域模型 —— 项目的「单一真相源」。

这些 Pydantic 模型同时用于：
  1. 爬虫的解析产物
  2. 规则引擎的输入输出
  3. FastAPI 的 API schema
  4. LLM 结构化输出的契约（instructor）
  5. JSON Schema 自动导出给前端生成 TS 类型

因此这里的字段命名要格外谨慎：一旦定错，后面数据库、API、前端全要跟着改。
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field


# --------------------------------------------------------------------------
# 枚举
# --------------------------------------------------------------------------


class Market(str, Enum):
    """搜索引擎生态。规则按此分包。"""

    BASE = "base"  # 通用规则，所有站点都跑
    GOOGLE = "google"
    BAIDU = "baidu"
    CNH_ECO = "cnh_eco"  # 微信/小红书/知乎等中文生态扩展


class Severity(str, Enum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"

    @property
    def rank(self) -> int:
        """数字越小越严重，用于排序与去重。"""
        return _SEVERITY_RANK[self]


_SEVERITY_RANK: dict[Severity, int] = {
    Severity.CRITICAL: 0,
    Severity.HIGH: 1,
    Severity.MEDIUM: 2,
    Severity.LOW: 3,
    Severity.INFO: 4,
}


class Scope(str, Enum):
    """规则的执行作用域。"""

    PAGE = "page"  # 抓完一页就能判
    SITE = "site"  # 需要全站数据才能判（如重复 title、孤岛页）


class LinkKind(str, Enum):
    INTERNAL = "internal"
    EXTERNAL = "external"


# --------------------------------------------------------------------------
# 抓取产物
# --------------------------------------------------------------------------


class ImageRef(BaseModel):
    src: str
    alt: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None


class LinkRef(BaseModel):
    href: str
    anchor: str = ""
    kind: LinkKind = LinkKind.EXTERNAL
    nofollow: bool = False
    # ⚠️ 这里曾有一个 `target_status`（「内链目标最终状态码」），声明了很久
    # 但**全库零写入零读取**：内链的可达性判断后来走的是 `pages_by_url`
    # （目标作为页面被抓回来，状态码在 Page 上）。留着一个永远为 None 的字段
    # 比没有更糟——下一个人会以为「链接级的回访已经做了」。
    # 纯装饰性链接：<a> 自身带 aria-hidden="true" 或 tabindex="-1"，且
    # 内含图片 alt 也为空。对可见用户和读屏软件都不存在，对爬虫更没有
    # 锚文本可言。ocw.mit.edu 首页 114 个「空锚」里有 96 个是这种 logo
    # 图标链接（实测），把它们算进 link.noanchor 会让规则在该站永久
    # 亮红灯，而用户无从下手。
    decorative: bool = False


class Page(BaseModel):
    """一个 URL 的抓取与解析结果。规则引擎的唯一输入。"""

    # --- 身份与抓取元信息 ---
    url: str
    site_id: Optional[int] = None
    final_url: Optional[str] = None  # 跟随重定向后的地址
    status_code: int = 0
    content_type: str = ""
    elapsed_ms: Optional[int] = None
    # 条件请求凭据：增量扫描要靠它们让服务器回 304 而不是重传整份正文。
    # 107 站全量重扫一轮 40 分钟，成本几乎全在 HTTP 上——不存这两个头，
    # 增量扫描只能省下规则执行的时间，省不下抓取本身。
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    # 本次取回时服务器回了 304（内容未变），字段来自上次的缓存。
    # ⚠️ 规则层据此判断「这次没重新检查过」，不能当成「检查过且没问题」。
    not_modified: bool = False
    depth: int = 0  # 距首页的点击深度
    discovered_from: Optional[str] = None
    fetched_at: Optional[datetime] = None

    # --- SEO 元数据 ---
    title: Optional[str] = None
    meta_description: Optional[str] = None
    canonical: Optional[str] = None
    # 页面里**不同**的 canonical 地址个数。1 = 正常；>1 = 多个互相矛盾的
    # 规范声明，搜索引擎通常两个都不信。模板重复输出同一个值不算（已去重）。
    canonical_count: int = 0
    robots_meta: Optional[str] = None
    # ``<meta http-equiv="refresh" content="0;url=...">`` 的目标与延迟（秒）。
    # 老站常见的「伪跳转」：用户会看到闪一下，搜索引擎按跳转处理但
    # 抓取预算与权重传递都不如 301，配错还会把整站跳到错误地址。
    meta_refresh_url: Optional[str] = None
    meta_refresh_delay: Optional[int] = None
    viewport: Optional[str] = None
    lang: Optional[str] = None

    # --- HTTP 层信号（HTML 里看不到，只能从响应头拿） ---
    # ``X-Robots-Tag`` 与 <meta name="robots"> 语义等价，但它**不在 HTML 里**。
    # 只看 HTML 的审计工具会完全漏掉这种爬虫屏蔽：站长在 nginx / CDN /
    # 网关控制台上加一行「X-Robots-Tag: noindex」，页面源码里一个字都看不出，
    # 搜索里却整批消失——这是「站点明明有内容、就是不收录」最经典的原因之一，
    # 也是最难自查的原因之一。字段留 None 表示「没拿到这个头」，
    # 不是「头里写了空值」，规则层不能把 None 当「检查过且没问题」。
    x_robots_tag: Optional[str] = None
    # 重定向链：从**最初请求的 URL** 一直到**最终 URL**，含两端。
    # 没有重定向时为空列表（空列表 = 一跳都没跳，是确定的事实）。
    # 例：["http://a.com/x", "https://a.com/x", "https://www.a.com/x"]
    # 为什么值得单独存：``final_url`` 只告诉你「最后落在哪」，告诉不了
    # 「中间跳了几次」。两跳以上是实打实的抓取预算与权重损耗，
    # 而 follow_redirects=True 会把这条链整个吞掉。
    redirect_chain: list[str] = Field(default_factory=list)
    # 每一跳的状态码，与 redirect_chain[:-1] 一一对应（最后一跳的 200/404 在
    # status_code 里）。**临时跳转（302/303/307）与永久跳转（301/308）必须分开**：
    # 实测 solidot.org 的「回复」链接对未登录访问者 302 到 /login——那是会话网关，
    # 不是「地址换了」。把 302 也当成「内链指向旧地址」，一个新闻站能刷出 23 条
    # 假问题，用户照着改只会把正常功能改坏。
    redirect_status: list[int] = Field(default_factory=list)

    # --- 多语言 / 社交分享 ---
    # 这两组字段当初是为了解开两个规则包的死结才加的：没有它们，
    # hreflang 与 og:* 类规则只能靠猜——要么永不触发，要么乱触发。
    # 数据层不支持的规则，写出来比不写更糟。
    #
    # ⚠️ 本注释曾长期写着「它们是死规则」，但紧跟其后就把字段声明了，
    # 而 extract.py 也确实在采集（见 _extract_i18n）。留着会让人以为
    # hreflang/og 规则不可用——那是 Google 规则包放弃 hreflang 时的
    # **当时**状态，数据层补齐后已过期。判据是实跑 extract_page()，
    # 不是读这段注释。
    # hreflang: [(lang_code, href)]，含 x-default
    hreflang: list[tuple[str, str]] = Field(default_factory=list)
    # Open Graph / Twitter Card，社交分享卡片的来源
    og_title: Optional[str] = None
    og_description: Optional[str] = None
    og_image: Optional[str] = None
    og_type: Optional[str] = None
    og_url: Optional[str] = None
    twitter_card: Optional[str] = None

    # --- 内容结构 ---
    h1: list[str] = Field(default_factory=list)
    headings: list[tuple[int, str]] = Field(default_factory=list)  # [(level, text)]
    text: str = ""  # 正文（trafilatura 抽取）
    word_count: int = 0
    # 全量可见文本字数（只去掉 script/style，导航与页脚都算在内）。
    #
    # 为什么需要它：text 来自 trafilatura，而 trafilatura **会主动剥掉
    # nav/footer/header**。于是「导航重」的页面 word_count 必然被压低——
    # japanpost.jp 首页剥后 74 词、含导航 1433 字符，那不是空页面。
    # 拿 word_count 判「这页是不是空的」是在用一把有偏的尺子量。
    # soft404 规则需要这个反向字段才能区分「真空」与「尺子量错了」。
    full_text_length: int = 0

    # --- 资源与链接 ---
    images: list[ImageRef] = Field(default_factory=list)
    links: list[LinkRef] = Field(default_factory=list)
    jsonld: list[dict[str, Any]] = Field(default_factory=list)
    microdata_types: list[str] = Field(default_factory=list)

    # --- 标记 ---
    is_html: bool = True
    error: Optional[str] = None

    # 供规则使用的派生信息（extract 阶段算好，避免每条规则重算）
    title_length: int = 0
    meta_description_length: int = 0
    has_mixed_content: bool = False
    mixed_content_samples: list[str] = Field(default_factory=list)
    # JS 渲染状态：rendered / disabled / unavailable / failed / not_needed
    # 规则靠它区分「检查过且没问题」与「根本没检查到」——这两者不能混为一谈。
    render_status: Optional[str] = None
    content_is_thin: bool = False
    internal_link_count: int = 0
    # 正文是否靠 JS 客户端渲染（静态 HTML 里看不到真内容）。
    #
    # ⚠️ 没有这个标记，soft404 规则会把「没渲染出来」当成「页面是空的」：
    # agoda.com 一个 733KB 的页面，静态可见文本 0 字，判成
    # likely_true_soft404 + HIGH，用户收到「高危：你这页是空页面」——
    # 去改一个内容饱满的电商首页。规则层光看 word_count=0 分不出来
    # 「这页没内容」和「这页内容我看不见」，必须提取层把事实给它。
    likely_js_rendered: bool = False
    external_link_count: int = 0
    # 规范化内容的摘要，增量扫描的判定基准。
    #
    # ⚠️ 只覆盖**规则会读的语义字段**（标题/描述/正文/链接结构等），
    # 绝不包含 fetched_at、elapsed_ms 这类每次都变的值——否则每次扫描
    # 哈希都不同，60+ 条规则会被无限重跑，增量扫描等于没做。
    content_hash: str = ""


# --------------------------------------------------------------------------
# 问题（规则引擎输出）
# --------------------------------------------------------------------------


class Issue(BaseModel):
    """一条 SEO 问题。

    `evidence` 是产品最核心的信任机制：任何结论都必须能被点开验证。
    """

    code: str
    severity: Severity
    market: Market = Market.BASE
    scope: Scope = Scope.PAGE

    url: Optional[str] = None  # page 级规则必填
    title: str = ""  # 人类可读的中文问题名
    description: str = ""  # 问题解释 + 为什么有害
    fix_hint: str = ""  # 怎么修（可执行的建议）
    fix_example: Optional[str] = None  # 可复制的代码/配置片段
    evidence: dict[str, Any] = Field(default_factory=dict)  # 支撑该结论的原始数据

    def dedup_key(self) -> tuple[str, str | None]:
        """同一 code + 同一 URL 只保留最严重的一条。"""
        return (self.code, self.url)


class SiteReport(BaseModel):
    """全站扫描的最终产物。"""

    site_id: Optional[int] = None
    domain: str
    markets: list[Market] = Field(default_factory=lambda: [Market.BASE])
    started_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    finished_at: Optional[datetime] = None

    pages_crawled: int = 0
    pages_discovered: int = 0
    duration_seconds: Optional[float] = None

    health_score: Optional[float] = None
    score_breakdown: dict[str, Any] = Field(default_factory=dict)
    issues: list[Issue] = Field(default_factory=list)

    @property
    def issues_by_severity(self) -> dict[Severity, list[Issue]]:
        out: dict[Severity, list[Issue]] = {s: [] for s in Severity}
        for issue in self.issues:
            out[issue.severity].append(issue)
        return out
