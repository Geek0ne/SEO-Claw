# SEO-Claw 产品手册

> 开源站点 SEO 审计工具：抓站 → 规则审计 → 可直接照着改的整改工单
> 版本：v0.2.0（与 `pyproject.toml` 一致）｜更新：2026-12-03
> 适用对象：中小企业站长、SEO 专员、内容运营、代运营/代理商

---

## 一、这个工具是什么

SEO-Claw 抓取一个站点，按市场规则包执行审计，输出「最该先做的几件事」和逐条可核对的证据。

它与多数 SEO 工具的区别不在规则数量，而在**结论的举证方式**：

| | 常见 SEO 工具 | SEO-Claw |
|---|---|---|
| 触发门槛 | 「未检出」即判缺失 | 必须有正面证据，否则沉默 |
| 站点级结论 | 无论覆盖率一律上报 | 覆盖率不足时自动沉默 |
| 抓取失败 | 不披露，报告看似完整 | 明确列出未审到的页面 |
| 搜索量数据 | 填 0（暗示确无搜索量） | 拿不到就留空 |
| 准确率表述 | 厂商自述 | 抽样回源核对，方法与记录随仓库公开 |

### 它不做什么（避免误解）

- **不查询关键词排名、不做竞品流量估算**——没有付费数据源。排名与 SERP 数据需你导入（见第五节）。
- **不采集 Core Web Vitals**（LCP/CLS/INP）。性能请用 Lighthouse / PageSpeed Insights。
- **不代替 Search Console / 百度搜索资源平台**——它查的是「站点自身的技术问题」，收录与流量数据仍在搜索平台后台。
- **不做自动改站**。工单给「改前 → 改后」和落地方式，改动由你或你的开发执行。

---

## 二、核心能力

### 1. 爬虫

- BFS 抓取，遵守 `robots.txt` 与 `Crawl-delay`，默认 **3 req/s**
- 遇 429/403 自适应降速；连续 5 次失败熔断本域（避免延长封禁）
- 代理池轮换、断点续传、`ETag`/`Last-Modified` 增量扫描
- 可选 JS 渲染（`--render-js`，需本机有 Chromium，慢 10~50 倍）
- ⚠️ 抓取是**限速串行**的，不是并发。这是对第三方站点的礼貌约束，不是性能缺陷

### 2. 规则引擎（50 条，按市场分包）

| 包 | 市场 | 条数（页面级 / 站点级） | 启用方式 |
|---|---|---|---|
| `base` | 通用 | **29**（18 / 11） | 默认加载 |
| `google` | Google | **11**（10 / 1） | `--market google` |
| `baidu` | 百度 | **5**（3 / 2） | `--market baidu` |
| `cnh_eco` | 微信搜一搜可索引性 | **1**（0 / 1） | `--market cnh_eco` |
| `geo` | AI 搜索引用性（实验性） | **4**（4 / 0） | `--market geo`（点名才加载） |

`--market` 是叠加语义（始终包含 `base`）：

```bash
seoclaw scan example.com                                  # 29 条
seoclaw scan example.com --market google                  # 40 条
seoclaw scan example.com --market baidu --market google    # 45 条
```

覆盖范围：title / meta description / H1 / canonical / noindex（meta 与 `X-Robots-Tag` 响应头）/
图片 alt / 内链锚文本 / 内链死链与 5xx / 重定向链 / 点击深度 / 孤岛页 / 混合内容 /
结构化数据 / 软 404 / sitemap 与真实状态一致性 / robots.txt / hreflang / viewport /
Open Graph / ICP 备案 / 微信搜一搜可索引性。

### 3. 报告与整改工单

| 产物 | 格式 | 用途 |
|---|---|---|
| 终端报告 | 纯文本 | 快速查看 |
| Markdown | `-o report.md` | 归档、评审 |
| JSON | `--json` | 程序化处理 |
| 单文件 HTML | `--html out.html` | 无外链、可离线打开、可直接发客户 |
| 整改工单 | `--fixpack PATH`（`.md` / `.json` / `.csv` / `.diff`） | 「改前 → 改后」的可执行清单 |

报告结构：健康分（0–100，六维）→「最该先做的 5 件事」→ 分级问题清单（每条含证据、
影响、修复建议与示例）→「没审到的页面」。

工单的可信度分三档：**可照抄** / **机器起草待润色** / **只给配方**；判不了的转人工，不硬凑。

> 注：**不支持导出 PDF / Excel**。需要 PDF 时用浏览器打印 HTML 报告。

### 4. 数据接入（把「外部数据」喂进分析）

```bash
# 日级排名/流量（GSC API、BigQuery、排名跟踪器导出）
seoclaw rank-import ranks.csv --db seo.db --site example.com

# 一次 SERP 抓取快照（Top10 竞品位次）
seoclaw serp-import serp.csv --db seo.db --site example.com
```

两条硬规矩：GSC **网页版**导出的区间聚合数据会被拒收（假时序比没时序更糟）；
SERP 位次必须是**整数名次**（平均排名属于排名时序，请走 `rank-import`）。

