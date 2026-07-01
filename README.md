# AI-EXACHK Capacity Analyzer

This workspace analyzes Oracle ExaCHK `workload-capacity` ZIP packages and creates per-cluster capacity reports.

## Inputs

Place ExaCHK ZIP files in:

```bash
exachk-data/
```

The current data set contains DEV, DR, and PROD cluster packages.

## Run

Use the Python 3.11 pyenv environment that already has pandas and Plotly:

```bash
PYENV_VERSION=tools-311 python scripts/exachk_analyzer.py
```

Equivalent package entrypoint:

```bash
PYENV_VERSION=tools-311 python -m exachk_analyzer
```

By default, reports include the latest 90 days available in each ExaCHK package. This keeps the report focused on current utilization while retaining enough history for capacity planning.

Optional paths:

```bash
PYENV_VERSION=tools-311 python scripts/exachk_analyzer.py \
  --input-dir exachk-data \
  --output-dir reports/exachk-analysis
```

Full retained history:

```bash
PYENV_VERSION=tools-311 python scripts/exachk_analyzer.py --full-history
```

Different recent window:

```bash
PYENV_VERSION=tools-311 python scripts/exachk_analyzer.py --days 30
```

## Outputs

The analyzer writes:

- `reports/exachk-analysis/index.html`
- `reports/exachk-analysis/<cluster>_capacity_report.html`
- `reports/exachk-analysis/<cluster>_summary.csv`
- `reports/exachk-analysis/<cluster>_timeseries_5min.csv`

Each cluster report includes:

- Executive inventory and threshold summary
- CPU, memory, and cell I/O Plotly charts
- CPU capacity table with available logical CPUs, available physical cores/OCPUs, used logical CPUs, used OCPUs, and busy percentage
- Memory capacity tables with cluster total memory, available memory, used memory, and used percentage
- Top I/O spike diagnostics with read/write throughput, request rates, and isolated-vs-broad classification
- Min, average, max, p95, first sample, and last sample summaries
- Database server metrics found in the ExaCHK package

## Current Thresholds

- CPU: warning 70%, critical 85%
- Memory: warning 80%, critical 90%
- Cell disk I/O utilization: warning 70%, critical 85%
- Storage capacity: warning 80%, critical 90%

The script normalizes parsed workload metrics to 5-minute averages before reporting.
