# 2026-12-17 开发改动总结（getFactorFromPaper）

> **日期**：2026-12-17  
> **仓库**：`https://github.com/oldCatKaltsit/getFactorFromPaper`（`main` 分支）  
> **提交范围**：`c218d8d` → `331135b`（今日共 **8 次提交**，全量单测从 29 项扩充至 **38/38 全部通过**）

---

## 一、今日核心成果一览

- **从命令行工具升级为完整可视化控制台**：零第三方依赖建成 `http://127.0.0.1:8765` 本地 Web 控制台（[src/web_ui.py](file:///d:/agentWorkSpace/quantparaMining/agentParaSearch/src/web_ui.py)），覆盖配额管理、密钥配置、实时吞吐监控、文章阅读监视、Agent 轨迹追踪与因子库浏览。
- **突破单路采集瓶颈与“空转 2 小时”问题**：完成 `Prompt v2` 升级、Crossref 金融源净化、arXiv 429 退避、空队列不间断续搜，以及 **50 并发总池严格切分（`X 找论文 + (50 - X) 读论文 = 50`）**。
- **真实实跑验证与汇报定稿**：累计跑完 **286 篇**真实论文（另存 88 篇 `READY`）、入库 **160 条**公司标准 18 字段 `C` 级因子（**137 条原文证据核验，85.6%**）、沉淀 **67 条**算子缺口，累计仅花费 **¥4.7843**（254.9 万 tokens），并已定稿周五 15:30 语雀汇报文档（[docs/weekly_report_2026-12-18.md](file:///d:/agentWorkSpace/quantparaMining/agentParaSearch/docs/weekly_report_2026-12-18.md)）。

---

## 二、前端 Web 控制台写了些什么（[src/web_ui.py](file:///d:/agentWorkSpace/quantparaMining/agentParaSearch/src/web_ui.py) + [scripts/console.ps1](file:///d:/agentWorkSpace/quantparaMining/agentParaSearch/scripts/console.ps1)）

今天把前端从 0 搭起并迭代了 6 轮，纯 Python 标准库 `ThreadingHTTPServer` + 原生深色 HTML/CSS/JS（仅监听 `127.0.0.1:8765`，无需装 Node/React）：

### 1. 顶部操作栏与核心 KPI 卡片
- **状态徽章与进程信息**：实时展示 `运行中 (API w=50)` / `已暂停 (STOP)` / `空闲`、当前 `PID` 与剩余倒计时。
- **快捷操作按钮**：`▶ 保存并启动`、`■ 优雅暂停`、`🔍 找论文 Agent (X/50)`、`📚 查看因子库 (N)`、`↓ 仅联网采集一轮`、`↻ 清除搜索冷却`、`📄 导出 CSV 与周报`。
- **4 张 KPI 汇总卡片**：今日费用/上限、累计费用/上限、合格因子库（可点击直达因子库浏览器）、文献队列与搜索冷却。

### 2. Antigravity 风格动态进度条与每秒 Token 吞吐（`tok/s`）
- **⏱ 运行时间窗口**：1 秒级实时平滑推进的时间进度条、已运行/剩余 `HH:MM:SS`、预计结束时刻。
- **50 点并发池点阵**：直观区分 **蓝点（找论文 Agent `X` 个）+ 绿点（读论文 Agent `50 - X` 个）= 总池 50 点**，明确标出 DSH 无头（上限 2）与 API 模式（上限 50）的区别。
- **📊 Token 消耗双轨窗口**：
  - 支持 **`[今日]` / `[累计]`** 切换；
  - **上轨（真实配额占用）**：带 `75%` 预警线、`90%` 熔断警戒线；
  - **下轨（100% 归一化构成）**：分段着色展示 **Input 未缓存（蓝）/ 缓存命中（绿）/ Output 生成（紫）** 及实时缓存命中率与 `+N tok` 增量浮标；
  - **⚡ 实时每秒 Token 消耗（`tok/s`）**：标题栏高亮实时速率徽章，底部带 **20 步迷你趋势柱状图** + **近 10s / 近 60s / 上批均速 / 单次 Agent 生成速率** 4 项指标。

### 3. 左侧交互式参数与内置密钥配置面板
- **额度与时长调节**：每日/累计 RMB 上限、每日/累计 Token 上限（含 ¥20/¥50/¥100/¥200 预设）、连续运行时长（含 30m/2h/4h/8h/不限时预设）、轮询间隔、每轮提取篇数、搜索间隔、单次 arXiv 条数、积压阈值、东财研报下载数、日报时刻。
- **🔥 空队列不间断续搜开关**：勾选后队列读完自动续搜，不等 30 分钟冷却。
- **🔑 窗口内置 API 接口与密钥管理（安全写单向）**：
  - 可直接在页面填写 `API Key`（支持隐藏/明文切换、测试连通性探针 `/api/control/test-api`、一键清除）、`Base URL`、`Model`；
  - 内置 3 套一键模板：**官方 DeepSeek Flash (1214)**、**官方 deepseek-chat**、**公司本地 1214 模板**；
  - 严格安全隔离：Key 只写入 `.gitignore` 忽略的本地 `config.json`，后端 `GET/POST` 永远只回传脱敏掩码（`sk-****xxxx`），绝不泄露明文。

### 4. 右侧 5 大实时监控模块
1. **`🤖 Agent 状态与活动轨迹`（`#agentsPanel` + `/api/agents`）**：
   - 顶部 4 视角筛选：`全部动态` / `正在忙 (N)` / `找文章 (scout)` / `读论文 (agents)`；
   - **50 个 Agent 实时名册**：蓝青色脉冲 = 在网上找文章（`scout-*`），绿色脉冲 = 在读论文（`agent-01..N`）并逐秒计时，灰色 = 空闲待机 + 近期完成次数；**点击任意 Agent 可筛选下方时间线仅看它一个人的过去与现在**；
   - **过去 + 现在时间线**：融合 `agent_events.jsonl` 与历史 SQLite `telemetry`，打开即可追溯每条检索与论文阅读记录。
2. **`📖 现在在看什么文章`（`#articlesPanel`）**：
   - 支持 **`正在阅读 (N)` / `刚读完 (15)` / `排队待读 (N)`** 3 页签切换，实时显示每个并发 Worker 当前所读论文的标题外链、`work_id`、精选页码、处理阶段（`解析PDF` / `大模型提取` / `DSL语法修复` / `Hook核验入库`）与已耗时。
3. **实时运行日志**：自动滚动跟踪 `runs/console_runner.log` 与队列状态标签。
4. **最近批次记录表**：展示每次跑批的**开始时间（本地 `MM-DD HH:mm:ss`）**、Run ID、模型、并发数、完成数、入库/拦截/缺口、Token、费用与墙钟耗时。
5. **最新入库标准因子表**：展示**入库时间（本地 `MM-DD HH:mm:ss`）**、因子名、大类/频率、标准 DSL 与核验标记，点击任意行直接打开因子库详情。

### 5. 两大交互弹窗
1. **`📚 因子库浏览器`（`#factorLibModal`）**：
   - **标准因子库页签**（`/api/factors`）：按公司 5 大类筛选（带实时计数）、关键词全文检索（中文名/英文名/DSL/论文标题/Work ID）、**仅看证据核验 ✓** 过滤、分页浏览、右侧 **18 字段完整详情面板**（含一键 **`📋 复制 DSL`**、原文证据片段与页码、论文外链）以及 **`⬇ 下载 18字段 CSV`**（`/api/download/factors.csv`）；
   - **算子缺口库页签**（`/api/operator-gaps`）：高频缺失算子排行 + 逐条工单明细。
2. **`🔍 分配找论文 / 读论文 Agent 比例`（`#scoutModal`）**：
   - 1~20 滑块 + 数字输入 + 6 档预设；
   - **双色比例切分条**：实时可视化总并发池（如 50）中 `找论文 X 个` 与 `读论文 50 - X 个` 的配比与通道分配预览，保存后下轮采集**热生效（无需重启进程）**。

### 6. 前端安全与细节修复
- 所有动态渲染字段统一走 `escHtml()` 转义，彻底修复含 `<` / `>` 的 DSL 表达式破坏 HTML 表格与潜在 XSS 风险；外链严格白名单校验 `http://` / `https://` 协议。
- 新增 `runs/console_proc.json` + Windows 外部 PID 存活检测，解决控制台重启后丢失子进程状态的问题。

---

## 三、后端调度、采集、Prompt 与测试改动

1. **50 并发总池严格切分 + 热重载配置（[src/scheduler.py](file:///d:/agentWorkSpace/quantparaMining/agentParaSearch/src/scheduler.py)）**：
   - 新增 `split_agent_pool(total_workers, scout_workers)` 与 `build_scout_ids(n)`，底层真实将 `runner.max_workers` 调整为 `total - scouts`，严格保证总并发不超池；
   - `Scheduler.cycle()` 每轮热读 `config.json`，前端调整找论文数量、续搜开关或预算上限后无需重启即可生效；
   - 多路 `scout-*` 通过 `ThreadPoolExecutor` 并发执行（arXiv 固定 1 路防 429，其余名额分给多关键词并发 Crossref + 东财 + 本地）。
2. **采集与反空转优化（[src/ingest.py](file:///d:/agentWorkSpace/quantparaMining/agentParaSearch/src/ingest.py)、[src/crossref.py](file:///d:/agentWorkSpace/quantparaMining/agentParaSearch/src/crossref.py)）**：
   - arXiv 增加 HTTP 429/503 指数退避重试，量化检索词从 5 个扩展至 14 个；
   - Crossref 新增金融核心词白名单 + 非金融词黑名单（彻底清除“城市/法律/医疗”噪声），并支持 `offset` 自动翻页。
3. **Prompt v2 升级与 DSL 边界放宽（[prompts/extract_factor_v2.md](file:///d:/agentWorkSpace/quantparaMining/agentParaSearch/prompts/extract_factor_v2.md)、[src/dsl_checker.py](file:///d:/agentWorkSpace/quantparaMining/agentParaSearch/src/dsl_checker.py)）**：
   - 上线 `extract_factor_v2.md`（设为默认），单篇 Token 成本大降 **48.9%**、单篇费用大降 **61.2%**、缓存命中率从 **43.9% → 59.2%**、证据核验率升至 **88.1%**；
   - 窗口上限从 `1250` 放宽至 `2520`，不再误拦 5 年滚动 Beta 因子。
4. **线程安全活动轨迹与 OCR/DSH 实测计量（[src/activity.py](file:///d:/agentWorkSpace/quantparaMining/agentParaSearch/src/activity.py)、[src/runner.py](file:///d:/agentWorkSpace/quantparaMining/agentParaSearch/src/runner.py)、[src/dsh_usage.py](file:///d:/agentWorkSpace/quantparaMining/agentParaSearch/src/dsh_usage.py)、[src/formula_ocr.py](file:///d:/agentWorkSpace/quantparaMining/agentParaSearch/src/formula_ocr.py)）**：
   - 新增 `AgentActivityTracker`（原子写 `agent_live.json` + 自动截断 `agent_events.jsonl`）；
   - `FactorMiningRunner` 绑定固定线程 Agent 编号防并发状态互相覆盖；
   - 接入 DSH 会话真实 Token 读取与本地公式 OCR `E_OCR_REVIEW` 复核门禁；
   - 支持 `--duration-minutes` 定时运行模式，预算默认上限调至 ¥100。
5. **单元测试与协作交付（[tests/test_web_ui.py](file:///d:/agentWorkSpace/quantparaMining/agentParaSearch/tests/test_web_ui.py)、[tests/test_activity.py](file:///d:/agentWorkSpace/quantparaMining/agentParaSearch/tests/test_activity.py)）**：
   - 通过 `team` 技能并行外派 `codex`（核心代码）+ `dsh`（单测）协作开发，并由主 Agent 完成审计与收活；
   - 全量测试达到 **38/38 通过**。

---

## 四、今日 Git 提交时间线（全部已推 `origin/main`）

| Commit | 概要 |
|---|---|
| `c218d8d` | 接入本地公式 OCR 门禁与 DSH 会话实测 Token 计量 |
| `d8bf605` | 预算上限升至 ¥100、arXiv 429 重试、新增 `--duration-minutes` 定时模式 |
| `f0dcf8c` | 新建本地交互式 Web 控制台（配额/时长/启停/日志） |
| `0ecacb6` | Web 控制台加入 Antigravity 风格动态时间与分段 Token 进度条 |
| `cf72a49` | 窗口内置写单向 API Key / Base URL / Model 配置与连通性探针 |
| `c75d27a` | 最近批次记录与最新入库标准因子增加本地时间显示 |
| `17962dc` | 升级 Prompt v2、修复 Crossref 金融过滤、扩充 arXiv 关键词、放宽 5 年 Beta 窗口 |
| `331135b` | 加入 `tok/s`、实时阅读文章、因子库浏览器、Agent 轨迹窗口、50 池严格切分与周五汇报文档 |
