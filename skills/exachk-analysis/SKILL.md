---
name: exachk-analysis
description: Analyze Oracle ExaCHK workload-capacity ZIP collections for Exadata capacity planning. Use when Codex needs to inspect ExaCHK/AHF workload-capacity archives, generate per-cluster HTML reports, refresh 5-minute CSV summaries, or explain CPU, memory, and cell I/O capacity signals.
---

# ExaCHK Analysis

## Workflow

1. Read `AGENTS.md`, `README.md`, and `notes.md` first.
2. Treat `exachk-data/*.zip` as the source of truth. Read ZIP members directly; do not manually unzip the large archives unless debugging a parser issue.
3. Before every analysis run, validate the local OS and Python environment from the project root:

```bash
PYENV_VERSION=tools-311 python scripts/check_environment.py
```

The preflight verifies an active virtual environment, Python 3.11+, required `pandas` and `plotly` versions, analyzer presence, readable workload-capacity ZIPs with `outfiles` data, and a writable report destination. Stop and resolve any failure before running the analyzer.

## Environment Setup and Recovery

When preflight fails, explain the failed checks and guide the user through the smallest applicable fix. Do not proceed with report generation until the preflight passes.

Prefer the existing `tools-311` pyenv environment when it is available:

```bash
PYENV_VERSION=tools-311 python -m pip install -r requirements.txt
PYENV_VERSION=tools-311 python scripts/check_environment.py
```

If `tools-311` is missing but Python 3.11+ is available, create an isolated project environment rather than installing packages into the system Python:

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python scripts/check_environment.py
```

If Python 3.11 is missing, tell the user that it must first be installed through their approved OS package manager or pyenv; then create `.venv` using the commands above. For a missing or corrupt ZIP, ask the user to provide or restore the ExaCHK workload-capacity archive. For an unwritable output path, ask for a writable destination and rerun preflight with `--output-dir <path>`.

Installing Python or packages changes the user's OS environment. Explain the command and obtain approval before making those changes; afterward, rerun the preflight and report its result.

4. Run the current analyzer from the project root:

```bash
PYENV_VERSION=tools-311 python scripts/exachk_analyzer.py
```

Equivalent package entry point:

```bash
PYENV_VERSION=tools-311 python -m exachk_analyzer
```

5. Default output is the latest 90 days, written to `reports/exachk-analysis/`.
6. Use `--days N` for another recent window or `--full-history` for all retained history.
7. Use `--autoscale-target-pct N` and `--autoscale-floor-ocpus N` to tune cluster-level OCPU autoscale planning. Defaults follow ODys.pdf: 80% max CPU and a 4 OCPU cluster floor.

## Current Report Scope

Default reports include:

- Executive inventory and threshold summary.
- CPU, memory, and cell I/O Plotly charts.
- Database-server CPU capacity with available logical CPUs, available physical cores/OCPUs, used logical CPUs, used OCPUs, and busy percentage.
- Storage-cell CPU utilization as percentage only because the current packages do not include matching cell CPU core-count inventory.
- Cluster and per-server memory capacity using `memTotal` and `memAvailable`; report total, available, used, and used percentage.
- Top I/O spike diagnostics with read/write MB/sec, read/write requests/sec, and isolated-vs-broad classification.
- Min, average, max, p95, first sample, and last sample summaries.
- Database-server capacity metrics found in the ExaCHK package.
- Standalone Plotly pages under `reports/exachk-analysis/plots/<cluster>/html/` with cluster-level OCPU autoscale planning, OCPU setting occurrence percentages, recommended ODyS parameters, 5-minute and hourly CPU views, cluster memory, R/W IOPS, and ASM storage-used snapshot.
- Autoscale CSVs named `<cluster>_autoscale_plan.csv` and `<cluster>_autoscale_occurrences.csv`.

Network metrics are intentionally excluded from default reporting because they were not a primary planning concern and were the largest processing-cost input. The analyzer still has an explicit `--include-network` flag for future investigation, but do not mention network in default report summaries unless that flag was used.

## Interpretation Rules

- CPU busy percentage is calculated as `100 - %idle`.
- `CPU(s)` from Linux `lscpu` means logical CPUs / hardware threads.
- Physical cores/OCPUs are calculated as `Socket(s) x Core(s) per socket`.
- For the current Exadata data, each DB server has `32` logical CPUs and `16` physical cores/OCPUs.
- Capacity planning should size against the busiest database server, not the cluster average, because many workloads do not parallelize evenly across both RAC nodes.
- Autoscale planning is cluster-level because OCPU settings apply evenly across database servers.
- Treat measured cluster OCPUs from ExaCHK inventory as the license ceiling unless the user provides a different license limit.
- Use the ODyS defaults from `ODys.pdf`: 80% `maxthreshold`, 60% `minthreshold`, `loadtype=max`, and a 4 OCPU cluster floor.
- Keep recommended cluster total OCPU settings divisible by node count so all database servers retain equal OCPU allocation; per-node OCPUs may be odd.
- Memory used is `memTotal - memAvailable`.
- ASM storage capacity comes from `outfiles/a_asm_capacity_data.out`; it is a collection-time snapshot, not a 5-minute series.
- Cell I/O spikes should be interpreted by comparing the top disk to other disks on the same storage cell at the same timestamp.

## Verification

Run:

```bash
PYENV_VERSION=tools-311 python scripts/check_environment.py
PYENV_VERSION=tools-311 python -m py_compile scripts/exachk_analyzer.py
PYENV_VERSION=tools-311 python scripts/exachk_analyzer.py
```

Then check:

```bash
find reports/exachk-analysis -maxdepth 1 -type f -print | sort
rg -n "CPU Capacity and Busy OCPUs|Cluster Memory Capacity|Top I/O Spikes" reports/exachk-analysis/*_capacity_report.html
rg -n "Cluster OCPU Autoscale Plan|R/W IOPS|Storage Used" reports/exachk-analysis/plots/*/html/*_standalone_plots.html
```

Expected report index:

```text
reports/exachk-analysis/index.html
```

## Thresholds

Use these planning guardrails unless the user provides customer-specific thresholds:

- CPU: warning 70%, critical 85%.
- Memory: warning 80%, critical 90%.
- Cell disk I/O utilization: warning 70%, critical 85%.
- Storage capacity: warning 80%, critical 90%.
