"""Keyboard-first, AT-SPI accessible GTK 4 UI for Classic Outlook-style Mail Rules and Alerts.

Provides:
- CreateRuleWindow (quick rule creation from one or more selected messages, including sent mail)
- QuickAlwaysMoveWindow (Always Move Messages From / Sent To)
- RuleWizardWindow (5-step full Rules Wizard with templates, nested AND/OR/NOT groups, live summary)
- RulesManagerWindow (Manage Rules and Alerts with search, filters, bulk ops, reorder, quick change, repair)
- RunRulesWindow (Run Rules Now with preview-by-default, safety gates, progress, cancel, retry, undo)
- ExplainRulesWindow (recorded history + dry-run evaluation trace for a message)
- ImportRulesWindow & ExportRulesWindow (validated JSON portability + honest .rwz migration checklist)
- RuleHistoryWindow (searchable bounded activity history)
- NewItemAlertsWindow (keyboard-operable custom alerts list)
- OutboxWindow (scheduled delayed outgoing mail with Edit, Cancel Send, Send Now)
- TemplatesWindow & ContactGroupsWindow
"""
from __future__ import annotations

from email.utils import getaddresses, parseaddr
from pathlib import Path
import threading
import time
from typing import Any, Callable

from gi.repository import Gdk, Gio, GLib, Gtk

from .. import folder_tree, provider_rules, rule_engine, sending, sounds, threads
from ..config import Account
from ..models import Folder, Message
from ..rules import (
    ACTION_SPECS,
    CONDITION_SPECS,
    DIRECTION_INCOMING,
    DIRECTION_OUTGOING,
    LOCATION_LOCAL,
    LOCATION_SERVER,
    OPERATOR_LABELS,
    RULE_TEMPLATES,
    UNARY_OPS,
    UNAVAILABLE_CAPABILITIES,
    Condition,
    ContactGroup,
    EvalNode,
    ReplyTemplate,
    Rule,
    RuleAction,
    RuleGroup,
    describe_action,
    describe_condition,
    describe_group,
    describe_rule,
    detect_rule_overlaps,
    strip_reply_prefix,
    suggest_rule_name,
    valid_email_address,
    validate_group,
    validate_rule,
)
from .common import (
    announce,
    ask,
    confirm,
    dismissed,
    dropdown,
    focus_within,
    mods,
    set_description,
    set_label,
    standalone_window,
)


def _bind_escape(win: Gtk.Window, on_escape: Callable[[], None] | None = None) -> None:
    kc = Gtk.EventControllerKey()
    kc.connect(
        "key-pressed",
        lambda _c, kv, _code, state: (
            ((on_escape or win.close)(), True)[1]
            if kv == Gdk.KEY_Escape and not mods(state)
            else False
        ),
    )
    win.add_controller(kc)


def _folders_for_account(main_win, account_id: str) -> list[Folder]:
    sess = main_win.sessions.get(account_id)
    folders = (sess.folders if sess and sess.folders else None) or main_win.store.load_folders(account_id) or []
    return [f for f in folders if f.selectable]


def _folder_display_map(folders: list[Folder]) -> dict[str, str]:
    out: dict[str, str] = {}
    tree = folder_tree.build(folders)

    def _walk(nodes, prefix=""):
        for n in nodes:
            lbl = f"{prefix}{n.name}"
            if n.folder:
                out[n.folder.path] = lbl
            _walk(n.children, lbl + " / ")

    _walk(tree)
    for f in folders:
        out.setdefault(f.path, f.display_name)
    return out


def _refresh_main_if_needed(main_win, account_id: str) -> None:
    if main_win.account and main_win.account.id == account_id and main_win.folder:
        main_win.sync_current(quiet=True)


# =============================================================================================
# Shared Pickers: Folder Picker with New Folder, Sound Picker, Contact/Group Picker
# =============================================================================================

class NewFolderWindow(Gtk.Window):
    """Create a folder on the IMAP server immediately, explaining that creation is immediate."""

    def __init__(self, parent: Gtk.Window, main_win, account: Account, on_created: Callable[[Folder], None]):
        super().__init__(title=f"New Folder in {account.name}", default_width=460)
        standalone_window(self, parent)
        self.main_win = main_win
        self.account = account
        self.on_created = on_created

        folders = _folders_for_account(main_win, account.id)
        fmap = _folder_display_map(folders)
        self._parents = [("", "(Top level of account)")] + [(f.path, fmap.get(f.path, f.name)) for f in folders]

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(box)
        note = Gtk.Label(
            label="Note: Creating a folder creates it immediately on your mail server, "
                  "even if you later cancel saving the rule.",
            wrap=True, xalign=0,
        )
        box.append(note)

        lbl_name = Gtk.Label(label="Folder _name", use_underline=True, xalign=0)
        self.name_entry = Gtk.Entry()
        lbl_name.set_mnemonic_widget(self.name_entry)
        set_label(self.name_entry, "Folder name")
        box.append(lbl_name)
        box.append(self.name_entry)

        lbl_parent = Gtk.Label(label="_Inside folder", use_underline=True, xalign=0)
        self.parent_dd = dropdown([lbl for _, lbl in self._parents])
        lbl_parent.set_mnemonic_widget(self.parent_dd)
        set_label(self.parent_dd, "Inside folder")
        box.append(lbl_parent)
        box.append(self.parent_dd)

        self.status = Gtk.Label(wrap=True, xalign=0, visible=False)
        box.append(self.status)

        btns = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        cancel = Gtk.Button(label="_Cancel", use_underline=True)
        cancel.connect("clicked", lambda *_: self.close())
        self.create_btn = Gtk.Button(label="_Create Folder", use_underline=True)
        self.create_btn.add_css_class("suggested-action")
        self.create_btn.connect("clicked", self._create)
        self.name_entry.connect("activate", self._create)
        btns.append(cancel)
        btns.append(self.create_btn)
        box.append(btns)
        _bind_escape(self)
        self.name_entry.grab_focus()

    def _say_err(self, text: str) -> None:
        self.status.set_text(text)
        self.status.set_visible(True)
        announce(self, text, True)

    def _create(self, *_) -> None:
        name = self.name_entry.get_text().strip()
        if not name:
            self._say_err("Enter a non-blank folder name.")
            self.name_entry.grab_focus()
            return
        parent_path = self._parents[self.parent_dd.get_selected()][0]
        sess = self.main_win.sessions.get(self.account.id)
        if sess is None:
            self._say_err("Account session is not available.")
            return
        self.create_btn.set_sensitive(False)
        announce(self, f"Creating folder {name}…")

        def _done(folders: list[Folder]):
            if self.main_win.account and self.main_win.account.id == self.account.id:
                self.main_win._show_folders(folders)
            created = next(
                (f for f in folders if f.name == name and (not parent_path or f.path.startswith(parent_path))),
                next((f for f in folders if f.name == name), None),
            )
            if created is None:
                created = Folder(path=f"{parent_path}/{name}" if parent_path else name, name=name, delimiter="/")
            announce(self.main_win, f"Created folder {name} on {self.account.name}.")
            self.close()
            self.on_created(created)

        def _err(e: Exception):
            self.create_btn.set_sensitive(True)
            self._say_err(str(e))

        sess.submit(sess.create_folder, name, parent_path, on_done=_done, on_error=_err)


class RuleFolderPickerWindow(Gtk.Window):
    """Searchable folder chooser with a built-in New Folder button."""

    def __init__(self, parent: Gtk.Window, main_win, account: Account, title: str,
                 on_pick: Callable[[Folder], None]):
        super().__init__(title=title, default_width=500, default_height=440)
        standalone_window(self, parent)
        self.main_win = main_win
        self.account = account
        self.on_pick = on_pick

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(box)

        lbl = Gtk.Label(label="_Find folder", use_underline=True, xalign=0)
        self.search = Gtk.SearchEntry()
        lbl.set_mnemonic_widget(self.search)
        set_label(self.search, "Find folder")
        box.append(lbl)
        box.append(self.search)

        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        set_label(self.listbox, title)
        self.listbox.connect("row-activated", lambda _l, row: self._choose(row))
        box.append(Gtk.ScrolledWindow(child=self.listbox, vexpand=True))

        btns = Gtk.Box(spacing=8)
        new_btn = Gtk.Button(label="_New Folder…", use_underline=True)
        new_btn.connect("clicked", self._new_folder)
        cancel = Gtk.Button(label="_Cancel", use_underline=True)
        cancel.connect("clicked", lambda *_: self.close())
        choose_btn = Gtk.Button(label="C_hoose Folder", use_underline=True)
        choose_btn.add_css_class("suggested-action")
        choose_btn.connect("clicked", lambda *_: self._choose(self.listbox.get_selected_row() or self.listbox.get_row_at_index(0)))
        btns.append(new_btn)
        btns.append(cancel)
        btns.append(choose_btn)
        box.append(btns)

        self.search.connect("search-changed", lambda *_: self._fill())
        self.search.connect("activate", lambda *_: self._choose(self.listbox.get_row_at_index(0)))
        kc = Gtk.EventControllerKey()
        kc.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        kc.connect("key-pressed", self._key)
        self.add_controller(kc)
        self._reload_entries()
        self.search.grab_focus()

    def _reload_entries(self) -> None:
        folders = _folders_for_account(self.main_win, self.account.id)
        fmap = _folder_display_map(folders)
        self.entries = [(fmap.get(f.path, f.display_name), f) for f in folders]
        self._fill()

    def _fill(self) -> None:
        q = self.search.get_text().strip().lower()
        self.listbox.remove_all()
        count = 0
        for label, folder in self.entries:
            if q and q not in label.lower() and q not in folder.path.lower():
                continue
            row = Gtk.ListBoxRow()
            row.folder = folder
            row.set_child(Gtk.Label(label=f"{label} ({folder.path})" if label != folder.path else label,
                                    xalign=0, margin_start=6, margin_top=3, margin_bottom=3))
            set_label(row, label)
            self.listbox.append(row)
            count += 1
        if count:
            self.listbox.select_row(self.listbox.get_row_at_index(0))
        if q:
            announce(self, f"{count} folder{'s' if count != 1 else ''}")

    def _key(self, _c, kv, _code, state) -> bool:
        if kv == Gdk.KEY_Escape and not mods(state):
            self.close()
            return True
        if kv == Gdk.KEY_Down and focus_within(self, self.search):
            r0 = self.listbox.get_row_at_index(0)
            if r0:
                self.listbox.select_row(r0)
                r0.grab_focus()
            return True
        return False

    def _new_folder(self, *_) -> None:
        def _after(created: Folder):
            self._reload_entries()
            self.close()
            self.on_pick(created)
        NewFolderWindow(self, self.main_win, self.account, _after).present()

    def _choose(self, row) -> None:
        if row is None:
            announce(self, "No matching folder selected.", True)
            return
        folder = row.folder
        self.close()
        self.on_pick(folder)


class ContactOrGroupPickerWindow(Gtk.Window):
    """Searchable contact and contact-group picker."""

    def __init__(self, parent: Gtk.Window, main_win, on_pick: Callable[[str], None]):
        super().__init__(title="Choose Contact or Group", default_width=500, default_height=420)
        standalone_window(self, parent)
        self.main_win = main_win
        self.on_pick = on_pick

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(box)
        lbl = Gtk.Label(label="_Search contacts and groups", use_underline=True, xalign=0)
        self.search = Gtk.SearchEntry()
        lbl.set_mnemonic_widget(self.search)
        set_label(self.search, "Search contacts and groups")
        box.append(lbl)
        box.append(self.search)

        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        set_label(self.listbox, "Contacts and groups")
        self.listbox.connect("row-activated", lambda _l, r: self._choose(r))
        box.append(Gtk.ScrolledWindow(child=self.listbox, vexpand=True))

        btns = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        cancel = Gtk.Button(label="_Cancel", use_underline=True)
        cancel.connect("clicked", lambda *_: self.close())
        ok = Gtk.Button(label="_Choose", use_underline=True)
        ok.add_css_class("suggested-action")
        ok.connect("clicked", lambda *_: self._choose(self.listbox.get_selected_row() or self.listbox.get_row_at_index(0)))
        btns.append(cancel)
        btns.append(ok)
        box.append(btns)

        self.search.connect("search-changed", lambda *_: self._fill())
        self.search.connect("activate", lambda *_: self._choose(self.listbox.get_row_at_index(0)))
        _bind_escape(self)
        self._fill()
        self.search.grab_focus()

    def _fill(self) -> None:
        q = self.search.get_text().strip().lower()
        self.listbox.remove_all()
        for g in self.main_win.app.rules_cfg.groups:
            desc = f"Group: {g.name} ({len(g.members)} members)"
            if q and q not in desc.lower():
                continue
            row = Gtk.ListBoxRow()
            row.token = f"group:{g.name}"
            row.set_child(Gtk.Label(label=desc, xalign=0, margin_start=6))
            set_label(row, desc)
            self.listbox.append(row)
        with self.main_win.store.lock:
            rows = self.main_win.store.db.execute(
                "SELECT email, name, source FROM contacts ORDER BY score DESC, last_ts DESC LIMIT 200"
            ).fetchall()
        for em, nm, src in rows:
            txt = f"{nm} <{em}> ({src})" if nm else f"{em} ({src})"
            if q and q not in txt.lower():
                continue
            row = Gtk.ListBoxRow()
            row.token = em
            row.set_child(Gtk.Label(label=txt, xalign=0, margin_start=6))
            set_label(row, txt)
            self.listbox.append(row)
        if self.listbox.get_row_at_index(0):
            self.listbox.select_row(self.listbox.get_row_at_index(0))

    def _choose(self, row) -> None:
        if row is None:
            announce(self, "No contact or group selected.", True)
            return
        val = row.token
        self.close()
        self.on_pick(val)


class SoundPickerBox(Gtk.Box):
    """Accessible WAV sound selector with Browse, Preview, and Stop Preview."""

    def __init__(self, parent_win: Gtk.Window, initial_path: str = ""):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.parent_win = parent_win
        row1 = Gtk.Box(spacing=8)
        self.path_entry = Gtk.Entry(text=initial_path or "", hexpand=True,
                                    placeholder_text="Leave blank for Postroom built-in chime, or enter WAV path")
        set_label(self.path_entry, "Sound file path (blank for built-in chime)")
        browse = Gtk.Button(label="_Browse WAV…", use_underline=True)
        set_label(browse, "Browse for local WAV sound file")
        browse.connect("clicked", self._browse)
        preview = Gtk.Button(label="P_review Sound", use_underline=True)
        set_label(preview, "Preview chosen sound")
        preview.connect("clicked", self._preview)
        stop = Gtk.Button(label="St_op Preview", use_underline=True)
        set_label(stop, "Stop sound preview")
        stop.connect("clicked", self._stop)
        row1.append(self.path_entry)
        row1.append(browse)
        row1.append(preview)
        row1.append(stop)
        self.append(row1)

    def get_sound_path(self) -> str:
        return self.path_entry.get_text().strip()

    def set_sound_path(self, path: str) -> None:
        self.path_entry.set_text(path or "")

    def _browse(self, *_) -> None:
        dlg = Gtk.FileDialog(title="Choose WAV Sound File")

        def _done(d, res):
            try:
                f = d.open_finish(res)
            except GLib.Error as e:
                if not dismissed(e):
                    announce(self.parent_win, f"Could not select sound: {e.message}", True)
                return
            p = f.get_path() or ""
            err = sounds.validate_sound_file(p) if p else "Selected sound has no local file path."
            if err:
                announce(self.parent_win, err, True)
                return
            self.path_entry.set_text(p)
            announce(self.parent_win, f"Selected sound {Path(p).name}")

        dlg.open(self.parent_win, None, _done)

    def _preview(self, *_) -> None:
        ok, msg = sounds.start_preview(self.get_sound_path() or None)
        announce(self.parent_win, msg, not ok)

    def _stop(self, *_) -> None:
        stopped = sounds.stop_preview()
        announce(self.parent_win, "Stopped sound preview." if stopped else "No sound preview is playing.")


# =============================================================================================
# Reply Templates & Contact Groups Windows
# =============================================================================================

class TemplatesWindow(Gtk.Window):
    """Accessible Reply Template chooser, preview, and editor."""

    def __init__(self, parent: Gtk.Window, main_win, on_pick: Callable[[ReplyTemplate], None] | None = None):
        super().__init__(title="Reply Templates", default_width=640, default_height=500)
        standalone_window(self, parent)
        self.main_win = main_win
        self.rules_cfg = main_win.app.rules_cfg
        self.on_pick = on_pick
        self.current_id: str | None = None

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(box)

        lbl_list = Gtk.Label(label="Saved _templates", use_underline=True, xalign=0)
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        lbl_list.set_mnemonic_widget(self.listbox)
        set_label(self.listbox, "Saved reply templates")
        self.listbox.connect("row-selected", self._selected)
        box.append(lbl_list)
        box.append(Gtk.ScrolledWindow(child=self.listbox, min_content_height=120))

        grid = Gtk.Grid(column_spacing=10, row_spacing=6)
        self.name_entry = Gtk.Entry(hexpand=True)
        self.subj_entry = Gtk.Entry(hexpand=True, placeholder_text="Leave empty to use Re: original subject")
        for i, (lt, w) in enumerate((("Template _name", self.name_entry), ("Reply _subject", self.subj_entry))):
            l = Gtk.Label(label=lt, use_underline=True, mnemonic_widget=w, xalign=0)
            set_label(w, lt.replace("_", ""))
            grid.attach(l, 0, i, 1, 1)
            grid.attach(w, 1, i, 1, 1)
        box.append(grid)

        lbl_body = Gtk.Label(label="Template _body", use_underline=True, xalign=0)
        self.body_view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, vexpand=True, accepts_tab=False)
        lbl_body.set_mnemonic_widget(self.body_view)
        set_label(self.body_view, "Template body")
        box.append(lbl_body)
        box.append(Gtk.ScrolledWindow(child=self.body_view, vexpand=True))

        self.status = Gtk.Label(wrap=True, xalign=0)
        box.append(self.status)

        btns = Gtk.Box(spacing=8)
        for lbl, fn in (("_New", self._new), ("_Save Template", self._save), ("_Delete", self._delete)):
            b = Gtk.Button(label=lbl, use_underline=True)
            b.connect("clicked", fn)
            btns.append(b)
        if on_pick is not None:
            use_btn = Gtk.Button(label="_Use Selected Template", use_underline=True)
            use_btn.add_css_class("suggested-action")
            use_btn.connect("clicked", self._use)
            btns.append(use_btn)
        close_btn = Gtk.Button(label="_Close", use_underline=True)
        close_btn.connect("clicked", lambda *_: self.close())
        btns.append(close_btn)
        box.append(btns)

        _bind_escape(self)
        self._refresh()
        self.name_entry.grab_focus()

    def _say(self, msg: str, err: bool = False) -> None:
        self.status.set_text(msg)
        announce(self, msg, err)

    def _refresh(self, select_id: str | None = None) -> None:
        self.listbox.remove_all()
        target_row = None
        for t in self.rules_cfg.templates:
            row = Gtk.ListBoxRow()
            row.tmpl = t
            txt = f"{t.name} — Subject: {t.subject or '(Re: original)'}"
            row.set_child(Gtk.Label(label=txt, xalign=0, margin_start=6))
            set_label(row, txt)
            self.listbox.append(row)
            if t.id == select_id:
                target_row = row
        if target_row or self.listbox.get_row_at_index(0):
            self.listbox.select_row(target_row or self.listbox.get_row_at_index(0))

    def _selected(self, _lb, row) -> None:
        if row is None:
            return
        t: ReplyTemplate = row.tmpl
        self.current_id = t.id
        self.name_entry.set_text(t.name)
        self.subj_entry.set_text(t.subject)
        self.body_view.get_buffer().set_text(t.body)

    def _new(self, *_) -> None:
        self.current_id = None
        self.name_entry.set_text("")
        self.subj_entry.set_text("")
        self.body_view.get_buffer().set_text("")
        self.name_entry.grab_focus()

    def _save(self, *_) -> None:
        nm = self.name_entry.get_text().strip()
        buf = self.body_view.get_buffer()
        body = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False).strip()
        if not nm:
            self._say("Enter a template name.", True)
            self.name_entry.grab_focus()
            return
        if not body:
            self._say("Enter template reply text.", True)
            self.body_view.grab_focus()
            return
        tmpl = ReplyTemplate(name=nm, subject=self.subj_entry.get_text().strip(), body=body)
        if self.current_id:
            tmpl.id = self.current_id
        saved = self.rules_cfg.upsert_template(tmpl)
        self.current_id = saved.id
        self._refresh(saved.id)
        self._say(f"Saved reply template '{saved.name}'.")

    def _delete(self, *_) -> None:
        if not self.current_id:
            return
        self.rules_cfg.delete_template(self.current_id)
        self._new()
        self._refresh()
        self._say("Deleted reply template.")

    def _use(self, *_) -> None:
        row = self.listbox.get_selected_row()
        if row is None:
            self._say("Save or select a template first.", True)
            return
        tmpl = row.tmpl
        self.close()
        if self.on_pick:
            self.on_pick(tmpl)


