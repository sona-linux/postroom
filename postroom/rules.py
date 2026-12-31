"""Classic Outlook-style mail rules model, condition/action catalogue, and tri-state matcher.

Supports incoming and outgoing rules, simple condition checklists and nested boolean groups
(AND, OR, NOT), tri-state evaluation (TRUE, FALSE, UNKNOWN) so missing body or header data
never authorizes a destructive or negated action, human-readable descriptions, templates,
and static overlap/conflict checks.
"""
from __future__ import annotations

import email
import email.policy
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from enum import Enum
import re
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from . import contacts, mime, threads
from .config import Account
from .models import Folder, Message

SCHEMA_VERSION = 1

# Limits for untrusted rule JSON imports.
MAX_GROUP_DEPTH = 16
MAX_GROUP_ITEMS = 128
MAX_VALUES_PER_CONDITION = 250
MAX_STRING_LENGTH = 16384
MAX_RULES_IMPORT = 1000

DIRECTION_INCOMING = "incoming"
DIRECTION_OUTGOING = "outgoing"
DIRECTIONS = (DIRECTION_INCOMING, DIRECTION_OUTGOING)

LOCATION_LOCAL = "local"
LOCATION_SERVER = "server"
LOCATIONS = (LOCATION_LOCAL, LOCATION_SERVER)


class Tri(Enum):
    """Three-valued logic: UNKNOWN means required message data is unavailable or unreadable."""
    TRUE = "true"
    FALSE = "false"
    UNKNOWN = "unknown"

    def __invert__(self) -> "Tri":
        if self is Tri.TRUE:
            return Tri.FALSE
        if self is Tri.FALSE:
            return Tri.TRUE
        return Tri.UNKNOWN


def tri_and(values: list[Tri]) -> Tri:
    if any(v is Tri.FALSE for v in values):
        return Tri.FALSE
    if any(v is Tri.UNKNOWN for v in values):
        return Tri.UNKNOWN
    return Tri.TRUE


def tri_or(values: list[Tri]) -> Tri:
    if any(v is Tri.TRUE for v in values):
        return Tri.TRUE
    if any(v is Tri.UNKNOWN for v in values):
        return Tri.UNKNOWN
    return Tri.FALSE


@dataclass
class EvalNode:
    """Detailed explanation tree node for Preview and Explain Rules."""
    result: Tri
    summary: str
    reason: str
    missing_data: set[str] = field(default_factory=set)
    children: list["EvalNode"] = field(default_factory=list)


@dataclass
class RuleEvalResult:
    rule_id: str
    rule_name: str
    status: str  # "matched" | "failed" | "excluded" | "disabled" | "pending" | "skipped_after_stop" | "broken"
    condition_eval: EvalNode | None = None
    exception_eval: EvalNode | None = None
    missing_data: set[str] = field(default_factory=set)
    explanation: str = ""


@dataclass
class ContactGroup:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    name: str = ""
    group_address: str = ""
    members: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "group_address": self.group_address,
            "members": list(self.members),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ContactGroup":
        if not isinstance(data, dict):
            raise ValueError("Contact group must be an object.")
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex)[:128],
            name=str(data.get("name") or "").strip()[:256],
            group_address=str(data.get("group_address") or "").strip()[:320],
            members=[str(x).strip()[:320] for x in (data.get("members") or [])
                     if isinstance(x, str) and str(x).strip()][:MAX_VALUES_PER_CONDITION],
        )


@dataclass
class ReplyTemplate:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    name: str = ""
    subject: str = ""
    body: str = ""
    updated_ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "subject": self.subject,
            "body": self.body,
            "updated_ts": self.updated_ts,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ReplyTemplate":
        if not isinstance(data, dict):
            raise ValueError("Reply template must be an object.")
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex)[:128],
            name=str(data.get("name") or "").strip()[:256],
            subject=str(data.get("subject") or "").replace("\r", " ").replace("\n", " ")[:512],
            body=str(data.get("body") or "")[:MAX_STRING_LENGTH],
            updated_ts=float(data.get("updated_ts") or time.time()),
        )


@dataclass
class Condition:
    field: str
    operator: str = "contains"
    values: list[str] = field(default_factory=list)
    case_sensitive: bool = False
    include_subdomains: bool = False
    expand_group_members: bool = True
    extra: dict[str, Any] = field(default_factory=dict)
    unknown_fields: dict[str, Any] = field(default_factory=dict)

    def clone(self) -> "Condition":
        return Condition.from_dict(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = dict(self.unknown_fields)
        d.update({
            "kind": "condition",
            "field": self.field,
            "operator": self.operator,
            "values": list(self.values),
            "case_sensitive": bool(self.case_sensitive),
            "include_subdomains": bool(self.include_subdomains),
            "expand_group_members": bool(self.expand_group_members),
            "extra": dict(self.extra),
        })
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Condition":
        if not isinstance(data, dict):
            raise ValueError("Condition entry must be a JSON object.")
        known = {"kind", "field", "operator", "values", "case_sensitive",
                 "include_subdomains", "expand_group_members", "extra"}
        fld = str(data.get("field") or "").strip()
        if not fld or len(fld) > 128:
            raise ValueError("Condition is missing a valid field name.")
        op = str(data.get("operator") or "is").strip()
        if len(op) > 64:
            raise ValueError("Condition operator is invalid.")
        raw_vals = data.get("values", [])
        if not isinstance(raw_vals, list) or len(raw_vals) > MAX_VALUES_PER_CONDITION:
            raise ValueError("Condition values must be a bounded list.")
        vals = []
        for v in raw_vals:
            if not isinstance(v, (str, int, float)):
                raise ValueError("Condition comparison value must be text or number.")
            s = str(v)
            if len(s) > MAX_STRING_LENGTH:
                raise ValueError("Condition value exceeds maximum length.")
            vals.append(s)
        extra = data.get("extra") or {}
        if not isinstance(extra, dict) or len(extra) > 32:
            raise ValueError("Condition extra parameters must be a small object.")
        unknown = {k: v for k, v in data.items() if k not in known}
        return cls(
            field=fld,
            operator=op,
            values=vals,
            case_sensitive=bool(data.get("case_sensitive", False)),
            include_subdomains=bool(data.get("include_subdomains", False)),
            expand_group_members=bool(data.get("expand_group_members", True)),
            extra=dict(extra),
            unknown_fields=unknown,
        )


@dataclass
class RuleGroup:
    """Boolean group of conditions or nested groups: op in ('all', 'any', 'not')."""
    op: str = "all"
    items: list[Condition | "RuleGroup"] = field(default_factory=list)
    unknown_fields: dict[str, Any] = field(default_factory=dict)

    def is_empty(self) -> bool:
        return len(self.items) == 0

    def is_simple(self) -> bool:
        """True if representable in the flat 'match all conditions' editor without loss."""
        return self.op == "all" and all(isinstance(it, Condition) for it in self.items)

    def leaf_conditions(self) -> list[Condition]:
        out: list[Condition] = []
        for it in self.items:
            if isinstance(it, Condition):
                out.append(it)
            else:
                out.extend(it.leaf_conditions())
        return out

    def clone(self) -> "RuleGroup":
        return RuleGroup.from_dict(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = dict(self.unknown_fields)
        d.update({
            "kind": "group",
            "op": self.op,
            "items": [it.to_dict() for it in self.items],
        })
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any], _depth: int = 0) -> "RuleGroup":
        if _depth > MAX_GROUP_DEPTH:
            raise ValueError(f"Nested rule groups exceed maximum depth ({MAX_GROUP_DEPTH}).")
        if not isinstance(data, dict):
            raise ValueError("Rule group must be a JSON object.")
        op = str(data.get("op") or "all").strip().lower()
        if op not in ("all", "any", "not"):
            raise ValueError(f"Unsupported group boolean operator: {op!r}.")
        raw_items = data.get("items", [])
        if not isinstance(raw_items, list) or len(raw_items) > MAX_GROUP_ITEMS:
            raise ValueError("Rule group items must be a bounded list.")
        items: list[Condition | RuleGroup] = []
        for entry in raw_items:
            if not isinstance(entry, dict):
                raise ValueError("Rule group item must be an object.")
            if entry.get("kind") == "group" or "items" in entry:
                items.append(cls.from_dict(entry, _depth + 1))
            else:
                items.append(Condition.from_dict(entry))
        known = {"kind", "op", "items"}
        unknown = {k: v for k, v in data.items() if k not in known}
        return cls(op=op, items=items, unknown_fields=unknown)


@dataclass
class RuleAction:
    kind: str
    params: dict[str, Any] = field(default_factory=dict)
    disabled_legacy_reason: str = ""
    unknown_fields: dict[str, Any] = field(default_factory=dict)

    def clone(self) -> "RuleAction":
        return RuleAction.from_dict(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = dict(self.unknown_fields)
        d.update({
            "kind": self.kind,
            "params": dict(self.params),
        })
        if self.disabled_legacy_reason:
            d["disabled_legacy_reason"] = self.disabled_legacy_reason
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RuleAction":
        if not isinstance(data, dict):
            raise ValueError("Rule action must be a JSON object.")
        kind = str(data.get("kind") or "").strip()
        if not kind or len(kind) > 128:
            raise ValueError("Rule action is missing a valid kind.")
        # Never allow shell/script/DLL/executable action kinds to become runnable.
        if kind in ("run_script", "start_application", "custom_dll", "shell_command", "execute"):
            return cls(
                kind="legacy_unsupported",
                params={"original_kind": kind},
                disabled_legacy_reason=(
                    f"Legacy action '{kind}' is disabled for safety: Postroom never executes "
                    "external scripts, programs, or DLLs from mail rules."
                ),
            )
        params = data.get("params") or {}
        if not isinstance(params, dict) or len(params) > 64:
            raise ValueError("Rule action parameters must be an object.")
        for k, v in params.items():
            if isinstance(v, str) and len(v) > MAX_STRING_LENGTH:
                raise ValueError(f"Action parameter {k!r} exceeds maximum length.")
            if isinstance(v, list) and len(v) > MAX_VALUES_PER_CONDITION:
                raise ValueError(f"Action parameter {k!r} list is too large.")
        reason = str(data.get("disabled_legacy_reason") or "").strip()[:512]
        if kind not in ACTION_SPECS and kind != "legacy_unsupported":
            reason = reason or f"Unsupported action '{kind}' is preserved in a disabled state."
        known = {"kind", "params", "disabled_legacy_reason"}
        unknown = {k: v for k, v in data.items() if k not in known}
        return cls(kind=kind, params=dict(params), disabled_legacy_reason=reason, unknown_fields=unknown)


@dataclass
class Rule:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    name: str = ""
    account_id: str = ""
    direction: str = DIRECTION_INCOMING
    enabled: bool = True
    priority: int = 1
    execution_location: str = LOCATION_LOCAL
    this_computer_only: bool = False
    machine_id: str = ""
    conditions: RuleGroup = field(default_factory=RuleGroup)
    exceptions: RuleGroup = field(default_factory=RuleGroup)
    actions: list[RuleAction] = field(default_factory=list)
    stop_processing: bool = False
    template_id: str = ""
    revision: int = 1
    created_ts: float = field(default_factory=time.time)
    updated_ts: float = field(default_factory=time.time)
    needs_repair: str = ""
    provider_id: str = ""
    provider_etag: str = ""
    read_only: bool = False
    unknown_fields: dict[str, Any] = field(default_factory=dict)

    def clone(self, new_id: bool = False) -> "Rule":
        r = Rule.from_dict(self.to_dict())
        if new_id:
            r.id = uuid.uuid4().hex
            r.provider_id = ""
            r.provider_etag = ""
            r.read_only = False
            r.created_ts = r.updated_ts = time.time()
            r.revision = 1
        return r

    @property
    def effective_actions(self) -> list[RuleAction]:
        out = [a for a in self.actions if a.kind != "stop_processing"]
        if self.stop_processing or any(a.kind == "stop_processing" for a in self.actions):
            out.append(RuleAction("stop_processing"))
        return out

    @property
    def has_stop(self) -> bool:
        return self.stop_processing or any(a.kind == "stop_processing" for a in self.actions)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = dict(self.unknown_fields)
        d.update({
            "id": self.id,
            "name": self.name,
            "account_id": self.account_id,
            "direction": self.direction,
            "enabled": bool(self.enabled),
            "priority": int(self.priority),
            "execution_location": self.execution_location,
            "this_computer_only": bool(self.this_computer_only),
            "machine_id": self.machine_id,
            "conditions": self.conditions.to_dict(),
            "exceptions": self.exceptions.to_dict(),
            "actions": [a.to_dict() for a in self.actions if a.kind != "stop_processing"],
            "stop_processing": bool(self.has_stop),
            "template_id": self.template_id,
            "revision": int(self.revision),
            "created_ts": float(self.created_ts),
            "updated_ts": float(self.updated_ts),
            "needs_repair": self.needs_repair,
            "provider_id": self.provider_id,
            "provider_etag": self.provider_etag,
            "read_only": bool(self.read_only),
        })
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Rule":
        if not isinstance(data, dict):
            raise ValueError("Rule must be a JSON object.")
        direction = str(data.get("direction") or DIRECTION_INCOMING).strip().lower()
        if direction not in DIRECTIONS:
            raise ValueError(f"Unsupported rule direction: {direction!r}.")
        location = str(data.get("execution_location") or LOCATION_LOCAL).strip().lower()
        if location not in LOCATIONS:
            raise ValueError(f"Unsupported execution location: {location!r}.")
        raw_actions = data.get("actions", [])
        if not isinstance(raw_actions, list) or len(raw_actions) > 64:
            raise ValueError("Rule actions must be a bounded list.")
        actions = [RuleAction.from_dict(a) for a in raw_actions]
        stop = bool(data.get("stop_processing", False)) or any(a.kind == "stop_processing" for a in actions)
        actions = [a for a in actions if a.kind != "stop_processing"]
        conds = RuleGroup.from_dict(data.get("conditions") or {"op": "all", "items": []})
        excs = RuleGroup.from_dict(data.get("exceptions") or {"op": "all", "items": []})
        known = {
            "id", "name", "account_id", "direction", "enabled", "priority",
            "execution_location", "this_computer_only", "machine_id", "conditions",
            "exceptions", "actions", "stop_processing", "template_id", "revision",
            "created_ts", "updated_ts", "needs_repair", "provider_id", "provider_etag",
            "read_only",
        }
        unknown = {k: v for k, v in data.items() if k not in known}
        needs_repair = str(data.get("needs_repair") or "").strip()[:512]
        for a in actions:
            if a.disabled_legacy_reason and not needs_repair:
                needs_repair = a.disabled_legacy_reason
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex)[:128],
            name=str(data.get("name") or "").strip()[:256],
            account_id=str(data.get("account_id") or "").strip()[:128],
            direction=direction,
            enabled=bool(data.get("enabled", True)),
            priority=max(1, int(data.get("priority") or 1)),
            execution_location=location,
            this_computer_only=bool(data.get("this_computer_only", False)),
            machine_id=str(data.get("machine_id") or "").strip()[:128],
            conditions=conds,
            exceptions=excs,
            actions=actions,
            stop_processing=stop,
            template_id=str(data.get("template_id") or "").strip()[:128],
            revision=max(1, int(data.get("revision") or 1)),
            created_ts=float(data.get("created_ts") or time.time()),
            updated_ts=float(data.get("updated_ts") or time.time()),
            needs_repair=needs_repair,
            provider_id=str(data.get("provider_id") or "").strip()[:256],
            provider_etag=str(data.get("provider_etag") or "").strip()[:256],
            read_only=bool(data.get("read_only", False)),
            unknown_fields=unknown,
        )


