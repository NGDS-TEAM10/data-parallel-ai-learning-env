import json
import random
import re
import time
from uuid import uuid4


PATTERN_ID = re.compile(r"pattern-[a-f0-9]{16}")
NODE_NAME = re.compile(r"[a-z0-9](?:[-.a-z0-9]{0,251}[a-z0-9])?")


def integer(data, key, lower, upper):
    value = data.get(key)
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"{key} must be between {lower} and {upper}")
    return value


def pattern_name(data):
    name = data.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
        raise ValueError("Pattern name must contain 1 to 100 characters")
    return name.strip()


def create_pattern(data, nodes):
    name = pattern_name(data)
    if not nodes:
        raise ValueError("No computing nodes are available")
    minimum = integer(data, "min_events", 1, 16)
    maximum = integer(data, "max_events", minimum, 16)
    min_duration = integer(data, "min_duration_percent", 1, 100)
    max_duration = integer(data, "max_duration_percent", min_duration, 100)
    first = integer(data, "start_min_percent", 0, 100 - min_duration)
    last = integer(data, "start_max_percent", first, 99)
    min_load = integer(data, "min_load_percent", 1, 100)
    max_load = integer(data, "max_load_percent", min_load, 100)
    seed = (
        random.SystemRandom().getrandbits(32)
        if "seed" not in data
        else integer(data, "seed", 0, 2**32 - 1)
    )

    gap = min_duration + 1
    latest = min(last, 100 - min_duration)
    if latest - first < (maximum - 1) * gap:
        raise ValueError(
            "The start range and minimum duration cannot fit the maximum event count"
        )
    generator = random.Random(seed)
    count = generator.randint(minimum, maximum)
    events = []
    earliest = first
    for index in range(count):
        remaining = count - index - 1
        start = generator.randint(earliest, latest - remaining * gap)
        longest = min(max_duration, 100 - start)
        if remaining:
            longest = min(longest, latest - start - 1 - (remaining - 1) * gap)
        duration = generator.randint(min_duration, longest)
        events.append(
            {
                "id": index + 1,
                "node": generator.choice(nodes),
                "start_percent": start,
                "end_percent": start + duration,
            }
        )
        earliest = start + duration + 1
    for event in events:
        event["load_percent"] = generator.randint(min_load, max_load)
    return {
        "id": f"pattern-{uuid4().hex[:16]}",
        "name": name,
        "created": time.time(),
        "seed": seed,
        "nodes": nodes,
        "events": events,
        "generation": {
            "min_events": minimum,
            "max_events": maximum,
            "start_min_percent": first,
            "start_max_percent": last,
            "min_duration_percent": min_duration,
            "max_duration_percent": max_duration,
            "min_load_percent": min_load,
            "max_load_percent": max_load,
        },
    }


def read_imported_pattern(data):
    pattern_id = data.get("id")
    if not isinstance(pattern_id, str) or not PATTERN_ID.fullmatch(pattern_id):
        raise ValueError("Invalid test pattern ID")
    created = data.get("created")
    if type(created) not in (int, float) or not 0 <= created <= 2**53 - 1:
        raise ValueError("Invalid test pattern creation time")
    nodes = data.get("nodes")
    if (
        not isinstance(nodes, list)
        or not nodes
        or any(
            not isinstance(node, str) or not NODE_NAME.fullmatch(node) for node in nodes
        )
        or len(nodes) != len(set(nodes))
    ):
        raise ValueError("Test pattern must list distinct node names")
    events = data.get("events")
    if not isinstance(events, list) or not 1 <= len(events) <= 16:
        raise ValueError("Test pattern must have 1 to 16 events")

    pattern = {
        "id": pattern_id,
        "name": pattern_name(data),
        "created": created,
        "seed": integer(data, "seed", 0, 2**32 - 1),
        "nodes": nodes,
        "events": [],
    }
    if "load_percent" in data:
        pattern["load_percent"] = integer(data, "load_percent", 1, 100)
    identifiers = set()
    end = 0
    for event in events:
        if not isinstance(event, dict):
            raise ValueError("Invalid test pattern event")
        event_id = integer(event, "id", 1, 2**31 - 1)
        node = event.get("node")
        if event_id in identifiers or node not in nodes:
            raise ValueError(
                "Each event must have a unique ID and a node from the pattern"
            )
        identifiers.add(event_id)
        start = integer(event, "start_percent", 0, 99)
        if start < end:
            raise ValueError("Test pattern events must be ordered with no overlap")
        end = integer(event, "end_percent", start + 1, 100)
        item = {
            "id": event_id,
            "node": node,
            "start_percent": start,
            "end_percent": end,
        }
        if "load_percent" in event or "load_percent" not in pattern:
            item["load_percent"] = integer(event, "load_percent", 1, 100)
        pattern["events"].append(item)
    if "generation" in data:
        generation = data["generation"]
        if not isinstance(generation, dict):
            raise ValueError("Invalid test pattern generation settings")
        limits = {}
        for minimum, maximum, lower, upper in (
            ("min_events", "max_events", 1, 16),
            ("start_min_percent", "start_max_percent", 0, 99),
            ("min_duration_percent", "max_duration_percent", 1, 100),
            ("min_load_percent", "max_load_percent", 1, 100),
        ):
            limits[minimum] = integer(generation, minimum, lower, upper)
            limits[maximum] = integer(generation, maximum, limits[minimum], upper)
        if not limits["min_events"] <= len(events) <= limits["max_events"] or any(
            not (
                limits["start_min_percent"]
                <= event["start_percent"]
                <= limits["start_max_percent"]
                and limits["min_duration_percent"]
                <= event["end_percent"] - event["start_percent"]
                <= limits["max_duration_percent"]
                and limits["min_load_percent"]
                <= event.get("load_percent", pattern.get("load_percent"))
                <= limits["max_load_percent"]
            )
            for event in pattern["events"]
        ):
            raise ValueError("Events are outside the declared generation ranges")
        pattern["generation"] = limits
    return pattern


def observed_events(directory):
    events = {}
    for path in directory.glob("rank-*.jsonl"):
        with path.open() as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                event_id = row.get("test_pattern_event")
                if event_id is None:
                    continue
                step = row["global_step"]
                if event_id not in events:
                    events[event_id] = {
                        "id": event_id,
                        "start_step": step,
                        "end_step": step + 1,
                        "steps": 0,
                    }
                observation = events[event_id]
                observation["start_step"] = min(observation["start_step"], step)
                observation["end_step"] = max(observation["end_step"], step + 1)
                observation["steps"] += 1
    return sorted(events.values(), key=lambda event: event["id"])