class ContactGroupsWindow(Gtk.Window):
    """Accessible manager for Contact Groups / Distribution Lists."""

    def __init__(self, parent: Gtk.Window, main_win):
        super().__init__(title="Contact Groups", default_width=620, default_height=480)
        standalone_window(self, parent)
        self.main_win = main_win
        self.rules_cfg = main_win.app.rules_cfg
        self.current_id: str | None = None

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(box)

        lbl = Gtk.Label(label="_Groups", use_underline=True, xalign=0)
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        lbl.set_mnemonic_widget(self.listbox)
        set_label(self.listbox, "Contact groups")
        self.listbox.connect("row-selected", self._selected)
        box.append(lbl)
        box.append(Gtk.ScrolledWindow(child=self.listbox, min_content_height=110))

        grid = Gtk.Grid(column_spacing=10, row_spacing=6)
        self.name_entry = Gtk.Entry(hexpand=True)
        self.addr_entry = Gtk.Entry(hexpand=True, placeholder_text="Optional group distribution address (e.g. team@example.com)")
        self.members_entry = Gtk.Entry(hexpand=True, placeholder_text="Comma-separated member email addresses")
        for i, (lt, w) in enumerate((
            ("Group _name", self.name_entry),
            ("Group _address (optional)", self.addr_entry),
            ("_Member addresses (comma-separated)", self.members_entry),
        )):
            l = Gtk.Label(label=lt, use_underline=True, mnemonic_widget=w, xalign=0)
            set_label(w, lt.replace("_", ""))
            grid.attach(l, 0, i, 1, 1)
            grid.attach(w, 1, i, 1, 1)
        box.append(grid)

        self.status = Gtk.Label(wrap=True, xalign=0)
        box.append(self.status)

        btns = Gtk.Box(spacing=8)
        for lbl_b, fn in (("_New Group", self._new), ("_Save Group", self._save),
                          ("_Delete Group", self._delete), ("_Close", lambda *_: self.close())):
            b = Gtk.Button(label=lbl_b, use_underline=True)
            b.connect("clicked", fn)
            btns.append(b)
        box.append(btns)
        _bind_escape(self)
        self._refresh()
        self.name_entry.grab_focus()

    def _refresh(self, select_id: str | None = None) -> None:
        self.listbox.remove_all()
        target = None
        for g in self.rules_cfg.groups:
            row = Gtk.ListBoxRow()
            row.grp = g
            txt = f"{g.name} ({len(g.members)} members" + (f", address {g.group_address}" if g.group_address else "") + ")"
            row.set_child(Gtk.Label(label=txt, xalign=0, margin_start=6))
            set_label(row, txt)
            self.listbox.append(row)
            if g.id == select_id:
                target = row
        if target or self.listbox.get_row_at_index(0):
            self.listbox.select_row(target or self.listbox.get_row_at_index(0))

    def _selected(self, _lb, row) -> None:
        if row is None:
            return
        g: ContactGroup = row.grp
        self.current_id = g.id
        self.name_entry.set_text(g.name)
        self.addr_entry.set_text(g.group_address)
        self.members_entry.set_text(", ".join(g.members))

    def _new(self, *_) -> None:
        self.current_id = None
        self.name_entry.set_text("")
        self.addr_entry.set_text("")
        self.members_entry.set_text("")
        self.name_entry.grab_focus()

    def _save(self, *_) -> None:
        nm = self.name_entry.get_text().strip()
        if not nm:
            self.status.set_text("Enter a group name.")
            announce(self, "Enter a group name.", True)
            self.name_entry.grab_focus()
            return
        gaddr = self.addr_entry.get_text().strip()
        if gaddr and not valid_email_address(gaddr):
            self.status.set_text(f"Invalid group email address: {gaddr}")
            announce(self, f"Invalid group email address: {gaddr}", True)
            self.addr_entry.grab_focus()
            return
        members = [a for _, a in getaddresses([self.members_entry.get_text()]) if a]
        bad = [m for m in members if not valid_email_address(m)]
        if bad:
            self.status.set_text(f"Invalid member email address: {bad[0]}")
            announce(self, f"Invalid member email address: {bad[0]}", True)
            self.members_entry.grab_focus()
            return
        grp = ContactGroup(name=nm, group_address=gaddr, members=members)
        if self.current_id:
            grp.id = self.current_id
        saved = self.rules_cfg.upsert_group(grp)
        self.current_id = saved.id
        self._refresh(saved.id)
        self.status.set_text(f"Saved group '{saved.name}'.")
        announce(self, f"Saved group '{saved.name}'.")

    def _delete(self, *_) -> None:
        if not self.current_id:
            return
        self.rules_cfg.delete_group(self.current_id)
        self._new()
        self._refresh()
        announce(self, "Deleted contact group.")


# =============================================================================================
# Way 1: Create Rule From Selected Message(s) & Quick Always Move
# =============================================================================================

class CreateRuleWindow(Gtk.Window):
    """Short accessible Create Rule dialog prefilled from one or more selected messages."""

    def __init__(self, main_win, messages: list[Message], is_sent_folder: bool = False):
        super().__init__(title="Create Rule", default_width=640, default_height=620)
        standalone_window(self, main_win)
        self.main_win = main_win
        self.messages = list(messages)
        self.is_sent_folder = is_sent_folder

        # Resolve source account(s) and folder(s) accurately even across threads/search
        acct_ids = list(dict.fromkeys(m.account_id for m in messages if m.account_id))
        self.accounts = [a for a in main_win.cfg.accounts if a.id in acct_ids] or list(main_win.cfg.accounts)
        self.account = self.accounts[0]
        self.source_folders = list(dict.fromkeys(m.folder for m in messages if m.folder)) or ["INBOX"]
        self.dest_folder: str = ""

        # Extract unique parsed sender and recipient addresses (NEVER display-name-only)
        senders: list[str] = []
        recipients: list[str] = []
        for m in messages:
            _, s_addr = parseaddr(m.from_addr)
            cand_s = s_addr if "@" in s_addr else (m.from_addr.strip() if "@" in m.from_addr else "")
            if cand_s and cand_s.casefold() not in {x.casefold() for x in senders}:
                senders.append(cand_s)
            for _, r_addr in getaddresses([m.to, m.cc]):
                if "@" in r_addr and r_addr.casefold() not in {x.casefold() for x in recipients}:
                    recipients.append(r_addr)

        own = self.account.own_addresses
        sent_like = is_sent_folder or (bool(senders) and all(s.casefold() in own for s in senders))

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                        margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(Gtk.ScrolledWindow(child=outer, vexpand=True))

        # Ambiguous account/folder selector when needed
        if len(self.accounts) > 1 or len(self.source_folders) > 1:
            src_row = Gtk.Box(spacing=8)
            lbl_a = Gtk.Label(label="Rule _account", use_underline=True, xalign=0)
            self.acct_dd = dropdown([f"{a.name} <{a.email}>" for a in self.accounts])
            lbl_a.set_mnemonic_widget(self.acct_dd)
            set_label(self.acct_dd, "Rule account")
            self.acct_dd.connect("notify::selected", self._acct_changed)
            src_row.append(lbl_a)
            src_row.append(self.acct_dd)
            outer.append(src_row)
        else:
            self.acct_dd = None
            outer.append(Gtk.Label(
                label=f"Account: {self.account.name} <{self.account.email}>, Source folder: {self.source_folders[0]}",
                xalign=0, wrap=True,
            ))

        if len(messages) > 1:
            outer.append(Gtk.Label(
                label=f"{len(messages)} messages selected: {len(senders)} unique sender(s), "
                      f"{len(recipients)} unique recipient(s). Review addresses below before saving.",
                xalign=0, wrap=True,
            ))

        head_c = Gtk.Label(label="When I get email with all of the selected conditions", xalign=0)
        head_c.add_css_class("pane-heading")
        outer.append(head_c)

        # 1. From sender
        self.chk_from = Gtk.CheckButton(label="_From sender address(es)", use_underline=True,
                                        active=bool(senders) and not sent_like)
        self.entry_from = Gtk.Entry(text=", ".join(senders), hexpand=True)
        set_label(self.entry_from, "Edit sender email addresses")
        outer.append(self.chk_from)
        outer.append(self.entry_from)

        # 2. Subject contains
        raw_subj = messages[-1].subject or ""
        self.chk_subject = Gtk.CheckButton(label="S_ubject contains", use_underline=True, active=False)
        subj_row = Gtk.Box(spacing=8)
        self.entry_subject = Gtk.Entry(text=raw_subj, hexpand=True)
        set_label(self.entry_subject, "Edit subject words to match")
        strip_btn = Gtk.Button(label="Strip Re:/Fwd: _prefix", use_underline=True)
        set_label(strip_btn, "Remove Re or Fwd reply prefix from subject")
        strip_btn.connect("clicked", self._strip_prefix)
        subj_row.append(self.entry_subject)
        subj_row.append(strip_btn)
        outer.append(self.chk_subject)
        outer.append(subj_row)

        # 3. Sent to
        filtered_recips = ([r for r in recipients if r.casefold() not in own] or recipients) if sent_like else recipients
        self.chk_sent_to = Gtk.CheckButton(label="Sent _to address(es)", use_underline=True,
                                           active=sent_like and bool(filtered_recips))
        self.entry_sent_to = Gtk.Entry(text=", ".join(filtered_recips), hexpand=True)
        set_label(self.entry_sent_to, "Edit Sent To email addresses")
        outer.append(self.chk_sent_to)
        outer.append(self.entry_sent_to)

        head_a = Gtk.Label(label="Do the following", xalign=0)
        head_a.add_css_class("pane-heading")
        outer.append(head_a)

        # Quick action 1: Move to folder
        self.chk_move = Gtk.CheckButton(label="_Move the item to folder", use_underline=True, active=True)
        move_row = Gtk.Box(spacing=8)
        self.folder_lbl = Gtk.Entry(editable=False, hexpand=True, placeholder_text="(No folder chosen yet)")
        set_label(self.folder_lbl, "Selected destination folder for Move")
        pick_btn = Gtk.Button(label="_Choose Folder…", use_underline=True)
        set_label(pick_btn, "Choose destination folder for Move")
        pick_btn.connect("clicked", self._pick_folder)
        new_f_btn = Gtk.Button(label="_New Folder…", use_underline=True)
        set_label(new_f_btn, "Create new destination folder")
        new_f_btn.connect("clicked", self._create_folder)
        move_row.append(self.folder_lbl)
        move_row.append(pick_btn)
        move_row.append(new_f_btn)
        outer.append(self.chk_move)
        outer.append(move_row)

        # Quick action 2: Play a sound
        self.chk_sound = Gtk.CheckButton(label="Pla_y a sound", use_underline=True, active=False)
        self.sound_box = SoundPickerBox(self)
        outer.append(self.chk_sound)
        outer.append(self.sound_box)

        # Quick action 3: Show alert
        self.chk_alert = Gtk.CheckButton(label="Display in the New Item _Alert window", use_underline=True, active=False)
        self.entry_alert = Gtk.Entry(text=f"New mail matching rule: {strip_reply_prefix(raw_subj) or 'Alert'}", hexpand=True)
        set_label(self.entry_alert, "Custom alert message text")
        outer.append(self.chk_alert)
        outer.append(self.entry_alert)

        # Run on existing messages (MUST default unchecked!)
        folder_title = self.source_folders[0]
        self.chk_run_now = Gtk.CheckButton(
            label=f"_Run this rule now on messages already in {folder_title}",
            use_underline=True,
            active=False,
        )
        outer.append(self.chk_run_now)

        self.error_lbl = Gtk.Label(wrap=True, xalign=0, selectable=True, visible=False)
        outer.append(self.error_lbl)

        btns = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        adv_btn = Gtk.Button(label="Ad_vanced Options…", use_underline=True)
        set_description(adv_btn, "Carries all current selections into the full 5-step Rules Wizard.")
        adv_btn.connect("clicked", self._open_advanced)
        cancel_btn = Gtk.Button(label="_Cancel", use_underline=True)
        cancel_btn.connect("clicked", lambda *_: self.close())
        save_btn = Gtk.Button(label="_Save Rule", use_underline=True)
        save_btn.add_css_class("suggested-action")
        save_btn.connect("clicked", lambda *_: self._save())
        btns.append(adv_btn)
        btns.append(cancel_btn)
        btns.append(save_btn)
        outer.append(btns)

        _bind_escape(self)
        self.connect("close-request", lambda *_: (sounds.stop_preview(), False)[1])
        self.chk_from.grab_focus()

    def _acct_changed(self, *_) -> None:
        if self.acct_dd is not None:
            self.account = self.accounts[self.acct_dd.get_selected()]
            self.dest_folder = ""
            self.folder_lbl.set_text("")

    def _strip_prefix(self, *_) -> None:
        cleaned = strip_reply_prefix(self.entry_subject.get_text())
        self.entry_subject.set_text(cleaned)
        announce(self, f"Subject text is now: {cleaned or '(empty)'}")

    def _set_folder(self, folder: Folder) -> None:
        self.dest_folder = folder.path
        fmap = _folder_display_map(_folders_for_account(self.main_win, self.account.id))
        self.folder_lbl.set_text(f"{fmap.get(folder.path, folder.display_name)} ({folder.path})")
        self.chk_move.set_active(True)
        self.folder_lbl.grab_focus()

    def _pick_folder(self, *_) -> None:
        RuleFolderPickerWindow(self, self.main_win, self.account,
                               "Choose Destination Folder for Move", self._set_folder).present()

    def _create_folder(self, *_) -> None:
        NewFolderWindow(self, self.main_win, self.account, self._set_folder).present()

    def _show_error(self, msg: str, widget: Gtk.Widget | None = None) -> None:
        self.error_lbl.set_text(msg)
        self.error_lbl.set_visible(True)
        announce(self, msg, True)
        if widget:
            widget.grab_focus()

    def _build_draft_rule(self) -> Rule:
        conds: list[Condition] = []
        if self.chk_from.get_active():
            addrs = [a for _, a in getaddresses([self.entry_from.get_text()]) if a]
            conds.append(Condition("from_people", "is", addrs))
        if self.chk_subject.get_active():
            s = self.entry_subject.get_text().strip()
            conds.append(Condition("subject", "contains", [s] if s else []))
        if self.chk_sent_to.get_active():
            addrs = [a for _, a in getaddresses([self.entry_sent_to.get_text()]) if a]
            conds.append(Condition("sent_to", "is", addrs, extra={"where": "to_or_cc"}))

        acts: list[RuleAction] = []
        if self.chk_move.get_active():
            acts.append(RuleAction("move_to_folder", {"folder": self.dest_folder}))
        if self.chk_sound.get_active():
            acts.append(RuleAction("play_sound", {"sound_path": self.sound_box.get_sound_path()}))
        if self.chk_alert.get_active():
            acts.append(RuleAction("custom_alert", {"text": self.entry_alert.get_text().strip()}))

        fmap = _folder_display_map(_folders_for_account(self.main_win, self.account.id))
        rule = Rule(
            account_id=self.account.id,
            direction=DIRECTION_INCOMING,
            conditions=RuleGroup("all", conds),
            actions=acts,
        )
        rule.name = suggest_rule_name(rule, fmap)
        return rule

    def _open_advanced(self, *_) -> None:
        draft_rule = self._build_draft_rule()
        run_now = self.chk_run_now.get_active()
        self.close()
        RuleWizardWindow(
            self.main_win,
            self.main_win,
            initial_account=self.account,
            existing_rule=draft_rule,
            is_new=True,
            initial_run_now=run_now,
            test_message=self.messages[-1] if self.messages else None,
        ).present()

    def _save(self, confirmed_unconditional: bool = False) -> None:
        rule = self._build_draft_rule()
        folders = _folders_for_account(self.main_win, self.account.id)
        known_f = {f.path for f in folders} if folders else None
        errs = validate_rule(rule, known_folders=known_f)
        if errs:
            e0 = errs[0]
            focus_w: Gtk.Widget | None = None
            if "folder" in e0.field_key:
                focus_w = self.folder_lbl
            elif "conditions:0" in e0.field_key and self.chk_from.get_active():
                focus_w = self.entry_from
            elif self.chk_subject.get_active():
                focus_w = self.entry_subject
            elif self.chk_sent_to.get_active():
                focus_w = self.entry_sent_to
            self._show_error(e0.message, focus_w)
            return

        if rule.conditions.is_empty() and not confirmed_unconditional:
            confirm(
                self,
                "Apply this rule to every incoming message?",
                "No conditions are checked, so this rule will apply to every eligible incoming message in "
                f"{self.account.name}. Save anyway?",
                "_Go Back",
                "_Save Unconditional Rule",
                lambda: self._save(confirmed_unconditional=True),
            )
            return

        saved = self.main_win.app.rules_cfg.upsert_rule(rule)
        run_now = self.chk_run_now.get_active()
        src_folder = self.source_folders[0]
        self.close()
        self.main_win.say(f"Saved rule '{saved.name}'.")
        if run_now:
            RunRulesWindow(
                self.main_win,
                account=self.account,
                initial_folder=src_folder,
                preselected_rule_ids={saved.id},
            ).present()


class QuickAlwaysMoveWindow(Gtk.Window):
    """Quick 'Always Move Messages From <addr>' or 'Always Move Messages Sent To <addr>'."""

    def __init__(self, main_win, messages: list[Message], by_sender: bool = True):
        self.main_win = main_win
        self.by_sender = by_sender
        acct = main_win.cfg.account(messages[0].account_id) or main_win.account or main_win.cfg.accounts[0]
        self.account = acct
        self.source_folder = messages[0].folder or "INBOX"

        addrs: list[str] = []
        for m in messages:
            if by_sender:
                _, a = parseaddr(m.from_addr)
                cand = a if "@" in a else (m.from_addr.strip() if "@" in m.from_addr else "")
                if cand and cand.casefold() not in {x.casefold() for x in addrs}:
                    addrs.append(cand)
            else:
                for _, a in getaddresses([m.to, m.cc]):
                    if "@" in a and a.casefold() not in {x.casefold() for x in addrs}:
                        addrs.append(a)
        self.addresses = addrs

        heading = (f"Always Move Messages From {', '.join(addrs) or 'Sender'}"
                   if by_sender else f"Always Move Messages Sent To {', '.join(addrs) or 'Recipient'}")
        super().__init__(title=heading[:90], default_width=520, default_height=460)
        standalone_window(self, main_win)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(box)

        lbl_addr = Gtk.Label(label="_Address(es) to match", use_underline=True, xalign=0)
        self.addr_entry = Gtk.Entry(text=", ".join(addrs))
        lbl_addr.set_mnemonic_widget(self.addr_entry)
        set_label(self.addr_entry, "Addresses to match")
        box.append(lbl_addr)
        box.append(self.addr_entry)

        lbl_f = Gtk.Label(label="_Find destination folder", use_underline=True, xalign=0)
        self.search = Gtk.SearchEntry()
        lbl_f.set_mnemonic_widget(self.search)
        set_label(self.search, "Find destination folder")
        box.append(lbl_f)
        box.append(self.search)

        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        set_label(self.listbox, "Destination folders")
        self.listbox.connect("row-activated", lambda _l, r: self._commit(r))
        box.append(Gtk.ScrolledWindow(child=self.listbox, vexpand=True))

        self.chk_run = Gtk.CheckButton(
            label=f"_Run now on existing messages in {self.source_folder}",
            use_underline=True,
            active=False,
        )
        box.append(self.chk_run)

        self.error_lbl = Gtk.Label(wrap=True, xalign=0, visible=False)
        box.append(self.error_lbl)

        btns = Gtk.Box(spacing=8)
        new_f = Gtk.Button(label="_New Folder…", use_underline=True)
        new_f.connect("clicked", lambda *_: NewFolderWindow(self, main_win, acct, self._folder_created).present())
        cancel = Gtk.Button(label="_Cancel", use_underline=True)
        cancel.connect("clicked", lambda *_: self.close())
        ok = Gtk.Button(label="_Save Rule", use_underline=True)
        ok.add_css_class("suggested-action")
        ok.connect("clicked", lambda *_: self._commit(self.listbox.get_selected_row() or self.listbox.get_row_at_index(0)))
        btns.append(new_f)
        btns.append(cancel)
        btns.append(ok)
        box.append(btns)

        self.search.connect("search-changed", lambda *_: self._fill())
        _bind_escape(self)
        self._reload_folders()
        self.search.grab_focus()

    def _reload_folders(self) -> None:
        folders = _folders_for_account(self.main_win, self.account.id)
        fmap = _folder_display_map(folders)
        self._entries = [(fmap.get(f.path, f.display_name), f) for f in folders]
        self._fill()

    def _fill(self) -> None:
        q = self.search.get_text().strip().lower()
        self.listbox.remove_all()
        for lbl, f in self._entries:
            if q and q not in lbl.lower():
                continue
            row = Gtk.ListBoxRow()
            row.folder = f
            row.set_child(Gtk.Label(label=lbl, xalign=0, margin_start=6, margin_top=2, margin_bottom=2))
            set_label(row, lbl)
            self.listbox.append(row)
        if self.listbox.get_row_at_index(0):
            self.listbox.select_row(self.listbox.get_row_at_index(0))

    def _folder_created(self, created: Folder) -> None:
        self._reload_folders()
        for i in range(200):
            r = self.listbox.get_row_at_index(i)
            if r is None:
                break
            if r.folder.path == created.path:
                self.listbox.select_row(r)
                break

    def _commit(self, row) -> None:
        if row is None:
            self.error_lbl.set_text("Choose a destination folder.")
            self.error_lbl.set_visible(True)
            announce(self, "Choose a destination folder.", True)
            return
        parsed_addrs = [a for _, a in getaddresses([self.addr_entry.get_text()]) if a]
        cond = (Condition("from_people", "is", parsed_addrs)
                if self.by_sender
                else Condition("sent_to", "is", parsed_addrs, extra={"where": "to_or_cc"}))
        dest: Folder = row.folder
        rule = Rule(
            account_id=self.account.id,
            direction=DIRECTION_INCOMING,
            conditions=RuleGroup("all", [cond]),
            actions=[RuleAction("move_to_folder", {"folder": dest.path})],
        )
        fmap = _folder_display_map(_folders_for_account(self.main_win, self.account.id))
        rule.name = suggest_rule_name(rule, fmap)
        errs = validate_rule(rule)
        if errs:
            self.error_lbl.set_text(errs[0].message)
            self.error_lbl.set_visible(True)
            announce(self, errs[0].message, True)
            self.addr_entry.grab_focus()
            return
        saved = self.main_win.app.rules_cfg.upsert_rule(rule)
        run_now = self.chk_run.get_active()
        self.close()
        self.main_win.say(f"Saved rule '{saved.name}'.")
        if run_now:
            RunRulesWindow(self.main_win, account=self.account,
                           initial_folder=self.source_folder, preselected_rule_ids={saved.id}).present()


# =============================================================================================
# Condition Editor, Action Editor, and Simple + Advanced Nested Group Editor
# =============================================================================================

