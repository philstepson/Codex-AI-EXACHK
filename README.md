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
PYENV_VERSION=tools-311 python scripts/check_environment.py
```

Run this preflight before every report generation. It checks that an isolated virtual environment is active, the Python version, `pandas` and `plotly` requirements, source ZIP integrity and workload-capacity contents, plus report-output write access. Resolve any reported issue before continuing.

The repository normally uses the existing `tools-311` pyenv environment. To repair missing packages there:

```bash
PYENV_VERSION=tools-311 python -m pip install -r requirements.txt
```

If that environment is not available but Python 3.11+ is installed, create a project-local environment instead:

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python scripts/check_environment.py
.venv/bin/python scripts/exachk_analyzer.py
```

If Python 3.11 is missing, install it through your approved OS package manager or pyenv first, then create the `.venv`. The preflight prints these recovery paths when it detects a problem.

Then generate the report:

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

Autoscale planning defaults to the ODyS `maxthreshold` convention of 80% CPU and a 4 OCPU cluster floor:

```bash
PYENV_VERSION=tools-311 python scripts/exachk_analyzer.py \
  --autoscale-target-pct 80 \
  --autoscale-floor-ocpus 4
```

## Outputs

The analyzer writes:

- `reports/exachk-analysis/index.html`
- `reports/exachk-analysis/<cluster>_capacity_report.html`
- `reports/exachk-analysis/plots/<cluster>/html/<cluster>_standalone_plots.html`
- `reports/exachk-analysis/<cluster>_autoscale_plan.csv`
- `reports/exachk-analysis/<cluster>_autoscale_occurrences.csv`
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

The standalone Plotly page adds:

- Cluster-level OCPU autoscale plan using 5-minute CPU peaks
- OCPU setting occurrence distribution with cluster-total and per-node values
- Recommended ODyS parameters using `maxthreshold=80`, `minthreshold=60`, `minocpu=4`, `loadtype=max`, and a 5-minute interval
- 5-minute and hourly CPU peak/valley charts
- Cluster memory used chart
- Cell R/W IOPS chart
- ASM storage-used snapshot from `a_asm_capacity_data.out`

Autoscale logic treats current measured cluster total OCPUs as the license ceiling. The recommended cluster total OCPU setting is capped at that ceiling, never goes below the configured floor, and remains divisible by the database server count so both servers keep equal OCPU allocation. Per-node OCPUs may be odd, for example 3 OCPUs per node is 6 OCPUs cluster total.

## Current Thresholds

- CPU: warning 70%, critical 85%
- Memory: warning 80%, critical 90%
- Cell disk I/O utilization: warning 70%, critical 85%
- Storage capacity: warning 80%, critical 90%

The script normalizes parsed workload metrics to 5-minute averages before reporting.