# =============================================================================================
# Condition, Operator, Action, and Template Catalogues
# =============================================================================================

OPERATOR_LABELS = {
    "is": "is",
    "is_not": "is not",
    "contains": "contains",
    "does_not_contain": "does not contain",
    "starts_with": "starts with",
    "ends_with": "ends with",
    "whole_word": "contains whole word",
    "is_present": "is present",
    "is_absent": "is absent",
    "before": "is before",
    "after": "is after",
    "at_least": "is at least",
    "at_most": "is at most",
    "between": "is between",
    "has_any_of": "includes any of",
    "has_none_of": "includes none of",
    "any_category": "has any category",
    "no_category": "has no category",
}

TEXT_OPS = ("contains", "does_not_contain", "is", "is_not", "starts_with", "ends_with",
            "whole_word", "is_present", "is_absent")
EXACT_OPS = ("is", "is_not")
PRESENCE_TEXT_OPS = ("is", "is_not", "contains", "does_not_contain", "starts_with", "ends_with",
                     "whole_word", "is_present", "is_absent")
NUMERIC_OPS = ("at_least", "at_most", "between", "is", "is_not")
DATE_OPS = ("is", "before", "after", "between")
UNARY_OPS = frozenset({"is_present", "is_absent", "any_category", "no_category"})


@dataclass(frozen=True)
class ConditionSpec:
    field: str
    label: str
    category: str  # "people" | "content" | "types"
    directions: tuple[str, ...]
    operators: tuple[str, ...]
    value_kind: str  # "text" | "address" | "domain" | "number" | "size" | "date" | "time_window" | "choice" | "boolean"
    choices: tuple[tuple[str, str], ...] = ()
    help_text: str = ""


CONDITION_SPECS: dict[str, ConditionSpec] = {s.field: s for s in (
    # --- People, accounts and addressing ---
    ConditionSpec("account", "Account", "people", DIRECTIONS, EXACT_OPS, "choice",
                  help_text="Matches the receiving or sending Postroom account."),
    ConditionSpec("mailbox", "Source folder", "people", (DIRECTION_INCOMING,), EXACT_OPS, "text",
                  help_text="Matches the folder where the incoming message arrived."),
    ConditionSpec("sending_identity", "Sending identity or alias", "people", DIRECTIONS, EXACT_OPS, "address",
                  help_text="Matches the account address or configured alias used."),
    ConditionSpec("this_computer_only", "On this computer only", "people", DIRECTIONS, ("is",), "boolean",
                  choices=(("true", "Only on this computer"),),
                  help_text="Restricts evaluation to this Postroom installation."),
    ConditionSpec("from_people", "From people or contact group", "people", (DIRECTION_INCOMING,), EXACT_OPS, "address",
                  help_text="Matches parsed sender email addresses or a contact group (never display name alone)."),
    ConditionSpec("sender_address_book", "Sender address book membership", "people", (DIRECTION_INCOMING,), ("is",), "choice",
                  choices=(("known", "Known contact in address book"),
                           ("unknown", "Unknown sender (not in address book)"),
                           ("google", "In Google Contacts"),
                           ("mail", "In learned mail contacts"),
                           ("group", "In specified contact group")),
                  help_text="Checks whether the parsed From address belongs to your address book or a chosen group."),
    ConditionSpec("sender_exact", "Exact sender email address", "people", (DIRECTION_INCOMING,), EXACT_OPS, "address",
                  help_text="Exact parsed sender email address comparison."),
    ConditionSpec("sender_contains", "Sender email address text", "people", (DIRECTION_INCOMING,),
                  ("contains", "does_not_contain", "starts_with", "ends_with", "is", "is_not"), "text",
                  help_text="Matches substrings of the parsed sender email address."),
    ConditionSpec("sender_domain", "Sender domain", "people", (DIRECTION_INCOMING,), EXACT_OPS, "domain",
                  help_text="Matches the sender domain on strict '@' and '.' boundaries; optional include-subdomains."),
    ConditionSpec("sender_display_name", "Sender display name", "people", (DIRECTION_INCOMING,), TEXT_OPS, "text",
                  help_text="Heuristic: matches the sender's unverified display name text."),
    ConditionSpec("reply_to", "Reply-To address", "people", (DIRECTION_INCOMING,), PRESENCE_TEXT_OPS, "address",
                  help_text="Matches the Reply-To header address or checks whether Reply-To is present."),
    ConditionSpec("sender_header", "Sender header (on behalf of)", "people", (DIRECTION_INCOMING,), PRESENCE_TEXT_OPS, "address",
                  help_text="Matches the RFC 5322 Sender header when distinct from From."),
    ConditionSpec("sent_to", "Sent to people or contact group", "people", DIRECTIONS, EXACT_OPS, "address",
                  help_text="Matches parsed recipient addresses in To, Cc, To or Cc, or Bcc when reliably available."),
    ConditionSpec("recipient_contains", "Recipient address text", "people", DIRECTIONS,
                  ("contains", "does_not_contain", "starts_with", "ends_with"), "text",
                  help_text="Matches text inside recipient email addresses."),
    ConditionSpec("recipient_domain", "Recipient domain", "people", DIRECTIONS, EXACT_OPS, "domain",
                  help_text="Matches recipient domain on strict address boundaries; optional include-subdomains."),
    ConditionSpec("me_recipient", "Where my address appears", "people", (DIRECTION_INCOMING,), ("is",), "choice",
                  choices=(("only_recipient", "I am the only visible recipient"),
                           ("on_to", "My address or alias is on To"),
                           ("on_cc", "My address or alias is on Cc"),
                           ("on_to_or_cc", "My address or alias is on To or Cc"),
                           ("absent_from_to", "My address and aliases are absent from To"),
                           ("absent_from_to_and_cc", "My address and aliases are absent from both To and Cc")),
                  help_text="Uses this account's email and configured aliases. Hidden Bcc is never inferred from missing To/Cc."),
    ConditionSpec("mailing_list", "Mailing list or List-Id", "people", (DIRECTION_INCOMING,), PRESENCE_TEXT_OPS, "text",
                  help_text="Matches List-Id or List-Post headers for mailing list traffic."),
    ConditionSpec("named_header", "Specific message header", "people", DIRECTIONS, PRESENCE_TEXT_OPS, "text",
                  help_text="Evaluates any named RFC 5322 header or checks whether it is present or absent."),

    # --- Content, properties and dates ---
    ConditionSpec("subject", "Subject", "content", DIRECTIONS, TEXT_OPS, "text",
                  help_text="Matches decoded Unicode text in the Subject header."),
    ConditionSpec("body", "Message body", "content", DIRECTIONS,
                  ("contains", "does_not_contain", "whole_word", "starts_with", "ends_with", "is", "is_not"), "text",
                  help_text="Matches readable plain/HTML-converted body text once without loading remote resources."),
    ConditionSpec("subject_or_body", "Subject or body", "content", DIRECTIONS,
                  ("contains", "does_not_contain", "whole_word"), "text",
                  help_text="Matches words or phrases in either Subject or readable body text."),
    ConditionSpec("all_headers", "All message headers", "content", (DIRECTION_INCOMING,),
                  ("contains", "does_not_contain", "whole_word"), "text",
                  help_text="Searches decoded header lines without matching body or attachment bytes."),
    ConditionSpec("has_attachment", "Attachments presence", "content", DIRECTIONS, ("is",), "choice",
                  choices=(("has_files", "Has file attachments (excluding inline cid: images)"),
                           ("lacks_files", "Has no file attachments"),
                           ("has_inline_images", "Has inline embedded images")),
                  help_text="Distinguishes ordinary file attachments from inline HTML images without opening files."),
    ConditionSpec("attachment_count", "Attachment count", "content", DIRECTIONS, NUMERIC_OPS, "number",
                  help_text="Number of ordinary file attachments."),
    ConditionSpec("attachment_name", "Attachment filename", "content", DIRECTIONS, TEXT_OPS, "text",
                  help_text="Matches sanitized attachment filenames."),
    ConditionSpec("attachment_extension", "Attachment extension", "content", DIRECTIONS, EXACT_OPS, "text",
                  help_text="Matches attachment file extension such as .pdf or .zip."),
    ConditionSpec("attachment_mime_type", "Attachment MIME type", "content", DIRECTIONS,
                  ("is", "is_not", "contains", "starts_with"), "text",
                  help_text="Matches attachment Content-Type such as application/pdf."),
    ConditionSpec("attachment_size", "Attachment size (bytes)", "content", DIRECTIONS, NUMERIC_OPS, "size",
                  help_text="Compares attachment size in bytes, KB, or MB without opening the attachment."),
    ConditionSpec("message_size", "Total message size", "content", DIRECTIONS, NUMERIC_OPS, "size",
                  help_text="Compares total RFC 822 message size in bytes, KB, or MB."),
    ConditionSpec("received_date", "Received date", "content", (DIRECTION_INCOMING,), DATE_OPS, "date",
                  help_text="Compares server received date in your local timezone (inclusive calendar days)."),
    ConditionSpec("sent_date", "Sent date (Date header)", "content", DIRECTIONS, DATE_OPS, "date",
                  help_text="Compares the message's Date header in your local timezone (inclusive calendar days)."),
    ConditionSpec("relative_age_days", "Message age in days", "content", (DIRECTION_INCOMING,), NUMERIC_OPS, "number",
                  help_text="Age in days relative to evaluation time."),
    ConditionSpec("time_window", "Time of day window", "content", DIRECTIONS, ("between",), "time_window",
                  help_text="Matches local time of day between HH:MM and HH:MM."),
    ConditionSpec("importance", "Importance", "content", DIRECTIONS, EXACT_OPS, "choice",
                  choices=(("high", "High"), ("normal", "Normal"), ("low", "Low")),
                  help_text="Matches Importance / Priority / X-Priority."),
    ConditionSpec("sensitivity", "Sensitivity", "content", DIRECTIONS, EXACT_OPS, "choice",
                  choices=(("normal", "Normal"), ("personal", "Personal"),
                           ("private", "Private"), ("company-confidential", "Confidential")),
                  help_text="Matches Sensitivity header (kept distinct from provider security labels)."),
    ConditionSpec("security_label", "Provider security label", "content", (DIRECTION_INCOMING,), PRESENCE_TEXT_OPS, "text",
                  help_text="Checks Security-Label / X-MS-Exchange-Organization-Sensitivity headers distinctly."),
    ConditionSpec("read_state", "Read or unread", "content", (DIRECTION_INCOMING,), ("is",), "choice",
                  choices=(("unread", "Unread"), ("read", "Read")),
                  help_text="Checks current read state (including changes by earlier rules)."),
    ConditionSpec("flag_state", "Flag status", "content", DIRECTIONS, ("is",), "choice",
                  choices=(("flagged", "Flagged / Starred"), ("unflagged", "Unflagged"),
                           ("completed", "Follow-up completed")),
                  help_text="Checks message star or follow-up completion state."),
    ConditionSpec("follow_up_action", "Follow-up flag action", "content", DIRECTIONS,
                  ("is", "is_not", "contains", "is_present", "is_absent"), "text",
                  help_text="Checks specific follow-up action text (e.g. Follow up, Reply, Review)."),
    ConditionSpec("follow_up_due", "Follow-up due date", "content", DIRECTIONS,
                  ("is_present", "is_absent", "is", "before", "after", "between"), "date",
                  help_text="Checks follow-up due date."),
    ConditionSpec("categories", "Categories", "content", DIRECTIONS,
                  ("has_any_of", "has_none_of", "any_category", "no_category"), "text",
                  help_text="Checks assigned categories/keywords (including categories added by earlier rules)."),
    ConditionSpec("message_class", "Form or message class", "content", DIRECTIONS,
                  ("is", "is_not", "contains", "does_not_contain"), "text",
                  help_text="Matches Content-Class, X-Message-Class, or top-level MIME type."),

    # --- Message types and special sources ---
    ConditionSpec("message_type", "Message type", "types", DIRECTIONS, EXACT_OPS, "choice",
                  choices=(
                      ("ordinary", "Ordinary email"),
                      ("reply", "Reply"),
                      ("forward", "Forward"),
                      ("auto_forward", "Automatic forward"),
                      ("auto_reply", "Automatic reply"),
                      ("out_of_office", "Out-of-office message (header/heuristic)"),
                      ("meeting_request", "Meeting request (iCalendar REQUEST)"),
                      ("meeting_update", "Meeting update"),
                      ("meeting_cancellation", "Meeting cancellation (iCalendar CANCEL)"),
                      ("meeting_response", "Meeting response (iCalendar REPLY)"),
                      ("task_request", "Task request (iCalendar VTODO / Content-Class)"),
                      ("voting_response", "Voting response (header/Content-Class)"),
                      ("approval_request", "Approval request (Content-Class)"),
                      ("read_receipt", "Read receipt (MDN)"),
                      ("delivery_receipt", "Delivery receipt (DSN delivered)"),
                      ("delivery_failure", "Delivery failure / bounce (DSN failed)"),
                      ("signed", "Digitally signed (presence only, not verified)"),
                      ("encrypted", "Encrypted (body unreadable)"),
                      ("rights_protected", "Rights-protected (IRM rpmsg)"),
                      ("voicemail", "Voicemail (Content-Class voice)"),
                  ),
                  help_text="Identifies message type from MIME structure and RFC headers. Signed checks presence only; encrypted marks body unreadable."),
)}


