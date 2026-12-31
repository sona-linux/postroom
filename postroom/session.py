"""One background worker per account. All IMAP traffic happens here, never on the UI thread.

Each operation runs on the account's single worker thread (so commands never interleave on
the one IMAP connection) and its result is handed back to the GTK main loop.
"""
from __future__ import annotations

import concurrent.futures
import logging
import time
import weakref
from dataclasses import dataclass, field

from gi.repository import GLib

from . import carddav, contacts, credentials, oauth2, passwords, sending
from .config import Account
from .imap import NETWORK_ERRORS, ImapClient, ImapError, network_problem, uid_set
from .models import Folder, Message
from .store import Store

log = logging.getLogger(__name__)

# How many of the newest messages per folder are kept locally.
WINDOW = 1000
FIRST_SYNC = 500


@dataclass
class SyncResult:
    new: list[Message]
    changed: bool
    first: bool = False   # the folder had nothing cached: everything in `new` is old mail
    suppressed_uids: set[int] = field(default_factory=set)
    rule_sounds: list[str] = field(default_factory=list)
    rule_notifications: list[tuple[str, str]] = field(default_factory=list)
    rule_alerts_added: int = 0
    rule_errors: list[str] = field(default_factory=list)


#: Told about a mistake in Postroom itself that nothing else will report (set by the
#: main window, to say it aloud). Takes the exception.
unexpected_error = None


def _on_main(fn, *args, on_error=None):
    """Run fn(*args) on the GTK main loop. If it fails, the failure is logged in
    postroom.log and reported: to on_error if there is one, otherwise to
    unexpected_error. Before, it went only to the terminal, and the window was
    left showing "Loading message…" for good (December 23, 2026)."""
    def run():
        try:
            fn(*args)
        except Exception as e:  # noqa: BLE001 - reported below
            log.exception("showing the result of %s failed", getattr(fn, "__name__", fn))
            report = on_error if on_error is not None and on_error is not fn else unexpected_error
            if report is not None:
                try:
                    report(e)
                except Exception:  # noqa: BLE001
                    log.exception("reporting a failure failed")
        return GLib.SOURCE_REMOVE
    GLib.idle_add(run)


#: Every session made, so that quitting can wait for the ones with changes left to make.
_sessions: "weakref.WeakSet[AccountSession]" = weakref.WeakSet()


