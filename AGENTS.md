# Agent Engineering & Nightly Workflow Rules (`getFactorFromPaper`)

All human contributors and autonomous agents (daytime or 24h overnight runs) MUST follow these repository rules:

## 1. Branch & PR Discipline
- **NEVER push code directly to `main`**. `main` is a protected branch updated strictly via reviewed Pull Requests that pass GitHub Actions CI.
- **Branch naming**:
  - Overnight autonomous coding: `agent/nightly-YYYYMMDD-<short-topic>`
  - Overnight Recursive Self-Improvement (RSI) experiments: `rsi/YYYYMMDD-<short-topic>`
  - Regular features / fixes / chores: `feat/<topic>`, `fix/<topic>`, `chore/<topic>`
- Every overnight run MUST finish by pushing its feature branch and opening a PR using `.github/PULL_REQUEST_TEMPLATE.md`, including exact telemetry/metric diffs and test outputs for morning human review.

## 2. GitHub Pages Snapshot Isolation (`gh-pages`)
- Static dashboard snapshots (`index.html`, `.nojekyll`, `data/snapshot.json`, `data/factors_meta.csv`) live **exclusively** on the `gh-pages` branch.
- Publish snapshots ONLY via `python scripts/export_pages_snapshot.py --push` (or the Web UI auto-sync), which uses git plumbing to update `gh-pages` without touching `main` or the active working tree.
- NEVER commit `docs/data/snapshot.json` or `docs/data/factors_meta.csv` to `main` or any code PR.

## 3. Verification, Telemetry & RSI Guardrails
- Run the full offline unit test suite before pushing or opening a PR:
  ```bash
  python -m unittest discover -s tests -p "test_*.py" -q
  ```
- For RSI / prompt / extraction optimization runs:
  - **Eval Isolation**: NEVER modify frozen benchmark graders or holdout evaluation sets to inflate metrics.
  - **Keep/Discard Gate**: Keep a commit only when target metrics improve and zero safety/regression guardrails degrade; log every hypothesis (kept or discarded) to the experiment ledger.
  - **Circuit Breaker**: Enforce max iterations, wall-clock window, and consecutive-failure stops.

## 4. Security Boundaries
- NEVER commit `config.json`, `.env*`, `runs/`, `inbox/`, `*.sqlite*`, API keys, Bearer tokens, internal company IPs, or local absolute paths.
