import json
import random
import re
import time
from uuid import uuid4


PATTERN_ID = re.compile(r"pattern-[a-f0-9]{16}")


def create_pattern(data, nodes):
    def integer(key, lower, upper):
        value = data.get(key)
        if type(value) is not int or not lower <= value <= upper:
            raise ValueError(f"{key} must be between {lower} and {upper}")
        return value

    name = data.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
        raise ValueError("Pattern name must contain 1 to 100 characters")
    if not nodes:
        raise ValueError("No computing nodes are available")
    minimum = integer("min_events", 1, 16)
    maximum = integer("max_events", minimum, 16)
    min_duration = integer("min_duration_percent", 1, 100)
    max_duration = integer("max_duration_percent", min_duration, 100)
    first = integer("start_min_percent", 0, 100 - min_duration)
    last = integer("start_max_percent", first, 99)
    min_load = integer("min_load_percent", 1, 100)
    max_load = integer("max_load_percent", min_load, 100)
    seed = (
        random.SystemRandom().getrandbits(32)
        if "seed" not in data
        else integer("seed", 0, 2**32 - 1)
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
        "name": name.strip(),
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
