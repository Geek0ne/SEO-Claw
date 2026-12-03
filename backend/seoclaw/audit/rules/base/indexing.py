"""收录控制：响应头级 noindex、sitemap 与真实状态的一致性。

这一组规则针对的是「页面看起来好好的、搜索里却整批消失」这类**最难自查**
的故障。它们的共同点是：证据不在 HTML 里，而在 HTTP 层与 sitemap 之间。

  - ``X-Robots-Tag`` 只存在于响应头。站长在 nginx / CDN / 网关控制台加一行，
    源码里一个字都看不见，爬虫却当场停止收录。
  - sitemap 是**我们主动提交给搜索引擎的清单**。清单里躺着 404 或 noindex 的
    地址，等于主动请对方来抓一堆废页——Search Console 的「已提交的网址」
    报表里那些红色条目就是这么来的。

三条规则都只报**已核实**的地址：sitemap 里的地址必须是我真的请求过、
真的拿到了状态码/响应头，才下结论。没抓到的地址一个字都不说。
"""

from __future__ import annotations

from typing import Iterable, Optional

from ....models import Issue, Page, Scope, Severity
from ....util import normalize_url
from ...engine import Rule, RuleContext, default_registry

reg = default_registry()

# 搜索引擎爬虫的 UA 名。``X-Robots-Tag`` 允许写成 ``googlebot: noindex``
# 这种「只屏蔽某一个爬虫」的形式，判定时要认得出这些名字。
_SEARCH_BOTS = frozenset({
    "*", "googlebot", "googlebot-news", "googlebot-image", "googlebot-video",
    "baiduspider", "bingbot", "yandex", "yandexbot", "duckduckbot",
    "sogou", "sogou web spider", "360spider", "msnbot", "applebot",
    "petalbot", "seznambot", "naverbot",
})


def parse_x_robots_tag(raw: Optional[str]) -> list[tuple[str, str]]:
    """把 ``X-Robots-Tag`` 拆成 [(作用域, 指令)]。

    头里可以有多条指令、也可以带作用域，两种写法都合法：

        X-Robots-Tag: noindex, nofollow
        X-Robots-Tag: googlebot: noindex
        X-Robots-Tag: otherbot: noindex, googlebot: nofollow

    ⚠️ 逗号既是「指令分隔符」又是「作用域前缀的分隔」，所以不能简单 split(",")
    后逐个当指令。这里的做法：按逗号切段，每段若含冒号就把冒号左边当作用域
    继承给**后续段**——这正是 ``googlebot: noindex, nofollow`` 的真实语义
    （两条指令都只作用于 googlebot）。把 ``nofollow`` 误当成全局指令，
    就会把「只屏蔽了一个无关爬虫」误报成「全站屏蔽」。
    """
    if not raw:
        return []
    out: list[tuple[str, str]] = []
    scope = "*"
    for chunk in raw.split(","):
        token = chunk.strip().lower()
        if not token:
            continue
        if ":" in token:
            head, _, tail = token.partition(":")
            head = head.strip()
            # 冒号左边必须是像 UA 名的东西才当作用域；
            # ``unavailable_after: 25 Jun 2010`` 这种是指令自带参数，不是作用域。
            if head and head not in ("unavailable_after", "max-snippet",
                                     "max-image-preview", "max-video-preview"):
                scope = head
                token = tail.strip()
                if not token:
                    continue
        out.append((scope, token))
    return out


@reg.register
class XRobotsTagNoindex(Rule):
    code = "noindex.header"
    # 响应头可以在正文不变的情况下被改（CDN/网关加一行），304 挡不住这件事
    runs_on_not_modified = True
    severity = Severity.CRITICAL
    title = "响应头 X-Robots-Tag 屏蔽了收录（源码里看不到）"
    description = (
        "这个页面的 HTTP 响应头里有 X-Robots-Tag: noindex，效果等同于 "
        "<meta name=\"robots\" content=\"noindex\">——搜索引擎不会收录它。"
        "区别在于这条指令**不在 HTML 里**，从页面源码、CMS 后台、模板文件上都查不到，"
        "只能在响应头或 nginx/CDN/网关配置里看到。"
        "这是「内容明明正常、搜索里就是不出现」最经典的成因之一，"
        "常见于上线前的临时屏蔽忘了撤、或 CDN 规则误伤整批路径。"
    )
    fix_hint = (
        "在 nginx / CDN / 网关的响应头配置里删掉这条 X-Robots-Tag（或只保留 "
        "noarchive 等不影响收录的指令），然后到 Search Console 用「网址检查」"
        "抓一次实时测试确认头已消失。页面代码本身不需要改。"
    )
    fix_example = (
        "# nginx：先确认是哪一层加的\n"
        "curl -sI https://example.com/page | grep -i x-robots-tag\n"
        "# 找到后删除该 add_header，或改为只屏蔽不需要收录的路径\n"
        "# location /preview/ { add_header X-Robots-Tag \"noindex\" always; }"
    )

    def check(self, page: Page, ctx: RuleContext) -> Iterable[Issue]:
        if not page.x_robots_tag:
            return
        # 错误页的 noindex 是正确的（错误页本就不该被收录），
        # 与 noindex.present 同一口径，不在这里重复告状。
        if page.status_code >= 400:
            return

        tokens = parse_x_robots_tag(page.x_robots_tag)
        blocking = [
            (scope, token)
            for scope, token in tokens
            if token in ("noindex", "none") and scope in _SEARCH_BOTS
        ]
        if not blocking:
            return
        yield self._issue(
            page,
            {
                "x_robots_tag": page.x_robots_tag,
                "blocking_directives": [
                    f"{scope}: {token}" for scope, token in blocking
                ],
                "scopes": sorted({scope for scope, _ in blocking}),
                "source": "http_header",
                "note": "该指令不在 HTML 中，页面源码与模板里查不到",
            },
        )


