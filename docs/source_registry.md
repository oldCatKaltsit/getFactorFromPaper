# 统一信源与 MCP / API 资产台账

> **版本**：`schema_version = 1.1` | **更新日期**：`2026-12-28`  
> **机器可读源文件**：`registry/source_registry.json`  
> **来源阶段**：**Phase 1（仅免费/公开源与公开元数据）**；付费终端（Wind/iFinD/Choice）及券商 VIP 库留待 Phase 2，严禁绕过登录与付费墙。  
> **战略站位**：国内中低频量化选股对标**上海华年私募**站位（量价约 70% / 基本面约 30%、非高频）+ 新财富头部金工（Tier-1 / Tier-2）+ ETF 专项公开编制方案 + 国内常青高校课题组与 6 本中文核心期刊；海外信源已按阶段 1 策略（`domestic_ratio = 1.0`）暂停自动抓取。  
> **安全红线**：本台账不含任何真实 API Key、Token 或内网 IP，所有内部服务地址均使用占位符，真实凭据仅存于本地被 `.gitignore` 忽略的 `config.json` 或环境变量中。

**状态图例**：
- `active`：已接入自动抓取并启用
- `active_portal`：Phase 1 已核验公开固定入口（导航/取证/按需直链检索，非自动全站爬取）
- `planned_etf`：阶段 2 规划接入的 ETF 公开合规信源
- `inbox_only`：仅通过合规授权人工投递 `inbox/<channel>/` 接入
- `restricted_recheck`：2026-12-28 实测受限/不可达（每期复查、失败另记不作零命中）
- `phase2_paid`：付费/终端订阅源，Phase 1 不扫描
- `paused_stage1`：阶段 1 已暂停（`domestic_ratio = 1.0`）

**产出统计口径（`yield_stats`）**：所有信源的 `green_count`（绿标因子数）、`repro_rate`（复现率）、`last_updated` 当前均设为 `null`（`待生产跑批后回填`），禁止预填估算数据。

---

## 一、国内券商金工研报与新财富头部加权

### 1.1 信源明细

| ID | 名称 | 接入方式 | 公开端点 / URL | 合规与频控 | 权重档位 | 状态 |
|---|---|---|---|---|---|---|
| `eastmoney_api_qtype2` | 东方财富研报 API（`qType=2` 金工/策略） | API | `https://reportapi.eastmoney.com/report/jg?pageSize=100&...&qType=2` | 公开接口，直连优先+代理回退（`retries=3`）；接口与详情页均 `0.25s` 间隔；遇 `403/429` 停页 | 基础 `3.5`（中低频/ETF `+0.5`）；已接入新财富加权（Tier-1 `+0.8` 最高 `4.8` / Tier-2 `+0.4` 最高 `4.4`） | `active` |
| `eastmoney_api_qtype1` | 东方财富研报 API（`qType=1` 行业量化） | API | `https://reportapi.eastmoney.com/report/list?pageNo={PAGE}&pageSize=100&qType=1&...` | 公开接口，`0.25s` 间隔，按 `infoCode` 拼 PDF；遇 `403/429` 停页 | 基础 `3.5`（中低频/ETF `+0.5`）；已接入新财富加权（Tier-1 最高 `4.8` / Tier-2 最高 `4.4`） | `active` |
| `eastmoney_pdf_cdn` | 东方财富研报 PDF CDN | Web | `https://pdf.dfcfw.com/pdf/H3_{AP_CODE}_1.pdf` | 间隔 `0.06s`，上限 `30MB`，校验 `%PDF` 头；若受 Referer/频控限制则转人工 `inbox/eastmoney/` | 随机构/标题继承（基础 `3.5`，叠加头部券商与 ETF/中低频最高 `4.8`） | `active` |
| `manymore13_report_index` | `manymore13/report` 周索引 | Web | `https://raw.githubusercontent.com/manymore13/report/main/eastmoney/week.md` | 默认间隔 `0.35s`，禁止重定向，上限 `5MB`，仅解析 `pdf.dfcfw.com` 链接 | 基础 `3.5`（金融工程/私募/选股/中低频/多因子优先排序） | `active` |
| `sina_strategy_reports` | 新浪财经策略公开研报 | Web | `https://stock.finance.sina.com.cn/stock/go.php/vReport_List/kind/strategy/index.phtml?p={PAGE}` | GB18030 解码，间隔 `0.25s`；检测登录/付费/验证码即跳过；仅收去空白后 ≥200 字公开正文 | 基础 `3.5`（`public_prose`，证据等级通常低于原件 PDF） | `active` |

