"""Score fixed, real multi-turn conversations, independent of live app execution."""

import json
import os
from pathlib import Path

import pytest

if "EVAL_RUN_DIR" not in os.environ:
    pytest.skip("Use tests/evals/run.py to run paid, isolated EDD evaluations.", allow_module_level=True)

from deepeval import assert_test
from deepeval.dataset import EvaluationDataset
from deepeval.test_case import ConversationalTestCase, Turn
from metrics import CHECKS, metrics

RUN = Path(os.environ["EVAL_RUN_DIR"])
dataset = EvaluationDataset()
dataset.add_goldens_from_json_file(file_path=str(RUN / "dataset.json"))


@pytest.mark.parametrize("golden", dataset.goldens, ids=lambda g: g.name)
def test_shipyard(golden):
    run = json.loads((RUN / f"{golden.name}.json").read_text(encoding="utf-8"))
    assert run["turns"], f"Capture failed before any turn: {run.get('error')}"
    checks = {name: list(check(golden, run)) for name, check in CHECKS.items()}
    expected = golden.expected_outcome
    if golden.additional_metadata.get("expect_runtime_identity"):
        expected += f" 本次实际配置的模型 ID 为 {run['model']}。"
    conversation = ConversationalTestCase(
        name=golden.name, scenario=golden.scenario, expected_outcome=expected,
        turns=[Turn(**t) for t in run["turns"]], metadata=checks,
    )
    evaluators = metrics()
    try:
        assert_test(test_case=conversation, metrics=evaluators, run_async=False)
    finally:
        scores = {m.__name__: {"score": m.score, "threshold": m.threshold, "reason": m.reason}
                  for m in evaluators}
        (RUN / f"{golden.name}.scores.json").write_text(
            json.dumps(scores, ensure_ascii=False, indent=2), encoding="utf-8",
        )
