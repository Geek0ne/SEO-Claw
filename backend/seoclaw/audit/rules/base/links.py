"""链接健康度：坏链、重定向损耗。

为什么这几条必须存在
--------------------
此前那批 base 规则查的是「页面自己写得好不好」（title、H1、alt…），
但真实站点最常见的故障根本不在这里——是**页面上的链接指着一个已经不存在的
地址**。改版换 URL、下架商品、迁移栏目，一次就会留下成百上千条死链，
而站长通常是在 Search Console 里看到「找不到 (404)」报表、或者用户投诉
点进去是错误页时才知道。

这和「没写 meta description」不是同一个量级的事：死链让用户直接撞墙，
让爬虫把抓取预算花在错误页上，也让原本该流向目标页的权重断在半路。

判据一律是**正面证据**：我真的请求过那个地址，服务器真的回了 404。
不靠「链接看起来像死的」猜。
"""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable
from urllib.parse import urlsplit

from ....models import Issue, Page, Scope, Severity
from ....util import normalize_url
from ...engine import Rule, RuleContext, default_registry

reg = default_registry()


# 这些状态码**不报**，原因不是判不了，是判了就会误伤：
#   429 是「你请求太快」，不是地址坏了——爬虫自己被限流的证据，
#       拿来告站长的状，等于把工具的处境当成站点的缺陷；
#   408 是请求超时，同上；
#   0   是压根没连上（DNS/TLS/连接被拒），对「这个地址还在不在」零信息。
_TRANSIENT_STATUS = frozenset({0, 408, 429})

# 永久跳转。只有这两类才算「地址换了」。
# 302/303/307 是临时跳转，最常见的用途是**会话网关**（未登录访问受限页面
# 被弹到 /login）与地理分流——那不是「站内链接写错了」，改链接毫无意义。
# 实测：solidot.org 的「回复」链接对未登录访客 302 到 /login，
# 若把临时跳转也算进来，一个新闻站在 60 页里就刷出 23 条假问题。
_PERMANENT_REDIRECTS = frozenset({301, 308})

# 跳转终点是登录/注册/账户页时，即便状态码是 301，也不按「旧地址」处理：
# 这是权限相关的功能跳转，不是 URL 迁移。
_AUTH_PATH_SEGMENTS = frozenset({
    "login", "logout", "signin", "sign-in", "sign_in", "signup", "sign-up",
    "register", "auth", "sso", "session", "account", "checkout",
})


def _is_permanent_redirect(page: Page) -> bool:
    """这条链是否**全部**由永久跳转组成。

    混合链（301 之后又 302）一律不算：只要有一跳是临时的，
    「最终地址」就可能随会话/地区变化，拿它当「新地址」会误导用户。
    """
    if not page.redirect_chain or not page.redirect_status:
        return False
    return all(code in _PERMANENT_REDIRECTS for code in page.redirect_status)


# 基础设施 URL：它们的路径看起来像页面，实际由前端或边缘节点接管，
# **永远不可能是一个「应该存在的内容页」**。
#
# ⚠️ 实测踩过：抓 ruanyifeng.com 的 60 个页面，57 个页面都在链
# ``/cdn-cgi/l/email-protection#<hash>``——这是 Cloudflare 的邮箱混淆，
# 页面上渲染出来是「显示邮箱」，浏览器里由它的脚本改写，**从来不是一个页面**。
# 不排除的话，一个博客会稳定报一条「57 个页面链向死链」的 CRITICAL/HIGH，
# 而用户唯一的「修法」是去关掉 CDN 的邮箱保护——那显然不是 SEO 问题。
#
# 这类路径的共同点：由第三方边缘服务生成，路径前缀固定，与站点内容无关。
_INFRA_PATH_MARKERS = (
    "/cdn-cgi/",      # Cloudflare：email-protection / challenge / trace
    "/wp-json/",      # WordPress REST
    "/xmlrpc.php",
)

# 非 HTTP 链接：邮件、电话、JS 伪链接。它们不是「页面」，不该参与可达性判断。
_NON_PAGE_SCHEMES = ("mailto:", "tel:", "javascript:", "data:")


