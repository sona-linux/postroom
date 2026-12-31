"""Execution-level tests for the rule engine, the incoming-rule session pass,
and the Outbox store: the parts that act on mail, which the planner tests in
test_rules.py cannot reach.

Covers the fixes from Chase's review of PR #17:
- a move whose server gives no COPYUID must never let later actions use the
  stale UID in the new folder (they would hit a different message);
- one failed action abandons only its own rule, not every rule;
- automatic-reply eligibility checks look at Reply-To, where replies go;
- a baseline that exists (even 0) with an empty cache is not a first sync;
- mail moved back into a folder under a new UID is not processed twice;
- a failed scheduled send is rescheduled with a counted attempt, not dropped;
- the never-connected server_reply action and Rule.mailbox are gone, with
  stored rules loading safely.

    python3 -m unittest tests.test_rule_execution
"""
import os
import re
import tempfile
import time
import unittest
from email.message import EmailMessage
from pathlib import Path

os.environ["POSTROOM_PROFILE"] = tempfile.mkdtemp(prefix="postroom-exec-")
os.environ["POSTROOM_NO_KEYRING"] = "1"

from postroom import rule_engine, rules  # noqa: E402
from postroom.config import Account, Settings  # noqa: E402
from postroom.imap import ImapError, MessageGone  # noqa: E402
from postroom.models import Message  # noqa: E402
from postroom.rules_store import RulesConfigStore, RulesStateStore  # noqa: E402
from postroom.session import AccountSession, SyncResult  # noqa: E402
from postroom.store import Store  # noqa: E402
from tests.fake_imap import FakeClient, Mailbox, _raw  # noqa: E402

ACC = Account(id="acc1", name="Test", email="me@example.com",
              aliases=["alias@example.com"])

RAW = (b"From: Alice <alice@example.com>\r\nTo: me@example.com\r\n"
       b"Subject: Invoice 42\r\nMessage-ID: <m1@example.com>\r\n\r\nBody text.\r\n")
OTHER = (b"From: Carol <carol@example.com>\r\nTo: me@example.com\r\n"
         b"Subject: Someone else's mail\r\nMessage-ID: <other@example.com>\r\n\r\nNot yours.\r\n")


def msg(**kw):
    base = dict(account_id="acc1", folder="INBOX", uid=1, subject="Invoice 42",
                from_name="Alice", from_addr="alice@example.com",
                to="me@example.com", cc="", date_ts=1700000000.0,
                flags=set(), size=len(RAW), message_id="<m1@example.com>")
    base.update(kw)
    return Message(**base)


def rule(name, actions, priority=1):
    return rules.Rule(name=name, account_id="acc1", priority=priority,
                      actions=list(actions))


class StubCache:
    def __init__(self):
        self.bodies = {}

    def body(self, acct, folder, uid):
        return self.bodies.get((folder, uid))

    def save_body(self, acct, folder, uid, raw):
        self.bodies[(folder, uid)] = raw

    def delete(self, acct, folder, uids):
        pass

    def update_flags(self, acct, folder, mapping):
        pass


class StubImap:
    """In-memory server. INBOX uid 1 is the test message; Receipts already
    holds a DIFFERENT message at uid 1, which is exactly the trap a stale
    UID would fall into."""

    def __init__(self):
        self.folders = {"INBOX": {1: RAW}, "Receipts": {1: OTHER, 7: OTHER}, "Filed": {}}
        self.last_copyuid = {}
        self.copyuid_on_move = True
        self.search_finds = True
        self.fail_moves = False
        self.flag_calls = []
        self.move_calls = []

    def _new_uid(self, dest):
        return max(self.folders[dest], default=0) + 1

    def move(self, folder, uids, dest):
        if self.fail_moves:
            raise ImapError("move refused by server")
        self.move_calls.append((folder, list(uids), dest))
        mapping = {}
        for u in uids:
            raw = self.folders[folder].pop(u)
            new_uid = self._new_uid(dest)
            self.folders[dest][new_uid] = raw
            mapping[u] = new_uid
        self.last_copyuid = mapping if self.copyuid_on_move else {}

    def copy(self, folder, uids, dest):
        mapping = {}
        for u in uids:
            new_uid = self._new_uid(dest)
            self.folders[dest][new_uid] = self.folders[folder][u]
            mapping[u] = new_uid
        self.last_copyuid = mapping
        return mapping

    def set_flags(self, folder, uids, flags, add):
        for u in uids:
            self.flag_calls.append((folder, u, flags, add))

    def fetch_body(self, folder, uid):
        try:
            return self.folders[folder][uid]
        except KeyError:
            raise MessageGone("gone")

    def search_uids(self, folder, criteria=b"ALL"):
        if not self.search_finds:
            return []
        m = re.search(rb'HEADER Message-ID "([^"]+)"', criteria)
        if not m:
            return sorted(self.folders[folder])
        mid = m.group(1)
        return [u for u, raw in self.folders[folder].items() if mid in raw]


class EngineBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.cfg = RulesConfigStore(root / "rules.json")
        self.state = RulesStateStore(root / "state.db")
        self.addCleanup(self.state.close)
        self.imap = StubImap()
        self.cache = StubCache()
        self.sent = []

    def execute(self, rule_list, message=None):
        plan = rule_engine.plan_message_rules(
            account=ACC, message=message or msg(), rules=rule_list)
        return rule_engine.execute_incoming_plan(
            account=ACC, settings=Settings(), plan=plan, rules_cfg=self.cfg,
            rules_state=self.state, imap_client=self.imap, cache_store=self.cache,
            uidvalidity=1,
            send_fn=lambda acct, m, recips: self.sent.append((acct, m, recips))
            or rule_engine.sending.SendResult(list(recips), []),
        )


class StaleUidAfterMoveTests(EngineBase):
    RULES = [
        rule("move it", [rules.RuleAction("move_to_folder", {"folder": "Receipts"})], priority=1),
        rule("then read and forward", [
            rules.RuleAction("mark_read", {}),
            rules.RuleAction("forward_to", {"recipients": ["boss@example.com"]}),
        ], priority=2),
    ]

    def test_no_copyuid_and_not_found_skips_server_actions(self):
        self.imap.copyuid_on_move = False
        self.imap.search_finds = False
        out = self.execute(self.RULES)
        self.assertEqual(out.final_folder, "Receipts")
        self.assertEqual(out.final_uid, 0)
        # The stale UID 1 in Receipts is a different message: nothing may be
        # flagged there, and the forward must not fetch or send anything.
        self.assertEqual(self.imap.flag_calls, [])
        self.assertEqual(self.sent, [])
        self.assertGreaterEqual(out.actions_skipped, 1)

    def test_no_copyuid_but_search_finds_the_message(self):
        self.imap.copyuid_on_move = False
        self.imap.search_finds = True
        out = self.execute(self.RULES)
        self.assertEqual(out.final_uid, 8)  # Receipts held 1 and 7; the move landed at 8
        self.assertIn(("Receipts", 8, "\\Seen", True), self.imap.flag_calls)
        self.assertEqual(len(self.sent), 1)

    def test_copyuid_still_used_when_offered(self):
        self.imap.copyuid_on_move = True
        self.imap.search_finds = False
        out = self.execute(self.RULES)
        self.assertEqual(out.final_uid, 8)
        self.assertIn(("Receipts", 8, "\\Seen", True), self.imap.flag_calls)
        self.assertEqual(len(self.sent), 1)


class FailedActionIsolationTests(EngineBase):
    def test_failure_stops_only_its_own_rule(self):
        self.imap.fail_moves = True
        rule_list = [
            rule("broken", [
                rules.RuleAction("move_to_folder", {"folder": "Receipts"}),
                rules.RuleAction("mark_read", {}),
            ], priority=1),
            rule("healthy", [rules.RuleAction("flag_for_followup", {})], priority=2),
        ]
        out = self.execute(rule_list)
        self.assertEqual(out.actions_failed, 1)
        self.assertTrue(out.errors)
        # The healthy rule's flag still reached the server...
        self.assertIn(("INBOX", 1, "\\Flagged", True), self.imap.flag_calls)
        # ...while the broken rule's own later action was skipped.
        self.assertNotIn(("INBOX", 1, "\\Seen", True), self.imap.flag_calls)
        self.assertGreaterEqual(out.actions_skipped, 1)


def _headers(**extra):
    m = EmailMessage()
    m["From"] = "Alice <alice@example.com>"
    m["To"] = "me@example.com"
    m["Subject"] = "Hello"
    m["Message-ID"] = "<x@example.com>"
    for k, v in extra.items():
        m[k.replace("_", "-")] = v
    m.set_content("hi")
    return m.as_bytes()


