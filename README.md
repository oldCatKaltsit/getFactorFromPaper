# getFactorFromPaper

> **在线可视化看板（GitHub Pages 只读快照）**：<https://oldcatkaltsit.github.io/getFactorFromPaper/>

从公开论文、券商研报与授权研报中提取量化因子候选，并完成证据核验、质量分级与标准化导出。候选因子仍需人工核对原文与回测表现；本项目聚焦候选挖掘与证据门禁，不承诺回测收益。

## 1. 项目简介 & 在线可视化看板

### 架构核心：常量自动化、变量智能化

- **常量自动化（0 Token）**：文献采集、PDF/HTML 解析切片、L0/L1 因子去重、DSL AST 静态校验、原文证据门禁、脱敏快照导出与 GitHub Pages 同步，全部由确定性 Python 脚本完成。
- **变量智能化**：仅“从原文高价值片段提取因子公式与元数据”调用大模型；模型输出仍需经过确定性校验与证据门禁。

### 典型数据流

1. **采集**：Scout 从多来源获取文献，写入本地队列与原始文件；
2. **解析切片**：解析 PDF/HTML，定位高价值页面与片段；
3. **模型提取**：Reader 调用 OpenAI 兼容模型，提取因子公式与元数据；
4. **确定性门禁**：执行原文证据核验、DSL AST 校验、L0/L1 去重与三色分级；
5. **落库导出**：结果写入 `runs/state.sqlite` 与 `runs/outputs/`，并按需生成脱敏 Pages 快照。

### 在线看板边界

- 在线看板为 **GitHub Pages 纯静态只读快照**，数据源为脱敏后的 `docs/data/snapshot.json` 与 `docs/data/factors_meta.csv`。
- 页面不包含 API Key、内网地址或后台执行能力；所有采集与模型调用均在本机或内部服务完成。

## 2. 当前主力运行方式：Windows 一键启动本地 50 并发双引擎控制台（推荐）

### 2.1 环境与启动

前置要求：Python 3.10+，在仓库根目录执行：

```powershell
python -m pip install -r requirements.txt
```

启动与停止：

```powershell
# 双击根目录 start_console.bat，或命令行启动
python scripts/launcher.py
# 浏览器自动打开 http://127.0.0.1:8765/

# 双击根目录 stop_console.bat，或命令行优雅停止
python scripts/launcher.py stop
```

控制台默认仅绑定本机 `127.0.0.1`，不对外暴露；如需更换端口，可在启动时传入 `--port`。

### 2.2 运行位置与双引擎架构

- **默认运行在本地电脑控制台**：纯 Python + SQLite，无重型外部依赖；后续可直接迁移至公司常开服务器，实现 7×24 运行。
- **50 并发双引擎**：采集线程（Scout，可调 1–20 路）与阅读线程（Reader，占用剩余并发）完全解耦并持续并行运行，采集与因子提取互不阻塞。
- **单调度器**：同一仓库目录只运行一个调度器；避免重复启动控制台或并行运行旧版单批命令。
- **模型接入**：支持任意 OpenAI 兼容接口，例如公司内网部署的 DeepSeek / `company-auto`，或官方 DeepSeek API。内置 **512k 上下文防 OOM 守卫**、**180s 超时快切紧凑模式（输出上限 4096）**，且绝不自动切换到未授权的外部接口。

### 2.3 控制台能力

- 在线配置 API Key，仅保存到本地且被 `.gitignore` 忽略的 `config.json`；
- 调节每日 / 累计费用与 Token 上限，支持 `0 = 无上限` 及一键解限；
- 实时查看 tok/s、Agent 活动轨迹、国内 / 海外配比、绿黄红因子库与算子缺口；
- 一键启动、优雅暂停、重置搜索冷却、导出 CSV / 报告，并查看实时日志与队列状态。

### 2.4 主要状态与产物

- `runs/state.sqlite`：文献队列、因子记录、去重与调用日志；
- `runs/status.json`、`runs/dashboard.html`：最新运行状态与静态状态页；
- `runs/outputs/`：`factors_meta.csv`、`factors_ir.jsonl`、`blocked_records.jsonl`、`operator_gaps.jsonl` 等标准化产物；
- 需要额外用量与周报草稿时，可执行 `python -m src.runner export --with-report`；
- `src/web_ui.py`：本地控制台与 API；`src/scheduler.py` / `src/runner.py`：双引擎调度、采集与提取主流程；
- `src/pages_snapshot.py`：脱敏快照导出、泄漏检查与 Git 推送；`scripts/`：启动、DSH Skill 与 OCR 脚本。

## 3. GitHub Pages 在线看板自动同步机制

### 3.1 自动刷新（常量脚本，0 Token，独立 `gh-pages` 分支）

在本地 Web 控制台勾选「自动同步 GitHub Pages 快照」后，默认每 **30 分钟**检查一次，仅当**因子数**或**已读文献数**发生变化时触发。后台自动执行：

1. 只读读取 `runs/state.sqlite`，脱敏导出本地 `docs/data/snapshot.json` 与 `docs/data/factors_meta.csv`（均被 `.gitignore` 忽略，不污染代码分支）；
2. 写入前强制执行 fail-closed 防泄漏扫描，拦截 API Key、Bearer Token、内网 / 私网 IP、本地文件路径以及 CSV 公式注入；
3. 通过 Git 底层对象写入（`hash-object` / `mktree` / `commit-tree`）**不切换当前工作分支、不触碰工作区与 `main`**，仅将 `index.html`、`.nojekyll` 与 `data/` 推送至独立 `gh-pages` 分支；严格禁止向 `main`/`master` 直推快照，推送异常仅记录日志，绝不中断挖掘主流程。

