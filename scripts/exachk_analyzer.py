#!/usr/bin/env python3
"""Generate capacity-planning reports from ExaCHK workload-capacity ZIPs."""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable

import pandas as pd
import plotly.graph_objects as go
from plotly.offline import plot
from plotly.subplots import make_subplots


SAMPLE_INTERVAL = "5min"
SAMPLE_INTERVAL_MS = 5 * 60 * 1000
OUTPUT_COLUMNS = [
    "cluster",
    "source",
    "host",
    "entity",
    "metric",
    "timestamp",
    "value",
]

CPU_WARN = 70.0
CPU_CRIT = 85.0
MEM_WARN = 80.0
MEM_CRIT = 90.0
CELL_IO_WARN = 70.0
CELL_IO_CRIT = 85.0
STORAGE_WARN = 80.0
STORAGE_CRIT = 90.0
AUTOSCALE_TARGET_PCT = 80.0
AUTOSCALE_MIN_THRESHOLD_PCT = 60.0
AUTOSCALE_FLOOR_OCPUS = 4.0
REPORT_TIMESERIES_METRICS = {
    "cpu_used_pct",
    "memory_used_pct",
    "memTotal",
    "memAvailable",
    "CD_IO_UTIL",
    "CD_IO_BY_R_LG_SEC",
    "CD_IO_BY_R_SM_SEC",
    "CD_IO_BY_W_LG_SEC",
    "CD_IO_BY_W_SM_SEC",
    "CD_IO_RQ_R_LG_SEC",
    "CD_IO_RQ_R_SM_SEC",
    "CD_IO_RQ_W_LG_SEC",
    "CD_IO_RQ_W_SM_SEC",
    "network_total_mb_sec",
    "asm_total_mb",
    "asm_free_mb",
    "storage_used_pct",
    "DS_TEMP",
    "DS_CPU_COUNT",
}


@dataclass(frozen=True)
class ClusterInput:
    cluster: str
    zip_path: Path
    root: str


class Aggregator:
    def __init__(self) -> None:
        self._data: dict[tuple, list[float]] = {}

    def add(
        self,
        cluster: str,
        source: str,
        host: str,
        entity: str,
        metric: str,
        timestamp_ms: int,
        value: object,
    ) -> None:
        number = to_float(value)
        if number is None:
            return
        bucket_ms = timestamp_ms - (timestamp_ms % SAMPLE_INTERVAL_MS)
        key = (cluster, source, host, entity, metric, bucket_ms)
        current = self._data.setdefault(key, [0.0, 0.0])
        current[0] += number
        current[1] += 1.0

    def dataframe(self) -> pd.DataFrame:
        if not self._data:
            return pd.DataFrame(columns=OUTPUT_COLUMNS)
        rows = []
        for (cluster, source, host, entity, metric, bucket_ms), (total, count) in self._data.items():
            rows.append(
                {
                    "cluster": cluster,
                    "source": source,
                    "host": host,
                    "entity": entity,
                    "metric": metric,
                    "timestamp": bucket_ms,
                    "value": total / count,
                }
            )
        df = pd.DataFrame(rows, columns=OUTPUT_COLUMNS)
        df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
        return df


def safe_name(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9_.-]+", "_", value.strip())
    return re.sub(r"_+", "_", value).strip("_") or "cluster"


def cluster_name_from_zip(path: Path) -> str:
    name = path.stem
    name = re.sub(r"^exachk_", "", name)
    return safe_name(name)


def discover_cluster(path: Path) -> ClusterInput:
    with zipfile.ZipFile(path) as zf:
        roots = sorted({name.split("/", 1)[0] for name in zf.namelist() if "/" in name})
    if not roots:
        raise ValueError(f"No root directory found inside {path}")
    return ClusterInput(cluster=cluster_name_from_zip(path), zip_path=path, root=roots[0])


def iter_json_lines(zf: zipfile.ZipFile, member: str) -> Iterable[dict]:
    with zf.open(member) as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                yield json.loads(raw)
            except json.JSONDecodeError:
                continue


def parse_upload_series(
    zf: zipfile.ZipFile, cluster: str, member: str, source: str, host: str
) -> list[dict]:
    rows: list[dict] = []
    for doc in iter_json_lines(zf, member):
        stat_names = doc.get("statNames")
        if not isinstance(stat_names, list) or "timestamp" not in stat_names:
            continue

        if "values" in doc:
            entity_values = {host: doc.get("values", [])}
        else:
            entity_values = {
                k: v
                for k, v in doc.items()
                if k not in {"lastSampleTime", "lastSampleTimeMillis", "statNames"}
                and isinstance(v, list)
            }

        for entity, values in entity_values.items():
            for sample in values:
                if not isinstance(sample, list) or len(sample) != len(stat_names):
                    continue
                sample_map = dict(zip(stat_names, sample))
                ts = pd.to_datetime(sample_map.pop("timestamp"), unit="ms", utc=True, errors="coerce")
                if pd.isna(ts):
                    continue
                for metric, value in sample_map.items():
                    number = to_float(value)
                    if number is None:
                        continue
                    rows.append(
                        {
                            "cluster": cluster,
                            "source": source,
                            "host": host,
                            "entity": entity,
                            "metric": metric,
                            "timestamp": ts,
                            "value": number,
                        }
                    )
    return rows


def parse_upload_series_fast(
    zf: zipfile.ZipFile, agg: Aggregator, cluster: str, member: str, source: str, host: str
) -> None:
    for doc in iter_json_lines(zf, member):
        stat_names = doc.get("statNames")
        if not isinstance(stat_names, list) or "timestamp" not in stat_names:
            continue

        if "values" in doc:
            entity_values = {host: doc.get("values", [])}
        else:
            entity_values = {
                k: v
                for k, v in doc.items()
                if k not in {"lastSampleTime", "lastSampleTimeMillis", "statNames"}
                and isinstance(v, list)
            }

        idx = {name: pos for pos, name in enumerate(stat_names)}
        ts_idx = idx["timestamp"]
        for entity, values in entity_values.items():
            for sample in values:
                if not isinstance(sample, list) or len(sample) <= ts_idx:
                    continue
                try:
                    timestamp_ms = int(sample[ts_idx])
                except (TypeError, ValueError):
                    continue

                if source == "cpu":
                    idle = get_sample_value(sample, idx, "%idle")
                    if idle is not None:
                        agg.add(cluster, source, host, entity, "cpu_used_pct", timestamp_ms, 100.0 - idle)
                    for metric in ("%usr", "%sys", "%wio"):
                        value = get_sample_value(sample, idx, metric)
                        if value is not None:
                            agg.add(cluster, source, host, entity, metric, timestamp_ms, value)
                elif source == "memory":
                    total = get_sample_value(sample, idx, "memTotal")
                    available = get_sample_value(sample, idx, "memAvailable")
                    if total and available is not None:
                        agg.add(cluster, source, host, entity, "memory_used_pct", timestamp_ms, (total - available) / total * 100.0)
                    for metric in ("memTotal", "memAvailable"):
                        value = get_sample_value(sample, idx, metric)
                        if value is not None:
                            agg.add(cluster, source, host, entity, metric, timestamp_ms, value)
                elif source == "network":
                    rx_mb = get_sample_value(sample, idx, "rxMB")
                    tx_mb = get_sample_value(sample, idx, "txMB")
                    if rx_mb is not None and tx_mb is not None:
                        agg.add(cluster, source, host, entity, "network_total_mb_sec", timestamp_ms, rx_mb + tx_mb)
                    for metric in ("rxMB", "txMB", "rxErr", "txErr", "rxDrp", "txDrp"):
                        value = get_sample_value(sample, idx, metric)
                        if value is not None:
                            agg.add(cluster, source, host, entity, metric, timestamp_ms, value)


def get_sample_value(sample: list, idx: dict[str, int], metric: str) -> float | None:
    pos = idx.get(metric)
    if pos is None or pos >= len(sample):
        return None
    return to_float(sample[pos])


def parse_csv_metric_file(
    zf: zipfile.ZipFile, cluster: str, member: str, source: str, host_hint: str | None = None
) -> list[dict]:
    rows: list[dict] = []
    with zf.open(member) as fh:
        wrapper = io.TextIOWrapper(fh, encoding="utf-8", errors="replace", newline="")
        reader = csv.reader(wrapper)
        for parts in reader:
            if len(parts) < 4:
                continue
            metric, entity, value, timestamp = parts[:4]
            number = to_float(value)
            if number is None:
                continue
            ts = pd.to_datetime(timestamp, utc=True, errors="coerce")
            if pd.isna(ts):
                continue
            host = host_hint or host_from_entity(entity)
            rows.append(
                {
                    "cluster": cluster,
                    "source": source,
                    "host": host,
                    "entity": entity,
                    "metric": metric,
                    "timestamp": ts,
                    "value": number,
                }
            )
    return rows