class ConditionEditorWindow(Gtk.Window):
    """Accessible editor for a single Condition or Exception criterion."""

    def __init__(self, parent: Gtk.Window, main_win, account: Account, direction: str,
                 existing: Condition | None, on_save: Callable[[Condition], None],
                 title: str = "Edit Condition"):
        super().__init__(title=title, default_width=620, default_height=540)
        standalone_window(self, parent)
        self.main_win = main_win
        self.account = account
        self.direction = direction
        self.on_save = on_save

        self.specs = [s for s in CONDITION_SPECS.values() if direction in s.directions]
        init_cond = existing.clone() if existing else Condition(self.specs[0].field, self.specs[0].operators[0], [])

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(Gtk.ScrolledWindow(child=box, vexpand=True))

        # Field picker
        lbl_f = Gtk.Label(label="_Field to test", use_underline=True, xalign=0)
        self.field_dd = dropdown([f"{s.label} ({s.category})" for s in self.specs])
        lbl_f.set_mnemonic_widget(self.field_dd)
        set_label(self.field_dd, "Field to test")
        f_idx = next((i for i, s in enumerate(self.specs) if s.field == init_cond.field), 0)
        self.field_dd.set_selected(f_idx)
        box.append(lbl_f)
        box.append(self.field_dd)

        self.help_lbl = Gtk.Label(wrap=True, xalign=0)
        self.help_lbl.add_css_class("dim")
        box.append(self.help_lbl)

        # Operator picker
        lbl_op = Gtk.Label(label="_Operator", use_underline=True, xalign=0)
        self._current_ops: list[str] = []
        self.op_dd = dropdown(["is"])
        lbl_op.set_mnemonic_widget(self.op_dd)
        set_label(self.op_dd, "Comparison operator")
        box.append(lbl_op)
        box.append(self.op_dd)

        # Optional extra row (header name / recipient where / size unit)
        self.extra_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.header_entry = Gtk.Entry(placeholder_text="RFC 5322 header name, e.g. X-Mailer or List-Id",
                                      text=str(init_cond.extra.get("header") or ""))
        set_label(self.header_entry, "Header name")
        self.where_choices = [("to_or_cc", "To or Cc"), ("to", "To only"),
                              ("cc", "Cc only"), ("bcc", "Bcc (only when reliably available)")]
        self.where_dd = dropdown([lbl for _, lbl in self.where_choices])
        set_label(self.where_dd, "Recipient header to check")
        w_idx = next((i for i, (k, _) in enumerate(self.where_choices)
                      if k == init_cond.extra.get("where", "to_or_cc")), 0)
        self.where_dd.set_selected(w_idx)

        self.unit_choices = [("bytes", "Bytes"), ("kb", "KB"), ("mb", "MB")]
        self.unit_dd = dropdown([lbl for _, lbl in self.unit_choices])
        set_label(self.unit_dd, "Size unit")
        u_idx = next((i for i, (k, _) in enumerate(self.unit_choices)
                      if k == str(init_cond.extra.get("unit") or "bytes").lower()), 0)
        self.unit_dd.set_selected(u_idx)
        box.append(self.extra_box)

        # Choice dropdown (for fixed-choice fields) vs keyboard multi-value list
        self.choice_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._current_choices: list[tuple[str, str]] = []
        self.choice_dd = dropdown(["Default"])
        set_label(self.choice_dd, "Criterion value choice")
        self.choice_box.append(Gtk.Label(label="Choose value:", xalign=0))
        self.choice_box.append(self.choice_dd)
        box.append(self.choice_box)

        self.values_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        val_lbl = Gtk.Label(
            label="_Comparison values (for 'between' add 2 values: minimum then maximum; otherwise multiple values match ANY alternative, or NONE for negative operators)",
            use_underline=True, wrap=True, xalign=0,
        )
        self.val_entry = Gtk.Entry(hexpand=True)
        val_lbl.set_mnemonic_widget(self.val_entry)
        set_label(self.val_entry, "Value or phrase to add")
        val_btns = Gtk.Box(spacing=6)
        add_v = Gtk.Button(label="_Add Value", use_underline=True)
        add_v.connect("clicked", self._add_val)
        self.val_entry.connect("activate", self._add_val)
        edit_v = Gtk.Button(label="_Update Selected", use_underline=True)
        edit_v.connect("clicked", self._update_val)
        rem_v = Gtk.Button(label="_Remove Selected", use_underline=True)
        rem_v.connect("clicked", self._remove_val)
        self.pick_helper_btn = Gtk.Button(label="_Pick…", use_underline=True)
        self.pick_helper_btn.connect("clicked", self._pick_helper)
        for b in (add_v, edit_v, rem_v, self.pick_helper_btn):
            val_btns.append(b)

        self.val_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        set_label(self.val_list, "Configured comparison values")
        self.val_list.connect("row-selected", lambda _l, r: self.val_entry.set_text(r.val) if r else None)
        self.values_box.append(val_lbl)
        self.values_box.append(self.val_entry)
        self.values_box.append(val_btns)
        self.values_box.append(Gtk.ScrolledWindow(child=self.val_list, min_content_height=100))
        box.append(self.values_box)

        # Matching flags
        self.chk_case = Gtk.CheckButton(label="_Case-sensitive text matching", use_underline=True,
                                        active=init_cond.case_sensitive)
        self.chk_subdom = Gtk.CheckButton(label="Include _subdomains (e.g. mail.example.org matches example.org)",
                                          use_underline=True, active=init_cond.include_subdomains)
        self.chk_group_members = Gtk.CheckButton(
            label="For contact _groups, match known member addresses (uncheck to match only the group address)",
            use_underline=True, active=init_cond.expand_group_members,
        )
        box.append(self.chk_case)
        box.append(self.chk_subdom)
        box.append(self.chk_group_members)

        self.error_lbl = Gtk.Label(wrap=True, xalign=0, visible=False)
        box.append(self.error_lbl)

        btns = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        cancel = Gtk.Button(label="_Cancel", use_underline=True)
        cancel.connect("clicked", lambda *_: self.close())
        ok = Gtk.Button(label="_OK", use_underline=True)
        ok.add_css_class("suggested-action")
        ok.connect("clicked", self._save)
        btns.append(cancel)
        btns.append(ok)
        box.append(btns)

        self._values: list[str] = list(init_cond.values)
        self._initial_op = init_cond.operator
        self.field_dd.connect("notify::selected", self._field_changed)
        self.op_dd.connect("notify::selected", self._op_changed)
        _bind_escape(self)
        self._field_changed(first=True)
        self._render_values()
        self.field_dd.grab_focus()

    def _spec(self):
        return self.specs[self.field_dd.get_selected()]

    def _field_changed(self, *_, first: bool = False) -> None:
        spec = self._spec()
        self.help_lbl.set_text(spec.help_text)
        self._current_ops = list(spec.operators)
        op_labels = [OPERATOR_LABELS.get(o, o) for o in self._current_ops]
        self.op_dd.set_model(Gtk.StringList.new(op_labels))
        if first and self._initial_op in self._current_ops:
            self.op_dd.set_selected(self._current_ops.index(self._initial_op))
        else:
            self.op_dd.set_selected(0)

        # Rebuild extra controls
        while (ch := self.extra_box.get_first_child()) is not None:
            self.extra_box.remove(ch)
        if spec.field == "named_header":
            self.extra_box.append(Gtk.Label(label="Header name:", xalign=0))
            self.extra_box.append(self.header_entry)
        elif spec.field in ("sent_to", "recipient_contains", "recipient_domain"):
            self.extra_box.append(Gtk.Label(label="Recipient field:", xalign=0))
            self.extra_box.append(self.where_dd)
        elif spec.value_kind == "size":
            self.extra_box.append(Gtk.Label(label="Size unit:", xalign=0))
            self.extra_box.append(self.unit_dd)

        # Populate fixed choices if applicable
        if spec.field == "account":
            self._current_choices = [(a.id, f"{a.name} <{a.email}>") for a in self.main_win.cfg.accounts]
        else:
            self._current_choices = list(spec.choices)

        if self._current_choices:
            self.choice_dd.set_model(Gtk.StringList.new([lbl for _, lbl in self._current_choices]))
            sel_i = next((i for i, (k, _) in enumerate(self._current_choices)
                          if self._values and k == self._values[0]), 0)
            self.choice_dd.set_selected(sel_i)

        self.chk_subdom.set_visible(spec.value_kind == "domain")
        self.chk_case.set_visible(spec.value_kind == "text")
        self.chk_group_members.set_visible(spec.value_kind == "address")
        self.pick_helper_btn.set_visible(spec.value_kind in ("address", "text") and spec.field in ("from_people", "sent_to", "sender_exact", "mailbox"))
        self._op_changed()

    def _op_changed(self, *_) -> None:
        spec = self._spec()
        op = self._current_ops[self.op_dd.get_selected()] if self._current_ops else "is"
        unary = op in UNARY_OPS or spec.value_kind == "boolean"
        has_choices = bool(self._current_choices) and not unary
        self.choice_box.set_visible(has_choices)
        self.values_box.set_visible(not unary and not has_choices)

    def _render_values(self) -> None:
        self.val_list.remove_all()
        for v in self._values:
            row = Gtk.ListBoxRow()
            row.val = v
            row.set_child(Gtk.Label(label=v, xalign=0, margin_start=6))
            set_label(row, v)
            self.val_list.append(row)

    def _add_val(self, *_) -> None:
        txt = self.val_entry.get_text().strip()
        if not txt:
            announce(self, "Type a non-empty value first.", True)
            return
        self._values.append(txt)
        self.val_entry.set_text("")
        self._render_values()
        announce(self, f"Added '{txt}'. {len(self._values)} value(s) listed.")

    def _update_val(self, *_) -> None:
        row = self.val_list.get_selected_row()
        txt = self.val_entry.get_text().strip()
        if row is None or not txt:
            return
        self._values[row.get_index()] = txt
        self._render_values()
        announce(self, f"Updated value to '{txt}'.")

    def _remove_val(self, *_) -> None:
        row = self.val_list.get_selected_row()
        if row is None:
            return
        idx = row.get_index()
        removed = self._values.pop(idx)
        self._render_values()
        announce(self, f"Removed '{removed}'.")

    def _pick_helper(self, *_) -> None:
        spec = self._spec()
        if spec.field == "mailbox":
            RuleFolderPickerWindow(
                self, self.main_win, self.account, "Choose Source Folder",
                lambda f: (self._values.append(f.path), self._render_values()),
            ).present()
        else:
            ContactOrGroupPickerWindow(
                self, self.main_win,
                lambda tok: (self._values.append(tok), self._render_values()),
            ).present()

    def _save(self, *_) -> None:
        spec = self._spec()
        op = self._current_ops[self.op_dd.get_selected()]
        # Convenience: if user typed a value in the entry box without pressing Add Value, include it
        typed = self.val_entry.get_text().strip()
        vals = list(self._values)
        if op in UNARY_OPS:
            vals = []
        elif spec.value_kind == "boolean":
            vals = ["true"]
        elif self._current_choices:
            vals = [self._current_choices[self.choice_dd.get_selected()][0]]
        elif typed and typed not in vals:
            vals.append(typed)

        extra: dict[str, Any] = {}
        if spec.field == "named_header":
            extra["header"] = self.header_entry.get_text().strip()
        elif spec.field in ("sent_to", "recipient_contains", "recipient_domain"):
            extra["where"] = self.where_choices[self.where_dd.get_selected()][0]
        elif spec.value_kind == "size":
            extra["unit"] = self.unit_choices[self.unit_dd.get_selected()][0]

        cond = Condition(
            field=spec.field,
            operator=op,
            values=vals,
            case_sensitive=self.chk_case.get_active() if spec.value_kind == "text" else False,
            include_subdomains=self.chk_subdom.get_active() if spec.value_kind == "domain" else False,
            expand_group_members=self.chk_group_members.get_active(),
            extra=extra,
        )
        errs = validate_group(RuleGroup("all", [cond]), self.direction, "cond")
        if errs:
            msg = errs[0].message
            self.error_lbl.set_text(msg)
            self.error_lbl.set_visible(True)
            announce(self, msg, True)
            if spec.field == "named_header" and not extra.get("header"):
                self.header_entry.grab_focus()
            elif self.values_box.get_visible():
                self.val_entry.grab_focus()
            return
        self.close()
        self.on_save(cond)


class GroupEditorBox(Gtk.Box):
    """Keyboard-accessible Simple + Advanced (nested AND / OR / NOT) boolean group editor."""

    def __init__(self, parent_win: Gtk.Window, main_win, account_getter: Callable[[], Account],
                 direction_getter: Callable[[], str], group: RuleGroup,
                 section_label: str, on_changed: Callable[[], None]):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.parent_win = parent_win
        self.main_win = main_win
        self.account_getter = account_getter
        self.direction_getter = direction_getter
        self.group = group
        self.section_label = section_label
        self.on_changed = on_changed
        self.advanced_mode = not group.is_simple()

        top = Gtk.Box(spacing=8)
        self.mode_btn = Gtk.Button(
            label="Switch to _Simple Mode" if self.advanced_mode else "Switch to _Advanced Boolean Mode (AND/OR/NOT)",
            use_underline=True,
        )
        self.mode_btn.connect("clicked", self._toggle_mode)
        top.append(self.mode_btn)

        self.root_op_choices = [("all", "Match ALL in root group (AND)"),
                                ("any", "Match ANY in root group (OR)"),
                                ("not", "Match NONE in root group (NOT)")]
        self.root_op_dd = dropdown([lbl for _, lbl in self.root_op_choices])
        set_label(self.root_op_dd, f"{section_label} root boolean operator")
        self.root_op_dd.set_selected(next((i for i, (k, _) in enumerate(self.root_op_choices) if k == group.op), 0))
        self.root_op_dd.connect("notify::selected", self._root_op_changed)
        self.root_op_dd.set_visible(self.advanced_mode)
        top.append(self.root_op_dd)
        self.append(top)

        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        set_label(self.listbox, f"{section_label} list")
        self.listbox.connect("row-activated", lambda *_: self._edit_selected())
        self.append(Gtk.ScrolledWindow(child=self.listbox, vexpand=True, min_content_height=150))

        btns = Gtk.Box(spacing=6)
        add_c = Gtk.Button(label="_Add Criterion…", use_underline=True)
        add_c.connect("clicked", self._add_condition)
        edit_c = Gtk.Button(label="_Edit Selected…", use_underline=True)
        edit_c.connect("clicked", lambda *_: self._edit_selected())
        rem_c = Gtk.Button(label="_Remove Selected", use_underline=True)
        rem_c.connect("clicked", self._remove_selected)
        self.add_grp_btn = Gtk.Button(label="Add _Nested Group", use_underline=True)
        self.add_grp_btn.connect("clicked", self._add_nested_group)
        self.cycle_grp_btn = Gtk.Button(label="Cycle _Group AND/OR/NOT", use_underline=True)
        self.cycle_grp_btn.connect("clicked", self._cycle_selected_group_op)
        for b in (add_c, edit_c, rem_c, self.add_grp_btn, self.cycle_grp_btn):
            btns.append(b)
        self.append(btns)

        # Linear plain-text alternative to nested group layouts for screen reader & Braille review
        self.linear_view = Gtk.TextView(editable=False, cursor_visible=True, wrap_mode=Gtk.WrapMode.WORD)
        set_label(self.linear_view, f"Linear text formula for {section_label}")
        self.append(Gtk.ScrolledWindow(child=self.linear_view, min_content_height=65))

        self._refresh()

    def set_group(self, grp: RuleGroup) -> None:
        self.group = grp
        if not grp.is_simple():
            self.advanced_mode = True
        self._refresh()

    def _toggle_mode(self, *_) -> None:
        if self.advanced_mode:
            if not self.group.is_simple():
                announce(
                    self.parent_win,
                    "Cannot switch to Simple Mode because this rule uses OR, NOT, or nested groups. "
                    "Switching would discard boolean logic.",
                    True,
                )
                return
            self.advanced_mode = False
        else:
            self.advanced_mode = True
        self._refresh()
        announce(self.parent_win, "Advanced boolean mode active." if self.advanced_mode else "Simple checklist mode active.")

    def _root_op_changed(self, *_) -> None:
        self.group.op = self.root_op_choices[self.root_op_dd.get_selected()][0]
        self._refresh()
        self.on_changed()

    def _refresh(self) -> None:
        self.mode_btn.set_label(
            "Switch to _Simple Mode" if self.advanced_mode else "Switch to _Advanced Boolean Mode (AND/OR/NOT)"
        )
        self.root_op_dd.set_visible(self.advanced_mode)
        self.add_grp_btn.set_visible(self.advanced_mode)
        self.cycle_grp_btn.set_visible(self.advanced_mode)

        fmap = _folder_display_map(_folders_for_account(self.main_win, self.account_getter().id))
        amap = {a.id: a.name for a in self.main_win.cfg.accounts}
        self.listbox.remove_all()
        self._flat_nodes: list[tuple[RuleGroup, int, Condition | RuleGroup, int]] = []

        def _walk(parent_grp: RuleGroup, depth: int):
            for idx, item in enumerate(parent_grp.items):
                self._flat_nodes.append((parent_grp, idx, item, depth))
                row = Gtk.ListBoxRow()
                pad = "    " * depth
                if isinstance(item, RuleGroup):
                    op_word = {"all": "Group: Match ALL (AND)", "any": "Group: Match ANY (OR)",
                               "not": "Group: Match NONE (NOT)"}.get(item.op, item.op)
                    txt = f"{pad}[{op_word}] ({len(item.items)} item(s))"
                    spoken = f"Depth {depth + 1}, {op_word}, {len(item.items)} items"
                else:
                    desc = describe_condition(item, fmap, amap)
                    txt = f"{pad}{desc}"
                    spoken = (f"Depth {depth + 1}, {desc}" if self.advanced_mode else desc)
                row.set_child(Gtk.Label(label=txt, xalign=0, margin_start=6, margin_top=2, margin_bottom=2))
                set_label(row, spoken)
                self.listbox.append(row)
                if isinstance(item, RuleGroup):
                    _walk(item, depth + 1)

        _walk(self.group, 0)
        if self.listbox.get_row_at_index(0):
            self.listbox.select_row(self.listbox.get_row_at_index(0))

        linear_txt = describe_group(self.group, 0, fmap, amap) or "(No criteria configured)"
        self.linear_view.get_buffer().set_text(linear_txt)

    def _target_group_for_add(self) -> RuleGroup:
        row = self.listbox.get_selected_row()
        if row is not None and 0 <= row.get_index() < len(self._flat_nodes):
            parent_g, _idx, item, _depth = self._flat_nodes[row.get_index()]
            if isinstance(item, RuleGroup):
                return item
            return parent_g
        return self.group

    def _add_condition(self, *_) -> None:
        target_grp = self._target_group_for_add()

        def _added(cond: Condition):
            target_grp.items.append(cond)
            self._refresh()
            self.on_changed()

        ConditionEditorWindow(
            self.parent_win, self.main_win, self.account_getter(), self.direction_getter(),
            None, _added, title=f"Add {self.section_label} Criterion",
        ).present()

    def _edit_selected(self) -> None:
        row = self.listbox.get_selected_row()
        if row is None or not (0 <= row.get_index() < len(self._flat_nodes)):
            return
        parent_g, idx, item, _depth = self._flat_nodes[row.get_index()]
        if isinstance(item, RuleGroup):
            self._cycle_selected_group_op()
            return

        def _saved(updated: Condition):
            parent_g.items[idx] = updated
            self._refresh()
            self.on_changed()

        ConditionEditorWindow(
            self.parent_win, self.main_win, self.account_getter(), self.direction_getter(),
            item, _saved, title=f"Edit {self.section_label} Criterion",
        ).present()

    def _remove_selected(self, *_) -> None:
        row = self.listbox.get_selected_row()
        if row is None or not (0 <= row.get_index() < len(self._flat_nodes)):
            return
        sel_i = row.get_index()
        parent_g, idx, _item, _depth = self._flat_nodes[sel_i]
        parent_g.items.pop(idx)
        self._refresh()
        nxt = self.listbox.get_row_at_index(min(sel_i, max(0, len(self._flat_nodes) - 1)))
        if nxt:
            self.listbox.select_row(nxt)
            nxt.grab_focus()
        self.on_changed()

    def _add_nested_group(self, *_) -> None:
        target_grp = self._target_group_for_add()
        target_grp.items.append(RuleGroup("any", []))
        self._refresh()
        self.on_changed()
        announce(self.parent_win, "Added nested Match ANY (OR) group.")

    def _cycle_selected_group_op(self, *_) -> None:
        row = self.listbox.get_selected_row()
        if row is None or not (0 <= row.get_index() < len(self._flat_nodes)):
            return
        _parent_g, _idx, item, _depth = self._flat_nodes[row.get_index()]
        target = item if isinstance(item, RuleGroup) else self.group
        order = ["all", "any", "not"]
        target.op = order[(order.index(target.op) + 1) % len(order)]
        self._refresh()
        self.on_changed()
        announce(self.parent_win, f"Group operator changed to {target.op.upper()}.")


