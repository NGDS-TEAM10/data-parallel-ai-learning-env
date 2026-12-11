import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from operations.server import Runs
from operations.test_patterns import (
    create_pattern,
    observed_events,
    read_imported_pattern,
)
from worker.test_pattern import PatternLoad


def main():
    spec = {
        "name": "Test load",
        "min_events": 2,
        "max_events": 2,
        "start_min_percent": 20,
        "start_max_percent": 60,
        "min_duration_percent": 10,
        "max_duration_percent": 20,
        "min_load_percent": 35,
        "max_load_percent": 80,
        "seed": 12,
    }
    nodes = ["worker-a", "worker-b"]
    expected = create_pattern(spec, nodes)["events"]
    assert expected == create_pattern(spec, nodes)["events"]
    assert expected[0]["end_percent"] < expected[1]["start_percent"]
    lengths = [event["end_percent"] - event["start_percent"] for event in expected]
    assert all(10 <= length <= 20 for length in lengths) and len(set(lengths)) > 1
    packed = create_pattern(
        {
            **spec,
            "min_duration_percent": 15,
            "max_duration_percent": 15,
            "start_min_percent": 68,
            "start_max_percent": 84,
        },
        nodes,
    )
    assert [(e["start_percent"], e["end_percent"]) for e in packed["events"]] == [
        (68, 83),
        (84, 99),
    ]
    target = expected[0]["node"]
    strengths = [event["load_percent"] for event in expected]
    assert (
        all(35 <= strength <= 80 for strength in strengths) and len(set(strengths)) > 1
    )
    pattern = {"events": [expected[0]], "cpu_cores": 1}
    load = PatternLoad(pattern, target, 100)
    process = Mock()
    process.poll.return_value = None
    with patch("worker.test_pattern.subprocess.Popen", return_value=process) as start:
        assert load.for_step(expected[0]["start_percent"] - 1) is None
        assert load.for_step(expected[0]["start_percent"]) == expected[0]["id"]
        assert load.for_step(expected[0]["end_percent"] - 1) == expected[0]["id"]
        assert load.for_step(expected[0]["end_percent"]) is None
        start.assert_called_once()
        assert start.call_args.args[0][-1] == str(expected[0]["load_percent"])
        process.terminate.assert_called_once()

    cluster = Mock()
    cluster.nodes.return_value = [{"name": node} for node in nodes]
    with TemporaryDirectory() as directory:
        runs = Runs(cluster, directory)
        saved = runs.add_pattern(spec)
        assert runs.patterns() == [saved] and saved["events"] == expected

        assert runs.import_pattern(saved) == saved
        assert len(runs.patterns()) == 1
        legacy = {
            **{key: value for key, value in saved.items() if key != "generation"},
            "load_percent": 80,
            "events": [
                {key: value for key, value in event.items() if key != "load_percent"}
                for event in saved["events"]
            ],
        }
        assert read_imported_pattern(legacy) == legacy
        existing = runs.import_pattern(legacy)
        assert existing["id"] != saved["id"] and existing["events"] == legacy["events"]
        assert runs.import_pattern(legacy) == existing
        assert (
            runs.patterns()
            and json.loads(runs.pattern_path(saved["id"]).read_text()) == saved
        )
        invalid = {
            **legacy,
            "events": [
                legacy["events"][0],
                {
                    **legacy["events"][1],
                    "start_percent": legacy["events"][0]["start_percent"],
                },
            ],
        }
        try:
            runs.import_pattern(invalid)
        except ValueError:
            pass
        else:
            raise AssertionError("Overlapping events must be rejected")
        runs.pattern_path(existing["id"]).unlink()
        request = {
            "nodes": [target],
            "device": "cpu",
            "epochs": 1,
            "global_batch_size": 32,
            "task": "worker.tasks.synthetic:SyntheticTask",
            "calculator": "calculator.baselines.fixed_batch:FixedBatchCalculator",
            "test_pattern_id": saved["id"],
            "checkpoint_enabled": False,
        }
        with patch("operations.server.validate_implementation"):
            run = runs.start(request)
            assert run["test_pattern"] == saved
            run["status"] = "stopped"
            runs.pattern_path(saved["id"]).unlink()
            assert not runs.patterns()
            assert runs.start(run["settings"], before=run)["test_pattern"] == saved

        journal = Path(directory) / "rank-0.jsonl"
        journal.write_text(
            "\n".join(
                json.dumps({"global_step": step, "test_pattern_event": 1})
                for step in (11, 12)
            )
            + "\n"
        )
        assert observed_events(Path(directory)) == [
            {"id": 1, "start_step": 11, "end_step": 13, "steps": 2}
        ]
    print("Test pattern: deterministic schedule, process bounds, snapshot and retry")


if __name__ == "__main__":
    main()