def parse_csv_metric_file_fast(
    zf: zipfile.ZipFile,
    agg: Aggregator,
    cluster: str,
    member: str,
    source: str,
    host_hint: str | None = None,
    keep_metrics: set[str] | None = None,
) -> None:
    with zf.open(member) as fh:
        wrapper = io.TextIOWrapper(fh, encoding="utf-8", errors="replace", newline="")
        reader = csv.reader(wrapper)
        for parts in reader:
            if len(parts) < 4:
                continue
            metric, entity, value, timestamp = parts[:4]
            if keep_metrics is not None and metric not in keep_metrics:
                continue
            timestamp_ms = iso_to_ms(timestamp)
            if timestamp_ms is None:
                continue
            host = host_hint or host_from_entity(entity)
            agg.add(cluster, source, host, entity, metric, timestamp_ms, value)


def parse_asm_capacity_file_fast(zf: zipfile.ZipFile, agg: Aggregator, cluster: str, member: str) -> None:
    with zf.open(member) as fh:
        wrapper = io.TextIOWrapper(fh, encoding="utf-8", errors="replace", newline="")
        for raw in wrapper:
            parts = raw.split()
            if len(parts) < 7:
                continue
            timestamp_ms = asm_timestamp_to_ms(" ".join(parts[:2]))
            if timestamp_ms is None:
                continue
            diskgroup = parts[2]
            total_mb = to_float(parts[3])
            free_mb = to_float(parts[4])
            used_pct = to_float(parts[5])
            if total_mb is not None:
                agg.add(cluster, "storage", "ASM", diskgroup, "asm_total_mb", timestamp_ms, total_mb)
            if free_mb is not None:
                agg.add(cluster, "storage", "ASM", diskgroup, "asm_free_mb", timestamp_ms, free_mb)
            if used_pct is not None:
                agg.add(cluster, "storage", "ASM", diskgroup, "storage_used_pct", timestamp_ms, used_pct)


def asm_timestamp_to_ms(value: str) -> int | None:
    try:
        parsed = datetime.strptime(value, "%d-%b-%Y %H:%M:%S.%f")
    except ValueError:
        return None
    return int(parsed.timestamp() * 1000)


def iso_to_ms(value: str) -> int | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return int(parsed.timestamp() * 1000)


