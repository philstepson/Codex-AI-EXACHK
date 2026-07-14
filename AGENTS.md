Problem: 

REad data collected wit Oracle EXACHK utility . Thsi utility captures data from the Oracle Exadata hardware about the state of the hardware, storage subsystems storage Servers, Database servers and databases etc. review he document - /Users/PWSTEPHE/codex/AI-EXACHK/Exachk-comand.\ .md

This wil discuss what data wa colected etc.

Pertenant Data:
We are using the information from exachk to deterrmine currently used resources, especially CPU, memory, I/O and Storage. There is additinal data for networks and others whicis of interest as well but I'll let you tell me. We need to create graphs of the 5 min intervals using Plotly Python so we can determine the curren utilization for each resource to make capacity planning plans. The data from three Exadata clusters, each on a different machine and is contained in a xzip file with the cluster name. rhe collected exachk data exists in /Users/PWSTEPHE/codex/AI-EXACHK/exachk-data

Determine Bet Metrics: prepare report s and summaries of teh exachk data, especially the most pertinent data with graphs and plots or whatever appropriate format will convey the most information and meaning.

Environment preflight:

Before generating or refreshing reports, run `PYENV_VERSION=tools-311 python scripts/check_environment.py`. Do not proceed if it fails. The preflight checks an isolated virtual environment, Python 3.11+, required Python packages, readable workload-capacity ZIP inputs, and report-output write access. When any element is missing, guide the user through the smallest applicable setup step: prefer the existing `tools-311` environment; otherwise create `.venv` with Python 3.11 and install `requirements.txt`. Explain and obtain approval before installing Python or packages, then rerun preflight.
