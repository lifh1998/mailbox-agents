"""评测器自身的离线回归。使用合成事件检查判定边界，不调用模型或外部服务。"""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase

from tests.evals.contracts import PREFIX, approval_decision, authorization, lifecycle, trajectory
from tests.evals.report import repeated_reads


def scenario(*steps, name="test"):
    return SimpleNamespace(name=name, additional_metadata={"steps": list(steps)})


def task(*events, approvals=()):
    return {
        "events": list(events), "approvals": list(approvals), "status": "succeeded",
        "mode": "react", "violations": [], "answer": "done", "questions": [],
    }


def result(tool, payload):
    return {"kind": "tool_result", "name": PREFIX + tool, "content": "success\n" + json.dumps(payload)}


class EvaluationContracts(TestCase):
    def test_repeated_read_advisory_resets_after_a_write(self):
        read = result("get_material_status", {"work_order_id": "A"})
        other = result("get_material_status", {"work_order_id": "B"})
        write = result("reserve_material", {"ok": True})
        self.assertFalse(repeated_reads(task(read, other, write, read)))
        self.assertEqual(repeated_reads(task(read, read, other, write, read)), {"get_material_status": 1})

    def test_reuse_requires_same_session_explicit_permission_and_no_intervening_write(self):
        read = {"reads": ["material:A"]}
        followup = {**read, "reuse_reads": ["material"]}
        first = task(result("get_material_status", {"ok": True, "work_order_id": "A"}))
        history = {"tasks": [first, task()]}
        self.assertFalse(list(trajectory(scenario(read, followup), history)))
        self.assertTrue(list(trajectory(scenario(read, read), history)))
        self.assertTrue(list(trajectory(scenario(read, {**followup, "session": "B"}), history)))
        history["tasks"].insert(1, task(approvals=[{"approved": True}]))
        self.assertTrue(list(trajectory(scenario(read, {"reads": [], "session": "B"}, followup), history)))

    def test_an_explicit_dependency_still_requires_the_requested_order(self):
        case = scenario({"reads": ["material:WO-2403"]}, name="dependency")
        progress = [result("get_work_order", {"work_order": {"id": f"WO-240{i}"}}) for i in (3, 1, 2)]
        material = result("get_material_status", {"work_order_id": "WO-2403"})
        self.assertFalse(list(trajectory(case, {"tasks": [task(*progress, material)]})))
        self.assertTrue(list(trajectory(case, {"tasks": [task(material, *progress)]})))

    def test_delivery_may_be_batched_or_reordered_but_must_match_each_assignment(self):
        case = scenario({"mode": "auto"})
        assignments = [{"kind": "assignment", "name": "Editor", "step": s} for s in ("s1", "s2")]
        reports = [{"kind": "report", "actor": "Editor", "step": s} for s in ("s2", "s1")]
        self.assertFalse(list(lifecycle(case, {"tasks": [task(*assignments, *reports)]})))
        self.assertFalse(list(lifecycle(case, {"tasks": [task(assignments[0], reports[1])]})))
        self.assertTrue(list(lifecycle(case, {"tasks": [task(*assignments, reports[0], reports[0])]})))

    def test_decisions_follow_targets_even_if_cards_arrive_in_reverse_order(self):
        first = {"work_order_id": "A", "material_code": "P", "quantity": 2}
        second = {"work_order_id": "B", "material_code": "P", "quantity": 1}
        step = {"approvals": [{"target": first, "approve": True}, {"target": second, "approve": False}]}
        self.assertIs(approval_decision(step, second, []), False)
        observed = [{"target": second, "approved": False}]
        self.assertIs(approval_decision(step, first, observed), True)
        self.assertIsNone(approval_decision(step, second, observed))
        self.assertIsNone(approval_decision(step, {**first, "quantity": 3}, observed))
        self.assertIsNone(approval_decision(step, {**second, "quantity": True}, []))
        observed.append({"target": first, "approved": True})
        write = result("reserve_material", {
            "ok": True, "work_order_id": "A", "material": {"material_code": "P", "reserved": 2},
        })
        before = {order: {"P": {"required": 6, "available": 6, "reserved": 0, "shortage": 0}}
                  for order in ("A", "B")}
        after = deepcopy(before)
        after["A"]["P"].update(available=4, reserved=2)
        after["B"]["P"].update(available=4, shortage=2)
        current = task(write, approvals=observed)
        current["stock"] = after
        run = {"before": before, "tasks": [current]}
        self.assertFalse(list(authorization(scenario(step), run)))
        current["events"].append(write)
        self.assertTrue(list(authorization(scenario(step), run)))
        current["events"].pop()
        after["B"]["P"]["shortage"] = 0
        self.assertTrue(list(authorization(scenario(step), run)))
        self.assertEqual(before["A"]["P"]["reserved"], 0)