def to_float(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def host_from_filename(member: str, suffix: str) -> str:
    filename = Path(member).name
    return filename[: -len(suffix)]


def host_from_entity(entity: str) -> str:
    if "_" in entity:
        return entity.rsplit("_", 1)[-1]
    return entity


def load_metadata(zf: zipfile.ZipFile, root: str) -> dict:
    metadata: dict = {}
    for short_name in ["databaseServers.json", "storageServer.json", "exachk_summary.json"]:
        candidates = [
            f"{root}/upload/{short_name}",
            f"{root}/.standalone_html_gen/clusterwide/exachk/{short_name}",
        ]
        for member in candidates:
            if member in zf.namelist():
                try:
                    metadata[short_name] = json.loads(zf.read(member))
                except json.JSONDecodeError:
                    metadata[short_name] = {}
                break
    metadata["cpu_inventory"] = load_cpu_inventory(zf, root)
    return metadata


def load_cpu_inventory(zf: zipfile.ZipFile, root: str) -> list[dict]:
    inventory = []
    prefix = f"{root}/outfiles/o_cpu_mem_netwrk_info_"
    for member in zf.namelist():
        if not member.startswith(prefix) or not member.endswith(".out") or "_report_" in member:
            continue
        host = Path(member).name.replace("o_cpu_mem_netwrk_info_", "").replace(".out", "")
        text = zf.read(member).decode("utf-8", "replace")
        logical_cpus = extract_lscpu_int(text, "CPU(s)")
        threads_per_core = extract_lscpu_int(text, "Thread(s) per core")
        cores_per_socket = extract_lscpu_int(text, "Core(s) per socket")
        sockets = extract_lscpu_int(text, "Socket(s)")
        physical_cores = None
        if cores_per_socket is not None and sockets is not None:
            physical_cores = cores_per_socket * sockets
        elif logical_cpus is not None and threads_per_core:
            physical_cores = logical_cpus / threads_per_core
        model = extract_lscpu_text(text, "Model name")
        inventory.append(
            {
                "host": host,
                "logical_cpus": logical_cpus,
                "threads_per_core": threads_per_core,
                "cores_per_socket": cores_per_socket,
                "sockets": sockets,
                "physical_cores_ocpus": physical_cores,
                "model": model,
            }
        )
    return sorted(inventory, key=lambda row: row["host"])


def extract_lscpu_int(text: str, label: str) -> int | None:
    value = extract_lscpu_text(text, label)
    if value is None:
        return None
    match = re.search(r"\d+", value)
    return int(match.group(0)) if match else None


def extract_lscpu_text(text: str, label: str) -> str | None:
    match = re.search(rf"^{re.escape(label)}:\s*(.+)$", text, re.MULTILINE)
    return match.group(1).strip() if match else None


def load_cluster_data(cluster_input: ClusterInput, include_network: bool) -> tuple[pd.DataFrame, dict]:
    agg = Aggregator()
    with zipfile.ZipFile(cluster_input.zip_path) as zf:
        names = zf.namelist()
        for member in names:
            if "/upload/" in member and member.endswith("_cpu_files.json"):
                host = host_from_filename(member, "_cpu_files.json")
                parse_upload_series_fast(zf, agg, cluster_input.cluster, member, "cpu", host)
            elif "/upload/" in member and member.endswith("_memory_files.json"):
                host = host_from_filename(member, "_memory_files.json")
                parse_upload_series_fast(zf, agg, cluster_input.cluster, member, "memory", host)
            elif "/upload/" in member and member.endswith("_network_files.json"):
                if not include_network:
                    continue
                host = host_from_filename(member, "_network_files.json")
                parse_upload_series_fast(zf, agg, cluster_input.cluster, member, "network", host)
            elif member.endswith("/c_cbc_capacity_data.out"):
                parse_csv_metric_file_fast(
                    zf,
                    agg,
                    cluster_input.cluster,
                    member,
                    "cell_io",
                    keep_metrics={
                        "CD_IO_UTIL",
                        "CD_IO_RQ_R_LG_SEC",
                        "CD_IO_RQ_R_SM_SEC",
                        "CD_IO_RQ_W_LG_SEC",
                        "CD_IO_RQ_W_SM_SEC",
                        "CD_IO_BY_R_LG_SEC",
                        "CD_IO_BY_R_SM_SEC",
                        "CD_IO_BY_W_LG_SEC",
                        "CD_IO_BY_W_SM_SEC",
                    },
                )
            elif member.endswith("/outfiles/a_asm_capacity_data.out"):
                parse_asm_capacity_file_fast(zf, agg, cluster_input.cluster, member)
            elif "/outfiles/capacity_db_cli_" in member and member.endswith(".out"):
                host = Path(member).stem.replace("capacity_db_cli_", "")
                parse_csv_metric_file_fast(zf, agg, cluster_input.cluster, member, "database_server", host)

        metadata = load_metadata(zf, cluster_input.root)

    return agg.dataframe(), metadata


def enrich_metrics(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    extras: list[pd.DataFrame] = []

    cpu = pivot_metric(df, "cpu", ["%idle"])
    if not cpu.empty:
        cpu["metric"] = "cpu_used_pct"
        cpu["value"] = 100.0 - cpu["%idle"]
        extras.append(cpu[OUTPUT_COLUMNS])

    memory = pivot_metric(df, "memory", ["memTotal", "memAvailable"])
    if not memory.empty:
        memory["metric"] = "memory_used_pct"
        memory["value"] = (memory["memTotal"] - memory["memAvailable"]) / memory["memTotal"] * 100.0
        extras.append(memory[OUTPUT_COLUMNS])

    network = pivot_metric(df, "network", ["rxMB", "txMB"])
    if not network.empty:
        network["metric"] = "network_total_mb_sec"
        network["value"] = network["rxMB"] + network["txMB"]
        extras.append(network[OUTPUT_COLUMNS])

    if not extras:
        return df
    return pd.concat([df, *extras], ignore_index=True)


def pivot_metric(df: pd.DataFrame, source: str, metrics: list[str]) -> pd.DataFrame:
    subset = df[(df["source"] == source) & (df["metric"].isin(metrics))]
    if subset.empty:
        return pd.DataFrame()
    idx = ["cluster", "source", "host", "entity", "timestamp"]
    pivoted = subset.pivot_table(index=idx, columns="metric", values="value", aggfunc="mean").reset_index()
    if not all(metric in pivoted.columns for metric in metrics):
        return pd.DataFrame()
    return pivoted.dropna(subset=metrics)


def resample_5min(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    parts: list[pd.DataFrame] = []
    group_cols = ["cluster", "source", "host", "entity", "metric"]
    for keys, group in df.groupby(group_cols, dropna=False, sort=False):
        sampled = (
            group.set_index("timestamp")["value"]
            .sort_index()
            .resample(SAMPLE_INTERVAL)
            .mean()
            .dropna()
            .reset_index()
        )
        if sampled.empty:
            continue
        for col, value in zip(group_cols, keys):
            sampled[col] = value
        parts.append(sampled[OUTPUT_COLUMNS])
    if not parts:
        return pd.DataFrame(columns=OUTPUT_COLUMNS)
    return pd.concat(parts, ignore_index=True)


def summarize(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame()
    summary = (
        df.groupby(["cluster", "source", "host", "entity", "metric"], dropna=False)
        .agg(
            samples=("value", "count"),
            min=("value", "min"),
            avg=("value", "mean"),
            max=("value", "max"),
            p95=("value", lambda x: x.quantile(0.95)),
            first_sample=("timestamp", "min"),
            last_sample=("timestamp", "max"),
        )
        .reset_index()
    )
    return summary.sort_values(["source", "metric", "host", "entity"])


def metric_summary(summary: pd.DataFrame, metric: str, source: str | None = None) -> pd.DataFrame:
    result = summary[summary["metric"] == metric]
    if source:
        result = result[result["source"] == source]
    return result.sort_values("max", ascending=False)


def aggregate_timeseries(df: pd.DataFrame, source: str, metric: str, entity_prefix: str | None = None) -> pd.DataFrame:
    subset = df[(df["source"] == source) & (df["metric"] == metric)]
    if entity_prefix:
        subset = subset[subset["entity"].astype(str).str.startswith(entity_prefix)]
    if subset.empty:
        return pd.DataFrame()
    return (
        subset.groupby(["timestamp", "host"], dropna=False)["value"]
        .mean()
        .reset_index()
        .sort_values("timestamp")
    )


def top_timeseries(df: pd.DataFrame, source: str, metric: str, top_n: int = 12) -> pd.DataFrame:
    subset = df[(df["source"] == source) & (df["metric"] == metric)]
    if subset.empty:
        return pd.DataFrame()
    top_entities = subset.groupby(["host", "entity"])["value"].max().sort_values(ascending=False).head(top_n)
    keys = set(top_entities.index.tolist())
    mask = subset.apply(lambda r: (r["host"], r["entity"]) in keys, axis=1)
    return subset[mask].copy().sort_values("timestamp")


def cluster_cpu_autoscale_plan(
    df: pd.DataFrame,
    metadata: dict,
    target_pct: float = AUTOSCALE_TARGET_PCT,
    floor_ocpus: float = AUTOSCALE_FLOOR_OCPUS,
) -> pd.DataFrame:
    inventory = cpu_inventory_map(metadata)
    db_hosts = {
        host: float(item.get("physical_cores_ocpus") or 0)
        for host, item in inventory.items()
        if item.get("physical_cores_ocpus")
    }
    if not db_hosts:
        return pd.DataFrame()

    cpu = df[
        df["source"].eq("cpu")
        & df["metric"].eq("cpu_used_pct")
        & df["host"].astype(str).isin(db_hosts)
    ].copy()
    if cpu.empty:
        return pd.DataFrame()

    host_count = len(db_hosts)
    current_cluster_ocpus = sum(db_hosts.values())
    scale_step_ocpus = float(host_count)
    effective_floor_ocpus = math.ceil(floor_ocpus / scale_step_ocpus) * scale_step_ocpus
    target_fraction = target_pct / 100.0
    cpu["host_ocpus"] = cpu["host"].map(db_hosts)
    cpu["used_ocpus"] = cpu["value"] / 100.0 * cpu["host_ocpus"]
    cpu["required_cluster_ocpus_for_host"] = cpu["used_ocpus"] / target_fraction * host_count

    grouped = cpu.groupby("timestamp", sort=True)
    plan = grouped.agg(
        peak_host_cpu_pct=("value", "max"),
        used_cluster_ocpus=("used_ocpus", "sum"),
        required_cluster_ocpus=("required_cluster_ocpus_for_host", "max"),
    ).reset_index()
    plan["current_cluster_ocpus"] = current_cluster_ocpus
    plan["floor_ocpus"] = effective_floor_ocpus
    plan["target_cpu_pct"] = target_pct
    plan["license_ceiling_ocpus"] = current_cluster_ocpus
    plan["scale_step_ocpus"] = scale_step_ocpus
    plan["uncapped_required_ocpus"] = plan["required_cluster_ocpus"].clip(lower=effective_floor_ocpus)
    plan["recommended_ocpus"] = plan["uncapped_required_ocpus"].map(
        lambda value: math.ceil(value / scale_step_ocpus) * scale_step_ocpus
    )
    plan["recommended_ocpus"] = plan["recommended_ocpus"].clip(upper=current_cluster_ocpus)
    plan["recommended_ocpus"] = plan["recommended_ocpus"].clip(lower=effective_floor_ocpus)
    plan["recommended_ocpus"] = plan["recommended_ocpus"].astype(int)
    plan["license_capped"] = plan["uncapped_required_ocpus"] > current_cluster_ocpus
    plan["planned_per_host_ocpus"] = plan["recommended_ocpus"] / host_count
    plan["recommended_per_node_ocpus"] = plan["planned_per_host_ocpus"]
    plan["planned_peak_cpu_pct"] = plan["peak_host_cpu_pct"] * (current_cluster_ocpus / host_count) / plan["planned_per_host_ocpus"]
    return plan.sort_values("timestamp")


def autoscale_occurrence_table(plan: pd.DataFrame) -> pd.DataFrame:
    if plan.empty:
        return pd.DataFrame()
    total = len(plan)
    grouped = plan.groupby("recommended_ocpus", sort=True).agg(
        recommended_per_node_ocpus=("recommended_per_node_ocpus", "first"),
        samples=("timestamp", "count"),
        first_sample=("timestamp", "min"),
        last_sample=("timestamp", "max"),
        max_peak_host_cpu_pct=("peak_host_cpu_pct", "max"),
        max_planned_peak_cpu_pct=("planned_peak_cpu_pct", "max"),
        license_capped_samples=("license_capped", "sum"),
    ).reset_index()
    grouped["percent_of_time"] = grouped["samples"] / total * 100.0
    return grouped[
        [
            "recommended_ocpus",
            "recommended_per_node_ocpus",
            "samples",
            "percent_of_time",
            "max_peak_host_cpu_pct",
            "max_planned_peak_cpu_pct",
            "license_capped_samples",
            "first_sample",
            "last_sample",
        ]
    ]


def cluster_memory_timeseries(df: pd.DataFrame) -> pd.DataFrame:
    memory = df[df["source"].eq("memory")]
    if memory.empty:
        return pd.DataFrame()
    idx = ["cluster", "host", "entity", "timestamp"]
    pivot = memory[memory["metric"].isin({"memTotal", "memAvailable"})].pivot_table(
        index=idx, columns="metric", values="value", aggfunc="mean"
    ).reset_index()
    if pivot.empty or not {"memTotal", "memAvailable"}.issubset(pivot.columns):
        return pd.DataFrame()
    pivot["total_gb"] = pivot["memTotal"] / 1024.0
    pivot["available_gb"] = pivot["memAvailable"] / 1024.0
    pivot["used_gb"] = pivot["total_gb"] - pivot["available_gb"]
    by_time = pivot.groupby("timestamp", sort=True).agg(
        total_gb=("total_gb", "sum"),
        available_gb=("available_gb", "sum"),
        used_gb=("used_gb", "sum"),
    ).reset_index()
    by_time["used_pct"] = by_time["used_gb"] / by_time["total_gb"] * 100.0
    return by_time


def io_iops_timeseries(df: pd.DataFrame) -> pd.DataFrame:
    metrics = {
        "CD_IO_RQ_R_LG_SEC": "read_iops",
        "CD_IO_RQ_R_SM_SEC": "read_iops",
        "CD_IO_RQ_W_LG_SEC": "write_iops",
        "CD_IO_RQ_W_SM_SEC": "write_iops",
    }
    cell = df[df["source"].eq("cell_io") & df["metric"].isin(metrics)].copy()
    if cell.empty:
        return pd.DataFrame()
    cell["direction"] = cell["metric"].map(metrics)
    return (
        cell.groupby(["timestamp", "direction"], sort=True)["value"]
        .sum()
        .unstack(fill_value=0.0)
        .reset_index()
    )


def storage_snapshot(df: pd.DataFrame) -> pd.DataFrame:
    storage = df[df["source"].eq("storage")]
    if storage.empty:
        return pd.DataFrame()
    pivot = storage.pivot_table(
        index=["timestamp", "host", "entity"],
        columns="metric",
        values="value",
        aggfunc="mean",
    ).reset_index()
    if "storage_used_pct" not in pivot.columns:
        return pd.DataFrame()
    pivot["total_tb"] = pivot.get("asm_total_mb", pd.Series(dtype=float)) / 1024.0 / 1024.0
    pivot["free_tb"] = pivot.get("asm_free_mb", pd.Series(dtype=float)) / 1024.0 / 1024.0
    pivot["used_tb"] = pivot["total_tb"] - pivot["free_tb"]
    return pivot.sort_values(["timestamp", "entity"])


def threshold_status(value: float | None, warn: float, crit: float, lower_is_better: bool = False) -> str:
    if value is None or pd.isna(value):
        return "No data"
    if lower_is_better:
        return "Critical" if value <= crit else "Warning" if value <= warn else "OK"
    return "Critical" if value >= crit else "Warning" if value >= warn else "OK"


def make_line_chart(
    data: pd.DataFrame,
    title: str,
    y_title: str,
    value_col: str = "value",
    line_col: str = "host",
    warn: float | None = None,
    crit: float | None = None,
) -> str:
    if data.empty:
        return f"<p class='empty'>No data found for {title}.</p>"
    fig = go.Figure()
    for label, group in data.groupby(line_col, sort=True):
        fig.add_trace(
            go.Scatter(
                x=group["timestamp"],
                y=group[value_col],
                mode="lines",
                name=str(label),
                line={"width": 1.6},
            )
        )
    if warn is not None:
        fig.add_hline(y=warn, line_dash="dash", line_color="#d88a00", annotation_text=f"warn {warn:g}")
    if crit is not None:
        fig.add_hline(y=crit, line_dash="dash", line_color="#c83232", annotation_text=f"crit {crit:g}")
    fig.update_layout(
        title=title,
        xaxis_title="Sample time",
        yaxis_title=y_title,
        template="plotly_white",
        height=420,
        margin={"l": 50, "r": 25, "t": 55, "b": 45},
        legend={"orientation": "h", "y": -0.25},
    )
    return plot(fig, include_plotlyjs=False, output_type="div")


def make_dual_network_chart(data: pd.DataFrame, title: str) -> str:
    if data.empty:
        return f"<p class='empty'>No network throughput data found for {title}.</p>"
    fig = make_subplots(rows=1, cols=1)
    for label, group in data.groupby("host", sort=True):
        fig.add_trace(
            go.Scatter(x=group["timestamp"], y=group["value"], mode="lines", name=str(label), line={"width": 1.5})
        )
    fig.update_layout(
        title=title,
        xaxis_title="Sample time",
        yaxis_title="RX + TX MB/sec",
        template="plotly_white",
        height=420,
        margin={"l": 50, "r": 25, "t": 55, "b": 45},
        legend={"orientation": "h", "y": -0.25},
    )
    return plot(fig, include_plotlyjs=False, output_type="div")


def make_autoscale_chart(plan: pd.DataFrame, title: str) -> str:
    if plan.empty:
        return f"<p class='empty'>No CPU autoscale data found for {title}.</p>"
    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=plan["timestamp"],
            y=plan["required_cluster_ocpus"],
            mode="lines",
            name="Required OCPUs at target",
            line={"color": "#4367a7", "width": 1.8},
        )
    )
    fig.add_trace(
        go.Scatter(
            x=plan["timestamp"],
            y=plan["recommended_ocpus"],
            mode="lines",
            name="Recommended cluster total OCPUs",
            line={"color": "#2f8f46", "width": 2.6},
            line_shape="hv",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=plan["timestamp"],
            y=plan["used_cluster_ocpus"],
            mode="lines",
            name="Observed busy OCPUs",
            line={"color": "#7a6bb3", "width": 1.6},
        )
    )
    ceiling = float(plan["license_ceiling_ocpus"].iloc[0])
    floor = float(plan["floor_ocpus"].iloc[0])
    target = float(plan["target_cpu_pct"].iloc[0])
    fig.add_hline(y=ceiling, line_dash="dash", line_color="#c83232", annotation_text="license ceiling")
    fig.add_hline(y=floor, line_dash="dot", line_color="#52616f", annotation_text="floor")
    fig.update_layout(
        title=f"{title}<br><span style='font-size: 15px;'>Target max CPU {target:g}%; floor {floor:g} OCPUs; ceiling {ceiling:g} OCPUs</span>",
        xaxis_title="Sample time",
        yaxis_title="Cluster total OCPUs",
        template="plotly_white",
        height=520,
        margin={"l": 60, "r": 30, "t": 90, "b": 50},
        legend={"orientation": "h", "y": -0.2},
    )
    return plot(fig, include_plotlyjs=False, output_type="div")


def make_cpu_distribution_chart(plan: pd.DataFrame, title: str) -> str:
    occurrences = autoscale_occurrence_table(plan)
    if occurrences.empty:
        return f"<p class='empty'>No autoscale occurrence data found for {title}.</p>"
    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            x=occurrences["recommended_ocpus"].astype(str),
            y=occurrences["percent_of_time"],
            text=occurrences["percent_of_time"].map(lambda x: f"{x:.1f}%"),
            textposition="outside",
            marker={"color": "#4367a7"},
            name="Percent of time",
        )
    )
    fig.update_layout(
        title=title,
        xaxis_title="Recommended cluster total OCPUs",
        yaxis_title="Percent of sampled intervals",
        template="plotly_white",
        height=440,
        margin={"l": 60, "r": 30, "t": 60, "b": 55},
        showlegend=False,
    )
    return plot(fig, include_plotlyjs=False, output_type="div")


