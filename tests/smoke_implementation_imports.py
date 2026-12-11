import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from calculator.api import AllocationCalculator
from implementations import discover_implementations, load_implementation
from operations.implementation_files import write_source

CALCULATOR = """
class SmokeCalculator(API):
    name = "smoke"
    version = 1
    requirements = ()
    evaluation_policy = {"kind": "every_n_steps", "count": 1, "version": 1}

    def calculate(self, bundle):
        return {"kind": "NO_CHANGE"}
"""


def main():
    with TemporaryDirectory() as directory, patch.dict(
        os.environ, {"NGDS_IMPLEMENTATIONS_DIR": directory}
    ):
        root = Path(directory)
        source = (
            "# ngds.calculator.api stays in the comment\r\n"
            "from ngds.calculator.api import AllocationCalculator as API\r\n"
            "import ngds.batch_limits as limits\r\n"
            "from ngds.monitoring.contracts import MetricRequirement\r\n" + CALCULATOR
        )
        result = write_source("legacy-smoke.py", source)
        assert result["path"] == "legacy_smoke.py"
        assert result["imports"] == {
            "ngds.calculator.api": "calculator.api",
            "ngds.batch_limits": "calculator.batch",
            "ngds.monitoring.contracts": "calculator.metrics",
        }
        assert (
            (root / result["path"])
            .read_text()
            .startswith(
                "# ngds.calculator.api stays in the comment\nfrom calculator.api import"
            )
        )
        spec = "legacy_smoke:SmokeCalculator"
        assert discover_implementations()["calculator"] == [spec]
        assert load_implementation(spec, AllocationCalculator).calculate({}) == {
            "kind": "NO_CHANGE"
        }

        cases = (
            ("from .v5 import V5", "Line 1: relative import '.v5' needs a package"),
            (
                "import missing_project_module",
                "module 'missing_project_module' is not installed",
            ),
            (
                "from ngds.calculator.api import Missing",
                "'Missing' is not exported by 'calculator.api'",
            ),
            (
                "from calculator import Missing",
                "'Missing' is not exported by 'calculator'",
            ),
            ("import ngds.calculator.api", "use 'import calculator.api as <alias>'"),
            ("class Invalid(", "Python syntax error on line 1"),
            ("# coding: latin-1\nx = 1", "Use a UTF-8 encoding declaration"),
        )
        for text, expected in cases:
            try:
                write_source("rejected-smoke.py", text)
            except ValueError as error:
                assert expected in str(error), str(error)
            else:
                raise AssertionError(f"Unexpected upload success: {text}")
            assert not (root / "rejected_smoke.py").exists()

        write_source(
            "worker-smoke.py",
            "import torch\nfrom worker.tasks.training_task import TrainingTask\n"
            "class SmokeTask(TrainingTask):\n    pass\n",
        )
    print("Legacy SDK rewrites, retained Task imports, and rejected uploads verified")


if __name__ == "__main__":
    main()
