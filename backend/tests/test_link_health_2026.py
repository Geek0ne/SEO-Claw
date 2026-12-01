"""链接健康度与收录控制规则的回归网（2026-12 新增的 7 条）。

这份用例的重点不是「该报的报了」，而是**不该报的沉默**：这几条规则全部
基于外部事实（状态码、响应头、sitemap 成员），误报的代价特别高——

  - 把 WAF 拦爬虫的 403 报成「死链」，用户会去改一条根本没坏的链接；
  - 把 429 报成死链，等于把「我自己被限流」说成「你站坏了」；
  - 把「没抓到」当成「没链」，会在大站上刷出成百上千条假死链。

所以每条规则都配了反向用例。
"""

from __future__ import annotations

from seoclaw.audit.engine import run_audit
from seoclaw.audit.rules.base.indexing import parse_x_robots_tag
from seoclaw.extract import extract_page
from seoclaw.models import LinkKind, LinkRef, Market, Page, Severity

HOME = "https://demo.test/"

_ARTICLE_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><title>一个长度足够的正常页面标题用于测试</title>
<meta name="description" content="这是用于测试的页面描述，长度足够覆盖规则阈值。">
</head><body><h1>页面主标题</h1><p>正文内容。</p></body></html>"""


def _page(
    url: str,
    *,
    status: int = 200,
    links: tuple[str, ...] = (),
    robots_meta: str | None = None,
    x_robots_tag: str | None = None,
    redirect_chain: list[str] | None = None,
    redirect_status: list[int] | None = None,
    final_url: str | None = None,
) -> Page:
    p = extract_page(url, _ARTICLE_HTML, status_code=status, final_url=final_url or url)
    p.links = [
        LinkRef(href=href, anchor="锚文本", kind=LinkKind.INTERNAL) for href in links
    ]
    p.internal_link_count = len(p.links)
    p.robots_meta = robots_meta
    p.x_robots_tag = x_robots_tag
    p.redirect_chain = list(redirect_chain or [])
    # 默认按「永久跳转」补齐：地址迁移才是常态，临时跳转的用例单独显式给。
    p.redirect_status = (
        list(redirect_status)
        if redirect_status is not None
        else [301] * max(len(p.redirect_chain) - 1, 0)
    )
    return p


def _audit(pages: list[Page], site_facts: dict | None = None):
    issues, ctx = run_audit(pages, "demo.test", [Market.BASE], site_facts)
    return issues, ctx


def _codes(pages: list[Page], site_facts: dict | None = None) -> set[str]:
    issues, _ = _audit(pages, site_facts)
    return {i.code for i in issues}


def _issue(pages: list[Page], code: str, site_facts: dict | None = None):
    issues, _ = _audit(pages, site_facts)
    found = [i for i in issues if i.code == code]
    assert found, f"没有报出 {code}，实际：{sorted({i.code for i in issues})}"
    return found[0]


# --------------------------------------------------------------------------
# link.internal_broken
# --------------------------------------------------------------------------


def test_broken_link_fires_with_referrer_evidence() -> None:
    """首页链到一个 404 → 报死链，且证据里能看出是从哪页链过去的。"""
    pages = [
        _page(HOME, links=("https://demo.test/gone",)),
        _page("https://demo.test/gone", status=404),
    ]
    issue = _issue(pages, "link.internal_broken")
    assert issue.severity == Severity.HIGH
    assert issue.evidence["status"] == 404
    assert HOME in issue.evidence["sample_referrers"]


def test_broken_link_silent_when_nobody_links_to_it() -> None:
    """没人链的 404 不是坏链——它是 sitemap 陈旧条目，归 sitemap.broken_url 管。"""
    pages = [
        _page(HOME, links=("https://demo.test/alive",)),
        _page("https://demo.test/alive"),
        _page("https://demo.test/gone", status=404),
    ]
    assert "link.internal_broken" not in _codes(pages)


def test_broken_link_403_is_not_reported_as_dead_link() -> None:
    """403 是「地址在、但拒绝本次请求」，WAF 拦爬虫的常态。"""
    pages = [
        _page(HOME, links=("https://demo.test/blocked",)),
        _page("https://demo.test/blocked", status=403),
    ]
    issue = _issue(pages, "link.internal_broken")
    assert issue.severity == Severity.INFO
    assert issue.evidence["verdict"] == "possibly_bot_blocked"


def test_broken_link_skips_rate_limit_statuses() -> None:
    """429 我自己被限流，不能算站点缺陷。"""
    pages = [
        _page(HOME, links=("https://demo.test/limited",)),
        _page("https://demo.test/limited", status=429),
    ]
    codes = _codes(pages)
    assert "link.internal_broken" not in codes
    assert "link.internal_server_error" not in codes


def test_broken_link_respects_url_equivalence() -> None:
    """链接写 /a、页面落在 /a/ 时仍算同一条坏链（归一化后匹配）。"""
    pages = [
        _page(HOME, links=("https://demo.test/gone/",)),
        _page("https://demo.test/gone", status=410),
    ]
    issue = _issue(pages, "link.internal_broken")
    assert issue.evidence["status"] == 410


def test_cdn_email_protection_is_not_a_dead_link() -> None:
    """⚠️ 实测：ruanyifeng.com 60 页里 57 页挂着 Cloudflare 邮箱保护链接。

    ``/cdn-cgi/l/email-protection#<hash>`` 是边缘节点生成的伪链接，
    返回 404 是**设计如此**。报成死链会让用户去关掉 CDN 的邮箱保护，
    而那不是 SEO 问题。
    """
    fake = "https://demo.test/cdn-cgi/l/email-protection#abcdef"
    pages = [
        _page(HOME, links=(fake,)),
        _page(fake, status=404),
    ]
    assert "link.internal_broken" not in _codes(pages)


def test_non_http_links_are_not_page_targets() -> None:
    """mailto:/tel:/javascript: 不是页面，不参与可达性判断。"""
    pages = [
        _page(HOME, links=("mailto:a@b.com", "javascript:void(0)")),
    ]
    assert "link.internal_broken" not in _codes(pages)
    assert "link.redirecting" not in _codes(pages)


# --------------------------------------------------------------------------
# link.internal_server_error
# --------------------------------------------------------------------------


def test_server_error_fires_and_is_marked_maybe_transient() -> None:
    pages = [
        _page(HOME, links=("https://demo.test/boom",)),
        _page("https://demo.test/boom", status=500),
    ]
    issue = _issue(pages, "link.internal_server_error")
    assert issue.severity == Severity.MEDIUM
    assert issue.evidence["verdict"] == "may_be_transient"
    assert issue.evidence["samples"][0]["status"] == 500


# --------------------------------------------------------------------------
# link.redirecting / redirect.chain
# --------------------------------------------------------------------------


def test_link_to_redirect_fires_on_source_page() -> None:
    """首页链到旧地址（301 到新地址）→ 在**源页面**上报，改模板就修完全站。"""
    pages = [
        _page(HOME, links=("https://demo.test/old",)),
        _page(
            "https://demo.test/old",
            redirect_chain=["https://demo.test/old", "https://demo.test/new"],
            final_url="https://demo.test/new",
        ),
        _page("https://demo.test/new"),
    ]
    issue = _issue(pages, "link.redirecting")
    assert issue.url == HOME
    assert issue.evidence["samples"][0]["final_url"] == "https://demo.test/new"


def test_link_to_redirect_silent_when_link_already_points_to_final() -> None:
    """链接写的就是终点（只差尾斜杠），不报。"""
    pages = [
        _page(HOME, links=("https://demo.test/new/",)),
        _page(
            "https://demo.test/new",
            redirect_chain=["https://demo.test/new/", "https://demo.test/new"],
            final_url="https://demo.test/new",
        ),
    ]
    assert "link.redirecting" not in _codes(pages)


def test_link_to_temporary_redirect_is_not_reported() -> None:
    """⚠️ 真实场景：未登录点「回复」被 302 弹到 /login。

    实测 solidot.org 60 页扫描里，23 条 `link.redirecting` 全部是这一种。
    会话网关不是「地址换了」，让用户去改链接只会把正常功能改坏。
    """
    pages = [
        _page(HOME, links=("https://demo.test/comment?op=reply",)),
        _page(
            "https://demo.test/comment?op=reply",
            redirect_chain=[
                "https://demo.test/comment?op=reply",
                "https://demo.test/login",
            ],
            redirect_status=[302],
            final_url="https://demo.test/login",
        ),
        _page("https://demo.test/login"),
    ]
    assert "link.redirecting" not in _codes(pages)


def test_link_to_permanent_redirect_ending_in_login_is_not_reported() -> None:
    """301 到登录页同样是权限跳转，不按「旧地址」报。"""
    pages = [
        _page(HOME, links=("https://demo.test/member",)),
        _page(
            "https://demo.test/member",
            redirect_chain=["https://demo.test/member", "https://demo.test/login"],
            redirect_status=[301],
            final_url="https://demo.test/login",
        ),
    ]
    assert "link.redirecting" not in _codes(pages)


def test_redirect_chain_mixed_permanent_then_temporary_is_silent() -> None:
    """混合链（301 后又 302）的终点随会话变化，不能当「新地址」建议用户去改。"""
    chain = [
        "https://demo.test/a",
        "https://demo.test/b",
        "https://demo.test/c",
    ]
    pages = [
        _page(
            "https://demo.test/c",
            redirect_chain=chain,
            redirect_status=[301, 302],
            final_url="https://demo.test/c",
        )
    ]
    assert "redirect.chain" not in _codes(pages)


def test_redirect_chain_single_hop_is_normal() -> None:
    """一跳（http→https / 加 www）是常规配置，不报。"""
    pages = [
        _page(
            HOME,
            redirect_chain=["http://demo.test/", "https://demo.test/"],
        )
    ]
    assert "redirect.chain" not in _codes(pages)


def test_redirect_chain_two_hops_fires_low() -> None:
    chain = [
        "http://demo.test/a",
        "https://demo.test/a",
        "https://www.demo.test/b",
    ]
    pages = [_page("https://www.demo.test/b", redirect_chain=chain)]
    issue = _issue(pages, "redirect.chain")
    assert issue.severity == Severity.LOW
    assert issue.evidence["hops"] == 2


def test_redirect_chain_three_hops_escalates() -> None:
    chain = [
        "http://demo.test/a",
        "https://demo.test/a",
        "https://www.demo.test/a",
        "https://www.demo.test/b",
    ]
    issue = _issue([_page("https://www.demo.test/b", redirect_chain=chain)], "redirect.chain")
    assert issue.severity == Severity.MEDIUM


# --------------------------------------------------------------------------
# noindex.header
# --------------------------------------------------------------------------


def test_x_robots_tag_parse_scoped_directives() -> None:
    """``googlebot: noindex, nofollow`` 里两条指令都只作用于 googlebot。"""
    parsed = parse_x_robots_tag("googlebot: noindex, nofollow")
    assert ("googlebot", "noindex") in parsed
    assert ("googlebot", "nofollow") in parsed


def test_x_robots_tag_parse_unavailable_after_is_not_scope() -> None:
    """``unavailable_after: 25 Jun 2010`` 是指令带参数，不是作用域。"""
    parsed = parse_x_robots_tag("unavailable_after: 25 Jun 2010")
    # 整段被当成「带参数的指令」，不能被切成「作用域 unavailable_after」
    assert parsed == [("*", "unavailable_after: 25 jun 2010")]


def test_noindex_header_fires() -> None:
    issue = _issue([_page(HOME, x_robots_tag="noindex, nofollow")], "noindex.header")
    assert issue.severity == Severity.CRITICAL
    assert issue.evidence["source"] == "http_header"


def test_noindex_header_scoped_to_googlebot_fires() -> None:
    issue = _issue([_page(HOME, x_robots_tag="googlebot: noindex")], "noindex.header")
    assert "googlebot: noindex" in issue.evidence["blocking_directives"]


def test_noindex_header_for_unrelated_bot_is_silent() -> None:
    """只屏蔽了某个无关爬虫，不该报「被屏蔽收录」。"""
    assert "noindex.header" not in _codes([_page(HOME, x_robots_tag="ahrefsbot: noindex")])


def test_noindex_header_on_error_page_is_correct_config() -> None:
    """错误页带 noindex 是正确做法（与 noindex.present 同口径）。"""
    pages = [_page("https://demo.test/missing", status=404, x_robots_tag="noindex")]
    assert "noindex.header" not in _codes(pages)


def test_noindex_header_still_checked_on_304_pages() -> None:
    """⚠️ 增量扫描：全站 304 时页面级规则默认被跳过，响应头规则不能跟着跳过。

    304 只说明正文没变。CDN 上加一行 ``X-Robots-Tag: noindex``，
    正文一个字都不改，站点却会整批掉出索引——这时候「跳过」等于
    给出「昨天没问题、今天也没问题」的假结论。
    """
    page = _page(HOME, x_robots_tag="noindex")
    page.not_modified = True
    issues, _ = run_audit([page], "demo.test", [Market.BASE], {}, incremental=True)
    assert "noindex.header" in {i.code for i in issues}


def test_noindex_header_absent_is_not_noindex() -> None:
    assert "noindex.header" not in _codes([_page(HOME)])


# --------------------------------------------------------------------------
# sitemap.broken_url / sitemap.noindex_url
# --------------------------------------------------------------------------


def test_sitemap_broken_url_fires_for_member_404() -> None:
    pages = [_page(HOME), _page("https://demo.test/gone", status=404)]
    facts = {
        "sitemap_member_urls": ["demo.test/", "demo.test/gone"],
        "sitemap_sources": ["https://demo.test/sitemap.xml"],
    }
    issue = _issue(pages, "sitemap.broken_url", facts)
    assert issue.evidence["broken_count"] == 1
    assert issue.evidence["samples"][0]["status"] == 404


def test_sitemap_broken_url_silent_without_sitemap_facts() -> None:
    """没探测到 sitemap 时不能凭空报「sitemap 里有坏地址」。"""
    pages = [_page(HOME), _page("https://demo.test/gone", status=404)]
    assert "sitemap.broken_url" not in _codes(pages)


def test_sitemap_broken_url_ignores_urls_outside_sitemap() -> None:
    pages = [_page(HOME), _page("https://demo.test/gone", status=404)]
    facts = {"sitemap_member_urls": ["demo.test/"]}
    assert "sitemap.broken_url" not in _codes(pages, facts)


def test_sitemap_noindex_url_fires_for_meta_noindex_member() -> None:
    pages = [_page(HOME), _page("https://demo.test/draft", robots_meta="noindex")]
    facts = {"sitemap_member_urls": ["demo.test/", "demo.test/draft"]}
    issue = _issue(pages, "sitemap.noindex_url", facts)
    assert issue.evidence["noindex_in_sitemap_count"] == 1
    assert issue.evidence["samples"][0]["source"] == "meta"


def test_sitemap_noindex_url_detects_header_noindex() -> None:
    pages = [_page(HOME), _page("https://demo.test/draft", x_robots_tag="noindex")]
    facts = {"sitemap_member_urls": ["demo.test/draft"]}
    issue = _issue(pages, "sitemap.noindex_url", facts)
    assert issue.evidence["samples"][0]["source"] == "http_header"


def test_sitemap_noindex_url_silent_for_indexable_members() -> None:
    pages = [_page(HOME), _page("https://demo.test/post")]
    facts = {"sitemap_member_urls": ["demo.test/", "demo.test/post"]}
    assert "sitemap.noindex_url" not in _codes(pages, facts)
