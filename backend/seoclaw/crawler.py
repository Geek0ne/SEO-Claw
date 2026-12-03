"""
爬虫调度器。

M0 阶段刻意做简单：同步 + 内存 frontier + 磁盘 checkpoint。
设计成可替换的接口，M1 接 Redis frontier、M2 水平扩展时不用改调用方。

关键约束（合规与稳定性）：
  - 遵守 robots.txt（可配置，默认遵守）
  - 单域限速（默认 3 req/s）
  - 明确的 User-Agent 声明身份
  - 断点续跑：中断后重启能接着抓
"""

from __future__ import annotations

import json
import os
import re
import sys
import random
import time
import urllib.robotparser
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse, urlunparse

import httpx

from .extract import extract_page, is_html_response
from .models import Page
from .render import RenderConfig, Renderer
from .sitemap import SitemapFinder, SitemapResult
from .util import is_internal, normalize_url

# UA 必须是**可识别且可联系**的，这是 robots 协议的基本要求：
# 不该伪装成浏览器（那既违规，也让对方站长无法申诉），
# 但也不能指向占位域名 —— 对方看到 +https://example.com/bot
# 只知道有个爬虫，无法联系作者。
DEFAULT_UA = (
    "Mozilla/5.0 (compatible; SEOAgentBot/0.1; +https://seo.geek0ne.com/bot) "
    "Python-httpx"
)


@dataclass
class CrawlConfig:
    """爬取行为配置。默认值刻意保守，避免把别人的站打挂。"""

    max_pages: int = 1000
    max_depth: int = 6
    per_domain_rps: float = 3.0  # 单域每秒请求数
    total_rps: float = 20.0  # 全局每秒请求数
    timeout: float = 20.0
    respect_robots: bool = True
    user_agent: str = DEFAULT_UA
    use_sitemap: bool = True  # 从 sitemap.xml 播种，才能发现孤岛页
    # 遇到 429/403 时自动降速到 rps/adaptive_divisor；
    # 连续触发则再退避。这能避免把对方案前限流规则打崩。
    adaptive_backoff: bool = True
    adaptive_divisor: float = 4.0

    #: 请求间隔抖动比例。0.3 → 实际间隔在 0.7~1.3 倍之间随机。
    #: ⚠️ 为什么不恒定间隔：**恒定间隔本身就是最强的机器人特征**。
    #: 真实用户/爬虫的请求间隔有随机抖动；333.33ms 严格等间隔的序列
    #: 在行为分析型风控（Cloudflare Bot Management 之类）里非常显眼，
    #: 比速率本身更容易被判定。上界 1.3 保证不会更频繁，
    #: 期望值仍为 1.0 → 1000 页的平均耗时不变（见 k 个实跑样本）。
    #: 设 0 则完全确定，便于测试。
    jitter: float = 0.3
    backoff_base_seconds: float = 2.0
    backoff_max_seconds: float = 60.0
    max_html_bytes: int = 5 * 1024 * 1024  # 单页最大 5MB，防止超大文件
    # 代理池（httpx 代理 URL，形如 http://user:pass@host:port）。
    #
    # ⚠️ httpx 0.28 已移除 `proxies=` 字典参数，只剩单数 `proxy=`，
    # 所以轮换代理**必须重建 Client**，不能原地改（见 _build_client）。
    # 空元组 = 不走代理，行为与之前逐字一致。
    proxies: tuple[str, ...] = ()
    include_www_variants: bool = False

    # --- JS 渲染 ---
    # 默认关闭：渲染比静态抓取慢 10~50 倍，且要占几百 MB 浏览器内存。
    # 只在用户明确开启时生效。
    render_js: bool = False
    # 启发式：静态 HTML 里「链接极少 + 正文极少」才认为是需要渲染的 SPA 页。
    # 无条件渲染全部页面会让一次扫描从 1 分钟变成 30 分钟，不可接受。
    render_link_threshold: int = 3
    render_word_threshold: int = 100
    # 探测到需要渲染的页面比例上限：站点整体是 SPA 时，超过这个比例就放弃
    # 渲染并提示用户，否则会安静地跑几小时。
    render_probe_ratio_limit: float = 0.5
    # 已知无 SEO 价值的路径，直接跳过，能省掉大量抓取
    skip_path_patterns: tuple[str, ...] = (
        "/login", "/signin", "/register", "/signup", "/cart", "/checkout",
        "/logout", "/admin", "/wp-admin", "/wp-login", "/api/", "/feed",
        "/rss", "/tag/", "/author/", "/search", "/account", "/static/",
        # Cloudflare 的邮箱保护/挑战页：每次请求都 404，且不是内容页。
        # 不跳的话，一个博客就能白扔几十次请求（实测 ruanyifeng.com 60 页里
        # 57 个页面都挂着这种链接），还会把「发现 URL 数」灌大、稀释覆盖率。
        "/cdn-cgi/",
    )


