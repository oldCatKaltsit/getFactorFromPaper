# getFactorFromPaper

从论文及研报中提取候选量化因子。程序负责文档解析、去重、DSL 校验和导出，模型负责从文献片段提取候选公式。导出的因子仍需核对原文和回测。

## 本地验证

在仓库根目录打开 PowerShell，使用 Python 3.10 或更高版本。

```powershell
Set-Location getFactorFromPaper
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

测试使用临时目录和模拟模型。独立使用时，缺少外部 factor-flow-benchmark 的对照测试会跳过，原文校验采用内置的简化匹配。仅在仓库旁配置可信的基准代码，程序会自动加载同级目录中的 factor-flow-benchmark/flow.py。

## 运行

将获准处理的 PDF、HTML 或 TXT 放入 inbox 目录。以下命令使用本地模拟模型，验证处理流程。模拟结果仅供测试，实际运行前请另建工作副本或使用独立数据库和输出目录，以免混入模拟记录。

```powershell
New-Item -ItemType Directory -Force inbox
.\.venv\Scripts\python.exe -m src.runner ingest
.\.venv\Scripts\python.exe -m src.runner run --mock --workers 2 --limit 5
.\.venv\Scripts\python.exe -m src.runner export --with-report
```

真实提取前将 config.example.json 复制为 config.json，核对模型、价格与预算，通过环境变量 DEEPSEEK_API_KEY 提供密钥。移除 --mock 后会向配置的服务发送文献片段并产生费用。使用 --arxiv 采集公开论文时需联网。--catalog 需要另行提供外部文献目录。

## 结果与复现

- runs/outputs/factors_meta.csv 和 factors_ir.jsonl 保存 18 列元数据与结构化公式。
- blocked_records.jsonl、operator_gaps.jsonl 和 usage_report.md 分别记录校验问题、算子缺口和用量。
- [DSH 操作说明](skill/quant-factor-miner/SKILL.md) 与 scripts/install_dsh_skill.ps1 可用于本地安装。安装前请备份同名 Skill。
- 本仓库仅提供 CSV 表头。文献、内部样本、密钥、运行数据库和历史输出保留在本地。