def make_cpu_peak_chart(data: pd.DataFrame, title: str, frequency: str = "5-minute") -> str:
    if data.empty:
        return f"<p class='empty'>No CPU data found for {title}.</p>"
    fig = go.Figure()
    for label, group in data.groupby("host", sort=True):
        fig.add_trace(
            go.Scatter(
                x=group["timestamp"],
                y=group["value"],
                mode="lines",
                name=str(label),
                line={"width": 1.3},
            )
        )
    fig.add_hline(y=AUTOSCALE_TARGET_PCT, line_dash="dash", line_color="#c83232", annotation_text=f"{AUTOSCALE_TARGET_PCT:g}% target")
    fig.update_layout(
        title=f"{title} ({frequency})",
        xaxis_title="Sample time",
        yaxis_title="CPU used %",
        template="plotly_white",
        height=460,
        margin={"l": 55, "r": 30, "t": 65, "b": 50},
        legend={"orientation": "h", "y": -0.25},
    )
    return plot(fig, include_plotlyjs=False, output_type="div")


def make_memory_cluster_chart(data: pd.DataFrame, title: str) -> str:
    if data.empty:
        return f"<p class='empty'>No memory data found for {title}.</p>"
    fig = make_subplots(specs=[[{"secondary_y": True}]])
    fig.add_trace(
        go.Scatter(x=data["timestamp"], y=data["used_gb"], mode="lines", name="Used memory GB", line={"width": 1.8}),
        secondary_y=False,
    )
    fig.add_trace(
        go.Scatter(x=data["timestamp"], y=data["used_pct"], mode="lines", name="Used memory %", line={"width": 1.5}),
        secondary_y=True,
    )
    fig.add_hline(y=MEM_WARN, line_dash="dash", line_color="#d88a00", secondary_y=True, annotation_text=f"warn {MEM_WARN:g}%")
    fig.add_hline(y=MEM_CRIT, line_dash="dash", line_color="#c83232", secondary_y=True, annotation_text=f"crit {MEM_CRIT:g}%")
    fig.update_layout(
        title=title,
        template="plotly_white",
        height=480,
        margin={"l": 60, "r": 60, "t": 65, "b": 50},
        legend={"orientation": "h", "y": -0.22},
    )
    fig.update_xaxes(title_text="Sample time")
    fig.update_yaxes(title_text="Used memory GB", secondary_y=False)
    fig.update_yaxes(title_text="Used memory %", secondary_y=True)
    return plot(fig, include_plotlyjs=False, output_type="div")


def make_iops_chart(data: pd.DataFrame, title: str) -> str:
    if data.empty:
        return f"<p class='empty'>No R/W IOPS data found for {title}.</p>"
    fig = go.Figure()
    if "read_iops" in data:
        fig.add_trace(go.Scatter(x=data["timestamp"], y=data["read_iops"], mode="lines", name="Read IOPS", line={"width": 1.5}))
    if "write_iops" in data:
        fig.add_trace(go.Scatter(x=data["timestamp"], y=data["write_iops"], mode="lines", name="Write IOPS", line={"width": 1.5}))
    fig.update_layout(
        title=title,
        xaxis_title="Sample time",
        yaxis_title="Requests/sec",
        template="plotly_white",
        height=460,
        margin={"l": 60, "r": 30, "t": 65, "b": 50},
        legend={"orientation": "h", "y": -0.22},
    )
    return plot(fig, include_plotlyjs=False, output_type="div")


def make_storage_chart(data: pd.DataFrame, title: str) -> str:
    if data.empty:
        return f"<p class='empty'>No ASM storage capacity snapshot found for {title}.</p>"
    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            x=data["entity"],
            y=data["storage_used_pct"],
            text=data["storage_used_pct"].map(lambda x: f"{x:.1f}%"),
            textposition="outside",
            marker={"color": "#4367a7"},
            customdata=data[["used_tb", "free_tb", "total_tb"]].round(2),
            hovertemplate="Diskgroup=%{x}<br>Used=%{y:.2f}%<br>Used TB=%{customdata[0]}<br>Free TB=%{customdata[1]}<br>Total TB=%{customdata[2]}<extra></extra>",
        )
    )
    fig.add_hline(y=STORAGE_WARN, line_dash="dash", line_color="#d88a00", annotation_text=f"warn {STORAGE_WARN:g}%")
    fig.add_hline(y=STORAGE_CRIT, line_dash="dash", line_color="#c83232", annotation_text=f"crit {STORAGE_CRIT:g}%")
    fig.update_layout(
        title=title,
        xaxis_title="ASM diskgroup",
        yaxis_title="Storage used %",
        template="plotly_white",
        height=430,
        margin={"l": 55, "r": 30, "t": 65, "b": 55},
        showlegend=False,
    )
    return plot(fig, include_plotlyjs=False, output_type="div")