class ReplyToEligibilityTests(unittest.TestCase):
    def check(self, raw, message=None):
        return rule_engine.check_auto_response_eligibility(
            ACC, message or msg(), raw, is_auto_reply=True)

    def test_reply_to_own_address_is_suppressed(self):
        ok, why = self.check(_headers(Reply_To="me@example.com"))
        self.assertFalse(ok)
        self.assertIn("Reply-To", why)

    def test_reply_to_automated_sender_is_suppressed(self):
        ok, why = self.check(_headers(Reply_To="no-reply@example.com"))
        self.assertFalse(ok)
        self.assertIn("Reply-To", why)

    def test_ordinary_reply_to_is_allowed(self):
        ok, why = self.check(_headers(Reply_To="friend@example.com"))
        self.assertTrue(ok, why)

    def test_from_own_address_still_suppressed(self):
        ok, _ = self.check(_headers(), msg(from_addr="alias@example.com"))
        self.assertFalse(ok)


class SessionRulesTests(unittest.TestCase):
    def setUp(self):
        FakeClient.mailbox = Mailbox()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.store = Store(root / "cache.db")
        self.addCleanup(self.store.db.close)
        self.state = RulesStateStore(root / "state.db")
        self.addCleanup(self.state.close)
        self.cfg = RulesConfigStore(root / "rules.json")
        self.acct = Account(name="Personal", email="me@gmail.com")
        self.cfg.rules = [rules.Rule(
            name="file it", account_id=self.acct.id,
            actions=[rules.RuleAction("move_to_folder", {"folder": "Work/Projects"})])]
        self.session = AccountSession(self.acct, self.store, None,
                                      self.cfg, self.state, Settings())
        self.addCleanup(self.session.pool.shutdown, wait=True)
        self.client = FakeClient(self.acct, "secret")
        self.session.folders = self.client.list_folders()

    def _add_and_fetch(self, raw):
        uid = FakeClient.mailbox.add("INBOX", raw, set(), "tx")
        return uid, self.client.fetch_headers("INBOX", f"{uid}:{uid}", by_uid=True)

    def _run(self, prev_cached, msgs):
        res = SyncResult(new=list(msgs), changed=False)
        self.session._process_incoming_rules(self.client, "INBOX", 1, prev_cached, msgs, res)
        return res

    def test_empty_cache_with_existing_baseline_still_runs_rules(self):
        # The folder was empty at some point, so a baseline of 0 was recorded.
        # The cache is empty too, but this is NOT a first sync: mail arriving
        # now is new and the rules must run on it.
        self.state.set_baseline(self.acct.id, "INBOX", 1, 0)
        raw = _raw(777, "Ann Lee <ann@example.com>", "File me", "body", time.time(), "tx")
        uid, msgs = self._add_and_fetch(raw)
        self._run([], msgs)
        self.assertNotIn(uid, FakeClient.mailbox.folders["INBOX"])
        self.assertTrue(self.state.is_processed(self.acct.id, "INBOX", 1, uid))

    def test_first_sync_with_no_baseline_runs_nothing(self):
        raw = _raw(778, "Ann Lee <ann@example.com>", "Old mail", "body", time.time(), "tx")
        uid, msgs = self._add_and_fetch(raw)
        self._run([], msgs)
        self.assertIn(uid, FakeClient.mailbox.folders["INBOX"])
        self.assertEqual(self.state.baseline(self.acct.id, "INBOX", 1), uid)

    def test_first_sync_mail_moved_back_in_is_not_processed(self):
        # The maintainer's reproduction: mail that was there at the first
        # sync is passed over, but remembered. Moved out and back in under
        # a new UID it must not be treated as new.
        raw = _raw(780, "Ann Lee <ann@example.com>", "Old mail", "body", time.time(), "tx")
        uid1, msgs1 = self._add_and_fetch(raw)
        self._run([], msgs1)
        self.assertIn(uid1, FakeClient.mailbox.folders["INBOX"])
        del FakeClient.mailbox.folders["INBOX"][uid1]
        uid2, msgs2 = self._add_and_fetch(raw)
        self.assertNotEqual(uid1, uid2)
        res2 = self._run([uid1], msgs2)
        self.assertIn(uid2, FakeClient.mailbox.folders["INBOX"])  # not filed
        self.assertIn(uid2, res2.suppressed_uids)

    def test_mail_arriving_while_no_rule_is_on_is_not_processed_later(self):
        self.state.set_baseline(self.acct.id, "INBOX", 1, 0)
        raw = _raw(781, "Ann Lee <ann@example.com>", "While off", "body", time.time(), "tx")
        uid1, msgs1 = self._add_and_fetch(raw)
        rules_now = self.cfg.rules
        self.cfg.rules = []
        try:
            self._run([], msgs1)
        finally:
            self.cfg.rules = rules_now
        self.assertIn(uid1, FakeClient.mailbox.folders["INBOX"])
        del FakeClient.mailbox.folders["INBOX"][uid1]
        uid2, msgs2 = self._add_and_fetch(raw)
        res2 = self._run([uid1], msgs2)
        self.assertIn(uid2, FakeClient.mailbox.folders["INBOX"])  # not filed
        self.assertIn(uid2, res2.suppressed_uids)

    def test_mail_moved_back_in_is_not_processed_twice(self):
        self.state.set_baseline(self.acct.id, "INBOX", 1, 0)
        raw = _raw(779, "Ann Lee <ann@example.com>", "Once only", "body", time.time(), "tx")
        uid1, msgs1 = self._add_and_fetch(raw)
        self._run([], msgs1)
        self.assertNotIn(uid1, FakeClient.mailbox.folders["INBOX"])  # filed by the rule
        # The user moves it back to the Inbox; the server gives it a new UID.
        uid2, msgs2 = self._add_and_fetch(raw)
        self.assertNotEqual(uid1, uid2)
        res2 = self._run([uid1], msgs2)
        self.assertIn(uid2, FakeClient.mailbox.folders["INBOX"])  # not filed again
        self.assertIn(uid2, res2.suppressed_uids)
        self.assertTrue(self.state.is_processed(self.acct.id, "INBOX", 1, uid2))


class OutboxRetryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = RulesStateStore(Path(self.temp.name) / "state.db")
        self.addCleanup(self.state.close)

    def test_retry_reschedules_and_counts(self):
        self.state.schedule_outbox("d1", "acc1", time.time() - 5, {})
        item = self.state.due_outbox()[0]
        self.assertEqual(item["attempts"], 0)
        n = self.state.retry_outbox("d1", time.time() + 600, "network down")
        self.assertEqual(n, 1)
        self.assertEqual(self.state.due_outbox(), [])  # not due again yet
        item = self.state.get_outbox_item("d1")
        self.assertEqual(item["status"], "scheduled")
        self.assertEqual(item["attempts"], 1)
        self.assertEqual(item["last_error"], "network down")
        n = self.state.retry_outbox("d1", time.time() - 5, "still down")
        self.assertEqual(n, 2)
        self.assertEqual(len(self.state.due_outbox()), 1)  # due again after backoff

    def test_handled_fingerprints_are_per_folder(self):
        self.state.mark_handled_fingerprint("acc1", "INBOX", "fp1")
        self.assertTrue(self.state.was_handled_fingerprint("acc1", "INBOX", "fp1"))
        self.assertFalse(self.state.was_handled_fingerprint("acc1", "Work", "fp1"))
        self.assertFalse(self.state.was_handled_fingerprint("acc1", "INBOX", "fp2"))


class RemovedDeadCodeTests(unittest.TestCase):
    def test_server_reply_action_is_gone_and_stored_rules_load_disabled(self):
        self.assertNotIn("server_reply", rules.ACTION_SPECS)
        r = rules.Rule.from_dict({
            "name": "vacation", "account_id": "acc1",
            "actions": [{"kind": "server_reply", "params": {"body": "I am away"}}],
        })
        self.assertTrue(r.actions[0].disabled_legacy_reason)

    def test_rule_mailbox_setting_is_gone_but_old_files_still_load(self):
        r = rules.Rule.from_dict({"name": "x", "account_id": "acc1",
                                  "mailbox": "INBOX", "actions": []})
        self.assertFalse(hasattr(r, "mailbox"))
        # The stored value is preserved as an unknown field, not dropped.
        self.assertEqual(r.to_dict()["mailbox"], "INBOX")


if __name__ == "__main__":
    unittest.main()
