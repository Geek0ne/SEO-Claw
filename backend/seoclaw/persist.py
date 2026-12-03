"""扫描结果落库：CLI 与 API 共用。

## 为什么要单独抽一层

实测发现（2026-10-02）：``app/cli.py`` 里落库调用 **0 处**，
而 ``app/api/scan_service.py`` 有 6 处。也就是说 **9 张表建好了、
Alembic 迁移也齐了，但 CLI 这条最常用的入口一次都没往库里写过**——
107 站校准期间跑的扫描，报告落成文件就散了；``rank_history`` 与
``keywords`` 两张表至今没有任何写入方。

修的时候不能简单地在 cli.py 里 ``from .api.scan_service import ...``：
``app/api/__init__.py`` 会 ``from .routes import router``，而 routes 依赖
FastAPI —— 那一行 import 会把 FastAPI 变成 CLI 的硬依赖。CLI 刻意不依赖
Web 层，所以映射逻辑落在这一层，两边各自 import。

## 写入顺序

1. ``create_crawl_job`` 登记 PENDING（先落库再干活：进程崩了也留得下痕迹）
2. 页面按 url upsert，同时攒 url → page_id 索引
3. ``save_issues`` 一次批量写，带 job_id 与 page_id
4. ``finish_job`` 写终态 + 计数

⚠️ **page_id 回填靠第 2 步的索引**，不逐条再查库：issue 数量常是页数的
数倍，逐条查会让落库时间被 N+1 拖垮。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlsplit

from .db import repository as repo
from .db.models import JobStatus
from .db.repository import KeywordRepository, SiteRepository
from .models import Issue, Page


def netloc_of(url: str) -> str:
    """从 URL 取原始 netloc（含 www.，归一化交给仓储内部）。

    ⚠️ 别和 :func:`seoclaw.util.domain_of` 混：那个去 www.，是评分/报告的
    口径；这个保留原样，给仓储做归一。两者曾同名不同义，已拆开。
    """
    return urlsplit(url).netloc


def page_to_row(p: Page) -> dict[str, Any]:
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


def issue_to_row(i: Issue, *, job_id: int, page_id: Optional[int] = None) -> dict[str, Any]:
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


async def get_or_create_site(
    session, url: str, *, markets: Optional[list[str]] = None
) -> int:
    """按域名找站点，没有就建。返回 site_id。

    ⚠️ CLI 场景下站点多半不存在（用户敲一条命令就扫一个站），
    但重复扫同一个站必须复用同一条记录 —— 否则 pages/issues 外键全断，
    而且 rank_history 会按不同 site_id 分裂成互不相干的几条历史。
    """
    domain = netloc_of(url)
    repo_site = SiteRepository(session)
    site = await repo_site.get_by_domain(domain)
    if site is None:
        site = await repo_site.create(domain, markets=markets or ["base"])
    return site.id


async def persist_scan(
    session,
    *,
    site_id: int,
    pages: list[Page],
    issues: list[Issue],
    url_count: int = 0,
    elapsed: float = 0.0,  # 目前不落库：crawl_jobs 无该列，见下方 finish_job 注释
    health_score: float | None = None,
    score_breakdown: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """把一次扫描结果写进库。返回 ``{job_id, pages_written, issues_written}``。

    调用方负责开/关事务（``session_scope`` 或 ``UnitOfWork``）。
    """
    job = await repo.create_crawl_job(session, site_id)
    await repo.finish_job(session, job.id, status=JobStatus.RUNNING)

    # 页面按 url 建索引，落 issue 时回填 page_id（不必逐条再查库）
    page_ids: dict[str, int] = {}
    for p in pages:
        row = await repo.upsert_page(session, site_id, p.url, **page_to_row(p))
        page_ids[p.url] = row.page.id

    # ⚠️ 必须走 sync 而不是 save_issues：后者是无条件 INSERT，同一个站每重扫
    # 一次就多一整套重复行，且用户标过「已修」的行原样留着——「已修」按钮
    # 等于只能用一次。API 侧早已改成 sync（scan_service.py），CLI 这条路径
    # 一直漏着，同一个站用 CLI 扫两遍就能在 Web 上看到双份问题。
    ok = [p for p in pages if p.status_code == 200 and not p.error]
    sync_stats = await repo.sync_issues_for_scan(
        session,
        site_id,
        job_id=job.id,
        issues=(
            issue_to_row(i, job_id=job.id, page_id=page_ids.get(i.url or ""))
            for i in issues
        ),
        # 本轮真正重新检查过的页面。304 页没重跑规则，不能算「扫过且没问题」，
        # 否则增量扫描会凭空把旧问题标成已修复（与 scan_service 同口径）。
        scoped_urls={p.url for p in ok if not p.not_modified},
    )

    ok_pages = len(ok)
    # ⚠️ crawl_jobs 表**没有** elapsed_seconds 列（只有 url_count /
    # pages_crawled / error / started_at / finished_at）。我第一版写了
    # `elapsed_seconds=`，而 ORM 的 finish 会把它当列名 → 运行即 TypeError。
    # 耗时改由 finished_at - started_at 表达，不另存冗余列。
    await repo.finish_job(
        session,
        job.id,
        status=JobStatus.SUCCEEDED,
        url_count=url_count,
        pages_crawled=ok_pages,
        # ⚠️ 分数必须跟着这一轮 job 存。CLI 侧早就算出来了，只是没传进来；
        # 结果 Web 上 CLI 扫的站在「扫描历史」里分数恒为 null，看起来像
        # 「一页都没抓到」。分数是历史事实，不能事后拿 issues 重算。
        health_score=health_score,
        score_breakdown=score_breakdown,
    )
    return {
        "job_id": job.id,
        "site_id": site_id,
        "pages_written": len(pages),
        # 新增 + 认领（重扫时更新已有行）都算「写进去的问题数」；
        # 自动收尾数单独给，排障增量扫描时第一个要看的就是它。
        "issues_written": int(sync_stats.get("created", 0)) + int(sync_stats.get("updated", 0)),
        "issue_sync": sync_stats,
        "pages_ok": ok_pages,
    }


async def persist_keywords(
    session,
    *,
    site_id: int,
    candidates: "list",
    clusters: "list",
    market: str = "base",
    title_tokens: Optional[set[str]] = None,
) -> dict[str, Any]:
    """把关键词扩展 + 聚类结果写进 ``keywords`` 表。

    :param candidates: :func:`seoclaw.keywords.expand.expand` 的候选列表。
    :param clusters: :func:`seoclaw.keywords.cluster.cluster` 的簇列表。
    :param title_tokens: 全站 title/h1 的 token 集合，用来判定
        ``is_tracked``（我方是否已有页面在竞争这个词）。

    ⚠️ **volume 一律留 None。** 没有付费数据源就是不知道；
    填 0 等于宣称「这个词搜索量真的是 0」，会让用户放弃一个其实有量的词。

    ⚠️ ``is_tracked`` 的判据是「**有没有页面标题/H1 命中这个词的任一 token**」，
    刻意保守：词出现在正文里不算——正文提一次的页面并没有在跟这个词竞争。
    误判成 True 会把一个内容缺口伪装成「已在做」，用户就永远不会去补它。
    """
    term_to_cluster: dict[str, int] = {}
    for c in clusters:
        for t in c.terms:
            term_to_cluster[t] = c.cluster_id

    from .keywords.expand import tokenize as _tokenize

    rows = []
    for cand in candidates:
        tracked = False
        if title_tokens:
            tracked = bool(set(_tokenize(cand.term)) & title_tokens)
        rows.append(
            {
                "term": cand.term,
                # market 由 bulk_upsert 自己 pop 消费（它内部有 create 的 market 形参），
                # 这里**必须**逐行带上：那是它决定查重与建行用哪个市场的唯一依据。
                "market": market,
                "cluster_id": term_to_cluster.get(cand.term),
                "is_tracked": tracked,
                # volume/difficulty/cpc 一律不填，见上方说明
            }
        )

    saved = await KeywordRepository(session).bulk_upsert(site_id, rows)
    return {
        "keywords_written": len(saved),
        "clusters_written": len(clusters),
        "tracked": sum(1 for r in rows if r["is_tracked"]),
    }


__all__ = [
    "netloc_of",
    "page_to_row",
    "issue_to_row",
    "get_or_create_site",
    "persist_scan",
    "persist_keywords",
]