UNAVAILABLE_CAPABILITIES: tuple[tuple[str, str], ...] = (
    ("RSS feed conditions and templates",
     "Postroom is an email client and does not include an RSS feed reader."),
    ("Exchange retention policy tags",
     "Standard IMAP and SMTP accounts do not expose Exchange MRM retention policy assignments."),
    ("Cryptographic signature validity condition",
     "Rules can test whether a signature part is present, but do not claim certificate verification."),
    ("Searching inside encrypted bodies",
     "Encrypted messages keep unreadable payloads; body conditions defer/report unevaluable rather than guessing."),
    ("External script, program, or DLL execution",
     "Disabled by design for security; legacy custom-code actions are kept disabled on import."),
)


@dataclass(frozen=True)
class ActionSpec:
    kind: str
    label: str
    category: str  # "organize" | "alert" | "respond" | "outgoing" | "control"
    directions: tuple[str, ...]
    dangerous_in_manual_run: bool = False
    disposition: bool = False  # True if it moves/archives/trashes/deletes the original message
    help_text: str = ""


ACTION_SPECS: dict[str, ActionSpec] = {a.kind: a for a in (
    # --- Organize and mark mail ---
    ActionSpec("move_to_folder", "Move to folder", "organize", (DIRECTION_INCOMING,),
               disposition=True,
               help_text="Moves the message on the IMAP server to the chosen folder inside the same account."),
    ActionSpec("copy_to_folder", "Copy to folder(s)", "organize", (DIRECTION_INCOMING,),
               help_text="Copies the message on the IMAP server into one or more folders."),
    ActionSpec("archive", "Archive", "organize", (DIRECTION_INCOMING,),
               disposition=True,
               help_text="Moves the message to the account's Archive folder (or All Mail on Gmail)."),
    ActionSpec("move_to_junk", "Move to Junk / Spam", "organize", (DIRECTION_INCOMING,),
               disposition=True,
               help_text="Moves the message to the account's Spam/Junk folder on the server."),
    ActionSpec("move_to_trash", "Move to Trash (Deleted Items)", "organize", (DIRECTION_INCOMING,),
               disposition=True,
               help_text="Moves the message to the account's Trash folder on the server."),
    ActionSpec("delete_forever", "Permanently delete", "organize", (DIRECTION_INCOMING,),
               dangerous_in_manual_run=True, disposition=True,
               help_text="Permanently expunges the message from the server (requires UIDPLUS; cannot be undone)."),
    ActionSpec("mark_read", "Mark as read", "organize", (DIRECTION_INCOMING,),
               help_text="Sets the IMAP \\Seen flag on the server."),
    ActionSpec("mark_unread", "Mark as unread", "organize", (DIRECTION_INCOMING,),
               help_text="Clears the IMAP \\Seen flag on the server."),
    ActionSpec("set_importance", "Set importance", "organize", DIRECTIONS,
               help_text="Sets Low, Normal, or High importance (header on outgoing mail; local metadata on incoming)."),
    ActionSpec("assign_categories", "Assign categories", "organize", DIRECTIONS,
               help_text="Assigns one or more categories (stored locally and synced as IMAP keywords where permitted)."),
    ActionSpec("remove_categories", "Remove specific categories", "organize", DIRECTIONS,
               help_text="Removes the specified categories."),
    ActionSpec("clear_categories", "Clear all categories", "organize", DIRECTIONS,
               help_text="Clears all assigned categories."),
    ActionSpec("add_labels", "Add labels / keywords", "organize", (DIRECTION_INCOMING,),
               help_text="Adds IMAP keywords (and copies to matching Gmail label folders where applicable)."),
    ActionSpec("remove_labels", "Remove labels / keywords", "organize", (DIRECTION_INCOMING,),
               help_text="Removes IMAP keywords."),
    ActionSpec("flag_for_followup", "Flag for follow-up", "organize", DIRECTIONS,
               help_text="Stars the message and records follow-up action, due date, optional reminder, or follow-up task."),
    ActionSpec("mark_flag_complete", "Mark follow-up complete", "organize", (DIRECTION_INCOMING,),
               help_text="Marks follow-up complete and clears the active star if requested."),
    ActionSpec("clear_flag", "Clear follow-up flag", "organize", DIRECTIONS,
               help_text="Clears the IMAP \\Flagged star and follow-up metadata."),

    # --- Alert and notify ---
    ActionSpec("play_sound", "Play a sound", "alert", (DIRECTION_INCOMING,),
               help_text="Plays Postroom's chime or a chosen local WAV file (respects Do Not Disturb)."),
    ActionSpec("desktop_notification", "Show a desktop notification", "alert", (DIRECTION_INCOMING,),
               help_text="Sends a desktop notification respecting privacy and Do Not Disturb settings."),
    ActionSpec("custom_alert", "Display a custom alert in New Item Alerts", "alert", (DIRECTION_INCOMING,),
               help_text="Adds an entry with custom alert text to the keyboard-accessible New Item Alerts window."),
    ActionSpec("suppress_notification", "Suppress ordinary new-mail notification", "alert", (DIRECTION_INCOMING,),
               help_text="Prevents Postroom's standard new-mail chime, speech, and notification for this message."),
    ActionSpec("print_message", "Print message", "alert", (DIRECTION_INCOMING,),
               dangerous_in_manual_run=True,
               help_text="Prints the safe plain-text message body once without opening or printing attachments."),

    # --- Respond, forward and redirect ---
    ActionSpec("forward_to", "Forward message to", "respond", (DIRECTION_INCOMING,),
               dangerous_in_manual_run=True,
               help_text="Sends a forwarded message from your account; replies go to you."),
    ActionSpec("forward_as_attachment", "Forward message as attachment to", "respond", (DIRECTION_INCOMING,),
               dangerous_in_manual_run=True,
               help_text="Forwards the original RFC 822 message as a .eml attachment from your account."),
    ActionSpec("redirect_to", "Redirect message to", "respond", (DIRECTION_INCOMING,),
               dangerous_in_manual_run=True,
               help_text="Redirects using Resent-From/Resent-To headers without forging From; replies go to original sender where respected by providers."),
    ActionSpec("reply_with_template", "Reply using a saved template", "respond", (DIRECTION_INCOMING,),
               dangerous_in_manual_run=True,
               help_text="Sends an automatic RFC 3834-compliant reply using a local template, with loop and cooldown protection."),

    # --- Outgoing mail ---
    ActionSpec("add_cc", "Add Cc recipients", "outgoing", (DIRECTION_OUTGOING,),
               help_text="Adds Cc recipients before sending (disclosed before submission)."),
    ActionSpec("add_bcc", "Add Bcc recipients", "outgoing", (DIRECTION_OUTGOING,),
               help_text="Adds envelope-only Bcc recipients before sending (disclosed before submission; never written into headers)."),
    ActionSpec("request_delivery_receipt", "Request a delivery receipt", "outgoing", (DIRECTION_OUTGOING,),
               help_text="Requests SMTP/header delivery status notification where supported."),
    ActionSpec("request_read_receipt", "Request a read receipt", "outgoing", (DIRECTION_OUTGOING,),
               help_text="Adds Disposition-Notification-To for this sending identity."),
    ActionSpec("set_sensitivity", "Set sensitivity", "outgoing", (DIRECTION_OUTGOING,),
               help_text="Sets Normal, Personal, Private, or Confidential Sensitivity header."),
    ActionSpec("copy_sent_to_folder", "Copy sent message to folder", "outgoing", (DIRECTION_OUTGOING,),
               help_text="Appends an extra copy of the accepted outgoing message to the chosen folder."),
    ActionSpec("delay_delivery", "Defer delivery by a number of minutes", "outgoing", (DIRECTION_OUTGOING,),
               help_text="Holds the message in the local Outbox for 1 to 120 minutes while Postroom is running."),

    # --- Control processing ---
    ActionSpec("stop_processing", "Stop processing more rules", "control", DIRECTIONS,
               help_text="Stops evaluating lower-priority rules for this message after this rule's actions finish."),
)}


@dataclass(frozen=True)
class RuleTemplateSpec:
    id: str
    group: str  # "Stay Organized" | "Stay Up to Date" | "Start from a Blank Rule"
    name: str
    direction: str
    description: str
    available: bool = True
    unavailable_reason: str = ""

    def build_rule(self, account_id: str) -> Rule:
        r = Rule(account_id=account_id, direction=self.direction, template_id=self.id, name=self.name)
        if self.id == "org_from_move":
            r.conditions = RuleGroup("all", [Condition("from_people", "is", [])])
            r.actions = [RuleAction("move_to_folder", {"folder": ""})]
        elif self.id == "org_subject_move":
            r.conditions = RuleGroup("all", [Condition("subject", "contains", [])])
            r.actions = [RuleAction("move_to_folder", {"folder": ""})]
        elif self.id == "org_sent_to_move":
            r.conditions = RuleGroup("all", [Condition("sent_to", "is", [], extra={"where": "to_or_cc"})])
            r.actions = [RuleAction("move_to_folder", {"folder": ""})]
        elif self.id == "org_flag_from":
            r.conditions = RuleGroup("all", [Condition("from_people", "is", [])])
            r.actions = [RuleAction("flag_for_followup", {"action_text": "Follow up", "due_preset": "tomorrow"})]
        elif self.id == "org_copy_sent":
            r.conditions = RuleGroup("all", [Condition("sent_to", "is", [], extra={"where": "to_or_cc"})])
            r.actions = [RuleAction("copy_sent_to_folder", {"folder": ""})]
        elif self.id == "up_alert_from":
            r.conditions = RuleGroup("all", [Condition("from_people", "is", [])])
            r.actions = [
                RuleAction("custom_alert", {"text": "Important message arrived"}),
                RuleAction("play_sound", {"sound_path": ""}),
            ]
        elif self.id == "up_notify_from":
            r.conditions = RuleGroup("all", [Condition("from_people", "is", [])])
            r.actions = [RuleAction("desktop_notification", {"text": "Priority message"})]
        elif self.id == "out_delay":
            r.conditions = RuleGroup("all", [])
            r.exceptions = RuleGroup("all", [Condition("importance", "is", ["high"])])
            r.actions = [RuleAction("delay_delivery", {"minutes": 2})]
        return r


RULE_TEMPLATES: tuple[RuleTemplateSpec, ...] = (
    # Stay Organized
    RuleTemplateSpec("org_from_move", "Stay Organized",
                     "Move messages from someone to a folder", DIRECTION_INCOMING,
                     "Apply this rule after the message arrives from people or group, move it to the specified folder."),
    RuleTemplateSpec("org_subject_move", "Stay Organized",
                     "Move messages with specific words in the subject to a folder", DIRECTION_INCOMING,
                     "Apply this rule after the message arrives with specific words in the subject, move it to the specified folder."),
    RuleTemplateSpec("org_sent_to_move", "Stay Organized",
                     "Move messages sent to a person, group, or mailing list to a folder", DIRECTION_INCOMING,
                     "Apply this rule after the message arrives sent to people or public group, move it to the specified folder."),
    RuleTemplateSpec("org_flag_from", "Stay Organized",
                     "Flag messages from someone for follow-up", DIRECTION_INCOMING,
                     "Apply this rule after the message arrives from people or group, flag message for follow-up at a chosen time."),
    RuleTemplateSpec("org_copy_sent", "Stay Organized",
                     "Copy sent messages for selected recipients to a folder", DIRECTION_OUTGOING,
                     "Apply this rule after I send the message to people or group, move a copy to the specified folder."),
    RuleTemplateSpec("org_rss_unavailable", "Stay Organized",
                     "Move RSS items from a specific RSS Feed to a folder (Unavailable)", DIRECTION_INCOMING,
                     "Unavailable: Postroom is an email client and does not include an RSS feed reader.",
                     available=False,
                     unavailable_reason="Postroom does not support RSS feeds."),

    # Stay Up to Date
    RuleTemplateSpec("up_alert_from", "Stay Up to Date",
                     "Display mail from someone in the New Item Alert window and play a sound", DIRECTION_INCOMING,
                     "Apply this rule after the message arrives from people or group, display a specific message in the New Item Alert window and play a sound."),
    RuleTemplateSpec("up_notify_from", "Stay Up to Date",
                     "Show a desktop notification for messages from someone", DIRECTION_INCOMING,
                     "Apply this rule after the message arrives from people or group, show a desktop notification."),

    # Start from a Blank Rule
    RuleTemplateSpec("blank_incoming", "Start from a Blank Rule",
                     "Apply rule on messages I receive", DIRECTION_INCOMING,
                     "Start from a blank incoming rule and choose your own conditions, actions, and exceptions."),
    RuleTemplateSpec("blank_outgoing", "Start from a Blank Rule",
                     "Apply rule on messages I send", DIRECTION_OUTGOING,
                     "Start from a blank outgoing rule and choose your own conditions, actions, and exceptions."),
    RuleTemplateSpec("out_delay", "Start from a Blank Rule",
                     "Delay delivery of outgoing messages except when exceptions apply", DIRECTION_OUTGOING,
                     "Apply this rule after I send the message, defer delivery by a number of minutes except if it is marked High importance."),
)


