"""Classic Outlook-style mail rules: matcher, planner, store, import/export.

Covers prompt scenarios 2, 3, 5, 7, 8, 11 (planner part) and 15, plus
persistence across restart. UI and live-transport scenarios stay manual.
"""
import os
import tempfile
import unittest

os.environ["POSTROOM_PROFILE"] = tempfile.mkdtemp()
os.environ["POSTROOM_NO_KEYRING"] = "1"

from postroom import rule_engine, rules  # noqa: E402
from postroom.config import Account  # noqa: E402
from postroom.models import Message  # noqa: E402
from postroom.rules_store import RulesConfigStore  # noqa: E402

ACC = Account(id="acc1", name="Test", email="me@example.com",
              aliases=["alias@example.com"])


def msg(**kw):
    base = dict(account_id="acc1", folder="INBOX", uid=1, subject="Invoice 42",
                from_name="Alice", from_addr="alice@example.com",
                to="me@example.com", cc="", date_ts=1700000000.0,
                flags=set(), size=1200)
    base.update(kw)
    return Message(**base)


def cond(field, operator="is", values=(), **kw):
    return rules.Condition(field=field, operator=operator, values=list(values), **kw)


def rule(name, conditions, actions, exceptions=(), priority=1, stop=False, **kw):
    return rules.Rule(
        name=name, account_id="acc1", priority=priority,
        conditions=rules.RuleGroup(op="all", items=list(conditions)),
        exceptions=rules.RuleGroup(op="any", items=list(exceptions)),
        actions=list(actions), stop_processing=stop, **kw)


def plan(message, rule_list, **kw):
    return rule_engine.plan_message_rules(
        account=ACC, message=message, rules=rule_list, **kw)


class MatchingTests(unittest.TestCase):
    def test_scenario2_from_and_subject_except_urgent(self):
        r = rule("file receipts",
                 [cond("from_people", "is", ["alice@example.com", "bob@example.com"]),
                  cond("subject", "contains", ["invoice", "receipt"])],
                 [rules.RuleAction("move_to_folder", {"folder": "Receipts"})],
                 exceptions=[cond("subject", "contains", ["urgent"]),
                             cond("flag_state", "is", ["flagged"])])
        self.assertEqual(len(plan(msg(), [r]).planned_actions), 1)
        # urgent exception vetoes, even though conditions match
        p = plan(msg(subject="Urgent invoice"), [r])
        self.assertEqual(p.planned_actions, [])
        self.assertEqual(p.evaluations[0].status, "excluded")
        # flagged exception vetoes
        p = plan(msg(from_addr="bob@example.com", subject="receipt",
                     flags={"\\Flagged"}), [r])
        self.assertEqual(p.planned_actions, [])
        # wrong sender never matches
        p = plan(msg(from_addr="mallory@evil.test"), [r])
        self.assertEqual(p.planned_actions, [])

    def test_scenario3_stop_only_rule_protects_vip(self):
        stop = rule("protect vip", [cond("from_people", "is", ["boss@example.com"])],
                    [], priority=1, stop=True)
        move = rule("file all", [],
                    [rules.RuleAction("move_to_folder", {"folder": "Filed"})], priority=2)
        p = plan(msg(from_addr="boss@example.com"), [stop, move])
        self.assertEqual(p.planned_actions, [])
        self.assertEqual(p.stopped_by_rule, "protect vip")
        # moving the stop rule below the filing rule changes the result
        stop2, move2 = stop.clone(), move.clone()
        stop2.priority, move2.priority = 2, 1
        p = plan(msg(from_addr="boss@example.com"), [stop2, move2])
        self.assertEqual(len(p.planned_actions), 1)

    def test_scenario5_lookalike_domain_no_false_match(self):
        r = rule("domain", [cond("sender_domain", "is", ["example.org"])],
                 [rules.RuleAction("mark_read")])
        self.assertEqual(plan(msg(from_addr="a@example.org.evil.test"), [r]).planned_actions, [])
        self.assertEqual(len(plan(msg(from_addr="a@example.org"), [r]).planned_actions), 1)
        sub = rule("domain sub", [cond("sender_domain", "is", ["example.org"],
                                       include_subdomains=True)],
                   [rules.RuleAction("mark_read")])
        self.assertEqual(len(plan(msg(from_addr="a@mail.example.org"), [sub]).planned_actions), 1)

    def test_scenario7_unknown_body_exception_blocks_action(self):
        r = rule("needs body", [cond("from_people", "is", ["alice@example.com"])],
                 [rules.RuleAction("delete_forever")],
                 exceptions=[cond("body", "contains", ["keepme"])])
        p = plan(msg(), [r])  # no body loaded, no fetch fn
        self.assertEqual(p.planned_actions, [])
        self.assertTrue(p.pending_deferral or p.unavailable_data)
        raw = (b"From: alice@example.com\r\nSubject: Invoice 42\r\n\r\nplain text\r\n")
        p = plan(msg(), [r], raw_message=raw)
        self.assertEqual(len(p.planned_actions), 1)

    def test_scenario11_first_move_wins_second_move_skipped(self):
        r1 = rule("first", [], [rules.RuleAction("move_to_folder", {"folder": "A"})], priority=1)
        r2 = rule("second", [], [rules.RuleAction("move_to_folder", {"folder": "B"})], priority=2)
        p = plan(msg(), [r1, r2])
        moves = [a.action.params.get("folder") for a in p.planned_actions
                 if a.action.kind == "move_to_folder"]
        self.assertEqual(moves, ["A"])
        self.assertTrue(p.skipped_conflicts)

    def test_category_from_rule1_visible_to_rule2(self):
        r1 = rule("tag", [], [rules.RuleAction("assign_categories", {"categories": ["Bills"]})],
                  priority=1)
        r2 = rule("file bills", [cond("categories", "contains", ["Bills"])],
                  [rules.RuleAction("move_to_folder", {"folder": "Bills"})], priority=2)
        p = plan(msg(), [r1, r2])
        self.assertEqual(len(p.planned_actions), 2)


