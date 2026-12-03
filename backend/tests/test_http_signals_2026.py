"""HTTP 层事实的采集：响应头与重定向链。

为什么单独测这一层：这两类事实**在 HTML 里根本不存在**。提取层
（``extract_page``）再完美也拿不到，只能在 ``_fetch`` 里从
``httpx.Response`` 上抄下来。抄漏了，上层规则写得再对也是死规则——
``og_image_status`` 就是这么空转过一整轮的（规则一直在读，全库零写入）。

所以这里测的是「管道通不通」，不是「规则对不对」。
"""

from __future__ import annotations

import httpx

from seoclaw.crawler import CrawlConfig, Crawler, _redirect_chain, _x_robots_tag
from seoclaw.models import Page

_HTML = b"""<!DOCTYPE html>
<html lang="en"><head><title>a page title long enough</title></head>
<body><h1>h</h1><p>content</p></body></html>"""


def _crawler(handler) -> Crawler:
    c = Crawler(CrawlConfig(max_pages=10, respect_robots=False, jitter=0.0))
    c.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    return c


def test_redirect_chain_is_captured_from_history() -> None:
    """301 一跳后：final_url 是终点，redirect_chain 记下起点与终点。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/old":
            return httpx.Response(301, headers={"location": "https://x.test/new"})
        return httpx.Response(
            200, headers={"content-type": "text/html"}, content=_HTML
        )

    c = _crawler(handler)
    try:
        page = c._fetch("https://x.test/old", depth=0, discovered_from=None)
    finally:
        c.close()
    assert page is not None
    assert page.final_url == "https://x.test/new"
    assert page.redirect_chain == ["https://x.test/old", "https://x.test/new"]
    # 状态码必须一起记：301 是「地址换了」，302 是「先登录再说」，
    # 规则层靠它决定该不该建议用户改链接。
    assert page.redirect_status == [301]


def test_temporary_redirect_status_is_recorded() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/comment":
            return httpx.Response(302, headers={"location": "https://x.test/login"})
        return httpx.Response(200, headers={"content-type": "text/html"}, content=_HTML)

    c = _crawler(handler)
    try:
        page = c._fetch("https://x.test/comment", depth=0, discovered_from=None)
    finally:
        c.close()
    assert page is not None and page.redirect_status == [302]


def test_no_redirect_means_empty_chain() -> None:
    """没跳转就是空列表，而不是 [url]——空列表是「确定一跳没跳」。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, content=_HTML)

    c = _crawler(handler)
    try:
        page = c._fetch("https://x.test/a", depth=0, discovered_from=None)
    finally:
        c.close()
    assert page is not None and page.redirect_chain == []
    assert page.redirect_status == []


def test_x_robots_tag_is_read_from_response_headers() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html", "x-robots-tag": "noindex"},
            content=_HTML,
        )

    c = _crawler(handler)
    try:
        page = c._fetch("https://x.test/a", depth=0, discovered_from=None)
    finally:
        c.close()
    assert page is not None and page.x_robots_tag == "noindex"


def test_missing_x_robots_tag_stays_none() -> None:
    """没发这个头必须留 None，不能留空串——规则靠 None 区分「没拿到」。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, content=_HTML)

    c = _crawler(handler)
    try:
        page = c._fetch("https://x.test/a", depth=0, discovered_from=None)
    finally:
        c.close()
    assert page is not None and page.x_robots_tag is None


def test_multiple_x_robots_tag_headers_are_all_kept() -> None:
    """该头可以出现多次（全局一条 + 针对 googlebot 一条），不能只看第一条。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers=[
                ("content-type", "text/html"),
                ("x-robots-tag", "noarchive"),
                ("x-robots-tag", "googlebot: noindex"),
            ],
            content=_HTML,
        )

    c = _crawler(handler)
    try:
        page = c._fetch("https://x.test/a", depth=0, discovered_from=None)
    finally:
        c.close()
    assert page is not None
    assert page.x_robots_tag is not None
    assert "noarchive" in page.x_robots_tag
    assert "googlebot: noindex" in page.x_robots_tag


def test_304_keeps_previous_x_robots_tag() -> None:
    """增量扫描：服务器回 304 且没重发头时，不能把上一轮的结论抹成 None。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(304, headers={"etag": '"abc"'})

    c = _crawler(handler)
    c.incremental = True
    c.prior["https://x.test/a"] = Page(
        url="https://x.test/a",
        status_code=200,
        is_html=True,
        etag='"abc"',
        x_robots_tag="noindex",
    )
    try:
        page = c._fetch("https://x.test/a", depth=0, discovered_from=None)
    finally:
        c.close()
    assert page is not None and page.not_modified
    assert page.x_robots_tag == "noindex"


def test_helpers_are_pure_and_obvious() -> None:
    """两个小工具的直接断言：链尾补终点、空头返回 None。"""
    resp = httpx.Response(
        200, headers={"x-robots-tag": "noindex"}, request=httpx.Request("GET", "https://a.b/")
    )
    assert _x_robots_tag(resp) == "noindex"
    assert _x_robots_tag(httpx.Response(200)) is None
    assert _redirect_chain(httpx.Response(200)) == []


def test_oversized_html_is_cut_off_while_streaming() -> None:
    """超过体积上限的 HTML 必须标 too_large，而不是先下完再判。

    以前是 `client.get` → 整个响应进内存 → 再比 max_html_bytes。内链指向
    500MB 的页面时，这道「防超大文件」的闸本身成了 OOM 入口。
    """
    body = b"<html><body>" + b"x" * 2000 + b"</body></html>"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, content=body)

    c = Crawler(CrawlConfig(max_html_bytes=200, respect_robots=False, jitter=0.0))
    c.client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        page = c._fetch("https://x.test/big", depth=0, discovered_from=None)
    finally:
        c.close()
    assert page is not None
    assert page.error == "too_large"
    assert page.is_html is False


def test_non_html_body_is_not_downloaded_or_judged_too_large() -> None:
    """PDF/图片不参与解析，不该被当「超大 HTML」，也不该读正文。"""
    pdf = b"%PDF-1.7\n" + b"0" * 5000

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "application/pdf"}, content=pdf
        )

    c = Crawler(CrawlConfig(max_html_bytes=200, respect_robots=False, jitter=0.0))
    c.client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        page = c._fetch("https://x.test/a.pdf", depth=0, discovered_from=None)
    finally:
        c.close()
    assert page is not None
    assert page.error is None
    assert page.is_html is False