# =============================================================================================
# Message Evaluation Context (Working State + Original MIME/Header/Metadata Inspection)
# =============================================================================================

def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s or "")


def _parse_addrs(text: str) -> list[tuple[str, str]]:
    if not text:
        return []
    try:
        return [(_nfc(n).strip(), _nfc(a).strip()) for n, a in getaddresses([text]) if n or a]
    except Exception:  # noqa: BLE001
        return []


def _domain_of(addr: str) -> str:
    _, _, dom = (addr or "").strip().rpartition("@")
    dom = dom.strip().strip(".").casefold()
    if not dom or "@" in (addr or "").rpartition("@")[0] or " " in dom:
        return ""
    try:
        return dom.encode("idna").decode("ascii").casefold()
    except UnicodeError:
        return dom


def valid_email_address(addr: str) -> bool:
    addr = (addr or "").strip()
    if not addr or any(c in addr for c in "\r\n\x00"):
        return False
    _, parsed = parseaddr(addr)
    candidate = parsed if "@" in parsed else addr
    return contacts.valid(candidate) and _domain_of(candidate) != ""


@dataclass
class AttachmentMeta:
    filename: str
    extension: str
    content_type: str
    size: int
    is_inline_image: bool = False


class MessageContext:
    """Holds original message data plus mutable working state across ordered rule evaluation.

    Knows explicitly which layers are loaded (`full_headers_loaded`, `body_loaded`) so
    missing fields return `Tri.UNKNOWN` rather than a false empty match.
    """

    def __init__(
        self,
        account: Account,
        message: Message,
        *,
        direction: str = DIRECTION_INCOMING,
        raw_headers: bytes | None = None,
        raw_message: bytes | None = None,
        known_contacts: dict[str, str] | None = None,  # email_lower -> source ("google"|"mail")
        contact_groups: dict[str, ContactGroup] | None = None,  # id or lower name -> ContactGroup
        categories: set[str] | None = None,
        follow_up: dict[str, Any] | None = None,
        current_machine_id: str = "",
        now_ts: float | None = None,
        bcc_header: str = "",
        sending_identity: str = "",
    ):
        self.account = account
        self.message = message
        self.direction = direction
        self.current_machine_id = current_machine_id
        self.now_ts = now_ts if now_ts is not None else time.time()
        self.known_contacts = {k.casefold(): v for k, v in (known_contacts or {}).items()}
        self.contact_groups: dict[str, ContactGroup] = {}
        for g in (contact_groups or {}).values():
            self.contact_groups[g.id] = g
            if g.name:
                self.contact_groups[g.name.casefold()] = g

        # Working mutable properties visible to subsequent rules in the chain.
        self.flags: set[str] = {f.lower() for f in message.flags}
        self.categories: set[str] = set(categories or set())
        self.follow_up: dict[str, Any] = dict(follow_up or {})  # action, due_ts, reminder_ts, completed
        self.current_folder: str = message.folder
        self.bcc_text: str = bcc_header
        self.sending_identity: str = (sending_identity or account.email or "").strip()

        # Raw MIME parsing state.
        self.raw_message = raw_message
        self.raw_headers = raw_headers if raw_headers is not None else (
            raw_message.split(b"\r\n\r\n", 1)[0] if raw_message and b"\r\n\r\n" in raw_message else
            (raw_message.split(b"\n\n", 1)[0] if raw_message else None)
        )
        self.full_headers_loaded = self.raw_headers is not None or direction == DIRECTION_OUTGOING
        self.body_loaded = self.raw_message is not None

        self._email_obj = None
        self._parsed_mime: mime.ParsedMessage | None = None
        self._attachments_meta: list[AttachmentMeta] | None = None
        self._encrypted = False
        self._signed = False
        self._rights_protected = False
        self._headers_map: dict[str, list[str]] = {}

        if self.raw_message is not None:
            self._parse_raw_message(self.raw_message)
        elif self.raw_headers is not None:
            self._parse_raw_headers(self.raw_headers)

        self.working_importance: str = self._initial_importance()
        self.working_sensitivity: str = self._initial_sensitivity()

    def _parse_raw_headers(self, raw_hdr: bytes) -> None:
        msg = email.message_from_bytes(raw_hdr, policy=email.policy.default)
        self._email_obj = msg
        self._index_headers(msg)
        ctype = (msg.get_content_type() or "").lower()
        if ctype in ("multipart/encrypted", "application/pkcs7-mime"):
            smime = (msg.get_param("smime-type") or "").lower()
            if ctype == "multipart/encrypted" or smime in ("", "enveloped-data"):
                self._encrypted = True
        if ctype in ("multipart/signed", "application/pkcs7-signature") or \
                (ctype == "application/pkcs7-mime" and (msg.get_param("smime-type") or "").lower() == "signed-data"):
            self._signed = True
        if ctype == "application/x-microsoft-rpmsg":
            self._rights_protected = True

    def _parse_raw_message(self, raw: bytes) -> None:
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        self._email_obj = msg
        self._index_headers(msg)
        self._parsed_mime = mime.parse(raw, prefer_html=False)
        atts: list[AttachmentMeta] = []
        for part in msg.walk():
            ctype = (part.get_content_type() or "").lower()
            if ctype == "multipart/encrypted":
                self._encrypted = True
            elif ctype == "application/pkcs7-mime":
                smime = (part.get_param("smime-type") or "").lower()
                if smime == "signed-data":
                    self._signed = True
                else:
                    self._encrypted = True
            elif ctype in ("multipart/signed", "application/pkcs7-signature", "application/pgp-signature"):
                self._signed = True
            elif ctype == "application/x-microsoft-rpmsg":
                self._rights_protected = True
            if part.is_multipart():
                continue
            cid = str(part.get("Content-ID", "") or "").strip()
            if part.get_content_maintype() == "image" and cid and part.get_content_disposition() != "attachment":
                data = part.get_payload(decode=True) or b""
                fname = mime.safe_filename(part.get_filename(), "inline-image")
                ext = ("." + fname.rsplit(".", 1)[1].lower()) if "." in fname else ""
                atts.append(AttachmentMeta(fname, ext, ctype, len(data), is_inline_image=True))
        for att in self._parsed_mime.attachments:
            fname = mime.safe_filename(att.filename, "attachment")
            ext = ("." + fname.rsplit(".", 1)[1].lower()) if "." in fname else ""
            atts.append(AttachmentMeta(fname, ext, (att.content_type or "application/octet-stream").lower(),
                                       att.size, is_inline_image=False))
        self._attachments_meta = atts

    def _index_headers(self, msg) -> None:
        self._headers_map.clear()
        for k in set(msg.keys()):
            vals = []
            try:
                for raw_v in msg.get_all(k, []):
                    s = str(raw_v).encode("utf-8", "surrogateescape").decode("utf-8", "replace")
                    vals.append(_nfc(" ".join(s.split())))
            except Exception:  # noqa: BLE001
                vals.append(_nfc(mime.header_text(msg, k)))
            self._headers_map[k.lower()] = vals

    def header_values(self, name: str) -> tuple[Tri, list[str]]:
        low = name.strip().lower()
        # Basic headers fetched on every IMAP header sync:
        basic = {
            "subject": [self.message.subject] if self.message.subject else [],
            "from": [f"{self.message.from_name} <{self.message.from_addr}>".strip()
                     if self.message.from_name else self.message.from_addr]
                    if (self.message.from_name or self.message.from_addr) else [],
            "to": [self.message.to] if self.message.to else [],
            "cc": [self.message.cc] if self.message.cc else [],
            "message-id": [self.message.message_id] if self.message.message_id else [],
            "in-reply-to": [self.message.in_reply_to] if self.message.in_reply_to else [],
            "references": [self.message.references] if self.message.references else [],
        }
        if low in self._headers_map:
            return Tri.TRUE, self._headers_map[low]
        if self.full_headers_loaded:
            if low in basic and not self._headers_map:
                return Tri.TRUE, basic[low]
            return Tri.TRUE, []
        if low in basic:
            return Tri.TRUE, basic[low]
        return Tri.UNKNOWN, []

    def all_header_lines(self) -> tuple[Tri, list[str]]:
        if not self.full_headers_loaded:
            return Tri.UNKNOWN, []
        lines = []
        for k, vals in self._headers_map.items():
            for v in vals:
                lines.append(f"{k}: {v}")
        if not lines:
            for k, v in (("from", self.message.from_addr), ("to", self.message.to),
                         ("cc", self.message.cc), ("subject", self.message.subject)):
                if v:
                    lines.append(f"{k}: {v}")
        return Tri.TRUE, lines

    def body_text(self) -> tuple[Tri, str]:
        if self._encrypted or self._rights_protected:
            return Tri.UNKNOWN, ""
        if not self.body_loaded or self._parsed_mime is None:
            return Tri.UNKNOWN, ""
        # Evaluate readable body text once across alternative formats (excluding attached_text).
        full = self._parsed_mime.text
        if self._parsed_mime.attached_text and full.endswith(self._parsed_mime.attached_text):
            full = full[:len(full) - len(self._parsed_mime.attached_text)].rstrip()
        return Tri.TRUE, _nfc(full)

    def attachments_meta(self) -> tuple[Tri, list[AttachmentMeta]]:
        if not self.body_loaded or self._attachments_meta is None:
            return Tri.UNKNOWN, []
        return Tri.TRUE, self._attachments_meta

    def _initial_importance(self) -> str:
        ok, imp = self.header_values("importance")
        if ok is Tri.TRUE and imp:
            v = imp[0].lower()
            if "high" in v:
                return "high"
            if "low" in v:
                return "low"
        ok_p, prio = self.header_values("x-priority")
        if ok_p is Tri.TRUE and prio:
            v = prio[0].strip()[:1]
            if v in ("1", "2"):
                return "high"
            if v in ("4", "5"):
                return "low"
        ok_p2, prio2 = self.header_values("priority")
        if ok_p2 is Tri.TRUE and prio2:
            v = prio2[0].lower()
            if "urgent" in v:
                return "high"
            if "non-urgent" in v:
                return "low"
        return "normal"

    def _initial_sensitivity(self) -> str:
        ok, vals = self.header_values("sensitivity")
        if ok is Tri.TRUE and vals:
            v = vals[0].strip().lower()
            for choice in ("personal", "private", "company-confidential"):
                if choice in v:
                    return choice
        return "normal"

    def sent_timestamp(self) -> tuple[Tri, float | None]:
        if self.direction == DIRECTION_OUTGOING:
            return Tri.TRUE, self.message.date_ts or self.now_ts
        ok, vals = self.header_values("date")
        if ok is Tri.UNKNOWN:
            return Tri.UNKNOWN, None
        if not vals or not vals[0].strip():
            return Tri.TRUE, None
        try:
            return Tri.TRUE, parsedate_to_datetime(vals[0]).timestamp()
        except Exception:  # noqa: BLE001
            return Tri.TRUE, None

    def from_addresses(self) -> list[tuple[str, str]]:
        ok, vals = self.header_values("from")
        if ok is Tri.TRUE and vals and self._headers_map:
            parsed = _parse_addrs(", ".join(vals))
            if parsed:
                return parsed
        if self.message.from_addr or self.message.from_name:
            parsed = _parse_addrs(f"{self.message.from_name} <{self.message.from_addr}>"
                                  if self.message.from_name and "@" in self.message.from_addr
                                  else (self.message.from_addr or self.message.from_name))
            if parsed:
                return parsed
            return [(_nfc(self.message.from_name), _nfc(self.message.from_addr))]
        return []

    def recipient_addresses(self, where: str = "to_or_cc") -> tuple[Tri, list[tuple[str, str]]]:
        where = (where or "to_or_cc").lower()
        if where == "to":
            return Tri.TRUE, _parse_addrs(self.message.to)
        if where == "cc":
            return Tri.TRUE, _parse_addrs(self.message.cc)
        if where == "bcc":
            if self.bcc_text:
                return Tri.TRUE, _parse_addrs(self.bcc_text)
            if self.direction == DIRECTION_OUTGOING:
                return Tri.TRUE, []
            ok_b, bvals = self.header_values("bcc")
            if ok_b is Tri.UNKNOWN:
                return Tri.UNKNOWN, []
            if bvals:
                return Tri.TRUE, _parse_addrs(", ".join(bvals))
            # Never infer hidden Bcc from missing To/Cc headers!
            return Tri.UNKNOWN, []
        return Tri.TRUE, _parse_addrs(self.message.to) + _parse_addrs(self.message.cc)

    def detect_message_types(self) -> tuple[Tri, set[str]]:
        """Detect message types honestly from MIME structure and standard headers."""
        types: set[str] = set()
        subj = (self.message.subject or "").strip()
        if self.message.in_reply_to or re.match(r"^\s*(re|aw|sv)\s*:", subj, re.I):
            types.add("reply")
        if re.match(r"^\s*(fwd?|wg|tr)\s*:", subj, re.I):
            types.add("forward")

        if not self.full_headers_loaded:
            return Tri.UNKNOWN, types

        auto_sub = " ".join(self._headers_map.get("auto-submitted", [])).lower()
        cclass = " ".join(self._headers_map.get("content-class", [])).lower()
        x_auto_sup = " ".join(self._headers_map.get("x-auto-response-suppress", [])).lower()
        precedence = " ".join(self._headers_map.get("precedence", [])).lower()
        ctype = (self._email_obj.get_content_type().lower() if self._email_obj else "")

        if "auto-forwarded" in auto_sub or self._headers_map.get("resent-from") or \
                self._headers_map.get("x-forwarded-to") or self._headers_map.get("x-forwarded-for"):
            types.add("auto_forward")
            types.add("forward")
        if "auto-replied" in auto_sub or "auto-generated" in auto_sub or \
                self._headers_map.get("x-autoreply") or self._headers_map.get("x-autorespond"):
            types.add("auto_reply")
        if "urn:content-classes:oof" in cclass or "oof" in x_auto_sup or \
                ("auto-replied" in auto_sub and re.search(r"\b(out of office|automatic reply|auto-reply|vacation)\b", subj, re.I)):
            types.add("out_of_office")
            types.add("auto_reply")

        if self._signed:
            types.add("signed")
        if self._encrypted:
            types.add("encrypted")
        if self._rights_protected:
            types.add("rights_protected")
        if "voice" in cclass:
            types.add("voicemail")
        if "approval" in cclass or self._headers_map.get("x-ms-exchange-organization-approval-initiator"):
            types.add("approval_request")
        if " recall" in cclass or "voting" in cclass or self._headers_map.get("x-ms-exchange-voting-response"):
            types.add("voting_response")
        if "task" in cclass:
            types.add("task_request")

        if ctype == "multipart/report" and self._email_obj is not None:
            rtype = (self._email_obj.get_param("report-type") or "").lower()
            if "disposition-notification" in rtype:
                types.add("read_receipt")
            elif "delivery-status" in rtype:
                if not self.body_loaded:
                    return Tri.UNKNOWN, types
                raw_text = (self.raw_message or b"").decode("latin-1", "replace").lower()
                if re.search(r"action\s*:\s*failed", raw_text):
                    types.add("delivery_failure")
                elif re.search(r"action\s*:\s*(delivered|relayed|expanded)", raw_text):
                    types.add("delivery_receipt")
                else:
                    types.add("delivery_failure")

        # Calendar / iMIP inspection requires parts if multipart, or Content-Class / Content-Type
        has_cal_hint = ("calendarmessage" in cclass or ctype == "text/calendar" or
                        "calendar" in " ".join(self._headers_map.get("content-type", [])).lower() or
                        ctype.startswith("multipart/"))
        if self.body_loaded and self._email_obj is not None:
            for part in self._email_obj.walk():
                if (part.get_content_type() or "").lower() == "text/calendar":
                    method = (part.get_param("method") or "").upper()
                    cal_body = mime._content(part).upper()
                    if "BEGIN:VTODO" in cal_body:
                        types.add("task_request")
                    if not method:
                        m = re.search(r"^METHOD:([A-Z]+)", cal_body, re.M)
                        method = m.group(1) if m else ""
                    if method == "CANCEL":
                        types.add("meeting_cancellation")
                    elif method == "REPLY":
                        types.add("meeting_response")
                    elif method in ("REQUEST", "PUBLISH"):
                        seq_m = re.search(r"^SEQUENCE:(\d+)", cal_body, re.M)
                        if seq_m and int(seq_m.group(1)) > 0:
                            types.add("meeting_update")
                        types.add("meeting_request")
        elif has_cal_hint and not self.body_loaded:
            # Body might contain text/calendar part.
            if "calendarmessage" in cclass:
                return Tri.UNKNOWN, types

        if not (types - {"reply", "forward", "signed"}) and precedence not in ("bulk", "junk"):
            types.add("ordinary")
        elif not types:
            types.add("ordinary")
        return Tri.TRUE, types


