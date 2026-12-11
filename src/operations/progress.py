import json
from copy import deepcopy

NORMAL_WAIT = {"ContainerCreating", "PodInitializing"}


def pod_snapshot(pod, warnings):
    metadata, spec, status = pod["metadata"], pod["spec"], pod.get("status", {})
    phase = status.get("phase", "Pending")
    problem = None
    for condition in status.get("conditions", []):
        if (
            condition["type"] == "PodScheduled"
            and condition["status"] == "False"
            and condition.get("message")
        ):
            problem = condition
            break
    if not problem:
        for container in status.get("initContainerStatuses", []) + status.get(
            "containerStatuses", []
        ):
            state = container.get("state", {})
            waiting = state.get("waiting")
            terminated = state.get("terminated")
            if waiting and waiting.get("reason") not in NORMAL_WAIT:
                problem = waiting
                break
            if terminated and terminated.get("exitCode", 0) != 0:
                problem = {
                    "reason": terminated.get("reason") or "ContainerError",
                    "message": terminated.get("message")
                    or f"컨테이너 종료 코드 {terminated['exitCode']}",
                }
                break
    if not problem and phase in {"Failed", "Unknown"} and status.get("reason"):
        problem = status
    if not problem and phase in {"Pending", "Failed", "Unknown"}:
        problem = warnings.get(("Pod", metadata["name"]))

    rank = metadata.get("labels", {}).get("ngds/rank") or metadata.get(
        "annotations", {}
    ).get("batch.kubernetes.io/job-completion-index")
    snapshot = {
        "name": metadata["name"],
        "node": spec.get("nodeName"),
        "rank": int(rank) if rank is not None and rank.isdecimal() else None,
        "phase": phase,
    }
    if problem:
        snapshot["issue"] = {
            "reason": problem.get("reason") or "Warning",
            "message": problem.get("message") or problem.get("reason") or phase,
        }
    return snapshot


def describe_progress(run, descriptor, job, pods, warnings, observation_error):
    workers = []
    issues = []
    for pod in pods:
        snapshot = pod_snapshot(pod, warnings)
        if pod["metadata"].get("labels", {}).get("app") == "worker":
            workers.append(snapshot)
        if issue := snapshot.get("issue"):
            if issue not in issues:
                issues.append(issue)
    workers.sort(
        key=lambda worker: (worker["rank"] is None, worker["rank"], worker["name"])
    )

    if job and not workers:
        event = warnings.get(("JobSet", run["attempt_id"]))
        if event and event.get("message"):
            issues.append(
                {"reason": event.get("reason", "Warning"), "message": event["message"]}
            )

    if run["status"] == "running":
        phase = (
            "finishing"
            if descriptor
            and descriptor.get("status") == "complete"
            or workers
            and all(worker["phase"] == "Succeeded" for worker in workers)
            else "training"
        )
    elif not descriptor:
        phase = "coordinator"
    elif not workers:
        phase = "worker_creation"
    elif any(not worker["node"] for worker in workers):
        phase = "scheduling"
    elif any(worker["phase"] == "Pending" for worker in workers):
        phase = "worker_startup"
    elif not descriptor.get("all_workers_registered"):
        phase = "registration"
    else:
        phase = "preparing"

    return {
        "phase": phase,
        "workers": workers,
        "issues": issues,
        "observation_error": observation_error,
    }


def record_progress(run, observed_at):
    attempt = run["attempts"][-1]
    history = attempt.get("progress_history")
    if history is None:
        if run["status"] not in {"starting", "waiting", "running"}:
            return
        history = attempt["progress_history"] = {}

    progress = run.get("progress", {})
    phase = progress.get("phase")
    if run["status"] == "complete":
        phase = "finishing"
    elif not phase:
        phase = "training" if run["status"] == "running" else "coordinator"

    snapshot = {
        "status": run["status"],
        "registered": list(run["registered"]),
        "workers": deepcopy(progress.get("workers", [])),
        "issues": deepcopy(progress.get("issues", [])),
        "observation_error": progress.get("observation_error"),
        "detail": run.get("detail"),
    }
    entry = history.get(phase)
    if entry is None:
        history[phase] = {"first_observed_at": observed_at, "first": snapshot}
    elif snapshot != entry.get("last", entry["first"]):
        entry["last_observed_at"] = observed_at
        entry["last"] = snapshot


def training_progress(path, now_ms):
    limit = 128 * 1024
    try:
        with path.open("rb") as stream:
            offset = max(0, stream.seek(0, 2) - limit)
            stream.seek(offset)
            lines = stream.read(limit).splitlines()
    except OSError:
        return None
    if offset:
        lines = lines[1:]
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and all(
            type(row.get(key)) is int
            for key in ("epoch_index", "global_step", "iteration_finished_at_unix_ms")
        ):
            rows.append(row)
    if not rows:
        return None
    first, last = rows[max(0, len(rows) - 200)], rows[-1]
    step = last["global_step"]
    completed = step + 1
    finished_ms = last["iteration_finished_at_unix_ms"]
    total = last.get("total_steps")
    if type(total) is not int or not 1 <= completed <= total:
        total = None
    result = {
        "epoch": last["epoch_index"] + 1,
        "completed_steps": completed,
        "total_steps": total,
        "remaining_seconds": None,
    }
    elapsed = (finished_ms - first["iteration_finished_at_unix_ms"]) / 1000
    steps = step - first["global_step"]
    if total == completed:
        result["remaining_seconds"] = 0.0
    elif total is not None and steps >= 10 and elapsed > 0:
        seconds_per_step = elapsed / steps
        if now_ms - finished_ms <= max(60, 5 * seconds_per_step) * 1000:
            result["remaining_seconds"] = (total - completed) * seconds_per_step
    return result