### 1.2 新财富·金融工程头部机构对照表（2023–2026 公开只读核对）

> 说明：新财富、证券时报、金麒麟为三套独立榜单，下表**不混用名次**；正文中未核实到的名次均标注「待人工核实」，不补造。`registry/top_brokers.json` 由并行任务维护，后续叠加乘数以该文件正式落地为准。

| 档位 | 券商团队 / 首席 | 核对依据与备注 |
|---|---|---|
| **Tier-1**（本榜近届可核） | 兴业证券（郑兆磊） | 2023–2025 多家媒体/官网确认第 1 |
| **Tier-1**（本榜近届可核） | 长江证券（刘胜利） | 2024 前五列举 / 2025 二次转载 / 2026 证券时报承办稿自述第 2 |
| **Tier-1**（本榜近届可核） | 申万宏源（邓虎） | 2024 前五列举 / 2026 证券时报承办稿自述第 3 |
| **Tier-1**（本榜近届可核） | 国信证券（张欣慰） | 2024 前五列举 / 2025 二次转载第 4（待官方表核实） |
| **Tier-1**（本榜近届可核） | 招商证券（任瞳） | 2024 前五列举 / 2025 二次转载第 5（待官方表核实） |
| **Tier-1**（本榜近届可核） | 国盛证券（刘富兵） | 2025 二次转载第 2（2024 文中未入前五，待官方表核实） |
| **Tier-2**（金工常用，近届新财富前五未核到） | 广发证券（安宁宁） | 2026 金麒麟金工首席（与新财富非同一榜） |
| **Tier-2**（金工常用，近届新财富前五未核到） | 华泰证券、开源证券（魏建榕）、中信建投、国泰海通（含原海通）、天风证券、中金公司 | 现任首席除已点名外待人工核实；通用选股/多因子/轮动重要产出源 |

**东财 `orgSName` 核对备注**：已直接见到全称的有 `开源证券`、`华泰证券`、`国信证券`、`国盛证券`、`国泰君安证券`、`海通证券`；其余机构原始字段待逐条核实。

### 1.3 Phase 1 固定公开入口、商业免费平台、受限源与 PIT 原始披露（2026-12-28 核对）

> 提炼自 `securities-factor-direction` v1.2.0：以下入口为导航与取证清单（`HTTP 200` 只代表当次入口可访，不代表全文开放）；**原件只认机构自有直链**（CRM/CRD 文档域、官网 `/jfimg`、交易所页），下载后必验页数与正文长度——**页数 ≤ 1 或首页为聚合站/社区自我介绍即判定为占位页拒收**。