### 3.2 手动触发

在控制台点击「立即推送一次 Pages」，或在命令行运行：

```powershell
# 仅导出本地检查，不提交、不推送
python scripts/export_pages_snapshot.py

# 导出并推送脱敏快照到独立 gh-pages 分支（不触碰 main）
python scripts/export_pages_snapshot.py --push
```

### 3.3 同步边界

- 自动同步由本地调度器执行；`config.json` 与 `.env*` 的内容不会进入快照；
- 对比 `gh-pages` 语义内容无变化（忽略 `generated_at` 时间戳）时跳过提交与推送；
- 推送失败只记录日志，不回滚本地导出，也不影响采集与提取主流程；
- 自动同步检查间隔可在控制台调整为 5–1440 分钟，默认 30 分钟。

## 4. 国内中低频采集策略、质量分级与去重门禁

### 4.1 国内优先与 6 级来源权重

| 层级 | 来源类型 | 典型渠道 / 说明 |
|---|---|---|
| 1 | 私募研报 | 私募排排网、华年私募等 |
| 2 | 国内金工实务 | 好买基金等 |
| 3 | 券商金工研报 | 东方财富、新浪等 |
| 4 | 国内高校 OA 全文 PDF | OpenAlex 等开放获取检索 |
| 5 | 中国 / A 股主题 arXiv | 中国、A 股相关预印本 |
| 6 | 海外公开文献 | 国际期刊、arXiv 等公开来源 |

前台支持按 **9:1**（或自定义比例）动态控制国内 / 海外采集配比。

### 4.2 三色质量分级与双核验严格模式

系统自动按 **DSL 通过、原文引文 + 数值核验、中低频适配与团队影响分** 标注 **绿 / 黄 / 红** 三色质量等级，并支持在本地控制台人工覆写。严格模式下，缺证据、数值不一致或 DSL 不通过的候选不会被当作可复现因子放行。

### 4.3 L0/L1 因子去重 + 算子缺口闭环

- **L0**：基于规范化 DSL AST 哈希去重，识别结构等价的公式；
- **L1**：基于数值指纹去重，识别不同写法但数值等价的因子；
- 论文中出现但算子库尚未收录的算子，自动沉淀至 `operator_gaps.jsonl`，形成算子缺口闭环。

## 5. 兼容模式（可选）

- **纯净 DSH 无头引擎**：支持 `-Engine DSH`，受限于单机 2 并发，可用于纯净 Agent 复现演示；无独立 API Key 时使用当前 Windows 用户的 DSH 登录凭据。
- **Windows 计划任务**：可通过 `scripts/miner.ps1` 注册、查看、停止、恢复与卸载无人值守任务，例如：

  ```powershell
  powershell -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\miner.ps1 install -Engine DSH -EnablePaid
  powershell -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\miner.ps1 status
  powershell -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\miner.ps1 stop
  powershell -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\miner.ps1 resume -EnablePaid
  powershell -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\miner.ps1 uninstall
  ```

- **DSH Skill 安装**：运行 `scripts/install_dsh_skill.ps1`，覆盖同名文件前会先备份。
- **可选图片 OCR**：运行 `scripts/install_ocr.ps1` 安装 Tesseract 英文识别数据；未安装时仅读取 PDF 原生文字，OCR 结果仍需人工复核。

## 6. 安全与仓库边界

- `config.json`、`.env*`、`runs/`、`inbox/` 均已在 `.gitignore` 中，绝不提交真实密钥、内网 IP 或内部原始文件。
- GitHub Pages 只接收经过脱敏和 fail-closed 扫描的 `docs/data/` 快照；`config.json` 不会被导出脚本读取。
- 真实 API Key 仅保留在本地 `config.json`；公开页面与仓库中不出现密钥、Bearer Token 或内网地址。
- 发布前请确认 `docs/data/` 不会被提交到 `main`，在线看板数据统一由独立 `gh-pages` 分支承载。

## 7. 分支结构与 24h Agent / PR 协作规范

为支持「白天排计划与 PR 审查、夜间 Agent 无人值守迭代」，仓库严格执行代码与数据分支分离：

| 分支模式 | 用途 | 合并 / 推送规则 |
|---|---|---|
| `main` | 主干代码（受保护） | **严禁直推**；仅接受通过 GitHub Actions CI 并经人工 Review 的 PR 合并 |
| `gh-pages` | GitHub Pages 静态看板与脱敏快照 | 仅由 `scripts/export_pages_snapshot.py --push` 或控制台自动推送，不存放源码 |
| `agent/nightly-YYYYMMDD-<topic>` | 夜间无人值守 Agent 开发分支 | 夜间完成代码与单测后自动提 PR，白天由人工核实细节与埋点 |
| `rsi/YYYYMMDD-<topic>` | 夜间 RSI 自优化实验分支 | 附带实验账本与指标对比后提 PR，严禁修改只读评测集 |
| `feat/*`、`fix/*`、`chore/*` | 日常人工或协同开发分支 | 通过 PR 合并至 `main` |

详见仓库根目录 [AGENTS.md](AGENTS.md) 与 `.github/PULL_REQUEST_TEMPLATE.md`。
