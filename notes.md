# AI-EXACHK Handoff Notes

Last updated: 2026-07-01

## Current Goal

Analyze Oracle ExaCHK `workload-capacity` ZIP files for Exadata capacity planning and generate one HTML report per cluster.

Source ZIPs are in:

```text
exachk-data/
```

Current reports are generated in:

```text
reports/exachk-analysis/
```

Open:

```text
reports/exachk-analysis/index.html
```

## Current Analyzer

Primary implementation:

```bash
PYENV_VERSION=tools-311 python scripts/exachk_analyzer.py
```

Equivalent package entrypoint:

```bash
PYENV_VERSION=tools-311 python -m exachk_analyzer
```

Default behavior:

- Latest 90 days from each ExaCHK package.
- Network metrics excluded from default reports.
- Outputs per-cluster HTML reports, standalone Plotly plot pages, autoscale CSVs, summary CSVs, and focused 5-minute time-series CSVs.

Useful options:

```bash
PYENV_VERSION=tools-311 python scripts/exachk_analyzer.py --days 30
PYENV_VERSION=tools-311 python scripts/exachk_analyzer.py --full-history
PYENV_VERSION=tools-311 python scripts/exachk_analyzer.py --include-network
PYENV_VERSION=tools-311 python scripts/exachk_analyzer.py --autoscale-target-pct 80 --autoscale-floor-ocpus 4
```

## Report Scope

Default reports include:

- Executive inventory and threshold summary.
- CPU, memory, and cell I/O Plotly charts.
- Database-server CPU capacity with available logical CPUs, available physical cores/OCPUs, used logical CPUs, used OCPUs, and busy percentage.
- Storage-cell CPU utilization as percentage only, because these packages do not include matching cell CPU core-count inventory.
- Cluster and per-server memory capacity based on `memTotal` and `memAvailable`.
- Top I/O spike diagnostics with read/write MB/sec, read/write requests/sec, and isolated-vs-broad classification.
- Operator summaries with min, average, max, p95, first sample, and last sample.
- Standalone Plotly pages under `reports/exachk-analysis/plots/<cluster>/html/` with autoscale plan, OCPU occurrence distribution, recommended ODyS parameters, CPU 5-minute and hourly views, cluster memory, R/W IOPS, and ASM storage used.

## Interpretation Decisions

- Default capacity-report CPU summaries still show the busiest database server.
- Autoscale planning is cluster-level because OCPU changes apply evenly across database servers.
- `CPU(s)` from Linux `lscpu` is logical CPUs / hardware threads.
- Physical cores/OCPUs are `Socket(s) x Core(s) per socket`.
- For these clusters, each database server has 32 logical CPUs and 16 physical cores/OCPUs.
- Used OCPUs are calculated as `busy percent x available OCPUs`.
- Autoscale uses the ODyS default 80% `maxthreshold`, 60% `minthreshold`, a 4 OCPU cluster floor, `loadtype=max`, and current measured cluster OCPUs as the license ceiling.
- Recommended cluster total OCPU settings are divisible by node count so database servers keep equal OCPU allocation; per-node OCPUs may be odd.
- Memory used is calculated as `memTotal - memAvailable`.
- ASM storage used is parsed from `outfiles/a_asm_capacity_data.out`; it is a collection-time snapshot, not a 5-minute time series.
- Cell I/O spike diagnostics distinguish isolated disk hot spots from broad cell events.
- Network was removed from the default report because it is not currently a planning focus and was the largest processing-cost input.

## Current 90-Day Highlights

Database-server CPU peak:

- DEV: `srfdcx02dbadm01`, 57.19%, about 9.15 used OCPUs of 16.
- DR: `srbdcx01dbadm01`, 59.72%, about 9.56 used OCPUs of 16.
- PROD: `srfdcx01dbadm01`, 63.99%, about 10.24 used OCPUs of 16.

Cluster memory context:

- DEV: 2,079.4 GB total, 603.6 GB average used, 906.3 GB max used.
- DR: 2,069.8 GB total, 819.7 GB average used, 825.5 GB max used.
- PROD: 2,078.5 GB total, 589.9 GB average used, 846.6 GB max used.

Notable I/O finding:

- DEV had an isolated write-heavy disk spike on `srfdcx02celadm01 / CD_08_srfdcx02celadm01` at 2026-05-14 21:05 UTC, reaching 99.6% I/O utilization.

## Validation Commands

```bash
PYENV_VERSION=tools-311 python -m py_compile scripts/exachk_analyzer.py
PYENV_VERSION=tools-311 python scripts/exachk_analyzer.py
PYENV_VERSION=tools-311 python -m exachk_analyzer --help
rg -n "CPU Capacity and Busy OCPUs|Cluster Memory Capacity|Top I/O Spikes" reports/exachk-analysis/*_capacity_report.html
rg -n "Cluster OCPU Autoscale Plan|R/W IOPS|Storage Used" reports/exachk-analysis/plots/*/html/*_standalone_plots.html
```

## Next Session Reminder

The local workspace was cleaned up to preserve disk space. The ExaCHK ZIP files and generated reports were removed locally because the source ZIPs are available in SharePoint and reports are reproducible.

To regenerate reports:

1. Copy the ExaCHK ZIP files back into `exachk-data/`.
2. Run:

```bash
PYENV_VERSION=tools-311 python scripts/exachk_analyzer.py
```

3. Open:

```text
reports/exachk-analysis/index.html
```

Planned next review:

- Show them to colleagues.
- Collect feedback on readability and whether standalone autoscale, CPU, memory, storage, and IOPS views are intuitive.
- Confirm that the ODyS-derived 80% CPU target, 60% scale-down threshold, and 4 OCPU floor match the desired autoscale planning convention.
- Adjust labels, tables, chart placement, or executive summaries based on feedback.

## Git Status

This directory has been initialized as a local Git repository on branch `main`.

Large source data and generated reports are ignored by `.gitignore`:

- `exachk-data/*.zip`
- `reports/`
- `.venv/`
- Python caches

To push, add a GitHub remote first:

```bash
git remote add origin <github-url>
git push -u origin main
```