class ActionEditorWindow(Gtk.Window):
    """Accessible editor for a single RuleAction with named parameter controls."""

    def __init__(self, parent: Gtk.Window, main_win, account: Account, direction: str,
                 existing: RuleAction | None, on_save: Callable[[RuleAction], None]):
        super().__init__(title="Edit Rule Action", default_width=620, default_height=520)
        standalone_window(self, parent)
        self.main_win = main_win
        self.account = account
        self.direction = direction
        self.on_save = on_save

        self.specs = [s for s in ACTION_SPECS.values() if direction in s.directions and s.kind != "stop_processing"]
        init_act = existing.clone() if (existing and existing.kind in {s.kind for s in self.specs}) \
            else RuleAction(self.specs[0].kind, {})

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(Gtk.ScrolledWindow(child=box, vexpand=True))

        lbl_k = Gtk.Label(label="_Action", use_underline=True, xalign=0)
        self.kind_dd = dropdown([f"{s.label} ({s.category})" for s in self.specs])
        lbl_k.set_mnemonic_widget(self.kind_dd)
        set_label(self.kind_dd, "Action type")
        k_idx = next((i for i, s in enumerate(self.specs) if s.kind == init_act.kind), 0)
        self.kind_dd.set_selected(k_idx)
        box.append(lbl_k)
        box.append(self.kind_dd)

        self.help_lbl = Gtk.Label(wrap=True, xalign=0)
        self.help_lbl.add_css_class("dim")
        box.append(self.help_lbl)

        self.params_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.append(self.params_box)

        # Reusable parameter widgets
        self._folders_selected: list[str] = list(
            init_act.params.get("folders") or ([init_act.params["folder"]] if init_act.params.get("folder") else [])
        )
        self.folder_entry = Gtk.Entry(editable=False, hexpand=True, text=", ".join(self._folders_selected))
        set_label(self.folder_entry, "Chosen destination folder(s)")

        self.recips_entry = Gtk.Entry(
            hexpand=True,
            text=", ".join(init_act.params.get("recipients") or []),
            placeholder_text="Comma-separated email addresses",
        )
        set_label(self.recips_entry, "Destination email addresses")

        self.cats_entry = Gtk.Entry(
            hexpand=True,
            text=", ".join(init_act.params.get("categories") or init_act.params.get("labels") or []),
            placeholder_text="Comma-separated categories or labels (e.g. Finance, Receipts)",
        )
        set_label(self.cats_entry, "Categories or labels")

        self.imp_choices = ["high", "normal", "low"]
        self.imp_dd = dropdown(["High", "Normal", "Low"])
        set_label(self.imp_dd, "Importance level")
        if init_act.params.get("importance") in self.imp_choices:
            self.imp_dd.set_selected(self.imp_choices.index(init_act.params["importance"]))

        self.sens_choices = ["normal", "personal", "private", "company-confidential"]
        self.sens_dd = dropdown(["Normal", "Personal", "Private", "Confidential"])
        set_label(self.sens_dd, "Sensitivity level")
        if init_act.params.get("sensitivity") in self.sens_choices:
            self.sens_dd.set_selected(self.sens_choices.index(init_act.params["sensitivity"]))

        self.flag_action_entry = Gtk.Entry(text=str(init_act.params.get("action_text") or "Follow up"))
        set_label(self.flag_action_entry, "Follow-up action label")
        self.due_presets = [("today", "Today"), ("tomorrow", "Tomorrow"), ("this_week", "This week"),
                            ("next_week", "Next week"), ("no_date", "No due date"), ("custom", "Custom date/time")]
        self.due_dd = dropdown([lbl for _, lbl in self.due_presets])
        set_label(self.due_dd, "Follow-up due time")
        dp_idx = next((i for i, (k, _) in enumerate(self.due_presets) if k == init_act.params.get("due_preset", "tomorrow")), 1)
        self.due_dd.set_selected(dp_idx)
        self.due_custom_entry = Gtk.Entry(text=str(init_act.params.get("due_date") or ""),
                                          placeholder_text="Custom due date: YYYY-MM-DD or YYYY-MM-DD HH:MM")
        set_label(self.due_custom_entry, "Custom due date and time")
        self.reminder_entry = Gtk.Entry(text=str(init_act.params.get("reminder_date") or ""),
                                        placeholder_text="Optional reminder: YYYY-MM-DD HH:MM")
        set_label(self.reminder_entry, "Optional reminder date and time")
        self.chk_task = Gtk.CheckButton(label="Also create a local follow-up _task item",
                                        use_underline=True, active=bool(init_act.params.get("create_task", False)))

        self.sound_picker = SoundPickerBox(self, str(init_act.params.get("sound_path") or ""))
        self.alert_entry = Gtk.Entry(text=str(init_act.params.get("text") or ""),
                                     placeholder_text="Alert or notification message")
        set_label(self.alert_entry, "Alert or notification text")

        self._selected_template_id = str(init_act.params.get("template_id") or "")
        self.template_entry = Gtk.Entry(editable=False, hexpand=True)
        set_label(self.template_entry, "Chosen reply template")
        self._update_template_label()

        self.delay_spin = Gtk.SpinButton.new_with_range(1, 120, 1)
        self.delay_spin.set_value(float(init_act.params.get("minutes") or 2))
        set_label(self.delay_spin, "Defer delivery minutes (1 to 120)")

        self.error_lbl = Gtk.Label(wrap=True, xalign=0, visible=False)
        box.append(self.error_lbl)

        btns = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        cancel = Gtk.Button(label="_Cancel", use_underline=True)
        cancel.connect("clicked", lambda *_: self.close())
        ok = Gtk.Button(label="_OK", use_underline=True)
        ok.add_css_class("suggested-action")
        ok.connect("clicked", self._save)
        btns.append(cancel)
        btns.append(ok)
        box.append(btns)

        self.kind_dd.connect("notify::selected", self._kind_changed)
        _bind_escape(self)
        self.connect("close-request", lambda *_: (sounds.stop_preview(), False)[1])
        self._kind_changed()
        self.kind_dd.grab_focus()

    def _spec(self):
        return self.specs[self.kind_dd.get_selected()]

    def _update_template_label(self) -> None:
        t = next((x for x in self.main_win.app.rules_cfg.templates if x.id == self._selected_template_id), None)
        self.template_entry.set_text(t.name if t else (self._selected_template_id or "(none chosen)"))

    def _kind_changed(self, *_) -> None:
        spec = self._spec()
        self.help_lbl.set_text(spec.help_text)
        while (ch := self.params_box.get_first_child()) is not None:
            self.params_box.remove(ch)

        k = spec.kind
        if k in ("move_to_folder", "copy_to_folder", "copy_sent_to_folder"):
            multi = (k == "copy_to_folder")
            row = Gtk.Box(spacing=6)
            row.append(self.folder_entry)
            choose_b = Gtk.Button(label="_Choose Folder…" if not multi else "_Add Folder…", use_underline=True)
            set_label(choose_b, f"Choose destination folder for {spec.label}")

            def _picked(f: Folder):
                if multi:
                    if f.path not in self._folders_selected:
                        self._folders_selected.append(f.path)
                else:
                    self._folders_selected = [f.path]
                self.folder_entry.set_text(", ".join(self._folders_selected))

            choose_b.connect("clicked", lambda *_: RuleFolderPickerWindow(
                self, self.main_win, self.account, f"Choose Folder for {spec.label}", _picked
            ).present())
            row.append(choose_b)
            if multi:
                clr = Gtk.Button(label="C_lear Folders", use_underline=True)
                clr.connect("clicked", lambda *_: (self._folders_selected.clear(), self.folder_entry.set_text("")))
                row.append(clr)
            self.params_box.append(Gtk.Label(label="Destination folder(s):", xalign=0))
            self.params_box.append(row)

        elif k in ("forward_to", "forward_as_attachment", "redirect_to", "add_cc", "add_bcc"):
            if k == "forward_to":
                note = "Sender shown: your account. Replies will go to your account."
            elif k == "forward_as_attachment":
                note = "Original message attached as .eml. Sender shown: your account; replies go to you."
            elif k == "redirect_to":
                note = "Uses Resent-From/Resent-To headers without forging From. Replies go to original sender where respected."
            elif k == "add_bcc":
                note = "Automatic Bcc: added to SMTP envelope only (never exposed in To/Cc headers), disclosed before sending."
            else:
                note = "Added to visible Cc header and disclosed before sending."
            self.params_box.append(Gtk.Label(label=note, wrap=True, xalign=0))
            row = Gtk.Box(spacing=6)
            row.append(self.recips_entry)
            pick_c = Gtk.Button(label="_Pick Contact…", use_underline=True)
            pick_c.connect("clicked", lambda *_: ContactOrGroupPickerWindow(
                self, self.main_win,
                lambda tok: self.recips_entry.set_text(
                    ", ".join([x for x in [self.recips_entry.get_text().strip(), tok] if x])
                ),
            ).present())
            row.append(pick_c)
            self.params_box.append(Gtk.Label(label="Recipients:", xalign=0))
            self.params_box.append(row)

        elif k in ("assign_categories", "remove_categories", "add_labels", "remove_labels"):
            self.params_box.append(Gtk.Label(label="Categories / labels (comma-separated):", xalign=0))
            self.params_box.append(self.cats_entry)

        elif k == "set_importance":
            self.params_box.append(Gtk.Label(label="Importance:", xalign=0))
            self.params_box.append(self.imp_dd)

        elif k == "set_sensitivity":
            self.params_box.append(Gtk.Label(label="Sensitivity:", xalign=0))
            self.params_box.append(self.sens_dd)

        elif k == "flag_for_followup":
            for lbl_t, w in (("Follow-up action:", self.flag_action_entry),
                             ("Due time:", self.due_dd),
                             ("Custom due date (when Custom chosen):", self.due_custom_entry),
                             ("Optional reminder:", self.reminder_entry)):
                self.params_box.append(Gtk.Label(label=lbl_t, xalign=0))
                self.params_box.append(w)
            self.params_box.append(self.chk_task)

        elif k == "play_sound":
            self.params_box.append(Gtk.Label(label="Sound file:", xalign=0))
            self.params_box.append(self.sound_picker)

        elif k in ("desktop_notification", "custom_alert"):
            self.params_box.append(Gtk.Label(label="Alert message:", xalign=0))
            self.params_box.append(self.alert_entry)

        elif k == "reply_with_template":
            row = Gtk.Box(spacing=6)
            row.append(self.template_entry)
            choose_t = Gtk.Button(label="_Choose / Edit Templates…", use_underline=True)
            set_label(choose_t, "Choose or edit reply template")
            choose_t.connect("clicked", lambda *_: TemplatesWindow(
                self, self.main_win,
                lambda tmpl: (setattr(self, "_selected_template_id", tmpl.id), self._update_template_label()),
            ).present())
            row.append(choose_t)
            self.params_box.append(Gtk.Label(
                label="Local automatic reply template (RFC 3834 loop, bulk, bounce, and 24-hour sender cooldown protections apply):",
                wrap=True, xalign=0,
            ))
            self.params_box.append(row)

        elif k == "delay_delivery":
            self.params_box.append(Gtk.Label(label="Defer delivery by minutes (1 to 120):", xalign=0))
            self.params_box.append(self.delay_spin)

    def _save(self, *_) -> None:
        spec = self._spec()
        k = spec.kind
        params: dict[str, Any] = {}
        if k in ("move_to_folder", "copy_sent_to_folder"):
            params["folder"] = self._folders_selected[0] if self._folders_selected else ""
        elif k == "copy_to_folder":
            params["folders"] = list(self._folders_selected)
        elif k in ("forward_to", "forward_as_attachment", "redirect_to", "add_cc", "add_bcc"):
            recips = [a for _, a in getaddresses([self.recips_entry.get_text()]) if a]
            if not recips and self.recips_entry.get_text().strip():
                recips = [x.strip() for x in self.recips_entry.get_text().split(",") if x.strip()]
            params["recipients"] = recips
        elif k in ("assign_categories", "remove_categories"):
            params["categories"] = [x.strip() for x in self.cats_entry.get_text().split(",") if x.strip()]
        elif k in ("add_labels", "remove_labels"):
            params["labels"] = [x.strip() for x in self.cats_entry.get_text().split(",") if x.strip()]
        elif k == "set_importance":
            params["importance"] = self.imp_choices[self.imp_dd.get_selected()]
        elif k == "set_sensitivity":
            params["sensitivity"] = self.sens_choices[self.sens_dd.get_selected()]
        elif k == "flag_for_followup":
            params = {
                "action_text": self.flag_action_entry.get_text().strip() or "Follow up",
                "due_preset": self.due_presets[self.due_dd.get_selected()][0],
                "due_date": self.due_custom_entry.get_text().strip(),
                "reminder_date": self.reminder_entry.get_text().strip(),
                "create_task": self.chk_task.get_active(),
            }
        elif k == "play_sound":
            snd = self.sound_picker.get_sound_path()
            if snd:
                err = sounds.validate_sound_file(snd)
                if err:
                    self.error_lbl.set_text(err)
                    self.error_lbl.set_visible(True)
                    announce(self, err, True)
                    return
            params["sound_path"] = snd
        elif k in ("desktop_notification", "custom_alert"):
            params["text"] = self.alert_entry.get_text().strip() or "Rule alert"
        elif k == "reply_with_template":
            params["template_id"] = self._selected_template_id
        elif k == "delay_delivery":
            params["minutes"] = int(self.delay_spin.get_value_as_int())

        act = RuleAction(k, params)
        test_rule = Rule(name="Test", account_id=self.account.id, direction=self.direction, actions=[act])
        errs = [e for e in validate_rule(test_rule) if e.field_key.startswith("action")]
        if errs:
            self.error_lbl.set_text(errs[0].message)
            self.error_lbl.set_visible(True)
            announce(self, errs[0].message, True)
            return
        self.close()
        self.on_save(act)


# =============================================================================================
# Way 2 & 3: Full 5-Step Rules Wizard (with Templates, Live Summary, and Test Draft)
# =============================================================================================

class UnavailableCapabilitiesWindow(Gtk.Window):
    def __init__(self, parent: Gtk.Window):
        super().__init__(title="Unavailable Rule Capabilities & Account Limits",
                         default_width=600, default_height=420)
        standalone_window(self, parent)
        view = Gtk.TextView(editable=False, cursor_visible=True, wrap_mode=Gtk.WrapMode.WORD,
                            left_margin=12, right_margin=12, top_margin=12, bottom_margin=12)
        set_label(view, "Unavailable capabilities and reasons")
        lines = ["Capabilities unavailable or restricted in Postroom:\n"]
        for cap_name, reason in UNAVAILABLE_CAPABILITIES:
            lines.append(f"• {cap_name}\n  Reason: {reason}\n")
        view.get_buffer().set_text("\n".join(lines))
        self.set_child(Gtk.ScrolledWindow(child=view))
        _bind_escape(self)
        view.grab_focus()


