import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

GARCH_DIR = Path(__file__).parents[1] / "garch_kalman_rebanalcer"
sys.path.insert(0, str(GARCH_DIR))

from model_store import load_trained_models


class TestModelStore(unittest.TestCase):
    def test_loads_empty_artifact_when_pretraining_was_skipped(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "trained_models.json"
            path.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "metadata": {"pretraining_skipped": True},
                        "models": {},
                    }
                ),
                encoding="utf-8",
            )

            self.assertEqual(load_trained_models(path), {})

    def test_rejects_unmarked_empty_model_artifact(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "trained_models.json"
            path.write_text(
                json.dumps({"format_version": 1, "models": {}}),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "no ticker models"):
                load_trained_models(path)


if __name__ == "__main__":
    unittest.main()