def _is_infra_url(url: str) -> bool:
    """是否第三方边缘服务/非 HTTP 协议生成的伪链接。"""
    raw = (url or "").strip().lower()
    if not raw:
        return True
    if raw.startswith(_NON_PAGE_SCHEMES):
        return True
    path = urlsplit(raw).path or ""
    return any(marker in path for marker in _INFRA_PATH_MARKERS)


def _is_auth_path(url: str) -> bool:
    """最终地址的路径里是否含登录/账户类段落。"""
    path = (urlsplit(url).path or "/").lower()
    return any(seg in _AUTH_PATH_SEGMENTS for seg in path.split("/") if seg)


def _referrers_by_target(pages: Iterable[Page]) -> dict[str, set[str]]:
    """归一化目标 URL → 有哪些页面链向它。

    这是「坏链」与「孤立的错误页」的分界线：同一个 404，
    有内链指着它就是**站内的死链**（有人会点到），
    没人指着它只是**一个没人访问的错误地址**（多半是 sitemap 里的陈旧条目）。
    两者的修法完全不同，不能混成一条报。
    """
    out: dict[str, set[str]] = defaultdict(set)
    for p in pages:
        for link in p.links:
            if link.kind.value != "internal":
                continue
            target = normalize_url(link.href)
            if target:
                out[target].add(p.url)
    return out


@reg.register
class InternalLinkBroken(Rule):
    code = "link.internal_broken"
    severity = Severity.HIGH
    scope = Scope.SITE
    title = "内链指向不存在的页面（死链）"
    description = (
        "页面上有链接指向一个返回 404/410 的地址。用户点进去直接看到错误页，"
        "搜索引擎会把抓取预算浪费在这些地址上，原本该传给目标页的权重也断在半路。"
        "这类问题通常来自改版换 URL、商品下架、栏目迁移后没有做跳转。"
    )
    fix_hint = (
        "逐条处理：页面还在、只是换了地址 → 加 301 跳转到新地址（并改掉内链）；"
        "内容已删除 → 把链接换成相关页面，或从页面上移除；"
        "整批迁移 → 在服务器上配规则批量 301，不要在页面里留死链。"
    )
    fix_example = (
        "# nginx：把已下线的旧地址 301 到新地址\n"
        "location = /old-product-123 { return 301 /product/456; }"
    )

    def check(self, page: Page, ctx: RuleContext) -> Iterable[Issue]:
        # 这是**正面证据**类结论：地址是我亲手请求过的，状态码是服务器给的。
        # 不需要覆盖率门槛（与孤岛页不同，那个靠「没看到」下结论）。
        refs = _referrers_by_target(ctx.all_pages)
        sitemap_members = set(ctx.site_facts.get("sitemap_member_urls") or ())

        for p in ctx.all_pages:
            status = p.status_code
            if not (400 <= status < 500) or status in _TRANSIENT_STATUS:
                continue
            if _is_infra_url(p.url):
                # CDN 邮箱保护这类伪链接返回 404 是**设计如此**，不是坏链
                continue

            key = normalize_url(p.url)
            sources = set(refs.get(key) or ())
            if p.final_url:
                sources |= refs.get(normalize_url(p.final_url)) or set()
            # 页面自己链自己不算「别人点进来会撞墙」
            sources.discard(p.url)
            if not sources:
                # 没有内链指着它 → 这不是「坏链」，是「没人访问的错误地址」。
                # 若它同时在 sitemap 里，由 sitemap.broken_url 单独报；
                # 两个都报会让同一件事在报告里出现两遍。
                continue

            evidence: dict[str, object] = {
                "target_url": p.url,
                "status": status,
                "referrer_count": len(sources),
                "sample_referrers": sorted(sources)[:10],
                "in_sitemap": key in sitemap_members,
                "content_type": p.content_type or None,
            }

            # 401/403：地址**存在**，只是拒绝了这次请求。最常见的真实原因是
            # WAF/CDN 把爬虫挡了（Cloudflare 的 403 几乎是默认行为），
            # 报成「死链」会让用户去改一个根本没坏的链接。
            # 但也不能沉默——它确实意味着「爬虫拿不到这页」，
            # 降成 INFO 并说清是哪种情况，由用户自己一眼确认。
            if status in (401, 403):
                evidence["verdict"] = "possibly_bot_blocked"
                evidence["verdict_explain"] = (
                    "地址存在但拒绝了本次请求，常见于 WAF/CDN 拦截爬虫；"
                    "请用浏览器打开该地址确认：能正常打开 → 是拦截，不是死链"
                )
                yield self._site_issue(ctx, evidence, severity=Severity.INFO)
                continue

            # 404/410 是确定性的「不在这里了」
            if status in (404, 410):
                yield self._site_issue(ctx, evidence)
            else:
                # 400/405/406/451… 属于配置层面的拒绝，性质介于两者之间
                yield self._site_issue(ctx, evidence, severity=Severity.MEDIUM)


