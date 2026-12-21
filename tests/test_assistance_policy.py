"""策略由应用配置，任何模型输出都不能放宽范围或延长等待。"""

from unittest import TestCase

from core import CommunicationMode, CommunicationPolicy
from core.domain.assistance import AssistanceRequest, would_cycle


class PolicyTests(TestCase):
    def test_closed_by_default_and_immutable_routes(self):
        routes = {"cost": ["stock"]}
        self.assertFalse(CommunicationPolicy(routes=routes).permits("cost", "stock"))
        policy = CommunicationPolicy(mode=CommunicationMode.CONTROLLED, routes=routes)
        routes["cost"].append("unregistered")
        self.assertEqual(policy.targets_for("cost"), frozenset({"stock"}))
        self.assertFalse(policy.permits("stock", "cost"))
        with self.assertRaises(ValueError):
            policy.validate_roles(["cost"])
        policy.validate_roles(["cost", "stock"])

    def test_reject_invalid_roles_unbounded_wait_or_recursion(self):
        for options in (
            {"routes": {"a": ["a"]}}, {"routes": {"a": ["leader"]}}, {"routes": {"a": "b"}},
            {"max_depth": 2}, {"max_requests": True}, {"max_iterations": 0},
            {"timeout_seconds": float("inf")}, {"timeout_seconds": -2},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                CommunicationPolicy(mode="controlled", **options)

    def test_transitive_waits_and_fingerprints(self):
        edges = [("a", "b"), ("b", "c")]
        self.assertTrue(would_cycle("c", "a", edges))
        self.assertFalse(would_cycle("a", "c", edges))
        first = "res_" + "1" * 32
        second = "res_" + "2" * 32
        query = AssistanceRequest(agent="b", objective="check inventory", attachments=[first, second])
        duplicate = AssistanceRequest(agent="b", objective="check   inventory", attachments=[second, first])
        self.assertEqual(query.fingerprint(), duplicate.fingerprint())
        self.assertNotEqual(query.fingerprint(), query.model_copy(update={"attachments": [first]}).fingerprint())
        with self.assertRaises(ValueError):
            AssistanceRequest(agent="b", objective="read", attachments=[first, first])
