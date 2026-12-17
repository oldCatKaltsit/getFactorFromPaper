# getFactorFromPaper

从公开论文和授权研报提取量化因子候选。Python 负责采集、去重、解析、规则校验、状态与报告，DSH 或兼容 API 负责提取。候选结果仍需核对原文和回测。

## Windows 快速开始

在仓库根目录打开 PowerShell。使用已安装依赖的 Python 3.10+。首次安装运行 `python -m pip install -r requirements.txt`。如果用了虚拟环境，请在下列脚本命令末尾添加 `-Python .\.venv\Scripts\python.exe`。

```powershell
# 离线测试，不调用模型，模拟结果单独写入 runs/simulation
powershell -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\miner.ps1 check

# 可选，真实联网采集一轮，不调用模型。文献进入后续正式提取的队列
powershell -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\miner.ps1 collect

# 已登录 DSH 的用户先试一篇。此命令会消耗 DSH 额度
python -m src.runner run --daemon --dsh --offline --limit 1 --max-cycles 1
```

最后一条仅处理已有队列和本地投递。没有新文献时会空跑。检查 `runs/status.json` 的 sources.batch、queue 和 errors，确认真实调用成功后选择下面一种方式。

### 方式一，Windows 计划任务

保持电脑开机联网、用户登录，关闭自动睡眠。注册后首次约一分钟触发，之后每十分钟检查一次，登录后也会触发。每轮最多 15 篇，运行中不会并发启动第二份。异常结束可重试，单轮上限两小时。注销后停止，重新登录恢复。若需要无人登录也运行，应另行部署到常开主机。

```powershell
powershell -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\miner.ps1 install -Engine DSH -EnablePaid
powershell -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\miner.ps1 status
powershell -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\miner.ps1 stop
powershell -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\miner.ps1 resume -EnablePaid
powershell -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\miner.ps1 uninstall
```

stop 写入 runs/STOP，已发出的请求可能继续。resume 只清除暂停标记。uninstall 注销 getFactorFromPaper-24h 并保持暂停。任务状态也可在 taskschd.msc 中查看。

### 方式二，前台常驻

```powershell
python -m src.runner run --daemon --dsh --interval 600 --limit 15
```

同一目录只运行一个调度器。不要同时运行旧的单批命令。前台模式需保持终端打开。执行 stop 后等待当前工作完成。异常中断时未完成文献会重试，发生在模型返回与入库之间的中断可能产生重复费用。

## 模型、预算与数据

- DSH 入口要求 dsh --profile headless --help 可用，账号有额度。每次从 stdin 提交一个任务，默认单并发，最多 2。通过独立的只读配置禁用命令、文件、网页及子代理等工具。不会把论文当成脚本执行。DSH 可能在本机留存会话。
- API 模式省略 --dsh，计划任务用 -Engine API。需要 DEEPSEEK_API_KEY，计划任务需要持久化到 Windows 用户环境并重新登录。默认 5 并发，最多 50。核对 config.json 的模型与价格。不要提交真实配置。
- 两种模式均会发送原文片段。只投递可发送给对应模型的文件。DSH 用量取自本次独立会话的 usage，费用按配置单价折算。API 模式按接口回传用量估算。建议同步设置提供方的硬限额。
- 无 config.json 时使用 config.example.json。老配置会继承示例中的 scheduler 默认项，按需复制该节覆盖。默认累计 ¥20、1200 万 tokens，按数据库历史累计；每日 ¥5、300 万 tokens，按电脑本地日期更新。调度器在发出模型请求前预留额度。daily_pause 次日重试，budget_pause 需要核对用量和上限。不要通过删除数据库重置用量。

## 采集范围

