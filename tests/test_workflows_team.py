import unittest

from workflows.team import Handoff, Role, Team


class TeamTests(unittest.TestCase):
    def test_generic_handoffs_and_grants(self):
        def triage(task, tools):
            self.assertEqual(set(tools), {"lookup"})
            self.assertNotIn("approve", tools)
            return Handoff("editor", {"info": tools["lookup"](task["query"])})

        team = Team([
            Role("triage", triage, ("lookup",), ("editor",)),
            Role("editor", lambda data, _: Handoff(None, {"answer": data["info"].upper()})),
        ], "triage")
        self.assertEqual(
            team.run({"query": "blue"}, {"lookup": str, "approve": self.fail}),
            (["triage", "editor"], {"answer": "BLUE"}),
        )

    def test_illegal_route_and_cycle_limit(self):
        with self.assertRaisesRegex(ValueError, "cannot hand off"):
            Team([Role("start", lambda *_: Handoff("other", {}))], "start").run({}, {})
        role = Role("cycle", lambda data, _: Handoff("cycle", data), destinations=("cycle",))
        with self.assertRaisesRegex(ValueError, "budget"):
            Team([role], "cycle", max_steps=2).run({}, {})