### 5. 内容 Brief 与关键词

- 关键词扩展 + 词形聚类：**纯离线、确定性、无需任何 API key**
- 内容 Brief：竞品共性取自 SERP 快照、我方位次取自排名历史、结构建议取自本站页面；
  哪块没数据就明说哪块缺失

### 6. Web 工作台

`uvicorn seoclaw.main:app --port 8000` 后浏览器打开：

- 仪表盘、一键体检（后台扫描 + 进度轮询，不阻塞浏览器）
- 问题流转：待处理 / 已知晓 / 已修复 / 已忽略 / 误报（可单条，也可按根因批量）
- 报告导出、健康分趋势、扫描任务列表
- 整改工单导出、排名与 SERP 数据上传（与 CLI 共用同一套解析）
- 托管定时复扫：每小时 / 3 小时 / 6 小时 / 12 小时 / 每天 / 每 3 天 / 每周
- 多租户：API Key（只存 SHA-256 哈希）、额度、站点归属验证
- 「质量与验证」页：规则目录、当场运行黄金样本自检、准确率校准、回源核对台账

### 7. 接口与集成

- REST API：**35 个路径、43 个操作**（以 `app.openapi()` 为准，`/docs` 可交互调试）
- MCP Server：3 个只读工具，供 AI 助手直接调用审计能力
- 可选 LLM 总结（`--llm-summary`）：兼容任意 OpenAI 协议端点（OpenRouter / DeepSeek /
  Ollama / 自建网关）；**默认关闭**，失败不影响报告本身

### 8. 持久化

13 张表（`sites` / `crawl_jobs` / `pages` / `issues` / `keywords` / `serp_snapshots` /
`content_briefs` / `suggestions` / `api_keys` / `rank_alert_acks` / `usage_events` /
`rank_history` / `scan_tasks`），Alembic 迁移；默认 SQLite，生产可切 PostgreSQL。

> ⚠️ 上线必须走 `alembic upgrade head`。`create_all` 只保证空库能启动，不会给已有库补列。

---

## 三、快速开始

要求 Python 3.11+（开发与 CI 为 3.12）。

```bash
git clone https://github.com/Geek0ne/SEO-Claw.git
cd SEO-Claw
pip install -e ".[api,dev]"
```

```bash
seoclaw scan example.com                     # 终端报告
seoclaw scan example.com -o report.md        # Markdown
seoclaw scan example.com --html out.html     # 单文件 HTML
seoclaw scan example.com --json              # JSON
seoclaw rules                                # 看看会查些什么
```