| 来源 | 处理逻辑 |
|---|---|
| arXiv | 每两小时查最新 50 条，再轮换关键词查 50 条历史记录，默认每个关键词最多翻 10 页。抓取 PDF 失败可退回摘要。限流延后重试。 |
| Crossref | 每轮按关键词检索 20 条带摘要的期刊记录，按主题初筛并按 DOI 去重。 |
| Google Scholar | 将引用导出的简单 BibTeX 放入 inbox/scholar/。每轮最多核对 10 条，优先 DOI，无 DOI 时要求唯一标题匹配。无可用摘要时手动投递授权 PDF。 |
| [manymore13/report](https://github.com/manymore13/report) | 筛选 eastmoney/week.md，写入 runs/downloads/eastmoney/candidates.csv。默认只列线索。经确认有权下载和处理后，设置 scheduler.report_downloads 为每轮允许下载的严格匹配 PDF 数。只接受 pdf.dfcfw.com 指定格式的 HTTPS 链接。 |
| 本地研报 | 将完整文件放入 inbox/fxbaogao、hibor、eastmoney、yanbaocool、robo、wind、ths、bloomberg、cninfo、other 等子目录。支持 PDF、HTML、MD、TXT，按来源标记并按内容去重。不会代登录这些平台。 |
| 历史目录 | scheduler.catalog 默认 false。打开后读取仓库同级 factor-flow-benchmark/datasets/literature_catalog.json，缺少 PDF 时使用摘录卡片。仅使用可信目录，存在同级 factor-flow-benchmark/flow.py 时会加载其中的证据匹配代码。 |

达到 200 篇待处理积压时暂停大批搜索。失败文章初次尝试后最多再试 3 次，无可用文本且未识别出图片文字时标记 OCR_NEEDED。不同来源的同篇文章不保证语义去重。仅有摘要、线索或摘录的结果不能作为全文复现证据。

## 监控与产出

- **本地交互式 Web 控制台（推荐）**：运行 `powershell -ExecutionPolicy Bypass -File .\scripts\console.ps1`（或 `python -B -m src.web_ui --open`），浏览器自动打开 `http://127.0.0.1:8765/`。支持可视化调整每日/累计费用与 Token 上限、连续运行时长（如 2 小时自动收尾）、并发数、搜索翻页周期，一键启动/优雅暂停、清除搜索冷却、导出 CSV/周报并实时查看进度条与日志（仅绑定本机，不暴露任何 API Key）。
- 打开 runs/dashboard.html 查看静态状态快照、更新时间、文献与证据数量、各来源异常。每分钟刷新，页面可访问不表示进程仍在运行。
- runs/status.json、schedule.json、cycles-YYYY-MM.jsonl 分别是最近状态、增量游标和每轮记录。degraded 时检查 errors 中失败的来源或积压记录，其他来源仍可工作。
- runs/state.sqlite 保存队列、因子和调用日志。runs/outputs/ 下有 factors_meta.csv、factors_ir.jsonl、blocked_records.jsonl、operator_gaps.jsonl。
- 每天本地 18 时以后首次完成调度时写入 runs/daily-YYYY-MM-DD.md，当天后续更新。执行 `python -m src.runner export --with-report` 输出额外用量与周报草稿。
- [DSH Skill](skill/quant-factor-miner/SKILL.md) 可用 scripts/install_dsh_skill.ps1 安装，覆盖同名文件前先备份。独立安装缺少外部基准数据时会跳过对应的回归测试。

## 图片公式与用量核对

在项目根目录运行一次 `powershell -ExecutionPolicy Bypass -File .\scripts\install_ocr.ps1`，下载并校验 [Tesseract 英文识别数据](https://github.com/tesseract-ocr/tessdata_best/blob/main/eng.traineddata)。默认使用本地 runs/tessdata，环境变量 TESSDATA_PREFIX 可指定已有目录。未安装时只读原生文字。识别在本机执行，送给模型的节选会包含识别文本。

- PDF 前 60 页最多识别 12 幅较大图片或缺少文字的页面。英文 OCR 对公式符号、上下标、中文及矢量图有局限。已有纯文本缓存仍可补充识别，已完成的文献不会自动重跑。
- 原生文字与 OCR 转写分开存储。对照原文页码检查输出目录 blocked_records.jsonl 的 E_OCR_REVIEW，重点核对运算符和小数。涉及图片的候选需人工复核。扫描页没有识别出文字时保留 OCR_NEEDED。
- 使用已登录 DSH 的同一 Windows 用户运行。计划任务要求该用户已登录。headless 通过本地凭据服务登录，不保存密钥到项目。只读模式下 17 项工具保持禁用。
- Python 3.14 及以上使用标准库 zstd，旧版 Python 需按 requirements.txt 安装 zstandard。支持 DSH v4 压缩会话。每次调用在唯一临时目录下执行，按目录定位对应会话，只累计 assistant/message 顶层 usage，忽略重复流事件。
- telemetry.usage_source 中 dsh_session 为实测，legacy_estimate 为旧版本字节估算，unavailable 表示无可信用量（数值栏占位为 0，实际消耗未知）。累计预算保留历史记录，发起请求前仍会预留预算。费用按配置估算。DSH 内部推理长度可能超过预留，请另设服务端限额。
- runs/status.json 出现 dsh_pause 时，missing_credential 需在同一账户重新登录，usage_unavailable 需核对会话保存路径、格式和用量。两者都会创建 runs/STOP。已发出的并发调用可能完成。排查完经确认再执行 `.\scripts\miner.ps1 resume -EnablePaid`。此命令会允许已安装的计划任务在下次触发时继续。
