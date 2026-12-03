"""收录信号与引用健康的回归网（2026-12 新增的 6 条）。

覆盖两类真实故障：
  1. **信号指错地方**：多 canonical、canonical 链、meta refresh 伪跳转；
  2. **本该被发现的资源没被收录**：PDF 的 X-Robots-Tag、hreflang 单向声明、外链失效。

每条都配 silent 用例——这几条规则的共同风险是「看到一点就报」：
一个定时刷新的页面、一个 403 的 WAF、一个只抓到一方的 hreflang 页面，
都不该被报成问题。
"""

from __future__ import annotations

from seoclaw.audit.engine import run_audit
from seoclaw.extract import extract_page
from seoclaw.models import (
    Issue,
    LinkKind,
    LinkRef,
    Market,
    Page,
    Severity,
)

_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><title>一个长度足够的正常页面标题用于测试</title>
<meta name="description" content="这是用于测试的页面描述，长度足够覆盖规则阈值。">
</head><body><h1>页面主标题</h1><p>正文内容。</p></body></html>"""


def _page(url: str, html: str = _HTML, *, status: int = 200) -> Page:
    return extract_page(url, html, status_code=status, final_url=url)


def _issues(pages: list[Page], facts: dict | None = None, markets=None) -> list[Issue]:
    out, _ctx = run_audit(pages, "demo.test", markets or [Market.BASE], facts)
    return out


def _code(pages: list[Page], code: str, facts: dict | None = None, markets=None):
    found = [i for i in _issues(pages, facts, markets) if i.code == code]
    assert found, f"没有报出 {code}，实际：{sorted({i.code for i in _issues(pages, facts, markets)})}"
    return found[0]


# --------------------------------------------------------------------------
# canonical.multiple
# --------------------------------------------------------------------------


def test_canonical_multiple_fires_for_two_distinct_targets() -> None:
    html = _HTML.replace(
        "</head>",
        '<link rel="canonical" href="https://demo.test/a">'
        '<link rel="canonical" href="https://demo.test/b"></head>',
    )
    page = _page("https://demo.test/p", html)
    assert page.canonical_count == 2
    issue = _code([page], "canonical.multiple")
    assert issue.severity == Severity.HIGH


def test_canonical_multiple_silent_for_duplicate_same_href() -> None:
    """同一地址重复输出两遍不算问题——大量 CMS 都这么干，没有歧义。"""
    dup = '<link rel="canonical" href="https://demo.test/p">'
    html = _HTML.replace("</head>", dup + dup + "</head>")
    page = _page("https://demo.test/p", html)
    assert page.canonical_count == 1
    assert not [i for i in _issues([page]) if i.code == "canonical.multiple"]


# --------------------------------------------------------------------------
# canonical.not_terminal
# --------------------------------------------------------------------------


def test_canonical_not_terminal_fires_when_target_redirects() -> None:
    src = _page(
        "https://demo.test/p",
        _HTML.replace(
            "</head>",
            '<link rel="canonical" href="https://demo.test/old"></head>',
        ),
    )
    target = _page("https://demo.test/old")
    target.final_url = "https://demo.test/new"
    target.redirect_chain = ["https://demo.test/old", "https://demo.test/new"]
    target.redirect_status = [301]
    issue = _code([src, target], "canonical.not_terminal")
    assert "redirects" in issue.evidence["reasons"]


def test_canonical_not_terminal_fires_when_target_chains() -> None:
    src = _page(
        "https://demo.test/p",
        _HTML.replace(
            "</head>",
            '<link rel="canonical" href="https://demo.test/b"></head>',
        ),
    )
    mid = _page(
        "https://demo.test/b",
        _HTML.replace(
            "</head>",
            '<link rel="canonical" href="https://demo.test/c"></head>',
        ),
    )
    issue = _code([src, mid], "canonical.not_terminal")
    assert "chains" in issue.evidence["reasons"]


def test_canonical_not_terminal_silent_when_target_is_terminal() -> None:
    src = _page(
        "https://demo.test/p",
        _HTML.replace(
            "</head>",
            '<link rel="canonical" href="https://demo.test/b"></head>',
        ),
    )
    target = _page("https://demo.test/b")
    assert not [
        i for i in _issues([src, target]) if i.code == "canonical.not_terminal"
    ]


def test_canonical_not_terminal_silent_when_target_not_crawled() -> None:
    """目标没抓到 → 无从判断，不能报。"""
    src = _page(
        "https://demo.test/p",
        _HTML.replace(
            "</head>",
            '<link rel="canonical" href="https://demo.test/never-crawled"></head>',
        ),
    )
    assert not [
        i for i in _issues([src]) if i.code == "canonical.not_terminal"
    ]


# --------------------------------------------------------------------------
# redirect.meta_refresh
# --------------------------------------------------------------------------


def test_meta_refresh_fires_when_target_differs() -> None:
    html = _HTML.replace(
        "</head>",
        '<meta http-equiv="refresh" content="0; url=/new"></head>',
    )
    page = _page("https://demo.test/old", html)
    assert page.meta_refresh_url == "https://demo.test/new"
    issue = _code([page], "redirect.meta_refresh")
    assert issue.severity == Severity.MEDIUM


def test_meta_refresh_silent_for_self_reload() -> None:
    """content="30" 定时刷新本页（监控面板）不是跳转，不报。"""
    html = _HTML.replace("</head>", '<meta http-equiv="refresh" content="30"></head>')
    page = _page("https://demo.test/dash", html)
    assert not [i for i in _issues([page]) if i.code == "redirect.meta_refresh"]


# --------------------------------------------------------------------------
# noindex.non_html
# --------------------------------------------------------------------------


def test_non_html_noindex_fires_for_pdf() -> None:
    pdf = Page(
        url="https://demo.test/whitepaper.pdf",
        status_code=200,
        content_type="application/pdf",
        is_html=False,
        x_robots_tag="noindex",
    )
    issue = _code([pdf, _page("https://demo.test/")], "noindex.non_html")
    assert issue.evidence["count"] == 1


def test_non_html_noindex_silent_for_html_page() -> None:
    """HTML 页的 noindex 由 noindex.header / noindex.present 负责，不在这里重复。"""
    page = _page("https://demo.test/")
    page.x_robots_tag = "noindex"
    assert not [i for i in _issues([page]) if i.code == "noindex.non_html"]


# --------------------------------------------------------------------------
# link.external_broken
# --------------------------------------------------------------------------


def _with_external(url: str, href: str) -> Page:
    p = _page(url)
    p.links = [LinkRef(href=href, anchor="引用", kind=LinkKind.EXTERNAL)]
    p.external_link_count = 1
    return p


def test_external_broken_fires_with_probe_facts() -> None:
    src = _with_external("https://demo.test/post", "https://other.test/source")
    facts = {"external_link_status": {"other.test/source": 404}}
    issue = _code([src], "link.external_broken", facts)
    assert issue.evidence["broken_count"] == 1
    assert issue.evidence["samples"][0]["status"] == 404


def test_external_broken_silent_without_probe() -> None:
    """没开 --check-external 就没有回访数据：沉默，而不是报 0 条。"""
    src = _with_external("https://demo.test/post", "https://other.test/source")
    assert not [i for i in _issues([src]) if i.code == "link.external_broken"]


def test_external_broken_ignores_waf_and_rate_limit() -> None:
    """只有 404/410 是「地址没了」；其余 4xx 证明的是「这次请求被拒绝」。

    403 是 WAF，429 是限流，451 是区域性法律屏蔽（LinkedIn 实测会回 451，
    但用户在自己国家能正常打开）。把这些报成死链，用户会去删有效引用。
    """
    src = _with_external("https://demo.test/post", "https://other.test/source")
    for status in (400, 401, 403, 405, 429, 451, 408):
        facts = {"external_link_status": {"other.test/source": status}}
        assert not [
            i for i in _issues([src], facts) if i.code == "link.external_broken"
        ], f"状态码 {status} 被误判成死链"


# --------------------------------------------------------------------------
# hreflang.return_link_missing
# --------------------------------------------------------------------------


def _with_hreflang(url: str, pairs: list[tuple[str, str]]) -> Page:
    p = _page(url)
    p.hreflang = pairs
    return p


def test_hreflang_return_link_missing_fires() -> None:
    """A 声明了 B，B 却没回指 A —— GSC 的「缺少返回链接」。"""
    a = _with_hreflang(
        "https://demo.test/zh/", [("zh-CN", "https://demo.test/zh/"), ("en", "https://demo.test/")]
    )
    b = _with_hreflang("https://demo.test/", [("en", "https://demo.test/")])
    issue = _code([a, b], "hreflang.return_link_missing", markets=[Market.GOOGLE])
    assert "https://demo.test/zh/" in issue.evidence["declared_by"]


def test_hreflang_return_link_silent_when_bidirectional() -> None:
    a = _with_hreflang(
        "https://demo.test/zh/", [("zh-CN", "https://demo.test/zh/"), ("en", "https://demo.test/")]
    )
    b = _with_hreflang(
        "https://demo.test/", [("en", "https://demo.test/"), ("zh-CN", "https://demo.test/zh/")]
    )
    assert not [
        i
        for i in _issues([a, b], markets=[Market.GOOGLE])
        if i.code == "hreflang.return_link_missing"
    ]


def test_hreflang_return_link_silent_when_counterpart_not_crawled() -> None:
    """只抓到单页时没有任何「对方声明了我」的证据，不能报。"""
    b = _with_hreflang("https://demo.test/", [("en", "https://demo.test/")])
    assert not [
        i
        for i in _issues([b], markets=[Market.GOOGLE])
        if i.code == "hreflang.return_link_missing"
    ]
