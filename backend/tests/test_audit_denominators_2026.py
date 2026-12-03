"""审计口径的回归网：入链计数与覆盖率分母。

这两处都不产出「新规则」，但决定了**已有规则说不说话**，错一次的代价
比少一条规则大得多：

  - 入链 key 不归一化 → 明明有内链的页面被报成孤岛页（HIGH 假问题）；
  - 覆盖率分子把失败页算进去 → 一页没抓到时站点级规则照常开口。

两条都直接违背「宁可漏报，不报假问题」。用例按「先构造出会误报的形状，
再证明它不再误报」写。
"""

from __future__ import annotations

from seoclaw.audit.engine import build_context, run_audit
from seoclaw.extract import extract_page
from seoclaw.models import LinkKind, LinkRef, Market

_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><title>一个长度足够的正常页面标题用于测试</title>
<meta name="description" content="这是用于测试的页面描述，长度足够覆盖规则阈值。">
</head><body><h1>页面主标题</h1><p>正文内容。</p></body></html>"""


def _page(url: str, links: tuple[str, ...] = (), status: int = 200):
    p = extract_page(url, _HTML, status_code=status, final_url=url)
    p.links = [
        LinkRef(href=href, anchor="锚文本", kind=LinkKind.INTERNAL) for href in links
    ]
    p.internal_link_count = len(p.links)
    return p


def _site(link_to_target: str, pages: int = 24) -> list:
    """首页链向其余页面；目标页 /a 用 ``link_to_target`` 这种写法链过去。"""
    home = _page(
        "https://example.com/",
        links=tuple(f"https://example.com/p{i}" for i in range(pages - 2))
        + (link_to_target,),
    )
    rest = [_page(f"https://example.com/p{i}") for i in range(pages - 2)]
    target = _page("https://example.com/a")
    # 让首页也有入链，避免它自己成为干扰样本
    rest.append(_page("https://example.com/about", links=("https://example.com/",)))
    return [home, *rest, target]


def test_inbound_counts_www_variant_as_link() -> None:
    """⚠️ 实测过的假问题形状：链接写 www、页面是裸域。

    旧实现里 inbound_links 的 key 是原始 href，规则侧用 page.url 查，
    于是「有 1 条内链」被读成 0，孤岛页规则报 HIGH。
    """
    pages = _site("https://www.example.com/a")
    issues, _ = run_audit(pages, "example.com", [Market.BASE])
    orphan = [i for i in issues if i.code == "orphan.page"]
    assert orphan, "构造的语料里首页确实没有入链，应有孤岛页结论"
    assert "https://example.com/a" not in orphan[0].evidence["sample_urls"], (
        "带 www 的内链没有被算到裸域页面上"
    )


def test_inbound_counts_utm_variant_as_link() -> None:
    """链接带跟踪参数时同样应计入——归一化会剥掉 utm。"""
    pages = _site("https://example.com/a?utm_source=newsletter")
    issues, _ = run_audit(pages, "example.com", [Market.BASE])
    orphan = [i for i in issues if i.code == "orphan.page"]
    assert orphan
    assert "https://example.com/a" not in orphan[0].evidence["sample_urls"]


def test_inbound_for_merges_url_and_final_url() -> None:
    """链接分别写在 url 形态与 final_url 形态上时，入链数应相加而不是各算一次。"""
    target = _page("https://example.com/a")
    target.final_url = "https://example.com/a/"  # 服务器重定向到带斜杠版本
    src1 = _page("https://example.com/x", links=("https://example.com/a",))
    src2 = _page("https://example.com/y", links=("https://example.com/a/",))
    ctx = build_context("example.com", [target, src1, src2])
    assert ctx.inbound_for(target) == 2


def test_coverage_ignores_failed_pages() -> None:
    """30 页里 25 页是 429 → 覆盖率 5/30，站点级规则必须沉默。"""
    pages = [_page(f"https://example.com/p{i}") for i in range(5)]
    pages += [_page(f"https://example.com/x{i}", status=429) for i in range(25)]
    facts = {"pages_ok": 5, "discovered_count": 30}
    issues, ctx = run_audit(pages, "example.com", [Market.BASE], facts)
    assert ctx.crawled == 5
    assert not ctx.has_enough_data()
    assert "orphan.page" not in {i.code for i in issues}


def test_zero_success_pages_does_not_look_like_full_coverage() -> None:
    """⚠️ 0 是有效值：旧写法 ``pages_ok or len(pages)`` 会把 0 当成缺键。"""
    pages = [_page(f"https://example.com/p{i}", status=403) for i in range(30)]
    facts = {"pages_ok": 0, "discovered_count": 30}
    _issues, ctx = run_audit(pages, "example.com", [Market.BASE], facts)
    assert ctx.crawled == 0
    assert ctx.coverage == 0.0
    assert not ctx.has_enough_data()