class RuleWizardWindow(Gtk.Window):
    """5-step Classic Outlook-style Rules Wizard with Back, Next, Finish, Cancel, and section jump."""

    STEP_TITLES = (
        "Step 1 of 5: Choose Account, Direction, and Template",
        "Step 2 of 5: Choose Conditions",
        "Step 3 of 5: Choose Actions",
        "Step 4 of 5: Choose Exceptions",
        "Step 5 of 5: Name, Review, Execution Location, and Finish",
    )

    def __init__(
        self,
        parent: Gtk.Window,
        main_win,
        *,
        initial_account: Account,
        existing_rule: Rule | None = None,
        is_new: bool = True,
        start_step: int = 0,
        initial_run_now: bool = False,
        on_saved: Callable[[Rule], None] | None = None,
        test_message: Message | None = None,
    ):
        super().__init__(title="Rules Wizard" if is_new else f"Edit Rule — {existing_rule.name if existing_rule else ''}",
                         default_width=780, default_height=700)
        standalone_window(self, parent)
        self.main_win = main_win
        self.accounts = list(main_win.cfg.accounts)
        self.is_new = is_new
        self.on_saved = on_saved
        self.test_message = test_message or (main_win._selected_item().message if main_win._selected_item() else None)

        # Work on an isolated clone so Cancel leaves any saved rule 100% untouched!
        if existing_rule is not None:
            self.rule = existing_rule.clone()
        else:
            self.rule = Rule(account_id=initial_account.id, direction=DIRECTION_INCOMING)
        if not self.rule.account_id:
            self.rule.account_id = initial_account.id

        self.step_index = start_step
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                        margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(outer)

        self.step_heading = Gtk.Label(xalign=0, wrap=True)
        self.step_heading.add_css_class("pane-heading")
        outer.append(self.step_heading)

        # Direct jump bar for experienced users
        jump_bar = Gtk.Box(spacing=4)
        for idx, short_lbl in enumerate(("1. _Template", "2. _Conditions", "3. _Actions",
                                         "4. _Exceptions", "5. _Finish")):
            jb = Gtk.Button(label=short_lbl, use_underline=True)
            jb.connect("clicked", lambda _b, i=idx: self._go_step(i))
            jump_bar.append(jb)
        outer.append(jump_bar)

        self.stack = Gtk.Stack(vexpand=True)
        outer.append(self.stack)

        self._build_step1()
        self._build_step2()
        self._build_step3()
        self._build_step4()
        self._build_step5(initial_run_now)

        # Persistent plain-text Rule Description available across all steps
        desc_lbl = Gtk.Label(label="Rule _description (generated from your choices):", use_underline=True, xalign=0)
        self.desc_view = Gtk.TextView(editable=False, cursor_visible=True, wrap_mode=Gtk.WrapMode.WORD,
                                      left_margin=6, right_margin=6, top_margin=4, bottom_margin=4)
        desc_lbl.set_mnemonic_widget(self.desc_view)
        set_label(self.desc_view, "Rule description summary")
        outer.append(desc_lbl)
        outer.append(Gtk.ScrolledWindow(child=self.desc_view, min_content_height=105))

        self.error_lbl = Gtk.Label(wrap=True, xalign=0, selectable=True, visible=False)
        outer.append(self.error_lbl)

        nav = Gtk.Box(spacing=8)
        test_btn = Gtk.Button(label="Te_st on Selected Message…", use_underline=True)
        test_btn.connect("clicked", self._test_draft)
        nav.append(test_btn)

        spacer = Gtk.Box(hexpand=True)
        nav.append(spacer)
        self.back_btn = Gtk.Button(label="_Back", use_underline=True)
        self.back_btn.connect("clicked", lambda *_: self._go_step(self.step_index - 1))
        self.next_btn = Gtk.Button(label="_Next", use_underline=True)
        self.next_btn.connect("clicked", lambda *_: self._go_step(self.step_index + 1))
        self.finish_btn = Gtk.Button(label="_Finish", use_underline=True)
        self.finish_btn.add_css_class("suggested-action")
        self.finish_btn.connect("clicked", lambda *_: self._finish())
        cancel_btn = Gtk.Button(label="_Cancel", use_underline=True)
        cancel_btn.connect("clicked", lambda *_: self.close())
        for b in (self.back_btn, self.next_btn, self.finish_btn, cancel_btn):
            nav.append(b)
        outer.append(nav)

        _bind_escape(self)
        self._update_summary()
        self._go_step(start_step, initial=True)

    def _current_account(self) -> Account:
        return next((a for a in self.accounts if a.id == self.rule.account_id), self.accounts[0])

    # --- Step 1: Account, Direction, Template ---
    def _build_step1(self) -> None:
        p = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        grid = Gtk.Grid(column_spacing=10, row_spacing=6)

        self.acct_dd = dropdown([f"{a.name} <{a.email}>" for a in self.accounts])
        a_idx = next((i for i, a in enumerate(self.accounts) if a.id == self.rule.account_id), 0)
        self.acct_dd.set_selected(a_idx)
        self.acct_dd.connect("notify::selected", self._step1_changed)

        self.dir_choices = [(DIRECTION_INCOMING, "Incoming messages (when mail arrives)"),
                            (DIRECTION_OUTGOING, "Outgoing messages (when I click Send)")]
        self.dir_dd = dropdown([lbl for _, lbl in self.dir_choices])
        self.dir_dd.set_selected(0 if self.rule.direction == DIRECTION_INCOMING else 1)
        self.dir_dd.connect("notify::selected", self._direction_changed)

        for i, (lt, w) in enumerate((
            ("_Account", self.acct_dd),
            ("Rule _direction", self.dir_dd),
        )):
            l = Gtk.Label(label=lt, use_underline=True, mnemonic_widget=w, xalign=0)
            set_label(w, lt.replace("_", ""))
            grid.attach(l, 0, i, 1, 1)
            grid.attach(w, 1, i, 1, 1)
        p.append(grid)

        t_head = Gtk.Box(spacing=8)
        lbl_t = Gtk.Label(label="Start from a _template or blank rule (press Enter to load template):",
                          use_underline=True, xalign=0, hexpand=True)
        unavail_btn = Gtk.Button(label="_Unavailable Capabilities Help…", use_underline=True)
        unavail_btn.connect("clicked", lambda *_: UnavailableCapabilitiesWindow(self).present())
        t_head.append(lbl_t)
        t_head.append(unavail_btn)
        p.append(t_head)

        self.tmpl_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        lbl_t.set_mnemonic_widget(self.tmpl_list)
        set_label(self.tmpl_list, "Rule templates grouped by category")
        for t in RULE_TEMPLATES:
            row = Gtk.ListBoxRow()
            row.tmpl_spec = t
            prefix = f"[{t.group}] {t.name}"
            if not t.available:
                prefix += f" — {t.unavailable_reason}"
            lbl = Gtk.Label(label=prefix, xalign=0, wrap=True, margin_start=6, margin_top=3, margin_bottom=3)
            if not t.available:
                lbl.add_css_class("dim")
            row.set_child(lbl)
            set_label(row, f"{prefix}. {t.description}")
            self.tmpl_list.append(row)
        self.tmpl_list.connect("row-activated", self._apply_template_row)
        p.append(Gtk.ScrolledWindow(child=self.tmpl_list, vexpand=True))

        apply_t_btn = Gtk.Button(label="Use Selected Te_mplate as Starting Point", use_underline=True)
        apply_t_btn.connect("clicked", lambda *_: self._apply_template_row(self.tmpl_list, self.tmpl_list.get_selected_row()))
        p.append(apply_t_btn)
        self.stack.add_named(p, "step0")

    def _step1_changed(self, *_) -> None:
        self.rule.account_id = self.accounts[self.acct_dd.get_selected()].id
        self._refresh_step5_provider_info()
        self._update_summary()

    def _direction_changed(self, *_) -> None:
        new_dir = self.dir_choices[self.dir_dd.get_selected()][0]
        if new_dir != self.rule.direction:
            self.rule.direction = new_dir
            # Filter out incompatible actions/conditions if direction flipped
            self.rule.actions = [a for a in self.rule.actions
                                 if ACTION_SPECS.get(a.kind) and new_dir in ACTION_SPECS[a.kind].directions]
            self._refresh_actions_list()
            self._refresh_step5_provider_info()
            self._update_summary()

    def _apply_template_row(self, _lb, row) -> None:
        if row is None:
            return
        t = row.tmpl_spec
        if not t.available:
            announce(self, f"Template unavailable: {t.unavailable_reason}", True)
            return
        built = t.build_rule(self.rule.account_id)
        self.rule.direction = built.direction
        self.dir_dd.set_selected(0 if built.direction == DIRECTION_INCOMING else 1)
        self.rule.template_id = built.template_id
        self.rule.conditions = built.conditions
        self.rule.exceptions = built.exceptions
        self.rule.actions = built.actions
        if not self.rule.name or self.is_new:
            self.rule.name = built.name
            self.name_entry.set_text(self.rule.name)
        self.cond_editor.set_group(self.rule.conditions)
        self.exc_editor.set_group(self.rule.exceptions)
        self._refresh_actions_list()
        self._update_summary()
        announce(self, f"Loaded template '{t.name}'. Press Next to configure conditions.")

    # --- Step 2: Conditions ---
    def _build_step2(self) -> None:
        self.cond_editor = GroupEditorBox(
            self, self.main_win, self._current_account, lambda: self.rule.direction,
            self.rule.conditions, "Conditions", self._update_summary,
        )
        self.stack.add_named(self.cond_editor, "step1")

    # --- Step 3: Actions ---
    def _build_step3(self) -> None:
        p = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.act_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        set_label(self.act_list, "Ordered rule actions")
        self.act_list.connect("row-activated", lambda *_: self._edit_action())
        p.append(Gtk.ScrolledWindow(child=self.act_list, vexpand=True, min_content_height=150))

        btns = Gtk.Box(spacing=6)
        for lbl_b, fn in (
            ("_Add Action…", self._add_action),
            ("_Edit Action…", self._edit_action),
            ("Move Action _Up", lambda *_: self._move_action(-1)),
            ("Move Action _Down", lambda *_: self._move_action(1)),
            ("_Remove Action", self._remove_action),
            ("Resolve _Conflicts", self._resolve_action_conflicts),
        ):
            b = Gtk.Button(label=lbl_b, use_underline=True)
            b.connect("clicked", fn)
            btns.append(b)
        p.append(btns)

        self.chk_stop = Gtk.CheckButton(
            label="_Stop processing more rules (runs last for this message; cannot undo server rules that already ran)",
            use_underline=True,
            active=self.rule.has_stop,
        )
        self.chk_stop.connect("toggled", self._stop_toggled)
        p.append(self.chk_stop)
        self._refresh_actions_list()
        self.stack.add_named(p, "step2")

    def _stop_toggled(self, *_) -> None:
        self.rule.stop_processing = self.chk_stop.get_active()
        self._refresh_step5_provider_info()
        self._update_summary()

    def _refresh_actions_list(self) -> None:
        fmap = _folder_display_map(_folders_for_account(self.main_win, self.rule.account_id))
        tmap = {t.id: t.name for t in self.main_win.app.rules_cfg.templates}
        self.act_list.remove_all()
        for idx, act in enumerate(self.rule.actions, 1):
            row = Gtk.ListBoxRow()
            txt = f"{idx}. {describe_action(act, fmap, tmap)}"
            row.set_child(Gtk.Label(label=txt, xalign=0, margin_start=6, margin_top=2, margin_bottom=2))
            set_label(row, txt)
            self.act_list.append(row)
        if self.act_list.get_row_at_index(0):
            self.act_list.select_row(self.act_list.get_row_at_index(0))

    def _add_action(self, *_) -> None:
        def _added(act: RuleAction):
            self.rule.actions.append(act)
            self._refresh_actions_list()
            self._refresh_step5_provider_info()
            self._update_summary()
        ActionEditorWindow(self, self.main_win, self._current_account(), self.rule.direction, None, _added).present()

    def _edit_action(self, *_) -> None:
        row = self.act_list.get_selected_row()
        if row is None:
            return
        idx = row.get_index()
        if idx >= len(self.rule.actions):
            return

        def _saved(act: RuleAction):
            self.rule.actions[idx] = act
            self._refresh_actions_list()
            self._refresh_step5_provider_info()
            self._update_summary()

        ActionEditorWindow(
            self, self.main_win, self._current_account(), self.rule.direction,
            self.rule.actions[idx], _saved,
        ).present()

    def _move_action(self, delta: int) -> None:
        row = self.act_list.get_selected_row()
        if row is None:
            return
        idx = row.get_index()
        nxt = idx + delta
        if not (0 <= nxt < len(self.rule.actions)):
            return
        self.rule.actions[idx], self.rule.actions[nxt] = self.rule.actions[nxt], self.rule.actions[idx]
        self._refresh_actions_list()
        sel_r = self.act_list.get_row_at_index(nxt)
        if sel_r:
            self.act_list.select_row(sel_r)
            sel_r.grab_focus()
        self._update_summary()
        announce(self, f"Action moved to step {nxt + 1} of {len(self.rule.actions)}.")

    def _remove_action(self, *_) -> None:
        row = self.act_list.get_selected_row()
        if row is None:
            return
        idx = row.get_index()
        self.rule.actions.pop(idx)
        self._refresh_actions_list()
        self._refresh_step5_provider_info()
        self._update_summary()

    def _resolve_action_conflicts(self, *_) -> None:
        kept: list[RuleAction] = []
        seen_disp = False
        seen_read = False
        seen_flag = False
        removed = 0
        for a in self.rule.actions:
            sp = ACTION_SPECS.get(a.kind)
            if sp and sp.disposition:
                if seen_disp:
                    removed += 1
                    continue
                seen_disp = True
            if a.kind in ("mark_read", "mark_unread"):
                if seen_read:
                    removed += 1
                    continue
                seen_read = True
            if a.kind in ("flag_for_followup", "clear_flag", "mark_flag_complete"):
                if seen_flag:
                    removed += 1
                    continue
                seen_flag = True
            kept.append(a)
        self.rule.actions = kept
        self._refresh_actions_list()
        self._update_summary()
        announce(self, f"Removed {removed} conflicting action(s)." if removed else "No conflicting actions in this rule.")

    # --- Step 4: Exceptions ---
    def _build_step4(self) -> None:
        self.exc_editor = GroupEditorBox(
            self, self.main_win, self._current_account, lambda: self.rule.direction,
            self.rule.exceptions, "Exceptions", self._update_summary,
        )
        self.stack.add_named(self.exc_editor, "step3")

    # --- Step 5: Name, Priority, Execution Location, Enabled, Multi-Account ---
    def _build_step5(self, initial_run_now: bool) -> None:
        p = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        grid = Gtk.Grid(column_spacing=10, row_spacing=6)

        self.name_entry = Gtk.Entry(text=self.rule.name, hexpand=True)
        self.name_entry.connect("changed", lambda *_: (setattr(self.rule, "name", self.name_entry.get_text().strip()), self._update_summary()))
        suggest_b = Gtk.Button(label="Su_ggest Name", use_underline=True)
        suggest_b.connect("clicked", self._suggest_name)
        name_row = Gtk.Box(spacing=6)
        name_row.append(self.name_entry)
        name_row.append(suggest_b)

        peers = self.main_win.app.rules_cfg.rules_for(self.rule.account_id, self.rule.direction)
        max_p = max(1, len(peers) + (1 if self.is_new else 0))
        self.prio_spin = Gtk.SpinButton.new_with_range(1, max(100, max_p), 1)
        self.prio_spin.set_value(float(self.rule.priority if not self.is_new else max_p))

        self.loc_choices = [(LOCATION_LOCAL, "Local (runs while Postroom is open)"),
                            (LOCATION_SERVER, "Server (runs on mail provider when 100% compatible)")]
        self.loc_dd = dropdown([lbl for _, lbl in self.loc_choices])
        self.loc_dd.set_selected(0 if self.rule.execution_location == LOCATION_LOCAL else 1)
        self.loc_dd.connect("notify::selected", self._loc_changed)

        for i, (lt, w, focus_w) in enumerate((
            ("Rule _name", name_row, self.name_entry),
            ("_Priority position (1 runs first)", self.prio_spin, self.prio_spin),
            ("Execution _location", self.loc_dd, self.loc_dd),
        )):
            l = Gtk.Label(label=lt, use_underline=True, mnemonic_widget=focus_w, xalign=0)
            set_label(focus_w, lt.replace("_", ""))
            grid.attach(l, 0, i, 1, 1)
            grid.attach(w, 1, i, 1, 1)
        p.append(grid)

        self.provider_info_lbl = Gtk.Label(wrap=True, xalign=0, selectable=True)
        p.append(self.provider_info_lbl)

        self.chk_this_pc = Gtk.CheckButton(
            label="On _this computer only (prevents other computers sharing rules.json from running this rule)",
            use_underline=True, active=self.rule.this_computer_only,
        )
        self.chk_this_pc.connect("toggled", lambda *_: (
            setattr(self.rule, "this_computer_only", self.chk_this_pc.get_active()),
            self._refresh_step5_provider_info(),
            self._update_summary(),
        ))
        self.chk_enabled = Gtk.CheckButton(label="Turn _on this rule", use_underline=True, active=self.rule.enabled)
        self.chk_enabled.connect("toggled", lambda *_: (
            setattr(self.rule, "enabled", self.chk_enabled.get_active()),
            self._update_summary(),
        ))
        self.chk_run_after = Gtk.CheckButton(
            label="_Run this rule now on messages already in current folder (opens preview first)",
            use_underline=True, active=initial_run_now,
        )
        p.append(self.chk_this_pc)
        p.append(self.chk_enabled)
        p.append(self.chk_run_after)

        # Optional copy to other accounts
        other_accts = [a for a in self.accounts if a.id != self.rule.account_id]
        self.other_acct_checks: list[tuple[Account, Gtk.CheckButton]] = []
        if other_accts and self.is_new:
            p.append(Gtk.Label(label="Optionally create mapped copies for other accounts (incomplete copies save disabled):",
                               wrap=True, xalign=0))
            for oa in other_accts:
                cb = Gtk.CheckButton(label=f"Also copy to {oa.name} <{oa.email}>")
                self.other_acct_checks.append((oa, cb))
                p.append(cb)

        self.overlap_lbl = Gtk.Label(wrap=True, xalign=0, selectable=True)
        p.append(self.overlap_lbl)

        self.stack.add_named(Gtk.ScrolledWindow(child=p, vexpand=True), "step4")
        self._refresh_step5_provider_info()

    def _suggest_name(self, *_) -> None:
        fmap = _folder_display_map(_folders_for_account(self.main_win, self.rule.account_id))
        nm = suggest_rule_name(self.rule, fmap)
        self.rule.name = nm
        self.name_entry.set_text(nm)
        self._update_summary()

    def _loc_changed(self, *_) -> None:
        self.rule.execution_location = self.loc_choices[self.loc_dd.get_selected()][0]
        self._refresh_step5_provider_info()
        self._update_summary()

    def _refresh_step5_provider_info(self) -> None:
        if not hasattr(self, "provider_info_lbl"):
            return
        acct = self._current_account()
        cap = provider_rules.inspect_account_provider(acct)
        ok, reasons = provider_rules.check_server_fidelity(self.rule, cap)
        if ok:
            self.provider_info_lbl.set_text(f"Server rule status ({cap.provider_label}): Compatible with server execution.")
        else:
            self.provider_info_lbl.set_text(
                f"Server rule limitation ({cap.provider_label}): Requires local processing — "
                + " ".join(reasons)
            )
        overlaps = detect_rule_overlaps(self.rule, self.main_win.app.rules_cfg.rules)
        self.overlap_lbl.set_text(("Overlap warnings:\n• " + "\n• ".join(overlaps)) if overlaps else "")

    def _update_summary(self) -> None:
        if not hasattr(self, "desc_view"):
            return
        fmap = _folder_display_map(_folders_for_account(self.main_win, self.rule.account_id))
        amap = {a.id: a.name for a in self.accounts}
        tmap = {t.id: t.name for t in self.main_win.app.rules_cfg.templates}
        self.desc_view.get_buffer().set_text(describe_rule(self.rule, fmap, amap, tmap))

    def _go_step(self, idx: int, initial: bool = False) -> None:
        idx = max(0, min(4, idx))
        if idx == 4 and not self.rule.name.strip():
            self._suggest_name()
        if idx == 4:
            self._refresh_step5_provider_info()
        self.step_index = idx
        self.stack.set_visible_child_name(f"step{idx}")
        title = self.STEP_TITLES[idx]
        self.step_heading.set_text(title)
        self.back_btn.set_sensitive(idx > 0)
        self.next_btn.set_sensitive(idx < 4)
        self.chk_run_after.set_visible(self.rule.direction == DIRECTION_INCOMING)
        if not initial:
            announce(self, title)

    def _test_draft(self, *_) -> None:
        msg = self.test_message or (self.main_win._selected_item().message if self.main_win._selected_item() else None)
        if msg is None:
            announce(self, "Select a message in the message list first to test this draft rule.", True)
            return
        acct = self._current_account()
        folders = _folders_for_account(self.main_win, acct.id)
        raw = self.main_win.store.body(msg.account_id, msg.folder, msg.uid)
        known_contacts = {}
        with self.main_win.store.lock:
            for em, src in self.main_win.store.db.execute("SELECT email, source FROM contacts").fetchall():
                known_contacts[str(em).casefold()] = str(src)
        plan = rule_engine.plan_message_rules(
            account=acct,
            message=msg,
            rules=[self.rule],
            direction=self.rule.direction,
            folders=folders,
            known_contacts=known_contacts,
            contact_groups={g.id: g for g in self.main_win.app.rules_cfg.groups},
            current_machine_id=self.main_win.app.rules_cfg.machine_id,
            raw_message=raw,
            ignore_enabled=True,
        )
        ExplainRulesWindow(self.main_win, msg, custom_plan=plan,
                           custom_title=f"Draft Rule Test — {self.rule.name or 'Unnamed'}").present()

    def _show_err(self, text: str, step: int, widget: Gtk.Widget | None = None) -> None:
        self._go_step(step)
        self.error_lbl.set_text(text)
        self.error_lbl.set_visible(True)
        announce(self, text, True)
        if widget:
            widget.grab_focus()

    def _finish(self, confirmed_uncond: bool = False, confirmed_perm_del: bool = False) -> None:
        if self.rule.read_only:
            self._show_err("This server rule is read-only and cannot be saved.", 4)
            return
        self.rule.name = self.name_entry.get_text().strip()
        self.rule.priority = int(self.prio_spin.get_value_as_int())
        self.rule.enabled = self.chk_enabled.get_active()
        self.rule.this_computer_only = self.chk_this_pc.get_active()
        self.rule.execution_location = self.loc_choices[self.loc_dd.get_selected()][0]

        acct = self._current_account()
        folders = _folders_for_account(self.main_win, acct.id)
        known_f = {f.path for f in folders} if folders else None
        known_t = {t.id for t in self.main_win.app.rules_cfg.templates}
        errs = validate_rule(self.rule, known_folders=known_f, known_templates=known_t)
        if errs:
            e0 = errs[0]
            if e0.field_key == "name":
                return self._show_err(e0.message, 4, self.name_entry)
            if e0.field_key.startswith("conditions"):
                return self._show_err(e0.message, 1, self.cond_editor.listbox)
            if e0.field_key.startswith("action"):
                return self._show_err(e0.message, 2, self.act_list)
            if e0.field_key.startswith("exceptions"):
                return self._show_err(e0.message, 3, self.exc_editor.listbox)
            return self._show_err(e0.message, 4)

        if self.rule.execution_location == LOCATION_SERVER:
            cap = provider_rules.inspect_account_provider(acct)
            ok, reasons = provider_rules.check_server_fidelity(self.rule, cap)
            if not ok:
                return self._show_err(
                    "Cannot save as a Server rule without losing rule behavior: "
                    + "; ".join(reasons) + " Choose Local execution location instead.",
                    4, self.loc_dd,
                )

        if self.rule.conditions.is_empty() and not confirmed_uncond:
            confirm(
                self,
                "Confirm rule with no conditions?",
                "This rule has no conditions, so it will apply to EVERY eligible "
                f"{self.rule.direction} message in {acct.name} except those matching your exceptions.",
                "_Edit Conditions",
                "_Save Unconditional Rule",
                lambda: self._finish(confirmed_uncond=True, confirmed_perm_del=confirmed_perm_del),
            )
            return

        has_perm_del = any(a.kind == "delete_forever" for a in self.rule.actions)
        if has_perm_del and self.rule.enabled and not confirmed_perm_del:
            confirm(
                self,
                "Enable permanent deletion?",
                "This rule permanently deletes matching mail from the server without moving it to Trash. "
                "Deleted messages cannot be recovered.",
                "_Cancel",
                "_Enable Permanent Delete",
                lambda: self._finish(confirmed_uncond=True, confirmed_perm_del=True),
            )
            return

        self.rule.needs_repair = ""
        saved = self.main_win.app.rules_cfg.upsert_rule(self.rule, position=self.rule.priority)

        # Optional mapped copies to other checked accounts
        extra_notes: list[str] = []
        for oa, cb in self.other_acct_checks:
            if cb.get_active():
                tgt_folders = _folders_for_account(self.main_win, oa.id)
                res = provider_rules.copy_rule_to_account(
                    saved, acct, oa, folders, tgt_folders,
                    known_t, {g.id for g in self.main_win.app.rules_cfg.groups} | {g.name for g in self.main_win.app.rules_cfg.groups},
                )
                self.main_win.app.rules_cfg.upsert_rule(res.rule)
                if res.unresolved:
                    extra_notes.append(f"Copied to {oa.name} disabled (needs repair: {'; '.join(res.unresolved)})")
                else:
                    extra_notes.append(f"Copied to {oa.name}")

        run_now = self.chk_run_after.get_active() and saved.direction == DIRECTION_INCOMING
        self.close()
        if self.on_saved:
            self.on_saved(saved)
        tail = (". " + ". ".join(extra_notes)) if extra_notes else ""
        self.main_win.say(f"Saved rule '{saved.name}'{tail}")
        if run_now:
            RunRulesWindow(
                self.main_win, account=acct,
                initial_folder=self.main_win.folder.path if self.main_win.folder else "INBOX",
                preselected_rule_ids={saved.id},
            ).present()


# =============================================================================================
# Manage Rules and Alerts (Section 3) + Quick Change + Copy to Account + Repair
# =============================================================================================

class QuickChangeRuleWindow(Gtk.Window):
    """Quickly update destination folder, categories, flag, importance, notification, or sound."""

    def __init__(self, parent: Gtk.Window, main_win, account: Account, rule: Rule, on_done: Callable[[Rule], None]):
        super().__init__(title=f"Quick Change — {rule.name}", default_width=560)
        standalone_window(self, parent)
        self.main_win = main_win
        self.account = account
        self.rule = rule.clone()
        self.on_done = on_done

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(box)

        cur_dest = next((a.params.get("folder", "") for a in self.rule.actions
                         if a.kind in ("move_to_folder", "copy_sent_to_folder")), "")
        self._dest = cur_dest
        f_row = Gtk.Box(spacing=6)
        self.dest_entry = Gtk.Entry(text=cur_dest, editable=False, hexpand=True,
                                    placeholder_text="(Leave unchanged / no move action)")
        set_label(self.dest_entry, "Quick destination folder")
        pick_f = Gtk.Button(label="Choose _Folder…", use_underline=True)
        pick_f.connect("clicked", lambda *_: RuleFolderPickerWindow(
            self, main_win, account, "Choose Destination Folder",
            lambda f: (setattr(self, "_dest", f.path), self.dest_entry.set_text(f.path)),
        ).present())
        f_row.append(self.dest_entry)
        f_row.append(pick_f)
        box.append(Gtk.Label(label="Destination folder:", xalign=0))
        box.append(f_row)

        cur_cats = next((", ".join(a.params.get("categories") or []) for a in self.rule.actions
                         if a.kind == "assign_categories"), "")
        self.cats_entry = Gtk.Entry(text=cur_cats, placeholder_text="Categories (comma-separated, blank leaves unchanged)")
        set_label(self.cats_entry, "Quick categories")
        box.append(Gtk.Label(label="Categories:", xalign=0))
        box.append(self.cats_entry)

        self.imp_choices = [("", "(Keep current)"), ("high", "High"), ("normal", "Normal"), ("low", "Low")]
        self.imp_dd = dropdown([lbl for _, lbl in self.imp_choices])
        set_label(self.imp_dd, "Quick importance")
        box.append(Gtk.Label(label="Importance:", xalign=0))
        box.append(self.imp_dd)

        self.flag_choices = [("", "(Keep current)"), ("today", "Flag due Today"),
                             ("tomorrow", "Flag due Tomorrow"), ("clear", "Clear flag action")]
        self.flag_dd = dropdown([lbl for _, lbl in self.flag_choices])
        set_label(self.flag_dd, "Quick follow-up flag")
        box.append(Gtk.Label(label="Follow-up flag:", xalign=0))
        box.append(self.flag_dd)

        cur_alert = next((a.params.get("text", "") for a in self.rule.actions
                          if a.kind in ("custom_alert", "desktop_notification")), "")
        self.alert_entry = Gtk.Entry(text=cur_alert, placeholder_text="Alert or notification text (blank keeps current)")
        set_label(self.alert_entry, "Quick notification or alert text")
        box.append(Gtk.Label(label="Alert / notification text:", xalign=0))
        box.append(self.alert_entry)

        cur_snd = next((a.params.get("sound_path", "") for a in self.rule.actions if a.kind == "play_sound"), "")
        self.chk_sound = Gtk.CheckButton(label="Play _sound", use_underline=True,
                                         active=any(a.kind == "play_sound" for a in self.rule.actions))
        self.snd_box = SoundPickerBox(self, cur_snd)
        box.append(self.chk_sound)
        box.append(self.snd_box)

        btns = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        cancel = Gtk.Button(label="_Cancel", use_underline=True)
        cancel.connect("clicked", lambda *_: self.close())
        save = Gtk.Button(label="_Save Changes", use_underline=True)
        save.add_css_class("suggested-action")
        save.connect("clicked", self._save)
        btns.append(cancel)
        btns.append(save)
        box.append(btns)
        _bind_escape(self)
        self.connect("close-request", lambda *_: (sounds.stop_preview(), False)[1])

    def _save(self, *_) -> None:
        r = self.rule
        if self._dest:
            act_k = "copy_sent_to_folder" if r.direction == DIRECTION_OUTGOING else "move_to_folder"
            hit = next((a for a in r.actions if a.kind == act_k), None)
            if hit:
                hit.params["folder"] = self._dest
            else:
                r.actions = [a for a in r.actions if not (ACTION_SPECS.get(a.kind) and ACTION_SPECS[a.kind].disposition)]
                r.actions.append(RuleAction(act_k, {"folder": self._dest}))
            if r.needs_repair.startswith("Folder "):
                r.needs_repair = ""

        cats = [c.strip() for c in self.cats_entry.get_text().split(",") if c.strip()]
        if cats:
            hit = next((a for a in r.actions if a.kind == "assign_categories"), None)
            if hit:
                hit.params["categories"] = cats
            else:
                r.actions.append(RuleAction("assign_categories", {"categories": cats}))

        imp_val = self.imp_choices[self.imp_dd.get_selected()][0]
        if imp_val:
            hit = next((a for a in r.actions if a.kind == "set_importance"), None)
            if hit:
                hit.params["importance"] = imp_val
            else:
                r.actions.append(RuleAction("set_importance", {"importance": imp_val}))

        flg_val = self.flag_choices[self.flag_dd.get_selected()][0]
        if flg_val == "clear":
            r.actions = [a for a in r.actions if a.kind != "flag_for_followup"]
        elif flg_val in ("today", "tomorrow"):
            hit = next((a for a in r.actions if a.kind == "flag_for_followup"), None)
            if hit:
                hit.params["due_preset"] = flg_val
            else:
                r.actions.append(RuleAction("flag_for_followup", {"action_text": "Follow up", "due_preset": flg_val}))

        if r.direction == DIRECTION_INCOMING:
            al_txt = self.alert_entry.get_text().strip()
            if al_txt:
                hit = next((a for a in r.actions if a.kind in ("custom_alert", "desktop_notification")), None)
                if hit:
                    hit.params["text"] = al_txt
                else:
                    r.actions.append(RuleAction("custom_alert", {"text": al_txt}))
            if self.chk_sound.get_active():
                snd = self.snd_box.get_sound_path()
                hit = next((a for a in r.actions if a.kind == "play_sound"), None)
                if hit:
                    hit.params["sound_path"] = snd
                else:
                    r.actions.append(RuleAction("play_sound", {"sound_path": snd}))
            else:
                r.actions = [a for a in r.actions if a.kind != "play_sound"]

        saved = self.main_win.app.rules_cfg.upsert_rule(r, position=r.priority)
        self.close()
        self.on_done(saved)