class AccountSession:
    #: Jobs that change something on the server. Once you have been told "Deleted", these
    #: are carried out even if you quit straight away; only jobs that merely read are dropped.
    WRITES = {"set_flag", "move", "copy_messages", "create_folder", "delete_forever",
              "send", "file_sent_copy", "apply_manual_rules", "undo_manual_rules"}
    #: How long queued changes may still start after closing, in seconds.
    CLOSING_TIME = 60
    #: How long to wait for the server's goodbye after that. It is only a courtesy.
    GOODBYE_TIME = 2

    def __init__(self, account: Account, store: Store, draft_store=None,
                 rules_cfg=None, rules_state=None, settings=None):
        self.account = account
        self.store = store
        self.draft_store = draft_store
        self.rules_cfg = rules_cfg
        self.rules_state = rules_state
        self.settings = settings
        self.client: ImapClient | None = None
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=1,
                                                          thread_name_prefix=f"imap-{account.name}")
        self.folders: list[Folder] = []
        self._jobs = []
        self._closing: float | None = None   # when shutdown() was called
        self._bye = None
        _sessions.add(self)

    def submit(self, fn, *args, on_done=None, on_error=None):
        write = getattr(fn, "__name__", "") in self.WRITES

        def job():
            if self._closing is not None and time.monotonic() - self._closing > self.CLOSING_TIME:
                return
            try:
                result = fn(*args)
            except Exception as e:  # noqa: BLE001 - reported to the UI
                log.exception("%s failed", getattr(fn, "__name__", fn))
                if on_error:
                    _on_main(on_error, e)
            else:
                if on_done:
                    _on_main(on_done, result, on_error=on_error)
        self._jobs = [(future, w) for future, w in self._jobs if not future.done()]
        self._jobs.append((self.pool.submit(job), write))

    def shutdown(self):
        def bye():
            if self.client:
                self.client.close()
        self._closing = time.monotonic()
        for future, write in self._jobs:
            if not write:
                future.cancel()
        self._bye = self.pool.submit(bye)
        self.pool.shutdown(wait=False, cancel_futures=False)

    # -- runs on the worker thread ----------------------------------------------------------
    def _client(self) -> ImapClient:
        if self.client is None:
            self.client = ImapClient(self.account, lambda: credentials.secret(self.account))
        return self.client

    def _run(self, op, retry=True):
        """Run op(client); on a dropped connection, reconnect once and retry."""
        c = self._client()
        if not retry:
            c.check_alive()
        try:
            return op(c)
        except NETWORK_ERRORS as e:
            c.close()
            if not retry:
                raise ImapError("The connection was lost. The operation may have completed; "
                                "refresh the folder before trying again.") from e
        try:
            return op(c)
        except NETWORK_ERRORS as e:
            c.close()
            raise ImapError(network_problem(self.account.imap_host, e)) from e

    def list_folders(self) -> list[Folder]:
        folders = self._run(lambda c: c.list_folders())
        self.store.save_folders(self.account.id, folders)
        self.folders = folders
        if self.rules_cfg is not None:
            valid_paths = {f.path for f in folders if f.selectable}
            self.rules_cfg.mark_missing_folders(self.account.id, valid_paths)
        return folders

    def create_folder(self, name: str, parent: str = "") -> list[Folder]:
        delim = next((f.delimiter for f in self.folders if f.delimiter), "/") or "/"
        self._run(lambda c: c.create_folder(name, parent, delim), retry=False)
        return self.list_folders()

    def copy_messages(self, path: str, uids: list[int], dest: str) -> dict[int, int]:
        return self._run(lambda c: c.copy(path, uids, dest), retry=False)

    def folder_counts(self, paths: list[str]) -> dict[str, tuple[int, int]]:
        out = {}
        for p in paths:
            try:
                out[p] = self._run(lambda c, p=p: c.status(p))
            except ImapError:
                pass
        return out

    def sync_folder(self, path: str) -> SyncResult:
        acct = self.account.id

        def op(c: ImapClient) -> SyncResult:
            exists, uidvalidity = c.select(path)
            uv_changed = self.store.uidvalidity(acct, path) != uidvalidity
            if uv_changed:
                self.store.reset_folder(acct, path, uidvalidity)
            cached = self.store.uids(acct, path)
            if exists == 0:
                self.store.delete(acct, path, cached)
                if self.rules_state is not None:
                    self.rules_state.set_baseline(acct, path, uidvalidity, 0)
                return SyncResult([], bool(cached))
            changed = False
            if not cached:
                start = max(1, exists - FIRST_SYNC + 1)
                new = c.fetch_headers(path, f"{start}:{exists}", by_uid=False)
            else:
                top = cached[-1]
                new = [m for m in c.fetch_headers(path, f"{top + 1}:*", by_uid=True) if m.uid > top]
                flags = c.fetch_flags(path, f"{cached[0]}:{top}")
                gone = set(cached) - set(flags)
                if gone:
                    self.store.delete(acct, path, gone)
                    changed = True
                changed |= self.store.update_flags(acct, path, flags) > 0
            self.store.upsert(new)
            self.store.trim(acct, path, max(WINDOW, int(self.store.meta(f"history:{acct}:{path}") or 0)))
            self._harvest(path, new)
            res = SyncResult(list(new), changed or bool(new), first=not cached)
            self._process_incoming_rules(c, path, uidvalidity, cached, new, res)
            return res
        return self._run(op)

    def _is_inbox_folder(self, path: str) -> bool:
        if path.upper() == "INBOX":
            return True
        folders = self.folders or self.store.load_folders(self.account.id) or []
        return any(f.path == path and f.special == "inbox" for f in folders)

    def _send_rule_message(self, acct: Account, msg, envelope_recipients: list[str]) -> sending.SendResult:
        pw = credentials.secret(acct)
        return sending.send(acct, pw, msg, to_addrs=envelope_recipients)

    def _process_incoming_rules(
        self,
        c: ImapClient,
        path: str,
        uidvalidity: int,
        prev_cached_uids: list[int],
        new_msgs: list[Message],
        res: SyncResult,
    ) -> None:
        if self.rules_cfg is None or self.rules_state is None:
            return
        acct = self.account.id

        def remember_passed_over(msgs) -> None:
            # Mail the rules pass over must still be remembered by content
            # fingerprint. If it is later moved out and back in it gets a
            # new UID above the baseline, and without a fingerprint record
            # the rules would act on it as if it were brand new.
            self.rules_state.mark_seen_fingerprints(
                acct, path,
                [self.rules_state.echo_fingerprint(m.message_id, m.subject, m.from_addr, m.size)
                 for m in msgs])

        # Baseline management: never replay historical mail on initial sync, re-add, or cache rebuild.
        baseline = self.rules_state.baseline(acct, path, uidvalidity)
        if baseline is None and not prev_cached_uids:
            # No baseline was ever recorded for this folder: this is its first
            # sync, so everything visible is historical mail. Record the
            # baseline and run nothing. An EMPTY CACHE ALONE is not a first
            # sync: when a baseline exists (for example 0, recorded while the
            # folder was empty, or any value surviving a cache rebuild) the
            # mail above it is new and must be evaluated below.
            max_uid = max((m.uid for m in new_msgs), default=0)
            remember_passed_over(new_msgs)
            self.rules_state.set_baseline(acct, path, uidvalidity, max_uid)
            return
        if baseline is None:
            # Existing installation upgraded with rules: treat pre-existing cached mail as baseline,
            # while genuine deliveries arriving above prev_cached_uids[-1] ARE processed!
            baseline = prev_cached_uids[-1]
            self.rules_state.set_baseline(acct, path, uidvalidity, baseline)
            cached_uids = set(prev_cached_uids)
            remember_passed_over(
                [m for m in self.store.messages(acct, path) if m.uid in cached_uids])

        new_top = max([baseline] + [m.uid for m in new_msgs])
        if not self._is_inbox_folder(path):
            self.rules_state.set_baseline(acct, path, uidvalidity, new_top)
            return

        from . import background, rule_engine
        from .config import Settings
        from .rules import DIRECTION_INCOMING

        active_rules = [r for r in self.rules_cfg.rules_for(acct, DIRECTION_INCOMING) if r.enabled]
        due_pending_uids = self.rules_state.due_pending(acct, path, uidvalidity)
        if not active_rules and not due_pending_uids:
            # No rule is on: the new mail is passed over, but remembered by
            # fingerprint, so turning a rule on later does not make this
            # mail fair game if it leaves and comes back under a new UID.
            remember_passed_over([m for m in new_msgs if m.uid > baseline])
            self.rules_state.set_baseline(acct, path, uidvalidity, new_top)
            return

        candidates: list[Message] = [
            m for m in new_msgs
            if m.uid > baseline and not self.rules_state.is_processed(acct, path, uidvalidity, m.uid)
        ]
        # Re-evaluate any deferred messages whose body/headers were previously unavailable
        if due_pending_uids:
            existing_by_uid = {m.uid: m for m in self.store.messages(acct, path)}
            seen_cand_uids = {m.uid for m in candidates}
            for puid in due_pending_uids:
                if puid not in seen_cand_uids:
                    pm = existing_by_uid.get(puid)
                    if pm is None:
                        fetched = c.fetch_headers(path, str(puid), by_uid=True)
                        pm = fetched[0] if fetched else None
                    if pm is not None:
                        candidates.append(pm)
                    else:
                        self.rules_state.clear_pending(acct, path, uidvalidity, puid)

        self.rules_state.set_baseline(acct, path, uidvalidity, new_top)
        if not candidates or not active_rules:
            return

        folders = self.folders or self.store.load_folders(acct) or []
        if not folders:
            try:
                folders = c.list_folders()
                self.store.save_folders(acct, folders)
                self.folders = folders
            except Exception:  # noqa: BLE001
                folders = []

        known_contacts: dict[str, str] = {}
        with self.store.lock:
            for em, src in self.store.db.execute("SELECT email, source FROM contacts").fetchall():
                known_contacts[str(em).casefold()] = str(src)
        groups = {g.id: g for g in self.rules_cfg.groups}
        settings = self.settings or Settings()
        quiet = background.do_not_disturb(None)

        for m in sorted(candidates, key=lambda x: x.uid):
            fp = self.rules_state.echo_fingerprint(m.message_id, m.subject, m.from_addr, m.size)
            if self.rules_state.is_echo(acct, path, fp):
                self.rules_state.mark_processed(acct, path, uidvalidity, m.uid)
                res.suppressed_uids.add(m.uid)
                continue
            if self.rules_state.was_handled_fingerprint(acct, path, fp):
                # Rules already finished with this message in this folder once.
                # It is back under a NEW UID (the user, or another client, moved
                # it out and back), which the UID-keyed processed record cannot
                # recognise; the content fingerprint can. Never run the rules
                # on it a second time.
                self.rules_state.mark_processed(acct, path, uidvalidity, m.uid)
                res.suppressed_uids.add(m.uid)
                continue
            try:
                cats, fup, _imp = self.rules_state.get_message_meta(acct, path, m.uid)
                cached_body = self.store.body(acct, path, m.uid)
                raw_holder: list[bytes | None] = [cached_body]
                hdr_holder: list[bytes | None] = [None]

                def _fetch_hdr(msg=m, hh=hdr_holder):
                    if hh[0] is None:
                        hh[0] = c.fetch_full_headers(path, msg.uid)
                    return hh[0]

                def _fetch_body(msg=m, rh=raw_holder):
                    if rh[0] is None:
                        rh[0] = c.fetch_body(path, msg.uid)
                        self.store.save_body(acct, path, msg.uid, rh[0])
                    return rh[0]

                plan = rule_engine.plan_message_rules(
                    account=self.account,
                    message=m,
                    rules=active_rules,
                    direction=DIRECTION_INCOMING,
                    folders=folders,
                    known_contacts=known_contacts,
                    contact_groups=groups,
                    initial_categories=cats,
                    initial_followup=fup,
                    current_machine_id=self.rules_cfg.machine_id,
                    raw_message=cached_body,
                    fetch_headers_fn=_fetch_hdr,
                    fetch_body_fn=_fetch_body,
                )
                outcome = rule_engine.execute_incoming_plan(
                    account=self.account,
                    settings=settings,
                    plan=plan,
                    rules_cfg=self.rules_cfg,
                    rules_state=self.rules_state,
                    imap_client=c,
                    cache_store=self.store,
                    uidvalidity=uidvalidity,
                    send_fn=self._send_rule_message,
                    quiet_hours=quiet,
                    source_folder_special="inbox",
                    raw_body_cache=raw_holder,
                )
                if not outcome.pending:
                    self.rules_state.mark_processed(acct, path, uidvalidity, m.uid)
                    self.rules_state.mark_handled_fingerprint(acct, path, fp)
                if outcome.changed:
                    res.changed = True
                if outcome.moved_or_deleted:
                    res.new = [x for x in res.new if x.uid != m.uid]
                    res.suppressed_uids.add(m.uid)
                elif outcome.suppress_standard_notification or m.seen:
                    res.suppressed_uids.add(m.uid)
                res.rule_sounds.extend(outcome.sounds_to_play)
                res.rule_notifications.extend(outcome.desktop_notifications)
                res.rule_alerts_added += outcome.custom_alerts_added
                res.rule_errors.extend(outcome.errors)
            except Exception as e:  # noqa: BLE001 - one broken rule/message never crashes sync!
                log.exception("rule evaluation on %s uid %s failed", path, m.uid)
                res.rule_errors.append(str(e))

    def run_manual_rules(
        self,
        *,
        selected_rules,
        target_folder: str,
        include_subfolders: bool,
        read_filter: str,
        since_date: str = "",
        before_date: str = "",
        selected_messages: list[Message] | None = None,
        preview: bool = True,
        allow_dangerous: set[str] | None = None,
        expected_revisions: dict[str, int] | None = None,
        cancel_event=None,
        progress_cb=None,
    ):
        from . import rule_engine
        from .config import Settings

        def op(c: ImapClient):
            folders = self.folders or self.store.load_folders(self.account.id) or c.list_folders()

            def _list_folder_msgs(fpath: str) -> list[Message]:
                if cancel_event is not None and cancel_event.is_set():
                    return []
                exists, uv = c.select(fpath, readonly=preview)
                if exists == 0:
                    return []
                # Page through large folders safely in chunks of 500
                all_msgs: list[Message] = []
                step = 500
                for start in range(1, exists + 1, step):
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    end = min(exists, start + step - 1)
                    all_msgs.extend(c.fetch_headers(fpath, f"{start}:{end}", by_uid=False))
                return all_msgs

            candidates = rule_engine.collect_manual_candidates(
                account=self.account,
                folders=folders,
                target_folder=target_folder,
                include_subfolders=include_subfolders,
                read_filter=read_filter,
                since_date=since_date,
                before_date=before_date,
                selected_messages=selected_messages,
                list_folder_messages_fn=_list_folder_msgs,
            )
            return rule_engine.run_rules_on_messages(
                account=self.account,
                settings=self.settings or Settings(),
                selected_rules=selected_rules,
                candidates=candidates,
                folders=folders,
                rules_cfg=self.rules_cfg,
                rules_state=self.rules_state,
                cache_store=self.store,
                imap_client=c,
                send_fn=self._send_rule_message if not preview else None,
                preview=preview,
                allow_dangerous=allow_dangerous,
                expected_revisions=expected_revisions,
                cancel_event=cancel_event,
                progress_cb=progress_cb,
            )
        return self._run(op, retry=preview)

    def apply_manual_rules(self, **kwargs):
        kwargs["preview"] = False
        return self.run_manual_rules(**kwargs)

    def undo_manual_rules(self, records: list[dict]):
        from . import rule_engine
        return self._run(
            lambda c: rule_engine.undo_execution_records(records, c, self.store, self.rules_state),
            retry=False,
        )

    def load_older(self, path: str, limit=500):
        acct = self.account.id
        def op(c):
            _exists, validity = c.select(path)
            if self.store.uidvalidity(acct, path) != validity:
                self.store.reset_folder(acct, path, validity)
            cached = self.store.uids(acct, path)
            before = cached[0] if cached else None
            criteria = f"UID 1:{before - 1}".encode() if before and before > 1 else b"ALL"
            candidates = [] if before == 1 else c.search_uids(path, criteria)
            candidates = [u for u in candidates if before is None or u < before]
            chosen = candidates[-limit:]
            messages = c.fetch_headers(path, uid_set(chosen), by_uid=True) if chosen else []
            self.store.upsert(messages)
            self.store.set_meta(f"history:{acct}:{path}", str(max(WINDOW, len(cached) + len(messages))))
            return len(messages), len(candidates) > len(chosen)
        return self._run(op)

    def search(self, path, query, before=None, offline=False, limit=500):
        if offline:
            messages = [m for m in self.store.messages(self.account.id, path)
                        if (before is None or m.uid < before) and
                        query.matches(m, self.store.body(self.account.id, path, m.uid))]
            messages.sort(key=lambda m: m.uid)
            return messages[-limit:], len(messages) > limit
        def op(c):
            _exists, validity = c.select(path)
            if self.store.uidvalidity(self.account.id, path) != validity:
                self.store.reset_folder(self.account.id, path, validity)
            uids = c.search_uids(path, query.criteria())
            if before is not None:
                uids = [u for u in uids if u < before]
            chosen = uids[-limit:]
            messages = c.fetch_headers(path, uid_set(chosen), by_uid=True) if chosen else []
            # Search results must not create gaps in the normal folder cache.
            return messages, len(uids) > limit
        return self._run(op)

    # -- address book -----------------------------------------------------------------------
    def _is_sent(self, path: str) -> bool:
        return any(f.path == path and f.special == "sent" for f in self.folders)

    def _harvest(self, path: str, msgs: list[Message]) -> None:
        if msgs:
            own = {self.account.email.lower()}
            self.store.add_contacts(contacts.harvest(msgs, own, self._is_sent(path)))

    def backfill_contacts(self) -> int:
        """Once per account: collect addresses from mail already cached, and sync Sent so the
        people you write to are known. Returns how many contacts the book holds."""
        key = f"contacts-backfill:{self.account.id}"
        if self.store.meta(key):
            return self.store.contact_count()
        by_folder: dict[str, list[Message]] = {}
        for path, m in self.store.all_messages(self.account.id):
            by_folder.setdefault(path, []).append(m)
        for path, msgs in by_folder.items():
            self._harvest(path, msgs)
        sent = next((f for f in self.folders if f.special == "sent"), None)
        if sent and sent.path not in by_folder:
            try:
                self.sync_folder(sent.path)  # harvests as it goes
            except Exception:  # noqa: BLE001 - the address book is a nicety
                log.exception("syncing Sent for the address book failed")
        self.store.set_meta(key, "1")
        return self.store.contact_count()

    GOOGLE_CONTACTS_EVERY = 6 * 3600

    def can_import_google_contacts(self) -> bool:
        return self.account.auth == "oauth2" and self.account.is_gmail

    def import_google_contacts(self, force: bool = False) -> str | None:
        """Bring in Google contacts (at most every few hours unless `force`). Returns what
        to tell you, or None when nothing was done."""
        if not self.can_import_google_contacts():
            return ("Google contacts need browser sign-in. Use File, Edit Account, then Sign "
                    "in with browser.") if force else None
        key = f"google-contacts:{self.account.id}"
        last = float(self.store.meta(key) or 0)
        if not force and time.time() - last < self.GOOGLE_CONTACTS_EVERY:
            return None
        try:
            token = credentials.secret(self.account)
        except credentials.CredentialError as e:
            return str(e) if force else None
        if not credentials.grants(self.account, oauth2.GOOGLE_CONTACTS_SCOPE):
            log.info("Google contacts: the sign-in does not include contacts access")
            return ("To bring in your Google contacts, sign in again so Postroom may read them: "
                    "File, Edit Account, then Sign in with browser.") if force else None
        try:
            found = carddav.google_contacts(self.account.email, token)
        except carddav.CardDavError as e:
            log.warning("Google contacts: %s", e)
            return str(e) if force else None
        self.store.add_contacts(found)
        self.store.set_meta(key, str(time.time()))
        n = len({c.email for c in found})
        log.info("Google contacts: %d addresses read", n)
        return f"{n} Google contact{'s' if n != 1 else ''} in the address book"

    def fetch_body(self, path: str, uid: int) -> bytes:
        raw = self.store.body(self.account.id, path, uid)
        if raw is None:
            raw = self._run(lambda c: c.fetch_body(path, uid))
            self.store.save_body(self.account.id, path, uid, raw)
        return raw

    def set_flag(self, path: str, uids: list[int], flag: str, on: bool) -> None:
        self._run(lambda c: c.set_flags(path, uids, flag, on))

    def move(self, path: str, uids: list[int], dest: str) -> None:
        self._run(lambda c: c.move(path, uids, dest), retry=False)
        self.store.delete(self.account.id, path, uids)

    def delete_forever(self, path: str, uids: list[int]) -> None:
        self._run(lambda c: c.delete_forever(path, uids), retry=False)
        self.store.delete(self.account.id, path, uids)

    def send(self, draft: sending.Draft) -> sending.SendResult:
        try:
            pw = credentials.secret(self.account)
        except credentials.CredentialError as e:
            raise sending.SendError(str(e)) from e
        msg = sending.build(self.account, draft)
        all_envelope = (
            draft.pending_recipients
            if draft.pending_recipients is not None
            else list(dict.fromkeys(a for _, a in sending._addresses(
                ",".join([draft.to, draft.cc, getattr(draft, "bcc", "")])
            )))
        )
        try:
            if getattr(draft, "request_delivery_receipt", False):
                result = sending.send(self.account, pw, msg, to_addrs=all_envelope, request_dsn=True)
            else:
                result = sending.send(self.account, pw, msg, to_addrs=all_envelope)
        except sending.DeliveryUncertain:
            draft.delivery_state = "uncertain"
            if self.draft_store:
                try:
                    self.draft_store.save(self.account.id, draft)
                except Exception:
                    log.exception("saving uncertain delivery state failed")
            raise
        if result is None:  # compatibility with simple test transports
            result = sending.SendResult(all_envelope)
        raw = msg.as_bytes()
        draft.pending_recipients = result.refused or []
        draft.delivery_state = "partial" if result.refused else "sent"
        if result.refused:
            refused = {a.casefold() for a in result.refused}
            draft.to = sending._fmt([(n, a) for n, a in sending._addresses(draft.to) if a.casefold() in refused])
            draft.cc = sending._fmt([(n, a) for n, a in sending._addresses(draft.cc) if a.casefold() in refused])
            if getattr(draft, "bcc", ""):
                draft.bcc = sending._fmt([(n, a) for n, a in sending._addresses(draft.bcc) if a.casefold() in refused])
        if self.draft_store:
            try:
                self.draft_store.accepted(self.account.id, draft, raw, result.accepted)
            except Exception:
                log.exception("saving local sent copy failed")
                result.warning = "Mail was accepted, but saving its local delivery record failed. Check Sent before retrying."
        # The message has left. Filing its copy in Sent and marking the original
        # as answered is a job of its own (file_sent_copy), so that a slow or
        # silent mail server can never keep the message window waiting after
        # the mail itself was accepted.
        result.raw = raw
        return result

    def file_sent_copy(self, draft: sending.Draft, raw: bytes) -> str:
        """After a message was accepted: its copy in Sent (Gmail files it by
        itself) and the original marked as answered. Returns a warning to say,
        or ""."""
        warning = ""
        if not self.account.is_gmail:
            if not self.folders:
                # This account hasn't been opened in the window yet, so its folders aren't
                # known here: take the saved list, or ask the server.
                self.folders = self.store.load_folders(self.account.id) or []
            if not self.folders:
                try:
                    self.list_folders()
                except Exception:
                    log.exception("listing folders to find Sent failed")
            sent = next((f for f in self.folders if f.special == "sent"), None)
            if sent:
                try:
                    self._run(lambda c: c.append(sent.path, raw), retry=False)
                except Exception:
                    log.exception("saving to Sent failed")
                    warning += " Mail was accepted, but its Sent folder copy could not be confirmed."
            else:
                warning += " Mail was accepted, but this account has no Sent folder."
        if draft.reply_source and draft.reply_source[0] == self.account.id:
            _acct, folder, uid = draft.reply_source
            try:
                self._run(lambda c: c.set_flags(folder, [uid], "\\Answered", True))
            except Exception:
                log.exception("marking answered failed")
        for extra_dest in getattr(draft, "copy_sent_folders", ()) or ():
            try:
                if self.rules_state is not None:
                    fp = self.rules_state.echo_fingerprint(draft.message_id, draft.subject, self.account.email, len(raw))
                    self.rules_state.record_echo(self.account.id, extra_dest, fp)
                self._run(lambda c, d=extra_dest: c.append(d, raw), retry=False)
            except Exception:
                log.exception("copying sent message to %s failed", extra_dest)
                warning += f" Mail was accepted, but copying it to '{extra_dest}' could not be confirmed."
        return warning.strip()


def finish_all() -> None:
    """Called once the window has closed: wait for changes still being made on the server,
    but not for anything that is only reading. A slow or dead connection must not keep
    Postroom running unseen."""
    sessions = list(_sessions)
    concurrent.futures.wait([f for s in sessions for f, write in s._jobs if write],
                            timeout=AccountSession.CLOSING_TIME)
    concurrent.futures.wait([s._bye for s in sessions if s._bye is not None],
                            timeout=AccountSession.GOODBYE_TIME)


def check_login(account: Account, password: str) -> None:
    """Try signing in; raises ImapError with a readable message on failure."""
    c = ImapClient(account, password)
    c.connect()
    c.close()