@reg.register
class InternalLinkServerError(Rule):
    code = "link.internal_server_error"
    severity = Severity.MEDIUM
    scope = Scope.SITE
    title = "内链指向的地址返回 5xx"
    description = (
        "页面上有链接指向一个返回 5xx 的地址。与 404 不同，5xx 往往是**临时故障**"
        "（后端抖动、数据库超时、发布中断）。持续返回 5xx 的页面会被搜索引擎"
        "降低抓取频率，长期不恢复则可能被移出索引。"
    )
    fix_hint = (
        "先复扫一次确认不是瞬时抖动；若复现，按地址逐条查服务端日志。"
        "确定不再提供的页面应返回 404/410，仍在提供的必须修到 200。"
    )

    def check(self, page: Page, ctx: RuleContext) -> Iterable[Issue]:
        refs = _referrers_by_target(ctx.all_pages)
        offenders = []
        for p in ctx.all_pages:
            if not (500 <= p.status_code < 600) or _is_infra_url(p.url):
                continue
            sources = set(refs.get(normalize_url(p.url)) or ())
            if p.final_url:
                sources |= refs.get(normalize_url(p.final_url)) or set()
            sources.discard(p.url)
            if not sources:
                continue
            offenders.append(
                {
                    "target_url": p.url,
                    "status": p.status_code,
                    "referrer_count": len(sources),
                    "sample_referrers": sorted(sources)[:5],
                }
            )
        if not offenders:
            return
        yield self._site_issue(
            ctx,
            {
                "error_count": len(offenders),
                "samples": offenders[:10],
                "scanned_pages": len(ctx.all_pages),
                "verdict": "may_be_transient",
                "verdict_explain": (
                    "5xx 可能是扫描期间的瞬时故障；复扫仍复现才需要按条排查"
                ),
            },
        )


@reg.register
class InternalLinkToRedirect(Rule):
    code = "link.redirecting"
    severity = Severity.LOW
    title = "内链指向会重定向的地址"
    description = (
        "内链写的是旧地址，服务器每次都要先回一个 301/302 才到真正的页面。"
        "每一次跳转都是一次额外的请求：多花抓取预算、多一段延迟，"
        "旧版浏览器与新爬虫拿到的权重信号也更弱。链接**本身没坏**，"
        "所以这条只是优化项，不影响收录。"
    )
    fix_hint = (
        "把页面里的链接直接改成跳转后的最终地址。"
        "如果站内还有大量这种链接，优先在模板/导航里改一处，一次修完全站。"
        "（旧地址的 301 要保留，外部链接和历史收录还靠它）"
    )

    def check(self, page: Page, ctx: RuleContext) -> Iterable[Issue]:
        if page.status_code != 200:
            return
        offenders = []
        for link in page.links:
            if link.kind.value != "internal" or _is_infra_url(link.href):
                continue
            target = ctx.pages_by_url.get(normalize_url(link.href))
            if target is None or not _is_permanent_redirect(target):
                continue
            # 链接写的已经是终点（只差尾斜杠/www 这类等价形式）就不算
            if normalize_url(link.href) == normalize_url(target.final_url or ""):
                continue
            # 终点是登录/账户页 → 这是权限跳转，不是地址迁移
            if _is_auth_path(target.final_url or ""):
                continue
            offenders.append(
                {
                    "href": link.href,
                    "final_url": target.final_url,
                    "hops": max(len(target.redirect_chain) - 1, 1),
                }
            )
        if not offenders:
            return
        yield self._issue(
            page,
            {
                "count": len(offenders),
                "samples": offenders[:10],
                "note": "只统计本次实际抓到的内链目标；未抓到的链接无从判断，不计入",
            },
        )