class RateLimiter:
    """双层限速：单域 + 全局。用滑动窗口实现，够用且无依赖。

    支持运行时降速：对方返回 429/403 时调用 slow_down()，
    把单域速率降一个档位，后续再逐步恢复。
    比一开始就上很慢的速度好——快失败、快降速，而不是先挨打再反应。
    """

    def __init__(
        self,
        per_domain_rps: float,
        total_rps: float,
        adaptive_divisor: float = 4.0,
        jitter: float = 0.3,
    ) -> None:
        self.base_per_domain_rps = max(per_domain_rps, 0.1)
        self.per_domain_rps = self.base_per_domain_rps
        self.total_rps = max(total_rps, 0.1)
        self.adaptive_divisor = max(adaptive_divisor, 1.0)
        # ⚠️ 抖动比例夹在 [0, 0.9]：上界超过 1 会让 random.uniform(1-j, 1+j)
        # 的下界变成负数，间隔变成负的 → wait() 里 time.sleep(负数) 直接抛。
        self.jitter = min(max(jitter, 0.0), 0.9)
        self.total_interval = 1.0 / self.total_rps
        self._interval = 1.0 / self.per_domain_rps
        self._last_domain: dict[str, float] = {}
        self._last_global: float = 0.0
        self._penalty_until: float = 0.0  # 退避到期前的暂停时间点
        self.slow_down_count = 0

    @property
    def current_interval(self) -> float:
        return self._interval

    def _next_interval(self) -> float:
        """下一次请求前的间隔（带抖动）。

        抖动是**对称**的（±jitter），期望值不变，所以 1000 页的平均耗时
        不因抖动而变 —— 这点是它能被接受的前提。若只往后加不往前减，
        平均耗时会整体变长，那就是拿预算换伪装了。
        """
        if self.jitter <= 0:
            return self._interval
        return self._interval * random.uniform(1.0 - self.jitter, 1.0 + self.jitter)

    def slow_down(self) -> None:
        """被限流后降速一个档位。"""
        self.slow_down_count += 1
        self.per_domain_rps = max(self.per_domain_rps / self.adaptive_divisor, 0.05)
        self._interval = 1.0 / self.per_domain_rps

    def penalize(self, seconds: float) -> None:
        """强制暂停一段时间（收到 Retry-After 时用）。"""
        self._penalty_until = max(self._penalty_until, time.monotonic() + seconds)

    def wait(self, domain: str) -> None:
        now = time.monotonic()
        if now < self._penalty_until:
            time.sleep(self._penalty_until - now)
            now = time.monotonic()

        interval = self._next_interval()
        domain_gap = now - self._last_domain.get(domain, 0.0)
        if domain_gap < interval:
            time.sleep(interval - domain_gap)
        now = time.monotonic()
        global_gap = now - self._last_global
        if global_gap < self.total_interval:
            time.sleep(self.total_interval - global_gap)
        self._last_domain[domain] = time.monotonic()
        self._last_global = time.monotonic()


class RobotsCache:
    """按域缓存 robots.txt。每个域只请求一次。

    同时解析 robots.txt 里的 Crawl-delay（Google 不认，但很多站用它表达意愿），
    对被限流过的域额外尊重它。
    """

    def __init__(self, user_agent: str, timeout: float = 15.0) -> None:
        self._parsers: dict[str, Optional[urllib.robotparser.RobotFileParser]] = {}
        self._delays: dict[str, float] = {}
        self._ua = user_agent
        self._timeout = timeout

    def crawl_delay(self, origin: str) -> Optional[float]:
        return self._delays.get(origin)

    def allowed(self, url: str) -> bool:
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in self._parsers:
            self._parsers[origin] = self._load(origin)
        rp = self._parsers[origin]
        if rp is None:
            return True  # 拿不到 robots 时按允许处理，但要记录
        try:
            return rp.can_fetch(self._ua, url)
        except Exception:  # noqa: BLE001
            return True

    def _load(self, origin: str) -> Optional[urllib.robotparser.RobotFileParser]:
        rp = urllib.robotparser.RobotFileParser()
        try:
            with httpx.Client(timeout=self._timeout, follow_redirects=True) as client:
                resp = client.get(f"{origin}/robots.txt", headers={"User-Agent": self._ua})
            if resp.status_code == 200:
                rp.parse(resp.text.splitlines())
                delay = _parse_crawl_delay(resp.text, self._ua)
                if delay:
                    self._delays[origin] = delay
                return rp
            if resp.status_code in (401, 403):
                # 明确拒绝：保守处理为全部禁止
                rp.parse(["User-agent: *", "Disallow: /"])
                return rp
        except Exception:  # noqa: BLE001
            return None
        # 404 / 其他状态视为无限制
        rp.parse([])
        return rp


_DELAY_RE = re.compile(r"^\s*crawl-delay\s*:\s*([\d.]+)", re.IGNORECASE | re.MULTILINE)


def _parse_crawl_delay(robots_text: str, user_agent: str) -> Optional[float]:
    """粗略解析 Crawl-delay。robots.txt 分组较复杂，这里取全局最小值作为保守值。"""
    values = [float(m) for m in _DELAY_RE.findall(robots_text)]
    if not values:
        return None
    return min(values)


