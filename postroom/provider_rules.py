"""Separation of local vs provider/server mail rules (Microsoft Graph, Gmail filters, ManageSieve, IMAP).

Inspects actual account capabilities and verifies whether a rule can be represented 100%
faithfully on the server without dropping conditions, exceptions, or Stop behavior, and
handles cross-account rule copying with explicit resource mapping. Actually talking to a
provider (Graph messageRules calls, ManageSieve script publishing) is deliberately NOT
implemented here: no caller ever used it, so it was removed rather than left as dead code
that looks connected. The capability and fidelity checks above stay, ready for it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import credentials
from .config import Account
from .models import Folder
from .rules import (
    DIRECTION_INCOMING,
    LOCATION_LOCAL,
    Rule,
)


class ProviderRuleError(Exception):
    pass


@dataclass
class ProviderCapability:
    provider_kind: str  # "microsoft_graph" | "gmail_filters" | "sieve" | "imap_only"
    provider_label: str
    can_manage_server_rules: bool
    status_explanation: str
    sieve_extensions: set[str] = field(default_factory=set)


GRAPH_MAIL_SCOPE = "https://graph.microsoft.com/Mail.ReadWrite"
GMAIL_SETTINGS_SCOPE = "https://www.googleapis.com/auth/gmail.settings.basic"


def inspect_account_provider(
    account: Account,
    *,
    granted_scopes: set[str] | None = None,
    sieve_extensions: set[str] | None = None,
) -> ProviderCapability:
    """Determine what server-rule API, if any, `account` actually supports and authorizes."""
    host = (account.imap_host or "").lower()
    scopes = granted_scopes
    if scopes is None and account.auth == "oauth2":
        scopes = set()
        for sc in (GRAPH_MAIL_SCOPE, GMAIL_SETTINGS_SCOPE, "Mail.ReadWrite"):
            if credentials.grants(account, sc):
                scopes.add(sc)

    if host.endswith(("outlook.office365.com", "office365.com", "outlook.com", "hotmail.com")):
        has_graph = bool(scopes and (GRAPH_MAIL_SCOPE in scopes or "Mail.ReadWrite" in scopes))
        if has_graph:
            return ProviderCapability(
                "microsoft_graph",
                "Microsoft Graph Inbox Rules",
                True,
                "Microsoft Graph Inbox messageRules API is available for compatible incoming Inbox rules.",
            )
        return ProviderCapability(
            "microsoft_graph",
            "Microsoft Outlook / Microsoft 365 (IMAP/SMTP sign-in)",
            False,
            "This account signs in with IMAP/SMTP access rather than Microsoft Graph Mail.ReadWrite permission. "
            "Rules run locally while Postroom is open.",
        )

    if account.is_gmail:
        has_gmail_api = bool(scopes and GMAIL_SETTINGS_SCOPE in scopes)
        if has_gmail_api:
            return ProviderCapability(
                "gmail_filters",
                "Gmail Filters API",
                True,
                "Gmail Filters API is available for simple unordered filters (cannot express ordered Stop Processing More Rules).",
            )
        return ProviderCapability(
            "gmail_filters",
            "Gmail (IMAP/SMTP sign-in)",
            False,
            "This account signs in with IMAP/SMTP access rather than Gmail Settings API scope, and Gmail filters "
            "cannot express ordered Stop Processing More Rules. Rules run locally while Postroom is open.",
        )

    if sieve_extensions is not None:
        return ProviderCapability(
            "sieve",
            "ManageSieve (RFC 5804)",
            True,
            f"ManageSieve server available (extensions: {', '.join(sorted(sieve_extensions)) or 'core'}).",
            sieve_extensions=set(sieve_extensions),
        )

    return ProviderCapability(
        "imap_only",
        "Standard IMAP / SMTP",
        False,
        "Ordinary IMAP mail access does not provide a server filtering API. "
        "Rules run locally on this computer while Postroom is open.",
    )


def check_server_fidelity(rule: Rule, cap: ProviderCapability) -> tuple[bool, list[str]]:
    """Verify whether `rule` can be represented 100% faithfully on `cap`.

    Never drops an exception, condition, operator, nested boolean group, or Stop semantics.
    """
    reasons: list[str] = []
    if rule.direction != DIRECTION_INCOMING:
        reasons.append("Outgoing rules and delayed delivery always run locally at Send time.")
    if rule.this_computer_only:
        reasons.append("'On this computer only' requires local processing.")
    if not cap.can_manage_server_rules:
        reasons.append(cap.status_explanation)

    for a in rule.actions:
        if a.disabled_legacy_reason:
            reasons.append("Rule contains a disabled legacy action.")
        if a.kind in ("play_sound", "desktop_notification", "custom_alert",
                      "suppress_notification", "print_message", "reply_with_template"):
            reasons.append(f"Action '{a.kind}' requires local desktop/template execution.")

    if cap.provider_kind == "gmail_filters":
        if rule.has_stop:
            reasons.append("Gmail filters are unordered and cannot enforce 'Stop Processing More Rules'.")
        if not rule.exceptions.is_empty():
            # Gmail only supports flat negative query tokens on basic text/sender fields
            if not rule.exceptions.is_simple():
                reasons.append("Gmail filters cannot represent nested OR/NOT exception groups.")
            for c in rule.exceptions.leaf_conditions():
                if c.field not in ("from_people", "sender_exact", "subject", "sent_to"):
                    reasons.append(f"Gmail filters cannot faithfully represent exception on '{c.field}'.")
        if not rule.conditions.is_simple():
            reasons.append("Gmail filters cannot represent nested boolean condition groups.")
        for c in rule.conditions.leaf_conditions():
            if c.case_sensitive:
                reasons.append("Gmail filter matching is always case-insensitive.")
            if c.field not in ("from_people", "sender_exact", "subject", "body", "has_attachment", "message_size", "sent_to"):
                reasons.append(f"Gmail filters cannot represent condition '{c.field}'.")
        for a in rule.actions:
            if a.kind not in ("archive", "mark_read", "add_labels", "move_to_trash", "forward_to", "flag_for_followup"):
                reasons.append(f"Gmail filters cannot represent action '{a.kind}'.")

    elif cap.provider_kind == "microsoft_graph":
        if not rule.conditions.is_simple() or not rule.exceptions.is_empty() and not rule.exceptions.is_simple():
            reasons.append("Microsoft Graph messageRule supports flat conditions/exceptions only, not nested AND/OR/NOT groups.")
        graph_fields = {
            "from_people", "sender_exact", "sender_contains", "sent_to", "recipient_contains",
            "me_recipient", "subject", "body", "subject_or_body", "all_headers",
            "has_attachment", "message_size", "importance", "sensitivity", "flag_state",
        }
        for c in rule.conditions.leaf_conditions() + rule.exceptions.leaf_conditions():
            if c.field not in graph_fields:
                reasons.append(f"Microsoft Graph messageRule cannot represent '{c.field}'.")
            if c.case_sensitive:
                reasons.append("Microsoft Graph messageRule predicates do not support case-sensitive flag.")
            if c.operator in ("starts_with", "ends_with", "whole_word", "is_not", "does_not_contain"):
                reasons.append(f"Microsoft Graph messageRule cannot represent operator '{c.operator}' on '{c.field}'.")
        graph_actions = {
            "move_to_folder", "copy_to_folder", "delete_forever", "move_to_trash",
            "mark_read", "set_importance", "assign_categories",
            "forward_to", "forward_as_attachment", "redirect_to", "stop_processing",
        }
        for a in rule.actions:
            if a.kind not in graph_actions:
                reasons.append(f"Microsoft Graph messageRule cannot represent action '{a.kind}'.")

    elif cap.provider_kind == "sieve":
        exts = cap.sieve_extensions
        for c in rule.conditions.leaf_conditions() + rule.exceptions.leaf_conditions():
            if c.field in ("body", "subject_or_body") and "body" not in exts:
                reasons.append("Sieve server lacks the 'body' extension required to test message body text.")
            if c.field in ("sender_address_book", "categories", "follow_up_action", "follow_up_due"):
                reasons.append(f"Condition '{c.field}' depends on Postroom's local address book or metadata.")
        for a in rule.actions:
            if a.kind in ("move_to_folder", "archive", "move_to_junk", "move_to_trash") and "fileinto" not in exts:
                reasons.append("Sieve server lacks 'fileinto' extension.")
            if a.kind == "copy_to_folder" and ("fileinto" not in exts or "copy" not in exts):
                reasons.append("Sieve server lacks 'fileinto' + 'copy' extensions.")
            if a.kind in ("mark_read", "mark_unread", "flag_for_followup", "clear_flag") and "imap4flags" not in exts:
                reasons.append("Sieve server lacks 'imap4flags' extension.")

    # Deduplicate reasons while preserving order
    unique = list(dict.fromkeys(reasons))
    return (len(unique) == 0), unique


# =============================================================================================
# Cross-Account Rule Copy & Resource Mapper
# =============================================================================================

@dataclass
class CrossAccountCopyResult:
    rule: Rule
    unresolved: list[str]


def copy_rule_to_account(
    rule: Rule,
    source_account: Account | None,
    target_account: Account,
    source_folders: list[Folder],
    target_folders: list[Folder],
    known_template_ids: set[str],
    known_group_ids: set[str],
    folder_overrides: dict[str, str] | None = None,
) -> CrossAccountCopyResult:
    """Copy a rule to `target_account`, mapping identities and folders and disabling incomplete copies."""
    copied = rule.clone(new_id=True)
    copied.account_id = target_account.id
    copied.execution_location = LOCATION_LOCAL
    copied.provider_id = ""
    copied.provider_etag = ""
    unresolved: list[str] = []
    overrides = folder_overrides or {}

    src_by_path = {f.path: f for f in source_folders}
    tgt_by_path = {f.path: f for f in target_folders if f.selectable}
    tgt_by_special = {f.special: f.path for f in target_folders if f.special and f.selectable}
    tgt_by_name = {f.name.casefold(): f.path for f in target_folders if f.selectable}

    def _map_folder(path: str) -> str:
        if not path:
            return ""
        if path in overrides and overrides[path] in tgt_by_path:
            return overrides[path]
        if path in tgt_by_path:
            return path
        src_f = src_by_path.get(path)
        if src_f and src_f.special and src_f.special in tgt_by_special:
            return tgt_by_special[src_f.special]
        leaf = path.rsplit("/", 1)[-1].casefold()
        if leaf in tgt_by_name:
            return tgt_by_name[leaf]
        unresolved.append(f"Folder '{path}' does not exist in {target_account.name}")
        return path

    src_own = source_account.own_addresses if source_account else set()

    for c in copied.conditions.leaf_conditions() + copied.exceptions.leaf_conditions():
        if c.field == "account":
            c.values = [target_account.id]
        elif c.field == "sending_identity":
            mapped_vals = []
            for v in c.values:
                if v.casefold() in src_own:
                    mapped_vals.append(target_account.email)
                else:
                    unresolved.append(f"Identity '{v}' is not configured on {target_account.name}")
                    mapped_vals.append(v)
            c.values = mapped_vals
        elif c.field == "mailbox":
            c.values = [_map_folder(v) for v in c.values]
        elif c.field in ("from_people", "sent_to"):
            for v in c.values:
                if v.lower().startswith("group:") and v[6:].strip() not in known_group_ids:
                    unresolved.append(f"Contact group '{v[6:]}' is missing")

    for a in copied.actions:
        if a.kind in ("move_to_folder", "copy_sent_to_folder"):
            a.params["folder"] = _map_folder(str(a.params.get("folder") or ""))
        elif a.kind == "copy_to_folder":
            a.params["folders"] = [_map_folder(str(x)) for x in (a.params.get("folders") or [])]
        elif a.kind == "reply_with_template":
            tid = str(a.params.get("template_id") or "")
            if tid and tid not in known_template_ids:
                unresolved.append(f"Reply template '{tid}' is missing")

    if unresolved:
        copied.enabled = False
        copied.needs_repair = "; ".join(dict.fromkeys(unresolved))
    else:
        copied.needs_repair = ""
    return CrossAccountCopyResult(copied, list(dict.fromkeys(unresolved)))