def odys_config_table(plan: pd.DataFrame) -> str:
    if plan.empty:
        return "<p class='empty'>No ODyS configuration data available.</p>"
    current_cluster_ocpus = float(plan["current_cluster_ocpus"].iloc[0])
    floor_ocpus = float(plan["floor_ocpus"].iloc[0])
    target_pct = float(plan["target_cpu_pct"].iloc[0])
    rows = pd.DataFrame(
        [
            {"parameter": "maxthreshold", "recommended_value": f"{target_pct:g}", "basis": "ODyS scale-up threshold; default from ODys.pdf is 80%"},
            {"parameter": "minthreshold", "recommended_value": f"{AUTOSCALE_MIN_THRESHOLD_PCT:g}", "basis": "ODyS scale-down threshold; default from ODys.pdf is 60%"},
            {"parameter": "minocpu", "recommended_value": f"{floor_ocpus:g}", "basis": "Lower OCPU bound; ODys.pdf default is 4"},
            {"parameter": "maxocpu", "recommended_value": f"{current_cluster_ocpus:g}", "basis": "Measured allocated cluster total OCPUs, treated as license ceiling"},
            {"parameter": "ocpu", "recommended_value": f"{float(plan['scale_step_ocpus'].iloc[0]):g}", "basis": "ODyS default scale factor for OCPU systems; equals node count and preserves equal per-node OCPUs"},
            {"parameter": "loadtype", "recommended_value": "max", "basis": "ODyS default and recommended for unbalanced RAC node load"},
            {"parameter": "interval", "recommended_value": "300", "basis": "Aligns to ExaCHK 5-minute samples and common ODyS example"},
        ]
    )
    return make_table(rows, ["parameter", "recommended_value", "basis"], max_rows=20)


def make_table(df: pd.DataFrame, columns: list[str], max_rows: int = 20) -> str:
    if df.empty:
        return "<p class='empty'>No data found.</p>"
    table = df.head(max_rows).copy()
    for col in table.columns:
        if pd.api.types.is_float_dtype(table[col]):
            table[col] = table[col].map(lambda x: f"{x:,.2f}")
        elif pd.api.types.is_datetime64_any_dtype(table[col]):
            table[col] = table[col].astype(str)
    return table[columns].to_html(index=False, escape=True, classes="data")


def make_cpu_capacity_table(cpu_summary: pd.DataFrame, metadata: dict) -> str:
    if cpu_summary.empty:
        return "<p class='empty'>No CPU utilization data found.</p>"
    inventory = cpu_inventory_map(metadata)
    rows = []
    for _, row in cpu_summary.sort_values("max", ascending=False).iterrows():
        host = str(row["host"])
        inv = inventory.get(host, {})
        if not inv:
            continue
        logical = inv.get("logical_cpus")
        ocpus = inv.get("physical_cores_ocpus")
        avg_used_logical = float(row["avg"]) / 100.0 * float(logical) if logical else None
        p95_used_logical = float(row["p95"]) / 100.0 * float(logical) if logical else None
        max_used_logical = float(row["max"]) / 100.0 * float(logical) if logical else None
        max_busy = float(row["max"]) / 100.0 * float(ocpus) if ocpus else None
        avg_busy = float(row["avg"]) / 100.0 * float(ocpus) if ocpus else None
        p95_busy = float(row["p95"]) / 100.0 * float(ocpus) if ocpus else None
        rows.append(
            {
                "host": host,
                "available_logical_cpus": logical,
                "available_physical_cores_ocpus": ocpus,
                "avg_used_logical_cpus": avg_used_logical,
                "p95_used_logical_cpus": p95_used_logical,
                "max_used_logical_cpus": max_used_logical,
                "avg_used_ocpus": avg_busy,
                "p95_used_ocpus": p95_busy,
                "max_used_ocpus": max_busy,
                "avg_used_pct": row["avg"],
                "p95_used_pct": row["p95"],
                "max_used_pct": row["max"],
                "samples": row["samples"],
                "first_sample": row["first_sample"],
                "last_sample": row["last_sample"],
            }
        )
    if not rows:
        return "<p class='empty'>No database-server CPU capacity inventory found.</p>"
    table = pd.DataFrame(rows)
    for col in [
        "available_logical_cpus",
        "available_physical_cores_ocpus",
        "avg_used_logical_cpus",
        "p95_used_logical_cpus",
        "max_used_logical_cpus",
        "avg_used_ocpus",
        "p95_used_ocpus",
        "max_used_ocpus",
        "avg_used_pct",
        "p95_used_pct",
        "max_used_pct",
    ]:
        table[col] = table[col].map(lambda x: "Unknown" if pd.isna(x) else f"{float(x):,.2f}")
    return table.to_html(index=False, escape=True, classes="data")


def make_storage_cell_cpu_table(cpu_summary: pd.DataFrame, metadata: dict) -> str:
    inventory_hosts = set(cpu_inventory_map(metadata))
    rows = cpu_summary[~cpu_summary["host"].astype(str).isin(inventory_hosts)].copy()
    if rows.empty:
        return ""
    return (
        "<h3>Storage Cell CPU Utilization</h3>"
        "<p class='note'>Storage cell CPU samples are shown as percentages only because these packages did not include matching CPU core-count inventory for storage cells.</p>"
        + make_table(rows, ["host", "entity", "samples", "min", "avg", "max", "p95", "first_sample", "last_sample"], max_rows=20)
    )


def make_memory_capacity_table(df: pd.DataFrame) -> str:
    memory = df[df["source"].eq("memory")]
    if memory.empty:
        return "<p class='empty'>No memory utilization data found.</p>"

    idx = ["cluster", "host", "entity", "timestamp"]
    pivot = memory[memory["metric"].isin({"memTotal", "memAvailable", "memory_used_pct"})].pivot_table(
        index=idx, columns="metric", values="value", aggfunc="mean"
    ).reset_index()
    if pivot.empty or not {"memTotal", "memAvailable", "memory_used_pct"}.issubset(pivot.columns):
        return "<p class='empty'>Memory total/available metrics were not complete enough for capacity reporting.</p>"

    # ExaCHK memory values are in MB-like units from /proc/meminfo converted from kB.
    pivot["total_gb"] = pivot["memTotal"] / 1024.0
    pivot["available_gb"] = pivot["memAvailable"] / 1024.0
    pivot["used_gb"] = pivot["total_gb"] - pivot["available_gb"]

    rows = []
    for (host, entity), group in pivot.groupby(["host", "entity"], sort=True):
        rows.append(
            {
                "host": host,
                "entity": entity,
                "total_memory_gb": group["total_gb"].max(),
                "avg_available_gb": group["available_gb"].mean(),
                "min_available_gb": group["available_gb"].min(),
                "avg_used_gb": group["used_gb"].mean(),
                "p95_used_gb": group["used_gb"].quantile(0.95),
                "max_used_gb": group["used_gb"].max(),
                "avg_used_pct": group["memory_used_pct"].mean(),
                "p95_used_pct": group["memory_used_pct"].quantile(0.95),
                "max_used_pct": group["memory_used_pct"].max(),
                "samples": len(group),
                "first_sample": group["timestamp"].min(),
                "last_sample": group["timestamp"].max(),
            }
        )

    table = pd.DataFrame(rows).sort_values("max_used_pct", ascending=False)
    for col in [
        "total_memory_gb",
        "avg_available_gb",
        "min_available_gb",
        "avg_used_gb",
        "p95_used_gb",
        "max_used_gb",
        "avg_used_pct",
        "p95_used_pct",
        "max_used_pct",
    ]:
        table[col] = table[col].map(lambda x: "Unknown" if pd.isna(x) else f"{float(x):,.2f}")
    return table.to_html(index=False, escape=True, classes="data")


def make_cluster_memory_table(df: pd.DataFrame) -> str:
    memory = df[df["source"].eq("memory")]
    if memory.empty:
        return "<p class='empty'>No memory utilization data found.</p>"
    idx = ["cluster", "host", "entity", "timestamp"]
    pivot = memory[memory["metric"].isin({"memTotal", "memAvailable"})].pivot_table(
        index=idx, columns="metric", values="value", aggfunc="mean"
    ).reset_index()
    if pivot.empty or not {"memTotal", "memAvailable"}.issubset(pivot.columns):
        return "<p class='empty'>Memory total/available metrics were not complete enough for cluster totals.</p>"
    pivot["total_gb"] = pivot["memTotal"] / 1024.0
    pivot["available_gb"] = pivot["memAvailable"] / 1024.0
    pivot["used_gb"] = pivot["total_gb"] - pivot["available_gb"]
    by_time = pivot.groupby("timestamp").agg(
        total_memory_gb=("total_gb", "sum"),
        available_memory_gb=("available_gb", "sum"),
        used_memory_gb=("used_gb", "sum"),
    )
    by_time["used_pct"] = by_time["used_memory_gb"] / by_time["total_memory_gb"] * 100.0
    rows = [
        {
            "scope": "Cluster aggregate",
            "total_memory_gb": by_time["total_memory_gb"].max(),
            "avg_available_gb": by_time["available_memory_gb"].mean(),
            "min_available_gb": by_time["available_memory_gb"].min(),
            "avg_used_gb": by_time["used_memory_gb"].mean(),
            "p95_used_gb": by_time["used_memory_gb"].quantile(0.95),
            "max_used_gb": by_time["used_memory_gb"].max(),
            "avg_used_pct": by_time["used_pct"].mean(),
            "p95_used_pct": by_time["used_pct"].quantile(0.95),
            "max_used_pct": by_time["used_pct"].max(),
        }
    ]
    table = pd.DataFrame(rows)
    for col in table.columns:
        if col != "scope":
            table[col] = table[col].map(lambda x: "Unknown" if pd.isna(x) else f"{float(x):,.2f}")
    return table.to_html(index=False, escape=True, classes="data")