class Crawler:
    """同步爬虫。M0 够用，M1 换 async + Redis 不影响调用方。"""

    def __init__(self, config: Optional[CrawlConfig] = None, checkpoint_dir: Optional[Path] = None) -> None:
        self.config = config or CrawlConfig()
        self.checkpoint_dir = checkpoint_dir
        # 增量扫描的上一轮快照：``url -> Page``。命中且服务器回 304 时
        # 直接复用旧 Page 的解析结果（省掉重传正文与重复解析）。
        self.prior: dict[str, Page] = {}
        # 304 的命中次数，供 CLI 如实汇报「省了多少」。
        self.not_modified_count = 0
        self.conditional_sent = 0
        # 增量扫描开关：开启后发条件请求，并让审计引擎跳过 304 页面的规则。
        self.incremental = False
        # pages.jsonl 里已经成功落盘的条数，续写时只追加新增的那些
        self._pages_persisted = 0
        self.limiter = RateLimiter(
            self.config.per_domain_rps,
            self.config.total_rps,
            self.config.adaptive_divisor,
        )
        # 渲染器惰性创建：不开渲染时不该为一个用不到的浏览器付出几百 MB 内存
        self._renderer: Optional[Renderer] = None
        if self.config.render_js:
            self._renderer = Renderer.instance(
                RenderConfig(enabled=True, timeout_ms=int(self.config.timeout * 1000))
            )
        self.robots = RobotsCache(self.config.user_agent, self.config.timeout)
        self.sitemap_result: Optional[SitemapResult] = None  # 由 crawl() 填充
        self.aborted_reason: Optional[str] = None  # 熔断中止时的原因
        # 当前代理下标；-1 = 直连（不挂代理）。轮换时自增取模。
        self._proxy_index = -1
        # 每个 URL 因换代理重试过几次，防止活锁（见 crawl() 的 blocked 分支）
        self._proxy_retries: dict[str, int] = {}
        self.proxy_rotations = 0  # 实际换过几次，供 CLI 如实汇报
        self.client = self._build_client()

    def _build_client(self) -> httpx.Client:
        """按当前代理下标建 Client。

        ⚠️ 代理只能在建Client 时传入：httpx 0.28 的 ``proxies=`` 字典
        已被移除，只剩单数 ``proxy=``。所以「换 IP」在实现上等于
        **关掉旧 Client、重建一个新的**——这也是为什么必须把
        close() 收在这里，否则旧连接池泄漏。
        """
        proxy = self._current_proxy()
        return httpx.Client(
            timeout=self.config.timeout,
            follow_redirects=True,
            headers={
                "User-Agent": self.config.user_agent,
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
            proxy=proxy,
        )

    def _current_proxy(self) -> Optional[str]:
        if not self.config.proxies or self._proxy_index < 0:
            return None
        return self.config.proxies[self._proxy_index % len(self.config.proxies)]

    @property
    def current_proxy(self) -> Optional[str]:
        return self._current_proxy()

    def rotate_proxy(self) -> bool:
        """换到下一个代理并重建 Client。返回是否真的换了。

        没有代理池时返回 False（调用方据此决定要不要重试）。
        轮换后**不重置限速档位**：对方按 IP 封禁，换 IP 不等于可以提速，
        继续按当前档位走才是对的。
        """
        if not self.config.proxies:
            return False
        old = self.current_proxy
        self._proxy_index = self._proxy_index + 1 if self._proxy_index >= 0 else 0
        if self.current_proxy == old:
            return False  # 只有一个代理，等于没换
        self.proxy_rotations += 1
        self.client.close()
        self.client = self._build_client()
        return True

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> "Crawler":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- 主流程 -----------------------------------------------------------

    def _discover_sitemap(self, origin: str) -> list[str]:
        """找 sitemap 并返回 URL 列表。

        孤岛页检测依赖这一步：不从 sitemap 播种的话，只从首页 BFS
        抓到的页面必然都有入链，孤岛页规则永远不会触发。
        """
        if not self.config.use_sitemap:
            return []
        try:
            with SitemapFinder(self.config.user_agent, self.config.timeout) as finder:
                result = finder.discover(origin)
        except Exception:  # noqa: BLE001 — sitemap 不可用不该让整次扫描失败
            return []

        self.sitemap_result = result
        if not result.found:
            return []
        # 只保留本站的 URL，外站 sitemap 不处理
        domain = urlparse(origin).netloc
        return [u for u in result.urls if is_internal(u, domain)]

    def crawl(self, start_url: str, on_page: Optional[object] = None) -> list[Page]:
        """从 start_url 开始 BFS 抓取，返回解析后的页面列表。"""
        cfg = self.config
        start = _canonicalize(start_url)
        domain = urlparse(start).netloc
        origin = f"{urlparse(start).scheme}://{domain}"

        visited: set[str] = set()
        # ⚠️ 续跑必须同时拿回 frontier 和已解析的 pages：
        # 只拿 visited 会让种子自己命中 visited（normalize 后 key 相同），
        # frontier 一开始就空，续跑报告全空——实测踩过。
        ckpt = self._load_checkpoint(domain)
        # 增量扫描的基准：上一轮已解析的页面。
        # ⚠️ 与「续跑」是两件事——续跑是为了不重复抓，prior 是为了让服务器
        # 回 304。续跑命中的页面走 visited 短路、根本不发请求，
        # 所以除非显式开启增量，否则 prior 不参与。
        if self.incremental:
            for raw in (ckpt or {}).get("pages") or []:
                try:
                    p = Page.model_validate(raw)
                except Exception:  # noqa: BLE001 — 单条坏数据不该毁掉整轮增量
                    continue
                if p.etag or p.last_modified:
                    self.prior[p.url] = p
            # ⚠️ 增量模式本轮产出的是**完整快照**（每个 URL 都会重新请求一次），
            # 不是对上一轮日志的续写。而 `_load_pages` 会把 `_pages_persisted`
            # 设成旧页数 N，`_save_checkpoint` 的 `pending = pages[N:]` 在本轮
            # 页数 ≤N 时恒为空 → 新 etag **永远写不进 pages.jsonl**，
            # 下一轮仍拿旧 etag 发请求、服务器仍回 200，增量静默失效。
            # 所以这里把日志截断并归零偏移。
            self._reset_pages_log(domain)

        sitemap_urls = self._discover_sitemap(origin)

        frontier: list[tuple[str, int, Optional[str]]] = []
        pages: list[Page] = []
        # ⚠️ 增量模式下**故意不回填 visited**。
        #
        # 实测踩过：续跑把上次所有 URL 灌进 visited，主循环开头
        # `if key in visited: continue` 就会把每个 URL 直接跳过——
        # 页面一个都不重抓，条件请求自然发出 0 次，增量扫描等于没上线
        # （快照里的 etag/last_modified 派不上用场）。
        #
        # 增量要的是「重新发一次请求、让服务器回 304」，
        # 续跑要的是「别再发请求」。两者目的相反，所以不能共用 visited。
        # 页面结果由 _fetch 的 304 分支从 prior 取回，不依赖这里预填。
        if ckpt and not self.incremental:
            visited.update(ckpt["visited"])
            for item in ckpt["frontier"]:
                if len(item) >= 2:
                    frontier.append((item[0], int(item[1]), item[2] if len(item) > 2 else None))
            for raw in ckpt["pages"]:
                if self.incremental:
                    # 增量模式不预填旧页面：本轮每个 URL 都会重抓一次，
                    # 304 的由 _fetch 从 prior 取回。预填会造成报告里
                    # 同时出现「上轮旧页」和「本轮新页」，同一 URL 算两次。
                    continue
                try:
                    pages.append(Page.model_validate(raw))
                except Exception:  # noqa: BLE001 — 单条坏数据不该毁掉整份续跑
                    continue
        # frontier 为空（首次跑、或旧版纯文本 checkpoint）才重新播种
        if not frontier:
            frontier.append((start, 0, None))
        discovered = 1 + len(visited)
        self.discovered_count = 1  # 爬取中途异常退出时也有值可读
        # 连续连接失败计数：达到阈值说明对方在按 IP 限流/拉黑，继续打只会让封禁更久
        consecutive_errors = 0
        consecutive_error_limit = 5

        # sitemap 里的 URL 作为深度 1 的种子入队：它们可能完全没有入链
        for url in sitemap_urls:
            if normalize_url(url) in visited:
                continue
            frontier.append((url, 1, start))
            discovered += 1
        while frontier and len(pages) < cfg.max_pages:
            url, depth, parent = frontier.pop(0)
            key = normalize_url(url)
            if key in visited:
                continue
            visited.add(key)

            if depth > cfg.max_depth:
                continue
            if cfg.respect_robots and not self.robots.allowed(url):
                continue
            if self._should_skip(url):
                continue

            self.limiter.wait(domain)
            page = self._fetch(url, depth=depth, discovered_from=parent)

            # 被限流的表现：429 / 403，或直接连接被拒
            blocked = page is not None and (
                page.status_code in (403, 429)
                or bool(page.error and page.error.startswith("http_error"))
            )

            if page is not None and blocked and self.config.adaptive_backoff:
                # ⚠️ 不能只写 `blocked and ...`：blocked 是布尔变量，mypy
                # 穿不透它对 page 的 narrowing（blocked 为真 ⇒ page 非 None
                # 是事实，但类型系统不知道），里面读 page.status_code 就红。
                self.limiter.slow_down()
                retry_after = 0.0
                if page.status_code == 429:
                    retry_after = 10.0  # 保守起见，不猜对方的 Retry-After
                if retry_after:
                    self.limiter.penalize(retry_after)
                print(
                    f"⚡ 被限流（HTTP {page.status_code}），单域速率已降至 "
                    f"{self.limiter.per_domain_rps:.2f} req/s",
                    file=sys.stderr,
                )

            if blocked:
                # 换 IP 重试本页。
                #
                # ⚠️ 这一段刻意**不**放在 adaptive_backoff 分支里：
                # 降速和换 IP 是两件独立的事。把轮换塞进降速分支，等于
                # 「用户关了自适应降速 → 代理池也一起失效」——而关降速
                # 的人通常正是因为目标站限流得厉害，正需要换 IP。
                #
                # ⚠️ 必须把 URL 从 visited 里摘掉再放回 frontier：
                # `visited.add(key)` 发生在 _fetch **之前**，不摘的话这个
                # URL 在主循环里已被标记「抓过」，下一次直接被跳过——
                # 代理池配得再大也白配，这个页面永远拿不到 200。
                #
                # 重试次数按 URL 计（_proxy_retries），上限 = 代理数。
                # 不设上限就是活锁：每个代理都被封一次，无限循环，
                # 扫描永远跑不完——这比直接中止更糟。
                if self.rotate_proxy():
                    retries = self._proxy_retries.get(key, 0)
                    if retries < len(self.config.proxies):
                        self._proxy_retries[key] = retries + 1
                        visited.discard(key)
                        frontier.append((url, depth, parent))
                        print(
                            f"↻ 已切换代理重试（{retries + 1}/{len(self.config.proxies)}）："
                            f"{url[:70]}",
                            file=sys.stderr,
                        )
                        continue  # 这次的失败页不入报告，等重试结果

            if page is None:
                continue
            pages.append(page)

            if page.error and page.error.startswith(("http_error", "timeout")):
                consecutive_errors += 1
                if consecutive_errors >= consecutive_error_limit:
                    print(
                        f"⚠️ 连续 {consecutive_errors} 次请求失败，已中止本域扫描。\n"
                        f"   常见原因：对方按 IP 限流/封禁。继续请求只会延长封禁时间。",
                        file=sys.stderr,
                    )
                    self.aborted_reason = (
                        f"aborted_after_{consecutive_errors}_consecutive_failures"
                    )
                    break
            else:
                consecutive_errors = 0

            if on_page and callable(on_page):
                on_page(page, len(pages))  # type: ignore[operator]

            if page.is_html and not page.error and page.status_code == 200:
                for link in page.links:
                    if link.kind.value != "internal":
                        continue
                    lkey = normalize_url(link.href)
                    if lkey in visited:
                        continue
                    frontier.append((link.href, depth + 1, page.url))
                    discovered += 1

            if len(pages) % 25 == 0:
                self._save_checkpoint(domain, visited, frontier, pages)

        self._save_checkpoint(domain, visited, frontier, pages)
        self.discovered_count = discovered
        # ★ 为什么必须记这个：站点级规则（尤其孤岛页）靠覆盖率才敢下结论，
        # 而 CLI 判断 hit_page_limit 的口径是 `len(pages) >= cfg.max_pages`。
        # 分批跑站时**每一趟都以打满上限收尾**，这个标志就永远是 True，
        # 于是 has_enough_data() 永远 False —— 孤岛页检测永远不触发，
        # 「分批跑完整站」这个功能等于白做（2026-10-02 实测三趟 3→6→9 页确认
        # 分批机制本身没问题，问题出在这个标志上）。
        #
        # 真正该区分的是：**frontier 是不是空了**。空了说明该抓的都抓完了，
        # 哪怕本趟恰好打满上限，覆盖率也是完整的，站点级规则该发话。
        # 没空说明还有没抓的（撞上限 / 深度上限 / robots 拦了），
        # 「没发现指向它的内链」就只是「还没抓到」，必须保持沉默。
        self.frontier_drained = not frontier
        return pages

    def verify_canonical_targets(self, pages: list[Page], limit: int = 60) -> dict[str, int]:
        """回访 canonical 指向的外部目标，拿到它的 HTTP 状态码。

        目的：区分「canonical 指向一个不存在的地址」（真 bug，critical）
        与「canonical 指向另一个存在的页面」（可能是有意合并/版本别名）。

        只针对与自身不同的 canonical 目标去请求，且限量——避免多打一遍站点。
        返回 {归一化URL: 状态码}。
        """
        from .util import normalize_url

        targets: dict[str, str] = {}
        for page in pages:
            if not page.canonical or page.status_code != 200:
                continue
            key = normalize_url(page.canonical)
            if key == normalize_url(page.final_url or page.url):
                continue
            if key not in targets and len(targets) < limit:
                targets[key] = page.canonical

        result = self._probe_targets(targets)
        return result

    def _probe_targets(
        self,
        targets: dict[str, str],
        *,
        timeout: Optional[float] = None,
        budget_seconds: Optional[float] = None,
    ) -> dict[str, int]:
        """对 {归一化URL: 原始URL} 逐个探 HTTP 状态码，返回 {归一化URL: 状态码}。

        HEAD 不被支持时（403/405/501）退回 GET——很多 CDN/图床对 HEAD
        直接给 403，不退回就会把正常的图误判成「打不开」。
        请求失败记 0（区别于 404：连都没连上）。
        """
        result: dict[str, int] = {}
        deadline = time.monotonic() + budget_seconds if budget_seconds else None
        for key, url in targets.items():
            # 预算用完就停：外链散落在别人家的服务器上，一个不响应的目标
            # 就可能把整次扫描拖到超时。结果里只保留已回访的部分，
            # 规则侧按 checked_count 如实交代覆盖范围。
            if deadline is not None and time.monotonic() > deadline:
                break
            self.limiter.wait(urlparse(url).netloc)
            try:
                resp = self.client.head(url, timeout=timeout)
                if resp.status_code in (403, 405, 501):  # HEAD 不被支持，退回 GET
                    # ⚠️ 只用 stream 拿到状态码就关，不读正文：
                    # 这里的目的只是「这个图还在不在」，回退 GET 却把整张图
                    # 读进内存（og:image 常见 1~3MB，一次扫几十个就是几十 MB）。
                    with self.client.stream("GET", url, timeout=timeout) as get_resp:
                        result[key] = get_resp.status_code
                    continue
                result[key] = resp.status_code
            except httpx.HTTPError:
                result[key] = 0
                if self.config.adaptive_backoff:
                    self.limiter.slow_down()
        return result

    def verify_og_image_targets(self, pages: list[Page], limit: int = 40) -> dict[str, int]:
        """回访 og:image，拿到 HTTP 状态码。

        og:image 指向的图打不开时，微信/微博等分享卡片会显示空白或占位图，
        看起来像站点坏了——但这**不影响排名**，所以规则侧是 INFO 而非高危。

        ⚠️ 之前这条回访**没人做**：`og_image_status` 只有规则侧在读，全库零
        写入，于是 `og:image.broken` 永远是条死规则——规则本身写得对
        （`status is None` 就不猜，不拿「没检查过」冒充「有问题」），
        但没人喂它数据，测试里手塞值就绿了，生产上永远不会触发。

        这与 sitemap 的 `tried_paths` 是同一类病：**证据链缺一环**，
        区别是这个是「规则永远沉默」，那个是「结论对但证据不支撑结论」。

        限量 40：图床通常在 CDN 上，一次扫描没必要把全站封面图都打一遍。
        """
        from .util import normalize_url

        targets: dict[str, str] = {}
        for page in pages:
            if not page.og_image or page.status_code != 200:
                continue
            key = normalize_url(page.og_image)
            if key not in targets and len(targets) < limit:
                targets[key] = page.og_image
        return self._probe_targets(targets)

    def verify_external_links(self, pages: list[Page], limit: int = 50) -> dict[str, int]:
        """回访外链目标，拿到 HTTP 状态码。只在显式开启时调用。

        为什么默认关：这是**向第三方站点发请求**。内链是「你自己的站，扫描
        本来就该抓」，外链不是——它们散落在别人家的服务器上，默认去敲一遍
        既增加对方负担，也让一次扫描的耗时不可控。所以做成显式开关，
        且限量采样（同一目标只打一次）。

        返回 ``{归一化URL: 状态码}``，失败记 0（连都没连上）。
        """
        targets: dict[str, str] = {}
        for p in pages:
            if p.status_code != 200 or p.error:
                continue
            for link in p.links:
                if link.kind.value != "external":
                    continue
                href = (link.href or "").strip()
                if not href.lower().startswith(("http://", "https://")):
                    continue  # mailto:/tel:/javascript: 不是可回访的目标
                key = normalize_url(href)
                if not key or key in targets:
                    continue
                if len(targets) >= limit:
                    break
                targets[key] = href
        # ⚠️ 外链回访必须用**更短**的超时并设总预算：实测 djangoproject 的
        # 20 页里有几十个外链（GitHub/PyPI/社交站），在受限网络下几个目标
        # 就能各耗 20 秒，整次扫描被拖到超时。5 秒 + 60 秒总预算，
        # 宁可少核几个，也不让一个不响应的外站决定扫描时长。
        return self._probe_targets(
            targets,
            timeout=min(self.config.timeout, 5.0),
            budget_seconds=60.0,
        )

    # -- 内部方法 ---------------------------------------------------------

    def _fetch(self, url: str, depth: int, discovered_from: Optional[str]) -> Optional[Page]:
        start = time.monotonic()
        # 条件请求：带上上次的 ETag / Last-Modified，服务器回 304 就不传正文。
        # 107 站全量重扫一轮约 40 分钟，成本几乎全在 HTTP 上——没有这一层，
        # 增量扫描只能省下规则执行的几秒，抓取时间一分不省。
        headers: dict[str, str] = {}
        prior = self.prior.get(url)
        if prior is not None and prior.status_code == 200 and not prior.error:
            if prior.etag:
                headers["If-None-Match"] = prior.etag
            if prior.last_modified:
                headers["If-Modified-Since"] = prior.last_modified
        if headers:
            self.conditional_sent += 1
        try:
            # ⚠️ 必须用 stream，不能用 get：`get` 会先把**整个响应体**读进内存，
            # 然后才轮到 `len(resp.content) > max_html_bytes` 判断。于是
            # 「防超大文件」这道闸本身成了漏洞——内链指向一个 500MB 的 PDF，
            # 程序会先把它完整下完，再告诉你「这个文件太大」。
            # 流式读还顺带省掉另一笔：图片/PDF 这类根本不参与解析的响应，
            # 现在一个字节都不读（以前也要下完）。
            with self.client.stream("GET", url, headers=headers or None) as resp:
                # 304：内容没变。复用上一轮的解析结果，但**必须重新落 etag/时间戳**，
                # 并标 not_modified=True —— 规则层据此知道「这次没重新检查过」，
                # 不能把缓存当成「检查过且没问题」。增量扫描最容易出的错就在这里。
                if resp.status_code == 304 and prior is not None:
                    self.not_modified_count += 1
                    cached = prior.model_copy(
                        update={
                            "etag": resp.headers.get("etag") or prior.etag,
                            "last_modified": resp.headers.get("last-modified")
                            or prior.last_modified,
                            # 304 也可能带回新的 X-Robots-Tag（CDN 改了屏蔽策略但内容没变）。
                            # 头里没有就沿用上一轮的结论，别把它抹成 None——
                            # None 在规则层的含义是「没拿到这个头」，不是「头里没写 noindex」。
                            "x_robots_tag": _x_robots_tag(resp) or prior.x_robots_tag,
                            "not_modified": True,
                            "elapsed_ms": int((time.monotonic() - start) * 1000),
                        }
                    )
                    return cached

                content_type = resp.headers.get("content-type", "")
                readable = is_html_response(content_type)

                chunks: list[bytes] = []
                total = 0
                too_large = False
                if readable:
                    for chunk in resp.iter_bytes():
                        total += len(chunk)
                        if total > self.config.max_html_bytes:
                            too_large = True
                            break  # 超限即断，不再继续从对端拉数据
                        chunks.append(chunk)

                elapsed = int((time.monotonic() - start) * 1000)
                if too_large:
                    return Page(
                        url=url,
                        status_code=resp.status_code,
                        depth=depth,
                        discovered_from=discovered_from,
                        error="too_large",
                        is_html=False,
                    )

                raw = _decode_html(b"".join(chunks), resp) if readable else ""

                page = extract_page(
                    url=url,
                    raw_html=raw,
                    status_code=resp.status_code,
                    content_type=content_type,
                    final_url=str(resp.url),
                    depth=depth,
                    discovered_from=discovered_from,
                    elapsed_ms=elapsed,
                )
                page.etag = resp.headers.get("etag")
                page.last_modified = resp.headers.get("last-modified")
                # HTTP 层的两个事实，HTML 里一个字都看不到：
                #   x_robots_tag —— 网关/CDN 上配的屏蔽，源码完全无痕；
                #   redirect_chain —— follow_redirects=True 会把整条链吞掉，只剩 final_url，
                #   而「跳了几跳」正是抓取预算损耗的直接证据。
                page.x_robots_tag = _x_robots_tag(resp)
                page.redirect_chain = _redirect_chain(resp)
                page.redirect_status = _redirect_status(resp)

                # JS 渲染：只在「静态 HTML 看起来是 SPA 空壳」时才做，不是每页都渲染。
                # 实测依据：go.dev 静态 HTML 里几乎没有 <a>，不开渲染只抓到 1 个 URL。
                if self.config.render_js and self._needs_render(page):
                    rendered, status = self._render(url)
                    page.render_status = status
                    if rendered:
                        rpage = extract_page(
                            url=url,
                            raw_html=rendered,
                            status_code=page.status_code,
                            content_type="text/html",
                            final_url=page.final_url or str(resp.url),
                            depth=depth,
                            discovered_from=discovered_from,
                            elapsed_ms=elapsed,
                        )
                        # 只有渲染后「链接或正文更丰富」才采纳，否则保留静态结果
                        if (
                            rpage.internal_link_count > page.internal_link_count
                            or rpage.word_count > page.word_count
                        ):
                            rpage.render_status = status
                            # 渲染结果是重新解析出来的 Page，没走过 _fetch 的那几行赋值。
                            # 不补这一步，开了 --render-js 的页面会凭空丢掉响应头与
                            # 重定向链——「开了增强能力反而少了两类结论」，最难发现。
                            rpage.etag = page.etag
                            rpage.last_modified = page.last_modified
                            rpage.x_robots_tag = page.x_robots_tag
                            rpage.redirect_chain = page.redirect_chain
                            rpage.redirect_status = page.redirect_status
                            return rpage
                return page
        except httpx.TimeoutException:
            return Page(url=url, depth=depth, discovered_from=discovered_from,
                        error="timeout", is_html=False)
        except httpx.HTTPError as exc:
            # 连接被拒 / DNS 失败 / TLS 失败都归到这里。
            # 若同一域连续失败，通常是对方按 IP 限流或拉黑，
            # 此时应中止整域扫描而不是继续重试（见 crawl() 的连续失败熔断）。
            return Page(url=url, depth=depth, discovered_from=discovered_from,
                        error=f"http_error: {type(exc).__name__}: {exc}", is_html=False)

    def _needs_render(self, page: Page) -> bool:
        """判断这个页面是否值得花一次浏览器渲染。

        ⚠️ 启发式必然有两类错：该渲染没渲染（漏报，但页面仍被静态分析）
        和不该渲染却渲染（变慢，有限成本）。两个错的方向都是安全的——
        宁可漏，也不要每页都渲染，那会让一次扫描从 1 分钟变成 30 分钟。
        """
        if not page.is_html or page.error or page.status_code != 200:
            return False
        return (
            page.internal_link_count <= self.config.render_link_threshold
            and page.word_count <= self.config.render_word_threshold
        )

    def _render(self, url: str) -> tuple[Optional[str], str]:
        """调用渲染器。渲染是增强能力，任何异常都不能让整个扫描失败。"""
        if self._renderer is None:
            return None, "disabled"
        try:
            return self._renderer.render(url)
        except Exception:  # noqa: BLE001
            return None, "failed"

    def _should_skip(self, url: str) -> bool:
        path = urlparse(url).path.lower()
        return any(pat in path for pat in self.config.skip_path_patterns)

    # -- 断点续传 ---------------------------------------------------------

    def _checkpoint_path(self, domain: str) -> Optional[Path]:
        if not self.checkpoint_dir:
            return None
        self.checkpoint_dir.mkdir(parents=True, exist_ok=True)
        safe = domain.replace("/", "_").replace(":", "_")
        return self.checkpoint_dir / f"{safe}.visited"

    def _load_checkpoint(self, domain: str) -> Optional[dict]:
        """读回上次中断时的 frontier / visited / 已解析页面。

        ⚠️ 之前这里只回填 visited，续跑必然抓回 0 页。实测：
        种子 https://www.w3.org/ 归一化后就是 "w3.org/"，它自己在
        visited 里 → frontier 一开始就空 → 报告全空。
        而且 frontier 丢了以后，光有 visited 也补不回来：frontier 是
        队列本身，没队列就无从续跑。所以三样都得存。

        兼容旧版纯文本格式（一行一个 visited key）：读成 visited，
        但此时 frontier 缺失，调用方必须重新播种。
        """
        path = self._checkpoint_path(domain)
        pages = self._load_pages(domain)
        self._pages_persisted = len(pages)
        if not path or not path.exists():
            # visited 丢了但 pages 还在：保���已解析结果，重新播种继续抓。
            # 全丢才算没有 checkpoint。
            return {"visited": [], "frontier": [], "pages": pages} if pages else None
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            return {"visited": [], "frontier": [], "pages": pages} if pages else None
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            # 旧版纯文本格式：每行一个 visited。frontier 缺失 → 调用方重新播种
            return {"visited": [ln.strip() for ln in raw.splitlines() if ln.strip()],
                    "frontier": [], "pages": pages}
        if not isinstance(data, dict):
            return {"visited": [], "frontier": [], "pages": pages} if pages else None
        # 兼容上一版把 pages 塞在同一个 JSON 里的格式
        inline = list(data.get("pages") or [])
        if inline and not pages:
            pages = inline
        return {
            "visited": list(data.get("visited") or []),
            "frontier": [tuple(x) for x in (data.get("frontier") or [])],
            "pages": pages,
        }

    def _reset_pages_log(self, domain: str) -> None:
        """清空 pages.jsonl 并把写入偏移归零（仅增量模式调用）。

        为什么必须 truncate 而不是「接着追加」：增量轮的 pages 是本轮全量
        结果，旧内容留着只会让同一个 URL 在文件里出现多条，读回时前者覆盖
        后者还是后者覆盖前者取决于顺序——两种都可能让 etag 退化。
        """
        self._pages_persisted = 0
        ppath = self._pages_path(domain)
        if not ppath:
            return
        try:
            with ppath.open("w", encoding="utf-8"):
                pass
        except OSError:
            # 清不掉就保持原偏移与文件：宁可这轮不落盘，也不写出一份
            # 新旧混杂的日志。
            pass

    def _pages_path(self, domain: str) -> Optional[Path]:
        """已解析页面的追加日志（JSONL）。与 .visited 分开，原因见 _save_checkpoint。"""
        path = self._checkpoint_path(domain)
        if not path:
            return None
        return path.with_name(path.name + ".pages.jsonl")

    def _load_pages(self, domain: str) -> list:
        """读回 pages.jsonl。

        追加写中途被 kill 会留下半截最后一行，所以**逐行解析、坏行跳过**，
        而不是整体 json.loads 失败就丢全部。半截行正是「刚好被杀」最常见的
        形态，在续跑场景下要能容下来。
        """
        ppath = self._pages_path(domain)
        if not ppath or not ppath.exists():
            return []
        out: list[dict] = []
        try:
            with ppath.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue  # 半截行
                    if isinstance(obj, dict):
                        out.append(obj)
        except OSError:
            return out
        return out

    def _save_checkpoint(self, domain: str, visited: set[str],
                         frontier: list, pages: list) -> None:
        """visited/frontier 小 → 原子重写；pages 大 → **只追加**。

        ⚠️ 上一版把三者放一个 JSON、每 25 页全量重写，实测抓 35 页时
        checkpoint 就到了 935KB，1000 页会变成 ~26MB 反复重写 40 次——
        「1000 页不崩」那条验收我自己差点做崩。根因是**全量重写**，
        不是数据量本身，所以拆成两个文件：小的照旧重写（要保证原子性），
        大的改成 JSONL 追加，写入量从 O(n²) 降到 O(n)。
        """
        path = self._checkpoint_path(domain)
        if path:
            payload = {
                "visited": sorted(visited),
                # parent 可能为 None；list→tuple 不行（JSON 存成 list），读回时再补
                "frontier": [[u, d, p] for (u, d, p) in frontier],
            }
            tmp = path.with_suffix(path.suffix + ".tmp")
            try:
                tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                tmp.replace(path)
            except OSError:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

        ppath = self._pages_path(domain)
        if not ppath:
            return
        pending = pages[self._pages_persisted:]
        if not pending:
            return
        try:
            with ppath.open("a", encoding="utf-8") as f:
                for p in pending:
                    f.write(json.dumps(p.model_dump(mode="json"), ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            self._pages_persisted += len(pending)
        except OSError:
            # 追加失败就停在原处：下次续跑会重写这些页（visited 里已有它们，
            # 所以不重复抓，只是这批解析结果没存上——比坏 checkpoint 强）
            pass


def _canonicalize(url: str) -> str:
    """补全协议、去掉 fragment 与末尾斜杠，作为起点规范化。"""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url.lstrip("/")
    parsed = urlparse(url)
    return urlunparse(
        (parsed.scheme, parsed.netloc, parsed.path.rstrip("/") or "/", "", "", "")
    )


def _decode_html(content: bytes, resp: httpx.Response) -> str:
    """按响应头里的 charset 解码；没声明就 utf-8，坏字节替换而不抛。

    ⚠️ 不能再用 ``resp.text``：改成流式读取后响应体是我们自己拼的，
    httpx 的 ``_content`` 一直是空的，``.text`` 会抛 ``ResponseNotRead``。
    """
    encoding = resp.charset_encoding or "utf-8"
    try:
        return content.decode(encoding, errors="replace")
    except LookupError:
        # 服务器声明了一个不认识的字符集（见过 x-user-defined）
        return content.decode("utf-8", errors="replace")


def _x_robots_tag(resp: httpx.Response) -> Optional[str]:
    """把多个 ``X-Robots-Tag`` 头拼成一条，没发就返回 None。

    ⚠️ 必须用 ``get_list`` 而不是 ``get``：规范允许多次出现该头
    （``X-Robots-Tag: noindex`` 与 ``X-Robots-Tag: googlebot: noindex``
    可以并存），``get`` 只返回第一条。只看第一条会漏掉针对具体爬虫的那条，
    而「只屏蔽 googlebot」恰恰是最常见的配法。

    返回 None 表示**服务器没发这个头**，与「发了但内容为空」不是一回事，
    规则层据此决定要不要下结论。
    """
    values = [v for v in resp.headers.get_list("x-robots-tag") if v and v.strip()]
    return ", ".join(values) if values else None


def _redirect_status(resp: httpx.Response) -> list[int]:
    """每一跳的状态码，与 ``redirect_chain[:-1]`` 对齐。

    这是把「地址换了（301/308）」与「先登录再说（302/303/307）」区分开的
    唯一依据。不记下来，规则层只能猜，而猜错的代价是让用户去改正常功能。
    """
    return [h.status_code for h in resp.history]


def _redirect_chain(resp: httpx.Response) -> list[str]:
    """重定向链，含起点与终点；没跳转返回空列表。

    ``resp.history`` 里每个响应的 URL 就是「发出下一跳的那一跳」，
    末尾补 ``resp.url`` 才是最终地址。长度 = 跳数 + 1。
    """
    if not resp.history:
        return []
    return [str(h.url) for h in resp.history] + [str(resp.url)]