@reg.register
class RedirectChainLong(Rule):
    code = "redirect.chain"
    severity = Severity.LOW
    title = "页面需要经过多次跳转才能到达"
    description = (
        "从被链接的地址到这个页面之间跳了两次以上。每一跳都要多一次请求，"
        "既拖慢首屏、又浪费抓取预算；跳转链越长，链路中途断掉（某一跳变 404）"
        "的概率也越高。一跳（http→https、加 www）是常规配置，不在本条范围内。"
    )
    fix_hint = (
        "把服务端跳转规则压平：让 A 直接 301 到 C，不要 A→B→C。"
        "常见来源是多层配置叠在一起（CDN 一层、nginx 一层、应用一层各跳一次）。"
    )

    def check(self, page: Page, ctx: RuleContext) -> Iterable[Issue]:
        if page.status_code != 200:
            return
        if not _is_permanent_redirect(page):
            # 临时跳转组成的链不算：会话网关、灰度分流都可能连跳多次，
            # 但「把 A 直接指到 C」这个建议在那些场景里是错的。
            return
        hops = len(page.redirect_chain) - 1
        if hops < 2:
            return
        yield self._issue(
            page,
            {
                "hops": hops,
                "chain": page.redirect_chain,
                "final_url": page.final_url,
                "note": "一跳（http→https / 加 www）是常规配置，不算问题",
            },
            severity=Severity.LOW if hops == 2 else Severity.MEDIUM,
        )


@reg.register
class ExternalLinkBroken(Rule):
    code = "link.external_broken"
    uses_site_facts = True
    severity = Severity.MEDIUM
    scope = Scope.SITE
    title = "外链指向打不开的地址（引用失效）"
    description = (
        "页面上引用了外站地址，而它现在返回 404/410。对内容站来说这是**引用失效**："
        "读者点过去撞墙，文章的可信度也随之下降；搜索引擎会顺着外链发现死地址，"
        "长期积累会让页面质量评分变差。"
    )
    fix_hint = (
        "逐条处理：目标换了地址 → 改成新地址；内容已删除 → 换成等价来源，"
        "或把链接改成纯文本；找不到替代 → 直接删掉该链接。"
    )

    def check(self, page: Page, ctx: RuleContext) -> Iterable[Issue]:
        status_map = ctx.site_facts.get("external_link_status")
        if not status_map:
            # 没开 --check-external 时没有任何回访数据。**不能**把「没查」
            # 当成「都正常」——这里必须沉默，而不是报 0 条。
            return

        # 只认 404/410：这是「地址确实没了」的正面证据。
        #
        # 其余 4xx 一律不报——它们证明的是「这次请求被拒绝」，不是「链接失效」：
        # 401/403 是登录墙 / WAF 反爬；429 是限流；451 是区域性法律屏蔽
        # （实测 LinkedIn 对部分出口 IP 就回 451，而用户在自己国家能正常打开）。
        # 把这类报成死链，用户会去删一条其实有效的引用。
        definitive = {404, 410}
        bad: dict[str, dict[str, object]] = {}
        for p in ctx.all_pages:
            for link in p.links:
                if link.kind.value != "external" or _is_infra_url(link.href):
                    continue
                status = status_map.get(normalize_url(link.href))
                if not isinstance(status, int) or status not in definitive:
                    continue
                key = normalize_url(link.href)
                entry = bad.get(key)
                if entry is None:
                    entry = {"url": link.href, "status": status, "sources": []}
                    bad[key] = entry
                sources = entry["sources"]
                if isinstance(sources, list) and p.url not in sources and len(sources) < 5:
                    sources.append(p.url)

        if not bad:
            return
        # 按状态码倒序（410 比 404 更"确定"），类型上显式收窄，避免 int(object)
        samples = sorted(
            bad.values(),
            key=lambda e: (
                -(e["status"] if isinstance(e["status"], int) else 0),
                str(e["url"]),
            ),
        )
        yield self._site_issue(
            ctx,
            {
                "broken_count": len(bad),
                "samples": samples[:20],
                "checked_count": len(status_map),
                "note": (
                    "只统计本次实际回访过的外链（--check-external 限量采样）；"
                    "只认 404/410，403/401/429/451 等「拒绝请求」不算失效"
                ),
            },
        )