### `seoclaw scan <url>` 主要参数（默认值以 `--help` 为准）

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--max-pages` | 100 | 抓取页面上限 |
| `--max-depth` | 6 | BFS 最大深度 |
| `--rps` | 3.0 | 单域每秒请求数 |
| `--market` | `base` | 规则市场包，可重复叠加 |
| `--output, -o` | – | Markdown 报告 |
| `--html` | – | 单文件 HTML 报告 |
| `--json` | – | JSON 输出 |
| `--fixpack` | – | 整改工单（格式按扩展名） |
| `--brand` | – | 报告与工单落款换成指定品牌（代理商交付用） |
| `--db` | 不落库 | 持久化路径或连接串 |
| `--checkpoint` | – | 断点续传目录 |
| `--incremental` | – | 增量扫描（需配合 `--checkpoint`） |
| `--render-js` | 关 | JS 渲染（需 Chromium） |
| `--proxy` / `--proxy-file` | – | 代理池 |
| `--llm-summary` | 关 | 追加 AI 总结（需 OpenAI 兼容端点） |
| `--ignore-robots` | 关 | ⚠️ 仅限调试自有站点 |

---

## 四、报告怎么读

1. **先看健康分与维度分**：定位是「可抓取」「内容」「架构」还是「信任」出了问题。
   没有审到任何页面时**不给分**（不是 0 分，也不是 100 分）。
2. **再看「最该先做的 5 件事」**：按「严重度 × 影响面占比」排序，不是单纯按严重度。
3. **逐条问题时看证据**：每条都带原始数据（状态码、响应头、命中的 HTML 片段、
   链向它的页面等）。证据对不上就说明规则误报，请提 issue。
4. **最后看「没审到的页面」**：那里列的是「没审成」，不是「没问题」。

---

## 五、部署与安全

```bash
docker compose up -d     # 默认仅绑定 127.0.0.1:8000
```

| 方式 | 说明 |
|---|---|
| `Dockerfile` | 非 root 用户运行、依赖层缓存、健康检查探活 `/api/v1/health` |
| `docker-compose.yml` | 数据卷、日志轮转、SQLite / PostgreSQL 可切换 |
| `render.yaml` | Render 免费版一键部署（含免费版限制说明） |
| 上线前验收 | `./tools/guard_smoke.sh` —— 11 个用例实测 SSRF、限流、并发、黑名单四道闸 |

这个工具会**主动向用户给的地址发起请求**，所以内置了四道闸：

1. **SSRF 防护**：拒绝私网 / 链路本地 / 保留地址段（含云元数据端点），连接阶段二次校验；
2. **限流**：每 IP 提交频率限制（默认 12 次/分钟）；
3. **并发闸**：同时最多 2 个体检任务，超出直接拒绝而非排队；
4. **目标黑名单**：`denylist.txt` 在 SSRF 校验之后生效。

另：API Key 只存 SHA-256 哈希（明文仅创建时返回一次）；容器以非 root 运行。

> ⚠️ **Web 服务默认 `SEO_CLAW_AUTH=off`（单机自用）。上公网必须设 `SEO_CLAW_AUTH=on`
> 并配置 `SEO_CLAW_ADMIN_TOKEN`。** 这不是可选项，详见 `SECURITY.md`。

> 本仓库**未申请** ISO 27001、等保 2.0 等认证，也不提供 SLA 承诺。
> 安全能力以 `SECURITY.md` 与 `tools/guard_smoke.sh` 的实测为准。

---

## 六、边界与已知限制

| 限制 | 说明 |
|---|---|
| 抓取速度 | 3 req/s；1000 页实测约 6.4 分钟。**增加并发不会更快**（限速器按墙钟串行放行） |
| JS 渲染 | 默认关闭。开启后慢 10~50 倍，且只对「疑似 SPA 空壳」的页面生效 |
| 性能指标 | 不测 Core Web Vitals，不生成 Lighthouse 分数 |
| 排名数据 | 不内置排名查询；需 `rank-import` / `serp-import` 导入第三方数据 |
| 实验包 | `geo`（AI 搜索引用性）证据强度弱于 base，默认不加载 |
| 多副本 | SQLite 单写者模型不适合多副本，多副本必须换 PostgreSQL |
| 准确率 | 抽样回源只覆盖报得最多的规则；**未逐条核验的部分不宣称具体准确率** |

---

## 七、常见问题

**Q：为什么我的页面明显有问题，工具没报？**
按顺序看三处：① 报告头部的「抓取 X / 发现 Y」——X 远小于 Y 说明本次抓取预算不够，
用 `--max-pages` 放大；② 末尾的「没审到的页面」——抓取失败、非 HTML、体积超限都在那里；
③ 若页面是 JS 渲染的空壳，开 `--render-js` 再跑。
另外，站点级结论在覆盖率不足时会**主动沉默**，这是设计，不是漏报。

**Q：为什么内链 404 只报一条？**
同一 `规则 + URL` 只保留最严重的一条，证据里会列出「有哪些页面链向它」。
修一处链接，多个来源页一起受益。

**Q：为什么内链目标返回 403 只标 INFO？**
403 是「地址存在，但拒绝了本次请求」，最常见的原因是 WAF/CDN 拦了爬虫。
请用浏览器打开确认：能正常打开就是拦截，不是死链。

**Q：能只查百度吗？**
`--market baidu` 是「base + 百度」，base 的通用规则仍会执行——那些问题对百度同样有害。
`base` 无法关闭。

**Q：扫描会不会把对方站点打挂？**
默认 3 req/s、遵守 robots、遇 429/403 自动降速、连续失败熔断。请不要为了快而调高
`--rps`，也不要对非自有站点使用 `--ignore-robots`。

---

## 八、商业化说明（方案，非报价）

仓库内的 `SEO-Claw-商业模式方案.md` 记录了两套**设想中**的变现路径（SaaS 订阅 / 按量 API），
其中出现的价格（¥99 / ¥399 / ¥999 等）均为**示意值**，用于讨论定价逻辑。

**当前代码库不包含任何计费、订阅、支付或试用流程**，官网、试用域名、客服邮箱等
在方案中也不存在。本手册不构成报价、服务承诺或 SLA。

---

## 附录：名词解释

| 名词 | 解释 |
|---|---|
| **SEO** | Search Engine Optimization，搜索引擎优化 |
| **SERP** | Search Engine Results Page，搜索结果页 |
| **GSC** | Google Search Console，谷歌搜索控制台 |
| **canonical** | 规范链接，告诉搜索引擎哪个 URL 是权威版本 |
| **noindex** | 要求搜索引擎不收录该页的指令，可写在 meta 或 `X-Robots-Tag` 响应头 |
| **软 404** | 页面实际不存在，却返回 200 状态码 |
| **孤岛页** | 没有任何内链指向的页面，爬虫只能靠 sitemap 发现 |
| **ETag** | 实体标签，HTTP 条件请求凭据，用于 304 增量扫描 |
| **304** | HTTP 状态码 Not Modified，内容未修改 |
| **SSRF** | Server-Side Request Forgery，服务端请求伪造（本工具重点设防的攻击面） |
| **API Key** | 接口访问凭据；本工具只存其 SHA-256 哈希 |
| **REST** | Representational State Transfer，一种接口风格 |

---

*SEO-Claw —— 宁可漏报，不报假问题*
*License: MIT ｜ 仓库：https://github.com/Geek0ne/SEO-Claw*
*文档版本：v0.2.0 ｜ 最后更新：2026-12-03*
