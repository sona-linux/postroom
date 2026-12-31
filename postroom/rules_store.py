"""Durable storage for mail rules, templates, contact groups, baselines, alerts, Outbox, and history.

- Rule definitions, reply templates, contact groups, and machine_id live in
  `~/.config/postroom/rules.json` (atomic fsynced writes, mode 0600, damaged-file backup,
  zero credentials or tokens).
- Runtime deduplication, baselines, pending evaluations, message categories/follow-up flags,
  follow-up tasks, New Item Alerts, auto-reply cooldowns/rate limits, scheduled Outbox entries,
  and bounded redacted Activity History live in `~/.config/postroom/rules_state.db` (SQLite WAL,
  mode 0600).
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid
from typing import Any

from .config import config_dir
from .rules import (
     MAX_RULES_IMPORT,
    SCHEMA_VERSION,
    ContactGroup,
    ReplyTemplate,
    Rule,
)

HISTORY_LIMIT = 2000
ALERTS_LIMIT = 500


def _redact_text(text: str, redact: bool = True) -> str:
    """Keep concise audit explanations while stripping credentials, tokens, or long content."""
    text = (text or "").replace("\r", " ").replace("\n", " ").strip()
    text = re.sub(r"(?i)(bearer\s+|password\s*[=:]\s*|token\s*[=:]\s*)\S+", r"\1[REDACTED]", text)
    if redact:
        # Redact middle of local-part in email addresses when default redaction is active.
        def _mask(m: re.Match) -> str:
            local, dom = m.group(1), m.group(2)
            shown = (local[:2] + "***") if len(local) > 2 else "***"
            return f"{shown}@{dom}"
        text = re.sub(r"\b([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b", _mask, text)
    return text[:600]


class RulesConfigStore:
    """Atomic JSON persistence for rules, reply templates, contact groups, and machine ID."""

    def __init__(self, path: Path | None = None):
        self.path = path or (config_dir() / "rules.json")
        self.lock = threading.RLock()
        self.version: int = SCHEMA_VERSION
        self.machine_id: str = ""
        self.rules: list[Rule] = []
        self.templates: list[ReplyTemplate] = []
        self.groups: list[ContactGroup] = []
        self.unknown_root: dict[str, Any] = {}
        self.problem: str = ""
        self.load()

    def load(self) -> "RulesConfigStore":
        with self.lock:
            self.rules = []
            self.templates = []
            self.groups = []
            self.problem = ""
            try:
                raw = self.path.read_text(encoding="utf-8")
            except FileNotFoundError:
                self.machine_id = self.machine_id or uuid.uuid4().hex
                return self
            except (OSError, ValueError) as e:
                return self._damaged(f"it could not be read ({e})")

            try:
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise ValueError("root is not a JSON object")
            except ValueError:
                return self._damaged("it contained invalid JSON")

            self.version = int(data.get("version") or SCHEMA_VERSION)
            self.machine_id = str(data.get("machine_id") or uuid.uuid4().hex)[:128]
            known_root = {"version", "machine_id", "rules", "templates", "groups"}
            self.unknown_root = {k: v for k, v in data.items() if k not in known_root}

            skipped = 0
            for entry in (data.get("rules") or []):
                try:
                    self.rules.append(Rule.from_dict(entry))
                except (ValueError, TypeError):
                    skipped += 1
            for entry in (data.get("templates") or []):
                try:
                    self.templates.append(ReplyTemplate.from_dict(entry))
                except (ValueError, TypeError):
                    skipped += 1
            for entry in (data.get("groups") or []):
                try:
                    self.groups.append(ContactGroup.from_dict(entry))
                except (ValueError, TypeError):
                    skipped += 1

            self._normalize_priorities()
            if skipped:
                self._keep_backup("rules.damaged.json")
                self.problem = f"{skipped} damaged entry(s) in rules.json were skipped; backup saved."
            return self

    def _keep_backup(self, filename: str) -> Path | None:
        kept = self.path.with_name(filename)
        try:
            if self.path.exists():
                kept.write_bytes(self.path.read_bytes())
                os.chmod(kept, 0o600)
                return kept
        except OSError:
            pass
        return None

    def _damaged(self, why: str) -> "RulesConfigStore":
        kept = self.path.with_name("rules.damaged.json")
        try:
            self.path.replace(kept)
            where = f" The damaged file was kept as {kept}."
        except OSError:
            where = ""
        self.machine_id = self.machine_id or uuid.uuid4().hex
        self.problem = f"Postroom's mail rules file could not be loaded: {why}.{where}"
        return self

    def _normalize_priorities(self) -> None:
        by_scope: dict[tuple[str, str], list[Rule]] = {}
        for r in self.rules:
            by_scope.setdefault((r.account_id, r.direction), []).append(r)
        ordered_all: list[Rule] = []
        for (_acct, _dir), items in by_scope.items():
            items.sort(key=lambda r: (r.priority, r.created_ts))
            for idx, r in enumerate(items, 1):
                r.priority = idx
            ordered_all.extend(items)
        self.rules = ordered_all

    def save(self) -> None:
        with self.lock:
            self._normalize_priorities()
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not self.machine_id:
                self.machine_id = uuid.uuid4().hex
            payload = dict(self.unknown_root)
            payload.update({
                "version": SCHEMA_VERSION,
                "machine_id": self.machine_id,
                "rules": [r.to_dict() for r in self.rules],
                "templates": [t.to_dict() for t in self.templates],
                "groups": [g.to_dict() for g in self.groups],
            })
            tmp = self.path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(payload, indent=2, ensure_ascii=False))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    def rules_for(self, account_id: str, direction: str | None = None) -> list[Rule]:
        with self.lock:
            out = [r.clone() for r in self.rules
                   if r.account_id == account_id and (direction is None or r.direction == direction)]
        out.sort(key=lambda r: r.priority)
        return out

    def get_rule(self, rule_id: str) -> Rule | None:
        with self.lock:
            hit = next((r for r in self.rules if r.id == rule_id), None)
            return hit.clone() if hit else None

    def upsert_rule(self, rule: Rule, position: int | None = None) -> Rule:
        with self.lock:
            saved = rule.clone()
            if saved.this_computer_only and not saved.machine_id:
                saved.machine_id = self.machine_id
            saved.updated_ts = time.time()
            existing_idx = next((i for i, r in enumerate(self.rules) if r.id == saved.id), None)
            if existing_idx is not None:
                saved.revision = self.rules[existing_idx].revision + 1
                self.rules[existing_idx] = saved
            else:
                self.rules.append(saved)
            peers = [r for r in self.rules
                     if r.account_id == saved.account_id and r.direction == saved.direction and r.id != saved.id]
            peers.sort(key=lambda r: r.priority)
            target_pos = (position if position is not None else saved.priority) - 1
            target_pos = max(0, min(len(peers), target_pos))
            peers.insert(target_pos, saved)
            for idx, r in enumerate(peers, 1):
                r.priority = idx
            others = [r for r in self.rules
                      if not (r.account_id == saved.account_id and r.direction == saved.direction)]
            self.rules = others + peers
            self.save()
            return saved.clone()

    def delete_rules(self, rule_ids: set[str]) -> int:
        with self.lock:
            before = len(self.rules)
            self.rules = [r for r in self.rules if r.id not in rule_ids]
            removed = before - len(self.rules)
            if removed:
                self.save()
            return removed

    def move_rule(self, rule_id: str, new_position: int) -> int | None:
        """Move rule to 1-based `new_position` within its (account_id, direction) list."""
        with self.lock:
            target = next((r for r in self.rules if r.id == rule_id), None)
            if target is None:
                return None
            peers = sorted(
                [r for r in self.rules if r.account_id == target.account_id and r.direction == target.direction],
                key=lambda r: r.priority,
            )
            peers = [r for r in peers if r.id != rule_id]
            idx = max(0, min(len(peers), new_position - 1))
            peers.insert(idx, target)
            for pos, r in enumerate(peers, 1):
                r.priority = pos
            others = [r for r in self.rules
                      if not (r.account_id == target.account_id and r.direction == target.direction)]
            self.rules = others + peers
            self.save()
            return idx + 1

    def upsert_template(self, tmpl: ReplyTemplate) -> ReplyTemplate:
        with self.lock:
            tmpl.updated_ts = time.time()
            idx = next((i for i, t in enumerate(self.templates) if t.id == tmpl.id), None)
            if idx is None:
                self.templates.append(tmpl)
            else:
                self.templates[idx] = tmpl
            self.save()
            return ReplyTemplate.from_dict(tmpl.to_dict())

    def delete_template(self, template_id: str) -> None:
        with self.lock:
            self.templates = [t for t in self.templates if t.id != template_id]
            for r in self.rules:
                for a in r.actions:
                    if a.kind == "reply_with_template" and a.params.get("template_id") == template_id:
                        r.needs_repair = f"Missing reply template ({template_id})."
            self.save()

    def upsert_group(self, grp: ContactGroup) -> ContactGroup:
        with self.lock:
            idx = next((i for i, g in enumerate(self.groups) if g.id == grp.id), None)
            if idx is None:
                self.groups.append(grp)
            else:
                self.groups[idx] = grp
            self.save()
            return ContactGroup.from_dict(grp.to_dict())

    def delete_group(self, group_id: str) -> None:
        with self.lock:
            self.groups = [g for g in self.groups if g.id != group_id]
            self.save()

    def mark_missing_folders(self, account_id: str, valid_folder_paths: set[str]) -> list[Rule]:
        """Inspect folder references for `account_id` and mark broken rules Needs Repair."""
        broken: list[Rule] = []
        changed = False
        with self.lock:
            for r in self.rules:
                if r.account_id != account_id or r.execution_location == "server":
                    continue
                missing: list[str] = []
                for c in r.conditions.leaf_conditions() + r.exceptions.leaf_conditions():
                    if c.field == "mailbox":
                        for v in c.values:
                            if v and v not in valid_folder_paths:
                                missing.append(v)
                for a in r.actions:
                    if a.kind in ("move_to_folder", "copy_sent_to_folder"):
                        dest = a.params.get("folder") or ""
                        if dest and dest not in valid_folder_paths:
                            missing.append(dest)
                    elif a.kind == "copy_to_folder":
                        for dest in (a.params.get("folders") or []):
                            if dest and dest not in valid_folder_paths:
                                missing.append(dest)
                if missing:
                    msg = f"Folder '{missing[0]}' is missing. Remap it to repair this rule."
                    if r.needs_repair != msg:
                        r.needs_repair = msg
                        changed = True
                    broken.append(r.clone())
                elif r.needs_repair.startswith("Folder '") and "is missing" in r.needs_repair:
                    r.needs_repair = ""
                    changed = True
            if changed:
                self.save()
        return broken

    def remap_folder(self, account_id: str, old_path: str, new_path: str) -> int:
        """Update rules in `account_id` pointing at `old_path` to `new_path`."""
        updated = 0
        with self.lock:
            for r in self.rules:
                if r.account_id != account_id:
                    continue
                touched = False
                for c in r.conditions.leaf_conditions() + r.exceptions.leaf_conditions():
                    if c.field == "mailbox" and old_path in c.values:
                        c.values = [new_path if v == old_path else v for v in c.values]
                        touched = True
                for a in r.actions:
                    if a.kind in ("move_to_folder", "copy_sent_to_folder") and a.params.get("folder") == old_path:
                        a.params["folder"] = new_path
                        touched = True
                    elif a.kind == "copy_to_folder" and old_path in (a.params.get("folders") or []):
                        a.params["folders"] = [new_path if v == old_path else v for v in a.params["folders"]]
                        touched = True
                if touched:
                    if r.needs_repair.startswith(f"Folder '{old_path}'"):
                        r.needs_repair = ""
                    r.revision += 1
                    r.updated_ts = time.time()
                    updated += 1
            if updated:
                self.save()
        return updated

    def forget_account(self, account_id: str) -> None:
        with self.lock:
            before = len(self.rules)
            self.rules = [r for r in self.rules if r.account_id != account_id]
            if len(self.rules) != before:
                self.save()


class RulesStateStore:
    """SQLite store for rule execution deduplication, baselines, metadata, Outbox, alerts, and history."""

    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS folder_baselines(
        account TEXT, folder TEXT, uidvalidity INTEGER, baseline_uid INTEGER, updated_ts REAL,
        PRIMARY KEY(account, folder));
    CREATE TABLE IF NOT EXISTS processed_deliveries(
        account TEXT, folder TEXT, uidvalidity INTEGER, uid INTEGER, processed_ts REAL,
        PRIMARY KEY(account, folder, uidvalidity, uid));
    CREATE TABLE IF NOT EXISTS generated_echoes(
        account TEXT, folder TEXT, fingerprint TEXT, created_ts REAL,
        PRIMARY KEY(account, folder, fingerprint));
    CREATE TABLE IF NOT EXISTS processed_fingerprints(
        account TEXT, folder TEXT, fingerprint TEXT, processed_ts REAL,
        PRIMARY KEY(account, folder, fingerprint));
    CREATE TABLE IF NOT EXISTS pending_messages(
        account TEXT, folder TEXT, uidvalidity INTEGER, uid INTEGER,
        missing_fields TEXT, retries INTEGER, next_retry_ts REAL, last_error TEXT,
        PRIMARY KEY(account, folder, uidvalidity, uid));
    CREATE TABLE IF NOT EXISTS message_meta(
        account TEXT, folder TEXT, uid INTEGER,
        categories TEXT, followup_json TEXT, importance TEXT,
        PRIMARY KEY(account, folder, uid));
    CREATE TABLE IF NOT EXISTS followup_tasks(
        id TEXT PRIMARY KEY, account TEXT, folder TEXT, uid INTEGER,
        subject TEXT, sender TEXT, action_text TEXT, due_ts REAL, reminder_ts REAL,
        completed INTEGER, created_ts REAL);
    CREATE TABLE IF NOT EXISTS response_suppression(
        account TEXT, rule_id TEXT, msg_key TEXT, status TEXT, sent_ts REAL,
        PRIMARY KEY(account, rule_id, msg_key));
    CREATE TABLE IF NOT EXISTS sender_cooldowns(
        account TEXT, rule_id TEXT, sender_addr TEXT, last_sent_ts REAL,
        PRIMARY KEY(account, rule_id, sender_addr));
    CREATE TABLE IF NOT EXISTS rate_events(
        id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT, sent_ts REAL);
    CREATE TABLE IF NOT EXISTS printed_messages(
        account TEXT, rule_id TEXT, msg_key TEXT, printed_ts REAL,
        PRIMARY KEY(account, rule_id, msg_key));
    CREATE TABLE IF NOT EXISTS alerts(
        id TEXT PRIMARY KEY, account TEXT, account_name TEXT, folder TEXT, uid INTEGER,
        uidvalidity INTEGER, sender TEXT, subject TEXT, rule_id TEXT, rule_name TEXT,
        alert_text TEXT, created_ts REAL, dismissed INTEGER);
    CREATE TABLE IF NOT EXISTS outbox(
        draft_id TEXT PRIMARY KEY, account TEXT, due_ts REAL, original_due_ts REAL,
        plan_json TEXT, status TEXT, last_error TEXT, created_ts REAL,
        attempts INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS rule_stats(
        rule_id TEXT PRIMARY KEY, match_count INTEGER, last_match_ts REAL, last_error TEXT);
    CREATE TABLE IF NOT EXISTS history(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL, account TEXT, rule_id TEXT, rule_name TEXT,
        direction TEXT, folder TEXT, uid INTEGER, message_label TEXT,
        outcome TEXT, explanation TEXT, actions_summary TEXT, undo_json TEXT);
    """

    def __init__(self, path: Path | None = None):
        self.path = path or (config_dir() / "rules_state.db")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        try:
            self.path.chmod(0o600)
        except OSError:
            pass
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.lock = threading.RLock()
        with self.lock:
            self.db.executescript(self._SCHEMA)
            self.db.execute("PRAGMA journal_mode=WAL")
            outbox_cols = [r[1] for r in self.db.execute("PRAGMA table_info(outbox)")]
            if "attempts" not in outbox_cols:
                self.db.execute(
                    "ALTER TABLE outbox ADD COLUMN attempts INTEGER DEFAULT 0")

    def close(self) -> None:
        with self.lock:
            self.db.close()

    # -- baselines & delivery deduplication -------------------------------------------------
    def baseline(self, account: str, folder: str, uidvalidity: int) -> int | None:
        with self.lock:
            row = self.db.execute(
                "SELECT uidvalidity, baseline_uid FROM folder_baselines WHERE account=? AND folder=?",
                (account, folder),
            ).fetchone()
        if not row or row[0] != uidvalidity:
            return None
        return int(row[1])

    def set_baseline(self, account: str, folder: str, uidvalidity: int, baseline_uid: int) -> None:
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO folder_baselines VALUES (?, ?, ?, ?, ?)",
                (account, folder, int(uidvalidity), int(baseline_uid), time.time()),
            )

    def is_processed(self, account: str, folder: str, uidvalidity: int, uid: int) -> bool:
        with self.lock:
            row = self.db.execute(
                "SELECT 1 FROM processed_deliveries WHERE account=? AND folder=? AND uidvalidity=? AND uid=?",
                (account, folder, int(uidvalidity), int(uid)),
            ).fetchone()
        return row is not None

    def mark_processed(self, account: str, folder: str, uidvalidity: int, uid: int) -> None:
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO processed_deliveries VALUES (?, ?, ?, ?, ?)",
                (account, folder, int(uidvalidity), int(uid), time.time()),
            )

    @staticmethod
    def echo_fingerprint(message_id: str, subject: str, from_addr: str, size: int) -> str:
        raw = f"{(message_id or '').strip()}|{(subject or '').strip()}|{(from_addr or '').casefold()}|{int(size or 0)}"
        return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:32]

    def record_echo(self, account: str, dest_folder: str, fingerprint: str) -> None:
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO generated_echoes VALUES (?, ?, ?, ?)",
                (account, dest_folder, fingerprint, time.time()),
            )
            self.db.execute("DELETE FROM generated_echoes WHERE created_ts < ?", (time.time() - 7 * 86400,))

    def is_echo(self, account: str, folder: str, fingerprint: str) -> bool:
        with self.lock:
            row = self.db.execute(
                "SELECT 1 FROM generated_echoes WHERE account=? AND folder=? AND fingerprint=?",
                (account, folder, fingerprint),
            ).fetchone()
        return row is not None

    def mark_handled_fingerprint(self, account: str, folder: str, fingerprint: str) -> None:
        """Remember that incoming rules have finished with this message in this
        folder, identified by content rather than UID. A message the user (or
        another client) moves back into the folder gets a new UID, so the UID
        based processed record cannot recognise it; this one can."""
        self.mark_seen_fingerprints(account, folder, [fingerprint])

    def mark_seen_fingerprints(self, account: str, folder: str, fingerprints) -> None:
        """Remember messages the rules must never act on in this folder:
        ones they have finished with, and ones they deliberately passed over
        (historical mail at the first sync, mail that arrived while no rule
        was on, pre-existing mail when rules were first installed). Without
        the passed-over records, such a message moved out and back in under
        a new UID looks brand new and the rules act on it as if it were.

        Records are kept indefinitely, not pruned after a fixed number of
        days: old mail can come back at any age, and each record is only a
        short hash, so keeping them costs almost nothing."""
        fps = [fp for fp in fingerprints if fp]
        if not fps:
            return
        now = time.time()
        with self.lock, self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO processed_fingerprints VALUES (?, ?, ?, ?)",
                [(account, folder, fp, now) for fp in fps],
            )

    def was_handled_fingerprint(self, account: str, folder: str, fingerprint: str) -> bool:
        with self.lock:
            row = self.db.execute(
                "SELECT 1 FROM processed_fingerprints WHERE account=? AND folder=? AND fingerprint=?",
                (account, folder, fingerprint),
            ).fetchone()
        return row is not None

    # -- pending deferred evaluations (missing body/headers) --------------------------------
    def defer_message(self, account: str, folder: str, uidvalidity: int, uid: int,
                      missing: set[str], error: str = "") -> None:
        with self.lock, self.db:
            cur = self.db.execute(
                "SELECT retries FROM pending_messages WHERE account=? AND folder=? AND uidvalidity=? AND uid=?",
                (account, folder, int(uidvalidity), int(uid)),
            ).fetchone()
            retries = (int(cur[0]) + 1) if cur else 0
            backoff = min(900, 15 * (2 ** min(retries, 6)))
            self.db.execute(
                "INSERT OR REPLACE INTO pending_messages VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (account, folder, int(uidvalidity), int(uid), json.dumps(sorted(missing)),
                 retries, time.time() + backoff, error[:300]),
            )

    def clear_pending(self, account: str, folder: str, uidvalidity: int, uid: int) -> None:
        with self.lock, self.db:
            self.db.execute(
                "DELETE FROM pending_messages WHERE account=? AND folder=? AND uidvalidity=? AND uid=?",
                (account, folder, int(uidvalidity), int(uid)),
            )

    def due_pending(self, account: str, folder: str, uidvalidity: int, now_ts: float | None = None) -> list[int]:
        now = now_ts if now_ts is not None else time.time()
        with self.lock:
            rows = self.db.execute(
                "SELECT uid FROM pending_messages WHERE account=? AND folder=? AND uidvalidity=? "
                "AND next_retry_ts <= ? AND retries <= 8 ORDER BY uid",
                (account, folder, int(uidvalidity), now),
            ).fetchall()
        return [int(r[0]) for r in rows]

    # -- categories, follow-up flags, and follow-up tasks -----------------------------------
    def get_message_meta(self, account: str, folder: str, uid: int) -> tuple[set[str], dict[str, Any], str]:
        with self.lock:
            row = self.db.execute(
                "SELECT categories, followup_json, importance FROM message_meta "
                "WHERE account=? AND folder=? AND uid=?",
                (account, folder, int(uid)),
            ).fetchone()
        if not row:
            return set(), {}, ""
        cats = set(json.loads(row[0] or "[]"))
        fup = json.loads(row[1] or "{}")
        return cats, fup, row[2] or ""

    def set_message_meta(self, account: str, folder: str, uid: int,
                         categories: set[str], followup: dict[str, Any], importance: str = "") -> None:
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO message_meta VALUES (?, ?, ?, ?, ?, ?)",
                (account, folder, int(uid), json.dumps(sorted(categories)),
                 json.dumps(followup), importance),
            )

    def add_followup_task(self, account: str, folder: str, uid: int, subject: str,
                          sender: str, action_text: str, due_ts: float, reminder_ts: float = 0.0) -> str:
        tid = uuid.uuid4().hex
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO followup_tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                (tid, account, folder, int(uid), subject[:250], sender[:250],
                 action_text[:120], float(due_ts or 0.0), float(reminder_ts or 0.0), time.time()),
            )
        return tid

    def list_followup_tasks(self, account: str | None = None) -> list[dict[str, Any]]:
        with self.lock:
            if account:
                rows = self.db.execute(
                    "SELECT id, account, folder, uid, subject, sender, action_text, due_ts, reminder_ts, completed "
                    "FROM followup_tasks WHERE account=? ORDER BY completed ASC, due_ts ASC",
                    (account,),
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT id, account, folder, uid, subject, sender, action_text, due_ts, reminder_ts, completed "
                    "FROM followup_tasks ORDER BY completed ASC, due_ts ASC",
                ).fetchall()
        return [{
            "id": r[0], "account": r[1], "folder": r[2], "uid": r[3], "subject": r[4],
            "sender": r[5], "action_text": r[6], "due_ts": r[7], "reminder_ts": r[8],
            "completed": bool(r[9]),
        } for r in rows]

    # -- auto-reply / forward loop prevention, cooldowns, and rate limits -------------------
    def can_send_automated(
        self,
        account: str,
        rule_id: str,
        msg_key: str,
        sender_addr: str = "",
        cooldown_seconds: float = 86400.0,
        hourly_limit: int = 20,
        now_ts: float | None = None,
    ) -> tuple[bool, str]:
        now = now_ts if now_ts is not None else time.time()
        with self.lock:
            dup = self.db.execute(
                "SELECT status FROM response_suppression WHERE account=? AND rule_id=? AND msg_key=?",
                (account, rule_id, msg_key),
            ).fetchone()
            if dup:
                return False, f"Already sent or attempted ({dup[0]}) for this message."
            if sender_addr and cooldown_seconds > 0:
                cd = self.db.execute(
                    "SELECT last_sent_ts FROM sender_cooldowns WHERE account=? AND rule_id=? AND sender_addr=?",
                    (account, rule_id, sender_addr.casefold()),
                ).fetchone()
                if cd and (now - float(cd[0])) < cooldown_seconds:
                    return False, f"Sender cooldown active for {sender_addr}."
            recent_count = self.db.execute(
                "SELECT count(*) FROM rate_events WHERE account=? AND sent_ts > ?",
                (account, now - 3600.0),
            ).fetchone()[0]
            if recent_count >= hourly_limit:
                return False, f"Account hourly automated response rate limit ({hourly_limit}/hr) reached."
        return True, ""

    def record_automated_send(self, account: str, rule_id: str, msg_key: str,
                              status: str, sender_addr: str = "", now_ts: float | None = None) -> None:
        """Record 'sent' or 'uncertain' so neither successful nor uncertain sends duplicate."""
        now = now_ts if now_ts is not None else time.time()
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO response_suppression VALUES (?, ?, ?, ?, ?)",
                (account, rule_id, msg_key, status, now),
            )
            if sender_addr:
                self.db.execute(
                    "INSERT OR REPLACE INTO sender_cooldowns VALUES (?, ?, ?, ?)",
                    (account, rule_id, sender_addr.casefold(), now),
                )
            self.db.execute("INSERT INTO rate_events(account, sent_ts) VALUES (?, ?)", (account, now))
            self.db.execute("DELETE FROM rate_events WHERE sent_ts < ?", (now - 7 * 86400,))

    # -- print deduplication ----------------------------------------------------------------
    def already_printed(self, account: str, rule_id: str, msg_key: str) -> bool:
        with self.lock:
            return self.db.execute(
                "SELECT 1 FROM printed_messages WHERE account=? AND rule_id=? AND msg_key=?",
                (account, rule_id, msg_key),
            ).fetchone() is not None

    def mark_printed(self, account: str, rule_id: str, msg_key: str) -> None:
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO printed_messages VALUES (?, ?, ?, ?)",
                (account, rule_id, msg_key, time.time()),
            )

    # -- New Item Alerts --------------------------------------------------------------------
    def add_alert(self, account: str, account_name: str, folder: str, uid: int, uidvalidity: int,
                  sender: str, subject: str, rule_id: str, rule_name: str, alert_text: str) -> str:
        aid = uuid.uuid4().hex
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO alerts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (aid, account, account_name[:120], folder[:250], int(uid), int(uidvalidity),
                 sender[:250], subject[:250], rule_id, rule_name[:200], alert_text[:400], time.time()),
            )
            self.db.execute(
                "DELETE FROM alerts WHERE id NOT IN "
                "(SELECT id FROM alerts ORDER BY created_ts DESC LIMIT ?)",
                (ALERTS_LIMIT,),
            )
        return aid

    def list_alerts(self, include_dismissed: bool = False) -> list[dict[str, Any]]:
        with self.lock:
            q = ("SELECT id, account, account_name, folder, uid, uidvalidity, sender, subject, "
                 "rule_id, rule_name, alert_text, created_ts, dismissed FROM alerts ")
            if not include_dismissed:
                q += "WHERE dismissed=0 "
            q += "ORDER BY created_ts DESC"
            rows = self.db.execute(q).fetchall()
        return [{
            "id": r[0], "account": r[1], "account_name": r[2], "folder": r[3], "uid": r[4],
            "uidvalidity": r[5], "sender": r[6], "subject": r[7], "rule_id": r[8],
            "rule_name": r[9], "alert_text": r[10], "created_ts": r[11], "dismissed": bool(r[12]),
        } for r in rows]

    def dismiss_alert(self, alert_id: str) -> None:
        with self.lock, self.db:
            self.db.execute("UPDATE alerts SET dismissed=1 WHERE id=?", (alert_id,))

    def clear_alerts(self) -> None:
        with self.lock, self.db:
            self.db.execute("DELETE FROM alerts")

    # -- Outbox (delayed outgoing mail) -----------------------------------------------------
    def schedule_outbox(self, draft_id: str, account: str, due_ts: float,
                        plan: dict[str, Any], original_due_ts: float | None = None) -> None:
        with self.lock, self.db:
            existing = self.db.execute(
                "SELECT original_due_ts, created_ts FROM outbox WHERE draft_id=?", (draft_id,)
            ).fetchone()
            orig = float(original_due_ts if original_due_ts is not None
                         else (existing[0] if existing else due_ts))
            created = float(existing[1] if existing else time.time())
            self.db.execute(
                "INSERT OR REPLACE INTO outbox (draft_id, account, due_ts, original_due_ts, "
                "plan_json, status, last_error, created_ts, attempts) "
                "VALUES (?, ?, ?, ?, ?, 'scheduled', '', ?, 0)",
                (draft_id, account, float(due_ts), orig, json.dumps(plan), created),
            )

    _OUTBOX_COLS = ("draft_id, account, due_ts, original_due_ts, plan_json, status, "
                    "last_error, created_ts, attempts")

    @staticmethod
    def _outbox_dict(r: tuple) -> dict[str, Any]:
        return {
            "draft_id": r[0], "account": r[1], "due_ts": r[2], "original_due_ts": r[3],
            "plan": json.loads(r[4] or "{}"), "status": r[5], "last_error": r[6],
            "created_ts": r[7], "attempts": int(r[8] or 0),
        }

    def get_outbox_item(self, draft_id: str) -> dict[str, Any] | None:
        with self.lock:
            r = self.db.execute(
                f"SELECT {self._OUTBOX_COLS} FROM outbox WHERE draft_id=?",
                (draft_id,),
            ).fetchone()
        return self._outbox_dict(r) if r else None

    def list_outbox(self, account: str | None = None) -> list[dict[str, Any]]:
        with self.lock:
            if account:
                rows = self.db.execute(
                    f"SELECT {self._OUTBOX_COLS} FROM outbox WHERE account=? ORDER BY due_ts ASC",
                    (account,),
                ).fetchall()
            else:
                rows = self.db.execute(
                    f"SELECT {self._OUTBOX_COLS} FROM outbox ORDER BY due_ts ASC",
                ).fetchall()
        return [self._outbox_dict(r) for r in rows]

    def due_outbox(self, now_ts: float | None = None) -> list[dict[str, Any]]:
        now = now_ts if now_ts is not None else time.time()
        with self.lock:
            rows = self.db.execute(
                f"SELECT {self._OUTBOX_COLS} FROM outbox WHERE status='scheduled' AND due_ts <= ? "
                "ORDER BY due_ts ASC",
                (now,),
            ).fetchall()
        return [self._outbox_dict(r) for r in rows]

    def retry_outbox(self, draft_id: str, due_ts: float, error: str = "") -> int:
        """Put a failed scheduled send back to 'scheduled' for another attempt at
        `due_ts`, counting the attempt. Returns the new attempt count."""
        with self.lock, self.db:
            self.db.execute(
                "UPDATE outbox SET status='scheduled', due_ts=?, last_error=?, "
                "attempts=COALESCE(attempts, 0) + 1 WHERE draft_id=?",
                (float(due_ts), error[:400], draft_id),
            )
            row = self.db.execute(
                "SELECT attempts FROM outbox WHERE draft_id=?", (draft_id,)).fetchone()
        return int(row[0]) if row else 0

    def update_outbox_status(self, draft_id: str, status: str, error: str = "") -> None:
        with self.lock, self.db:
            self.db.execute(
                "UPDATE outbox SET status=?, last_error=? WHERE draft_id=?",
                (status, error[:400], draft_id),
            )

    def remove_outbox(self, draft_id: str) -> None:
        with self.lock, self.db:
            self.db.execute("DELETE FROM outbox WHERE draft_id=?", (draft_id,))

    # -- Rule statistics & bounded Activity History -----------------------------------------
    def record_rule_match(self, rule_id: str, error: str = "", ts: float | None = None) -> None:
        now = ts if ts is not None else time.time()
        with self.lock, self.db:
            cur = self.db.execute(
                "SELECT match_count, last_match_ts FROM rule_stats WHERE rule_id=?", (rule_id,)
            ).fetchone()
            count = (int(cur[0]) if cur else 0) + (0 if error else 1)
            last_ts = float(cur[1] or 0.0) if (error and cur) else now
            self.db.execute(
                "INSERT OR REPLACE INTO rule_stats VALUES (?, ?, ?, ?)",
                (rule_id, count, last_ts, error[:400]),
            )

    def rule_stats(self, rule_id: str) -> dict[str, Any]:
        with self.lock:
            r = self.db.execute(
                "SELECT match_count, last_match_ts, last_error FROM rule_stats WHERE rule_id=?",
                (rule_id,),
            ).fetchone()
        if not r:
            return {"match_count": 0, "last_match_ts": 0.0, "last_error": ""}
        return {"match_count": int(r[0]), "last_match_ts": float(r[1] or 0.0), "last_error": r[2] or ""}

    def add_history(
        self,
        *,
        account: str,
        rule_id: str,
        rule_name: str,
        direction: str,
        folder: str,
        uid: int,
        message_label: str,
        outcome: str,
        explanation: str,
        actions_summary: str = "",
        undo: dict[str, Any] | None = None,
        redact: bool = True,
        ts: float | None = None,
    ) -> int:
        now = ts if ts is not None else time.time()
        with self.lock, self.db:
            cur = self.db.execute(
                "INSERT INTO history(ts, account, rule_id, rule_name, direction, folder, uid, "
                "message_label, outcome, explanation, actions_summary, undo_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    now,
                    account,
                    rule_id,
                    rule_name[:200],
                    direction,
                    folder[:250],
                    int(uid),
                    _redact_text(message_label, redact),
                    outcome[:64],
                    _redact_text(explanation, redact),
                    _redact_text(actions_summary, redact),
                    json.dumps(undo or {}),
                ),
            )
            self.db.execute(
                "DELETE FROM history WHERE id NOT IN "
                "(SELECT id FROM history ORDER BY id DESC LIMIT ?)",
                (HISTORY_LIMIT,),
            )
            return int(cur.lastrowid)

    def search_history(
        self,
        *,
        account: str = "",
        rule_id: str = "",
        outcome: str = "",
        query: str = "",
        folder: str = "",
        uid: int | None = None,
        limit: int = 300,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if account:
            clauses.append("account=?")
            params.append(account)
        if rule_id:
            clauses.append("rule_id=?")
            params.append(rule_id)
        if outcome:
            clauses.append("outcome=?")
            params.append(outcome)
        if folder:
            clauses.append("folder=?")
            params.append(folder)
        if uid is not None:
            clauses.append("uid=?")
            params.append(int(uid))
        if query.strip():
            like = "%" + query.strip().lower() + "%"
            clauses.append("(lower(rule_name) LIKE ? OR lower(message_label) LIKE ? "
                           "OR lower(explanation) LIKE ? OR lower(actions_summary) LIKE ?)")
            params.extend([like, like, like, like])
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(int(limit))
        with self.lock:
            rows = self.db.execute(
                f"SELECT id, ts, account, rule_id, rule_name, direction, folder, uid, "
                f"message_label, outcome, explanation, actions_summary, undo_json "
                f"FROM history {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
        return [{
            "id": r[0], "ts": r[1], "account": r[2], "rule_id": r[3], "rule_name": r[4],
            "direction": r[5], "folder": r[6], "uid": r[7], "message_label": r[8],
            "outcome": r[9], "explanation": r[10], "actions_summary": r[11],
            "undo": json.loads(r[12] or "{}"),
        } for r in rows]

    def clear_history(self, account: str = "") -> None:
        with self.lock, self.db:
            if account:
                self.db.execute("DELETE FROM history WHERE account=?", (account,))
            else:
                self.db.execute("DELETE FROM history")

    def forget_account(self, account: str) -> None:
        with self.lock, self.db:
            for tbl in ("folder_baselines", "processed_deliveries", "generated_echoes",
                        "pending_messages", "message_meta", "followup_tasks",
                        "response_suppression", "sender_cooldowns", "rate_events",
                        "printed_messages", "alerts", "outbox", "history"):
                self.db.execute(f"DELETE FROM {tbl} WHERE account=?", (account,))
