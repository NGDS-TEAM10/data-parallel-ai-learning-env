import csv
import io
import json
import logging
import math
import re
import shutil
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZipFile


DASHBOARD = Path("/dashboards/dashboard.json")
QUERY_LABEL = "ngds_export_query"
SUMMARY_FIELDS = (
    "total_learning_seconds",
    "learning_prep_seconds",
    "total_run_seconds",
    "processed_samples",
    "replayed_samples",
    "observed_iterations",
    "node_computing_time_imbalance",
    "node_load_imbalance",
    "total_computing_load_core_seconds",
    "gradient_sync_rank_seconds",
    "allocation_wait_rank_seconds",
    "quality",
)
RUN_FIELDS = ("task", "calculator", "device", "epochs", "global_batch_size")


def exportable(run):
    return run["status"] == "complete" and not run.get("cleanup_pending")


def csv_text(fields, rows):
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=fields)
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue()


def run_summary(run):
    benchmark = run.get("benchmark") or {}
    seconds = benchmark.get("total_learning_seconds")
    samples = benchmark.get("processed_samples")
    return {
        "run_id": run["id"],
        **{key: run.get(key) for key in RUN_FIELDS},
        "nodes": " ".join(run.get("nodes", [])),
        "test_pattern_id": (run.get("test_pattern") or {}).get("id"),
        **{key: benchmark.get(key) for key in SUMMARY_FIELDS},
        "samples_per_second": (
            samples / seconds if samples is not None and seconds else None
        ),
        "accuracy": (benchmark.get("evaluation") or {}).get("accuracy"),
    }


def dashboard_queries(dashboard_file, run_id, attempt_id):
    dashboard = json.loads(dashboard_file.read_text())
    for panel in dashboard["panels"]:
        unit = panel.get("fieldConfig", {}).get("defaults", {}).get("unit", "")
        for target in panel.get("targets", []):
            if target.get("hide") or not target.get("expr"):
                continue
            expression = target["expr"]
            selector = f'run_id=~"{run_id}|{attempt_id}",attempt_id=~"{attempt_id}|"'
            yield {
                "panel_id": panel["id"],
                "panel_title": panel["title"],
                "unit": unit,
                "ref_id": target["refId"],
                "scope": "attempt" if "$run" in expression else "node",
                "query": expression.replace('run_id=~"$run"', selector),
            }


def query_dashboard(url, queries, start, end, step):
    expression = " or ".join(
        f'label_replace(({query["query"]}), "{QUERY_LABEL}", "{index}", "__name__", ".*")'
        for index, query in enumerate(queries)
    )
    data = urlencode({"query": expression, "start": start, "end": end, "step": step})
    with urlopen(
        url.rstrip("/") + "/api/v1/query_range", data=data.encode(), timeout=6
    ) as response:
        result = json.load(response)
    if result["status"] != "success":
        raise ValueError(result.get("error", "Prometheus query failed"))
    return result["data"]["result"], result.get("warnings", [])


def write_dashboard(archive, folder, url, dashboard_file, run_id, attempt):
    start, end = attempt.get("started"), attempt.get("ended")
    if not url or not start or not end or end < start:
        archive.writestr(f"{folder}/status.json", json.dumps({"status": "unavailable"}))
        return

    step = max(15, math.ceil((end - start) / 5000))
    try:
        queries = list(dashboard_queries(dashboard_file, run_id, attempt["id"]))
        series, warnings = query_dashboard(url, queries, start, end, step)
    except (OSError, ValueError, KeyError) as error:
        logging.warning("Dashboard export failed for %s: %s", attempt["id"], error)
        archive.writestr(
            f"{folder}/status.json", json.dumps({"status": "query_failed"})
        )
        return

    counts = [0] * len(queries)
    with archive.open(f"{folder}/timeseries.csv", "w", force_zip64=True) as target:
        with io.TextIOWrapper(target, encoding="utf-8", newline="") as output:
            csv_writer = csv.writer(output)
            csv_writer.writerow(
                ("panel_id", "ref_id", "timestamp_unix", "value", "labels")
            )
            for item in series:
                labels = {**item["metric"]}
                index = int(labels.pop(QUERY_LABEL))
                query = queries[index]
                if (
                    query["scope"] == "node"
                    and labels.get("node_name") not in attempt["nodes"]
                ):
                    continue
                counts[index] += 1
                encoded_labels = json.dumps(labels, ensure_ascii=False, sort_keys=True)
                csv_writer.writerows(
                    (query["panel_id"], query["ref_id"], stamp, value, encoded_labels)
                    for stamp, value in item["values"]
                )

    manifest = [
        {**query, "series_count": count}
        for query, count in zip(queries, counts, strict=True)
    ]
    archive.writestr(
        f"{folder}/queries.csv",
        csv_text(
            (
                "panel_id",
                "panel_title",
                "unit",
                "ref_id",
                "scope",
                "query",
                "series_count",
            ),
            manifest,
        ),
    )
    archive.writestr(
        f"{folder}/status.json",
        json.dumps(
            {
                "status": "ok",
                "start_unix": start,
                "end_unix": end,
                "step_seconds": step,
                "warnings": warnings,
            },
            ensure_ascii=False,
        ),
    )


def write_metrics_export(output, root, runs, prometheus_url, dashboard_file=DASHBOARD):
    summaries = [run_summary(run) for run in runs]
    root = root.resolve()
    with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=3) as archive:
        archive.writestr("summary.csv", csv_text(summaries[0].keys(), summaries))
        for run in runs:
            run_id = run["id"]
            archive.writestr(
                f"runs/{run_id}/run.json",
                json.dumps(run, indent=2, ensure_ascii=False),
            )
            for attempt in run.get("attempts", []):
                attempt_id = attempt["id"]
                if not re.fullmatch(re.escape(run_id) + r"-a[0-9]+", attempt_id):
                    continue
                directory = root / run_id / "metrics" / attempt_id
                coordinator_trace = directory / "coordinator-decisions.jsonl"
                for source in [*sorted(directory.glob("rank-*")), coordinator_trace]:
                    if source != coordinator_trace and not re.fullmatch(
                        r"rank-[0-9]+\.jsonl?", source.name
                    ):
                        continue
                    if source.resolve() != source or not source.is_file():
                        continue
                    try:
                        stream = source.open("rb")
                    except FileNotFoundError:
                        continue
                    with stream, archive.open(
                        f"runs/{run_id}/metrics/{attempt_id}/{source.name}",
                        "w",
                        force_zip64=True,
                    ) as target:
                        shutil.copyfileobj(stream, target)
                write_dashboard(
                    archive,
                    f"dashboard/{run_id}/{attempt_id}",
                    prometheus_url,
                    dashboard_file,
                    run_id,
                    attempt,
                )