class RepairRuleWindow(Gtk.Window):
    """Accessible repair dialog to remap missing folders, missing templates, or disabled legacy actions."""

    def __init__(self, parent: Gtk.Window, main_win, account: Account, rule: Rule, on_done: Callable[[Rule], None]):
        super().__init__(title=f"Repair Rule — {rule.name}", default_width=540)
        standalone_window(self, parent)
        self.main_win = main_win
        self.account = account
        self.rule = rule.clone()
        self.on_done = on_done

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(box)

        box.append(Gtk.Label(
            label=f"Current problem: {rule.needs_repair or 'Inspecting rule references…'}",
            wrap=True, xalign=0,
        ))

        self._new_folder_path = ""
        row_f = Gtk.Box(spacing=6)
        self.folder_entry = Gtk.Entry(editable=False, hexpand=True, placeholder_text="Choose replacement folder")
        set_label(self.folder_entry, "Replacement folder")
        btn_f = Gtk.Button(label="Choose _Replacement Folder…", use_underline=True)
        btn_f.connect("clicked", lambda *_: RuleFolderPickerWindow(
            self, main_win, account, "Choose Replacement Folder",
            lambda f: (setattr(self, "_new_folder_path", f.path), self.folder_entry.set_text(f.path)),
        ).present())
        row_f.append(self.folder_entry)
        row_f.append(btn_f)
        box.append(row_f)

        self.chk_drop_legacy = Gtk.CheckButton(
            label="Remove _disabled unsupported legacy actions",
            use_underline=True,
            active=any(bool(a.disabled_legacy_reason) for a in self.rule.actions),
        )
        box.append(self.chk_drop_legacy)

        self.status = Gtk.Label(wrap=True, xalign=0)
        box.append(self.status)

        btns = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        cancel = Gtk.Button(label="_Cancel", use_underline=True)
        cancel.connect("clicked", lambda *_: self.close())
        ok = Gtk.Button(label="_Apply Repair", use_underline=True)
        ok.add_css_class("suggested-action")
        ok.connect("clicked", self._repair)
        btns.append(cancel)
        btns.append(ok)
        box.append(btns)
        _bind_escape(self)

    def _repair(self, *_) -> None:
        folders = _folders_for_account(self.main_win, self.account.id)
        valid_f = {f.path for f in folders}
        r = self.rule
        if self._new_folder_path:
            for c in r.conditions.leaf_conditions() + r.exceptions.leaf_conditions():
                if c.field == "mailbox":
                    c.values = [self._new_folder_path if (v not in valid_f) else v for v in c.values]
            for a in r.actions:
                if a.kind in ("move_to_folder", "copy_sent_to_folder") and a.params.get("folder") not in valid_f:
                    a.params["folder"] = self._new_folder_path
                elif a.kind == "copy_to_folder":
                    a.params["folders"] = [self._new_folder_path if (x not in valid_f) else x
                                           for x in (a.params.get("folders") or [])]
        if self.chk_drop_legacy.get_active():
            r.actions = [a for a in r.actions if not a.disabled_legacy_reason]

        errs = validate_rule(r, known_folders=valid_f if valid_f else None,
                             known_templates={t.id for t in self.main_win.app.rules_cfg.templates})
        if errs:
            self.status.set_text(f"Still incomplete: {errs[0].message}")
            announce(self, self.status.get_text(), True)
            return
        r.needs_repair = ""
        saved = self.main_win.app.rules_cfg.upsert_rule(r, position=r.priority)
        self.close()
        self.on_done(saved)


class CopyRuleToAccountWindow(Gtk.Window):
    """Explicit cross-account copy dialog showing resource mappings and unresolved items."""

    def __init__(self, parent: Gtk.Window, main_win, source_account: Account,
                 rules_to_copy: list[Rule], on_copied: Callable[[], None]):
        super().__init__(title="Copy Rule(s) to Another Account", default_width=560, default_height=420)
        standalone_window(self, parent)
        self.main_win = main_win
        self.source_account = source_account
        self.rules_to_copy = rules_to_copy
        self.on_copied = on_copied
        self.targets = [a for a in main_win.cfg.accounts if a.id != source_account.id]

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(box)

        if not self.targets:
            box.append(Gtk.Label(label="Add a second account first to copy rules across accounts.", wrap=True, xalign=0))
            close_b = Gtk.Button(label="_Close", use_underline=True)
            close_b.connect("clicked", lambda *_: self.close())
            box.append(close_b)
            _bind_escape(self)
            return

        lbl = Gtk.Label(label="_Target account", use_underline=True, xalign=0)
        self.tgt_dd = dropdown([f"{a.name} <{a.email}>" for a in self.targets])
        lbl.set_mnemonic_widget(self.tgt_dd)
        set_label(self.tgt_dd, "Target account")
        self.tgt_dd.connect("notify::selected", self._preview_mapping)
        box.append(lbl)
        box.append(self.tgt_dd)

        self.preview_view = Gtk.TextView(editable=False, cursor_visible=True, wrap_mode=Gtk.WrapMode.WORD)
        set_label(self.preview_view, "Cross-account mapping preview")
        box.append(Gtk.ScrolledWindow(child=self.preview_view, vexpand=True))

        btns = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        cancel = Gtk.Button(label="_Cancel", use_underline=True)
        cancel.connect("clicked", lambda *_: self.close())
        ok = Gtk.Button(label="_Copy Rule(s)", use_underline=True)
        ok.add_css_class("suggested-action")
        ok.connect("clicked", self._do_copy)
        btns.append(cancel)
        btns.append(ok)
        box.append(btns)
        _bind_escape(self)
        self._preview_mapping()

    def _compute(self):
        tgt = self.targets[self.tgt_dd.get_selected()]
        src_f = _folders_for_account(self.main_win, self.source_account.id)
        tgt_f = _folders_for_account(self.main_win, tgt.id)
        kt = {t.id for t in self.main_win.app.rules_cfg.templates}
        kg = {g.id for g in self.main_win.app.rules_cfg.groups} | {g.name for g in self.main_win.app.rules_cfg.groups}
        results = [provider_rules.copy_rule_to_account(r, self.source_account, tgt, src_f, tgt_f, kt, kg)
                   for r in self.rules_to_copy]
        return tgt, results

    def _preview_mapping(self, *_) -> None:
        tgt, results = self._compute()
        lines = [f"Copying {len(results)} rule(s) to {tgt.name} <{tgt.email}>:\n"]
        for res in results:
            if res.unresolved:
                lines.append(f"• {res.rule.name}: Will save DISABLED (Needs Repair) — {'; '.join(res.unresolved)}")
            else:
                lines.append(f"• {res.rule.name}: All folders and identities mapped cleanly.")
        self.preview_view.get_buffer().set_text("\n".join(lines))

    def _do_copy(self, *_) -> None:
        tgt, results = self._compute()
        for res in results:
            self.main_win.app.rules_cfg.upsert_rule(res.rule)
        self.close()
        self.on_copied()
        self.main_win.say(f"Copied {len(results)} rule(s) to {tgt.name}.")


class RulesManagerWindow(Gtk.Window):
    """Single accessible Rules and Alerts manager for incoming/outgoing and local/server rules."""

    def __init__(self, main_win, initial_account: Account):
        super().__init__(title="Manage Rules and Alerts", default_width=920, default_height=700)
        standalone_window(self, main_win)
        self.main_win = main_win
        self.rules_cfg = main_win.app.rules_cfg
        self.rules_state = main_win.app.rules_state
        self.accounts = list(main_win.cfg.accounts)
        self.batch_checked: set[str] = set()

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                        margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(outer)

        # Top selector bar: Account + Direction + Search + Status Filter + Clear Filter
        bar1 = Gtk.Box(spacing=8)
        lbl_a = Gtk.Label(label="_Account", use_underline=True)
        self.acct_dd = dropdown([f"{a.name} <{a.email}>" for a in self.accounts])
        lbl_a.set_mnemonic_widget(self.acct_dd)
        set_label(self.acct_dd, "Account")
        a_idx = next((i for i, a in enumerate(self.accounts) if a.id == initial_account.id), 0)
        self.acct_dd.set_selected(a_idx)

        lbl_d = Gtk.Label(label="_View", use_underline=True)
        self.dir_dd = dropdown(["Incoming Rules", "Outgoing Rules"])
        lbl_d.set_mnemonic_widget(self.dir_dd)
        set_label(self.dir_dd, "Rule direction view")

        for w in (lbl_a, self.acct_dd, lbl_d, self.dir_dd):
            bar1.append(w)
        outer.append(bar1)

        bar2 = Gtk.Box(spacing=8)
        lbl_s = Gtk.Label(label="_Search rules", use_underline=True)
        self.search_entry = Gtk.SearchEntry(hexpand=True)
        lbl_s.set_mnemonic_widget(self.search_entry)
        set_label(self.search_entry, "Search rules without changing priority order")

        self.filter_choices = [("all", "All rules"), ("enabled", "Enabled only"),
                               ("disabled", "Disabled only"), ("broken", "Needs repair / broken")]
        self.filter_dd = dropdown([lbl for _, lbl in self.filter_choices])
        set_label(self.filter_dd, "Filter rules by state")

        clear_f = Gtk.Button(label="C_lear Filter", use_underline=True)
        clear_f.connect("clicked", self._clear_filter)
        for w in (lbl_s, self.search_entry, self.filter_dd, clear_f):
            bar2.append(w)
        outer.append(bar2)

        # Main rules list
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        set_label(self.listbox, "Mail rules in priority order")
        self.listbox.connect("row-selected", self._on_row_selected)
        self.listbox.connect("row-activated", lambda *_: self._edit_selected())
        kc = Gtk.EventControllerKey()
        kc.connect("key-pressed", self._list_key)
        self.listbox.add_controller(kc)
        rules_scroll = Gtk.ScrolledWindow(child=self.listbox, vexpand=True, min_content_height=200)
        # GTK gives a ScrolledWindow no accessible name; keep it out of the Tab
        # order so focus lands on the labeled list (or its rows) instead.
        rules_scroll.set_focusable(False)
        outer.append(rules_scroll)

        # Action bars
        cmd1 = Gtk.Box(spacing=6)
        for lbl_b, fn in (
            ("_New Rule…", self._new_rule),
            ("_Edit…", self._edit_selected),
            ("Re_name…", self._rename_selected),
            ("D_uplicate", self._duplicate_selected),
            ("Cop_y to Account…", self._copy_to_account),
            ("Ena_ble / Disable", self._toggle_enabled),
            ("_Quick Change…", self._quick_change),
            ("Re_pair…", self._repair_selected),
            ("_Delete…", self._delete_selected),
        ):
            b = Gtk.Button(label=lbl_b, use_underline=True)
            b.connect("clicked", fn)
            cmd1.append(b)
        outer.append(cmd1)

        cmd2 = Gtk.Box(spacing=6)
        for lbl_b, fn in (
            ("Move _Up", lambda *_: self._reorder_delta(-1)),
            ("Move Do_wn", lambda *_: self._reorder_delta(1)),
            ("Move to _Top", lambda *_: self._reorder_abs(1)),
            ("Move to _Bottom", lambda *_: self._reorder_abs(999999)),
            ("Move to _Position…", self._move_to_position_dialog),
            ("Te_st Rule…", self._test_selected),
            ("_Run Rules Now…", self._run_now),
        ):
            b = Gtk.Button(label=lbl_b, use_underline=True)
            b.connect("clicked", fn)
            cmd2.append(b)
        outer.append(cmd2)

        cmd3 = Gtk.Box(spacing=6)
        for lbl_b, fn in (
            ("_Import…", self._import_rules),
            ("E_xport…", self._export_rules),
            ("Activity _History…", self._open_history),
            ("Reply Te_mplates…", lambda *_: TemplatesWindow(self, self.main_win).present()),
            ("Contact _Groups…", lambda *_: ContactGroupsWindow(self, self.main_win).present()),
            ("_Close", lambda *_: self.close()),
        ):
            b = Gtk.Button(label=lbl_b, use_underline=True)
            b.connect("clicked", fn)
            cmd3.append(b)
        outer.append(cmd3)

        # Details box on demand (kept out of per-row accessible name so arrowing stays brisk!)
        det_lbl = Gtk.Label(label="Selected rule _details and telemetry:", use_underline=True, xalign=0)
        self.details_view = Gtk.TextView(editable=False, cursor_visible=True, wrap_mode=Gtk.WrapMode.WORD,
                                         left_margin=6, right_margin=6, top_margin=4, bottom_margin=4)
        det_lbl.set_mnemonic_widget(self.details_view)
        set_label(self.details_view, "Selected rule full description and match telemetry")
        outer.append(det_lbl)
        outer.append(Gtk.ScrolledWindow(child=self.details_view, min_content_height=130))

        self.acct_dd.connect("notify::selected", lambda *_: self._refresh())
        self.dir_dd.connect("notify::selected", lambda *_: self._refresh())
        self.search_entry.connect("search-changed", lambda *_: self._refresh())
        self.filter_dd.connect("notify::selected", lambda *_: self._refresh())
        _bind_escape(self)
        self._refresh()
        if self.listbox.get_row_at_index(0):
            self.listbox.get_row_at_index(0).grab_focus()

    def _account(self) -> Account:
        return self.accounts[self.acct_dd.get_selected()]

    def _direction(self) -> str:
        return DIRECTION_INCOMING if self.dir_dd.get_selected() == 0 else DIRECTION_OUTGOING

    def _is_filtered(self) -> bool:
        return bool(self.search_entry.get_text().strip()) or self.filter_dd.get_selected() != 0

    def _clear_filter(self, *_) -> None:
        keep_id = self._selected_rule_id()
        self.search_entry.set_text("")
        self.filter_dd.set_selected(0)
        self._refresh(select_id=keep_id, grab=True)
        announce(self, "Cleared search and filters; showing full priority order.")

    def _selected_rule(self) -> Rule | None:
        row = self.listbox.get_selected_row()
        return row.rule if row is not None else None

    def _selected_rule_id(self) -> str | None:
        r = self._selected_rule()
        return r.id if r else None

    def _target_rules_for_bulk(self) -> list[Rule]:
        if self.batch_checked:
            all_r = self.rules_cfg.rules_for(self._account().id, self._direction())
            hits = [r for r in all_r if r.id in self.batch_checked]
            if hits:
                return hits
        r = self._selected_rule()
        return [r] if r else []

    def _refresh(self, select_id: str | None = None, select_index: int | None = None, grab: bool = False) -> None:
        keep_id = select_id if select_id is not None else self._selected_rule_id()
        acct = self._account()
        direction = self._direction()
        folders = _folders_for_account(self.main_win, acct.id)
        if folders:
            self.rules_cfg.mark_missing_folders(acct.id, {f.path for f in folders})

        all_rules = self.rules_cfg.rules_for(acct.id, direction)
        q = self.search_entry.get_text().strip().lower()
        fmode = self.filter_choices[self.filter_dd.get_selected()][0]

        visible: list[Rule] = []
        for r in all_rules:
            if fmode == "enabled" and not r.enabled:
                continue
            if fmode == "disabled" and r.enabled:
                continue
            if fmode == "broken" and not r.needs_repair:
                continue
            if q and q not in r.name.lower() and q not in describe_rule(r).lower():
                continue
            visible.append(r)

        self.listbox.remove_all()
        total = len(visible)
        target_row = None

        for idx, r in enumerate(visible, 1):
            row = Gtk.ListBoxRow()
            row.rule = r
            hbox = Gtk.Box(spacing=10, margin_start=6, margin_end=6, margin_top=3, margin_bottom=3)
            batch_cb = Gtk.CheckButton(active=r.id in self.batch_checked)
            set_label(batch_cb, f"Select '{r.name}' for bulk action")
            batch_cb.connect("toggled", lambda cb, rid=r.id: (
                self.batch_checked.add(rid) if cb.get_active() else self.batch_checked.discard(rid)
            ))
            state_str = "enabled" if r.enabled else "disabled"
            status_str = "needs repair" if r.needs_repair else ("Stop" if r.has_stop else "ok")
            stats = self.rules_state.rule_stats(r.id)
            if r.execution_location == LOCATION_SERVER:
                match_note = "server telemetry unavailable"
            else:
                match_note = f"{stats['match_count']} match{'es' if stats['match_count'] != 1 else ''}"
            if stats["last_error"]:
                status_str = "error"

            visual_txt = (f"#{r.priority}  [{'ON' if r.enabled else 'OFF'}]  {r.name}  "
                          f"({r.execution_location}, {status_str}, {match_note})")
            hbox.append(batch_cb)
            hbox.append(Gtk.Label(label=visual_txt, xalign=0, hexpand=True, ellipsize=3))
            row.set_child(hbox)

            # Concise screen-reader wording per Section 12: "2 of 8, Receipts, enabled, incoming, local"
            tail = f", {status_str}" if status_str != "ok" else ""
            spoken = f"{idx} of {total}, {r.name}, {state_str}, {r.direction}, {r.execution_location}{tail}"
            set_label(row, spoken)
            self.listbox.append(row)
            if keep_id and r.id == keep_id:
                target_row = row

        if target_row is None and select_index is not None and total > 0:
            target_row = self.listbox.get_row_at_index(max(0, min(total - 1, select_index)))
        if target_row is None:
            target_row = self.listbox.get_row_at_index(0)
        if target_row is not None:
            self.listbox.select_row(target_row)
            if grab:
                target_row.grab_focus()
        else:
            # An empty ListBox swallows Tab in GTK; give it a named placeholder
            # row (same pattern as the Outbox and Alerts lists).
            prow = Gtk.ListBoxRow(selectable=False)
            prow.set_child(Gtk.Label(label="No rules match the current view.", xalign=0, margin_start=6))
            set_label(prow, "No rules match the current view.")
            self.listbox.append(prow)
            self.details_view.get_buffer().set_text("No rules match the current view.")

    def _on_row_selected(self, _lb, row) -> None:
        if row is None:
            return
        r: Rule = row.rule
        acct = self._account()
        fmap = _folder_display_map(_folders_for_account(self.main_win, acct.id))
        amap = {a.id: a.name for a in self.accounts}
        tmap = {t.id: t.name for t in self.rules_cfg.templates}
        stats = self.rules_state.rule_stats(r.id)
        if r.execution_location == LOCATION_SERVER:
            telem = "Telemetry: Server rule (match history is managed on the server and unavailable locally)."
        else:
            last_m = threads.friendly_date(stats["last_match_ts"]) if stats["last_match_ts"] else "never"
            telem = f"Telemetry: {stats['match_count']} local match(es), last matched: {last_m}."
            if stats["last_error"]:
                telem += f"\nLast error: {stats['last_error']}"
        cap = provider_rules.inspect_account_provider(acct)
        self.details_view.get_buffer().set_text(
            describe_rule(r, fmap, amap, tmap) + f"\n\n{telem}\nProvider status: {cap.status_explanation}"
        )

    def _list_key(self, _c, kv, _code, state) -> bool:
        m = mods(state)
        if kv == Gdk.KEY_space and not m:
            self._toggle_enabled()
            return True
        if kv in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete) and not m:
            self._delete_selected()
            return True
        if kv == Gdk.KEY_Up and m == Gdk.ModifierType.ALT_MASK:
            self._reorder_delta(-1)
            return True
        if kv == Gdk.KEY_Down and m == Gdk.ModifierType.ALT_MASK:
            self._reorder_delta(1)
            return True
        return False

    def _new_rule(self, *_) -> None:
        RuleWizardWindow(
            self, self.main_win, initial_account=self._account(),
            existing_rule=Rule(account_id=self._account().id, direction=self._direction()),
            is_new=True,
            on_saved=lambda saved: self._refresh(select_id=saved.id, grab=True),
        ).present()

    def _edit_selected(self, *_) -> None:
        r = self._selected_rule()
        if r is None:
            return
        RuleWizardWindow(
            self, self.main_win, initial_account=self._account(),
            existing_rule=r, is_new=False, start_step=1,
            on_saved=lambda saved: self._refresh(select_id=saved.id, grab=True),
        ).present()

    def _rename_selected(self, *_) -> None:
        r = self._selected_rule()
        if r is None:
            return
        win = Gtk.Window(title=f"Rename Rule — {r.name}", default_width=440)
        standalone_window(win, self)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        win.set_child(box)
        entry = Gtk.Entry(text=r.name)
        set_label(entry, "Rule name")
        box.append(Gtk.Label(label="New rule name:", xalign=0))
        box.append(entry)
        btns = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        cancel = Gtk.Button(label="_Cancel", use_underline=True)
        cancel.connect("clicked", lambda *_: win.close())
        ok = Gtk.Button(label="_Rename", use_underline=True)
        ok.add_css_class("suggested-action")

        def _commit(*_):
            nm = entry.get_text().strip()
            if not nm:
                announce(win, "Rule name cannot be blank.", True)
                return
            rc = r.clone()
            rc.name = nm
            self.rules_cfg.upsert_rule(rc, position=rc.priority)
            win.close()
            self._refresh(select_id=rc.id, grab=True)
            announce(self, f"Renamed rule to '{nm}'.")

        ok.connect("clicked", _commit)
        entry.connect("activate", _commit)
        btns.append(cancel)
        btns.append(ok)
        box.append(btns)
        _bind_escape(win)
        win.present()
        entry.grab_focus()

    def _duplicate_selected(self, *_) -> None:
        r = self._selected_rule()
        if r is None:
            return
        dup = r.clone(new_id=True)
        dup.name = f"{r.name} (Copy)"
        dup.enabled = False
        saved = self.rules_cfg.upsert_rule(dup, position=r.priority + 1)
        self._refresh(select_id=saved.id, grab=True)
        announce(self, f"Duplicated '{r.name}' as disabled rule '{saved.name}'.")

    def _copy_to_account(self, *_) -> None:
        targets = self._target_rules_for_bulk()
        if not targets:
            return
        CopyRuleToAccountWindow(self, self.main_win, self._account(), targets,
                                lambda: self._refresh(grab=True)).present()

    def _toggle_enabled(self, *_) -> None:
        targets = self._target_rules_for_bulk()
        if not targets:
            return
        want_enable = not all(r.enabled for r in targets)

        def _apply():
            for r in targets:
                if r.read_only:
                    continue
                rc = r.clone()
                rc.enabled = want_enable
                self.rules_cfg.upsert_rule(rc, position=rc.priority)
            self._refresh(select_id=targets[0].id, grab=True)
            state_w = "Enabled" if want_enable else "Disabled"
            announce(self, f"{state_w} {len(targets)} rule(s)." if len(targets) > 1 else f"{state_w} '{targets[0].name}'.")

        if want_enable and any(a.kind == "delete_forever" for r in targets for a in r.actions):
            confirm(
                self, "Enable rule with permanent delete?",
                "Enabling permanent delete will expunge matching messages from the server permanently.",
                "_Cancel", "_Enable", _apply,
            )
            return
        _apply()

    def _quick_change(self, *_) -> None:
        r = self._selected_rule()
        if r is None:
            return
        QuickChangeRuleWindow(self, self.main_win, self._account(), r,
                              lambda saved: self._refresh(select_id=saved.id, grab=True)).present()

    def _repair_selected(self, *_) -> None:
        r = self._selected_rule()
        if r is None:
            return
        RepairRuleWindow(self, self.main_win, self._account(), r,
                         lambda saved: self._refresh(select_id=saved.id, grab=True)).present()

    def _delete_selected(self, *_) -> None:
        targets = self._target_rules_for_bulk()
        if not targets:
            return
        row = self.listbox.get_selected_row()
        nearest_idx = row.get_index() if row else 0
        names = ", ".join(f"'{r.name}'" for r in targets[:3])

        def _do_del():
            ids = {r.id for r in targets if not r.read_only}
            self.batch_checked -= ids
            removed = self.rules_cfg.delete_rules(ids)
            self._refresh(select_id=None, select_index=nearest_idx, grab=True)
            announce(self, f"Deleted {removed} rule(s). Previous message changes remain in place.")

        confirm(
            self,
            f"Delete {len(targets)} rule(s)?",
            f"Delete {names}? Deleting a rule stops future matching; messages already moved, flagged, "
            "or categorized by this rule stay where they are.",
            "_Cancel",
            "_Delete Rule(s)",
            _do_del,
        )

    def _check_filter_before_reorder(self, action_cb: Callable[[], None]) -> None:
        if not self._is_filtered():
            action_cb()
            return
        keep_id = self._selected_rule_id()
        ask(
            self,
            "Return to full priority order before reordering?",
            "A search or filter is currently hiding some rules, so moving a rule here could jump past hidden rules. "
            "Return to the full priority list and keep focus on this rule?",
            "_Return to Full List",
            "_Cancel",
            lambda yes: (
                self.search_entry.set_text(""),
                self.filter_dd.set_selected(0),
                self._refresh(select_id=keep_id, grab=True),
            ) if yes else None,
        )

    def _reorder_delta(self, delta: int) -> None:
        r = self._selected_rule()
        if r is None:
            return
        self._check_filter_before_reorder(lambda: self._reorder_abs(r.priority + delta))

    def _reorder_abs(self, new_pos: int) -> None:
        r = self._selected_rule()
        if r is None:
            return

        def _go():
            total = len(self.rules_cfg.rules_for(self._account().id, self._direction()))
            final_pos = self.rules_cfg.move_rule(r.id, new_pos)
            self._refresh(select_id=r.id, grab=True)
            if final_pos is not None:
                announce(self, f"Moved '{r.name}' to position {final_pos} of {total}.")

        self._check_filter_before_reorder(_go)

    def _move_to_position_dialog(self, *_) -> None:
        r = self._selected_rule()
        if r is None:
            return
        total = len(self.rules_cfg.rules_for(self._account().id, self._direction()))
        win = Gtk.Window(title=f"Move '{r.name}' to Position", default_width=380)
        standalone_window(win, self)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        win.set_child(box)
        spin = Gtk.SpinButton.new_with_range(1, max(1, total), 1)
        spin.set_value(float(r.priority))
        set_label(spin, f"Target priority position from 1 to {total}")
        box.append(Gtk.Label(label=f"Choose priority position (1 to {total}):", xalign=0))
        box.append(spin)
        btns = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        cancel = Gtk.Button(label="_Cancel", use_underline=True)
        cancel.connect("clicked", lambda *_: win.close())
        ok = Gtk.Button(label="_Move", use_underline=True)
        ok.add_css_class("suggested-action")
        ok.connect("clicked", lambda *_: (win.close(), self._reorder_abs(int(spin.get_value_as_int()))))
        btns.append(cancel)
        btns.append(ok)
        box.append(btns)
        _bind_escape(win)
        win.present()
        spin.grab_focus()

    def _test_selected(self, *_) -> None:
        r = self._selected_rule()
        if r is None:
            return
        RunRulesWindow(
            self.main_win, account=self._account(),
            initial_folder=self.main_win.folder.path if self.main_win.folder else "INBOX",
            preselected_rule_ids={r.id},
        ).present()

    def _run_now(self, *_) -> None:
        targets = self._target_rules_for_bulk()
        ids = {r.id for r in targets if r.direction == DIRECTION_INCOMING} or None
        RunRulesWindow(
            self.main_win, account=self._account(),
            initial_folder=self.main_win.folder.path if self.main_win.folder else "INBOX",
            preselected_rule_ids=ids,
        ).present()

    def _import_rules(self, *_) -> None:
        ImportRulesWindow(self, self.main_win, self._account(),
                          on_imported=lambda: self._refresh(grab=True)).present()

    def _export_rules(self, *_) -> None:
        targets = self._target_rules_for_bulk() if self.batch_checked else self.rules_cfg.rules_for(self._account().id)
        if not targets:
            announce(self, "No rules available to export.", True)
            return
        ExportRulesWindow(self, self.main_win, targets).present()

    def _open_history(self, *_) -> None:
        RuleHistoryWindow(self, self.main_win, initial_account=self._account()).present()


