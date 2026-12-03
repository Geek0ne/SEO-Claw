"""收录信号的「终点一致性」：canonical 链、多 canonical、meta refresh、非 HTML 屏蔽。

这些问题的共同点：页面**本身看起来没问题**，但它给出的信号指错了地方。
搜索引擎拿到的是「A 说自己是 B、B 又说自己是 C」这种半截话，于是要么
自己挑一个（挑错就是收录错页），要么干脆都不信（该收录的不收录）。

判据一律只基于**已抓到的页面**：``ctx.pages_by_url`` 里没有的目标不猜。
没抓到的地址既不能证明它对、也不能证明它错。
"""

from __future__ import annotations

from typing import Iterable

from ....models import Issue, Page, Scope, Severity
from ....util import normalize_url
from ...engine import Rule, RuleContext, default_registry

reg = default_registry()


@reg.register
class CanonicalMultiple(Rule):
    code = "canonical.multiple"
    severity = Severity.HIGH
    title = "页面声明了多个不同的 canonical"
    description = (
        "同一页出现两个以上**不同**的 canonical 地址。搜索引擎无法判断哪个是"
        "权威版本，通常两个都不采信——你等于没有声明 canonical，重复内容问题"
        "原样存在。常见成因是模板/组件各自输出了一遍 canonical，或改版时新旧"
        "两套模板同时生效。"
    )
    fix_hint = "只保留一个 canonical，指向本页的规范地址；删掉其余（含由组件重复输出的）。"
    fix_example = '<link rel="canonical" href="https://example.com/product/123">'
    # 重复输出**同一个** canonical 不算：大量 CMS 会这样，没有歧义。
    # 提取层已按去重后的地址数计数（canonical_count）。

    def check(self, page: Page, ctx: RuleContext) -> Iterable[Issue]:
        if page.status_code != 200 or page.canonical_count <= 1:
            return
        yield self._issue(
            page,
            {
                "canonical_count": page.canonical_count,
                "first_canonical": page.canonical,
                "note": "只统计地址不同的 canonical；同一个地址重复输出不算",
            },
        )


@reg.register
class CanonicalNotTerminal(Rule):
    code = "canonical.not_terminal"
    severity = Severity.MEDIUM
    title = "canonical 指向的地址还不是终点"
    description = (
        "本页的 canonical 指向一个**又会跳转**、或**自己又 canonical 到别处**的地址。"
        "搜索引擎会继续沿着这条链走：多跳一次就多一层抓取成本，链越长中途断掉"
        "（某一跳变 404）的概率越高；而 canonical 链本身也常被搜索引擎直接忽略。"
    )
    fix_hint = (
        "把 canonical 直接写成最终地址：目标若 301，就写 301 后的地址；"
        "目标若自己也 canonical 到 C，就写 C。一句话——canonical 必须一步到位。"
    )

    def check(self, page: Page, ctx: RuleContext) -> Iterable[Issue]:
        if page.status_code != 200 or not page.canonical:
            return
        target = ctx.pages_by_url.get(normalize_url(page.canonical))
        # 目标没抓到 / 抓失败：无从判断，沉默（目标 404 由 canonical.conflict
        # 的回访状态负责，不在这里重复报）。
        if target is None or target.status_code != 200:
            return

        reasons: list[str] = []
        if target.redirect_chain:
            reasons.append("redirects")
        target_canonical = target.canonical
        if target_canonical:
            end = normalize_url(target.final_url or target.url)
            if normalize_url(target_canonical) not in (end, normalize_url(target.url)):
                reasons.append("chains")
        if not reasons:
            return

        explain_parts = []
        if "redirects" in reasons:
            explain_parts.append("目标会跳转")
        if "chains" in reasons:
            explain_parts.append("目标自己也 canonical 到别处")
        yield self._issue(
            page,
            {
                "canonical": page.canonical,
                "target_url": target.url,
                "target_final_url": target.final_url,
                "target_canonical": target_canonical,
                "reasons": reasons,
                "explain": "；".join(explain_parts),
            },
        )


@reg.register
class MetaRefreshRedirect(Rule):
    code = "redirect.meta_refresh"
    severity = Severity.MEDIUM
    title = "页面用 meta refresh 做跳转"
    description = (
        "``<meta http-equiv=\"refresh\">`` 是浏览器层的伪跳转：用户会看到页面闪一下，"
        "搜索引擎虽然能识别，但权重传递与抓取效率都不如 301；延迟大于 0 时"
        "体验更差（用户盯着一个即将消失的页面）。常见于老站改版、域名迁移后的"
        "临时过渡页，一放就是几年。"
    )
    fix_hint = (
        "在服务端配 301（nginx / CDN / 应用路由），把 meta refresh 页面下线。"
        "如果只是想定时刷新本页（如监控面板），本条不适用——那不会跳走。"
    )
    fix_example = "# nginx\nlocation = /old { return 301 /new; }"

    def check(self, page: Page, ctx: RuleContext) -> Iterable[Issue]:
        if page.status_code != 200 or not page.meta_refresh_url:
            return
        # 刷新的是自己（content="30" 定时重载）→ 不是跳转，不报。
        if normalize_url(page.meta_refresh_url) == normalize_url(page.url):
            return
        yield self._issue(
            page,
            {
                "target_url": page.meta_refresh_url,
                "delay_seconds": page.meta_refresh_delay,
                "note": "延迟 0 秒也仍是伪跳转；真正的 301 才对搜索引擎友好",
            },
        )


@reg.register
class NonHtmlNoindex(Rule):
    code = "noindex.non_html"
    severity = Severity.INFO
    scope = Scope.SITE
    title = "非 HTML 资源被响应头 noindex"
    description = (
        "PDF / 文档等非 HTML 资源带 ``X-Robots-Tag: noindex``。这类资源没有 "
        "<meta> 可写，屏蔽只能靠响应头，因此很难在站点后台发现。"
        "若你希望这些文档能被搜到（白皮书、产品手册、报告），它们现在不会被收录。"
    )
    fix_hint = (
        "确认是有意屏蔽还是误配：有意 → 保持现状（本条可标「已知晓」）；"
        "误配 → 在 nginx / CDN 上按路径移除 X-Robots-Tag。"
    )

    def check(self, page: Page, ctx: RuleContext) -> Iterable[Issue]:
        offenders = [
            {
                "url": p.url,
                "content_type": p.content_type,
                "x_robots_tag": p.x_robots_tag,
            }
            for p in ctx.all_pages
            if not p.is_html
            and p.status_code < 400
            and p.x_robots_tag
            and "noindex" in p.x_robots_tag.lower()
        ]
        if not offenders:
            return
        yield self._site_issue(
            ctx,
            {
                "count": len(offenders),
                "samples": offenders[:20],
                "note": "只统计本次抓到的非 HTML 资源；没抓到的无从判断",
            },
        )