# =============================================================================================
# Matching Engine
# =============================================================================================

def _norm_text(s: str, case_sensitive: bool) -> str:
    t = _nfc(s)
    return t if case_sensitive else t.casefold()


def _match_single_text(haystack: str, needle: str, op: str, case_sensitive: bool) -> bool:
    h = _norm_text(haystack, case_sensitive)
    n = _norm_text(needle, case_sensitive)
    if op == "is":
        return h == n
    if op == "contains":
        return n in h
    if op == "starts_with":
        return h.startswith(n)
    if op == "ends_with":
        return h.endswith(n)
    if op == "whole_word":
        flags = 0 if case_sensitive else re.IGNORECASE
        pattern = r"(?<!\w)" + re.escape(_nfc(needle)) + r"(?!\w)"
        return bool(re.search(pattern, _nfc(haystack), flags))
    return False


def _eval_text_targets(targets: list[str], cond: Condition, label: str) -> EvalNode:
    op = cond.operator
    if op == "is_present":
        ok = any(bool(t.strip()) for t in targets)
        return EvalNode(Tri.TRUE if ok else Tri.FALSE, label,
                        f"{label} is {'present' if ok else 'absent'}.")
    if op == "is_absent":
        ok = not any(bool(t.strip()) for t in targets)
        return EvalNode(Tri.TRUE if ok else Tri.FALSE, label,
                        f"{label} is {'absent' if ok else 'present'}.")
    alts = [v for v in cond.values if v != ""]
    if not alts:
        return EvalNode(Tri.FALSE, label, f"{label} has no comparison value.")
    if op in ("is_not", "does_not_contain"):
        pos_op = "is" if op == "is_not" else "contains"
        for alt in alts:
            for t in targets:
                if _match_single_text(t, alt, pos_op, cond.case_sensitive):
                    return EvalNode(Tri.FALSE, label, f"{label} matched excluded value {alt!r}.")
        return EvalNode(Tri.TRUE, label, f"{label} matched none of {alts!r}.")
    for alt in alts:
        for t in targets:
            if _match_single_text(t, alt, op, cond.case_sensitive):
                return EvalNode(Tri.TRUE, label, f"{label} matched {alt!r}.")
    return EvalNode(Tri.FALSE, label, f"{label} did not match {alts!r}.")


def _expand_people_targets(values: list[str], ctx: MessageContext, expand_members: bool) -> set[str]:
    addrs: set[str] = set()
    for v in values:
        raw = v.strip()
        if not raw:
            continue
        grp = None
        if raw.lower().startswith("group:"):
            grp = ctx.contact_groups.get(raw[6:].strip()) or ctx.contact_groups.get(raw[6:].strip().casefold())
        elif raw.casefold() in ctx.contact_groups:
            grp = ctx.contact_groups[raw.casefold()]
        if grp is not None:
            if expand_members:
                for m in grp.members:
                    for _, a in _parse_addrs(m):
                        if a:
                            addrs.add(a.casefold())
                    if "@" in m and not _parse_addrs(m):
                        addrs.add(m.strip().casefold())
            if grp.group_address and (not expand_members or not grp.members):
                addrs.add(grp.group_address.strip().casefold())
            elif grp.group_address and expand_members:
                addrs.add(grp.group_address.strip().casefold())
            continue
        parsed = _parse_addrs(raw)
        if parsed:
            for _, a in parsed:
                if a:
                    addrs.add(a.casefold())
        else:
            addrs.add(raw.casefold())
    return addrs


def _match_domain(addr_domain: str, target_domain: str, include_subdomains: bool) -> bool:
    td = _domain_of("x@" + target_domain.lstrip("@."))
    if not addr_domain or not td:
        return False
    if addr_domain == td:
        return True
    if include_subdomains and addr_domain.endswith("." + td):
        return True
    return False


def _eval_numeric(val: float, cond: Condition, label: str, scale: float = 1.0) -> EvalNode:
    op = cond.operator
    try:
        nums = [float(v) * scale for v in cond.values if str(v).strip() != ""]
    except ValueError:
        return EvalNode(Tri.FALSE, label, f"Invalid number in {label}.")
    if not nums or (op == "between" and len(nums) < 2):
        return EvalNode(Tri.FALSE, label, f"Missing numeric bound in {label}.")
    if op == "is":
        ok = val == nums[0]
    elif op == "is_not":
        ok = val != nums[0]
    elif op == "at_least":
        ok = val >= nums[0]
    elif op == "at_most":
        ok = val <= nums[0]
    elif op == "between":
        ok = nums[0] <= val <= nums[1]
    else:
        ok = False
    return EvalNode(Tri.TRUE if ok else Tri.FALSE, label,
                    f"{label}: value {val:g} {'matched' if ok else 'did not match'} {op} {cond.values}.")


def _local_day_bounds(ymd: str, tz) -> tuple[float, float]:
    d = datetime.strptime(ymd.strip(), "%Y-%m-%d")
    start = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz)
    nxt = d + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, 0, 0, 0, tzinfo=tz)
    return start.timestamp(), end.timestamp()


def _eval_date(ts: float | None, cond: Condition, label: str, now_ts: float) -> EvalNode:
    op = cond.operator
    if op == "is_present":
        return EvalNode(Tri.TRUE if ts else Tri.FALSE, label,
                        f"{label} is {'present' if ts else 'absent'}.")
    if op == "is_absent":
        return EvalNode(Tri.TRUE if not ts else Tri.FALSE, label,
                        f"{label} is {'absent' if not ts else 'present'}.")
    if not ts or ts <= 0:
        return EvalNode(Tri.FALSE, label, f"{label} has no valid date on the message.")
    tz = datetime.fromtimestamp(now_ts).astimezone().tzinfo
    tz_name = cond.extra.get("timezone")
    if tz_name:
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(str(tz_name))
        except Exception:  # noqa: BLE001
            pass
    try:
        b0_start, b0_end = _local_day_bounds(cond.values[0], tz)
        if op == "is":
            ok = b0_start <= ts < b0_end
        elif op == "before":
            ok = ts < b0_start
        elif op == "after":
            ok = ts >= b0_end
        elif op == "between":
            _, b1_end = _local_day_bounds(cond.values[1], tz)
            ok = b0_start <= ts < b1_end
        else:
            ok = False
    except (IndexError, ValueError, OverflowError, OSError):
        return EvalNode(Tri.FALSE, label, f"Invalid date bound in {label}.")
    msg_day = datetime.fromtimestamp(ts, tz=tz).strftime("%Y-%m-%d %H:%M %Z")
    return EvalNode(Tri.TRUE if ok else Tri.FALSE, label,
                    f"{label} ({msg_day}) {'matched' if ok else 'did not match'} {op} {cond.values}.")