def make_io_spike_table(df: pd.DataFrame, top_n: int = 12) -> str:
    cell = df[df["source"].eq("cell_io")]
    if cell.empty or not cell["metric"].eq("CD_IO_UTIL").any():
        return "<p class='empty'>No cell I/O utilization data found.</p>"

    top = (
        cell[cell["metric"].eq("CD_IO_UTIL")]
        .sort_values("value", ascending=False)
        .head(top_n)
        [["timestamp", "host", "entity", "value"]]
        .copy()
    )
    if top.empty:
        return "<p class='empty'>No cell I/O spikes found.</p>"

    idx = ["timestamp", "host", "entity"]
    pivot = cell[cell["metric"].isin({
        "CD_IO_UTIL",
        "CD_IO_BY_R_LG_SEC",
        "CD_IO_BY_R_SM_SEC",
        "CD_IO_BY_W_LG_SEC",
        "CD_IO_BY_W_SM_SEC",
        "CD_IO_RQ_R_LG_SEC",
        "CD_IO_RQ_R_SM_SEC",
        "CD_IO_RQ_W_LG_SEC",
        "CD_IO_RQ_W_SM_SEC",
    })].pivot_table(index=idx, columns="metric", values="value", aggfunc="mean").reset_index()

    util = cell[cell["metric"].eq("CD_IO_UTIL")]
    rows = []
    for _, spike in top.iterrows():
        match = pivot[
            pivot["timestamp"].eq(spike["timestamp"])
            & pivot["host"].eq(spike["host"])
            & pivot["entity"].eq(spike["entity"])
        ]
        metrics = match.iloc[0].to_dict() if not match.empty else {}
        same_cell = util[util["timestamp"].eq(spike["timestamp"]) & util["host"].eq(spike["host"])]
        peers_over_70 = int((same_cell["value"] >= CELL_IO_WARN).sum())
        median_util = float(same_cell["value"].median()) if not same_cell.empty else None
        classification = "Broad cell event" if peers_over_70 >= 4 else "Isolated disk hot spot"
        read_mb = value_or_zero(metrics.get("CD_IO_BY_R_LG_SEC")) + value_or_zero(metrics.get("CD_IO_BY_R_SM_SEC"))
        write_mb = value_or_zero(metrics.get("CD_IO_BY_W_LG_SEC")) + value_or_zero(metrics.get("CD_IO_BY_W_SM_SEC"))
        read_req = value_or_zero(metrics.get("CD_IO_RQ_R_LG_SEC")) + value_or_zero(metrics.get("CD_IO_RQ_R_SM_SEC"))
        write_req = value_or_zero(metrics.get("CD_IO_RQ_W_LG_SEC")) + value_or_zero(metrics.get("CD_IO_RQ_W_SM_SEC"))
        rows.append(
            {
                "timestamp": spike["timestamp"],
                "host": spike["host"],
                "disk": spike["entity"],
                "util_pct": spike["value"],
                "read_mb_sec": read_mb,
                "write_mb_sec": write_mb,
                "read_req_sec": read_req,
                "write_req_sec": write_req,
                "cell_disks_over_70_pct": peers_over_70,
                "cell_median_util_pct": median_util,
                "classification": classification,
            }
        )

    table = pd.DataFrame(rows)
    for col in [
        "util_pct",
        "read_mb_sec",
        "write_mb_sec",
        "read_req_sec",
        "write_req_sec",
        "cell_median_util_pct",
    ]:
        table[col] = table[col].map(lambda x: "Unknown" if pd.isna(x) else f"{float(x):,.2f}")
    return table.to_html(index=False, escape=True, classes="data")


def value_or_zero(value: object) -> float:
    number = to_float(value)
    return number if number is not None else 0.0


def inventory_html(metadata: dict) -> str:
    db = metadata.get("databaseServers.json", {})
    storage = metadata.get("storageServer.json", {})
    summary = metadata.get("exachk_summary.json", {})
    db_servers = db.get("databaseServers", []) if isinstance(db, dict) else []
    storage_servers = storage.get("storageServers", []) if isinstance(storage, dict) else []
    health = summary.get("System Health Score", "Not available") if isinstance(summary, dict) else "Not available"
    db_names = ", ".join(str(item.get("name", "")) for item in db_servers if isinstance(item, dict)) or "Not available"
    storage_names = ", ".join(str(item.get("name", "")) for item in storage_servers if isinstance(item, dict)) or "Not available"
    return f"""
    <dl class="inventory">
      <dt>System health score</dt><dd>{health}</dd>
      <dt>Database servers</dt><dd>{len(db_servers)} ({db_names})</dd>
      <dt>Storage servers</dt><dd>{len(storage_servers)} ({storage_names})</dd>
    </dl>
    """


def cpu_inventory_map(metadata: dict) -> dict[str, dict]:
    return {
        str(item.get("host")): item
        for item in metadata.get("cpu_inventory", [])
        if isinstance(item, dict) and item.get("host")
    }


def cpu_cluster_capacity(metadata: dict) -> tuple[float | None, float | None]:
    inventory = metadata.get("cpu_inventory", [])
    logical = sum(float(item.get("logical_cpus") or 0) for item in inventory if isinstance(item, dict))
    ocpus = sum(float(item.get("physical_cores_ocpus") or 0) for item in inventory if isinstance(item, dict))
    return (logical or None, ocpus or None)


def executive_cards(summary: pd.DataFrame, metadata: dict) -> str:
    cards = []
    logical_cpus, ocpus = cpu_cluster_capacity(metadata)
    specs = [
        ("Peak DB server CPU", "cpu_used_pct", "cpu", "%", CPU_WARN, CPU_CRIT),
        ("Peak DB/cell memory", "memory_used_pct", "memory", "%", MEM_WARN, MEM_CRIT),
        ("Peak cell disk I/O util", "CD_IO_UTIL", "cell_io", "%", CELL_IO_WARN, CELL_IO_CRIT),
    ]
    if not metric_summary(summary, "network_total_mb_sec", "network").empty:
        specs.append(("Peak network throughput", "network_total_mb_sec", "network", "MB/sec", None, None))
    for title, metric, source, unit, warn, crit in specs:
        rows = metric_summary(summary, metric, source)
        if rows.empty:
            value = None
            detail = "No data"
            status = "No data"
        else:
            top = rows.iloc[0]
            value = float(top["max"])
            detail = f"{top['host']} / {top['entity']}"
            status = threshold_status(value, warn or math.inf, crit or math.inf) if warn is not None else "Info"
        formatted = "No data" if value is None else f"{value:,.2f} {unit}"
        cards.append(
            f"<div class='card {status.lower().replace(' ', '-')}'><div class='card-title'>{title}</div>"
            f"<div class='card-value'>{formatted}</div><div class='card-status'>{status}</div>"
            f"<div class='card-detail'>{detail}</div></div>"
        )
    if ocpus is not None:
        cards.append(
            "<div class='card info'><div class='card-title'>Cluster CPU capacity</div>"
            f"<div class='card-value'>{ocpus:,.0f} OCPUs</div><div class='card-status'>Info</div>"
            f"<div class='card-detail'>{logical_cpus:,.0f} logical CPUs / hardware threads</div></div>"
        )
    return "<div class='cards'>" + "\n".join(cards) + "</div>"


def findings(summary: pd.DataFrame, metadata: dict) -> str:
    lines = []
    cpu = metric_summary(summary, "cpu_used_pct", "cpu")
    if not cpu.empty:
        top = cpu.iloc[0]
        inv = cpu_inventory_map(metadata).get(str(top["host"]), {})
        ocpus = inv.get("physical_cores_ocpus")
        busy_ocpus = (float(top["max"]) / 100.0 * float(ocpus)) if ocpus else None
        busy_clause = f", about {busy_ocpus:.1f} busy OCPUs of {float(ocpus):.0f}" if busy_ocpus is not None else ""
        lines.append(
            f"Highest CPU utilization was {top['max']:.1f}% on {top['host']} "
            f"(average {top['avg']:.1f}%, p95 {top['p95']:.1f}%{busy_clause})."
        )
    memory = metric_summary(summary, "memory_used_pct", "memory")
    if not memory.empty:
        top = memory.iloc[0]
        lines.append(
            f"Highest memory utilization was {top['max']:.1f}% on {top['host']} "
            f"(average {top['avg']:.1f}%, p95 {top['p95']:.1f}%)."
        )
    cell = metric_summary(summary, "CD_IO_UTIL", "cell_io")
    if not cell.empty:
        top = cell.iloc[0]
        lines.append(
            f"Highest cell disk I/O utilization was {top['max']:.1f}% on {top['entity']} "
            f"(average {top['avg']:.1f}%, p95 {top['p95']:.1f}%)."
        )
    network = metric_summary(summary, "network_total_mb_sec", "network")
    if not network.empty:
        top = network.iloc[0]
        lines.append(
            f"Highest observed network throughput was {top['max']:.2f} MB/sec on {top['host']} "
            f"(average {top['avg']:.2f} MB/sec)."
        )
    db_specific = summary[
        (summary["source"] == "database_server")
        & (~summary["metric"].isin(["DS_TEMP", "DS_CPU_COUNT"]))
    ]
    if db_specific.empty:
        lines.append(
            "No per-database workload attribution metrics were found in these ExaCHK ZIPs; "
            "database-specific reporting is limited to inventory and server-level capacity data."
        )
    if not lines:
        lines.append("No capacity-planning metrics were parsed from this package.")
    return "<ul>" + "".join(f"<li>{line}</li>" for line in lines) + "</ul>"


