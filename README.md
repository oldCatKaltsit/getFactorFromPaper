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
- 两种模式均会发送原文片段。只投递可发送给对应模型的文件。DSH 的 token 栏使用输入输出 UTF-8 字节数作估算，费用按配置折算，无法反映内部推理和真实账单。API 模式按接口回传用量估算。建议同步设置提供方的硬限额。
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

达到 200 篇待处理积压时暂停大批搜索。失败文章初次尝试后最多再试 3 次，扫描件标记 OCR_NEEDED。不同来源的同篇文章不保证语义去重。仅有摘要、线索或摘录的结果不能作为全文复现证据。

## 监控与产出

- 打开 runs/dashboard.html 查看状态快照、更新时间、文献与证据数量、各来源异常。每分钟刷新，页面可访问不表示进程仍在运行。
- runs/status.json、schedule.json、cycles-YYYY-MM.jsonl 分别是最近状态、增量游标和每轮记录。degraded 时检查 errors 中失败的来源或积压记录，其他来源仍可工作。
- runs/state.sqlite 保存队列、因子和调用日志。runs/outputs/ 下有 factors_meta.csv、factors_ir.jsonl、blocked_records.jsonl、operator_gaps.jsonl。
- 每天本地 18 时以后首次完成调度时写入 runs/daily-YYYY-MM-DD.md，当天后续更新。执行 `python -m src.runner export --with-report` 输出额外用量与周报草稿。
- [DSH Skill](skill/quant-factor-miner/SKILL.md) 可用 scripts/install_dsh_skill.ps1 安装，覆盖同名文件前先备份。独立安装缺少外部基准数据时会跳过对应的回归测试。