def evaluate_condition(cond: Condition, ctx: MessageContext) -> EvalNode:
    f = cond.field
    op = cond.operator
    label = describe_condition(cond)

    if f == "account":
        targets = {v.strip() for v in cond.values}
        hit = ctx.account.id in targets or ctx.account.email.casefold() in {t.casefold() for t in targets}
        ok = hit if op == "is" else not hit
        return EvalNode(Tri.TRUE if ok else Tri.FALSE, label, f"Account is {ctx.account.name}.")

    if f == "mailbox":
        targets = {v.strip() for v in cond.values}
        hit = ctx.current_folder in targets or ctx.current_folder.casefold() in {t.casefold() for t in targets}
        ok = hit if op == "is" else not hit
        return EvalNode(Tri.TRUE if ok else Tri.FALSE, label, f"Source folder is {ctx.current_folder}.")

    if f == "sending_identity":
        ident = (ctx.sending_identity or ctx.account.email).casefold()
        targets = _expand_people_targets(cond.values, ctx, cond.expand_group_members)
        hit = ident in targets
        ok = hit if op == "is" else not hit
        return EvalNode(Tri.TRUE if ok else Tri.FALSE, label, f"Identity is {ident}.")

    if f == "this_computer_only":
        return EvalNode(Tri.TRUE, label, "Checked against this computer's identifier.")

    if f in ("from_people", "sender_exact"):
        senders = {a.casefold() for _, a in ctx.from_addresses() if "@" in a}
        targets = _expand_people_targets(cond.values, ctx, cond.expand_group_members)
        hit = bool(senders & targets)
        ok = hit if op == "is" else not hit
        return EvalNode(Tri.TRUE if ok else Tri.FALSE, label,
                        f"Sender addresses {sorted(senders)} {'matched' if ok else 'did not match'}.")

    if f == "sender_address_book":
        mode = (cond.values[0] if cond.values else "known").lower()
        senders = {a.casefold() for _, a in ctx.from_addresses() if "@" in a}
        if mode == "group":
            grp_key = str(cond.extra.get("group") or "")
            targets = _expand_people_targets([f"group:{grp_key}"], ctx, True)
            ok = bool(senders & targets)
            return EvalNode(Tri.TRUE if ok else Tri.FALSE, label,
                            f"Sender {'is' if ok else 'is not'} in group {grp_key!r}.")
        sources = {ctx.known_contacts[s] for s in senders if s in ctx.known_contacts}
        if mode == "known":
            ok = bool(sources)
        elif mode == "unknown":
            ok = not bool(sources)
        elif mode in ("google", "mail"):
            ok = mode in sources
        else:
            ok = False
        return EvalNode(Tri.TRUE if ok else Tri.FALSE, label,
                        f"Sender contact sources: {sorted(sources) or 'none'}.")

    if f == "sender_contains":
        addrs = [a for _, a in ctx.from_addresses() if "@" in a]
        return _eval_text_targets(addrs, cond, label)

    if f == "sender_domain":
        doms = [_domain_of(a) for _, a in ctx.from_addresses() if "@" in a]
        doms = [d for d in doms if d]
        if op == "is_not":
            hit = any(_match_domain(d, v, cond.include_subdomains) for d in doms for v in cond.values)
            return EvalNode(Tri.FALSE if hit else Tri.TRUE, label,
                            f"Sender domain {doms} {'matched excluded' if hit else 'did not match excluded'} {cond.values}.")
        hit = any(_match_domain(d, v, cond.include_subdomains) for d in doms for v in cond.values)
        return EvalNode(Tri.TRUE if hit else Tri.FALSE, label,
                        f"Sender domain {doms} {'matched' if hit else 'did not match'} {cond.values}.")

    if f == "sender_display_name":
        names = [n for n, _ in ctx.from_addresses() if n]
        return _eval_text_targets(names, cond, label)

    if f in ("reply_to", "sender_header"):
        hdr_name = "reply-to" if f == "reply_to" else "sender"
        st, vals = ctx.header_values(hdr_name)
        if st is Tri.UNKNOWN:
            return EvalNode(Tri.UNKNOWN, label, f"Header {hdr_name} has not been downloaded yet.", {"headers"})
        addrs = [a for _, a in _parse_addrs(", ".join(vals)) if a] if op in ("is", "is_not") else vals
        if op in ("is", "is_not") and vals and op in ("is", "is_not"):
            targets = _expand_people_targets(cond.values, ctx, cond.expand_group_members)
            hit = bool({a.casefold() for a in addrs} & targets)
            ok = hit if op == "is" else not hit
            return EvalNode(Tri.TRUE if ok else Tri.FALSE, label, f"{hdr_name} addresses: {addrs}.")
        return _eval_text_targets(vals, cond, label)

    if f == "sent_to":
        where = str(cond.extra.get("where") or "to_or_cc")
        st, recips = ctx.recipient_addresses(where)
        if st is Tri.UNKNOWN:
            return EvalNode(Tri.UNKNOWN, label, f"Recipient field '{where}' is unavailable.", {"headers"})
        addrs = {a.casefold() for _, a in recips if "@" in a}
        targets = _expand_people_targets(cond.values, ctx, cond.expand_group_members)
        hit = bool(addrs & targets)
        ok = hit if op == "is" else not hit
        return EvalNode(Tri.TRUE if ok else Tri.FALSE, label,
                        f"Recipients in {where} ({sorted(addrs)}) {'matched' if ok else 'did not match'}.")

    if f == "recipient_contains":
        where = str(cond.extra.get("where") or "to_or_cc")
        st, recips = ctx.recipient_addresses(where)
        if st is Tri.UNKNOWN:
            return EvalNode(Tri.UNKNOWN, label, f"Recipient field '{where}' is unavailable.", {"headers"})
        return _eval_text_targets([a for _, a in recips if a], cond, label)

    if f == "recipient_domain":
        where = str(cond.extra.get("where") or "to_or_cc")
        st, recips = ctx.recipient_addresses(where)
        if st is Tri.UNKNOWN:
            return EvalNode(Tri.UNKNOWN, label, f"Recipient field '{where}' is unavailable.", {"headers"})
        doms = [d for _, a in recips if (d := _domain_of(a))]
        if not doms:
            return EvalNode(Tri.TRUE if op == "is_not" else Tri.FALSE, label, "No recipient domains present.")
        hit = any(_match_domain(d, v, cond.include_subdomains) for d in doms for v in cond.values)
        ok = (not hit) if op == "is_not" else hit
        return EvalNode(Tri.TRUE if ok else Tri.FALSE, label,
                        f"Recipient domains {doms} {'matched' if ok else 'did not match'} {cond.values}.")

    if f == "me_recipient":
        mode = (cond.values[0] if cond.values else "on_to_or_cc").lower()
        own = ctx.account.own_addresses
        to_addrs = [a.casefold() for _, a in _parse_addrs(ctx.message.to) if "@" in a]
        cc_addrs = [a.casefold() for _, a in _parse_addrs(ctx.message.cc) if "@" in a]
        on_to = any(a in own for a in to_addrs)
        on_cc = any(a in own for a in cc_addrs)
        all_vis = to_addrs + cc_addrs
        if mode == "only_recipient":
            ok = bool(all_vis) and all(a in own for a in all_vis) and len(set(all_vis)) >= 1 and len(all_vis) == 1
        elif mode == "on_to":
            ok = on_to
        elif mode == "on_cc":
            ok = on_cc
        elif mode == "on_to_or_cc":
            ok = on_to or on_cc
        elif mode == "absent_from_to":
            ok = not on_to
        elif mode == "absent_from_to_and_cc":
            ok = not (on_to or on_cc)
        else:
            ok = False
        return EvalNode(Tri.TRUE if ok else Tri.FALSE, label,
                        f"Visible To={to_addrs}, Cc={cc_addrs}, my identities={sorted(own)}.")

    if f == "mailing_list":
        st1, lid = ctx.header_values("list-id")
        st2, lpost = ctx.header_values("list-post")
        if st1 is Tri.UNKNOWN or st2 is Tri.UNKNOWN:
            return EvalNode(Tri.UNKNOWN, label, "Mailing-list headers not downloaded yet.", {"headers"})
        return _eval_text_targets(lid + lpost, cond, label)

    if f == "named_header":
        hdr = str(cond.extra.get("header") or "").strip()
        if not hdr:
            return EvalNode(Tri.FALSE, label, "No header name configured.")
        st, vals = ctx.header_values(hdr)
        if st is Tri.UNKNOWN:
            return EvalNode(Tri.UNKNOWN, label, f"Header {hdr!r} not downloaded yet.", {"headers"})
        return _eval_text_targets(vals, cond, label)

    if f == "subject":
        return _eval_text_targets([ctx.message.subject or ""], cond, label)

    if f == "body":
        st, btext = ctx.body_text()
        if st is Tri.UNKNOWN:
            why = ("Message body is encrypted or rights-protected and cannot be read."
                   if (ctx._encrypted or ctx._rights_protected)
                   else "Message body has not been downloaded yet.")
            missing = set() if (ctx._encrypted or ctx._rights_protected) else {"body"}
            return EvalNode(Tri.UNKNOWN, label, why, missing)
        return _eval_text_targets([btext], cond, label)

    if f == "subject_or_body":
        # Short-circuit on Subject first so we don't fetch bodies unnecessarily!
        pos_op = "contains" if op == "does_not_contain" else op
        pos_cond = Condition("subject", pos_op, cond.values, case_sensitive=cond.case_sensitive)
        subj_hit = _eval_text_targets([ctx.message.subject or ""], pos_cond, "Subject")
        if op == "does_not_contain":
            if subj_hit.result is Tri.TRUE:
                return EvalNode(Tri.FALSE, label, "Subject contained excluded text.")
            st, btext = ctx.body_text()
            if st is Tri.UNKNOWN:
                missing = set() if (ctx._encrypted or ctx._rights_protected) else {"body"}
                return EvalNode(Tri.UNKNOWN, label, "Body unavailable to confirm absence of text.", missing)
            body_res = _eval_text_targets([btext], cond, label)
            return body_res
        else:
            if subj_hit.result is Tri.TRUE:
                return EvalNode(Tri.TRUE, label, f"Subject matched ({subj_hit.reason}).")
            st, btext = ctx.body_text()
            if st is Tri.UNKNOWN:
                missing = set() if (ctx._encrypted or ctx._rights_protected) else {"body"}
                return EvalNode(Tri.UNKNOWN, label, "Subject did not match and body is unavailable.", missing)
            return _eval_text_targets([btext], Condition("body", pos_op, cond.values,
                                                         case_sensitive=cond.case_sensitive), label)

    if f == "all_headers":
        st, lines = ctx.all_header_lines()
        if st is Tri.UNKNOWN:
            return EvalNode(Tri.UNKNOWN, label, "Full headers not downloaded yet.", {"headers"})
        return _eval_text_targets(["\n".join(lines)], cond, label)

    if f == "has_attachment":
        mode = (cond.values[0] if cond.values else "has_files").lower()
        if ctx.body_loaded:
            _, metas = ctx.attachments_meta()
            files = [a for a in metas if not a.is_inline_image]
            inlines = [a for a in metas if a.is_inline_image]
            if mode == "has_files":
                ok = len(files) > 0
            elif mode == "lacks_files":
                ok = len(files) == 0
            elif mode == "has_inline_images":
                ok = len(inlines) > 0
            else:
                ok = False
            return EvalNode(Tri.TRUE if ok else Tri.FALSE, label,
                            f"{len(files)} file attachments, {len(inlines)} inline images.")
        # When body is not loaded, header heuristic cannot distinguish inline cid: images from files reliably
        if mode == "has_inline_images":
            return EvalNode(Tri.UNKNOWN, label, "MIME structure needed to inspect inline images.", {"body"})
        if ctx.message.has_attachment:
            # multipart/mixed might be inline-only or real attachment: download MIME structure to be certain
            return EvalNode(Tri.UNKNOWN, label, "MIME parts needed to confirm ordinary file attachments.", {"body"})
        # Content-Type was plain text / multipart/alternative without attachment indicator
        ok = (mode == "lacks_files")
        return EvalNode(Tri.TRUE if ok else Tri.FALSE, label, "Header Content-Type has no file attachments.")

    if f in ("attachment_count", "attachment_name", "attachment_extension", "attachment_mime_type", "attachment_size"):
        st, metas = ctx.attachments_meta()
        if st is Tri.UNKNOWN:
            if not ctx.message.has_attachment and f == "attachment_count":
                return _eval_numeric(0, cond, label)
            return EvalNode(Tri.UNKNOWN, label, "MIME attachment metadata requires message download.", {"body"})
        files = [a for a in metas if not a.is_inline_image]
        if f == "attachment_count":
            return _eval_numeric(len(files), cond, label)
        if f == "attachment_name":
            return _eval_text_targets([a.filename for a in files], cond, label)
        if f == "attachment_extension":
            exts = [a.extension for a in files if a.extension]
            norm_cond = Condition(f, op, [("." + v.lstrip(".")) if v.strip() else v for v in cond.values],
                                  case_sensitive=False)
            return _eval_text_targets(exts, norm_cond, label)
        if f == "attachment_mime_type":
            return _eval_text_targets([a.content_type for a in files], cond, label)
        if f == "attachment_size":
            unit = str(cond.extra.get("unit") or "bytes").lower()
            scale = 1024 * 1024 if unit == "mb" else (1024 if unit == "kb" else 1.0)
            if not files:
                return EvalNode(Tri.FALSE, label, "Message has no file attachments.")
            results = [_eval_numeric(a.size, cond, label, scale=scale) for a in files]
            if op == "is_not":
                ok = all(r.result is Tri.TRUE for r in results)
            else:
                ok = any(r.result is Tri.TRUE for r in results)
            return EvalNode(Tri.TRUE if ok else Tri.FALSE, label,
                            f"Attachment sizes {[a.size for a in files]} bytes.")

    if f == "message_size":
        unit = str(cond.extra.get("unit") or "bytes").lower()
        scale = 1024 * 1024 if unit == "mb" else (1024 if unit == "kb" else 1.0)
        size = ctx.message.size or (len(ctx.raw_message) if ctx.raw_message else 0)
        return _eval_numeric(size, cond, label, scale=scale)

    if f == "received_date":
        return _eval_date(ctx.message.date_ts, cond, label, ctx.now_ts)

    if f == "sent_date":
        st, ts = ctx.sent_timestamp()
        if st is Tri.UNKNOWN:
            return EvalNode(Tri.UNKNOWN, label, "Date header not downloaded yet.", {"headers"})
        return _eval_date(ts, cond, label, ctx.now_ts)

    if f == "relative_age_days":
        if not ctx.message.date_ts:
            return EvalNode(Tri.FALSE, label, "Message has no timestamp.")
        age_days = max(0.0, (ctx.now_ts - ctx.message.date_ts) / 86400.0)
        return _eval_numeric(age_days, cond, label)

    if f == "time_window":
        ts = ctx.message.date_ts or ctx.now_ts
        if len(cond.values) < 2:
            return EvalNode(Tri.FALSE, label, "Time window requires start and end HH:MM.")
        try:
            sh, sm = (int(x) for x in cond.values[0].split(":"))
            eh, em = (int(x) for x in cond.values[1].split(":"))
            start_m, end_m = sh * 60 + sm, eh * 60 + em
        except ValueError:
            return EvalNode(Tri.FALSE, label, "Invalid HH:MM in time window.")
        lt = datetime.fromtimestamp(ts).astimezone()
        cur_m = lt.hour * 60 + lt.minute
        if start_m <= end_m:
            ok = start_m <= cur_m <= end_m
        else:  # Overnight window, e.g. 22:00 to 06:00
            ok = cur_m >= start_m or cur_m <= end_m
        return EvalNode(Tri.TRUE if ok else Tri.FALSE, label,
                        f"Local time {lt.strftime('%H:%M')} {'is' if ok else 'is not'} in {cond.values[0]}..{cond.values[1]}.")

    if f == "importance":
        if not ctx.full_headers_loaded and ctx.direction == DIRECTION_INCOMING and ctx.working_importance == "normal":
            return EvalNode(Tri.UNKNOWN, label, "Importance headers not downloaded yet.", {"headers"})
        targets = {v.strip().lower() for v in cond.values}
        hit = ctx.working_importance.lower() in targets
        ok = hit if op == "is" else not hit
        return EvalNode(Tri.TRUE if ok else Tri.FALSE, label, f"Importance is {ctx.working_importance}.")

    if f == "sensitivity":
        if not ctx.full_headers_loaded and ctx.direction == DIRECTION_INCOMING and ctx.working_sensitivity == "normal":
            return EvalNode(Tri.UNKNOWN, label, "Sensitivity header not downloaded yet.", {"headers"})
        targets = {v.strip().lower() for v in cond.values}
        hit = ctx.working_sensitivity.lower() in targets
        ok = hit if op == "is" else not hit
        return EvalNode(Tri.TRUE if ok else Tri.FALSE, label, f"Sensitivity is {ctx.working_sensitivity}.")

    if f == "security_label":
        st1, sl1 = ctx.header_values("security-label")
        st2, sl2 = ctx.header_values("x-ms-exchange-organization-sensitivity")
        if st1 is Tri.UNKNOWN or st2 is Tri.UNKNOWN:
            return EvalNode(Tri.UNKNOWN, label, "Security label headers not downloaded yet.", {"headers"})
        return _eval_text_targets(sl1 + sl2, cond, label)

    if f == "read_state":
        want_read = (cond.values[0] if cond.values else "unread").lower() == "read"
        is_read = "\\seen" in ctx.flags
        ok = (is_read == want_read)
        return EvalNode(Tri.TRUE if ok else Tri.FALSE, label, f"Message is {'read' if is_read else 'unread'}.")

    if f == "flag_state":
        mode = (cond.values[0] if cond.values else "flagged").lower()
        is_flagged = "\\flagged" in ctx.flags or bool(ctx.follow_up.get("action"))
        is_completed = bool(ctx.follow_up.get("completed"))
        if mode == "completed":
            ok = is_completed
        elif mode == "flagged":
            ok = is_flagged and not is_completed
        else:
            ok = not is_flagged
        return EvalNode(Tri.TRUE if ok else Tri.FALSE, label,
                        f"Flagged={is_flagged}, completed={is_completed}.")

    if f == "follow_up_action":
        act = str(ctx.follow_up.get("action") or "")
        return _eval_text_targets([act] if act else [], cond, label)

    if f == "follow_up_due":
        due_ts = ctx.follow_up.get("due_ts")
        return _eval_date(float(due_ts) if due_ts else None, cond, label, ctx.now_ts)

    if f == "categories":
        cats_cf = {c.casefold() for c in ctx.categories}
        if op == "any_category":
            ok = len(cats_cf) > 0
            return EvalNode(Tri.TRUE if ok else Tri.FALSE, label, f"Categories: {sorted(ctx.categories)}.")
        if op == "no_category":
            ok = len(cats_cf) == 0
            return EvalNode(Tri.TRUE if ok else Tri.FALSE, label, f"Categories: {sorted(ctx.categories)}.")
        wanted = {v.strip().casefold() for v in cond.values if v.strip()}
        if op == "has_none_of":
            ok = not bool(cats_cf & wanted)
        else:
            ok = bool(cats_cf & wanted)
        return EvalNode(Tri.TRUE if ok else Tri.FALSE, label,
                        f"Categories {sorted(ctx.categories)} vs {cond.values}.")

    if f == "message_class":
        st, cc = ctx.header_values("content-class")
        st2, xmc = ctx.header_values("x-message-class")
        st3, ct = ctx.header_values("content-type")
        if st is Tri.UNKNOWN or st2 is Tri.UNKNOWN:
            return EvalNode(Tri.UNKNOWN, label, "Content-Class headers not downloaded yet.", {"headers"})
        targets = cc + xmc + [c.split(";", 1)[0].strip() for c in ct]
        return _eval_text_targets(targets, cond, label)

    if f == "message_type":
        st, types = ctx.detect_message_types()
        wanted = {v.strip().lower() for v in cond.values if v.strip()}
        if op == "is":
            if types & wanted:
                return EvalNode(Tri.TRUE, label, f"Detected message types: {sorted(types)}.")
            if st is Tri.UNKNOWN:
                return EvalNode(Tri.UNKNOWN, label, "Full headers/MIME needed to confirm message type.",
                                {"headers", "body"} if ctx.full_headers_loaded else {"headers"})
            return EvalNode(Tri.FALSE, label, f"Detected message types: {sorted(types)}.")
        else:  # is_not
            if types & wanted:
                return EvalNode(Tri.FALSE, label, f"Message matched excluded type in {sorted(types)}.")
            if st is Tri.UNKNOWN:
                return EvalNode(Tri.UNKNOWN, label, "Full headers/MIME needed to rule out message type.",
                                {"headers", "body"} if ctx.full_headers_loaded else {"headers"})
            return EvalNode(Tri.TRUE, label, f"Detected message types {sorted(types)} excluded {sorted(wanted)}.")

    return EvalNode(Tri.UNKNOWN, label, f"Unsupported condition field {f!r}.")


