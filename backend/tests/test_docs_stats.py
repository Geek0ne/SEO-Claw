"""README 里那些「看起来像宣传、其实是可核对的事实」的回归网。

## 为什么要有这组测试

README 宣传的能力一旦和代码对不上，用户装完跑一遍就会发现被骗。历史上
已经漂过两次：中英两份分别写着 657 和 618 个测试（实际早过了），覆盖率
徽标停在历史峰值 82%。**数字写在两个地方就一定会分叉**，所以这里不靠
人肉记得改，而是把每条宣称钉到代码的实数上：

- 表数与表名 → `Base.metadata.tables`
- REST 路径数 / 操作数 → `app.openapi()`
- 测试数（徽标 + 中英正文）→ pytest 自己的收集结果
- 中英两份必须给同一个数

跑不到的环境（比如只装了 wheel 的容器）里整组跳过，不硬失败——
这组测试的对象是仓库里的文档，文档不在就没得核对。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
README_ZH = ROOT / "README.md"
README_EN = ROOT / "README.en.md"
MANUAL = ROOT / "SEO-Claw-产品手册.md"

pytestmark = pytest.mark.skipif(
    not (README_ZH.exists() and README_EN.exists()),
    reason="仓库根目录没有中英两份 README（非源码检出环境），无可核对对象",
)


def _zh() -> str:
    return README_ZH.read_text(encoding="utf-8")


def _en() -> str:
    return README_EN.read_text(encoding="utf-8")


def test_table_claim_matches_models() -> None:
    """「13 张表：a / b / c…」必须与模型的表**一一对应**。

    只核对个数不够：漏一张、多一张、名字写旧了，个数都可能碰巧对。
    """
    from seoclaw.db import models as m

    declared = set(re.findall(r"`([a-z_]+)`", _zh().split("张表：", 1)[1].split("。", 1)[0]))
    actual = set(m.Base.metadata.tables)
    assert declared == actual, (
        f"README 多写了 {sorted(declared - actual)}；少写了 {sorted(actual - declared)}"
    )
    count = int(re.search(r"(\d+) 张表", _zh()).group(1))  # type: ignore[union-attr]
    assert count == len(actual), f"README 说 {count} 张表，模型里有 {len(actual)} 张"


def test_rest_api_claim_matches_openapi() -> None:
    """「30 个路径、38 个操作」钉到 `app.openapi()` 的实数。

    ⚠️ 「端点」这个词本身就不该用：一个路径下可以有 GET/POST 两个操作，
    数法不同结论不同。所以断言按 OpenAPI 的两个客观计数来。
    """
    from seoclaw.main import app

    spec = app.openapi()
    paths = len(spec["paths"])
    operations = sum(
        1 for item in spec["paths"].values() for verb in item if verb in
        ("get", "post", "put", "patch", "delete")
    )
    found = re.search(r"(\d+) 个路径、(\d+) 个操作", _zh())
    assert found, "README 里没有「N 个路径、M 个操作」这句，改了写法请同步改这条测试"
    assert (int(found.group(1)), int(found.group(2))) == (paths, operations), (
        f"README 说 {found.group(1)} 路径 / {found.group(2)} 操作，"
        f"OpenAPI 实数是 {paths} / {operations}"
    )


def test_test_count_is_the_same_number_everywhere() -> None:
    """徽标、中文正文、英文注释里的测试数必须是同一个数。

    真实用例数由 pytest 自己在收集阶段知道，这里用 `pytest_collection_modifyitems`
    太重，改为**只做内部一致性**：三处出现的数字彼此相等。与实跑是否吻合由
    四道闸里那条 `pytest -q` 负责（跑完就能看到 collected 数）。
    """
    zh = _zh()
    badge = int(re.search(r"tests-(\d+)", zh).group(1))  # type: ignore[union-attr]
    body = [int(n) for n in re.findall(r"(\d+) 个测试", zh)]
    en = [int(n) for n in re.findall(r"# (\d+) tests", _en())]
    assert body, "中文 README 正文没写测试数"
    assert en, "英文 README 没写测试数"
    assert all(n == badge for n in body), f"中文 README 内部不一致：徽标 {badge}，正文 {body}"
    assert all(n == badge for n in en), f"英文 README {en} 与徽标 {badge} 不一致"


def test_coverage_badge_tracks_the_prose() -> None:
    """覆盖率徽标和正文必须是同一个数（±0.5 容忍四舍五入）。

    曾经徽标停在 82%（历史峰值）而实测已经回落——把最好的一天当常态写
    在门面上传播得比文字快。
    """
    zh = _zh()
    badge = float(re.search(r"coverage-(\d+(?:\.\d+)?)", zh).group(1))  # type: ignore[union-attr]
    prose = re.search(r"覆盖率 (\d+(?:\.\d+)?)%", zh)
    assert prose, "中文 README 正文没写覆盖率"
    assert abs(badge - float(prose.group(1))) <= 0.5, (
        f"徽标 {badge}% 与正文 {prose.group(1)}% 对不上"
    )


def test_language_link_points_home() -> None:
    """中文版是默认门面，英文入口就叫 `English`；英文那份必须指回中文。"""
    assert "[English](README.en.md)" in _zh(), "英文入口链接写法变了（应显示为 English）"
    assert re.search(r"\[[^\]]+\]\(README\.md\)", _en()), "英文 README 没有指回中文版的链接"


#: 「包 / 条数（页面级 / 站点级）」表格行。README 与产品手册共用同一种写法：
#: ``| 🟢 `base` | 通用 | **29**（18 / 11） | 默认加载 |``
_PACK_ROW = re.compile(
    r"\|\s*[^|\n]*`(base|google|baidu|cnh_eco|geo)`[^|\n]*\|[^|\n]*\|"
    r"\s*\*\*(\d+)\*\*（(\d+)\s*/\s*(\d+)）"
)


def _registry_counts() -> dict[str, list[int]]:
    """按**规则所在的包**统计 [页面级, 站点级]。

    ⚠️ 不能按 ``Rule.market``：``geo`` 包的规则 market 字段是默认的 ``base``
    （``Market`` 枚举里没有 geo 这个值），靠「包」与加载方式隔离。
    按 market 统计会把 geo 的 4 条算进 base，得出 18 页面对 22 的假分叉。
    """
    from seoclaw.audit.engine import _registry_with_extras
    from seoclaw.models import Scope

    reg = _registry_with_extras(("geo",))
    actual: dict[str, list[int]] = {}
    for rule in reg._page_rules + reg._site_rules:
        module = type(rule).__module__
        pack = module.split(".rules.", 1)[1].split(".", 1)[0]
        slot = actual.setdefault(pack, [0, 0])
        slot[0 if rule.scope is Scope.PAGE else 1] += 1
    return actual


def _assert_pack_table(text: str, actual: dict[str, list[int]], label: str) -> None:
    rows = _PACK_ROW.findall(text)
    assert len(rows) == 5, (
        f"{label} 的规则表应有 5 个包，实际解析到 {len(rows)} 行（表结构改了？）"
    )
    for pack, total, page, site in rows:
        assert [int(page), int(site)] == actual.get(pack, [0, 0]), (
            f"{label} 写 {pack} 为 {page} 页面级 / {site} 站点级，"
            f"注册表实况是 {actual.get(pack, [0, 0])}"
        )
        assert int(total) == int(page) + int(site), f"{label}：{pack} 的合计 {total} != {page}+{site}"


def test_rule_count_table_matches_registry() -> None:
    """README 里那张「包 / 条数」表必须等于注册表实况。

    为什么单独立一条：规则数是这个项目**最容易被说过头**的数字，而它同时
    出现在 README 徽标区、规则覆盖表、`--market` 示例注释、产品手册四处。
    写四处就一定会分叉，且分叉之后没人知道该信哪个——用户 `seoclaw rules`
    数一遍就发现对不上。产品手册那份由下面一条用例单独钉。
    """
    actual = _registry_counts()
    text = _zh()
    _assert_pack_table(text, actual, "README")

    claimed_total = int(re.search(r"规则库共 (\d+) 条", text).group(1))  # type: ignore[union-attr]
    assert claimed_total == sum(v[0] + v[1] for v in actual.values()), (
        f"README 说共 {claimed_total} 条，注册表实数 {sum(v[0] + v[1] for v in actual.values())}"
    )


@pytest.mark.skipif(
    not MANUAL.exists(), reason="仓库根目录没有产品手册（非源码检出环境）"
)
def test_product_manual_matches_registry() -> None:
    """产品手册的规则数与规则表同样钉到注册表。

    这份文档曾经停在「11 条规则」——代码到了 43 条它还在 11，价格、表数、
    导出格式也全是另一套。文档一旦没人核，就会变成一份**看起来权威的错资料**，
    比没有更糟。所以把它纳入与 README 同一张回归网，而不是靠下次再人肉发现。
    """
    text = MANUAL.read_text(encoding="utf-8")
    actual = _registry_counts()
    _assert_pack_table(text, actual, "产品手册")

    found = re.search(r"规则引擎（(\d+) 条", text)
    assert found, "产品手册里没有「规则引擎（N 条」这句，改了写法请同步改这条测试"
    assert int(found.group(1)) == sum(v[0] + v[1] for v in actual.values()), (
        f"产品手册说 {found.group(1)} 条，注册表实数 {sum(v[0] + v[1] for v in actual.values())}"
    )


def test_api_version_matches_pyproject() -> None:
    """对外报的版本号（/docs、/openapi.json）必须与 pyproject 一致。

    这三处曾经各说各话：``pyproject`` 与 ``seoclaw.__version__`` 是 0.2.0，
    而 ``FastAPI(version="0.1.0")`` 把 0.1.0 写死在里面。用户按手册对版本
    会对不上，而且这种漂移没有任何报错——只有人去看 /docs 才会发现。
    """
    from seoclaw import __version__
    from seoclaw.main import app

    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    declared = re.search(r'^version = "([^"]+)"', text, re.M)
    assert declared, "pyproject 里没有 version 字段"
    assert app.version == __version__ == declared.group(1), (
        f"版本号不一致：/docs={app.version}，包={__version__}，pyproject={declared.group(1)}"
    )