class ValidationTests(unittest.TestCase):
    def test_scenario8_errors(self):
        bad = rule("", [], [])
        msgs = " ".join(e.message for e in rules.validate_rule(bad))
        self.assertIn("name", msgs.lower())
        self.assertIn("action", msgs.lower())
        bad_addr = rule("x", [cond("from_people", "is", ["not-an-address"])],
                        [rules.RuleAction("mark_read")])
        self.assertTrue(rules.validate_rule(bad_addr))
        no_folder = rule("x", [], [rules.RuleAction("move_to_folder", {"folder": ""})])
        self.assertTrue(rules.validate_rule(no_folder))
        conflict = rule("x", [], [rules.RuleAction("move_to_folder", {"folder": "A"}),
                                  rules.RuleAction("delete_forever")])
        self.assertTrue(rules.validate_rule(conflict))

    def test_unconditional_rule_valid_but_described(self):
        r = rule("all mail", [], [rules.RuleAction("mark_read")])
        self.assertEqual(rules.validate_rule(r), [])
        self.assertIn("every", rules.describe_rule(r).lower())


class StoreAndPortabilityTests(unittest.TestCase):
    def test_persistence_roundtrip_and_priority(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "rules.json")
            from pathlib import Path
            store = RulesConfigStore(Path(path))
            r1 = rule("one", [], [rules.RuleAction("mark_read")], priority=1)
            r2 = rule("two", [], [rules.RuleAction("mark_unread")], priority=2, enabled=False)
            store.upsert_rule(r1)
            store.upsert_rule(r2)
            store.save()
            again = RulesConfigStore(Path(path))
            got = again.rules_for("acc1", "incoming")
            self.assertEqual([r.name for r in got], ["one", "two"])
            self.assertFalse(got[1].enabled)

    def test_scenario15_export_import_roundtrip(self):
        nested = rules.Rule(
            name="nested", account_id="acc1", priority=3, enabled=False,
            conditions=rules.RuleGroup(op="any", items=[
                cond("subject", "contains", ["invoice"]),
                rules.RuleGroup(op="not", items=[cond("subject", "contains", ["spam"])]),
            ]),
            actions=[rules.RuleAction("move_to_folder", {"folder": "Bills"})])
        bundle = rule_engine.export_rules_json([nested], [], [])
        preview = rule_engine.preview_import_data(
            bundle.json_text.encode("utf-8"), target_account=ACC,
            target_folders=[], existing_rules=[], existing_templates=[],
            existing_groups=[])
        imported = preview.rules[0]
        self.assertEqual(imported.name, "nested")
        self.assertFalse(imported.enabled)
        self.assertEqual(imported.priority, 3)
        self.assertEqual(imported.conditions.op, "any")

    def test_import_rejects_garbage(self):
        with self.assertRaises(ValueError):
            rule_engine.preview_import_data(
                b"{\"nonsense\": true}", target_account=ACC, target_folders=[],
                existing_rules=[], existing_templates=[], existing_groups=[])

    def test_legacy_script_action_never_runnable(self):
        a = rules.RuleAction.from_dict({"kind": "run_script", "params": {"path": "/tmp/x"}})
        self.assertEqual(a.kind, "legacy_unsupported")
        self.assertTrue(a.disabled_legacy_reason)


if __name__ == "__main__":
    unittest.main()