@reg.register
class SitemapBrokenUrl(Rule):
    code = "sitemap.broken_url"
    # 读 ctx.site_facts（本轮 sitemap 抓取结果），增量扫描也必须重跑
    uses_site_facts = True
    severity = Severity.HIGH
    scope = Scope.SITE
    title = "sitemap 里提交了打不开的地址"
    description = (
        "sitemap 是我们**主动交给搜索引擎的清单**。清单里的地址返回 4xx/5xx，"
        "等于请对方来抓一堆废页：抓取预算被占掉，Search Console 的"
        "「已提交的网址」报表会累积大量错误，站点整体的可抓取性判断也会变差。"
        "这类条目几乎都来自页面下架、改版换 URL 后没有同步更新 sitemap。"
    )
    fix_hint = (
        "从 sitemap 中删除已下线的地址；站点若仍在提供该内容（只是换了 URL），"
        "把 sitemap 改成新地址并保留旧地址的 301。"
        "sitemap 应由程序按「当前真实存在的页面」动态生成，不要手工维护。"
    )

    def check(self, page: Page, ctx: RuleContext) -> Iterable[Issue]:
        members = ctx.site_facts.get("sitemap_member_urls")
        if not members:
            # 没探测到 sitemap，或 sitemap 为空：没有任何可核对的成员，
            # 保持沉默（「没抓 sitemap」由 sitemap.missing 负责）。
            return
        members_set = set(members)

        checked = 0
        has_dead = False
        broken: list[dict[str, object]] = []
        for p in ctx.all_pages:
            key = normalize_url(p.url)
            if key not in members_set:
                continue
            checked += 1
            status = p.status_code
            if status in (0, 408, 429) or status < 400:
                continue
            # 4xx 是「确定不在这里了」，5xx 可能只是抖动，两者严重级不同。
            # 在循环里顺手记，不在后面再对 dict 里的 object 做 int() ——
            # 那样 mypy 会报 call-overload，而 CI 的 mypy 门槛是真的在跑。
            if 400 <= status < 500:
                has_dead = True
            broken.append({"url": p.url, "status": status})

        if not broken:
            return
        yield self._site_issue(
            ctx,
            {
                "broken_count": len(broken),
                "checked_count": checked,
                "samples": broken[:20],
                "sitemap_sources": ctx.site_facts.get("sitemap_sources") or [],
                "sitemap_url_count": ctx.site_facts.get("sitemap_url_count"),
                "note": (
                    "只核对本次实际抓到的 sitemap 成员；未抓到的地址不作判断。"
                    "checked_count 远小于 sitemap_url_count 时，说明本次抓取页数有限"
                ),
            },
            severity=Severity.HIGH if has_dead else Severity.MEDIUM,
        )


@reg.register
class SitemapNoindexUrl(Rule):
    code = "sitemap.noindex_url"
    uses_site_facts = True
    severity = Severity.MEDIUM
    scope = Scope.SITE
    title = "sitemap 里提交了被 noindex 的地址"
    description = (
        "这些地址被提交进了 sitemap，但页面自己声明了 noindex（meta 或响应头）。"
        "两个信号互相矛盾：sitemap 说「请收录」，页面说「别收录」。"
        "搜索引擎按 noindex 处理，同时在 Search Console 里记一条"
        "「已提交的网址被标记为 noindex」——这条报表长期存在，说明"
        "sitemap 生成逻辑没有排除不该收录的页面。"
    )
    fix_hint = (
        "二选一，别两个都留：页面**应该被收录** → 去掉 noindex"
        "（那多半是上线前的临时屏蔽忘了撤）；页面**确实不该被收录** → "
        "把它从 sitemap 里排除（sitemap 应只列可索引的 200 页面）。"
    )

    def check(self, page: Page, ctx: RuleContext) -> Iterable[Issue]:
        members = ctx.site_facts.get("sitemap_member_urls")
        if not members:
            return
        members_set = set(members)

        offenders: list[dict[str, object]] = []
        for p in ctx.all_pages:
            if normalize_url(p.url) not in members_set:
                continue
            if p.status_code != 200:
                continue
            meta_blocked = _meta_noindex(p.robots_meta)
            header_blocked = any(
                token in ("noindex", "none") and scope in _SEARCH_BOTS
                for scope, token in parse_x_robots_tag(p.x_robots_tag)
            )
            if not (meta_blocked or header_blocked):
                continue
            offenders.append(
                {
                    "url": p.url,
                    "source": "meta" if meta_blocked else "http_header",
                    "robots_meta": p.robots_meta,
                    "x_robots_tag": p.x_robots_tag,
                }
            )

        if not offenders:
            return
        yield self._site_issue(
            ctx,
            {
                "noindex_in_sitemap_count": len(offenders),
                "samples": offenders[:20],
                "sitemap_sources": ctx.site_facts.get("sitemap_sources") or [],
                "note": "sitemap 与 noindex 是两个相反信号，必须去掉其中一个",
            },
        )


def _meta_noindex(robots_meta: Optional[str]) -> bool:
    """``<meta name="robots" content="...">`` 里是否含 noindex。

    与 ``noindex.present`` 用同一套 token 判定：``none`` 等价于
    ``noindex, nofollow``，只认逗号/空格分隔后的完整 token，
    不做子串匹配（``noindex`` 是 ``noindex``，``noindexing`` 不是）。
    """
    if not robots_meta:
        return False
    tokens = set(robots_meta.lower().replace(",", " ").split())
    return bool(tokens & {"noindex", "none"})