# =============================================================================================
# Run Rules Now, Dry-Run Preview, Completion Report, Retry & Undo (Section 10)
# =============================================================================================

class RunRulesWindow(Gtk.Window):
    """Run Rules Now with preview-by-default, safety gates, background progress, Cancel, Retry, and Undo."""

    def __init__(
        self,
        main_win,
        *,
        account: Account,
        initial_folder: str = "INBOX",
        selected_messages: list[Message] | None = None,
        preselected_rule_ids: set[str] | None = None,
    ):
        super().__init__(title="Run Rules Now", default_width=860, default_height=680)
        standalone_window(self, main_win)
        self.main_win = main_win
        self.accounts = list(main_win.cfg.accounts)
        self.selected_messages = selected_messages
        self.preselected_ids = set(preselected_rule_ids or set())
        self.cancel_event: threading.Event | None = None
        self.last_preview_revisions: dict[str, int] = {}
        self.last_report: rule_engine.ManualRunReport | None = None
        self._progress_state = "Idle"

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                        margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(outer)

        # Account & folder row
        top = Gtk.Box(spacing=8)
        self.acct_dd = dropdown([f"{a.name} <{a.email}>" for a in self.accounts])
        set_label(self.acct_dd, "Account to run rules in")
        a_idx = next((i for i, a in enumerate(self.accounts) if a.id == account.id), 0)
        self.acct_dd.set_selected(a_idx)
        self.acct_dd.connect("notify::selected", self._account_changed)

        self._target_folder = initial_folder
        self.folder_entry = Gtk.Entry(text=initial_folder, editable=False, hexpand=True)
        set_label(self.folder_entry, "Folder to scan")
        pick_f = Gtk.Button(label="Choose _Folder…", use_underline=True)
        pick_f.connect("clicked", lambda *_: RuleFolderPickerWindow(
            self, main_win, self._account(), "Choose Folder to Run Rules On",
            self._folder_picked,
        ).present())
        self.chk_subfolders = Gtk.CheckButton(label="Include _subfolders", use_underline=True, active=False)
        self.chk_subfolders.connect("toggled", self._invalidate_preview)
        for w in (Gtk.Label(label="Account:"), self.acct_dd, Gtk.Label(label="Folder:"),
                  self.folder_entry, pick_f, self.chk_subfolders):
            top.append(w)
        outer.append(top)

        # Filters row
        f_row = Gtk.Box(spacing=8)
        self.read_choices = [("all", "All messages"), ("unread", "Unread only"), ("read", "Read only")]
        self.read_dd = dropdown([lbl for _, lbl in self.read_choices])
        set_label(self.read_dd, "Read state filter")
        self.since_entry = Gtk.Entry(placeholder_text="Since YYYY-MM-DD", width_chars=15)
        set_label(self.since_entry, "Optional since date inclusive YYYY-MM-DD")
        self.before_entry = Gtk.Entry(placeholder_text="Through YYYY-MM-DD", width_chars=15)
        set_label(self.before_entry, "Optional through date inclusive YYYY-MM-DD")
        self.chk_sel_only = Gtk.CheckButton(
            label=f"Selected messages _only ({len(selected_messages or [])})",
            use_underline=True,
            active=False,
            sensitive=bool(selected_messages),
        )
        for w in (self.read_dd, self.since_entry, self.before_entry, self.chk_sel_only):
            f_row.append(w)
        outer.append(f_row)
        self.read_dd.connect("notify::selected", self._invalidate_preview)
        self.since_entry.connect("changed", self._invalidate_preview)
        self.before_entry.connect("changed", self._invalidate_preview)
        self.chk_sel_only.connect("toggled", self._invalidate_preview)

        # Checklist of rules (independent of automatic enablement!)
        r_bar = Gtk.Box(spacing=8)
        r_bar.append(Gtk.Label(label="Select rules to run (running a disabled rule once leaves it disabled):",
                               xalign=0, hexpand=True))
        sel_all = Gtk.Button(label="Select _All", use_underline=True)
        sel_all.connect("clicked", lambda *_: self._set_all_checks(True))
        clr_all = Gtk.Button(label="C_lear All", use_underline=True)
        clr_all.connect("clicked", lambda *_: self._set_all_checks(False))
        r_bar.append(sel_all)
        r_bar.append(clr_all)
        outer.append(r_bar)

        self.rules_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        set_label(self.rules_list, "Rules checklist for manual run")
        outer.append(Gtk.ScrolledWindow(child=self.rules_list, min_content_height=115))

        # Safety gates for dangerous actions (all OFF by default!)
        safe_box = Gtk.Box(spacing=10)
        self.chk_allow_send = Gtk.CheckButton(label="Authorize _replies/forwards/redirects", use_underline=True, active=False)
        self.chk_allow_print = Gtk.CheckButton(label="Authorize _printing", use_underline=True, active=False)
        self.chk_allow_del = Gtk.CheckButton(label="Authorize permanent _deletion", use_underline=True, active=False)
        for w in (self.chk_allow_send, self.chk_allow_print, self.chk_allow_del):
            safe_box.append(w)
            w.connect("toggled", self._invalidate_preview)
        outer.append(safe_box)

        # Execution buttons (Preview is primary default!)
        act_bar = Gtk.Box(spacing=8)
        self.preview_btn = Gtk.Button(label="_Preview Run (No Changes)", use_underline=True)
        self.preview_btn.add_css_class("suggested-action")
        self.preview_btn.connect("clicked", lambda *_: self._start_run(preview=True))

        self.apply_btn = Gtk.Button(label="A_pply Selected Rules Now", use_underline=True)
        self.apply_btn.connect("clicked", lambda *_: self._confirm_and_apply())

        self.cancel_run_btn = Gtk.Button(label="_Cancel Active Run", use_underline=True, sensitive=False)
        self.cancel_run_btn.connect("clicked", self._cancel_run)

        status_cmd_btn = Gtk.Button(label="Check _Status", use_underline=True)
        status_cmd_btn.connect("clicked", lambda *_: announce(self, self._progress_state, True))

        self.retry_btn = Gtk.Button(label="Retr_y Failed Safe Actions", use_underline=True, sensitive=False)
        self.retry_btn.connect("clicked", self._retry_failed)

        self.undo_btn = Gtk.Button(label="_Undo Reversible Changes", use_underline=True, sensitive=False)
        self.undo_btn.connect("clicked", self._undo_last)

        close_b = Gtk.Button(label="Cl_ose", use_underline=True)
        close_b.connect("clicked", lambda *_: self.close())
        for b in (self.preview_btn, self.apply_btn, self.cancel_run_btn,
                  status_cmd_btn, self.retry_btn, self.undo_btn, close_b):
            act_bar.append(b)
        outer.append(act_bar)

        self.summary_lbl = Gtk.Label(label="Choose rules and press Preview Run to inspect planned changes safely.",
                                     wrap=True, xalign=0, selectable=True)
        outer.append(self.summary_lbl)

        # Browsable results list + detail explanation
        self.results_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        set_label(self.results_list, "Preview and execution results per message")
        self.results_list.connect("row-selected", self._show_item_detail)
        outer.append(Gtk.ScrolledWindow(child=self.results_list, vexpand=True, min_content_height=130))

        self.detail_view = Gtk.TextView(editable=False, cursor_visible=True, wrap_mode=Gtk.WrapMode.WORD)
        set_label(self.detail_view, "Detailed message rule evaluation and planned actions")
        outer.append(Gtk.ScrolledWindow(child=self.detail_view, min_content_height=105))

        _bind_escape(self)
        self._populate_rules()
        self.preview_btn.grab_focus()

    def _account(self) -> Account:
        return self.accounts[self.acct_dd.get_selected()]

    def _folder_picked(self, folder) -> None:
        self._target_folder = folder.path
        self.folder_entry.set_text(folder.path)
        self._invalidate_preview()

    def _invalidate_preview(self, *_) -> None:
        """The stored preview describes the account, folder, filters, rule
        selection and authorisations exactly as they were when it ran. The
        engine already refuses to apply when a chosen RULE was edited since
        the preview (expected revisions), but it cannot see these window
        inputs: change any of them and the preview is stale, so drop it.
        Applying afterwards then asks for a fresh preview instead of quoting
        numbers from a run over a different folder or selection. A completed
        APPLY report is kept: its Undo and Retry refer to work really done."""
        self.last_preview_revisions = {}
        if self.last_report is not None and self.last_report.preview:
            self.last_report = None
            self.retry_btn.set_sensitive(False)
            self.summary_lbl.set_text(
                "The preview no longer applies: the account, folder, filters, rule "
                "selection or authorisations changed. Preview again to see the new plan.")

    def _account_changed(self, *_) -> None:
        self._target_folder = "INBOX"
        self.folder_entry.set_text("INBOX")
        self._invalidate_preview()
        self._populate_rules()

    def _populate_rules(self) -> None:
        self.rules_list.remove_all()
        self._rule_checks: list[tuple[Rule, Gtk.CheckButton]] = []
        rules = self.main_win.app.rules_cfg.rules_for(self._account().id, DIRECTION_INCOMING)
        for r in rules:
            checked = (r.id in self.preselected_ids) if self.preselected_ids else r.enabled
            if r.needs_repair:
                checked = False
            lbl = f"#{r.priority} {r.name} ({'enabled' if r.enabled else 'disabled'}{', needs repair' if r.needs_repair else ''})"
            cb = Gtk.CheckButton(label=lbl, active=checked, sensitive=not bool(r.needs_repair))
            set_label(cb, f"Include rule {lbl} in manual run")
            cb.connect("toggled", self._invalidate_preview)
            row = Gtk.ListBoxRow()
            row.set_child(cb)
            self.rules_list.append(row)
            self._rule_checks.append((r, cb))

    def _set_all_checks(self, active: bool) -> None:
        for r, cb in self._rule_checks:
            if not r.needs_repair:
                cb.set_active(active)

    def _chosen_rules(self) -> list[Rule]:
        return [r.clone() for r, cb in self._rule_checks if cb.get_active()]

    def _dangerous_allowset(self) -> set[str]:
        allow: set[str] = set()
        if self.chk_allow_send.get_active():
            allow.update(("reply_with_template", "forward_to", "forward_as_attachment", "redirect_to"))
        if self.chk_allow_print.get_active():
            allow.add("print_message")
        if self.chk_allow_del.get_active():
            allow.add("delete_forever")
        return allow

    def _confirm_and_apply(self) -> None:
        chosen = self._chosen_rules()
        if not chosen:
            announce(self, "Check at least one rule first.", True)
            return
        if self.last_report is None or not self.last_report.preview:
            confirm(
                self,
                "Apply rules without previewing first?",
                f"Apply {len(chosen)} selected rule(s) to '{self._target_folder}' now?",
                "_Run Preview Instead",
                "_Apply Now",
                lambda: self._start_run(preview=False),
            )
            return
        rep = self.last_report
        confirm(
            self,
            f"Apply {rep.actions_planned} planned action(s) to {rep.messages_matched} message(s)?",
            rep.summary_text(),
            "_Cancel",
            "_Apply Rules",
            lambda: self._start_run(preview=False),
        )

    def _start_run(self, preview: bool, only_messages: list[Message] | None = None) -> None:
        chosen = self._chosen_rules()
        if not chosen:
            self.summary_lbl.set_text("Select at least one rule to run.")
            announce(self, "Select at least one rule to run.", True)
            return
        acct = self._account()
        sess = self.main_win.sessions.get(acct.id)
        if sess is None:
            return

        self.cancel_event = threading.Event()
        self.preview_btn.set_sensitive(False)
        self.apply_btn.set_sensitive(False)
        self.cancel_run_btn.set_sensitive(True)
        mode_word = "Previewing" if preview else "Applying"
        self._progress_state = f"{mode_word} {len(chosen)} rule(s) on {self._target_folder}…"
        self.summary_lbl.set_text(self._progress_state)
        announce(self, self._progress_state)

        sel_msgs = only_messages if only_messages is not None else (
            self.selected_messages if self.chk_sel_only.get_active() else None
        )
        read_f = self.read_choices[self.read_dd.get_selected()][0]
        since_d = self.since_entry.get_text().strip()
        before_d = self.before_entry.get_text().strip()
        inc_sub = self.chk_subfolders.get_active()
        allow_d = self._dangerous_allowset()
        exp_rev = dict(self.last_preview_revisions) if not preview else None

        # Avoid Braille spam: update internal status string only; announce once on completion!
        def _progress(idx: int, total: int):
            self._progress_state = f"{mode_word} message {idx} of {total}…"

        fn = sess.run_manual_rules if preview else sess.apply_manual_rules
        sess.submit(
            lambda: fn(
                selected_rules=chosen,
                target_folder=self._target_folder,
                include_subfolders=inc_sub,
                read_filter=read_f,
                since_date=since_d,
                before_date=before_d,
                selected_messages=sel_msgs,
                preview=preview,
                allow_dangerous=allow_d,
                expected_revisions=exp_rev,
                cancel_event=self.cancel_event,
                progress_cb=_progress,
            ),
            on_done=lambda rep: self._finished_run(acct, chosen, rep),
            on_error=self._failed_run,
        )

    def _cancel_run(self, *_) -> None:
        if self.cancel_event is not None:
            self.cancel_event.set()
            announce(self, "Cancelling after current message…")

    def _failed_run(self, err: Exception) -> None:
        self.preview_btn.set_sensitive(True)
        self.apply_btn.set_sensitive(True)
        self.cancel_run_btn.set_sensitive(False)
        txt = f"Rule run failed: {err}"
        self._progress_state = txt
        self.summary_lbl.set_text(txt)
        announce(self, txt, True)

    def _finished_run(self, acct: Account, chosen: list[Rule], rep: rule_engine.ManualRunReport) -> None:
        self.preview_btn.set_sensitive(True)
        self.apply_btn.set_sensitive(True)
        self.cancel_run_btn.set_sensitive(False)
        self.last_report = rep
        if rep.preview:
            self.last_preview_revisions = {r.id: r.revision for r in chosen}

        self.retry_btn.set_sensitive(bool(rep.failed_items))
        self.undo_btn.set_sensitive(bool(rep.undo_records) and not rep.preview)

        summary = rep.summary_text()
        self._progress_state = summary
        self.summary_lbl.set_text(summary)
        announce(self, summary, bool(rep.stale_warning or rep.messages_failed))

        self.results_list.remove_all()
        for item in rep.items:
            if not item.plan.matched_rules and not item.plan.pending_deferral and len(rep.items) > 50:
                continue
            row = Gtk.ListBoxRow()
            row.run_item = item
            m = item.message
            matched_names = ", ".join(e.rule_name for e in item.plan.matched_rules) or (
                "Pending missing data" if item.plan.pending_deferral else "No match"
            )
            acts = ", ".join(describe_action(pa.action) for pa in item.plan.planned_actions) or "no actions"
            lbl = f"[{m.folder}] {m.sender} — {m.subject or '(no subject)'} -> {matched_names} ({acts})"
            row.set_child(Gtk.Label(label=lbl, xalign=0, ellipsize=3, margin_start=6, margin_top=2, margin_bottom=2))
            set_label(row, lbl)
            self.results_list.append(row)

        if self.results_list.get_row_at_index(0):
            self.results_list.select_row(self.results_list.get_row_at_index(0))
        else:
            self.detail_view.get_buffer().set_text(summary)

        if not rep.preview:
            _refresh_main_if_needed(self.main_win, acct.id)

    def _show_item_detail(self, _lb, row) -> None:
        if row is None:
            return
        item: rule_engine.ManualRunItem = row.run_item
        self.detail_view.get_buffer().set_text(_format_plan_explanation(item.plan, item.executed))

    def _retry_failed(self, *_) -> None:
        if not self.last_report or not self.last_report.failed_items:
            return
        retry_msgs = [it.message for it in self.last_report.failed_items]
        self._start_run(preview=False, only_messages=retry_msgs)

    def _undo_last(self, *_) -> None:
        if not self.last_report or not self.last_report.undo_records:
            return
        records = list(self.last_report.undo_records)
        acct = self._account()
        sess = self.main_win.sessions.get(acct.id)
        if sess is None:
            return
        self.undo_btn.set_sensitive(False)

        def _done(res: tuple[int, list[str]]):
            undone, errs = res
            msg = f"Reverted {undone} reversible action(s)." + (f" Warnings: {'; '.join(errs)}" if errs else "")
            self.summary_lbl.set_text(msg)
            announce(self, msg, bool(errs))
            _refresh_main_if_needed(self.main_win, acct.id)

        sess.submit(sess.undo_manual_rules, records, on_done=_done, on_error=self._failed_run)


def _format_eval_tree(node: EvalNode | None, indent: int = 2) -> list[str]:
    if node is None:
        return []
    pad = "  " * indent
    lines = [f"{pad}• [{node.result.value.upper()}] {node.summary} — {node.reason}"]
    for ch in node.children:
        lines.extend(_format_eval_tree(ch, indent + 1))
    return lines


def _format_plan_explanation(plan: rule_engine.MessageRulePlan,
                             executed: rule_engine.ExecutionOutcome | None = None) -> str:
    m = plan.message
    lines = [
        f"Message: {m.sender} — {m.subject or '(no subject)'} (Folder: {m.folder}, UID: {m.uid})",
        f"Final destination folder: {plan.final_folder or '(permanently deleted)'}",
    ]
    if plan.unavailable_data:
        lines.append(f"Unavailable data: {', '.join(sorted(plan.unavailable_data))}")
    lines.append("\nRule-by-rule evaluation:")
    for idx, ev in enumerate(plan.evaluations, 1):
        lines.append(f"  {idx}. {ev.rule_name}: {ev.status.upper()} — {ev.explanation}")
        lines.extend(_format_eval_tree(ev.condition_eval, 2))
        if ev.exception_eval and not (ev.exception_eval.summary == "No criteria"):
            lines.append("    Exceptions:")
            lines.extend(_format_eval_tree(ev.exception_eval, 3))
    if plan.planned_actions:
        lines.append("\nPlanned actions in sequence:")
        for idx, pa in enumerate(plan.planned_actions, 1):
            lines.append(f"  {idx}. [{pa.rule_name}] {describe_action(pa.action)}")
    if plan.skipped_conflicts:
        lines.append("\nSkipped or conflicting actions:")
        for sc in plan.skipped_conflicts:
            lines.append(f"  • {sc}")
    if executed is not None:
        lines.append(
            f"\nExecution result: {executed.actions_succeeded} succeeded, "
            f"{executed.actions_skipped} skipped, {executed.actions_failed} failed, "
            f"{executed.actions_uncertain} uncertain."
        )
        for err in executed.errors:
            lines.append(f"  Error: {err}")
    return "\n".join(lines)