| 类别 | ID | 固定入口与核验网址 | 取证用途 / 合规与实测状态 | 状态 |
|---|---|---|---|---|
| 券商官网直链 | `broker_htsc_official_direct` | [华泰证券](https://www.htsc.com.cn/)（公开 PDF 检索：`site:crm.htsc.com.cn 单因子测试` 等） | 核机构与团队、定位机构公开原件 PDF，禁止拼造网址 | `active_portal` |
| 券商官网直链 | `broker_citics_official_direct` | [中信证券](https://www.citics.com/newsite/) | 核机构与研究团队署名及官网公开原件 | `active_portal` |
| 研报中心入口 | `eastmoney_report_center_portal` | [东方财富研报中心](https://data.eastmoney.com/report/) | 按标题/机构/日期核查报告；注意 `pdf.dfcfw.com` 不是券商官网，需区分转载日与发布日 | `active_portal` |
| 研报中心入口 | `sina_latest_reports_portal` | [新浪财经最新研报](https://stock.finance.sina.com.cn/stock/go.php/vReport_List/kind/lastest/index.phtml) | 与已接入的 `kind/strategy` 互补，检索最新全量研报线索 | `active_portal` |
| 商业免费平台 | `fxbaogao_quant_public` | [发现报告·金工量化](https://www.fxbaogao.com/category/18) | Phase 1 必查免费平台之一；仅查公开部分，目录/摘要不冒充原件，授权原件走 `inbox/fxbaogao/` | `active_portal` |
| 商业免费平台 | `vzkoo_public` | [未来智库](https://www.vzkoo.com/) | Phase 1 必查免费平台之一；仅查公开部分，不绕过付费墙 | `active_portal` |
| 商业免费平台 | `robo_datayes_public` | [萝卜投研](https://robo.datayes.com/) | 仅查公开部分，授权原件走 `inbox/robo/` | `active_portal` |
| 商业免费平台 | `nxny_public` | [股票报告网](https://www.nxny.com/) | 仅查公开部分，严防 1 页推广占位 PDF | `active_portal` |
| 受限入口（复查） | `hibor_restricted` | [慧博](https://www.hibor.com.cn/) | 2026-12-28 实测为提示页/登录受限；每期复查、失败另记不作零命中，授权走 `inbox/hibor/` | `restricted_recheck` |
| 受限入口（复查） | `swsc_restricted` | [西南证券](https://www.swsc.com.cn/) | 2026-12-28 实测 HTTP `403`；每期复查、失败另记 | `restricted_recheck` |
| 受限入口（复查） | `foundersc_restricted` | [方正证券](https://www.foundersc.com/) | 2026-12-28 实测连接失败；每期复查、失败另记 | `restricted_recheck` |
| 付费终端（Phase 2） | `paid_terminals_phase2` | Wind / iFinD / Choice / 券商 VIP 库（`inbox/{wind,ths}/`） | Phase 1 明确排除（不购买、不登录、不绕过付费墙）；待免费流程完善后统一切换 Phase 2 | `phase2_paid` |
| 上市公司 PIT 披露 | `cninfo_pit_disclosure` | [巨潮资讯](https://www.cninfo.com.cn/) | 按证券代码、报告期、公告日核查财报及更正；保留当期可得版本，**严禁用最新修订回填历史** | `active_portal` |
| 上市公司 PIT 披露 | `sse_pit_disclosure` | [上交所公告](https://www.sse.com.cn/disclosure/listedinfo/announcement/) | 沪市财务/事件类因子公告时点（Point-in-Time）取证 | `active_portal` |
| 上市公司 PIT 披露 | `szse_pit_disclosure` | [深交所公告](https://www.szse.cn/disclosure/listed/notice/index.html) | 深市财务/事件类因子公告时点（Point-in-Time）取证 | `active_portal` |

### 1.4 研报扫描与证据治理规则（提炼自 `securities-factor-direction`）

1. **单一配置真相 & 不新增并行重复任务**：权重/配额/年份下限集中写入配置由代码与文档共用；不另起重复挖库任务导致多份账本冲突。
2. **历史补扫年份与 A 股制度断点（历史 70% / 增量 30%）**：
   - `2001` 采集边界（A 股实证起点）→ **`2005` 可采信底线**（股权分置改革全流通；2005 前仅作档案不入可用池）→ **`2010` 可用主力**（两融与股指期货上线，多空/中性可比）→ **`2016+` 最强证据**（跨越股灾/熔断/风格反转/量化扩张/2024 微盘崩塌）；
   - 每条历史因子必须保留原文样本区间（`sample_start` / `sample_end`），禁止用回测面板起点冒充。
3. **定期跟踪与期刊溯源标记**：
   - 仅列因子排名的周/月报标【定期跟踪】，须沿团队/系列名/期号回溯首篇定义报告；
   - 券商研报转引学术期刊构造或测试结果的标【期刊来源·重点复核】，同时登记券商原件与原刊文献（作者/刊名/年份/DOI/原市场）。
4. **方向优先级参考公式**：`0.4 × 证据强度 + 0.4 × A股适配性 + 0.2 × (6 − 实现成本)`（各项 1–5 分，仅用于排研究方向，不限制因子收录）。

---

## 二、ETF 专项公开合规信源

| ID | 名称 | 接入方式 | 公开直链 / 网址 | 合规边界与采集建议 | 权重 / 定位 | 状态 |
|---|---|---|---|---|---|---|
| `csindex_etf_methodology` | 中证指数编制方案 PDF 直链 | Web | `https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/detail/files/zh_CN/{INDEX_CODE}_Index_Methodology_cn.pdf`（官网 `https://www.csindex.com.cn/`） | PDF 直链已核验可打开；检索页反爬情况待人工核实，遇限走人工 `inbox/` | ETF / Smart Beta 权威规则基准 | `planned_etf` |
| `cnindex_etf_methodology` | 国证指数编制方案 PDF 直链 | Web | `https://www.cnindex.com.cn/docs/gz_{INDEX_CODE}.pdf`（已实测 `399381`、`980017`） | PDF 可直取；列表页路径待逐条核对 | ETF / Smart Beta 权威规则基准 | `planned_etf` |
| `sse_etf_list` | 上交所 ETF 列表页与资料站 | Web | `http://www.sse.com.cn/assortment/fund/etf/list/`（资料站 `https://etf.sse.com.cn/`） | 公开页但整站常有频控；**严禁公开爬取 PCF / 申赎清单**（面向特定参与者） | 全市场 ETF 池与公告对齐 | `planned_etf` |
| `szse_etf_list` | 深交所 ETF / 全部基金列表页 | Web | `https://investor.szse.cn/market/product/list/etfList/index.html`（全部基金 `http://www.szse.cn/market/product/list/all/index.html`） | 动态页，建议低频浏览导出至 `inbox/` | 全市场 ETF 池与公告对齐 | `planned_etf` |

**ETF 数据口径补充**：
- 折溢价无单一官方榜单，统一通过交易所 **IOPV 与成交价** 计算。
- 东方财富板块资金流属估算净流入，**不是** ETF 官方申赎数据，不可混用。
- Smart Beta 因子规则以中证/国证编制方案原文为准，红利/质量/低波/行业轮动专题配合 Tier-1/Tier-2 金工研报交叉校验。

---

## 三、私募与行业机构

### 3.1 上海华年私募站位说明（只读核对口径）

- **主体**：上海华年私募基金管理有限公司（又名华年投资/华年基金）；多源一致记录 2023 年 5 月成立、2024 年 7 月 5 日中基协登记，编号 `P1074827`（规模区间与编号须以[中基协管理人公示](https://gs.amac.org.cn/amac-infodisc/res/pof/manager/index.html)复核结果为准）。
- **策略对标定位**：**中低频量化选股为母策略**（非高频），量价约 70%、基本面约 30%，覆盖量化多头、指数增强（500/1000/A500）与市场中性；公开报道预测周期表述不一（10–15 天 / T+10）及换手口径均标注「待人工核实」。公开材料未将 ETF 申赎/套利写成主策略。
- **反混淆与官网核验**：未核实到稳定官网 URL，不编造链接；严禁与「华物量化」「云南华语量化」或套用同编号的「江苏华年」混淆。

### 3.2 信源与合规 `inbox/` 通道

| ID | 名称 | 接入方式 | 网址 / 本地目录 | 合规与频控 | 权重档位 | 状态 |
|---|---|---|---|---|---|---|
| `simuwang_private_fund` | 私募排排网 | Inbox | `https://www.simuwang.com/news` / `inbox/simuwang/` | 遵守 `robots.txt`、`crawl_delay >= 2s`（>15s 跳过）；SPA 动态页自动标 `spa_use_inbox`，主力走人工投递 | `private_fund` 基础 **`4.2`**（重点机构） | `inbox_only` |
| `howbuy_fund_news` | 好买基金 | Web | `https://www.howbuy.com/news/`（`c/1.htm`、`c/31.htm`、`c/41.htm`） / `inbox/howbuy/` | 遵守 `robots.txt`、`crawl_delay >= 2s`，单站上限 `cn_max_per_site=8`，遇验证即停并转 `inbox/howbuy/` | `industry_quant` 基础 `3.8`，重点机构强制 **`>= 4.2`** | `active` |
| `huanian_private_fund_inbox` | 上海华年私募站位资料 | Inbox | `inbox/huanian/`（无稳定官网，中基协公示复核） | 仅人工投递合法授权路演/公开报道材料 | `private_fund` 基础 **`4.2`**（重点机构） | `inbox_only` |
| `authorized_broker_industry_inbox` | 授权研报与行业量化聚合 | Inbox | `inbox/{fxbaogao,hibor,eastmoney,yanbaocool,robo,wind,ths,cninfo,industry_quant}/` | 支持 `.pdf`/`.txt`/`.md`/`.html`/`.htm`；按 SHA-256 去重；严禁绕过登录/付费墙/验证码 | 行业量化 `3.8`；券商渠道 `3.5`（中低频实务 `+0.5` → `4.0`） | `inbox_only` |

**合规 `inbox/` 投递规范**：
1. 仅限研究成员通过合法账号/订阅/公开页面获取并手动放入对应 `inbox/<channel>/` 子目录，禁止脚本绕过登录墙或验证码。
2. `ingest_inbox` 自动限制文件路径必须位于 `inbox/` 根目录之内，防止路径穿越；相同文件按 SHA-256 自动去重。
3. 投递时尽量保留发布日期、机构全称、基准指数、调仓频率等元信息，避免误收无来源的二手转述。

---

## 四、国内高校持续接力课题组与核心期刊

| ID | 名称 | 接入方式 | 端点 / 过滤口径 | 合规与频控 | 权重档位 | 状态 |
|---|---|---|---|---|---|---|
| `openalex_cn_academic_labs` | OpenAlex 国内高校常青课题组 | API | `https://api.openalex.org/works`（`authorships.author.id:{AUTHOR_ID}`, `has_abstract:true`, 可选 `open_access.is_oa:true`） | 携带 `OPENALEX_MAILTO` 礼貌池；并发 `3`、间隔 `0.25s`、`429` 共享冷却 `30s/90s/240s`；仅下 HTTPS 开放获取 PDF（`<=25MB`）；已核验 8 校 17 位研究者 | 常青课题组（`cn_academic_labs.json`）已接入生效，固定权重 **`>= 2.2`**（高于通用国内学术 `1.6–1.8`） | `active` |
| `cn_top6_journals_openalex` | 国内 6 本中文核心期刊（ISSN 过滤） | API | `https://api.openalex.org/works`（6 个 ISSN 联合过滤，见下表） | 与 OpenAlex 共享频控；仅收 OA 全文或摘要线索，不爬期刊付费墙 | `cn_academic` 基础 `1.6`（中低频实务 `+0.2` → `1.8`） | `active` |
| `cn_arxiv_a_share` | 中国 / A 股主题 arXiv（`cn_arxiv`） | API | `https://export.arxiv.org/api/query`（PDF：`arxiv.org/pdf/{id}.pdf`） | 并发 `2`，API 间隔 `1.8s`，PDF 间隔 `0.15s`；仅保留中国/A股主题且成功获取全文 PDF 的论文 | 显式权重 **`1.8`**（高于通用国内学术 `1.6` 与海外学术 `0.6`） | `active` |

### 4.1 已核验的 6 本中文核心期刊 ISSN 清单

| ISSN | 期刊名称 | 主管 / 主办单位 | 定位 |
|---|---|---|---|
| `1002-7246` | 《金融研究》 | 主管：中国人民银行；主办：中国金融学会 | 金融学/经济学权威核心 |
| `1002-5502` | 《管理世界》 | 主管/主办：国务院发展研究中心 | 管理学与经济政策顶级权威 |
| `1000-6788` | 《系统工程理论与实践》 | 主办：中国系统工程学会 | 系统工程/运筹学权威（FMS T1） |
| `1003-207X` | 《中国管理科学》 | 主管：中科院；主办：中国优选法统筹法与经济数学研究会、中科院科技战略咨询研究院 | 管理科学与决策分析核心 |
| `1007-9807` | 《管理科学学报》 | 主办：国家自然科学基金委员会管理科学部 | 管理科学与工程顶级权威 |
| `1000-3894` | 《数量经济技术经济研究》 | 主办：中国社会科学院数量经济与技术经济研究所 | 数量经济学/应用经济学核心 |

---

## 五、已暂停的海外信源清单（`domestic_ratio = 1.0`）

当前处于**纯国内模式（10:0）**，`evaluate_overseas_gate()` 已全面关闭海外自动抓取。历史配置仅留档备查：

| ID | 名称 | 接入方式 | 历史端点 / 路径 | 历史权重与频控备注 | 状态 |
|---|---|---|---|---|---|
| `overseas_arxiv_general` | 海外 arXiv q-fin 通用预印本 | API | `https://export.arxiv.org/api/query` | 基础 `0.6`（高频/理论 `-0.4`）；2 并发、API 间隔 `1.8s` | `paused_stage1` |
| `overseas_crossref_api` | 海外 Crossref 期刊摘要 API | API | `https://api.crossref.org/works` | 基础 `0.6`；仅摘要入库为 `UNVERIFIED`；3 并发、间隔 `0.45s` | `paused_stage1` |
| `overseas_scholar_bibtex` | 海外 Google Scholar BibTeX 投递 | Inbox | `inbox/scholar/*.bib`（经 Crossref 解析） | 基础 `0.6`；单次上限 `10` 条、间隔 `1.1s`，严禁直爬 Scholar | `paused_stage1` |
| `overseas_bloomberg_inbox` | 海外 Bloomberg 授权资料投递 | Inbox | `inbox/bloomberg/` | 基础 `0.6`；阶段 1 暂停排期，仅保留分类识别规则 | `paused_stage1` |

---

## 六、MCP / 外部 API 工具资产台账

### 6.1 外部与内部 API 服务

| ID | 名称 | 端点 / 占位符 | 用途 | 鉴权方式 | 状态 |
|---|---|---|---|---|---|
| `api_openalex_rest` | OpenAlex REST API | `https://api.openalex.org/works` | 国内高校论文、6 大核心刊 ISSN、引用滚雪球与 OA PDF 升级 | 免 Key，`OPENALEX_MAILTO` 礼貌池 | `active` |
| `api_eastmoney_report` | 东方财富公开研报 API | `https://reportapi.eastmoney.com/report/{jg,list}` | 拉取金工策略（`qType=2`）与行业量化（`qType=1`）研报列表 | 公开免鉴权（仅 UA） | `active` |
| `api_arxiv_export` | arXiv Export Atom API & PDF | `https://export.arxiv.org/api/query` | 检索并下载 q-fin 开放获取 PDF（阶段 1 仅保留 `cn_arxiv`） | 公开免鉴权（带说明性 UA） | `active_cn_only` |
| `api_crossref_rest` | Crossref REST API | `https://api.crossref.org/works` | 海外期刊摘要检索与 Scholar BibTeX DOI/标题解析 | 免 Key，`CROSSREF_MAILTO` 礼貌池 | `paused_stage1` |
| `api_odl_hybrid_http` | 本地/远程 ODL Hybrid HTTP 推理服务 | `http://127.0.0.1:5002`（`pdf_parser.odl_hybrid_url`） | `docling-fast` + CodeFormulaV2 FP32 + TableFormer 选择性公式/表格精修（`<=3` 公式页 + `<=1` 表格页，SHA-256 缓存，串行信号量=1 防 OOM） | 仅本机回环或受控内网，无外部 Key | `deployed_optional_off_in_example` |
| `api_company_auto_llm` | `company-auto` OpenAI 兼容推理接口 | `https://<COMPANY_HOST>/v1`（占位符，真实地址仅存本地 `config.json`） | 主力因子公式与 18 列元数据提取（512k 上下文防 OOM 守卫、180s 超时快切紧凑模式） | Bearer API Key（`LOCAL_DEEPSEEK_1214_KEY` / 本地 `config.json`） | `active` |
| `api_deepseek_official` | DeepSeek 官方 OpenAI 兼容 API | `https://api.deepseek.com/v1` | 基准评测对照与授权备用（`deepseek-flash` / `deepseek-chat`） | Bearer API Key（`DEEPSEEK_API_KEY`） | `standby` |
| `api_factor_lab_quant` | Factor Lab Quant API / 因子验证器接口 | `http://127.0.0.1:<PORT>/factor-db/`（`python -m research_core.factor_db.api`） | 拉取 Quant API v2 真实截面因子值与九道验真，支撑 L2/L3 去重及 `C→B→A→S` 晋升 | 环境变量 `FACTOR_LAB_QUANT_API_TOKEN`（待分配） | `planned` |

### 6.2 工作区已配 MCP 服务器

| ID | MCP Server 名称 | 核心用途 | 鉴权方式 | 状态 |
|---|---|---|---|---|
| `mcp_office_viewer` | `office-viewer_office` | 读写与预览本地 `.docx`/`.xlsx`/`.csv`/`.pptx`（周报、元数据导出、汇报文档） | 本地宿主挂载，免外部 Key | `active` |
| `mcp_scientific_citations` | `scientific-literature_citations_viewer_mcp` | 学术文献引用审计与原文事实核查结果查看 | 本地宿主挂载，免外部 Key | `active` |
| `mcp_scientific_dataset` | `scientific-literature_dataset_viewer` | 学术文献结构化数据集整理进度跟踪与表格视图 | 本地宿主挂载，免外部 Key | `active` |
| `mcp_agy_fast` | `agy-fast_fast` | 批量代码搜索、轮廓提取、原子编辑与并发校验命令 | 本地宿主挂载，免外部 Key | `active` |
| `mcp_context_viewer` | `context-viewer_host` | 宿主上下文占用诊断与可视化辅助 | 本地宿主挂载，免外部 Key | `active` |
| `mcp_agy_meme` | `agy-meme_stickers` | 交互表情图库管理（非量化挖掘主链路） | 本地宿主挂载，免外部 Key | `active_non_pipeline` |

---

## 附：待人工核实与后续衔接项

1. **新财富金工榜单官方核对**：2023 年第 2–5 名、2024 年第 2–5 名精确顺序、2025 年第 2–5 名官方原表、2026 年第 1 名及该榜与第 24 届新财富的对应关系。
2. **华年私募官方核对**：在中基协管理人公示复核编号 `P1074827`、真实管理规模区间、预测周期口径与官网 URL。
3. **ETF 信源接入**：阶段 2 按需接入中证/国证编制方案 PDF 直链适配器，核对官网检索页是否存在反爬限制及国证列表页路径。
4. **产出统计回填**：生产跑批后回填 `registry/source_registry.json` 中各信源的 `yield_stats`（`green_count` / `repro_rate` / `last_updated`）。
5. **并行注册表联动**：`registry/top_brokers.json`（Tier-1/Tier-2 加权，最高 4.8）与 `registry/cn_academic_labs.json`（8 校 17 位研究者，权重 ≥2.2）均已于阶段 2 接入生效。
