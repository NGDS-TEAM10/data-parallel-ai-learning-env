"""Common runtime capability and result validation; no allocation policy."""

from copy import deepcopy
from dataclasses import asdict
import json
import re
from calculator.batch import valid_allocation
from calculator.api import AllocationCalculator, ResourceMetricRequirement
from calculator.metrics import validate_profile


def _resource_requirements(calculator):
    requirements = calculator.resource_requirements
    if not isinstance(requirements, (tuple, list)) or len(requirements) > 8:
        raise ValueError("resource_requirements must contain at most 8 entries")
    seen, result = (set(), [])
    for req in requirements:
        if (
            not isinstance(req, ResourceMetricRequirement)
            or not isinstance(req.metric, str)
            or (not re.fullmatch("[A-Za-z_][A-Za-z0-9_.]{0,63}", req.metric))
            or (not isinstance(req.promql, str))
            or (not req.promql.strip())
            or (len(req.promql.encode("utf-8")) > 4096)
            or (req.scope not in ("pod", "node", "global"))
            or (req.metric in seen)
            or (type(req.window_seconds) is not int)
            or (not 0 <= req.window_seconds <= 3600)
            or (type(req.resolution_seconds) is not int)
            or (not 1 <= req.resolution_seconds <= 3600)
            or (req.window_seconds // req.resolution_seconds > 240)
            or (type(req.max_age_seconds) is not int)
            or (not 1 <= req.max_age_seconds <= 3600)
        ):
            raise ValueError("unsupported resource metric requirement")
        seen.add(req.metric)
        result.append(asdict(req))
    return result


def profile_for(calculator):
    if not isinstance(calculator, AllocationCalculator):
        raise ValueError("calculator must implement AllocationCalculator")
    if (
        not isinstance(calculator.name, str)
        or not calculator.name.strip()
        or type(calculator.version) is not int
        or (calculator.version < 1)
    ):
        raise ValueError("invalid calculator identity")
    requirements = []
    for requirement in calculator.requirements:
        item = asdict(requirement)
        item["group_by"] = list(item["group_by"])
        item["window"] = dict(item["window"])
        if item["max_age_seconds"] is None:
            item.pop("max_age_seconds")
        if item["time_anchor"] is None:
            item.pop("time_anchor")
        requirements.append(item)
    result = {
        "name": calculator.name,
        "version": calculator.version,
        "requirements": requirements,
        "evaluation_policy": deepcopy(calculator.evaluation_policy),
    }
    resources = _resource_requirements(calculator)
    if resources:
        result["resource_requirements"] = resources
    json.dumps(result, allow_nan=False)
    try:
        validate_profile(result)
    except (ValueError, TypeError, KeyError) as exc:
        raise ValueError(f"unsupported monitoring profile: {exc}") from exc
    return result


def validate_decision(result, current_sizes, budget, limits):
    if not isinstance(result, dict) or result.get("kind") not in (
        "NEW_COMPOSITION",
        "NO_CHANGE",
    ):
        raise ValueError("invalid calculator decision")
    kind = result["kind"]
    sizes = (
        result.get("local_batch_sizes")
        if kind == "NEW_COMPOSITION"
        else current_sizes[:]
    )
    if not valid_allocation(sizes, budget, limits):
        raise ValueError("invalid calculator allocation")
    return (kind, sizes[:])