class ExplainRulesWindow(Gtk.Window):
    """Explain Rules for This Message: shows recorded execution history + live dry-run trace."""

    def __init__(self, main_win, message: Message, custom_plan: rule_engine.MessageRulePlan | None = None,
                 custom_title: str = ""):
        super().__init__(title=custom_title or f"Explain Rules — {message.subject or '(no subject)'}",
                         default_width=760, default_height=580)
        standalone_window(self, main_win)
        self.main_win = main_win
        acct = main_win.cfg.account(message.account_id) or main_win.account or main_win.cfg.accounts[0]

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(box)

        view = Gtk.TextView(editable=False, cursor_visible=True, wrap_mode=Gtk.WrapMode.WORD,
                            left_margin=10, right_margin=10, top_margin=8, bottom_margin=8)
        set_label(view, "Rule explanation and recorded history for this message")
        box.append(Gtk.ScrolledWindow(child=view, vexpand=True))

        close_b = Gtk.Button(label="_Close", use_underline=True, halign=Gtk.Align.END)
        close_b.connect("clicked", lambda *_: self.close())
        box.append(close_b)

        folders = _folders_for_account(main_win, acct.id)
        if custom_plan is not None:
            view.get_buffer().set_text("Draft Rule Dry-Run Preview (zero side effects):\n\n"
                                       + _format_plan_explanation(custom_plan))
        else:
            recorded, plan = rule_engine.explain_message_rules(
                account=acct,
                message=message,
                rules_cfg=main_win.app.rules_cfg,
                rules_state=main_win.app.rules_state,
                cache_store=main_win.store,
                folders=folders,
            )
            hist_lines = ["=== 1. Recorded Rule Execution History for This Message ==="]
            if not recorded:
                hist_lines.append("No automatic or manual rule executions have been recorded locally for this message.")
            else:
                for h in recorded:
                    when = threads.friendly_date(h["ts"])
                    hist_lines.append(
                        f"• {when} — Rule '{h['rule_name']}' [{h['outcome']}]: "
                        f"{h['actions_summary'] or h['explanation']}"
                    )
            hist_lines.append("\n=== 2. What Today's Rules Would Do (Dry-Run Preview) ===")
            hist_lines.append(_format_plan_explanation(plan))
            view.get_buffer().set_text("\n".join(hist_lines))

        _bind_escape(self)
        view.grab_focus()


# =============================================================================================
# Import, Export, Searchable Activity History, New Item Alerts, and Outbox (Sections 6, 11)
# =============================================================================================

class ExportRulesWindow(Gtk.Window):
    def __init__(self, parent: Gtk.Window, main_win, rules_to_export: list[Rule]):
        super().__init__(title="Export Mail Rules (JSON)", default_width=600, default_height=420)
        standalone_window(self, parent)
        self.main_win = main_win
        self.bundle = rule_engine.export_rules_json(
            rules_to_export,
            main_win.app.rules_cfg.templates,
            main_win.app.rules_cfg.groups,
        )

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(box)

        warn_lines = [
            f"Ready to export {self.bundle.rule_count} rule(s) as versioned UTF-8 JSON.",
            "No passwords, OAuth tokens, message bodies, or activity history are included.",
        ]
        if self.bundle.personal_addresses:
            warn_lines.append("Privacy notice — personal email addresses referenced in these rules: "
                              + ", ".join(self.bundle.personal_addresses[:12]))
        if self.bundle.template_names:
            warn_lines.append("Included reply templates: " + ", ".join(self.bundle.template_names))

        info = Gtk.TextView(editable=False, cursor_visible=True, wrap_mode=Gtk.WrapMode.WORD)
        set_label(info, "Export summary and privacy notice")
        info.get_buffer().set_text("\n\n".join(warn_lines))
        box.append(Gtk.ScrolledWindow(child=info, vexpand=True))

        btns = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        cancel = Gtk.Button(label="_Cancel", use_underline=True)
        cancel.connect("clicked", lambda *_: self.close())
        save_b = Gtk.Button(label="_Save JSON File…", use_underline=True)
        save_b.add_css_class("suggested-action")
        save_b.connect("clicked", self._save_file)
        btns.append(cancel)
        btns.append(save_b)
        box.append(btns)
        _bind_escape(self)
        save_b.grab_focus()

    def _save_file(self, *_) -> None:
        dlg = Gtk.FileDialog(title="Export Mail Rules", initial_name="postroom-rules.json")

        def _done(d, res):
            try:
                f = d.save_finish(res)
            except GLib.Error as e:
                if not dismissed(e):
                    announce(self, f"Export failed: {e.message}", True)
                return
            if (f.get_basename() or "").lower().endswith(".rwz"):
                announce(self, "Postroom exports UTF-8 JSON (.json), never renamed to binary Outlook .rwz.", True)
                return
            try:
                f.replace_contents(self.bundle.json_text.encode("utf-8"), None, False,
                                   Gio.FileCreateFlags.REPLACE_DESTINATION, None)
            except GLib.Error as e:
                announce(self, f"Could not write export file: {e.message}", True)
                return
            self.main_win.say(f"Exported {self.bundle.rule_count} rule(s).")
            self.close()

        dlg.save(self, None, _done)


class ImportRulesWindow(Gtk.Window):
    def __init__(self, parent: Gtk.Window, main_win, target_account: Account,
                 on_imported: Callable[[], None]):
        super().__init__(title="Import Mail Rules", default_width=680, default_height=520)
        standalone_window(self, parent)
        self.main_win = main_win
        self.accounts = list(main_win.cfg.accounts)
        self.on_imported = on_imported
        self.preview: rule_engine.ImportPreview | None = None

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(box)

        row1 = Gtk.Box(spacing=8)
        self.acct_dd = dropdown([f"{a.name} <{a.email}>" for a in self.accounts])
        set_label(self.acct_dd, "Target account for imported rules")
        a_idx = next((i for i, a in enumerate(self.accounts) if a.id == target_account.id), 0)
        self.acct_dd.set_selected(a_idx)
        choose_f = Gtk.Button(label="_Choose JSON (or inspect .rwz) File…", use_underline=True)
        choose_f.connect("clicked", self._choose_file)
        row1.append(Gtk.Label(label="Target account:"))
        row1.append(self.acct_dd)
        row1.append(choose_f)
        box.append(row1)

        self.mode_choices = [
            ("append", "Append imported rules (rename duplicates, keep disabled for review)"),
            ("skip_duplicates", "Append new rules and skip duplicate rule names"),
            ("replace", "Replace existing rules in this account (saves automatic backup first)"),
        ]
        self.mode_dd = dropdown([lbl for _, lbl in self.mode_choices])
        set_label(self.mode_dd, "Import conflict handling mode")
        box.append(self.mode_dd)

        self.preview_view = Gtk.TextView(editable=False, cursor_visible=True, wrap_mode=Gtk.WrapMode.WORD)
        set_label(self.preview_view, "Import validation and resource mapping preview")
        self.preview_view.get_buffer().set_text(
            "Choose a Postroom UTF-8 JSON rule file to preview account mappings, duplicates, and missing folders.\n"
            "All imported rules remain disabled until you review and enable them."
        )
        box.append(Gtk.ScrolledWindow(child=self.preview_view, vexpand=True))

        btns = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        cancel = Gtk.Button(label="_Cancel", use_underline=True)
        cancel.connect("clicked", lambda *_: self.close())
        self.import_btn = Gtk.Button(label="_Import Disabled Rules", use_underline=True, sensitive=False)
        self.import_btn.add_css_class("suggested-action")
        self.import_btn.connect("clicked", self._commit)
        btns.append(cancel)
        btns.append(self.import_btn)
        box.append(btns)
        _bind_escape(self)
        choose_f.grab_focus()

    def _target_account(self) -> Account:
        return self.accounts[self.acct_dd.get_selected()]

    def _choose_file(self, *_) -> None:
        dlg = Gtk.FileDialog(title="Choose Rules JSON File")

        def _done(d, res):
            try:
                f = d.open_finish(res)
                _ok, raw, _etag = f.load_contents(None)
            except GLib.Error as e:
                if not dismissed(e):
                    announce(self, f"Could not read file: {e.message}", True)
                return
            acct = self._target_account()
            try:
                prev = rule_engine.preview_import_data(
                    bytes(raw),
                    filename=f.get_basename() or "",
                    target_account=acct,
                    target_folders=_folders_for_account(self.main_win, acct.id),
                    existing_rules=self.main_win.app.rules_cfg.rules,
                    existing_templates=self.main_win.app.rules_cfg.templates,
                    existing_groups=self.main_win.app.rules_cfg.groups,
                )
            except ValueError as ve:
                self.preview = None
                self.import_btn.set_sensitive(False)
                self.preview_view.get_buffer().set_text(f"Import rejected: {ve}")
                announce(self, f"Import rejected: {ve}", True)
                return

            self.preview = prev
            if prev.is_rwz:
                self.import_btn.set_sensitive(False)
                self.preview_view.get_buffer().set_text(prev.rwz_message)
                announce(self, "Classic Outlook binary .rwz detected. Displaying manual migration checklist.", True)
                return

            self.import_btn.set_sensitive(bool(prev.rules))
            lines = [
                f"Validated {len(prev.rules)} rule(s), {len(prev.templates)} template(s), "
                f"{len(prev.groups)} contact group(s) for {acct.name}.",
                "Safety: All imported rules will be saved DISABLED pending your review.",
            ]
            if prev.duplicate_names:
                lines.append("Duplicate rule names detected: " + ", ".join(prev.duplicate_names))
            if prev.unresolved_warnings:
                lines.append("Unresolved references (marked Needs Repair):\n• " + "\n• ".join(prev.unresolved_warnings))
            if prev.unsupported_warnings:
                lines.append("Preserved unsupported/legacy items:\n• " + "\n• ".join(prev.unsupported_warnings))
            self.preview_view.get_buffer().set_text("\n\n".join(lines))
            announce(self, f"Preview ready: {len(prev.rules)} rules validated.")

        dlg.open(self, None, _done)

    def _commit(self, *_) -> None:
        if not self.preview or self.preview.is_rwz:
            return
        mode = self.mode_choices[self.mode_dd.get_selected()][0]
        acct = self._target_account()

        def _do():
            added, backup = rule_engine.commit_imported_rules(
                self.preview, self.main_win.app.rules_cfg,
                target_account_id=acct.id, mode=mode,
            )
            self.close()
            self.on_imported()
            b_note = f" Backup saved to {backup.name}." if backup else ""
            self.main_win.say(f"Imported {added} disabled rule(s) into {acct.name}.{b_note}")

        if mode == "replace":
            confirm(
                self,
                f"Replace all rules in {acct.name}?",
                "Existing rules in this account will be backed up and replaced by the imported rules (disabled).",
                "_Cancel", "_Backup and Replace", _do,
            )
        else:
            _do()


class RuleHistoryWindow(Gtk.Window):
    """Searchable, bounded, redacted local Rule Activity History."""

    def __init__(self, parent: Gtk.Window, main_win, initial_account: Account | None = None):
        super().__init__(title="Rule Activity History", default_width=820, default_height=560)
        standalone_window(self, parent)
        self.main_win = main_win
        self.rules_state = main_win.app.rules_state
        self.accounts = list(main_win.cfg.accounts)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(box)

        bar = Gtk.Box(spacing=8)
        self.acct_choices = [("", "All accounts")] + [(a.id, a.name) for a in self.accounts]
        self.acct_dd = dropdown([lbl for _, lbl in self.acct_choices])
        set_label(self.acct_dd, "Filter history by account")
        if initial_account:
            idx = next((i for i, (aid, _) in enumerate(self.acct_choices) if aid == initial_account.id), 0)
            self.acct_dd.set_selected(idx)

        self.outcome_choices = [("", "All outcomes"), ("matched", "Matched"), ("scheduled", "Scheduled"),
                                ("pending", "Pending"), ("failed", "Failed"), ("uncertain", "Uncertain")]
        self.outcome_dd = dropdown([lbl for _, lbl in self.outcome_choices])
        set_label(self.outcome_dd, "Filter history by outcome")

        self.search_entry = Gtk.SearchEntry(hexpand=True, placeholder_text="Search by rule, message, or explanation")
        set_label(self.search_entry, "Search activity history")

        clear_btn = Gtk.Button(label="C_lear History…", use_underline=True)
        clear_btn.connect("clicked", self._confirm_clear)
        for w in (self.acct_dd, self.outcome_dd, self.search_entry, clear_btn):
            bar.append(w)
        box.append(bar)

        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        set_label(self.listbox, "Rule execution history entries")
        self.listbox.connect("row-selected", self._show_detail)
        box.append(Gtk.ScrolledWindow(child=self.listbox, vexpand=True))

        self.detail_view = Gtk.TextView(editable=False, cursor_visible=True, wrap_mode=Gtk.WrapMode.WORD)
        set_label(self.detail_view, "Selected history entry details")
        box.append(Gtk.ScrolledWindow(child=self.detail_view, min_content_height=100))

        btns = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        open_mgr = Gtk.Button(label="Open _Rules Manager…", use_underline=True)
        open_mgr.connect("clicked", lambda *_: self.main_win.open_manage_rules())
        close_b = Gtk.Button(label="_Close", use_underline=True)
        close_b.connect("clicked", lambda *_: self.close())
        btns.append(open_mgr)
        btns.append(close_b)
        box.append(btns)

        self.acct_dd.connect("notify::selected", lambda *_: self._refresh())
        self.outcome_dd.connect("notify::selected", lambda *_: self._refresh())
        self.search_entry.connect("search-changed", lambda *_: self._refresh())
        _bind_escape(self)
        self._refresh()
        self.search_entry.grab_focus()

    def _refresh(self) -> None:
        aid = self.acct_choices[self.acct_dd.get_selected()][0]
        out = self.outcome_choices[self.outcome_dd.get_selected()][0]
        q = self.search_entry.get_text().strip()
        entries = self.rules_state.search_history(account=aid, outcome=out, query=q, limit=300)
        self.listbox.remove_all()
        for e in entries:
            row = Gtk.ListBoxRow()
            row.entry = e
            when = threads.friendly_date(e["ts"])
            txt = f"{when} — [{e['outcome']}] {e['rule_name']} — {e['message_label']}"
            row.set_child(Gtk.Label(label=txt, xalign=0, ellipsize=3, margin_start=6, margin_top=2, margin_bottom=2))
            set_label(row, txt)
            self.listbox.append(row)
        if self.listbox.get_row_at_index(0):
            self.listbox.select_row(self.listbox.get_row_at_index(0))
        else:
            self.detail_view.get_buffer().set_text(
                "No local rule activity recorded matching this filter.\n"
                "(Note: Server-executed rules run on the mail provider without local execution telemetry.)"
            )

    def _show_detail(self, _lb, row) -> None:
        if row is None:
            return
        e = row.entry
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(e["ts"]))
        lines = [
            f"Time: {when}",
            f"Rule: {e['rule_name']} ({e['direction']})",
            f"Folder: {e['folder']}, UID: {e['uid']}",
            f"Message (redacted): {e['message_label']}",
            f"Outcome: {e['outcome']}",
            f"Actions: {e['actions_summary'] or '(none)'}",
            f"Explanation: {e['explanation']}",
        ]
        self.detail_view.get_buffer().set_text("\n".join(lines))

    def _confirm_clear(self, *_) -> None:
        aid = self.acct_choices[self.acct_dd.get_selected()][0]
        confirm(
            self,
            "Clear rule activity history?",
            "Remove recorded local rule execution logs?",
            "_Cancel", "_Clear History",
            lambda: (self.rules_state.clear_history(aid), self._refresh(), announce(self, "Cleared rule history.")),
        )


class NewItemAlertsWindow(Gtk.Window):
    """Keyboard-operable New Item Alerts window for reviewing, opening, dismissing, and clearing alerts."""

    def __init__(self, main_win):
        super().__init__(title="New Item Alerts", default_width=700, default_height=460)
        standalone_window(self, main_win)
        self.main_win = main_win
        self.rules_state = main_win.app.rules_state

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(box)

        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        set_label(self.listbox, "New Item Alerts")
        self.listbox.connect("row-activated", lambda *_: self._open_selected())
        box.append(Gtk.ScrolledWindow(child=self.listbox, vexpand=True))

        btns = Gtk.Box(spacing=8)
        for lbl_b, fn in (
            ("_Open Message", self._open_selected),
            ("_Dismiss Alert", self._dismiss_selected),
            ("C_lear All Alerts", self._clear_all),
            ("_Close", lambda *_: self.close()),
        ):
            b = Gtk.Button(label=lbl_b, use_underline=True)
            b.connect("clicked", fn)
            btns.append(b)
        box.append(btns)

        _bind_escape(self)
        self._refresh()
        if self.listbox.get_row_at_index(0):
            self.listbox.get_row_at_index(0).grab_focus()

    def _refresh(self) -> None:
        self.listbox.remove_all()
        alerts = self.rules_state.list_alerts(include_dismissed=False)
        for a in alerts:
            row = Gtk.ListBoxRow()
            row.alert = a
            when = threads.friendly_date(a["created_ts"])
            txt = (f"{a['alert_text']} — {a['account_name']}: From {a['sender']}, "
                   f"Subject: {a['subject']} ({when}, Rule: {a['rule_name']})")
            row.set_child(Gtk.Label(label=txt, xalign=0, wrap=True, margin_start=6, margin_top=3, margin_bottom=3))
            set_label(row, txt)
            self.listbox.append(row)
        if self.listbox.get_row_at_index(0):
            self.listbox.select_row(self.listbox.get_row_at_index(0))
        else:
            row = Gtk.ListBoxRow(selectable=False)
            row.alert = None
            row.set_child(Gtk.Label(label="No active New Item Alerts.", xalign=0, margin_start=6))
            set_label(row, "No active New Item Alerts.")
            self.listbox.append(row)

    def _open_selected(self, *_) -> None:
        row = self.listbox.get_selected_row()
        if row is None or not getattr(row, "alert", None):
            return
        a = row.alert
        self.close()
        self.main_win.open_message(a["account"], a["folder"], a["uid"], a["uidvalidity"] or None)

    def _dismiss_selected(self, *_) -> None:
        row = self.listbox.get_selected_row()
        if row is None or not getattr(row, "alert", None):
            return
        idx = row.get_index()
        self.rules_state.dismiss_alert(row.alert["id"])
        self._refresh()
        nxt = self.listbox.get_row_at_index(min(idx, 50))
        if nxt:
            nxt.grab_focus()
        announce(self, "Alert dismissed.")

    def _clear_all(self, *_) -> None:
        self.rules_state.clear_alerts()
        self._refresh()
        announce(self, "Cleared all New Item Alerts.")


class OutboxWindow(Gtk.Window):
    """Accessible Outbox window for delayed outgoing messages: Edit, Send Now, and Cancel Send."""

    def __init__(self, main_win):
        super().__init__(title="Outbox — Scheduled Outgoing Messages", default_width=740, default_height=460)
        standalone_window(self, main_win)
        self.main_win = main_win
        self.rules_state = main_win.app.rules_state
        self.drafts = main_win.app.drafts

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        self.set_child(box)

        box.append(Gtk.Label(
            label="Execution location: Local Outbox on this computer. Postroom must be running to send "
                  "scheduled messages when their due time arrives.",
            wrap=True, xalign=0,
        ))

        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        set_label(self.listbox, "Scheduled Outbox messages")
        box.append(Gtk.ScrolledWindow(child=self.listbox, vexpand=True))

        self.status = Gtk.Label(wrap=True, xalign=0)
        box.append(self.status)

        btns = Gtk.Box(spacing=8)
        for lbl_b, fn in (
            ("_Edit Message…", self._edit_selected),
            ("_Send Now", self._send_now),
            ("_Cancel Send (Keep as Draft)", self._cancel_send),
            ("R_efresh", lambda *_: self._refresh()),
            ("Cl_ose", lambda *_: self.close()),
        ):
            b = Gtk.Button(label=lbl_b, use_underline=True)
            b.connect("clicked", fn)
            btns.append(b)
        box.append(btns)

        _bind_escape(self)
        self._refresh()
        if self.listbox.get_row_at_index(0):
            self.listbox.get_row_at_index(0).grab_focus()

    def _refresh(self) -> None:
        self.listbox.remove_all()
        items = self.rules_state.list_outbox()
        for item in items:
            did = item["draft_id"]
            try:
                acct_id, draft, _cur = self.drafts.load(did)
            except KeyError:
                self.rules_state.remove_outbox(did)
                continue
            acct = self.main_win.cfg.account(acct_id)
            aname = acct.name if acct else "Removed account"
            due_str = time.strftime("%Y-%m-%d %-I:%M:%S %p", time.localtime(item["due_ts"]))
            err = f" — Error: {item['last_error']}" if item["last_error"] else ""
            txt = (f"[{item['status'].upper()}] Due {due_str} (Local, app must run) — "
                   f"{aname}: To {draft.to}, Subject: {draft.subject or '(no subject)'}{err}")
            row = Gtk.ListBoxRow()
            row.outbox_item = item
            row.draft = draft
            row.account = acct
            row.set_child(Gtk.Label(label=txt, xalign=0, wrap=True, margin_start=6, margin_top=3, margin_bottom=3))
            set_label(row, txt)
            self.listbox.append(row)
        if self.listbox.get_row_at_index(0):
            self.listbox.select_row(self.listbox.get_row_at_index(0))
        else:
            row = Gtk.ListBoxRow(selectable=False)
            row.outbox_item = None
            row.set_child(Gtk.Label(label="Outbox is empty.", xalign=0, margin_start=6))
            set_label(row, "Outbox is empty.")
            self.listbox.append(row)

    def _selected(self):
        row = self.listbox.get_selected_row()
        if row is None or not getattr(row, "outbox_item", None):
            return None
        return row.outbox_item, row.draft, row.account

    def _edit_selected(self, *_) -> None:
        sel = self._selected()
        if not sel:
            return
        item, draft, acct = sel
        if item["status"] == "sending":
            announce(self, "This message is currently transmitting.", True)
            return
        # Pause scheduled auto-send while open in composer; preserve original due time so
        # editing and resubmitting neither duplicates rule recipients nor re-delays forever!
        self.rules_state.remove_outbox(draft.id)
        draft.delivery_state = "draft"
        self.drafts.save(acct.id if acct else item["account"], draft, 0)
        self.close()
        self.main_win._open_compose(draft, acct, outbox_original_due=item["original_due_ts"])

    def _cancel_send(self, *_) -> None:
        sel = self._selected()
        if not sel:
            return
        item, draft, acct = sel
        if item["status"] == "sending":
            announce(self, "This message is currently transmitting.", True)
            return
        self.rules_state.remove_outbox(draft.id)
        draft.delivery_state = "draft"
        self.drafts.save(acct.id if acct else item["account"], draft, 0)
        self._refresh()
        msg = f"Cancelled scheduled send for '{draft.subject or '(no subject)'}'. Kept in Saved Drafts."
        self.status.set_text(msg)
        announce(self, msg)

    def _send_now(self, *_) -> None:
        sel = self._selected()
        if not sel:
            return
        item, draft, _acct = sel
        if item["status"] == "uncertain":
            confirm(
                self, "Retry uncertain Outbox send?",
                "Earlier delivery could not be confirmed. Check Sent before retrying to avoid duplicates.",
                "_Cancel", "_Send Now Anyway",
                lambda: self._force_dispatch(item["draft_id"]),
            )
            return
        self._force_dispatch(item["draft_id"])

    def _force_dispatch(self, draft_id: str) -> None:
        self.rules_state.update_outbox_status(draft_id, "scheduled", "")
        self.main_win.dispatch_due_outbox(force_draft_id=draft_id)
        GLib.timeout_add(400, lambda: (self._refresh(), False)[1])
        announce(self, "Sending message from Outbox now…")