def evaluate_group(group: RuleGroup, ctx: MessageContext, *, empty_value: Tri) -> EvalNode:
    if group.is_empty():
        return EvalNode(empty_value, "No criteria",
                        "Applies to every message." if empty_value is Tri.TRUE else "No exceptions.")
    children: list[EvalNode] = []
    missing: set[str] = set()
    for item in group.items:
        if isinstance(item, Condition):
            node = evaluate_condition(item, ctx)
        else:
            node = evaluate_group(item, ctx, empty_value=Tri.TRUE if item.op == "all" else Tri.FALSE)
        children.append(node)
        missing |= node.missing_data

    child_results = [c.result for c in children]
    if group.op == "all":
        res = tri_and(child_results)
        # If already FALSE, missing data in sibling branches was not needed!
        if res is not Tri.UNKNOWN:
            missing = set()
        summary = "Match all (AND)"
    elif group.op == "any":
        res = tri_or(child_results)
        if res is not Tri.UNKNOWN:
            missing = set()
        summary = "Match any (OR)"
    elif group.op == "not":
        inner = tri_and(child_results) if len(child_results) > 1 else child_results[0]
        res = ~inner
        if res is not Tri.UNKNOWN:
            missing = set()
        summary = "Negate (NOT)"
    else:
        res = Tri.UNKNOWN
        summary = f"Unknown operator {group.op}"
    return EvalNode(res, summary, f"{summary} -> {res.value}", missing, children)


def evaluate_rule(rule: Rule, ctx: MessageContext, *, ignore_enabled: bool = False) -> RuleEvalResult:
    """Evaluate a single rule against `ctx`, respecting tri-state conditions and exceptions."""
    if not ignore_enabled and not rule.enabled:
        return RuleEvalResult(rule.id, rule.name, "disabled", explanation="Rule is disabled.")
    if rule.needs_repair:
        return RuleEvalResult(rule.id, rule.name, "broken",
                              explanation=f"Rule needs repair: {rule.needs_repair}")
    if rule.direction != ctx.direction:
        return RuleEvalResult(rule.id, rule.name, "failed",
                              explanation=f"Direction mismatch ({rule.direction} vs {ctx.direction}).")
    if rule.account_id and rule.account_id != ctx.account.id:
        return RuleEvalResult(rule.id, rule.name, "failed",
                              explanation="Rule belongs to another account.")
    if rule.this_computer_only and rule.machine_id and ctx.current_machine_id and \
            rule.machine_id != ctx.current_machine_id:
        return RuleEvalResult(rule.id, rule.name, "failed",
                              explanation="Rule is restricted to another computer.")

    cond_node = evaluate_group(rule.conditions, ctx, empty_value=Tri.TRUE)
    if cond_node.result is Tri.FALSE:
        return RuleEvalResult(rule.id, rule.name, "failed", cond_node, None, set(),
                              "Conditions did not match.")
    if cond_node.result is Tri.UNKNOWN:
        return RuleEvalResult(rule.id, rule.name, "pending", cond_node, None,
                              set(cond_node.missing_data),
                              "Rule evaluation deferred: required condition data is unavailable.")

    exc_node = evaluate_group(rule.exceptions, ctx, empty_value=Tri.FALSE)
    if exc_node.result is Tri.TRUE:
        return RuleEvalResult(rule.id, rule.name, "excluded", cond_node, exc_node, set(),
                              "Matched conditions, but vetoed by an exception (this rule skipped only).")
    if exc_node.result is Tri.UNKNOWN:
        # CRITICAL: An unknown exception must NEVER authorize an action.
        return RuleEvalResult(rule.id, rule.name, "pending", cond_node, exc_node,
                              set(exc_node.missing_data),
                              "Rule evaluation deferred: exception depends on unavailable or unreadable data.")

    return RuleEvalResult(rule.id, rule.name, "matched", cond_node, exc_node, set(),
                          "All conditions matched and no exception applied.")


# =============================================================================================
# Human-Readable Rule Descriptions, Suggested Naming, and Validation
# =============================================================================================

def describe_condition(cond: Condition, folder_names: dict[str, str] | None = None,
                       account_names: dict[str, str] | None = None) -> str:
    spec = CONDITION_SPECS.get(cond.field)
    fname = spec.label if spec else cond.field
    if cond.field == "named_header" and cond.extra.get("header"):
        fname = f"Header '{cond.extra['header']}'"
    elif cond.field in ("sent_to", "recipient_contains", "recipient_domain"):
        where = str(cond.extra.get("where") or "to_or_cc").replace("_", " ").upper()
        fname = f"{fname} ({where})"
    op_lbl = OPERATOR_LABELS.get(cond.operator, cond.operator)
    if cond.operator in UNARY_OPS:
        return f"{fname} {op_lbl}"
    if cond.field == "this_computer_only":
        return "on this computer only"
    vals = list(cond.values)
    if cond.field == "mailbox" and folder_names:
        vals = [folder_names.get(v, v) for v in vals]
    elif cond.field == "account" and account_names:
        vals = [account_names.get(v, v) for v in vals]
    elif spec and spec.choices:
        cmap = dict(spec.choices)
        vals = [cmap.get(v, v) for v in vals]
    if cond.operator == "between" and len(vals) >= 2:
        val_str = f"{vals[0]} and {vals[1]}"
    elif len(vals) == 1:
        val_str = f"'{vals[0]}'"
    else:
        joiner = " nor " if cond.operator in ("is_not", "does_not_contain", "has_none_of") else " or "
        val_str = joiner.join(f"'{v}'" for v in vals)
    unit = cond.extra.get("unit")
    if unit and cond.field in ("message_size", "attachment_size"):
        val_str += f" {str(unit).upper()}"
    qualifiers = []
    if cond.case_sensitive:
        qualifiers.append("case-sensitive")
    if cond.include_subdomains and cond.field in ("sender_domain", "recipient_domain"):
        qualifiers.append("including subdomains")
    if cond.field in ("from_people", "sent_to") and any(v.lower().startswith("group:") for v in cond.values):
        qualifiers.append("matching known group members" if cond.expand_group_members else "matching group address only")
    tail = f" ({', '.join(qualifiers)})" if qualifiers else ""
    return f"{fname} {op_lbl} {val_str}{tail}"


def describe_group(group: RuleGroup, indent: int = 0, folder_names: dict[str, str] | None = None,
                   account_names: dict[str, str] | None = None) -> str:
    if group.is_empty():
        return ""
    pad = "  " * indent
    if group.is_simple() and indent == 0:
        return "\n".join(f"  - {describe_condition(it, folder_names, account_names)}"
                         for it in group.items if isinstance(it, Condition))
    header = {"all": "ALL of the following match (AND):",
              "any": "ANY of the following match (OR):",
              "not": "NONE of the following match (NOT):"}.get(group.op, group.op)
    lines = [f"{pad}{header}"]
    for it in group.items:
        if isinstance(it, Condition):
            lines.append(f"{pad}  - {describe_condition(it, folder_names, account_names)}")
        else:
            lines.append(describe_group(it, indent + 1, folder_names, account_names))
    return "\n".join(lines)


def describe_action(action: RuleAction, folder_names: dict[str, str] | None = None,
                    template_names: dict[str, str] | None = None) -> str:
    if action.disabled_legacy_reason:
        return f"[Disabled] {action.disabled_legacy_reason}"
    spec = ACTION_SPECS.get(action.kind)
    label = spec.label if spec else action.kind
    p = action.params
    fmap = folder_names or {}
    tmap = template_names or {}
    if action.kind in ("move_to_folder", "copy_sent_to_folder"):
        dest = p.get("folder") or "(choose folder)"
        return f"{label} '{fmap.get(dest, dest)}'"
    if action.kind == "copy_to_folder":
        folders = p.get("folders") or ([p["folder"]] if p.get("folder") else [])
        shown = ", ".join(f"'{fmap.get(f, f)}'" for f in folders) or "(choose folder)"
        return f"Copy to {shown}"
    if action.kind in ("assign_categories", "remove_categories", "add_labels", "remove_labels"):
        items = p.get("categories") or p.get("labels") or []
        return f"{label}: {', '.join(items) or '(none)'}"
    if action.kind == "set_importance":
        return f"Set importance to {p.get('importance', 'normal')}"
    if action.kind == "set_sensitivity":
        return f"Set sensitivity to {p.get('sensitivity', 'normal')}"
    if action.kind == "flag_for_followup":
        act = p.get("action_text") or "Follow up"
        due = p.get("due_date") if p.get("due_preset") == "custom" else (p.get("due_preset") or "no_date")
        rem = f", reminder {p['reminder_date']}" if p.get("reminder_date") else ""
        task = ", create follow-up task" if p.get("create_task") else ""
        return f"Flag for '{act}' (due: {due.replace('_', ' ')}{rem}{task})"
    if action.kind == "play_sound":
        snd = p.get("sound_path") or "Postroom built-in chime"
        return f"Play sound '{snd}'"
    if action.kind in ("desktop_notification", "custom_alert"):
        txt = p.get("text") or "(default alert)"
        return f"{label}: '{txt}'"
    if action.kind in ("forward_to", "forward_as_attachment", "redirect_to", "add_cc", "add_bcc"):
        recips = ", ".join(p.get("recipients") or []) or "(choose recipients)"
        return f"{label}: {recips}"
    if action.kind == "reply_with_template":
        tid = p.get("template_id") or ""
        return f"Reply using template '{tmap.get(tid, tid or '(choose template)')}' (local automatic reply)"
    if action.kind == "delay_delivery":
        return f"Defer delivery by {p.get('minutes', 1)} minute(s)"
    return label


def describe_rule(rule: Rule, folder_names: dict[str, str] | None = None,
                  account_names: dict[str, str] | None = None,
                  template_names: dict[str, str] | None = None) -> str:
    """Build a complete, linear plain-text summary generated directly from the rule model."""
    when = ("Apply this rule after the message arrives"
            if rule.direction == DIRECTION_INCOMING
            else "Apply this rule when I send a message")
    where = f" ({rule.execution_location} rule"
    if rule.this_computer_only:
        where += ", on this computer only"
    if not rule.enabled:
        where += ", currently disabled"
    where += ")"
    lines = [f"Rule: {rule.name or '(unnamed rule)'}{where}", f"{when}:"]
    if rule.conditions.is_empty():
        lines.append("  Conditions: Every eligible message (no conditions specified).")
    else:
        lines.append("  Conditions:")
        lines.append(describe_group(rule.conditions, 1, folder_names, account_names))
    lines.append("  Actions (in order):")
    eff = rule.effective_actions
    if not eff:
        lines.append("    (no actions selected)")
    else:
        for idx, act in enumerate(eff, 1):
            lines.append(f"    {idx}. {describe_action(act, folder_names, template_names)}")
    if not rule.exceptions.is_empty():
        lines.append("  Except if:")
        lines.append(describe_group(rule.exceptions, 1, folder_names, account_names))
    if rule.needs_repair:
        lines.append(f"  Status: Needs repair — {rule.needs_repair}")
    return "\n".join(lines)


