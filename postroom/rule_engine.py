"""Mail rules planner, local execution engine, preview/explain, outgoing scheduler, and JSON portability.

Shares a single evaluation and planning pipeline across:
- Live incoming delivery processing
- Outgoing Send evaluation and Outbox delayed delivery
- Dry-run Preview (Run Rules Now, Test Rule, Explain Rules for This Message)
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import email
from email import policy
from email.message import EmailMessage
from email.utils import formataddr, formatdate, getaddresses, make_msgid, parseaddr
import json
import logging
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable

from . import background, contacts, mime, provider_rules, sending, sounds
from .config import Account, Settings
from .models import Folder, Message
from .rules import (
    ACTION_SPECS,
    DIRECTION_INCOMING,
    DIRECTION_OUTGOING,
    LOCATION_LOCAL,
    MAX_RULES_IMPORT,
    SCHEMA_VERSION,
    ContactGroup,
    MessageContext,
    ReplyTemplate,
    Rule,
    RuleAction,
    RuleEvalResult,
    Tri,
    describe_action,
    describe_rule,
    evaluate_rule,
    validate_rule,
)
from .rules_store import RulesConfigStore, RulesStateStore

log = logging.getLogger(__name__)


# =============================================================================================
# Planned Actions & Per-Message Plan
# =============================================================================================

@dataclass
class PlannedAction:
    rule_id: str
    rule_name: str
    action: RuleAction
    protective: bool = False  # Copy scheduled prior to move/permanent-delete


@dataclass
class MessageRulePlan:
    message: Message
    direction: str
    evaluations: list[RuleEvalResult] = field(default_factory=list)
    planned_actions: list[PlannedAction] = field(default_factory=list)
    skipped_conflicts: list[str] = field(default_factory=list)
    unavailable_data: set[str] = field(default_factory=set)
    stopped_by_rule: str = ""
    pending_deferral: bool = False
    final_folder: str = ""
    suppress_standard_notification: bool = False

    @property
    def matched_rules(self) -> list[RuleEvalResult]:
        return [e for e in self.evaluations if e.status == "matched"]


def compute_followup_due(preset: str, custom_date: str = "", now_ts: float | None = None) -> float:
    now = datetime.fromtimestamp(now_ts if now_ts is not None else time.time()).astimezone()
    p = (preset or "no_date").lower()
    if p == "no_date":
        return 0.0
    if p == "today":
        due = now.replace(hour=17, minute=0, second=0, microsecond=0)
        if due.timestamp() < now.timestamp():
            due = now.replace(hour=23, minute=59, second=0, microsecond=0)
        return due.timestamp()
    if p == "tomorrow":
        nxt = now + timedelta(days=1)
        return nxt.replace(hour=9, minute=0, second=0, microsecond=0).timestamp()
    if p == "this_week":
        days_to_fri = max(1, (4 - now.weekday()) % 7)
        fri = now + timedelta(days=days_to_fri)
        return fri.replace(hour=17, minute=0, second=0, microsecond=0).timestamp()
    if p == "next_week":
        days_to_mon = (7 - now.weekday()) or 7
        mon = now + timedelta(days=days_to_mon)
        return mon.replace(hour=9, minute=0, second=0, microsecond=0).timestamp()
    if p == "custom" and custom_date.strip():
        txt = custom_date.strip()
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(txt, fmt)
                if fmt == "%Y-%m-%d":
                    dt = dt.replace(hour=9, minute=0)
                return dt.replace(tzinfo=now.tzinfo).timestamp()
            except ValueError:
                continue
    return 0.0


def _resolve_special_folder(folders: list[Folder], special: str, is_gmail: bool = False) -> str | None:
    if special == "archive":
        hit = next((f.path for f in folders if f.special == "archive" and f.selectable), None)
        if hit:
            return hit
        if is_gmail:
            return next((f.path for f in folders if f.special == "all" and f.selectable), None)
        return None
    return next((f.path for f in folders if f.special == special and f.selectable), None)


def plan_message_rules(
    *,
    account: Account,
    message: Message,
    rules: list[Rule],
    direction: str = DIRECTION_INCOMING,
    folders: list[Folder] | None = None,
    known_contacts: dict[str, str] | None = None,
    contact_groups: dict[str, ContactGroup] | None = None,
    initial_categories: set[str] | None = None,
    initial_followup: dict[str, Any] | None = None,
    current_machine_id: str = "",
    raw_headers: bytes | None = None,
    raw_message: bytes | None = None,
    fetch_headers_fn: Callable[[], bytes | None] | None = None,
    fetch_body_fn: Callable[[], bytes | None] | None = None,
    ignore_enabled: bool = False,
    now_ts: float | None = None,
    bcc_header: str = "",
    sending_identity: str = "",
) -> MessageRulePlan:
    """Evaluate ordered rules and build the conflict-resolved action plan.

    Fetches full headers or body lazily via `fetch_headers_fn` / `fetch_body_fn` ONLY when
    a rule's outcome actually depends on them, and restarts working-state evaluation cleanly
    once fetched so rule priority order is strictly preserved.
    """
    ordered = sorted(
        [r for r in rules if r.direction == direction and (not r.account_id or r.account_id == account.id)],
        key=lambda r: r.priority,
    )
    folder_list = folders or []
    hdr_bytes = raw_headers
    msg_bytes = raw_message
    tried_headers = hdr_bytes is not None
    tried_body = msg_bytes is not None

    while True:
        ctx = MessageContext(
            account,
            message,
            direction=direction,
            raw_headers=hdr_bytes,
            raw_message=msg_bytes,
            known_contacts=known_contacts,
            contact_groups=contact_groups,
            categories=set(initial_categories or set()),
            follow_up=dict(initial_followup or {}),
            current_machine_id=current_machine_id,
            now_ts=now_ts,
            bcc_header=bcc_header,
            sending_identity=sending_identity,
        )
        plan = MessageRulePlan(message=message, direction=direction, final_folder=message.folder)
        need_fetch_headers = False
        need_fetch_body = False

        winning_disposition: tuple[str, str, str] | None = None  # (rule_name, kind, target_folder)
        terminal_deleted = False
        seen_copies: set[str] = set()
        seen_effects: set[str] = set()
        stopped = False

        for rule in ordered:
            # Skip server-executed rules in the local engine (never duplicate locally & remotely!)
            if rule.execution_location != LOCATION_LOCAL and not ignore_enabled:
                continue
            if stopped:
                plan.evaluations.append(RuleEvalResult(
                    rule.id, rule.name, "skipped_after_stop",
                    explanation=f"Skipped because higher-priority rule '{plan.stopped_by_rule}' stopped rule processing.",
                ))
                continue
            if plan.pending_deferral:
                plan.evaluations.append(RuleEvalResult(
                    rule.id, rule.name, "pending",
                    explanation="Deferred to preserve priority order behind an unresolved higher-priority rule.",
                ))
                continue

            ev = evaluate_rule(rule, ctx, ignore_enabled=ignore_enabled)
            if ev.status == "pending":
                if "headers" in ev.missing_data and not tried_headers and fetch_headers_fn is not None:
                    need_fetch_headers = True
                    break
                if "body" in ev.missing_data and not tried_body and fetch_body_fn is not None:
                    need_fetch_body = True
                    break
                plan.evaluations.append(ev)
                plan.unavailable_data |= (ev.missing_data or {"unreadable_or_missing_content"})
                # Preserve evaluation order if this pending rule could mutate, move, delete, or Stop!
                if rule.actions or rule.has_stop:
                    plan.pending_deferral = True
                continue

            plan.evaluations.append(ev)
            if ev.status != "matched":
                continue

            # Rule matched! Plan its compatible actions and mutate working `ctx` for later rules.
            rule_has_disposition = any(ACTION_SPECS.get(a.kind) and ACTION_SPECS[a.kind].disposition
                                       for a in rule.actions if not a.disabled_legacy_reason)

            for act in rule.actions:
                if act.disabled_legacy_reason:
                    plan.skipped_conflicts.append(
                        f"Rule '{rule.name}': skipped disabled legacy action ({act.disabled_legacy_reason})"
                    )
                    continue
                if terminal_deleted:
                    plan.skipped_conflicts.append(
                        f"Rule '{rule.name}': skipped '{act.kind}' because an earlier rule permanently deletes the message."
                    )
                    continue

                kind = act.kind
                p = act.params

                if kind == "copy_to_folder":
                    dests = [str(d).strip() for d in (p.get("folders") or ([p["folder"]] if p.get("folder") else [])) if str(d).strip()]
                    new_dests = [d for d in dests if d not in seen_copies and d != message.folder]
                    for d in new_dests:
                        seen_copies.add(d)
                        plan.planned_actions.append(PlannedAction(
                            rule.id, rule.name, RuleAction("copy_to_folder", {"folders": [d]}),
                            protective=rule_has_disposition,
                        ))
                    continue

                if kind in ("move_to_folder", "archive", "move_to_junk", "move_to_trash", "delete_forever"):
                    dest = ""
                    if kind == "move_to_folder":
                        dest = str(p.get("folder") or "").strip()
                    elif kind == "archive":
                        dest = _resolve_special_folder(folder_list, "archive", account.is_gmail) or ""
                    elif kind == "move_to_junk":
                        dest = _resolve_special_folder(folder_list, "junk", account.is_gmail) or ""
                    elif kind == "move_to_trash":
                        dest = _resolve_special_folder(folder_list, "trash", account.is_gmail) or ""

                    if kind != "delete_forever" and folder_list and not dest:
                        plan.skipped_conflicts.append(
                            f"Rule '{rule.name}': account has no target folder for '{kind}'."
                        )
                        continue

                    if winning_disposition is not None:
                        prev_rule, prev_kind, prev_dest = winning_disposition
                        if prev_kind == kind and prev_dest == dest:
                            continue  # Collapse identical disposition
                        plan.skipped_conflicts.append(
                            f"Rule '{rule.name}': skipped {describe_action(act)} because higher-priority "
                            f"rule '{prev_rule}' already chose {prev_kind}"
                            + (f" ('{prev_dest}')" if prev_dest else "") + "."
                        )
                        continue

                    # Mark any earlier copy_to_folder actions in this plan as protective!
                    for pa in plan.planned_actions:
                        if pa.action.kind == "copy_to_folder":
                            pa.protective = True

                    winning_disposition = (rule.name, kind, dest)
                    if kind == "delete_forever":
                        terminal_deleted = True
                        plan.final_folder = ""
                        plan.planned_actions.append(PlannedAction(rule.id, rule.name, act.clone()))
                    else:
                        if dest == message.folder:
                            continue
                        plan.final_folder = dest or plan.final_folder
                        ctx.current_folder = plan.final_folder
                        resolved_act = RuleAction("move_to_folder", {"folder": dest, "via": kind}) if dest else act.clone()
                        plan.planned_actions.append(PlannedAction(rule.id, rule.name, resolved_act))
                    continue

                # Mutating metadata / flag actions: update working copy `ctx` AND collapse identical repeats
                sig = f"{kind}:{json.dumps(p, sort_keys=True)}"
                if kind == "mark_read":
                    ctx.flags.add("\\seen")
                elif kind == "mark_unread":
                    ctx.flags.discard("\\seen")
                elif kind == "set_importance":
                    ctx.working_importance = str(p.get("importance") or "normal").lower()
                elif kind == "set_sensitivity":
                    ctx.working_sensitivity = str(p.get("sensitivity") or "normal").lower()
                elif kind == "assign_categories":
                    for c in (p.get("categories") or []):
                        if str(c).strip():
                            ctx.categories.add(str(c).strip())
                elif kind == "remove_categories":
                    rem = {str(c).strip().casefold() for c in (p.get("categories") or [])}
                    ctx.categories = {c for c in ctx.categories if c.casefold() not in rem}
                elif kind == "clear_categories":
                    ctx.categories.clear()
                elif kind == "flag_for_followup":
                    ctx.flags.add("\\flagged")
                    due_ts = compute_followup_due(str(p.get("due_preset") or "no_date"),
                                                  str(p.get("due_date") or ""), ctx.now_ts)
                    rem_ts = compute_followup_due("custom", str(p.get("reminder_date") or ""), ctx.now_ts) \
                        if p.get("reminder_date") else 0.0
                    ctx.follow_up = {
                        "action": str(p.get("action_text") or "Follow up"),
                        "due_ts": due_ts,
                        "reminder_ts": rem_ts,
                        "completed": False,
                        "create_task": bool(p.get("create_task", False)),
                    }
                elif kind == "mark_flag_complete":
                    ctx.follow_up["completed"] = True
                    ctx.flags.discard("\\flagged")
                elif kind == "clear_flag":
                    ctx.follow_up.clear()
                    ctx.flags.discard("\\flagged")
                elif kind == "suppress_notification":
                    plan.suppress_standard_notification = True

                if sig in seen_effects and kind not in ("delay_delivery",):
                    continue
                seen_effects.add(sig)
                plan.planned_actions.append(PlannedAction(rule.id, rule.name, act.clone()))

            if rule.has_stop:
                stopped = True
                plan.stopped_by_rule = rule.name

        if need_fetch_headers:
            tried_headers = True
            try:
                hdr_bytes = fetch_headers_fn() if fetch_headers_fn else None
            except Exception as e:  # noqa: BLE001
                log.warning("fetching headers for rule evaluation failed: %s", e)
                hdr_bytes = None
            continue
        if need_fetch_body:
            tried_body = True
            try:
                msg_bytes = fetch_body_fn() if fetch_body_fn else None
                if msg_bytes is not None and hdr_bytes is None:
                    tried_headers = True
            except Exception as e:  # noqa: BLE001
                log.warning("fetching body for rule evaluation failed: %s", e)
                msg_bytes = None
            continue
        return plan


# =============================================================================================
# RFC 3834 Auto-Reply & Automated Forward Safety Checks
# =============================================================================================

def check_auto_response_eligibility(
    account: Account,
    message: Message,
    raw_headers_or_body: bytes | None,
    *,
    is_auto_reply: bool = True,
    source_folder_special: str | None = None,
) -> tuple[bool, str]:
    """Check RFC 3834 automatic response suppression rules and loop prevention signals."""
    if source_folder_special in ("junk", "trash", "sent", "drafts"):
        return False, f"Suppressed automated send for message in {source_folder_special} folder."

    own = account.own_addresses
    sender_addr = (parseaddr(message.from_addr)[1] or message.from_addr).strip().casefold()
    if not sender_addr or "@" not in sender_addr or sender_addr == "<>":
        return False, "Suppressed: message has no valid reverse-path / sender address."
    if sender_addr in own:
        return False, "Suppressed: message was sent by your own account or alias."
    if is_auto_reply and contacts.automated(sender_addr):
        return False, f"Suppressed automatic reply to automated/system sender '{sender_addr}'."

    if raw_headers_or_body:
        msg = email.message_from_bytes(raw_headers_or_body, policy=policy.default)
        if msg.get("X-Postroom-Rule-Generated"):
            return False, "Suppressed: message was generated by a Postroom mail rule."
        # Automatic replies are addressed to the Reply-To addresses when any
        # are present, so the own-address and automated-sender checks must
        # cover them too, not just From: a message from a stranger whose
        # Reply-To is this account itself, or an automated sender, must not
        # draw an automatic reply to that address.
        reply_to_addrs = {
            (parseaddr(str(v))[1] or "").strip().casefold()
            for v in msg.get_all("Reply-To", [])
        }
        reply_to_addrs.discard("")
        for raddr in sorted(reply_to_addrs):
            if raddr in own:
                return False, ("Suppressed: the reply would go to your own account "
                               "or alias (set as Reply-To).")
            if is_auto_reply and contacts.automated(raddr):
                return False, (f"Suppressed automatic reply: Reply-To '{raddr}' is "
                               "an automated/system sender.")
        xloops = [str(v).strip().casefold() for v in msg.get_all("X-Loop", [])]
        if any(addr in xloops for addr in own):
            return False, "Suppressed: X-Loop header indicates this account already processed the message."
        ctype = (msg.get_content_type() or "").lower()
        if ctype in ("multipart/encrypted", "application/x-microsoft-rpmsg") or \
                (ctype == "application/pkcs7-mime" and (msg.get_param("smime-type") or "").lower() != "signed-data"):
            return False, "Suppressed: encrypted or rights-protected content cannot be forwarded or replied to automatically."
        if ctype == "multipart/report":
            return False, "Suppressed: delivery status notification or read receipt (multipart/report)."

        if is_auto_reply:
            return_path = str(msg.get("Return-Path") or "").strip()
            if return_path in ("<>", "< >"):
                return False, "Suppressed automatic reply: empty Return-Path (<>)."
            auto_sub = str(msg.get("Auto-Submitted") or "").strip().lower()
            if auto_sub and auto_sub != "no":
                return False, f"Suppressed automatic reply: Auto-Submitted is '{auto_sub}'."
            prec = str(msg.get("Precedence") or "").strip().lower()
            if prec in ("bulk", "list", "junk"):
                return False, f"Suppressed automatic reply: Precedence is '{prec}'."
            if msg.get("List-Id") or msg.get("List-Post") or msg.get("List-Unsubscribe"):
                return False, "Suppressed automatic reply to mailing list message."
            x_sup = str(msg.get("X-Auto-Response-Suppress") or "").upper()
            if any(tok in x_sup for tok in ("ALL", "AUTOREPLY", "OOF")):
                return False, f"Suppressed automatic reply: X-Auto-Response-Suppress ({x_sup})."

    return True, ""


def _build_redirect_message(account: Account, raw_original: bytes, recipients: list[str]) -> EmailMessage:
    """Build an honest Resent-* redirect message without forging the original From header."""
    orig = email.message_from_bytes(raw_original, policy=policy.default)
    # Copy headers and payload while prepending Resent-* trace block (RFC 5322 section 3.6.6)
    redirected = email.message_from_bytes(raw_original, policy=policy.default)
    resent_from = formataddr((account.full_name, account.email))
    resent_to = ", ".join(recipients)
    resent_mid = make_msgid(domain=account.email.rpartition("@")[2] or None)
    redirected["Resent-From"] = resent_from
    redirected["Resent-To"] = resent_to
    redirected["Resent-Date"] = formatdate(localtime=True)
    redirected["Resent-Message-ID"] = resent_mid
    redirected["Auto-Submitted"] = "auto-forwarded"
    redirected["X-Loop"] = account.email
    redirected["X-Postroom-Rule-Generated"] = "1"
    return redirected


# =============================================================================================
# Incoming Plan Execution (IMAP + Local Metadata + Alerts + Auto-Send)
# =============================================================================================

@dataclass
class ExecutionOutcome:
    changed: bool = False
    moved_or_deleted: bool = False
    final_folder: str = ""
    final_uid: int = 0
    suppress_standard_notification: bool = False
    actions_succeeded: int = 0
    actions_failed: int = 0
    actions_skipped: int = 0
    actions_uncertain: int = 0
    pending: bool = False
    errors: list[str] = field(default_factory=list)
    custom_alerts_added: int = 0
    desktop_notifications: list[tuple[str, str]] = field(default_factory=list)
    sounds_to_play: list[str] = field(default_factory=list)
    undo_records: list[dict[str, Any]] = field(default_factory=list)


# Action kinds that act on the message *on the server* at its current
# (folder, UID), or fetch its body from there. After a move whose new UID the
# server never reported (no COPYUID) and a search cannot find, these must be
# skipped: running them against the stale UID would act on a different message.
_UID_TRACKED_KINDS = frozenset({
    "copy_to_folder", "move_to_folder", "delete_forever", "print_message",
    "forward_to", "forward_as_attachment", "redirect_to", "reply_with_template",
})


def _find_moved_uid(imap_client: Any, dest: str, message_id: str) -> int:
    """Best-effort new UID of a just-moved message, found by searching the
    destination folder for its Message-ID. 0 when not uniquely identifiable."""
    mid = (message_id or "").strip()
    for ch in ('"', "\\", "\r", "\n"):
        mid = mid.replace(ch, "")
    if not mid or "@" not in mid:
        return 0
    if not mid.startswith("<"):
        mid = f"<{mid}>"
    try:
        hits = imap_client.search_uids(dest, f'HEADER Message-ID "{mid}"'.encode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - resolution is best-effort; caller falls back safely
        return 0
    return int(hits[0]) if len(hits) == 1 else 0


def execute_incoming_plan(
    *,
    account: Account,
    settings: Settings,
    plan: MessageRulePlan,
    rules_cfg: RulesConfigStore,
    rules_state: RulesStateStore,
    imap_client,
    cache_store,
    uidvalidity: int,
    send_fn: Callable[[Account, EmailMessage, list[str]], sending.SendResult] | None = None,
    print_fn: Callable[[str], None] | None = None,
    allow_dangerous: set[str] | None = None,  # None = normal automatic run; set = manual run allowlist
    quiet_hours: bool = False,
    source_folder_special: str | None = None,
    raw_body_cache: list[bytes | None] | None = None,
) -> ExecutionOutcome:
    """Execute a `MessageRulePlan` against real IMAP, SQLite stores, and controlled transports."""
    m = plan.message
    out = ExecutionOutcome(
        final_folder=m.folder,
        final_uid=m.uid,
        suppress_standard_notification=plan.suppress_standard_notification,
        pending=plan.pending_deferral,
    )
    if plan.pending_deferral:
        rules_state.defer_message(account.id, m.folder, uidvalidity, m.uid, plan.unavailable_data)
        for ev in plan.evaluations:
            if ev.status == "pending":
                rules_state.add_history(
                    account=account.id, rule_id=ev.rule_id, rule_name=ev.rule_name,
                    direction=DIRECTION_INCOMING, folder=m.folder, uid=m.uid,
                    message_label=f"{m.sender}: {m.subject}",
                    outcome="pending", explanation=ev.explanation,
                )
        return out

    rules_state.clear_pending(account.id, m.folder, uidvalidity, m.uid)
    if not plan.matched_rules:
        return out

    cur_folder = m.folder
    cur_uid = m.uid
    cats, followup, imp = rules_state.get_message_meta(account.id, cur_folder, cur_uid)
    orig_cats, orig_followup, orig_imp = set(cats), dict(followup), imp
    orig_flags = set(m.flags)
    meta_dirty = False
    protective_copy_failed = False
    lost_track = False
    failed_rule_ids: set[str] = set()

    fp = rules_state.echo_fingerprint(m.message_id, m.subject, m.from_addr, m.size)
    msg_dedup_key = f"{uidvalidity}:{m.uid}:{fp}"

    def _get_raw_body() -> bytes:
        if raw_body_cache and raw_body_cache[0] is not None:
            return raw_body_cache[0]
        cached = cache_store.body(account.id, cur_folder, cur_uid)
        if cached is None:
            cached = imap_client.fetch_body(cur_folder, cur_uid)
            cache_store.save_body(account.id, cur_folder, cur_uid, cached)
        if raw_body_cache is not None:
            raw_body_cache[0] = cached
        return cached

    summaries_by_rule: dict[str, list[str]] = {}
    errors_by_rule: dict[str, list[str]] = {}
    outcomes_by_rule: dict[str, str] = {ev.rule_id: "matched" for ev in plan.matched_rules}

    for pa in plan.planned_actions:
        act = pa.action
        kind = act.kind
        p = act.params

        # Manual run safety gate for dangerous actions
        spec = ACTION_SPECS.get(kind)
        if allow_dangerous is not None and spec and spec.dangerous_in_manual_run and kind not in allow_dangerous:
            out.actions_skipped += 1
            reason = f"Skipped '{spec.label}' (not authorized for this manual run)."
            summaries_by_rule.setdefault(pa.rule_id, []).append(reason)
            if kind == "delete_forever" or (pa.protective and kind == "copy_to_folder"):
                protective_copy_failed = True
            continue

        if pa.rule_id in failed_rule_ids:
            # One failed action abandons only the rest of ITS rule (its later
            # actions may depend on it); other rules still run.
            out.actions_skipped += 1
            summaries_by_rule.setdefault(pa.rule_id, []).append(
                f"Skipped '{spec.label if spec else kind}' in rule '{pa.rule_name}': "
                "an earlier action in that rule failed.")
            continue

        try:
            if lost_track and kind in _UID_TRACKED_KINDS:
                out.actions_skipped += 1
                summaries_by_rule.setdefault(pa.rule_id, []).append(
                    f"Skipped '{spec.label if spec else kind}': the message's new UID in "
                    f"'{cur_folder}' is unknown after its move, so this was not applied "
                    "to a possibly different message.")
                continue
            if kind == "copy_to_folder":
                dest = (p.get("folders") or [p.get("folder")])[0]
                rules_state.record_echo(account.id, dest, fp)
                imap_client.copy(cur_folder, [cur_uid], dest)
                out.changed = True
                out.actions_succeeded += 1
                summaries_by_rule.setdefault(pa.rule_id, []).append(f"Copied to '{dest}'")

            elif kind == "move_to_folder":
                if protective_copy_failed:
                    msg_err = "Aborted move because an earlier protective copy failed; original kept intact."
                    out.actions_skipped += 1
                    errors_by_rule.setdefault(pa.rule_id, []).append(msg_err)
                    continue
                dest = p["folder"]
                rules_state.record_echo(account.id, dest, fp)
                prev_folder, prev_uid = cur_folder, cur_uid
                imap_client.move(cur_folder, [cur_uid], dest)
                cache_store.delete(account.id, cur_folder, [cur_uid])
                new_uid = (getattr(imap_client, "last_copyuid", {}) or {}).get(cur_uid, 0)
                if not new_uid:
                    # The server gave no COPYUID for the move. Find the message
                    # in its new folder by Message-ID before trusting any UID:
                    # the old UID in the new folder is a DIFFERENT message.
                    new_uid = _find_moved_uid(imap_client, dest, m.message_id)
                out.changed = True
                out.moved_or_deleted = True
                out.actions_succeeded += 1
                cur_folder = dest
                out.final_folder = dest
                if new_uid:
                    cur_uid = new_uid
                    out.final_uid = new_uid
                    if meta_dirty or cats or followup or imp:
                        rules_state.set_message_meta(account.id, cur_folder, cur_uid, cats, followup, imp)
                    out.undo_records.append({
                        "kind": "move", "account": account.id,
                        "from_folder": dest, "uid": new_uid, "to_folder": prev_folder,
                    })
                    summaries_by_rule.setdefault(pa.rule_id, []).append(f"Moved to '{dest}'")
                else:
                    # Never fall back to the stale UID: later server actions
                    # would silently hit whatever message now holds it in the
                    # destination folder. Local-only actions still run; the
                    # _UID_TRACKED_KINDS guard skips the rest.
                    cur_uid = 0
                    out.final_uid = 0
                    lost_track = True
                    summaries_by_rule.setdefault(pa.rule_id, []).append(
                        f"Moved to '{dest}', but the server did not report the message's "
                        "new UID there and it could not be found by Message-ID; later "
                        "actions needing the message on the server were skipped rather "
                        "than risk acting on a different message.")

            elif kind == "delete_forever":
                if protective_copy_failed:
                    msg_err = "Aborted permanent delete because a protective copy failed; original kept intact."
                    out.actions_skipped += 1
                    errors_by_rule.setdefault(pa.rule_id, []).append(msg_err)
                    continue
                imap_client.delete_forever(cur_folder, [cur_uid])
                cache_store.delete(account.id, cur_folder, [cur_uid])
                out.changed = True
                out.moved_or_deleted = True
                out.final_folder = ""
                out.actions_succeeded += 1
                summaries_by_rule.setdefault(pa.rule_id, []).append("Permanently deleted on server")
                break  # Terminal!

            elif kind in ("mark_read", "mark_unread"):
                want_seen = (kind == "mark_read")
                if cur_uid:
                    imap_client.set_flags(cur_folder, [cur_uid], "\\Seen", want_seen)
                (m.flags.add if want_seen else m.flags.discard)("\\seen")
                if not out.moved_or_deleted:
                    cache_store.update_flags(account.id, cur_folder, {cur_uid: set(m.flags)})
                out.changed = True
                out.actions_succeeded += 1
                out.undo_records.append({
                    "kind": "flag", "account": account.id, "folder": cur_folder,
                    "uid": cur_uid, "flag": "\\Seen", "on": "\\seen" in orig_flags,
                })
                summaries_by_rule.setdefault(pa.rule_id, []).append("Marked read" if want_seen else "Marked unread")

            elif kind == "set_importance":
                imp = str(p.get("importance") or "normal")
                meta_dirty = True
                out.changed = True
                out.actions_succeeded += 1
                summaries_by_rule.setdefault(pa.rule_id, []).append(f"Importance={imp}")

            elif kind in ("assign_categories", "remove_categories", "clear_categories"):
                if kind == "assign_categories":
                    for c in (p.get("categories") or []):
                        if str(c).strip():
                            cats.add(str(c).strip())
                elif kind == "remove_categories":
                    rem = {str(c).strip().casefold() for c in (p.get("categories") or [])}
                    cats = {c for c in cats if c.casefold() not in rem}
                else:
                    cats.clear()
                meta_dirty = True
                out.changed = True
                out.actions_succeeded += 1
                out.undo_records.append({
                    "kind": "meta", "account": account.id, "folder": cur_folder, "uid": cur_uid,
                    "categories": sorted(orig_cats), "followup": orig_followup, "importance": orig_imp,
                })
                summaries_by_rule.setdefault(pa.rule_id, []).append(f"Categories={sorted(cats)}")

            elif kind in ("add_labels", "remove_labels"):
                lbls = [re.sub(r"[^A-Za-z0-9_.-]", "_", str(x).strip())
                        for x in (p.get("labels") or p.get("categories") or []) if str(x).strip()]
                add = (kind == "add_labels")
                for lb in lbls:
                    if cur_uid:
                        try:
                            imap_client.set_flags(cur_folder, [cur_uid], lb, add)
                        except Exception:  # noqa: BLE001 - server may disallow custom keywords
                            pass
                    if add:
                        cats.add(lb)
                    else:
                        cats.discard(lb)
                meta_dirty = True
                out.changed = True
                out.actions_succeeded += 1
                summaries_by_rule.setdefault(pa.rule_id, []).append(
                    f"{'Added' if add else 'Removed'} labels {', '.join(lbls)}"
                )

            elif kind == "flag_for_followup":
                if cur_uid:
                    imap_client.set_flags(cur_folder, [cur_uid], "\\Flagged", True)
                m.flags.add("\\flagged")
                if not out.moved_or_deleted:
                    cache_store.update_flags(account.id, cur_folder, {cur_uid: set(m.flags)})
                due_ts = compute_followup_due(str(p.get("due_preset") or "no_date"), str(p.get("due_date") or ""))
                rem_ts = compute_followup_due("custom", str(p.get("reminder_date") or "")) if p.get("reminder_date") else 0.0
                act_txt = str(p.get("action_text") or "Follow up")
                followup = {"action": act_txt, "due_ts": due_ts, "reminder_ts": rem_ts, "completed": False}
                meta_dirty = True
                if p.get("create_task") and cur_uid:
                    rules_state.add_followup_task(account.id, cur_folder, cur_uid, m.subject, m.sender, act_txt, due_ts, rem_ts)
                out.changed = True
                out.actions_succeeded += 1
                out.undo_records.append({
                    "kind": "flag", "account": account.id, "folder": cur_folder,
                    "uid": cur_uid, "flag": "\\Flagged", "on": "\\flagged" in orig_flags,
                })
                summaries_by_rule.setdefault(pa.rule_id, []).append(f"Flagged ({act_txt})")

            elif kind == "mark_flag_complete":
                if cur_uid:
                    imap_client.set_flags(cur_folder, [cur_uid], "\\Flagged", False)
                m.flags.discard("\\flagged")
                if not out.moved_or_deleted:
                    cache_store.update_flags(account.id, cur_folder, {cur_uid: set(m.flags)})
                followup["completed"] = True
                meta_dirty = True
                out.changed = True
                out.actions_succeeded += 1
                summaries_by_rule.setdefault(pa.rule_id, []).append("Marked follow-up complete")

            elif kind == "clear_flag":
                if cur_uid:
                    imap_client.set_flags(cur_folder, [cur_uid], "\\Flagged", False)
                m.flags.discard("\\flagged")
                if not out.moved_or_deleted:
                    cache_store.update_flags(account.id, cur_folder, {cur_uid: set(m.flags)})
                followup = {}
                meta_dirty = True
                out.changed = True
                out.actions_succeeded += 1
                summaries_by_rule.setdefault(pa.rule_id, []).append("Cleared flag")

            elif kind == "play_sound":
                snd_path = str(p.get("sound_path") or "").strip()
                if snd_path:
                    err = sounds.validate_sound_file(snd_path)
                    if err:
                        raise RuntimeError(err)
                if not quiet_hours:
                    out.sounds_to_play.append(snd_path)
                out.actions_succeeded += 1
                summaries_by_rule.setdefault(pa.rule_id, []).append(
                    "Suppressed sound during quiet hours" if quiet_hours else f"Sound queued ({snd_path or 'chime'})"
                )

            elif kind == "desktop_notification":
                custom = str(p.get("text") or "").strip()
                if settings.new_mail_announce:
                    summary = f"{account.name}: {custom or pa.rule_name}"
                    body = f"From {m.sender}: {m.subject or '(no subject)'}"
                else:
                    # Privacy setting: omit sender/subject when announcements are off
                    summary = f"{account.name}: New matching mail"
                    body = custom or f"Matched rule '{pa.rule_name}'"
                out.desktop_notifications.append((summary, body))
                out.actions_succeeded += 1
                summaries_by_rule.setdefault(pa.rule_id, []).append("Desktop notification queued")

            elif kind == "custom_alert":
                txt = str(p.get("text") or f"Matched rule '{pa.rule_name}'")
                shown_sender = m.sender if settings.new_mail_announce else "(hidden by privacy setting)"
                shown_subj = (m.subject or "(no subject)") if settings.new_mail_announce else "(hidden by privacy setting)"
                rules_state.add_alert(
                    account.id, account.name, cur_folder, cur_uid, uidvalidity,
                    shown_sender, shown_subj, pa.rule_id, pa.rule_name, txt,
                )
                out.custom_alerts_added += 1
                out.actions_succeeded += 1
                summaries_by_rule.setdefault(pa.rule_id, []).append(f"Added New Item Alert: '{txt}'")

            elif kind == "suppress_notification":
                out.suppress_standard_notification = True
                out.actions_succeeded += 1
                summaries_by_rule.setdefault(pa.rule_id, []).append("Suppressed standard notification")

            elif kind == "print_message":
                if rules_state.already_printed(account.id, pa.rule_id, msg_dedup_key):
                    out.actions_skipped += 1
                    summaries_by_rule.setdefault(pa.rule_id, []).append("Skipped duplicate print job")
                    continue
                raw = _get_raw_body()
                pm = mime.parse(raw, prefer_html=False)
                # Safe plain text only; NEVER open or print attachments!
                safe_text = (
                    f"Account: {account.name} <{account.email}>\n"
                    f"From: {pm.from_}\nTo: {pm.to}\nDate: {pm.date}\nSubject: {pm.subject}\n\n"
                    f"{pm.text}\n"
                )
                if print_fn is not None:
                    print_fn(safe_text)
                else:
                    lp = shutil.which("lp") or shutil.which("lpr")
                    if not lp:
                        raise RuntimeError("No system print command (lp or lpr) is configured.")
                    subprocess.run([lp], input=safe_text.encode("utf-8"), timeout=30, check=True,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                rules_state.mark_printed(account.id, pa.rule_id, msg_dedup_key)
                out.actions_succeeded += 1
                summaries_by_rule.setdefault(pa.rule_id, []).append("Printed message text safely")

            elif kind in ("forward_to", "forward_as_attachment", "redirect_to", "reply_with_template"):
                raw = _get_raw_body()
                is_reply = (kind == "reply_with_template")
                eligible, why_not = check_auto_response_eligibility(
                    account, m, raw, is_auto_reply=is_reply, source_folder_special=source_folder_special,
                )
                if not eligible:
                    out.actions_skipped += 1
                    summaries_by_rule.setdefault(pa.rule_id, []).append(why_not)
                    continue

                sender_addr = (parseaddr(m.from_addr)[1] or m.from_addr).strip().casefold()
                allowed, why_rate = rules_state.can_send_automated(
                    account.id, pa.rule_id, msg_dedup_key,
                    sender_addr=sender_addr if is_reply else "",
                    cooldown_seconds=86400.0 if is_reply else 0.0,
                )
                if not allowed:
                    out.actions_skipped += 1
                    summaries_by_rule.setdefault(pa.rule_id, []).append(f"Suppressed: {why_rate}")
                    continue

                if send_fn is None:
                    raise RuntimeError("Sending transport is unavailable.")

                pm = mime.parse(raw, prefer_html=False)
                if kind == "reply_with_template":
                    tid = str(p.get("template_id") or "")
                    tmpl = next((t for t in rules_cfg.templates if t.id == tid), None)
                    if tmpl is None:
                        raise RuntimeError(f"Reply template '{tid}' is missing.")
                    reply_to_addrs = [a for _, a in getaddresses([pm.reply_to or pm.from_]) if a]
                    if not reply_to_addrs:
                        raise RuntimeError("Message has no valid reply address.")
                    subj = tmpl.subject.strip() or sending._prefixed("Re:", pm.subject)
                    draft = sending.Draft(
                        to=", ".join(reply_to_addrs),
                        subject=subj,
                        body=tmpl.body,
                        in_reply_to=pm.message_id,
                        references=" ".join(x for x in (pm.references, pm.message_id) if x),
                        rule_generated=True,
                        extra_headers={
                            "Auto-Submitted": "auto-replied",
                            "X-Auto-Response-Suppress": "All",
                            "Precedence": "bulk",
                            "X-Loop": account.email,
                            "X-Postroom-Rule-Generated": "1",
                        },
                    )
                    out_msg = sending.build(account, draft)
                    envelope_recips = reply_to_addrs
                elif kind == "redirect_to":
                    envelope_recips = [str(r).strip() for r in (p.get("recipients") or []) if str(r).strip()]
                    out_msg = _build_redirect_message(account, raw, envelope_recips)
                elif kind == "forward_as_attachment":
                    envelope_recips = [str(r).strip() for r in (p.get("recipients") or []) if str(r).strip()]
                    att_name = mime.safe_filename((pm.subject or "message") + ".eml", "message.eml")
                    draft = sending.Draft(
                        to=", ".join(envelope_recips),
                        subject=sending._prefixed("Fwd:", pm.subject),
                        body=f"Forwarded message attached ({pm.subject or 'no subject'}).\n",
                        attachments=[mime.Attachment(att_name, "message/rfc822", raw)],
                        rule_generated=True,
                        extra_headers={
                            "Auto-Submitted": "auto-forwarded",
                            "X-Loop": account.email,
                            "X-Postroom-Rule-Generated": "1",
                        },
                    )
                    out_msg = sending.build(account, draft)
                else:  # forward_to
                    envelope_recips = [str(r).strip() for r in (p.get("recipients") or []) if str(r).strip()]
                    fwd_draft = sending.forward(pm)
                    fwd_draft.to = ", ".join(envelope_recips)
                    fwd_draft.rule_generated = True
                    fwd_draft.extra_headers = {
                        "Auto-Submitted": "auto-forwarded",
                        "X-Loop": account.email,
                        "X-Postroom-Rule-Generated": "1",
                    }
                    out_msg = sending.build(account, fwd_draft)

                try:
                    send_fn(account, out_msg, envelope_recips)
                except sending.DeliveryUncertain as ue:
                    # Durable suppression: NEVER auto-retry an uncertain send!
                    rules_state.record_automated_send(
                        account.id, pa.rule_id, msg_dedup_key, "uncertain",
                        sender_addr=sender_addr if is_reply else "",
                    )
                    out.actions_uncertain += 1
                    outcomes_by_rule[pa.rule_id] = "uncertain"
                    errors_by_rule.setdefault(pa.rule_id, []).append(str(ue))
                    continue

                rules_state.record_automated_send(
                    account.id, pa.rule_id, msg_dedup_key, "sent",
                    sender_addr=sender_addr if is_reply else "",
                )
                out.actions_succeeded += 1
                summaries_by_rule.setdefault(pa.rule_id, []).append(
                    f"{ACTION_SPECS[kind].label} ({', '.join(envelope_recips)})"
                )

        except Exception as e:  # noqa: BLE001
            log.warning("rule '%s' action '%s' failed: %s", pa.rule_name, kind, e)
            if pa.protective and kind == "copy_to_folder":
                protective_copy_failed = True
            out.actions_failed += 1
            err_txt = str(e)
            out.errors.append(f"{pa.rule_name}: {err_txt}")
            errors_by_rule.setdefault(pa.rule_id, []).append(err_txt)
            outcomes_by_rule[pa.rule_id] = "failed"
            # A failed action abandons only the remaining actions of ITS OWN
            # rule (they may depend on it); other rules' actions still run.
            failed_rule_ids.add(pa.rule_id)

    if meta_dirty and out.final_folder and cur_uid:
        rules_state.set_message_meta(account.id, cur_folder, cur_uid, cats, followup, imp)

    # Record per-rule statistics and Activity History
    for ev in plan.matched_rules:
        rid = ev.rule_id
        errs = errors_by_rule.get(rid, [])
        acts_done = summaries_by_rule.get(rid, [])
        outcome_str = outcomes_by_rule.get(rid, "matched")
        if errs and acts_done:
            outcome_str = "partial"
        rules_state.record_rule_match(rid, error="; ".join(errs) if errs else "")
        rules_state.add_history(
            account=account.id,
            rule_id=rid,
            rule_name=ev.rule_name,
            direction=DIRECTION_INCOMING,
            folder=out.final_folder or m.folder,
            uid=cur_uid or m.uid,
            message_label=f"{m.sender}: {m.subject or '(no subject)'}",
            outcome=outcome_str,
            explanation="; ".join(errs) if errs else ev.explanation,
            actions_summary="; ".join(acts_done + [c for c in plan.skipped_conflicts if f"'{ev.rule_name}'" in c]),
            undo=out.undo_records[-1] if (out.undo_records and not errs) else None,
        )
    return out


# =============================================================================================
# Outgoing Mail Rule Planning & Outbox Scheduling
# =============================================================================================

@dataclass
class OutgoingRulePlan:
    evaluations: list[RuleEvalResult] = field(default_factory=list)
    added_cc: list[str] = field(default_factory=list)
    added_bcc: list[str] = field(default_factory=list)
    importance: str = ""
    sensitivity: str = ""
    request_delivery_receipt: bool = False
    request_read_receipt: bool = False
    categories: list[str] = field(default_factory=list)
    clear_categories: bool = False
    follow_up: dict[str, Any] = field(default_factory=dict)
    copy_sent_folders: list[str] = field(default_factory=list)
    delay_minutes: int = 0
    matched_rule_names: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    blocking_error: str = ""

    @property
    def needs_disclosure(self) -> bool:
        return bool(self.added_cc or self.added_bcc or self.delay_minutes > 0)

    def disclosure_text(self) -> str:
        parts: list[str] = []
        if self.added_cc:
            parts.append(f"Added Cc: {', '.join(self.added_cc)}")
        if self.added_bcc:
            parts.append(f"Added Bcc: {', '.join(self.added_bcc)}")
        if self.delay_minutes > 0:
            parts.append(
                f"Delayed delivery: {self.delay_minutes} minute(s) in local Outbox "
                "(Postroom must remain open to send at the scheduled time)"
            )
        if self.copy_sent_folders:
            parts.append(f"Copy after send to: {', '.join(self.copy_sent_folders)}")
        return ". ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "added_cc": self.added_cc,
            "added_bcc": self.added_bcc,
            "importance": self.importance,
            "sensitivity": self.sensitivity,
            "request_delivery_receipt": self.request_delivery_receipt,
            "request_read_receipt": self.request_read_receipt,
            "categories": self.categories,
            "clear_categories": self.clear_categories,
            "follow_up": self.follow_up,
            "copy_sent_folders": self.copy_sent_folders,
            "delay_minutes": self.delay_minutes,
            "matched_rule_names": self.matched_rule_names,
        }


def plan_outgoing_rules(
    *,
    account: Account,
    draft: sending.Draft,
    rules: list[Rule],
    folders: list[Folder] | None = None,
    known_contacts: dict[str, str] | None = None,
    contact_groups: dict[str, ContactGroup] | None = None,
    current_machine_id: str = "",
    now_ts: float | None = None,
) -> OutgoingRulePlan:
    """Compute ONE deterministic outgoing rule plan at actual Send time."""
    out = OutgoingRulePlan()
    if draft.rule_generated:
        return out  # Never recursively reprocess rule-generated sends!

    out_rules = [r for r in rules if r.direction == DIRECTION_OUTGOING and r.account_id == account.id and r.enabled]
    if not out_rules:
        return out

    # Build synthetic Message + RFC822 bytes so body, attachments, importance, recipients all evaluate faithfully
    built = sending.build(account, draft)
    raw_bytes = built.as_bytes()
    syn_msg = Message(
        account_id=account.id,
        folder="OUTBOX",
        uid=0,
        subject=draft.subject,
        from_name=account.full_name,
        from_addr=account.email,
        to=draft.to,
        cc=draft.cc,
        date_ts=now_ts if now_ts is not None else time.time(),
        size=len(raw_bytes),
        has_attachment=bool(draft.attachments),
        message_id=draft.message_id,
        in_reply_to=draft.in_reply_to,
        references=draft.references,
    )

    msg_plan = plan_message_rules(
        account=account,
        message=syn_msg,
        rules=out_rules,
        direction=DIRECTION_OUTGOING,
        folders=folders,
        known_contacts=known_contacts,
        contact_groups=contact_groups,
        initial_categories=set(draft.categories),
        current_machine_id=current_machine_id,
        raw_message=raw_bytes,
        now_ts=now_ts,
        bcc_header=draft.bcc,
        sending_identity=account.email,
    )
    out.evaluations = msg_plan.evaluations
    if msg_plan.pending_deferral:
        out.blocking_error = (
            "An outgoing mail rule could not be evaluated ("
            + ", ".join(sorted(msg_plan.unavailable_data))
            + "). Review your outgoing rules before sending."
        )
        return out

    out.matched_rule_names = [e.rule_name for e in msg_plan.matched_rules]
    valid_folders = {f.path for f in (folders or []) if f.selectable}
    existing_to_cc = {a.casefold() for _, a in getaddresses([draft.to, draft.cc]) if a}
    existing_bcc = {a.casefold() for _, a in getaddresses([draft.bcc]) if a}
    cats = list(draft.categories)

    # Competing delay rules: use the LONGEST applicable delay among matched rules before any Stop!
    delays: list[int] = []

    for pa in msg_plan.planned_actions:
        kind = pa.action.kind
        p = pa.action.params
        if kind == "add_cc":
            for r in (p.get("recipients") or []):
                for _, addr in getaddresses([r]):
                    if addr and addr.casefold() not in existing_to_cc and addr.casefold() not in {x.casefold() for x in out.added_cc}:
                        out.added_cc.append(addr)
        elif kind == "add_bcc":
            for r in (p.get("recipients") or []):
                for _, addr in getaddresses([r]):
                    if addr and addr.casefold() not in existing_bcc and addr.casefold() not in {x.casefold() for x in out.added_bcc}:
                        out.added_bcc.append(addr)
        elif kind == "request_delivery_receipt":
            out.request_delivery_receipt = True
        elif kind == "request_read_receipt":
            out.request_read_receipt = True
        elif kind == "set_importance":
            out.importance = str(p.get("importance") or "normal")
        elif kind == "set_sensitivity":
            out.sensitivity = str(p.get("sensitivity") or "normal")
        elif kind == "assign_categories":
            for c in (p.get("categories") or []):
                if str(c).strip() and str(c).strip() not in cats:
                    cats.append(str(c).strip())
        elif kind == "remove_categories":
            rem = {str(c).strip().casefold() for c in (p.get("categories") or [])}
            cats = [c for c in cats if c.casefold() not in rem]
        elif kind == "clear_categories":
            cats = []
            out.clear_categories = True
        elif kind == "flag_for_followup":
            out.follow_up = dict(p)
        elif kind == "copy_sent_to_folder":
            dest = str(p.get("folder") or "").strip()
            if valid_folders and dest not in valid_folders:
                out.blocking_error = (
                    f"Outgoing rule '{pa.rule_name}' copies sent mail to missing folder '{dest}'. "
                    "Repair or disable the rule before sending."
                )
                return out
            if dest and dest not in out.copy_sent_folders:
                out.copy_sent_folders.append(dest)
        elif kind == "delay_delivery":
            mins = int(p.get("minutes") or 0)
            if 1 <= mins <= 120:
                delays.append(mins)

    out.categories = cats
    if delays:
        if len(delays) > 1:
            out.warnings.append(
                f"Multiple delay rules matched ({', '.join(str(d) for d in delays)} min); "
                f"using longest delay of {max(delays)} minutes."
            )
        out.delay_minutes = max(delays)
    return out


def apply_outgoing_plan_to_draft(draft: sending.Draft, plan: OutgoingRulePlan) -> sending.Draft:
    """Apply pre-submission outgoing rule mutations idempotently to `draft`."""
    if draft.rule_plan_applied:
        return draft
    updated = replace(draft)
    if plan.added_cc:
        cur_cc = [x.strip() for x in ([updated.cc] if updated.cc.strip() else [])]
        existing = {a.casefold() for _, a in getaddresses([updated.to, updated.cc]) if a}
        for addr in plan.added_cc:
            if addr.casefold() not in existing:
                cur_cc.append(addr)
                existing.add(addr.casefold())
        updated.cc = ", ".join(cur_cc)
    if plan.added_bcc:
        cur_bcc = [x.strip() for x in ([updated.bcc] if updated.bcc.strip() else [])]
        existing_b = {a.casefold() for _, a in getaddresses([updated.bcc]) if a}
        for addr in plan.added_bcc:
            if addr.casefold() not in existing_b:
                cur_bcc.append(addr)
                existing_b.add(addr.casefold())
        updated.bcc = ", ".join(cur_bcc)
    if plan.importance:
        updated.importance = plan.importance
    if plan.sensitivity:
        updated.sensitivity = plan.sensitivity
    if plan.request_delivery_receipt:
        updated.request_delivery_receipt = True
    if plan.request_read_receipt:
        updated.request_read_receipt = True
    if plan.clear_categories or plan.categories:
        updated.categories = list(plan.categories)
    if plan.copy_sent_folders:
        merged = list(updated.copy_sent_folders)
        for f in plan.copy_sent_folders:
            if f not in merged:
                merged.append(f)
        updated.copy_sent_folders = merged
    updated.rule_plan_applied = True
    return updated


# =============================================================================================
# Manual Run ("Run Rules Now"), Dry-Run Preview, Explain, Retry, and Undo
# =============================================================================================

@dataclass
class ManualRunItem:
    message: Message
    plan: MessageRulePlan
    executed: ExecutionOutcome | None = None


@dataclass
class ManualRunReport:
    preview: bool
    cancelled: bool = False
    stale_warning: str = ""
    messages_scanned: int = 0
    messages_matched: int = 0
    messages_changed: int = 0
    messages_skipped: int = 0
    messages_pending: int = 0
    messages_failed: int = 0
    messages_uncertain: int = 0
    actions_planned: int = 0
    actions_succeeded: int = 0
    actions_skipped: int = 0
    actions_failed: int = 0
    actions_uncertain: int = 0
    items: list[ManualRunItem] = field(default_factory=list)
    failed_items: list[ManualRunItem] = field(default_factory=list)
    undo_records: list[dict[str, Any]] = field(default_factory=list)

    def summary_text(self) -> str:
        mode = "Preview (no changes made)" if self.preview else ("Cancelled run" if self.cancelled else "Completed run")
        lines = [
            f"{mode}: scanned {self.messages_scanned} message(s), matched {self.messages_matched}.",
        ]
        if self.preview:
            lines.append(
                f"Planned actions: {self.actions_planned}, skipped conflicts: {self.actions_skipped}, "
                f"unevaluable/pending messages: {self.messages_pending}."
            )
        else:
            lines.append(
                f"Messages changed: {self.messages_changed}, skipped: {self.messages_skipped}, "
                f"pending: {self.messages_pending}, failed: {self.messages_failed}, uncertain: {self.messages_uncertain}."
            )
            lines.append(
                f"Action totals — succeeded: {self.actions_succeeded}, skipped: {self.actions_skipped}, "
                f"failed: {self.actions_failed}, uncertain: {self.actions_uncertain}."
            )
        if self.stale_warning:
            lines.append(self.stale_warning)
        return " ".join(lines)


def collect_manual_candidates(
    *,
    account: Account,
    folders: list[Folder],
    target_folder: str,
    include_subfolders: bool,
    read_filter: str,  # "all" | "read" | "unread"
    since_date: str = "",
    before_date: str = "",
    selected_messages: list[Message] | None = None,
    list_folder_messages_fn: Callable[[str], list[Message]],
) -> list[Message]:
    """Freeze a candidate set of messages before preview or manual execution."""
    if selected_messages is not None:
        candidates = [replace(m, flags=set(m.flags)) for m in selected_messages]
    else:
        delim = next((f.delimiter for f in folders if f.path == target_folder and f.delimiter), "/") or "/"
        folder_paths = [target_folder]
        if include_subfolders:
            prefix = target_folder + delim
            for f in folders:
                if f.selectable and f.path.startswith(prefix) and f.path not in folder_paths:
                    folder_paths.append(f.path)
        candidates = []
        for fp in folder_paths:
            for m in list_folder_messages_fn(fp):
                candidates.append(replace(m, flags=set(m.flags)))

    # Never run outgoing or recipient-modifying resend operations on Sent folder history!
    out: list[Message] = []
    tz = datetime.now().astimezone().tzinfo
    since_ts = None
    before_ts = None
    if since_date.strip():
        d = datetime.strptime(since_date.strip(), "%Y-%m-%d")
        since_ts = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz).timestamp()
    if before_date.strip():
        d = datetime.strptime(before_date.strip(), "%Y-%m-%d") + timedelta(days=1)
        before_ts = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz).timestamp()

    seen_keys: set[tuple[str, str, int]] = set()
    for m in candidates:
        if m.key in seen_keys:
            continue
        seen_keys.add(m.key)
        if read_filter == "read" and not m.seen:
            continue
        if read_filter == "unread" and m.seen:
            continue
        if since_ts is not None and m.date_ts < since_ts:
            continue
        if before_ts is not None and m.date_ts >= before_ts:
            continue
        out.append(m)
    return out


def run_rules_on_messages(
    *,
    account: Account,
    settings: Settings,
    selected_rules: list[Rule],
    candidates: list[Message],
    folders: list[Folder],
    rules_cfg: RulesConfigStore,
    rules_state: RulesStateStore,
    cache_store,
    imap_client=None,
    send_fn=None,
    print_fn=None,
    preview: bool = True,
    allow_dangerous: set[str] | None = None,
    permit_network_fetch_in_preview: bool = True,
    expected_revisions: dict[str, int] | None = None,
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> ManualRunReport:
    """Preview or execute `selected_rules` against a frozen `candidates` list.

    - Never mutates `rule.enabled` (disabled valid rules can be tested/run once!).
    - In `preview=True`, performs ZERO writes to IMAP, cache flags, rules_state, Outbox,
      sounds, notifications, or SMTP.
    """
    report = ManualRunReport(preview=preview)

    # Check if rules changed materially since preview before committing
    if not preview and expected_revisions:
        for r in selected_rules:
            cur = rules_cfg.get_rule(r.id)
            if cur is not None and expected_revisions.get(r.id) not in (None, cur.revision):
                report.stale_warning = (
                    f"Rule '{r.name}' was edited after preview. Re-run preview to review updated actions."
                )
                report.cancelled = True
                return report

    # Build known contacts & groups once for the entire batch
    known_contacts: dict[str, str] = {}
    with cache_store.lock:
        for email_addr, source in cache_store.db.execute("SELECT email, source FROM contacts").fetchall():
            known_contacts[str(email_addr).casefold()] = str(source)
    groups = {g.id: g for g in rules_cfg.groups}
    dangerous_allow = set(allow_dangerous or set())

    total = len(candidates)
    for idx, m in enumerate(candidates, 1):
        if cancel_event is not None and cancel_event.is_set():
            report.cancelled = True
            break
        if progress_cb is not None:
            progress_cb(idx, total)

        report.messages_scanned += 1
        cats, fup, _imp = rules_state.get_message_meta(account.id, m.folder, m.uid)
        cached_body = cache_store.body(account.id, m.folder, m.uid)
        raw_holder: list[bytes | None] = [cached_body]
        hdr_holder: list[bytes | None] = [None]

        def _fetch_hdr(msg=m, hh=hdr_holder):
            if hh[0] is not None:
                return hh[0]
            if imap_client is None or (preview and not permit_network_fetch_in_preview):
                return None
            hh[0] = imap_client.fetch_full_headers(msg.folder, msg.uid)
            return hh[0]

        def _fetch_body(msg=m, rh=raw_holder):
            if rh[0] is not None:
                return rh[0]
            if imap_client is None or (preview and not permit_network_fetch_in_preview):
                return None
            # BODY.PEEK[] never marks the message as read!
            rh[0] = imap_client.fetch_body(msg.folder, msg.uid)
            if not preview:
                cache_store.save_body(account.id, msg.folder, msg.uid, rh[0])
            return rh[0]

        plan = plan_message_rules(
            account=account,
            message=m,
            rules=selected_rules,
            direction=DIRECTION_INCOMING,
            folders=folders,
            known_contacts=known_contacts,
            contact_groups=groups,
            initial_categories=cats,
            initial_followup=fup,
            current_machine_id=rules_cfg.machine_id,
            raw_message=cached_body,
            fetch_headers_fn=_fetch_hdr,
            fetch_body_fn=_fetch_body,
            ignore_enabled=True,  # Manual selection is independent of automatic enablement!
        )

        item = ManualRunItem(message=m, plan=plan)
        report.items.append(item)
        report.actions_planned += len(plan.planned_actions)

        if plan.pending_deferral:
            report.messages_pending += 1
            continue
        if not plan.matched_rules:
            report.messages_skipped += 1
            continue

        report.messages_matched += 1
        if preview:
            report.actions_skipped += len(plan.skipped_conflicts)
            continue

        uv = cache_store.uidvalidity(account.id, m.folder) or 1
        f_special = next((f.special for f in folders if f.path == m.folder), None)
        outcome = execute_incoming_plan(
            account=account,
            settings=settings,
            plan=plan,
            rules_cfg=rules_cfg,
            rules_state=rules_state,
            imap_client=imap_client,
            cache_store=cache_store,
            uidvalidity=uv,
            send_fn=send_fn,
            print_fn=print_fn,
            allow_dangerous=dangerous_allow,
            quiet_hours=background.do_not_disturb(None),
            source_folder_special=f_special,
            raw_body_cache=raw_holder,
        )
        item.executed = outcome
        report.actions_succeeded += outcome.actions_succeeded
        report.actions_skipped += outcome.actions_skipped + len(plan.skipped_conflicts)
        report.actions_failed += outcome.actions_failed
        report.actions_uncertain += outcome.actions_uncertain
        report.undo_records.extend(outcome.undo_records)
        if outcome.actions_uncertain:
            report.messages_uncertain += 1
        elif outcome.actions_failed:
            report.messages_failed += 1
            report.failed_items.append(item)
        elif outcome.changed or outcome.actions_succeeded:
            report.messages_changed += 1
        else:
            report.messages_skipped += 1

    return report


def undo_execution_records(records: list[dict[str, Any]], imap_client, cache_store,
                           rules_state: RulesStateStore) -> tuple[int, list[str]]:
    """Undo reversible actions (flag changes, category/follow-up metadata, COPYUID-tracked moves)."""
    undone = 0
    errors: list[str] = []
    for rec in reversed(records):
        kind = rec.get("kind")
        try:
            if kind == "flag" and rec.get("uid"):
                imap_client.set_flags(rec["folder"], [rec["uid"]], rec["flag"], bool(rec["on"]))
                undone += 1
            elif kind == "meta" and rec.get("uid"):
                rules_state.set_message_meta(
                    rec["account"], rec["folder"], rec["uid"],
                    set(rec.get("categories") or []), dict(rec.get("followup") or {}),
                    str(rec.get("importance") or ""),
                )
                undone += 1
            elif kind == "move" and rec.get("uid"):
                imap_client.move(rec["from_folder"], [rec["uid"]], rec["to_folder"])
                cache_store.delete(rec["account"], rec["from_folder"], [rec["uid"]])
                undone += 1
        except Exception as e:  # noqa: BLE001
            errors.append(f"Undo {kind} failed: {e}")
    return undone, errors


def explain_message_rules(
    *,
    account: Account,
    message: Message,
    rules_cfg: RulesConfigStore,
    rules_state: RulesStateStore,
    cache_store,
    folders: list[Folder],
    raw_message: bytes | None = None,
) -> tuple[list[dict[str, Any]], MessageRulePlan]:
    """Return (recorded actual history for this message, dry-run evaluation of today's rules)."""
    recorded = rules_state.search_history(account=account.id, folder=message.folder, uid=message.uid, limit=50)
    if not recorded and message.subject:
        # Message may have been moved from Inbox into its current folder!
        all_acct = rules_state.search_history(account=account.id, uid=message.uid, limit=25)
        recorded = all_acct
    known_contacts: dict[str, str] = {}
    with cache_store.lock:
        for email_addr, source in cache_store.db.execute("SELECT email, source FROM contacts").fetchall():
            known_contacts[str(email_addr).casefold()] = str(source)
    cats, fup, _imp = rules_state.get_message_meta(account.id, message.folder, message.uid)
    raw = raw_message if raw_message is not None else cache_store.body(account.id, message.folder, message.uid)
    rules = rules_cfg.rules_for(account.id, DIRECTION_INCOMING)
    plan = plan_message_rules(
        account=account,
        message=message,
        rules=rules,
        direction=DIRECTION_INCOMING,
        folders=folders,
        known_contacts=known_contacts,
        contact_groups={g.id: g for g in rules_cfg.groups},
        initial_categories=cats,
        initial_followup=fup,
        current_machine_id=rules_cfg.machine_id,
        raw_message=raw,
    )
    return recorded, plan


# =============================================================================================
# Versioned UTF-8 JSON Import / Export and Classic Outlook .rwz Detection
# =============================================================================================

RWZ_MIGRATION_CHECKLIST = (
    "Classic Microsoft Outlook .rwz files use a proprietary binary format without a public specification, "
    "and Postroom never renames JSON files to .rwz or guesses binary rule meanings.\n\n"
    "Manual Migration Checklist from Classic Outlook:\n"
    "1. In classic Outlook for Windows, open File -> Manage Rules & Alerts.\n"
    "2. Review each active rule's Rule Description box at the bottom of Rules and Alerts.\n"
    "3. Note any Exchange server-side rules that already run on Microsoft 365 / Exchange (avoid duplicating them locally).\n"
    "4. Recreate local organization, follow-up flag, alert, or outgoing delay rules in Postroom using Tools/Message -> Rules -> Manage Rules and Alerts -> New.\n"
    "5. Use 'Test Rule' or 'Run Rules Now' (Preview mode) on a folder before enabling automatic actions."
)


@dataclass
class ExportBundle:
    json_text: str
    personal_addresses: list[str]
    template_names: list[str]
    rule_count: int


def export_rules_json(
    rules: list[Rule],
    templates: list[ReplyTemplate] | None = None,
    groups: list[ContactGroup] | None = None,
) -> ExportBundle:
    """Export selected or all rules to versioned UTF-8 JSON without credentials, tokens, bodies, or history."""
    personal_addrs: set[str] = set()
    used_template_ids: set[str] = set()
    used_group_ids: set[str] = set()

    clean_rules: list[dict[str, Any]] = []
    for idx, r in enumerate(sorted(rules, key=lambda x: (x.direction, x.priority)), 1):
        rc = r.clone()
        rc.provider_etag = ""  # Never export session/provider state tokens
        for c in rc.conditions.leaf_conditions() + rc.exceptions.leaf_conditions():
            for v in c.values:
                if "@" in v:
                    personal_addrs.add(v.strip())
                if v.lower().startswith("group:"):
                    used_group_ids.add(v[6:].strip())
        for a in rc.actions:
            for rec in (a.params.get("recipients") or []):
                if "@" in str(rec):
                    personal_addrs.add(str(rec).strip())
            if a.kind == "reply_with_template" and a.params.get("template_id"):
                used_template_ids.add(str(a.params["template_id"]))
        clean_rules.append(rc.to_dict())

    exp_templates = [t for t in (templates or []) if t.id in used_template_ids]
    exp_groups = [g for g in (groups or []) if g.id in used_group_ids or g.name in used_group_ids]
    for g in exp_groups:
        for m in g.members:
            if "@" in m:
                personal_addrs.add(m.strip())

    payload = {
        "format": "postroom-mail-rules",
        "version": SCHEMA_VERSION,
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "rules": clean_rules,
        "templates": [t.to_dict() for t in exp_templates],
        "groups": [g.to_dict() for g in exp_groups],
    }
    return ExportBundle(
        json_text=json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        personal_addresses=sorted(personal_addrs),
        template_names=[t.name for t in exp_templates],
        rule_count=len(clean_rules),
    )


@dataclass
class ImportPreview:
    is_rwz: bool = False
    rwz_message: str = ""
    rules: list[Rule] = field(default_factory=list)
    templates: list[ReplyTemplate] = field(default_factory=list)
    groups: list[ContactGroup] = field(default_factory=list)
    duplicate_names: list[str] = field(default_factory=list)
    unresolved_warnings: list[str] = field(default_factory=list)
    unsupported_warnings: list[str] = field(default_factory=list)


def preview_import_data(
    raw_data: bytes,
    *,
    filename: str = "",
    target_account: Account,
    target_folders: list[Folder],
    existing_rules: list[Rule],
    existing_templates: list[ReplyTemplate],
    existing_groups: list[ContactGroup],
) -> ImportPreview:
    """Validate untrusted import bytes, detect .rwz files honestly, and build an import preview.

    All imported rules are placed in `enabled = False` state pending user review.
    """
    if len(raw_data) > 5 * 1024 * 1024:
        raise ValueError("Import file exceeds 5 MB safety limit.")
    if filename.lower().endswith(".rwz") or raw_data[:4] in (b"\x00\x00\x00\x00", b"\xd0\xcf\x11\xe0") or b"\x00" in raw_data[:128]:
        return ImportPreview(is_rwz=True, rwz_message=RWZ_MIGRATION_CHECKLIST)

    try:
        text = raw_data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ValueError("Import file must be valid UTF-8 JSON.") from e

    try:
        data = json.loads(text)
    except ValueError as e:
        raise ValueError(f"Invalid JSON syntax: {e}") from e
    if not isinstance(data, dict):
        raise ValueError("Import file root must be a JSON object.")
    fmt = data.get("format")
    if fmt is not None and fmt != "postroom-mail-rules":
        raise ValueError(f"Unsupported rule export format: {fmt!r}.")
    ver = int(data.get("version") or 1)
    if ver > SCHEMA_VERSION:
        raise ValueError(f"Rule file version {ver} requires a newer version of Postroom.")

    raw_rules = data.get("rules")
    if not isinstance(raw_rules, list) or len(raw_rules) > MAX_RULES_IMPORT:
        raise ValueError("Import file must contain a bounded 'rules' list.")

    preview = ImportPreview()
    for t_raw in (data.get("templates") or [])[:200]:
        preview.templates.append(ReplyTemplate.from_dict(t_raw))
    for g_raw in (data.get("groups") or [])[:200]:
        preview.groups.append(ContactGroup.from_dict(g_raw))

    known_tids = {t.id for t in existing_templates} | {t.id for t in preview.templates}
    known_gids = ({g.id for g in existing_groups} | {g.name for g in existing_groups}
                  | {g.id for g in preview.groups} | {g.name for g in preview.groups})
    existing_names = {r.name.casefold() for r in existing_rules if r.account_id == target_account.id}

    for r_raw in raw_rules:
        parsed = Rule.from_dict(r_raw)
        mapped = provider_rules.copy_rule_to_account(
            parsed, None, target_account, [], target_folders, known_tids, known_gids,
        )
        imported = mapped.rule
        # Imported rules MUST always start disabled pending review!
        imported.enabled = False
        if imported.name.casefold() in existing_names:
            preview.duplicate_names.append(imported.name)
        for u in mapped.unresolved:
            preview.unresolved_warnings.append(f"{imported.name}: {u}")
        for a in imported.actions:
            if a.disabled_legacy_reason:
                preview.unsupported_warnings.append(f"{imported.name}: {a.disabled_legacy_reason}")
        if parsed.unknown_fields:
            preview.unsupported_warnings.append(
                f"{imported.name}: preserved unrecognized metadata keys ({', '.join(sorted(parsed.unknown_fields.keys()))})."
            )
        preview.rules.append(imported)

    return preview


def commit_imported_rules(
    preview: ImportPreview,
    rules_cfg: RulesConfigStore,
    *,
    target_account_id: str,
    mode: str = "append",  # "append" | "skip_duplicates" | "replace"
) -> tuple[int, Path | None]:
    """Commit previewed rules in disabled state, creating a backup on 'replace'."""
    if preview.is_rwz:
        raise ValueError("Classic Outlook .rwz binary files cannot be imported directly.")
    backup_path: Path | None = None
    with rules_cfg.lock:
        if mode == "replace":
            backup_path = rules_cfg._keep_backup(f"rules.backup-{int(time.time())}.json")
            rules_cfg.rules = [r for r in rules_cfg.rules if r.account_id != target_account_id]

        existing_names = {r.name.casefold() for r in rules_cfg.rules if r.account_id == target_account_id}
        for t in preview.templates:
            if not any(et.id == t.id for et in rules_cfg.templates):
                rules_cfg.templates.append(t)
        for g in preview.groups:
            if not any(eg.id == g.id for eg in rules_cfg.groups):
                rules_cfg.groups.append(g)

        added = 0
        next_prio = {
            DIRECTION_INCOMING: len([r for r in rules_cfg.rules if r.account_id == target_account_id and r.direction == DIRECTION_INCOMING]) + 1,
            DIRECTION_OUTGOING: len([r for r in rules_cfg.rules if r.account_id == target_account_id and r.direction == DIRECTION_OUTGOING]) + 1,
        }
        for r in preview.rules:
            rc = r.clone(new_id=True)
            rc.account_id = target_account_id
            rc.enabled = False  # Always disabled pending review
            if rc.name.casefold() in existing_names:
                if mode == "skip_duplicates":
                    continue
                if mode == "append":
                    rc.name = f"{rc.name} (Imported)"
            rc.priority = next_prio[rc.direction]
            next_prio[rc.direction] += 1
            rules_cfg.rules.append(rc)
            existing_names.add(rc.name.casefold())
            added += 1
        rules_cfg.save()
    return added, backup_path
