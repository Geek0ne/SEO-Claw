"""扫描编排：把同步爬虫 + 异步落库接起来。

两处必须处理的不对称：

1. **Crawler 是同步的，db 层是异步的**。FastAPI 事件循环里直接调
   ``crawler.crawl()`` 会阻塞整个服务——一次扫描几十秒，期间所有请求
   都排队。所以同步抓取一律丢线程池（``asyncio.to_thread``）。

2. **ORM 字段名与应用层不同**（``meta_desc`` vs ``meta_description``、
   ``links_json`` vs ``links``）。映射集中在这里，不散落到路由里。
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional, Sequence

from ..audit.engine import run_audit
from ..crawler import CrawlConfig, Crawler
from ..db import repository as repo
from ..db.models import JobStatus as DbJobStatus
from ..models import Issue, Market, Page
from ..scoring import score
from ..util import domain_of

log = logging.getLogger(__name__)


def _page_to_row(p: Page) -> dict[str, Any]:
    """应用层 Page → ORM ``pages`` 表字段。

    ⚠️ 字段名刻意不与模型同名（``meta_desc`` / ``links_json``）：那是 ORM
    建表时就定下的，改名要配迁移，而这里只是写入侧映射。
    """
    return {
        "final_url": p.final_url,
        "status_code": p.status_code,
        "content_type": p.content_type,
        "depth": p.depth,
        "discovered_from": p.discovered_from,
        "title": p.title,
        "meta_desc": p.meta_description,
        "canonical": p.canonical,
        "robots_meta": p.robots_meta,
        # ⚠️ ORM 的 h1 是 Text 列（单个字符串），不是 JSON 列。
        # 直接塞 list 会在 flush 时报
        # `sqlite3.ProgrammingError: type 'list' is not supported`，
        # 而且报错被 PendingRollbackError 包一层，看起来像「会话坏了」，
        # 真实原因藏在 "Original exception was" 那行里。用换行分隔。
        "h1": "\n".join(p.h1) if p.h1 else None,
        "text": p.text,
        "word_count": p.word_count,
        "content_hash": p.content_hash,
        # links_json 是 JSON 列，但声明类型是 dict（default=dict）。
        # 包一层 {"links": [...]}：既能原样读回，也不改变列的既有语义。
        "links_json": {"links": [lk.model_dump(mode="json") for lk in p.links]},
        "error": p.error,
        "fetched_at": p.fetched_at or datetime.now(timezone.utc),
    }


def _issue_to_row(i: Issue, *, job_id: int, page_id: Optional[int] = None) -> dict[str, Any]:
    return {
        "code": i.code,
        "severity": i.severity.value,
        "market": i.market.value,
        "scope": i.scope.value,
        "url": i.url,
        "page_id": page_id,
        "job_id": job_id,
        "title": i.title,
        "description": i.description,
        "fix_hint": i.fix_hint,
        "fix_example": i.fix_example,
        "evidence": i.evidence,
    }


def _issue_to_dict(i: Issue, affected: int = 1) -> dict[str, Any]:
    """给前端/CLI 用的紧凑问题视图。

    ⚠️ 不要把 evidence 原样塞进去：sitemap.missing 那条会把 5 个探测路径
    全列出来，单条就能撑爆一屏 JSON。证据在 HTML 报告里按需展开。
    """
    return {
        "code": i.code,
        "severity": i.severity.value,
        "market": i.market.value,
        "scope": i.scope.value,
        "title": i.title,
        "description": i.description,
        "fix_hint": i.fix_hint,
        "fix_example": i.fix_example,
        "url": i.url,
        "affected_pages": affected,
    }


def _group_issues(issues: list[Issue], cap: int = 200) -> list[dict[str, Any]]:
    """按 fingerprint 聚成行动项。

    一条 Issue 记录 = 一个受影响页面；同根因的 300 条不该在界面上占 300 行。
    数量记在 ``affected_pages`` 上——用户要回答的是「一共多少页受影响」，
    拿不到这个数字的列表没法当行动清单用。
    """
    by_fp: dict[str, list[Issue]] = {}
    for i in issues:
        key = i.evidence.get("fingerprint") or f"{i.code}|{i.url or ''}"
        by_fp.setdefault(key, []).append(i)
    out: list[dict[str, Any]] = []
    for group in list(by_fp.values())[:cap]:
        out.append(_issue_to_dict(group[0], affected=len(group)))
    return out


def _crawl_and_audit(
    url: str,
    *,
    max_pages: int,
    max_depth: int,
    per_domain_rps: float,
    markets: list[str],
    incremental: bool,
    checkpoint_dir: Optional[str],
    respect_robots: bool,
    render_js: bool,
    extra_rule_packages: Sequence[str] = (),
) -> tuple[list[Page], dict[str, Any], float, int]:
    """同步部分：抓取 + 规则 + 评分。**只在这里用同步 API**，必须在线程池里跑。"""
    cfg = CrawlConfig(
        max_pages=max_pages,
        max_depth=max_depth,
        per_domain_rps=per_domain_rps,
        respect_robots=respect_robots,
        render_js=render_js,
    )
    from pathlib import Path

    ck = Path(checkpoint_dir) if checkpoint_dir else None
    started = time.monotonic()
    with Crawler(cfg, checkpoint_dir=ck) as crawler:
        crawler.incremental = incremental
        pages = crawler.crawl(url)
        discovered = getattr(crawler, "discovered_count", len(pages))

        # ⚠️ site facts 必须取自**抓过站的这只爬虫**。以前这里另起一只全新
        # Crawler 当“verifier”再喂给 _collect_site_facts —— 那只爬虫什么都没
        # 探过：sitemap_result 是 None、robots 从没被查过，collect 出来全是
        # 空值，sitemap/robots 类站点级规则在 Web 扫描里永远拿不到事实
        # （CLI 是就地取材的，两处口径分叉了很久）。
        from ..cli import _collect_site_facts

        site_facts = _collect_site_facts(crawler, pages)
        # ⚠️ 与 CLI 同口径（见 cli.cmd_scan 的同名逻辑）：hit_page_limit
        # 看的是「frontier 还有没有剩」，不是「本趗有没有打满上限」——
        # 分批跑站每趗都以打满收尾，旧口径会让站点级规则永远沉默。
        # （而且旧行为这里压根没赋这个键，比口径错更糟：永远缺席。）
        site_facts["hit_page_limit"] = bool(
            getattr(crawler, "aborted_reason", None)
            or not getattr(crawler, "frontier_drained", False)
        )

    site_facts["discovered_count"] = discovered
    ok_pages = [p for p in pages if p.status_code == 200 and not p.error]
    site_facts["pages_ok"] = len(ok_pages)
    site_facts["pages_failed"] = len(pages) - len(ok_pages)

    domain = _domain_of(url)
    issues, _ctx = run_audit(
        pages, domain, [Market(m) for m in markets], site_facts, incremental=incremental
    )
    return pages, {"issues": issues, "site_facts": site_facts}, time.monotonic() - started, discovered


def _domain_of(url: str) -> str:
    """兼容别名：口径已收口到 :func:`seoclaw.util.domain_of`。"""
    return domain_of(url)


class ScanRejected(ValueError):
    """目标未通过安全闸。消息可直接回给用户（不涉及内部细节）。"""


def validate_target(url: str) -> None:
    """扫描入口的唯一安全闸：黑名单 + SSRF（协议/端口/字面 IP/DNS 解析）。

    ⚠️ 为什么收口在这里而不是每个端点各写一遍：
    ``POST /sites/{id}/scan``、``PUT /schedule``（定时复扫会带着 URL 长期跑）、
    MCP 的 ``seo_audit_url`` 三条路都最终走到 ``run_scan``。逐个端点加，
    以后新增一个入口忘了加就是**静默越权**；加在入口处只有一处需要维护。

    守卫能力与残余风险见 ``web/guard.py`` 的模块注释（DNS rebinding 与
    重定向跳内网仍未堵死，上公网必须配 egress 网络策略）。
    """
    from urllib.parse import urlparse

    from ..web.guard import BlockedTarget, check_denied, resolve_and_check

    host = (urlparse(url).hostname or "").lower()
    try:
        check_denied(host)
        resolve_and_check(url)
    except BlockedTarget as exc:
        raise ScanRejected(str(exc)) from None


async def run_scan(
    session: Any,
    *,
    site_id: int,
    url: str,
    markets: list[str],
    max_pages: int = 100,
    max_depth: int = 6,
    per_domain_rps: float = 3.0,
    incremental: bool = False,
    checkpoint_dir: Optional[str] = None,
    respect_robots: bool = True,
    render_js: bool = False,
) -> dict[str, Any]:
    """跑一次扫描并落库。返回本次 job 的汇总。

    ``markets`` 可混入实验规则包名（目前只有 ``geo``）：包名会被拆出来
    经 ``extra_rule_packages`` 显式加载，不参与 Market 过滤。
    """
    # 安全闸放在最前面：先于建 job、先于任何抓取。
    validate_target(url)

    known = {m.value for m in Market}
    extra_packs = [m for m in markets if m not in known]
    markets = [m for m in markets if m in known] or ["base"]

    job = await repo.create_crawl_job(session, site_id)
    await repo.finish_job(session, job.id, status=DbJobStatus.RUNNING)

    try:
        pages, audit, elapsed, discovered = await asyncio.to_thread(
            _crawl_and_audit,
            url,
            max_pages=max_pages,
            max_depth=max_depth,
            per_domain_rps=per_domain_rps,
            markets=markets,
            incremental=incremental,
            checkpoint_dir=checkpoint_dir,
            respect_robots=respect_robots,
            render_js=render_js,
            extra_rule_packages=extra_packs,
        )

        issues = audit["issues"]
        site_facts = audit["site_facts"]
        ok_pages = [p for p in pages if p.status_code == 200 and not p.error]
        health, breakdown = score(issues, len(ok_pages), domain=_domain_of(url))

        # 页面按 url 建索引，落 issue 时回填 page_id（不必逐条再查库）
        page_ids: dict[str, int] = {}
        for p in pages:
            row = await repo.upsert_page(
                session, site_id, p.url, **_page_to_row(p)
            )
            page_ids[p.url] = row.page.id

        # ⚠️ 必须走 sync 而不是 save_issues：后者是无条件 INSERT，
        # 同一个站每重扫一次就多一整套重复行（实测 site1：job1=7 行 → job2=36 行），
        # 且用户标过「已修」的行原样留着 —— 「已修」按钮等于只能用一次。
        _sync_stats = await repo.sync_issues_for_scan(
            session,
            site_id,
            job_id=job.id,
            issues=(
                _issue_to_row(i, job_id=job.id, page_id=page_ids.get(i.url or ""))
                for i in issues
            ),
            # 本轮**真正重新检查过**的页面集合。同步入库据此判断「旧问题
            # 是不是真消失了」。
            #
            # ⚠️ 必须排除 not_modified 页 —— 这是我自己埋的雷：
            # 增量扫描里服务器回 304 的页**不重跑规则**（见 audit/engine
            # 的 _skip_page_rules），所以这轮扫不出它上面的任何问题。但
            # 它 status_code 仍是 200，照样落进 ok_pages。若把它算进范围，
            # sync_for_scan 会认为「本轮扫过且没问题」→ 自动标成已修好。
            # 用户根本没改任何东西，一开增量扫描就凭空「修好」一大批问题 ——
            # 这正是我在仓库注释里说过「绝不谎报」的那件事。
            scoped_urls={p.url for p in ok_pages if not p.not_modified},
        )
        # ⚠️ 同步统计不再丢弃：log.py 引进后这块直接进结构化日志。
        # auto_closed（「上轮还在、这轮没了」的自动收尾数）排障增量扫描
        # 误报时第一个要看的就是它。
        log.info(
            "问题同步完成 %s",
            _sync_stats,
            extra={"site_id": site_id, "job_id": job.id},
        )

        # ⚠️ 分数必须**跟着这一轮扫描**存进 crawl_jobs。issues 表是最新快照
        # ——上一轮的问题已被这一轮覆盖，事后再拿 issues 重算，算出来的
        # 不是那一轮的分数。分数是历史事实，要跟产生它的那次 job 一起存。
        await repo.finish_job(
            session,
            job.id,
            status=DbJobStatus.SUCCEEDED,
            url_count=discovered,
            pages_crawled=len(ok_pages),
            health_score=health,
            score_breakdown=breakdown,
        )

        # 计量。⚠️ ref_id 用 job.id —— 它就是幂等键：任务完成后的投递会重试，
        # 记两次就是重复计量，而**重复计量比漏计量严重得多**（用户为没花过
        # 的额度买单）。所以记录放在 finish_job 之后而不是之前：
        # 失败了整段回滚，重试时 job 还没完成，计量也就还没发生。
        await repo.record_usage(
            session,
            site_id,
            kind="pages_crawled",
            ref_id=job.id,
            quantity=len(ok_pages),
        )
        return {
            "job_id": job.id,
            "domain": _domain_of(url),
            "pages_crawled": len(ok_pages),
            "pages_discovered": discovered,
            "duration_seconds": round(elapsed, 1),
            "health_score": health,
            "score_breakdown": breakdown,
            "issue_count": len(issues),
            # ⚠️ 界面的问题列表全靠这个字段。以前这里只回 issue_count，
            # 前端去读 rep.issues 永远是 undefined —— 页面显示一个分数，
            # 下面列表永远空白，看着像「没问题」。这个字段不能省。
            "issues": _group_issues(issues),
            "top_actions": [i.code for i in _prioritize(issues, len(ok_pages))],
            "site_facts": site_facts,
        }
    except Exception as exc:  # noqa: BLE001 — job 状态必须落 failed，否则永远卡在 running
        await repo.finish_job(session, job.id, status=DbJobStatus.FAILED, error=str(exc)[:500])
        raise


def _prioritize(issues: list[Issue], total_pages: int) -> list[Issue]:
    from ..scoring import prioritize

    return prioritize(issues, total_pages)