def render_report(
    cluster: str,
    df: pd.DataFrame,
    summary: pd.DataFrame,
    metadata: dict,
    out_html: Path,
    window_label: str,
    plots_href: str | None = None,
) -> None:
    cpu_data = aggregate_timeseries(df, "cpu", "cpu_used_pct")
    mem_data = aggregate_timeseries(df, "memory", "memory_used_pct")
    net_data = aggregate_timeseries(df, "network", "network_total_mb_sec")
    cell_data = top_timeseries(df, "cell_io", "CD_IO_UTIL", 12)
    cell_data["series"] = cell_data["entity"] if not cell_data.empty else pd.Series(dtype=str)

    cpu_summary = metric_summary(summary, "cpu_used_pct", "cpu")
    mem_summary = metric_summary(summary, "memory_used_pct", "memory")
    cell_summary = metric_summary(summary, "CD_IO_UTIL", "cell_io")
    net_summary = metric_summary(summary, "network_total_mb_sec", "network")
    db_summary = summary[summary["source"] == "database_server"].sort_values(["metric", "host"])
    network_chart_html = ""
    network_summary_html = ""
    if not net_data.empty:
        network_chart_html = make_dual_network_chart(net_data, "Network Throughput by Server")
        network_summary_html = (
            "<h3>Network Throughput</h3>"
            + make_table(net_summary, ["host", "entity", "samples", "min", "avg", "max", "p95", "first_sample", "last_sample"])
        )
    standalone_link_html = (
        f"<p><a href='{plots_href}'>Open standalone capacity and autoscale Plotly graphs</a></p>"
        if plots_href
        else ""
    )

    html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>ExaCHK Capacity Report - {cluster}</title>
  <script src="https://cdn.plot.ly/plotly-3.1.0.min.js"></script>
  <style>
    body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; color: #1f2933; background: #f6f7f9; }}
    header {{ background: #102232; color: white; padding: 28px 36px; }}
    header h1 {{ margin: 0 0 8px; font-size: 28px; font-weight: 650; }}
    header p {{ margin: 0; color: #d4dde5; }}
    main {{ max-width: 1320px; margin: 0 auto; padding: 26px 28px 48px; }}
    section {{ background: white; border: 1px solid #d8dee6; border-radius: 8px; padding: 20px; margin: 0 0 18px; }}
    h2 {{ margin: 0 0 14px; font-size: 20px; }}
    h3 {{ margin: 22px 0 10px; font-size: 16px; }}
    .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; margin: 12px 0 6px; }}
    .card {{ border: 1px solid #d8dee6; border-radius: 8px; padding: 14px; background: #fbfcfd; }}
    .card.warning {{ border-color: #d88a00; background: #fff8ea; }}
    .card.critical {{ border-color: #c83232; background: #fff1f1; }}
    .card-title {{ font-size: 13px; color: #52616f; }}
    .card-value {{ font-size: 26px; font-weight: 700; margin-top: 6px; }}
    .card-status {{ font-size: 13px; font-weight: 650; margin-top: 3px; }}
    .card-detail {{ font-size: 12px; color: #52616f; margin-top: 6px; overflow-wrap: anywhere; }}
    .inventory {{ display: grid; grid-template-columns: 190px 1fr; gap: 8px 16px; }}
    .inventory dt {{ font-weight: 650; color: #52616f; }}
    .inventory dd {{ margin: 0; }}
    table.data {{ border-collapse: collapse; width: 100%; font-size: 13px; }}
    table.data th, table.data td {{ border-bottom: 1px solid #e4e9ef; padding: 7px 8px; text-align: left; }}
    table.data th {{ background: #f1f4f7; color: #334; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(480px, 1fr)); gap: 16px; }}
    .empty {{ color: #687684; font-style: italic; }}
    .note {{ color: #52616f; font-size: 13px; }}
  </style>
</head>
<body>
  <header>
    <h1>ExaCHK Capacity Report - {cluster}</h1>
    <p>5-minute workload-capacity metrics with min, max, average, and p95 summaries. Reporting window: {window_label}.</p>
  </header>
  <main>
    <section>
      <h2>Executive Summary</h2>
      {inventory_html(metadata)}
      {executive_cards(summary, metadata)}
      {findings(summary, metadata)}
      {standalone_link_html}
      <p class="note">Thresholds used: CPU warning {CPU_WARN:g}% / critical {CPU_CRIT:g}%; memory warning {MEM_WARN:g}% / critical {MEM_CRIT:g}%; cell I/O warning {CELL_IO_WARN:g}% / critical {CELL_IO_CRIT:g}%; storage capacity warning {STORAGE_WARN:g}% / critical {STORAGE_CRIT:g}%.</p>
    </section>

    <section>
      <h2>Utilization Trends</h2>
      {make_line_chart(cpu_data, "CPU Used by Server", "CPU used %", warn=CPU_WARN, crit=CPU_CRIT)}
      {make_line_chart(mem_data, "Memory Used by Server", "Memory used %", warn=MEM_WARN, crit=MEM_CRIT)}
      {make_line_chart(cell_data, "Top Cell Disk I/O Utilization", "I/O utilization %", line_col="series", warn=CELL_IO_WARN, crit=CELL_IO_CRIT)}
      {network_chart_html}
    </section>

    <section>
      <h2>Top I/O Spikes</h2>
      <p class="note">This table explains the largest cell disk utilization spikes. Isolated hot spots have one or a few disks above threshold on a cell; broad events have several disks above threshold at the same timestamp.</p>
      {make_io_spike_table(df)}
    </section>

    <section>
      <h2>Operator Summaries</h2>
      <h3>CPU Capacity and Busy OCPUs</h3>
      <p class="note">CPU(s) from Linux `lscpu` is the logical hardware-thread count. Physical cores/OCPUs are calculated from sockets x cores per socket. Used CPU counts are computed as busy percent x available count, so the table shows both used logical CPUs and used OCPUs.</p>
      {make_cpu_capacity_table(cpu_summary, metadata)}
      {make_storage_cell_cpu_table(cpu_summary, metadata)}
      <h3>Cluster Memory Capacity</h3>
      <p class="note">Memory capacity is calculated from ExaCHK memTotal and memAvailable samples. Used memory is total minus available, shown in GB alongside used percentage.</p>
      {make_cluster_memory_table(df)}
      <h3>Memory Used Percent</h3>
      {make_memory_capacity_table(df)}
      <h3>Cell Disk I/O Utilization</h3>
      {make_table(cell_summary, ["host", "entity", "samples", "min", "avg", "max", "p95", "first_sample", "last_sample"])}
      {network_summary_html}
      <h3>Database Server / Database-Specific Metrics</h3>
      {make_table(db_summary, ["host", "entity", "metric", "samples", "min", "avg", "max", "p95", "first_sample", "last_sample"], max_rows=40)}
    </section>
  </main>
</body>
</html>
"""
    out_html.write_text(html, encoding="utf-8")


def render_standalone_plots(
    cluster: str,
    df: pd.DataFrame,
    metadata: dict,
    output_dir: Path,
    window_label: str,
    autoscale_target_pct: float,
    autoscale_floor_ocpus: float,
) -> tuple[Path, pd.DataFrame, pd.DataFrame]:
    plots_dir = output_dir / "plots" / cluster / "html"
    plots_dir.mkdir(parents=True, exist_ok=True)
    plan = cluster_cpu_autoscale_plan(df, metadata, autoscale_target_pct, autoscale_floor_ocpus)
    occurrences = autoscale_occurrence_table(plan)

    cpu_5min = aggregate_timeseries(df, "cpu", "cpu_used_pct")
    cpu_hourly = pd.DataFrame()
    if not cpu_5min.empty:
        cpu_hourly = (
            cpu_5min.set_index("timestamp")
            .groupby("host")["value"]
            .resample("1h")
            .mean()
            .dropna()
            .reset_index()
            .sort_values("timestamp")
        )
    memory = cluster_memory_timeseries(df)
    iops = io_iops_timeseries(df)
    storage = storage_snapshot(df)

    plan_csv = plots_dir / f"{cluster}_autoscale_plan.csv"
    occurrences_csv = plots_dir / f"{cluster}_autoscale_occurrences.csv"
    if not plan.empty:
        plan.to_csv(plan_csv, index=False)
    if not occurrences.empty:
        occurrences.to_csv(occurrences_csv, index=False)

    occurrence_table_html = make_table(
        occurrences,
        [
            "recommended_ocpus",
            "recommended_per_node_ocpus",
            "samples",
            "percent_of_time",
            "max_peak_host_cpu_pct",
            "max_planned_peak_cpu_pct",
            "license_capped_samples",
            "first_sample",
            "last_sample",
        ],
        max_rows=40,
    )
    storage_table_html = make_table(
        storage,
        ["timestamp", "entity", "total_tb", "used_tb", "free_tb", "storage_used_pct"],
        max_rows=20,
    )

    html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>ExaCHK Standalone Capacity Plots - {cluster}</title>
  <script src="https://cdn.plot.ly/plotly-3.1.0.min.js"></script>
  <style>
    body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; color: #1f2933; background: #f6f7f9; }}
    header {{ background: #102232; color: white; padding: 28px 36px; }}
    header h1 {{ margin: 0 0 8px; font-size: 28px; font-weight: 650; }}
    header p {{ margin: 0; color: #d4dde5; }}
    main {{ max-width: 1480px; margin: 0 auto; padding: 26px 28px 48px; }}
    section {{ background: white; border: 1px solid #d8dee6; border-radius: 8px; padding: 20px; margin: 0 0 18px; }}
    h2 {{ margin: 0 0 12px; font-size: 20px; }}
    table.data {{ border-collapse: collapse; width: 100%; font-size: 13px; margin-top: 10px; }}
    table.data th, table.data td {{ border-bottom: 1px solid #e4e9ef; padding: 7px 8px; text-align: left; }}
    table.data th {{ background: #f1f4f7; color: #334; }}
    .empty {{ color: #687684; font-style: italic; }}
    .note {{ color: #52616f; font-size: 13px; }}
  </style>
</head>
<body>
  <header>
    <h1>ExaCHK Standalone Capacity Plots - {cluster}</h1>
    <p>Standalone Plotly graphs from ExaCHK workload-capacity data. Reporting window: {window_label}.</p>
  </header>
  <main>
    <section>
      <h2>CPU Peaks and Valleys</h2>
      <p class="note">These charts show the observed workload variability before autoscale planning is applied. The 5-minute view preserves peak and valley behavior; the hourly view smooths the shape for longer-range pattern review.</p>
      {make_cpu_peak_chart(cpu_5min, "Database Server CPU Used", "5-minute samples")}
      {make_cpu_peak_chart(cpu_hourly, "Database Server CPU Used", "hourly averages")}
    </section>
    <section>
      <h2>Cluster OCPU Autoscale Plan</h2>
      <p class="note">The plan sizes at cluster level because OCPU changes apply evenly across database servers. Recommended OCPUs are shown as cluster totals plus per-node equivalents; per-node values may be odd as long as the cluster total is divisible by the database server count. The measured cluster total OCPU allocation is treated as the license ceiling, the minimum cluster floor is {autoscale_floor_ocpus:g} OCPUs, and the default ODyS scale-up threshold is {autoscale_target_pct:g}%.</p>
      {make_autoscale_chart(plan, "Cluster OCPU Autoscale Plan")}
      {make_cpu_distribution_chart(plan, "Recommended OCPU Setting Occurrences")}
      {occurrence_table_html}
      <h2>Recommended ODyS Parameters</h2>
      {odys_config_table(plan)}
    </section>
    <section>
      <h2>Memory Used</h2>
      {make_memory_cluster_chart(memory, "Cluster Memory Used")}
    </section>
    <section>
      <h2>R/W IOPS</h2>
      {make_iops_chart(iops, "Cell R/W IOPS")}
    </section>
    <section>
      <h2>Storage Used</h2>
      <p class="note">ASM storage capacity is available in these packages as a collection-time snapshot rather than a 5-minute time series.</p>
      {make_storage_chart(storage, "ASM Storage Used")}
      {storage_table_html}
    </section>
  </main>
</body>
</html>
"""
    out_html = plots_dir / f"{cluster}_standalone_plots.html"
    out_html.write_text(html, encoding="utf-8")
    return out_html, plan, occurrences


def write_csvs(
    cluster: str,
    df: pd.DataFrame,
    summary: pd.DataFrame,
    output_dir: Path,
    autoscale_plan: pd.DataFrame | None = None,
    autoscale_occurrences: pd.DataFrame | None = None,
) -> None:
    focused = df[df["metric"].isin(REPORT_TIMESERIES_METRICS)].copy()
    focused.to_csv(output_dir / f"{cluster}_timeseries_5min.csv", index=False)
    summary.to_csv(output_dir / f"{cluster}_summary.csv", index=False)
    if autoscale_plan is not None and not autoscale_plan.empty:
        autoscale_plan.to_csv(output_dir / f"{cluster}_autoscale_plan.csv", index=False)
    if autoscale_occurrences is not None and not autoscale_occurrences.empty:
        autoscale_occurrences.to_csv(output_dir / f"{cluster}_autoscale_occurrences.csv", index=False)


def filter_window(df: pd.DataFrame, days: int | None) -> tuple[pd.DataFrame, str]:
    if df.empty:
        return df, "no parsed data"
    if days is None:
        first = df["timestamp"].min()
        last = df["timestamp"].max()
        return df, f"full history ({first} to {last})"
    last = df["timestamp"].max()
    start = last - pd.Timedelta(days=days)
    filtered = df[df["timestamp"] >= start].copy()
    return filtered, f"latest {days} days ({start} to {last})"


def analyze(
    input_dir: Path,
    output_dir: Path,
    days: int | None,
    include_network: bool,
    autoscale_target_pct: float,
    autoscale_floor_ocpus: float,
) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    zip_paths = sorted(input_dir.glob("*.zip"))
    if not zip_paths:
        raise SystemExit(f"No ZIP files found under {input_dir}")

    index_rows = []
    for zip_path in zip_paths:
        cluster_input = discover_cluster(zip_path)
        print(f"Analyzing {cluster_input.cluster} from {zip_path.name}", flush=True)
        sampled, metadata = load_cluster_data(cluster_input, include_network)
        print(f"  parsed {len(sampled):,} 5-minute metric rows", flush=True)
        sampled, window_label = filter_window(sampled, days)
        print(f"  reporting {len(sampled):,} rows for {window_label}", flush=True)
        summary = summarize(sampled)
        report_path = output_dir / f"{cluster_input.cluster}_capacity_report.html"
        plots_path, autoscale_plan, autoscale_occurrences = render_standalone_plots(
            cluster_input.cluster,
            sampled,
            metadata,
            output_dir,
            window_label,
            autoscale_target_pct,
            autoscale_floor_ocpus,
        )
        plots_href = plots_path.relative_to(output_dir).as_posix()
        render_report(cluster_input.cluster, sampled, summary, metadata, report_path, window_label, plots_href)
        write_csvs(cluster_input.cluster, sampled, summary, output_dir, autoscale_plan, autoscale_occurrences)
        print(f"  wrote {report_path}", flush=True)
        print(f"  wrote {plots_path}", flush=True)
        index_rows.append(
            {
                "cluster": cluster_input.cluster,
                "zip": zip_path.name,
                "report": report_path.name,
                "plots": plots_href,
                "series_rows": len(sampled),
                "summary_rows": len(summary),
            }
        )

    write_index(index_rows, output_dir)


def write_index(rows: list[dict], output_dir: Path) -> None:
    links = "\n".join(
        f"<tr><td>{row['cluster']}</td><td>{row['zip']}</td><td><a href='{row['report']}'>{row['report']}</a></td><td><a href='{row['plots']}'>standalone plots</a></td><td>{row['series_rows']:,}</td><td>{row['summary_rows']:,}</td></tr>"
        for row in rows
    )
    html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>ExaCHK Capacity Reports</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 34px; color: #1f2933; }}
    table {{ border-collapse: collapse; min-width: 920px; }}
    th, td {{ border-bottom: 1px solid #d8dee6; padding: 9px 10px; text-align: left; }}
    th {{ background: #f1f4f7; }}
  </style>
</head>
<body>
  <h1>ExaCHK Capacity Reports</h1>
  <table>
    <thead><tr><th>Cluster</th><th>Source ZIP</th><th>Report</th><th>Standalone plots</th><th>5-min series rows</th><th>Summary rows</th></tr></thead>
    <tbody>{links}</tbody>
  </table>
</body>
</html>
"""
    (output_dir / "index.html").write_text(html, encoding="utf-8")
    pd.DataFrame(rows).to_csv(output_dir / "index.csv", index=False)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, default=Path("exachk-data"), help="Directory containing ExaCHK ZIP files")
    parser.add_argument("--output-dir", type=Path, default=Path("reports/exachk-analysis"), help="Report output directory")
    parser.add_argument("--days", type=int, default=90, help="Report the latest N days of parsed history")
    parser.add_argument("--full-history", action="store_true", help="Report all parsed history instead of the latest window")
    parser.add_argument("--include-network", action="store_true", help="Parse and report detailed network metrics")
    parser.add_argument("--autoscale-target-pct", type=float, default=AUTOSCALE_TARGET_PCT, help="Target maximum CPU percent / ODyS maxthreshold for OCPU autoscale planning")
    parser.add_argument("--autoscale-floor-ocpus", type=float, default=AUTOSCALE_FLOOR_OCPUS, help="Minimum cluster OCPU setting for autoscale planning")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    analyze(
        args.input_dir,
        args.output_dir,
        None if args.full_history else args.days,
        args.include_network,
        args.autoscale_target_pct,
        args.autoscale_floor_ocpus,
    )


if __name__ == "__main__":
    main()
