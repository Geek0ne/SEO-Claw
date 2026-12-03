"""测试全局夹具。

目前只有一件事：让 **RFC 保留的测试域名**（``.test`` / ``.example`` /
``.invalid`` / ``localhost``）跳过 SSRF 的 DNS 解析，其余目标照常受检。

为什么需要这一层：扫描入口现在统一走 ``scan_service.validate_target``
（黑名单 + 协议/端口/字面 IP/DNS 解析）。而测试里的站点名是 ``demo.test``
这类**故意不解析**的域名，不跳过就会在「建站 → 扫描」的用例里全被 400 拦掉。

为什么只放行保留 TLD，而不是整个关掉守卫：``.test`` / ``.example`` 由
RFC 2606 / 6761 保留，公网根区不存在这些后缀，攻击者无法拿它们指向内网。
放行它们不影响任何真实目标；任何真实域名仍会走完整校验，所以
「扫描内网地址被拒」这类回归仍能在测试里覆盖。

⚠️ 不要在 conftest 顶层 import seoclaw：测试模块在文件头设
``SEO_CLAW_DATABASE_URL``，早于它 import 会把引擎缓存到默认库。
所有 seoclaw 导入都放在夹具体内（此时模块已完成导入）。
"""

from __future__ import annotations

from urllib.parse import urlparse

import pytest

#: RFC 2606 / 6761 保留的测试后缀。公网根区不存在，无法指向内网。
_RESERVED_SUFFIXES = (".test", ".example", ".invalid", ".localhost")


@pytest.fixture(autouse=True)
def _reserved_test_domains_skip_ssrf(monkeypatch):
    from seoclaw.api import scan_service

    real = scan_service.validate_target

    def _fake(url: str) -> None:
        host = (urlparse(url).hostname or "").lower().rstrip(".")
        if host == "localhost" or host.endswith(_RESERVED_SUFFIXES):
            return
        real(url)

    monkeypatch.setattr(scan_service, "validate_target", _fake)