def suggest_rule_name(rule: Rule, folder_names: dict[str, str] | None = None) -> str:
    fmap = folder_names or {}
    parts: list[str] = []
    leaves = rule.conditions.leaf_conditions()
    if leaves:
        c0 = leaves[0]
        if c0.values:
            parts.append(f"{CONDITION_SPECS.get(c0.field, ConditionSpec(c0.field, c0.field, '', (), (), '')).label}: {c0.values[0]}")
        else:
            parts.append(CONDITION_SPECS.get(c0.field, ConditionSpec(c0.field, c0.field, '', (), (), '')).label)
    if rule.actions:
        a0 = rule.actions[0]
        if a0.kind in ("move_to_folder", "copy_sent_to_folder") and a0.params.get("folder"):
            dest = a0.params["folder"]
            parts.append(f"-> {fmap.get(dest, dest)}")
        elif a0.kind == "delay_delivery":
            parts.append(f"Delay {a0.params.get('minutes', 1)} min")
        else:
            spec = ACTION_SPECS.get(a0.kind)
            parts.append(spec.label if spec else a0.kind)
    elif rule.has_stop:
        parts.append("Stop processing more rules")
    return " ".join(parts)[:120].strip() or ("Incoming rule" if rule.direction == DIRECTION_INCOMING else "Outgoing rule")


@dataclass
class ValidationErrorItem:
    field_key: str  # e.g. "name", "conditions", "actions", "exceptions", "action:0:folder"
    message: str


def validate_group(group: RuleGroup, direction: str, prefix: str) -> list[ValidationErrorItem]:
    errors: list[ValidationErrorItem] = []
    if group.op not in ("all", "any", "not"):
        errors.append(ValidationErrorItem(prefix, f"Invalid boolean group operator {group.op!r}."))
    if group.op == "not" and group.is_empty():
        errors.append(ValidationErrorItem(prefix, "A negated (NOT) group must contain at least one criterion."))
    for idx, item in enumerate(group.items):
        loc = f"{prefix}:{idx}"
        if isinstance(item, RuleGroup):
            if item.is_empty():
                errors.append(ValidationErrorItem(loc, "Nested group cannot be empty."))
            errors.extend(validate_group(item, direction, loc))
            continue
        spec = CONDITION_SPECS.get(item.field)
        if spec is None:
            errors.append(ValidationErrorItem(loc, f"Unsupported condition field '{item.field}'."))
            continue
        if direction not in spec.directions:
            errors.append(ValidationErrorItem(loc, f"'{spec.label}' is not available for {direction} rules."))
        if item.operator not in spec.operators:
            errors.append(ValidationErrorItem(loc, f"Operator '{item.operator}' is not valid for '{spec.label}'."))
        if item.field == "named_header":
            hdr = str(item.extra.get("header") or "").strip()
            if not hdr or any(c in hdr for c in " \t\r\n:"):
                errors.append(ValidationErrorItem(loc, "Enter a valid RFC 5322 header name without spaces or colons."))
        if item.operator in UNARY_OPS or spec.value_kind == "boolean":
            continue
        clean_vals = [v.strip() for v in item.values if str(v).strip() != ""]
        if not clean_vals or any(str(v).strip() == "" for v in item.values):
            errors.append(ValidationErrorItem(loc, f"Provide a non-empty comparison value for '{spec.label}'."))
            continue
        if spec.value_kind == "address" and item.operator in ("is", "is_not"):
            for v in clean_vals:
                if v.lower().startswith("group:"):
                    continue
                parsed = _parse_addrs(v)
                addr = parsed[0][1] if parsed else v
                if not valid_email_address(addr):
                    errors.append(ValidationErrorItem(loc, f"Invalid email address '{v}' in '{spec.label}'."))
        elif spec.value_kind == "domain":
            for v in clean_vals:
                d = _domain_of("user@" + v.lstrip("@."))
                if not d or "." not in d:
                    errors.append(ValidationErrorItem(loc, f"Invalid domain '{v}' in '{spec.label}'."))
        elif spec.value_kind in ("number", "size"):
            try:
                nums = [float(v) for v in clean_vals]
            except ValueError:
                errors.append(ValidationErrorItem(loc, f"Enter a valid number for '{spec.label}'."))
                continue
            if any(n < 0 for n in nums):
                errors.append(ValidationErrorItem(loc, f"Value in '{spec.label}' cannot be negative."))
            if item.operator == "between":
                if len(nums) != 2 or nums[0] > nums[1]:
                    errors.append(ValidationErrorItem(loc, f"Enter a valid minimum and maximum range for '{spec.label}'."))
        elif spec.value_kind == "date":
            dates = []
            for v in clean_vals:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
                    errors.append(ValidationErrorItem(loc, f"Use YYYY-MM-DD for '{spec.label}' (got '{v}')."))
                    break
                try:
                    dates.append(datetime.strptime(v, "%Y-%m-%d"))
                except ValueError:
                    errors.append(ValidationErrorItem(loc, f"Invalid calendar date '{v}' in '{spec.label}'."))
                    break
            if item.operator == "between" and len(dates) == 2 and dates[0] > dates[1]:
                errors.append(ValidationErrorItem(loc, f"Start date must not be after end date in '{spec.label}'."))
            elif item.operator == "between" and len(clean_vals) != 2:
                errors.append(ValidationErrorItem(loc, f"Provide both start and end dates for '{spec.label}'."))
        elif spec.value_kind == "time_window":
            if len(clean_vals) != 2:
                errors.append(ValidationErrorItem(loc, "Provide start and end times as HH:MM."))
            else:
                for v in clean_vals:
                    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", v):
                        errors.append(ValidationErrorItem(loc, f"Invalid 24-hour time '{v}' (use HH:MM)."))
    return errors


def validate_rule(
    rule: Rule,
    *,
    known_folders: set[str] | None = None,
    known_templates: set[str] | None = None,
) -> list[ValidationErrorItem]:
    """Validate rule structure, conditions, exceptions, actions, and action conflicts."""
    errors: list[ValidationErrorItem] = []
    if not (rule.name or "").strip():
        errors.append(ValidationErrorItem("name", "Enter a non-blank name for the rule."))
    if rule.direction not in DIRECTIONS:
        errors.append(ValidationErrorItem("direction", "Choose incoming or outgoing rule direction."))

    errors.extend(validate_group(rule.conditions, rule.direction, "conditions"))
    errors.extend(validate_group(rule.exceptions, rule.direction, "exceptions"))

    active_actions = [a for a in rule.actions if not a.disabled_legacy_reason]
    if not active_actions and not rule.has_stop:
        errors.append(ValidationErrorItem("actions", "Choose at least one action (or Stop Processing More Rules)."))

    dispositions: list[str] = []
    read_marks: set[str] = set()
    flag_ops: set[str] = set()

    for idx, act in enumerate(active_actions):
        loc = f"action:{idx}"
        spec = ACTION_SPECS.get(act.kind)
        if spec is None:
            errors.append(ValidationErrorItem(loc, f"Unsupported action '{act.kind}'."))
            continue
        if rule.direction not in spec.directions:
            errors.append(ValidationErrorItem(loc, f"Action '{spec.label}' is not valid for {rule.direction} rules."))
        if spec.disposition:
            dispositions.append(spec.label)
        if act.kind in ("mark_read", "mark_unread"):
            read_marks.add(act.kind)
        if act.kind in ("flag_for_followup", "clear_flag", "mark_flag_complete"):
            flag_ops.add(act.kind)

        p = act.params
        if act.kind in ("move_to_folder", "copy_sent_to_folder"):
            folder = str(p.get("folder") or "").strip()
            if not folder:
                errors.append(ValidationErrorItem(f"{loc}:folder", f"Choose a destination folder for '{spec.label}'."))
            elif known_folders is not None and folder not in known_folders:
                errors.append(ValidationErrorItem(f"{loc}:folder", f"Destination folder '{folder}' does not exist in this account."))
        elif act.kind == "copy_to_folder":
            folders = [str(x).strip() for x in (p.get("folders") or ([p["folder"]] if p.get("folder") else [])) if str(x).strip()]
            if not folders:
                errors.append(ValidationErrorItem(f"{loc}:folders", "Choose at least one destination folder for Copy."))
            elif known_folders is not None:
                missing = [f for f in folders if f not in known_folders]
                if missing:
                    errors.append(ValidationErrorItem(f"{loc}:folders", f"Copy destination folder '{missing[0]}' does not exist in this account."))
        elif act.kind in ("forward_to", "forward_as_attachment", "redirect_to", "add_cc", "add_bcc"):
            recips = [str(r).strip() for r in (p.get("recipients") or []) if str(r).strip()]
            if not recips:
                errors.append(ValidationErrorItem(f"{loc}:recipients", f"Add at least one valid recipient for '{spec.label}'."))
            for r in recips:
                if any(c in r for c in "\r\n\x00"):
                    errors.append(ValidationErrorItem(f"{loc}:recipients", "Recipient address must not contain line breaks."))
                elif not valid_email_address(r):
                    errors.append(ValidationErrorItem(f"{loc}:recipients", f"Invalid recipient address '{r}'."))
        elif act.kind == "reply_with_template":
            tid = str(p.get("template_id") or "").strip()
            if not tid:
                errors.append(ValidationErrorItem(f"{loc}:template", "Choose a reply template."))
            elif known_templates is not None and tid not in known_templates:
                errors.append(ValidationErrorItem(f"{loc}:template", "The selected reply template no longer exists."))
        elif act.kind == "delay_delivery":
            try:
                mins = int(p.get("minutes"))
                if not (1 <= mins <= 120):
                    raise ValueError
            except (TypeError, ValueError):
                errors.append(ValidationErrorItem(f"{loc}:minutes", "Delay delivery must be between 1 and 120 minutes."))
        elif act.kind in ("assign_categories", "remove_categories"):
            cats = [str(c).strip() for c in (p.get("categories") or []) if str(c).strip()]
            if not cats:
                errors.append(ValidationErrorItem(f"{loc}:categories", f"Specify at least one category for '{spec.label}'."))
        elif act.kind in ("add_labels", "remove_labels"):
            lbls = [str(c).strip() for c in (p.get("labels") or p.get("categories") or []) if str(c).strip()]
            if not lbls:
                errors.append(ValidationErrorItem(f"{loc}:labels", f"Specify at least one label for '{spec.label}'."))

    if len(dispositions) > 1:
        errors.append(ValidationErrorItem(
            "actions",
            f"Incompatible disposition actions in the same rule ({', '.join(dispositions)}). "
            "Keep only one move/archive/trash/delete action (use Copy plus Move if you need two folders)."
        ))
    if len(read_marks) > 1:
        errors.append(ValidationErrorItem("actions", "A rule cannot both mark as read and mark as unread."))
    if len(flag_ops) > 1:
        errors.append(ValidationErrorItem("actions", "Choose only one follow-up flag change in the same rule."))

    return errors


def detect_rule_overlaps(candidate: Rule, existing_rules: list[Rule]) -> list[str]:
    """Detect concrete, provable overlaps/conflicts before saving a rule."""
    warnings: list[str] = []
    peers = [r for r in existing_rules
             if r.account_id == candidate.account_id and r.direction == candidate.direction and r.enabled]
    # Insert candidate at its priority position among enabled peers.
    ordered = sorted([r for r in peers if r.id != candidate.id] + ([candidate] if candidate.enabled else []),
                     key=lambda r: (r.priority, r.id != candidate.id))
    cand_sig_cond = candidate.conditions.to_dict()
    cand_sig_exc = candidate.exceptions.to_dict()
    cand_acts = [a.to_dict() for a in candidate.actions]

    for idx, r in enumerate(ordered):
        if r.id != candidate.id:
            if r.conditions.is_empty() and r.exceptions.is_empty() and r.has_stop:
                later = [x.name for x in ordered[idx + 1:]]
                if candidate.id in {x.id for x in ordered[idx + 1:]}:
                    warnings.append(
                        f"Higher-priority rule '{r.name}' has no conditions or exceptions and stops processing, "
                        f"so '{candidate.name}' will never be reached."
                    )
            if (r.conditions.to_dict() == cand_sig_cond and
                    r.exceptions.to_dict() == cand_sig_exc):
                if [a.to_dict() for a in r.actions] == cand_acts and r.has_stop == candidate.has_stop:
                    warnings.append(f"Rule '{r.name}' has identical conditions, exceptions, and actions.")
                else:
                    r_disp = [a.kind for a in r.actions if ACTION_SPECS.get(a.kind, ActionSpec('', '', '', ())).disposition]
                    c_disp = [a.kind for a in candidate.actions if ACTION_SPECS.get(a.kind, ActionSpec('', '', '', ())).disposition]
                    if r_disp and c_disp:
                        warnings.append(
                            f"Rule '{r.name}' has the same matching criteria and also moves/deletes the message; "
                            "the higher-priority disposition wins and the later one will be skipped."
                        )
                    r_delay = [a.params.get("minutes") for a in r.actions if a.kind == "delay_delivery"]
                    c_delay = [a.params.get("minutes") for a in candidate.actions if a.kind == "delay_delivery"]
                    if r_delay and c_delay and r_delay != c_delay:
                        warnings.append(
                            f"Rule '{r.name}' also delays matching outgoing mail ({r_delay[0]} min vs {c_delay[0]} min); "
                            "the longest applicable delay will be used unless stopped earlier."
                        )
                    r_fwd = {addr.casefold() for a in r.actions
                             if a.kind in ("forward_to", "forward_as_attachment", "redirect_to")
                             for addr in (a.params.get("recipients") or [])}
                    c_fwd = {addr.casefold() for a in candidate.actions
                             if a.kind in ("forward_to", "forward_as_attachment", "redirect_to")
                             for addr in (a.params.get("recipients") or [])}
                    both_fwd = sorted(r_fwd & c_fwd)
                    if both_fwd and not r.has_stop:
                        warnings.append(
                            f"Both '{r.name}' and '{candidate.name}' forward/redirect to {', '.join(both_fwd)} "
                            "without Stop Processing More Rules."
                        )
        else:
            if candidate.conditions.is_empty() and candidate.exceptions.is_empty() and candidate.has_stop:
                below = [x.name for x in ordered[idx + 1:]]
                if below:
                    warnings.append(
                        f"This unconditional Stop rule sits above {len(below)} lower-priority rule(s) "
                        f"({', '.join(below[:3])}), preventing them from running."
                    )
    return warnings


def strip_reply_prefix(subject: str) -> str:
    """Remove leading Re:/Fwd: prefixes while preserving original case (unlike normalize_subject)."""
    return " ".join(threads._PREFIX_RE.sub("", subject or "").split())
