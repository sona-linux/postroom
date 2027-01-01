"""The main window: accounts and folders on the left, messages and the reading pane on the right."""
from __future__ import annotations

import logging
import time

import gi
from gi.repository import Gdk, Gio, GLib, GObject, Gtk

try:
    gi.require_version("WebKit", "6.0")
    from gi.repository import WebKit
except (ImportError, ValueError):
    WebKit = None

from .. import autostart, credentials, folder_tree, mime, passwords, sounds, threads, webkit_sandbox
from ..config import APP_NAME, Account, cache_dir
from ..folder_tree import FolderNode
from ..models import Folder, Message
from .. import session
from ..session import AccountSession
from .common import (TypeAhead, announce, close_on_alt_f4, dismissed, focus_list, focus_within,
                     label_menu_items, mods, select_and_focus, set_description, set_label)

log = logging.getLogger(__name__)

#: Why HTML view is not offered, in words to say; None while WebKit is there to use.
NO_HTML_VIEW = None if WebKit else "Install WebKitGTK 6.0 for HTML view."
if WebKit and webkit_sandbox.sandbox_fails():
    log.warning("WebKit's sandbox cannot start (%s fails): showing mail as text",
                webkit_sandbox.BWRAP)
    WebKit = None
    NO_HTML_VIEW = "WebKit's sandbox cannot start on this system."


def plain_error(e: Exception) -> str:
    """What to tell you about a failure. Postroom's own errors are already in plain
    words. Anything else is a mistake in Postroom: say so, and where the details are,
    instead of reading out Python's message."""
    from ..credentials import CredentialError
    from ..imap import ImapError
    from ..sending import SendError
    if isinstance(e, (ImapError, SendError, CredentialError)) and str(e):
        return str(e)
    if isinstance(e, OSError):   # saving a file, mostly: "Permission denied (/path)"
        if e.strerror:
            return e.strerror + (f" ({e.filename})." if e.filename else ".")
        from ..imap import network_problem
        return network_problem("the mail server", e)
    return ("Something went wrong inside Postroom, so what it was doing may not have "
            f"finished ({type(e).__name__}). The details are in postroom.log, in "
            f"{cache_dir()}.")


# -- list items ------------------------------------------------------------------------------
class FolderItem(GObject.Object):
    __gtype_name__ = "PostroomFolderItem"
    revision = GObject.Property(type=int, default=0)

    def __init__(self, node: FolderNode):
        super().__init__()
        self.node = node
        self.unread = 0
        self.total = 0

    @property
    def folder(self) -> Folder | None:
        return self.node.folder


class RowItem(GObject.Object):
    """A message-list row: a whole conversation, or one message (top level or inside one)."""
    __gtype_name__ = "PostroomRowItem"
    revision = GObject.Property(type=int, default=0)

    def __init__(self, messages: list[Message], is_child: bool = False, newest_first: bool = False):
        super().__init__()
        self.messages = messages    # always oldest first, whatever the order of the rows
        self.is_child = is_child
        self.newest_first = newest_first
        self._children: Gio.ListStore | None = None

    @property
    def is_thread(self) -> bool:
        return not self.is_child and len(self.messages) > 1

    @property
    def message(self) -> Message:
        """The message the reading pane shows for this row (a conversation's newest)."""
        return self.messages[-1]

    @property
    def unread(self) -> bool:
        return any(not m.seen for m in self.messages)

    def in_order(self) -> list[Message]:
        """A conversation's messages in the order its rows have."""
        return self.messages[::-1] if self.newest_first else self.messages

    def children(self) -> Gio.ListStore:
        if self._children is None:
            self._children = Gio.ListStore(item_type=RowItem)
            for m in self.in_order():
                self._children.append(RowItem([m], is_child=True))
        return self._children

    def bump(self):
        self.revision += 1


class FolderRow(Gtk.TreeExpander):
    def __init__(self):
        super().__init__()
        # The row itself takes focus, so the screen reader reads the row's label.
        self.set_can_focus(False)
        self.label = Gtk.Label(xalign=0)
        self.set_child(self.label)
        self.handlers: list = []


class MessageRow(Gtk.TreeExpander):
    def __init__(self):
        super().__init__()
        # The row itself takes focus, so the screen reader reads the row's label.
        self.set_can_focus(False)
        box = Gtk.Box(spacing=12)
        box.add_css_class("msg-row")
        self.sender = Gtk.Label(xalign=0, width_chars=24, max_width_chars=24, ellipsize=3)
        self.subject = Gtk.Label(xalign=0, hexpand=True, ellipsize=3)
        self.date = Gtk.Label(xalign=1, width_chars=16)
        self.date.add_css_class("dim")
        for w in (self.sender, self.subject, self.date):
            box.append(w)
        self.set_child(box)
        self.handlers: list = []


class MainWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title=APP_NAME)
        self.app = app
        self.cfg = app.cfg
        self.store = app.store
        self.sessions: dict[str, AccountSession] = {}
        self.composers = {}
        self._deferred_accounts = {}
        self._search = None
        self._search_generation = 0
        self._search_place = None
        self._loading_more = False
        self.account: Account | None = None
        self.folder: Folder | None = None
        self.tree: list[FolderNode] = []
        self.folder_items: dict[str, FolderItem] = {}
        self.messages: list[Message] = []
        self.items_by_msg: dict[tuple, list[RowItem]] = {}
        self.shown: tuple[Message, mime.ParsedMessage] | None = None
        self.shown_key: tuple | None = None
        self._populating = False
        self._show_timer = 0
        self._sync_timer = 0
        self._first_focus_done = False
        self._inbox_when_loaded: str | None = None
        self._failing: set[str] = set()   # accounts whose last check failed (see _quiet_error)
        #: A message to show once it is in the list: (account id, folder, uid), from a
        #: new-mail notification (open_message).
        self._open_target: tuple | None = None
        self._open_asked = 0.0
        self._read_when_loaded: tuple | None = None
        self._asking: set[str] = set()   # accounts being asked about the background check
        self._outbox_inflight: set[str] = set()
        session.unexpected_error = self._unexpected
        self.set_default_size(self.cfg.settings.window_width, self.cfg.settings.window_height)

        self._build_actions()
        self._build_ui()
        self._build_shortcuts()
        self.connect("close-request", self._on_close)
        self._clear_browser_pages()  # any left by a crash
        self._reload_accounts()
        GLib.timeout_add(1500, self._announce_drafts)
        if self.cfg.problem:
            GLib.timeout_add(2500, lambda: self.say(self.cfg.problem, important=True) or False)
        rules_cfg = getattr(self.app, "rules_cfg", None)
        if rules_cfg and rules_cfg.problem:
            GLib.timeout_add(2800, lambda: self.say(rules_cfg.problem, important=True) or False)
        GLib.timeout_add(3500, lambda: self._ask_about_background() or False)
        GLib.timeout_add_seconds(max(1, self.cfg.settings.check_minutes) * 60, self._periodic_check)
        GLib.timeout_add_seconds(5, self._periodic_outbox)

    # ===== construction =====================================================================
    def _build_ui(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_child(outer)
        self.menubar = Gtk.PopoverMenuBar.new_from_model(self.app.menubar_model)
        outer.append(self.menubar)

        hpaned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, position=260, vexpand=True,
                           shrink_start_child=False, shrink_end_child=False)
        outer.append(hpaned)

        # Left: accounts above folders.
        left = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL, position=130)
        hpaned.set_start_child(left)
        self.account_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        set_label(self.account_list, "Accounts")
        self.account_list.connect("row-selected", self._on_account_selected)
        self.account_list.connect("row-activated", self._on_account_activated)
        left.set_start_child(self._pane("Accounts", self.account_list))

        self.folder_root = Gio.ListStore(item_type=FolderItem)
        self.folder_model = Gtk.TreeListModel.new(self.folder_root, False, False,
                                                  self._folder_children)
        self.folder_sel = Gtk.SingleSelection(model=self.folder_model, autoselect=False)
        self.folder_sel.connect("notify::selected", self._on_folder_selected)
        f = Gtk.SignalListItemFactory()
        f.connect("setup", lambda _f, li: self._setup_row(li, FolderRow()))
        f.connect("bind", self._bind_folder)
        f.connect("unbind", self._unbind)
        self.folder_view = Gtk.ListView(model=self.folder_sel, factory=f,
                                    tab_behavior=Gtk.ListTabBehavior.ITEM)
        set_label(self.folder_view, "Folders")
        self.folder_typeahead = TypeAhead(self.folder_view, self.folder_sel,
                                          lambda row: row.get_item().node.name)
        self._keys(self.folder_view, self._folder_key)
        left.set_end_child(self._pane("Folders", self.folder_view))

        # Right: message list above reading pane.
        right = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL, position=330)
        hpaned.set_end_child(right)
        self.msg_root = Gio.ListStore(item_type=RowItem)
        self.msg_model = Gtk.TreeListModel.new(self.msg_root, False, False,
                                               lambda item: item.children() if item.is_thread else None)
        self.msg_sel = Gtk.SingleSelection(model=self.msg_model, autoselect=False)
        self.msg_sel.connect("notify::selected", self._on_message_selected)
        f = Gtk.SignalListItemFactory()
        f.connect("setup", lambda _f, li: self._setup_row(li, MessageRow()))
        f.connect("bind", self._bind_message)
        f.connect("unbind", self._unbind)
        self.msg_view = Gtk.ListView(model=self.msg_sel, factory=f,
                                    tab_behavior=Gtk.ListTabBehavior.ITEM)
        set_label(self.msg_view, "Messages")
        self.msg_view.connect("activate", self._open_selected)
        self.msg_typeahead = TypeAhead(self.msg_view, self.msg_sel,
                                       lambda row: row.get_item().message.sender)
        self._keys(self.msg_view, self._message_key)
        self.msg_empty = Gtk.Label(label="Loading…", selectable=True, vexpand=True)
        self._keys(self.msg_empty, self._message_key)
        self.msg_stack = Gtk.Stack()
        sw = Gtk.ScrolledWindow(child=self.msg_view, vexpand=True)
        self.msg_stack.add_named(sw, "list")
        self.msg_stack.add_named(self.msg_empty, "empty")
        self.msg_stack.set_visible_child_name("empty")
        self.msg_heading = Gtk.Label(label="Messages", xalign=0)
        self.msg_heading.add_css_class("pane-heading")
        msg_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        msg_box.append(self.msg_heading)
        msg_box.append(self.msg_stack)
        right.set_start_child(msg_box)
        self.msg_menu = Gtk.PopoverMenu.new_from_model(self.app.message_menu_model)
        self.msg_menu.set_parent(self.msg_view)
        self.msg_menu.set_has_arrow(False)
        label_menu_items(self.menubar)
        label_menu_items(self.msg_menu)

        # Reading pane: attachments (when any), then the message as text.
        reading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        set_label(reading, "Message")
        self.reading_pane = reading
        self.att_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, visible=False)
        att_head = Gtk.Label(label="Attachments", xalign=0)
        att_head.add_css_class("pane-heading")
        self.att_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        set_label(self.att_list, "Attachments")
        self.att_list.connect("row-activated", self._save_attachment)
        self.att_box.append(att_head)
        self.att_box.append(self.att_list)
        reading.append(self.att_box)
        self.body = Gtk.TextView(editable=False, cursor_visible=True, wrap_mode=Gtk.WrapMode.WORD_CHAR,
                                 left_margin=12, right_margin=12, top_margin=8, bottom_margin=8,
                                 monospace=False)
        set_label(self.body, "Message")
        self._keys(self.body, self._reading_key)
        self._keys(self.att_list, self._reading_key)
        self.reader = Gtk.Stack(vexpand=True)
        set_label(self.reader, "Message")
        self.reader.add_named(Gtk.ScrolledWindow(child=self.body), "text")
        self.web = None
        self._web_open = False
        reading.append(self.reader)
        right.set_end_child(reading)
        fc = Gtk.EventControllerFocus()
        fc.connect("enter", lambda *_: self._opened())
        reading.add_controller(fc)

        self.status = Gtk.Label(xalign=0, selectable=True)
        self.status.add_css_class("statusbar")
        set_label(self.status, "Status")
        # Like QuickMail, the status bar is reached with Ctrl+9 or F6, not Tab: it only takes
        # focus while you are on it.
        self.status.set_focusable(False)
        leave = Gtk.EventControllerFocus()
        leave.connect("leave", lambda *_: self.status.set_focusable(False))
        self.status.add_controller(leave)
        outer.append(self.status)

    @staticmethod
    def _setup_row(li: Gtk.ListItem, child: Gtk.Widget):
        # Focus goes to the row, which carries the label the screen reader speaks.
        li.set_focusable(True)
        li.set_child(child)

    def _pane(self, title: str, child: Gtk.Widget) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        head = Gtk.Label(label=title, xalign=0)
        head.add_css_class("pane-heading")
        box.append(head)
        box.append(Gtk.ScrolledWindow(child=child, vexpand=True))
        return box

    def _keys(self, widget, handler):
        kc = Gtk.EventControllerKey()
        kc.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        kc.connect("key-pressed", lambda _c, kv, _code, state: handler(kv, state))
        widget.add_controller(kc)

    def _build_actions(self):
        simple = {
            "compose": self.compose_new, "saved-drafts": self.show_drafts,
            "local-sent": self.show_local_sent,
            "search": self.show_search, "clear-search": self.clear_search, "load-older": self.load_older, "reply": lambda: self.reply(False),
            "reply-all": lambda: self.reply(True), "forward": self.forward,
            "delete": self.delete_selected, "archive": self.archive_selected,
            "move": self.move_selected, "mark-read": lambda: self.mark_selected(True),
            "mark-unread": lambda: self.mark_selected(False), "toggle-star": self.toggle_star,
            "refresh": self.refresh, "next-unread": lambda: self.jump_unread(1),
            "prev-unread": lambda: self.jump_unread(-1), "links": self.show_links,
            "open-in-browser": self.open_in_browser,
            "next-pane": lambda: self.cycle_pane(1), "prev-pane": lambda: self.cycle_pane(-1),
            "focus-accounts": self.focus_accounts, "focus-folders": self.focus_folders,
            "focus-messages": self.focus_messages, "focus-status": self.focus_status,
            "focus-attachments": self.focus_attachments, "go-inbox": self.go_inbox,
            "add-account": self.add_account, "update-contacts": self.update_contacts,
            "edit-account": self.edit_account, "remove-account": self.remove_account,
            "shortcuts": self.show_shortcuts, "context-menu": self.popup_message_menu,
            "create-rule": self.create_rule_from_selected,
            "always-move-sender": lambda: self.quick_always_move(True),
            "always-move-recipient": lambda: self.quick_always_move(False),
            "explain-rules": self.explain_rules_for_selected,
            "run-rules-now": self.open_run_rules_now,
            "manage-rules": self.open_manage_rules,
            "new-item-alerts": self.open_new_item_alerts,
            "outbox": self.open_outbox,
        }
        for name, fn in simple.items():
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda _a, _p, fn=fn: fn())
            self.add_action(a)
        s = self.cfg.settings
        for name, value, fn in (("conversations", s.conversations, self._set_conversations),
                                ("newest-first-inside", s.newest_first_inside,
                                 self._set_newest_first_inside),
                                ("new-mail-sound", s.new_mail_sound, self._set_new_mail_sound),
                                ("new-mail-announce", s.new_mail_announce,
                                 self._set_new_mail_announce)):
            a = Gio.SimpleAction.new_stateful(name, None, GLib.Variant.new_boolean(value))
            a.connect("change-state", lambda act, v, fn=fn: (act.set_state(v), fn(v.get_boolean())))
            self.add_action(a)
        for name in ("prefer-html", "remote-images", "allow-scripts"):
            value = getattr(s, name.replace("-", "_")) is True
            a = Gio.SimpleAction.new_stateful(name, None, GLib.Variant.new_boolean(value))
            a.connect("change-state", self._display_setting)
            a.set_enabled(name == "prefer-html" or WebKit is not None)
            self.add_action(a)

    def _build_shortcuts(self):
        # Gtk.Paned claims F6 for itself; catch pane keys before any widget sees them.
        sc = Gtk.ShortcutController()
        sc.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        for trigger, action in (("F6", "win.next-pane"), ("<Shift>F6", "win.prev-pane"),
                                ("<Control>1", "win.focus-accounts"), ("<Control>2", "win.focus-folders"),
                                ("<Control>3", "win.focus-messages"), ("<Control>9", "win.focus-status"),
                                ("<Alt>a", "win.focus-attachments"), ("<Alt>i", "win.go-inbox")):
            sc.add_shortcut(Gtk.Shortcut.new(Gtk.ShortcutTrigger.parse_string(trigger),
                                             Gtk.NamedAction.new(action)))
        self.add_controller(sc)
        close_on_alt_f4(self)

        # Alt pressed and let go, with no other key in between, goes to the menu bar. (GTK 4
        # only underlines the letters.) Seen before anything else can use a key up.
        self._alt_alone = False
        alt = Gtk.EventControllerLegacy()
        alt.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        alt.connect("event", self._alt_key)
        self.add_controller(alt)
        self.connect("notify::is-active", lambda *_: setattr(self, "_alt_alone", False))

        # GTK 4 stops at the last control instead of wrapping; wrap like QuickMail does.
        tab = Gtk.EventControllerKey()
        tab.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        tab.connect("key-pressed", self._tab_key)
        self.add_controller(tab)

        # Escape on the menu bar (with no menu open) goes back to where you were.
        self._last_focus = None
        self.connect("notify::focus-widget", self._track_focus)
        esc = Gtk.EventControllerKey()
        esc.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        esc.connect("key-pressed", self._menubar_escape)
        self.add_controller(esc)

    def _alt_key(self, controller, _event):
        event = controller.get_current_event()   # the one handed over is None in PyGObject
        if event is None:
            return False
        kind = event.get_event_type()
        if kind not in (Gdk.EventType.KEY_PRESS, Gdk.EventType.KEY_RELEASE):
            return False
        is_alt = event.get_keyval() in (Gdk.KEY_Alt_L, Gdk.KEY_Alt_R)
        if kind == Gdk.EventType.KEY_PRESS:
            self._alt_alone = is_alt and not mods(event.get_modifier_state())
            return False
        opens, self._alt_alone = self._alt_alone and is_alt, False
        if opens and not self._menu_active():
            # As F10 does: on the first menu's name. Down opens it.
            self.menubar.get_first_child().grab_focus()
        return False

    def _menu_active(self):
        return (focus_within(self, self.menubar) or
                focus_within(self, self.msg_menu) or
                any(isinstance(w, Gtk.Popover) and w.get_mapped()
                    for w in self._menu_widgets()))

    def _menu_widgets(self):
        stack = [self.menubar, self.msg_menu]
        while stack:
            widget = stack.pop()
            yield widget
            child = widget.get_first_child()
            while child is not None:
                stack.append(child)
                child = child.get_next_sibling()

    def _track_focus(self, *_):
        w = self.get_focus()
        if w is not None and not self._menu_active():
            self._last_focus = w

    def _menubar_escape(self, _c, keyval, _code, state):
        if keyval != Gdk.KEY_Escape or mods(state) or not focus_within(self, self.menubar):
            return False
        child = self.menubar.get_first_child()
        while child is not None:
            pop = child.get_first_child()
            while pop is not None:
                if isinstance(pop, Gtk.Popover) and pop.get_mapped():
                    return False  # let GTK close the open menu first
                pop = pop.get_next_sibling()
            child = child.get_next_sibling()
        w = self._last_focus
        if w is not None and w.get_root() is self and w.is_visible() and w.grab_focus():
            return True
        self.focus_messages()
        return True

    def _tab_key(self, _c, keyval, _code, state):
        # Popover menus own their keyboard navigation, including Tab.
        if self._menu_active():
            return False
        if keyval not in (Gdk.KEY_Tab, Gdk.KEY_ISO_Left_Tab, Gdk.KEY_KP_Tab):
            return False
        if mods(state) & ~Gdk.ModifierType.SHIFT_MASK:
            return False
        if self.web and self.web.has_focus():
            return False  # WebKit tabs through the links before leaving the document.
        back = keyval == Gdk.KEY_ISO_Left_Tab or bool(state & Gdk.ModifierType.SHIFT_MASK)
        before = self.get_focus()
        moved = self.child_focus(Gtk.DirectionType.TAB_BACKWARD if back else Gtk.DirectionType.TAB_FORWARD)
        # The menu bar is reached with F10 or Alt, not Tab (as in QuickMail).
        now = self.get_focus()
        if not moved or now is None or now is before or focus_within(self, self.menubar):
            (self.focus_reading if back else self.focus_accounts)()
        return True

    # ===== accounts =========================================================================
    def _reload_accounts(self, select_id: str | None = None):
        for acct_id in list(self.sessions):
            if not self.cfg.account(acct_id):
                self.sessions.pop(acct_id).shutdown()
        for a in self.cfg.accounts:
            if a.id not in self.sessions:
                self.sessions[a.id] = AccountSession(
                    a, self.store, self.app.drafts,
                    getattr(self.app, "rules_cfg", None),
                    getattr(self.app, "rules_state", None),
                    self.cfg.settings,
                )
            else:
                self.sessions[a.id].account = a
                self.sessions[a.id].settings = self.cfg.settings
        self.account_list.remove_all()
        target = None
        for a in self.cfg.accounts:
            row = Gtk.ListBoxRow()
            row.account = a
            row.set_child(Gtk.Label(label=a.name, xalign=0, margin_start=8, margin_end=8,
                                    margin_top=3, margin_bottom=3))
            set_label(row, f"{a.name}, {a.email}")
            self.account_list.append(row)
            if a.id == (select_id or (self.account.id if self.account else None)):
                target = row
        if not self.cfg.accounts:
            self.account = None
            self._show_empty("No accounts yet. Use File, Add Account.")
            self._set_status("No accounts. Open the File menu and choose Add Account.")
            return
        self.account_list.select_row(target or self.account_list.get_row_at_index(0))

    def _on_account_selected(self, _lb, row):
        if row is None:
            return
        acct = row.account
        if self.account and self.account.id == acct.id and self.tree:
            return
        self._search = None
        self._search_generation += 1
        self.account = acct
        self.folder = None
        self.tree = []
        cached = self.store.load_folders(acct.id)
        if cached:
            self.sessions[acct.id].folders = cached
            self._show_folders(cached)
        else:
            self._show_empty("Connecting…")
            self._set_status(f"Connecting to {acct.email}…")
        sess = self.sessions[acct.id]
        sess.submit(sess.list_folders, on_done=lambda f, a=acct: self._folders_loaded(a, f),
                    on_error=self._error)

    def _on_account_activated(self, _lb, row):
        """Enter on an account: open its Inbox and go to the message list. (Moving onto an
        account with the arrow keys already shows its folders.)"""
        if row is None:
            return
        self.account_list.select_row(row)
        self._inbox_when_loaded = None
        if not self._open_inbox():
            # Its folders are still coming from the server; go there when they are in.
            self._inbox_when_loaded = row.account.id
            self.say(f"Opening the Inbox of {row.account.name} when it has loaded")

    def _open_inbox(self) -> bool:
        for i in range(self.folder_model.get_n_items()):
            f = self.folder_model.get_item(i).get_item().folder
            if f and f.special == "inbox":
                self.folder_sel.set_selected(i)
                self.focus_messages()
                return True
        return False

    def _folders_loaded(self, acct: Account, folders: list[Folder]):
        if self.account is None or acct.id != self.account.id:
            return
        self._show_folders(folders)
        if self._inbox_when_loaded == acct.id:
            self._inbox_when_loaded = None
            if not self._open_inbox():
                self.say("This account has no Inbox")
        sess = self.sessions[acct.id]
        paths = [f.path for f in folders if f.selectable]
        sess.submit(sess.folder_counts, paths, on_done=lambda c, a=acct: self._counts_loaded(a, c))
        sess.submit(sess.backfill_contacts)
        sess.submit(sess.import_google_contacts,
                    on_done=lambda msg: msg and self._set_status(msg))

    def _counts_loaded(self, acct: Account, counts: dict):
        if self.account is None or acct.id != self.account.id:
            return
        for path, (total, unseen) in counts.items():
            item = self.folder_items.get(path)
            if item and (item.unread, item.total) != (unseen, total):
                item.unread, item.total = unseen, total
                item.revision += 1

    # ===== folders ==========================================================================
    def _folder_children(self, item: FolderItem):
        if not item.node.children:
            return None
        store = Gio.ListStore(item_type=FolderItem)
        for child in item.node.children:
            store.append(self._folder_item(child))
        return store

    def _folder_item(self, node: FolderNode) -> FolderItem:
        item = FolderItem(node)
        if node.folder:
            old = self.folder_items.get(node.folder.path)
            if old:
                item.unread, item.total = old.unread, old.total
            self.folder_items[node.folder.path] = item
        return item

    def _show_folders(self, folders: list[Folder]):
        expanded = set()
        for i in range(self.folder_model.get_n_items()):
            row = self.folder_model.get_item(i)
            if row.get_expanded():
                expanded.add(row.get_item().node.path_key)
        keep = self.folder.path if self.folder else None
        self.tree = folder_tree.build(folders)
        self._populating = True
        try:
            self.folder_root.remove_all()
            for node in self.tree:
                self.folder_root.append(self._folder_item(node))
            i = 0
            while i < self.folder_model.get_n_items():
                row = self.folder_model.get_item(i)
                if row.is_expandable() and row.get_item().node.path_key in expanded:
                    row.set_expanded(True)
                i += 1
        finally:
            self._populating = False
        target = None
        for i in range(self.folder_model.get_n_items()):
            f = self.folder_model.get_item(i).get_item().folder
            if f and (f.path == keep or (keep is None and f.special == "inbox")):
                target = i
                break
        if target is None and self.folder_model.get_n_items():
            target = 0
        if target is not None:
            had = focus_within(self, self.folder_view)
            self.folder_sel.set_selected(target)
            if had:
                select_and_focus(self.folder_view, target)
            if keep is None or self.folder is None or self.folder.path != keep:
                self._on_folder_selected()

    def _bind_folder(self, _f, li):
        row = li.get_item()
        w: FolderRow = li.get_child()
        w.set_list_row(row)
        item = row.get_item()
        update = lambda *_: self._render_folder(li, w, row, item)  # noqa: E731
        w.handlers = [(item, item.connect("notify::revision", update)),
                      (row, row.connect("notify::expanded", update))]
        update()

    def _render_folder(self, li, w: FolderRow, row, item: FolderItem):
        name = item.node.name
        w.label.set_text(f"{name}  ({item.unread})" if item.unread else name)
        if item.unread:
            w.label.add_css_class("unread")
        else:
            w.label.remove_css_class("unread")
        speech = name + (f", {item.unread} unread" if item.unread else "")
        if row.is_expandable():
            speech += ", expanded" if row.get_expanded() else ", collapsed"
        li.set_accessible_label(speech)

    def _unbind(self, _f, li):
        w = li.get_child()
        for obj, hid in w.handlers:
            obj.disconnect(hid)
        w.handlers = []

    def _on_folder_selected(self, *_):
        if self._populating:
            return
        row = self.folder_sel.get_selected_item()
        if row is None or self.account is None:
            return
        item: FolderItem = row.get_item()
        if item.folder is None:
            self.folder = None
            self._show_empty(f"{item.node.name} is a group of folders. Press Right to open it.")
            return
        if self.folder and self.folder.path == item.folder.path:
            return
        self._search = None
        self._search_generation += 1
        self.folder = item.folder
        self.msg_heading.set_text(f"{item.node.name}, {self.account.name}")
        # Orca speaks the list's name on entering it, so say which folder this is.
        set_label(self.msg_view, f"{item.node.name} messages")
        self.shown_key = None
        self._populate(self.store.messages(self.account.id, self.folder.path))
        if not self.messages:
            self._show_empty(f"Loading {item.node.name}…")
        if self._sync_timer:
            GLib.source_remove(self._sync_timer)
        self._sync_timer = GLib.timeout_add(250, self._sync_now)

    def _sync_now(self):
        self._sync_timer = 0
        self.sync_current()
        return GLib.SOURCE_REMOVE

    def _folder_key(self, keyval, state):
        m = mods(state)
        if not m and keyval in (Gdk.KEY_Right, Gdk.KEY_Left):
            return self._tree_arrow(self.folder_view, self.folder_sel, keyval == Gdk.KEY_Right)
        if not m and keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self.focus_messages()
            return True
        return self.folder_typeahead.handle(keyval, state)

    def _tree_arrow(self, view, sel, right: bool) -> bool:
        """Right expands (or steps into) a node; Left collapses (or goes to the parent)."""
        row = sel.get_selected_item()
        if row is None:
            return False
        if right:
            if row.is_expandable() and not row.get_expanded():
                row.set_expanded(True)
                announce(view, "expanded")
            elif row.is_expandable():
                select_and_focus(view, row.get_position() + 1)
            return True
        if row.is_expandable() and row.get_expanded():
            row.set_expanded(False)
            announce(view, "collapsed")
        elif row.get_parent() is not None:
            select_and_focus(view, row.get_parent().get_position())
        return True

    # ===== message list =====================================================================
    def _place(self) -> tuple[bool, list]:
        """Where you are in the message list, in a way that outlives a rebuild: whether that
        is a whole conversation, and the messages to look for, the best one first. For one
        message of a conversation the others follow, the next ones before the earlier ones:
        if yours is gone, you stay in its conversation."""
        row = self.msg_sel.get_selected_item()
        if row is None:
            return False, []
        it = row.get_item()
        if it.is_thread:
            return True, [m.key for m in reversed(it.messages)]
        keys = [it.message.key]
        if row.get_parent() is not None:
            around = [m.key for m in row.get_parent().get_item().in_order()]
            at = around.index(it.message.key)
            keys += around[at + 1:] + around[:at][::-1]
        return False, keys

    def _populate(self, msgs: list[Message], place=None, keep_pos=0):
        """Rebuild the message list, keeping expanded conversations and the selection.

        place: what to be on, as _place() gives it (where you are now, if not given).
        keep_pos: the row to be on when nothing of that is left.

        Conversations are recognised by their messages, not by a name of their own: a
        message becomes a conversation when its answer comes, and a conversation becomes a
        message when the rest is deleted."""
        had_focus = focus_within(self, self.msg_stack)
        expanded = set()
        for i in range(self.msg_model.get_n_items()):
            row = self.msg_model.get_item(i)
            if row.get_expanded():
                expanded.update(m.key for m in row.get_item().messages)
        whole, wanted = place or self._place()
        self.messages = msgs
        self.items_by_msg = {}
        groups = threads.group(msgs, self.cfg.settings.conversations)
        items = [RowItem(g, newest_first=self.cfg.settings.newest_first_inside) for g in groups]
        for it in items:
            for m in it.messages:
                self.items_by_msg.setdefault(m.key, []).append(it)
        present = {m.key for m in msgs}
        target = next((k for k in wanted if k in present), None)
        self._populating = True
        try:
            self.msg_root.splice(0, self.msg_root.get_n_items(), items)
            pos, i = None, 0
            while i < self.msg_model.get_n_items():
                row = self.msg_model.get_item(i)
                it = row.get_item()
                if it.is_child:
                    self.items_by_msg.setdefault(it.message.key, []).append(it)
                holds = target is not None and any(m.key == target for m in it.messages)
                # On one message of a conversation, the conversation has to be open.
                if row.is_expandable() and ((holds and not whole) or
                                            any(m.key in expanded for m in it.messages)):
                    row.set_expanded(True)
                if pos is None and holds and (whole or not it.is_thread):
                    pos = i
                i += 1
            n = self.msg_model.get_n_items()
            if pos is None:
                pos = 0 if keep_pos == Gtk.INVALID_LIST_POSITION else min(keep_pos, n - 1)
            if n:
                self.msg_sel.set_selected(max(0, pos))
        finally:
            self._populating = False
        if not msgs:
            name = self.folder.display_name if self.folder else "This folder"
            self._show_empty("No messages match this search. Escape returns to the folder." if self._search else f"{name} is empty.")
            self._clear_reading()
        else:
            self.msg_stack.set_visible_child_name("list")
            if had_focus or not self._first_focus_done:
                self._first_focus_done = True
                focus_list(self.msg_view, self.msg_sel)
            self._on_message_selected()
        self._update_status()
        self._show_target()

    def _show_empty(self, text: str):
        had_focus = focus_within(self, self.msg_stack)
        self.msg_root.remove_all()
        self.msg_empty.set_text(text)
        self.msg_stack.set_visible_child_name("empty")
        if had_focus:
            self.msg_empty.grab_focus()

    def _bind_message(self, _f, li):
        row = li.get_item()
        w: MessageRow = li.get_child()
        w.set_list_row(row)
        item = row.get_item()
        update = lambda *_: self._render_message(li, w, row, item)  # noqa: E731
        w.handlers = [(item, item.connect("notify::revision", update))]
        if item.is_thread:
            w.handlers.append((row, row.connect("notify::expanded", update)))
        update()

    def _render_message(self, li, w: MessageRow, row, item: RowItem):
        m = item.message
        if item.is_thread:
            w.sender.set_text(threads.senders(item.messages, 2))
            w.subject.set_text(f"{m.subject or '(no subject)'}  ({len(item.messages)})")
            li.set_accessible_label(threads.thread_speech(item.messages, row.get_expanded()))
        else:
            w.sender.set_text(("★ " if m.flagged else "") + m.sender)
            w.subject.set_text(m.subject or "(no subject)")
            li.set_accessible_label(self._message_speech(row))
        w.date.set_text(threads.friendly_date(m.date_ts))
        for lbl in (w.sender, w.subject):
            if item.unread:
                lbl.add_css_class("unread")
            else:
                lbl.remove_css_class("unread")

    @staticmethod
    def _message_speech(row) -> str:
        """What is said for a row that is one message, on its own or in a conversation."""
        m = row.get_item().message
        parent = row.get_parent()
        return threads.message_speech(m) if parent is None else \
            threads.reply_speech(m, parent.get_item().in_order())

    def _selected_item(self) -> RowItem | None:
        row = self.msg_sel.get_selected_item()
        return row.get_item() if row else None

    def _selected_messages(self) -> list[Message]:
        it = self._selected_item()
        if not it or self.msg_stack.get_visible_child_name() != "list":
            return []
        return list(it.messages)

    def _message_key(self, keyval, state):
        # The context popover is parented to this view; its keys must not expand
        # conversations or run sender type-ahead behind the open menu.
        if self._menu_active():
            return False
        m = mods(state)
        if keyval == Gdk.KEY_Escape and not m and self._search is not None:
            self.clear_search()
            return True
        if not m and keyval in (Gdk.KEY_Right, Gdk.KEY_Left):
            return self._tree_arrow(self.msg_view, self.msg_sel, keyval == Gdk.KEY_Right)
        if (keyval == Gdk.KEY_Menu and not m) or (keyval == Gdk.KEY_F10 and m == Gdk.ModifierType.SHIFT_MASK):
            self.popup_message_menu()
            return True
        if keyval in (Gdk.KEY_k, Gdk.KEY_K) and not m and not self.msg_typeahead.active:
            self.toggle_star()
            return True
        return self.msg_typeahead.handle(keyval, state)

    def _on_message_selected(self, *_):
        if self._populating:
            return
        self._refresh_rules_menu_labels()
        if self._show_timer:
            GLib.source_remove(self._show_timer)
        self._show_timer = GLib.timeout_add(120, self._show_selected)

    def _refresh_rules_menu_labels(self):
        if not hasattr(self.app, "rebuild_rules_submenu"):
            return
        it = self._selected_item()
        if it is None:
            self.app.rebuild_rules_submenu()
            return
        from email.utils import getaddresses, parseaddr
        m = it.message
        sender = parseaddr(m.from_addr)[1] or (m.from_addr if "@" in m.from_addr else "")
        recips = [a for _, a in getaddresses([m.to, m.cc]) if "@" in a]
        self.app.rebuild_rules_submenu(sender, recips[0] if recips else "")
        label_menu_items(self.menubar)
        label_menu_items(self.msg_menu)

    # ===== reading pane =====================================================================
    def _open_selected(self, *_):
        # Enter can arrive before the delayed preview catches up with the selection.
        if self._show_timer:
            GLib.source_remove(self._show_timer)
            self._show_selected()
        self._web_open = False
        self.focus_reading()

    def _show_selected(self):
        self._show_timer = 0
        it = self._selected_item()
        if it is None:
            self._clear_reading()
            return GLib.SOURCE_REMOVE
        m = it.message
        if m.key == self.shown_key:
            return GLib.SOURCE_REMOVE
        self.shown_key = m.key
        self.shown = None
        # Until this message arrives, don't leave the one before it on show: it would be read
        # out, and its attachments saved, as if they were this message's.
        self._show_reader("text")
        self.body.get_buffer().set_text("Loading message…")
        set_description(self.body, "")
        self.att_list.remove_all()
        self.att_box.set_visible(False)
        sess = self.sessions.get(m.account_id)
        if not sess:
            return GLib.SOURCE_REMOVE
        prefer_html = self.cfg.settings.prefer_html

        def fetch_and_read():
            # Working out the text is done here on the worker too: a very long or awkward
            # message must not freeze the window while it is read through.
            return mime.parse(sess.fetch_body(m.folder, m.uid), prefer_html)
        sess.submit(fetch_and_read,
                    on_done=lambda pm, m=m: self._body_loaded(m, pm)
                    if prefer_html == self.cfg.settings.prefer_html else None,
                    on_error=lambda e, m=m: self._body_failed(m, e))
        return GLib.SOURCE_REMOVE

    def _body_loaded(self, m: Message, pm: mime.ParsedMessage):
        if self.shown_key != m.key:
            return
        self.shown = (m, pm)
        lines = [f"From: {pm.from_ or m.sender}"]
        if pm.to:
            lines.append(f"To: {pm.to}")
        if pm.cc:
            lines.append(f"Cc: {pm.cc}")
        if m.date_ts:
            lines.append("Date: " + time.strftime("%A, %B %-d, %Y, %-I:%M %p", time.localtime(m.date_ts)))
        lines.append(f"Subject: {pm.subject or '(no subject)'}")
        header = "\n".join(lines) + "\n"
        self._header = header
        text = header + (pm.text or "(This message has no text.)") + "\n"
        buf = self.body.get_buffer()
        buf.set_text(text)
        start = buf.get_iter_at_offset(len(header))
        buf.place_cursor(start)
        self.body.scroll_to_iter(start, 0, False, 0, 0)
        set_description(self.body, f"{len(pm.links)} links" if pm.links else "")
        if WebKit:
            if self.web is None:
                settings = WebKit.Settings(enable_javascript=False, enable_media=False,
                                           enable_webrtc=False, enable_html5_local_storage=False,
                                           enable_tabs_to_links=True, enable_caret_browsing=True)
                self.web = WebKit.WebView(settings=settings,
                                          network_session=WebKit.NetworkSession.new_ephemeral())
                set_label(self.web, "Message")
                self.web.connect("decide-policy", self._navigation)
                self.web.connect("permission-request", lambda _, request: request.deny() or True)
                self.web.connect("run-file-chooser", lambda _, request: request.cancel() or True)
                self.web.connect("script-dialog", lambda *_: True)
                self.web.connect("notify::has-focus", self._web_focus)
                self._keys(self.web, self._reading_key)
                self.reader.add_named(self.web, "web")
            self._show_reader("web")
            if not self._web_open:
                # Previews must not fetch images, execute scripts or take Linda's focus.
                self.web.load_html(mime.reading_page(header, pm), None)
        self.att_list.remove_all()
        for att in pm.attachments:
            row = Gtk.ListBoxRow()
            row.attachment = att
            desc = f"{att.filename}, {mime.human_size(att.size)}"
            row.set_child(Gtk.Label(label=desc, xalign=0, margin_start=8))
            set_label(row, desc)
            self.att_list.append(row)
        self.att_box.set_visible(bool(pm.attachments))
        if self._read_when_loaded == m.key:
            # Opened from a new-mail notification: read it, now that it is here.
            self._read_when_loaded = None
            self.focus_reading()
        if focus_within(self, self.reading_pane):
            self._opened()

    def _show_reader(self, name):
        focused = focus_within(self, self.reader)
        if name == "text" and self.web:
            self._web_open = False
            self.web.get_settings().set_enable_javascript(False)
            self.web.load_html("", None)
        self.reader.set_visible_child_name(name)
        if focused:
            self.focus_reading()

    def _web_focus(self, view, _prop):
        # Loading while focused lets WebKit report document focus to AT-SPI.
        # Otherwise Linda only sees the surrounding GTK panel until the first Tab.
        if view.has_focus() and self.shown and not self._web_open:
            self._load_document()

    def _load_document(self):
        pm = self.shown[1]
        settings = self.cfg.settings
        html = settings.prefer_html is True and bool(pm.html.strip())
        scripts = html and settings.allow_scripts is True
        self.web.get_settings().set_enable_javascript(scripts)
        if html:
            page = mime.html_reading_page(self._header, pm,
                                          remote_images=settings.remote_images is True, scripts=scripts)
        else:
            page = mime.reading_page(self._header, pm, focus_body=True)
        self._web_open = True
        self.web.load_html(page, None)

    def _navigation(self, view, decision, kind):
        if kind == WebKit.PolicyDecisionType.RESPONSE:
            return False
        action = decision.get_navigation_action()
        uri = action.get_request().get_uri()
        if uri == "about:blank" and action.get_navigation_type() == WebKit.NavigationType.OTHER:
            return False
        if kind == WebKit.PolicyDecisionType.NAVIGATION_ACTION and uri.startswith("about:blank#"):
            return False  # WebKit moves the caret within the current message.
        decision.ignore()
        if (self.shown and action.is_user_gesture()
                and action.get_navigation_type() == WebKit.NavigationType.LINK_CLICKED
                and uri.lower().startswith(("http://", "https://", "mailto:"))):
            from .pickers import open_link
            open_link(self, uri)
        return True

    def _body_failed(self, m: Message, e: Exception):
        from ..imap import MessageGone
        if isinstance(e, MessageGone):
            # It vanished on the server: drop it quietly instead of announcing an error.
            self.store.delete(m.account_id, m.folder, [m.uid])
            if self.folder and m.folder == self.folder.path:
                if self.shown_key == m.key:
                    self.shown_key = None
                self._populate([x for x in self.messages if x.key != m.key],
                               keep_pos=self.msg_sel.get_selected())
            self._set_status("A message that was removed on the server was taken off the list")
            return
        if self.shown_key == m.key:
            self.shown_key = None
            self.body.get_buffer().set_text(f"This message couldn't be loaded.\n\n{plain_error(e)}")
        self._error(e)

    def _opened(self):
        """Like QuickMail: a message is marked read when you open it (Enter, or moving into
        the reading pane), not merely because it is selected in the list."""
        if self.cfg.settings.mark_read_on_open and self.shown and not self.shown[0].seen:
            self._set_flag([self.shown[0]], "\\Seen", True)

    def _clear_reading(self):
        self.shown_key = None
        self.shown = None
        self._show_reader("text")
        self.body.get_buffer().set_text("")
        self.att_list.remove_all()
        self.att_box.set_visible(False)

    def _reading_key(self, keyval, state):
        if (keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and not mods(state)
                and self.shown and focus_within(self, self.body)):
            buf = self.body.get_buffer()
            pos = buf.get_iter_at_mark(buf.get_insert()).get_offset() - len(self._header)
            for start, end, url in self.shown[1].link_ranges:
                if start <= pos < end:
                    from .pickers import open_link
                    open_link(self, url)
                    return True
        if keyval == Gdk.KEY_Escape and not mods(state):
            self.focus_messages()
            return True
        return False

    def _save_attachment(self, _lb, row):
        att = row.attachment
        dialog = Gtk.FileDialog(title=f"Save {att.filename}", initial_name=att.filename)

        def done(d, res):
            try:
                f = d.save_finish(res)
            except GLib.Error as e:
                if not dismissed(e):
                    self.say(f"{att.filename} couldn't be saved: {e.message}", True)
                return
            # Through GIO, not open(): a folder from the file box need not be a plain
            # local path (a portal or a network folder), and that used to fail in silence.
            try:
                f.replace_contents(att.data, None, False, Gio.FileCreateFlags.REPLACE_DESTINATION, None)
            except GLib.Error as e:
                self.say(f"{att.filename} couldn't be saved: {e.message}", True)
                return
            self.say(f"Saved {att.filename}")
        dialog.save(self, None, done)

    # ===== focus ============================================================================
    def focus_accounts(self):
        row = self.account_list.get_selected_row() or self.account_list.get_row_at_index(0)
        if row:
            row.grab_focus()
        else:
            announce(self, "No accounts. Open the File menu and choose Add Account.")

    def focus_folders(self):
        if not focus_list(self.folder_view, self.folder_sel):
            announce(self, "No folders yet")

    def focus_messages(self):
        if self.msg_stack.get_visible_child_name() == "list" and focus_list(self.msg_view, self.msg_sel):
            return
        self.msg_empty.grab_focus()

    def go_inbox(self):
        """Alt+I: open the current account's Inbox and move to its message list."""
        if not self.account:
            return self.say("No accounts. Open the File menu and choose Add Account.")
        if not self._open_inbox():
            self.say("This account's Inbox hasn't loaded yet")

    def focus_reading(self):
        if self.reader.get_visible_child_name() == "web":
            self.web.grab_focus()
        else:
            self.body.grab_focus()

    def focus_attachments(self):
        row = self.att_list.get_row_at_index(0)
        if row and self.att_box.get_visible():
            row.grab_focus()
        else:
            announce(self, "No attachments")

    def focus_status(self):
        self.status.set_focusable(True)
        self.status.grab_focus()

    def cycle_pane(self, step: int):
        panes = [(self.account_list, self.focus_accounts), (self.folder_view, self.focus_folders),
                 (self.msg_stack, self.focus_messages), (self.reading_pane, self.focus_reading),
                 (self.status, self.focus_status)]
        cur = next((i for i, (w, _) in enumerate(panes) if focus_within(self, w)), -1)
        panes[(cur + step) % len(panes)][1]()

    # ===== message actions ==================================================================
    def _session(self) -> AccountSession | None:
        return self.sessions.get(self.account.id) if self.account else None

    def _set_flag(self, msgs: list[Message], flag: str, on: bool):
        sess = self._session()
        if not sess or not self.folder:
            return
        key = flag.lower()
        changed = [m for m in msgs if (key in m.flags) != on]
        if not changed:
            return
        for m in changed:
            (m.flags.add if on else m.flags.discard)(key)
            for it in self.items_by_msg.get(m.key, []):
                it.bump()
        self.store.update_flags(self.account.id, self.folder.path, {m.uid: m.flags for m in changed})
        if key == "\\seen":
            item = self.folder_items.get(self.folder.path)
            if item:
                item.unread = max(0, item.unread + (-len(changed) if on else len(changed)))
                item.revision += 1
            self._update_status()
        sess.submit(sess.set_flag, self.folder.path, [m.uid for m in changed], flag, on,
                    on_error=lambda e: (self._error(e), self.sync_current()))

    def mark_selected(self, read: bool):
        msgs = self._selected_messages()
        if not msgs:
            return self.say("No message selected")
        self._set_flag(msgs, "\\Seen", read)
        self.say("Marked as read" if read else "Marked as unread")

    def toggle_star(self):
        msgs = self._selected_messages()
        if not msgs:
            return self.say("No message selected")
        on = not any(m.flagged for m in msgs)
        self._set_flag(msgs, "\\Flagged", on)
        self.say("Starred" if on else "Star removed")

    def _special(self, kind: str) -> Folder | None:
        node = folder_tree.find(self.tree, kind)
        return node.folder if node else None

    def _remove(self, msgs: list[Message], dest: Folder | None, spoken: str, forever=False):
        sess = self._session()
        if not sess or not self.folder or not msgs:
            return
        pos = self.msg_sel.get_selected()
        uids = [m.uid for m in msgs]
        gone = {m.key for m in msgs}
        path = self.folder.path
        self.store.delete(self.account.id, path, uids)
        unread = sum(1 for m in msgs if not m.seen)
        item = self.folder_items.get(path)
        if item and unread:
            item.unread = max(0, item.unread - unread)
            item.revision += 1
        remaining = [m for m in self.messages if m.key not in gone]
        self._populate(remaining, keep_pos=pos)
        what = f" conversation, {len(msgs)} messages" if len(msgs) > 1 else ""
        left = len(remaining)
        where = self.folder.display_name
        tail = f"{where} is now empty" if left == 0 else f"{left} left in {where}"
        self.say(f"{spoken}{what}. {tail}")
        acct = self.account

        def on_error(e):
            # The server didn't do it (or we can't tell): put the messages back on this
            # computer's list, so they aren't hidden while still on the server. If the
            # server did do it after all, the next check takes them off again.
            self.store.upsert(msgs)
            if self.account and self.folder and self.account.id == acct.id and self.folder.path == path:
                if item and unread:
                    item.unread += unread
                    item.revision += 1
                if self._search is None:
                    self._populate(self.store.messages(acct.id, path),
                                   keep_pos=self.msg_sel.get_selected())
            self._error(e)
            self._request_search() if self._search else self.sync_current()
        if forever:
            sess.submit(sess.delete_forever, path, uids, on_error=on_error)
        else:
            sess.submit(sess.move, path, uids, dest.path, on_error=on_error)

    def delete_selected(self):
        msgs = self._selected_messages()
        if not msgs:
            return self.say("No message selected")
        trash = self._special("trash")
        if trash is None or self.folder.path == trash.path or self.folder.special == "junk":
            n = len(msgs)
            self._confirm(f"Delete {'these ' + str(n) + ' messages' if n > 1 else 'this message'} forever?",
                          "It can't be recovered.", "_Delete Forever",
                          lambda: self._remove(msgs, None, "Deleted forever", forever=True))
            return
        self._remove(msgs, trash, "Deleted")

    def archive_selected(self):
        msgs = self._selected_messages()
        if not msgs:
            return self.say("No message selected")
        dest = self._special("archive") or (self._special("all") if self.account.is_gmail else None)
        if dest is None:
            return self.say("This account has no Archive folder", important=True)
        if dest.path == self.folder.path:
            return self.say(f"Already in {dest.display_name}")
        self._remove(msgs, dest, "Archived")

    def move_selected(self):
        msgs = self._selected_messages()
        if not msgs:
            return self.say("No message selected")
        from .pickers import FolderPicker
        current = self.folder.path

        def chosen(folder: Folder):
            if folder.path == current:
                return self.say("The message is already in that folder")
            self._remove(msgs, folder, f"Moved to {folder.display_name}")
        FolderPicker(self, self.tree, chosen).present()

    def jump_unread(self, step: int):
        n = self.msg_model.get_n_items()
        if not n or self.msg_stack.get_visible_child_name() != "list":
            return self.say("No messages")
        cur = self.msg_sel.get_selected()
        cur = -1 if cur == Gtk.INVALID_LIST_POSITION else cur
        i = cur + step
        while 0 <= i < n:
            row = self.msg_model.get_item(i)
            it = row.get_item()
            if it.unread and not (it.is_thread and row.get_expanded()):
                select_and_focus(self.msg_view, i)
                return
            i += step
        self.say("No more unread messages")

    def popup_message_menu(self):
        if self._selected_messages():
            self._refresh_rules_menu_labels()
            self.msg_menu.popup()

    # ===== compose ==========================================================================
    def _with_parsed(self, cb):
        it = self._selected_item()
        if it is None:
            return self.say("No message selected")
        m = it.message
        if self.shown and self.shown[0].key == m.key:
            return cb(m, self.shown[1])
        sess = self.sessions[m.account_id]
        prefer_html = self.cfg.settings.prefer_html
        # Read through on the worker: a very long message must not freeze the window.
        sess.submit(lambda: mime.parse(sess.fetch_body(m.folder, m.uid), prefer_html),
                    on_done=lambda pm: cb(m, pm), on_error=self._error)

    def compose_new(self):
        from ..sending import Draft
        self._open_compose(Draft())

    def reply(self, reply_all: bool):
        from .. import sending

        def go(m, pm):
            acct = self.cfg.account(m.account_id) or self.account
            self._open_compose(sending.reply(acct, pm, reply_all, source=m.key), acct)
        self._with_parsed(go)

    def forward(self):
        from .. import sending
        self._with_parsed(lambda m, pm: self._open_compose(sending.forward(pm),
                                                           self.cfg.account(m.account_id)))

    def _open_compose(self, draft, account: Account | None = None, outbox_original_due: float = 0.0):
        if not self.cfg.accounts:
            return self.say("Add an account first", important=True)
        from .compose import ComposeWindow
        if draft.id in self.composers:
            self.composers[draft.id].present()
            return
        win = ComposeWindow(self, account or self.account or self.cfg.accounts[0], draft,
                            outbox_original_due=outbox_original_due)
        self.composers[draft.id] = win
        win.present()

    def _announce_drafts(self):
        count = len(self.app.drafts.list())
        rules_state = getattr(self.app, "rules_state", None)
        outbox_n = len(rules_state.list_outbox()) if rules_state else 0
        notes = []
        if count:
            notes.append(f"{count} saved drafts (File, Saved Drafts)")
        if outbox_n:
            notes.append(f"{outbox_n} scheduled message(s) in Outbox (File, Outbox)")
        if notes:
            announce(self, ". ".join(notes) + ".")
        return False

    def show_drafts(self):
        from .pickers import _Picker
        drafts = self.app.drafts.list()
        if not drafts:
            return self.say("No saved drafts")
        entries = []
        for draft_id, account_id, updated, data in drafts:
            account = self.cfg.account(account_id)
            name = account.name if account else "Removed account"
            state = data.get("delivery_state", "draft")
            note = ", delivery needs checking" if state in ("sending", "uncertain") else ""
            entries.append((f"{data.get('subject') or '(no subject)'}, {name}, "
                            f"{data.get('to') or data.get('cc') or 'no recipients'}, "
                            f"{threads.friendly_date(updated)}{note}", draft_id))

        def resume(draft_id):
            account_id, draft, cursor = self.app.drafts.load(draft_id)
            account = self.cfg.account(account_id)
            def open_with(chosen):
                self._open_compose(draft, chosen)
                win = self.composers[draft.id]
                buf = win.body.get_buffer()
                buf.place_cursor(buf.get_iter_at_offset(min(cursor, buf.get_char_count())))
            if account is None:
                if not self.cfg.accounts:
                    return self.say("Add an account before opening this draft.", True)
                replacement = self.account or self.cfg.accounts[0]
                self._confirm("Use another sending account?",
                              f"The original account was removed. Use {replacement.email} for this draft?",
                              "_Use Account", lambda: open_with(replacement))
                return
            open_with(account)
        _Picker(self, "Saved Drafts", "_Find draft", entries, resume).present()

    def show_local_sent(self):
        import json
        from .pickers import _Picker, LocalSentWindow
        copies = self.app.drafts.list_sent()
        if not copies:
            return self.say("No local sent copies")
        entries = []
        for copy_id, account_id, created, recipients in copies:
            account = self.cfg.account(account_id)
            entries.append((f"{threads.friendly_date(created)}, "
                            f"{account.name if account else 'removed account'}, accepted for "
                            + ", ".join(json.loads(recipients)), (copy_id, recipients)))
        def read(value):
            copy_id, recipients = value
            raw = self.app.drafts.sent_raw(copy_id)
            LocalSentWindow(self, copy_id, raw, json.loads(recipients)).present()
        _Picker(self, "Local Sent Copies", "_Find copy", entries, read).present()

    def show_search(self):
        if not self.folder or not self.account:
            return self.say("Choose a folder first")
        from .pickers import SearchWindow
        account_id, path = self.account.id, self.folder.path
        def begin(query, offline):
            if self.account and self.folder and (self.account.id, self.folder.path) == (account_id, path):
                self._start_search(query, offline)
            else:
                self.say("The folder changed. Open search again.")
        SearchWindow(self, begin).present()

    def _start_search(self, query, offline):
        if self._search is None:
            self._search_place = self._place()
        self._search_generation += 1
        self._search = (query, offline)
        self._request_search()

    def _request_search(self, more=False):
        if not self._search or not self.account or not self.folder:
            return
        self._search_generation += 1
        generation = self._search_generation
        account_id, path = self.account.id, self.folder.path
        query, offline = self._search
        before = min((m.uid for m in self.messages), default=None) if more else None
        self.say("Searching downloaded mail…" if offline else "Searching the server…")
        def finished(result):
            if (generation != self._search_generation or not self.account or not self.folder or
                    (self.account.id, self.folder.path) != (account_id, path)):
                return
            messages, has_more = result
            if more:
                messages = list({m.key: m for m in self.messages + messages}.values())
            self._populate(messages)
            set_label(self.msg_view, f"Search results in {self.folder.display_name}")
            self.focus_messages()
            self.say(f"{len(messages)} search results. " +
                     ("More results are available with Load Older Messages. " if has_more else "") +
                     "Escape in the message list returns to the folder.")
        def failed(error):
            if generation == self._search_generation:
                self.clear_search()
                self._error(error)
        self._session().submit(self._session().search, path, query, before, offline,
                               on_done=finished, on_error=failed)

    def clear_search(self):
        if self._search is None:
            return
        self._search = None
        self._search_generation += 1
        if self.account and self.folder:
            set_label(self.msg_view, f"{self.folder.display_name} messages")
            self._populate(self.store.messages(self.account.id, self.folder.path), place=self._search_place)
            self.focus_messages()
            self.say("Search cleared")

    def load_older(self):
        if not self.folder or not self.account:
            return self.say("Choose a folder first")
        if self._search is not None:
            if not self.messages:
                return self.say("No search results to page through")
            return self._request_search(more=True)
        if self._loading_more:
            return self.say("Older messages are still loading")
        self._loading_more = True
        account_id, path = self.account.id, self.folder.path
        self.say("Loading older messages…")
        def finished(result):
            self._loading_more = False
            if self.account and self.folder and (self.account.id, self.folder.path) == (account_id, path) and self._search is None:
                self._populate(self.store.messages(account_id, path))
                count, has_more = result
                self.say(f"Loaded {count} older messages. " + ("More are available." if has_more else "No older messages remain."))
        def failed(error):
            self._loading_more = False
            self._error(error)
        self._session().submit(self._session().load_older, path, on_done=finished, on_error=failed)

    def message_sent(self, draft):
        self.say("Message sent")
        if draft.reply_source:
            for m in self.messages:
                if m.key == draft.reply_source:
                    m.flags.add("\\answered")
                    for it in self.items_by_msg.get(m.key, []):
                        it.bump()

    # ===== links, sync, settings ============================================================
    def follow_fragment(self, url):
        from urllib.parse import unquote
        if not self.shown:
            return
        pos = self.shown[1].targets.get(unquote(url[1:]))
        if pos is None:
            return
        self.focus_reading()
        if self.reader.get_visible_child_name() == "web":
            def jump(view, event):
                if event == WebKit.LoadEvent.FINISHED:
                    view.disconnect(handler)
                    if self.shown is message:
                        view.load_uri("about:blank" + url)

            if self.web.is_loading():
                message = self.shown
                handler = self.web.connect("load-changed", jump)
            else:
                self.web.load_uri("about:blank" + url)
        else:
            buf = self.body.get_buffer()
            target = buf.get_iter_at_offset(len(self._header) + pos)
            buf.place_cursor(target)
            self.body.scroll_to_iter(target, 0, True, 0, 0)

    def show_links(self):
        if not self.shown:
            return self.say("Open a message first")
        links = self.shown[1].links
        if not links:
            return self.say("This message has no links")
        from .pickers import LinkPicker
        LinkPicker(self, links).present()

    def sync_current(self, announce_new: bool = False, quiet: bool = False):
        sess = self._session()
        if not sess or not self.folder:
            return
        acct, path = self.account, self.folder.path
        if not self.messages:
            self._set_status(f"Loading {self.folder.display_name}…")
        started = time.monotonic()
        sess.submit(sess.sync_folder, path,
                    on_done=lambda r: self._synced(acct, path, r, announce_new, started),
                    on_error=(lambda e: self._quiet_error(acct, e)) if quiet else self._error)

    def _synced(self, acct: Account, path: str, result, announce_new: bool, started: float = 0.0):
        self._check_worked(acct)
        if not (self.account and self.folder and acct.id == self.account.id and path == self.folder.path):
            return
        if self._search is None and (result.changed or not self.messages):
            self._populate(self.store.messages(acct.id, path), keep_pos=self.msg_sel.get_selected())
        target = self._open_target
        if target and target[:2] == (acct.id, path) and started >= self._open_asked:
            # Brought up to date since it was asked for, and still not there.
            self._open_target = None
            self.say("That message is no longer in the Inbox")
        self.last_sync = time.time()
        self._update_status()
        sess = self.sessions[acct.id]
        sess.submit(sess.folder_counts, [path], on_done=lambda c: self._counts_loaded(acct, c))
        if announce_new:
            self._notify_new(acct, result)

    def _told_in_background(self, m: Message) -> bool:
        """Whether the background check already told you about this message (while
        Postroom was closed). Its record: the Inbox's UIDVALIDITY and the highest UID told."""
        if not any(f.path == m.folder and f.special == "inbox"
                   for f in getattr(self.sessions.get(m.account_id), "folders", [])) \
                and m.folder != "INBOX":
            return False
        mine = self.store.meta(f"bg:{m.account_id}")
        try:
            uv, uid = (int(x) for x in (mine or "").split(":"))
        except ValueError:
            return False
        return uv == self.store.uidvalidity(m.account_id, m.folder) and m.uid <= uid

    def _notify_new(self, acct: Account, result):
        """Chime and say who new mail is from. Never for a folder's first download, nor
        for mail the background check told you about already, nor for mail moved or
        suppressed by a mail rule."""
        suppressed = getattr(result, "suppressed_uids", set()) or set()
        rule_sounds = list(dict.fromkeys(getattr(result, "rule_sounds", ()) or ()))
        if rule_sounds:
            # One refresh can match many rules and messages, each queueing its
            # own sound; played together they talk over each other. A batch
            # gets one sound: the first.
            sounds.play_sound_file(rule_sounds[0])
        for summary, body in getattr(result, "rule_notifications", ()) or ():
            self._deliver_rule_notification(summary, body)
        alerts_added = getattr(result, "rule_alerts_added", 0) or 0
        if alerts_added:
            # Never steal focus when background mail arrives; update status text calmly.
            self._set_status(f"{alerts_added} new rule alert(s). Open View, New Item Alerts to review.")
        for r_err in getattr(result, "rule_errors", ()) or ():
            log.warning("rule processing error in %s: %s", acct.name, r_err)
            self._set_status(f"Mail rule warning: {r_err}")

        fresh = sorted(
            (m for m in result.new
             if not m.seen and m.uid not in suppressed and not self._told_in_background(m)),
            key=lambda m: m.date_ts,
        )
        if result.first or not fresh:
            return
        s = self.cfg.settings
        if s.new_mail_sound:
            sounds.play_new_mail()
        if not s.new_mail_announce:
            return
        latest = fresh[-1]
        who = latest.from_name or latest.from_addr or "unknown sender"
        where = f"In {acct.name}: " if len(self.cfg.accounts) > 1 else ""
        if len(fresh) == 1:
            text = f"{where}New mail from {who}: {latest.subject or 'no subject'}"
        else:
            text = f"{where}{len(fresh)} new messages, the latest from {who}"
        self.say(text)

    def _deliver_rule_notification(self, summary: str, body: str) -> None:
        from .. import background
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error:
            bus = None
        if background.do_not_disturb(bus):
            return
        if bus is not None and background._has_owner(bus, background.NOTIFICATIONS):
            try:
                hints = {"desktop-entry": GLib.Variant("s", self.app.get_application_id() or ""),
                         "category": GLib.Variant("s", "email.arrived"),
                         "suppress-sound": GLib.Variant("b", True)}
                bus.call_sync(background.NOTIFICATIONS, background.NOTIFICATIONS_PATH,
                              background.NOTIFICATIONS, "Notify",
                              GLib.Variant("(susssasa{sv}i)",
                                           ("Postroom", 0, "mail-unread", summary, body, [], hints, -1)),
                              GLib.VariantType("(u)"), Gio.DBusCallFlags.NONE, 2000, None)
                return
            except GLib.Error:
                pass
        self._set_status(f"{summary}: {body}" if body else summary)

    def refresh(self):
        if self._search is not None:
            return self._request_search()
        if not self.account:
            return
        self.say("Checking for mail")
        sess = self._session()
        sess.submit(sess.list_folders, on_done=lambda f, a=self.account: self._folders_loaded(a, f),
                    on_error=self._error)
        self.sync_current(announce_new=True)

    def _periodic_check(self):
        """Check the folder you're in, and every account's Inbox in the background."""
        current = None
        if self.account and self.folder:
            current = (self.account.id, self.folder.path)
            self.sync_current(announce_new=True, quiet=True)
        for acct in self.cfg.accounts:
            sess = self.sessions.get(acct.id)
            if not sess:
                continue
            inbox = next((f.path for f in sess.folders if f.special == "inbox"), "INBOX")
            if (acct.id, inbox) == current:
                continue
            sess.submit(sess.sync_folder, inbox,
                        on_done=lambda r, a=acct, p=inbox: self._background_synced(a, p, r),
                        on_error=lambda e, a=acct: self._quiet_error(a, e))
        return GLib.SOURCE_CONTINUE

    def _background_synced(self, acct: Account, path: str, result):
        self._check_worked(acct)
        if self._search is None and result.changed and self.account and self.folder and \
                (acct.id, path) == (self.account.id, self.folder.path):
            self._populate(self.store.messages(acct.id, path), keep_pos=self.msg_sel.get_selected())
        self._notify_new(acct, result)

    def _set_conversations(self, on: bool):
        self.cfg.settings.conversations = on
        self.cfg.save()
        self._populate(self.messages)
        self.say("Conversations on" if on else "Conversations off")

    def _set_newest_first_inside(self, on: bool):
        self.cfg.settings.newest_first_inside = on
        self.cfg.save()
        self._populate(self.messages)
        self.say("Newest first inside conversations" if on else "Oldest first inside conversations")

    def _set_new_mail_sound(self, on: bool):
        self.cfg.settings.new_mail_sound = on
        self.cfg.save()
        if on:
            sounds.play_new_mail()
        self.say("New mail sound on" if on else "New mail sound off")

    def _set_new_mail_announce(self, on: bool):
        self.cfg.settings.new_mail_announce = on
        self.cfg.save()
        self.say("Announcing new mail" if on else "Not announcing new mail")

    def _browser_dir(self):
        return cache_dir() / "browser-view"

    def _clear_browser_pages(self):
        """Remove the pages made for the browser; they are copies of messages."""
        folder = self._browser_dir()
        if folder.is_dir():
            for page in folder.glob("message-*.html"):
                try:
                    page.unlink()
                except OSError:
                    pass

    def open_in_browser(self):
        """Ctrl+Shift+B: show the open message in the web browser, for one whose layout
        matters or that doesn't read well as text. Nothing is fetched from the internet
        (see mime.BROWSER_POLICY)."""
        if not self.shown:
            return self.say("Open a message first")
        import os
        folder = self._browser_dir()
        try:
            folder.mkdir(parents=True, exist_ok=True)
            os.chmod(folder, 0o700)
            path = folder / f"message-{int(time.time() * 1000)}.html"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(mime.browser_page(self.shown[1]))
        except OSError as e:
            return self._error(e)

        def finished(launcher, result):
            try:
                launcher.launch_finish(result)
            except GLib.Error as e:
                self.say(f"The browser couldn't be opened: {e.message}", True)
        Gtk.FileLauncher(file=Gio.File.new_for_path(str(path))).launch(self, None, finished)
        self.say("Opening this message in your web browser. Pictures from the internet are "
                 "left out.")

    def _display_setting(self, action, value):
        name = action.get_name()
        on = value.get_boolean()
        if name == "allow-scripts" and on:
            self._confirm("Allow JavaScript in HTML mail?",
                          "Every HTML message you open can run code from its sender. Scripts can "
                          "change the message and send information through remote images when enabled.",
                          "_Allow Scripts", lambda: self._apply_display_setting(action, value))
            return
        self._apply_display_setting(action, value)

    def _apply_display_setting(self, action, value):
        name = action.get_name()
        on = value.get_boolean()
        action.set_state(value)
        setattr(self.cfg.settings, name.replace("-", "_"), on)
        self.cfg.save()
        if name == "prefer-html":
            self.shown_key = None
            self._show_selected()
            if on and not WebKit:
                self.say(f"HTML shown as text. {NO_HTML_VIEW}")
            else:
                self.say("HTML view" if on else "Text only")
        else:
            if self._web_open and self.shown and self.cfg.settings.prefer_html:
                self._load_document()
            label = "Remote images" if name == "remote-images" else "JavaScript"
            self.say(f"{label} {'on' if on else 'off'} in HTML view")

    def update_contacts(self):
        sess = self._session()
        if not sess:
            return self.say("No account selected")
        self.say("Updating contacts from Google")
        sess.submit(lambda: sess.import_google_contacts(force=True),
                    on_done=lambda msg: msg and self.say(msg), on_error=self._error)

    # ===== accounts dialogs =================================================================
    def add_account(self):
        from .account_dialog import AccountDialog
        AccountDialog(self, None, self._account_saved).present()

    def _sending_for(self, account_id):
        return any(not win.send_btn.get_sensitive() and
                   win.accounts[win.from_dd.get_selected()].id == account_id
                   for win in self.composers.values())

    def edit_account(self):
        if self.account and self._sending_for(self.account.id):
            return self.say("Wait for sending to finish before editing this account.", True)
        if not self.account:
            return self.say("No account selected")
        from .account_dialog import AccountDialog
        AccountDialog(self, self.account, self._account_saved).present()

    def _account_saved(self, acct: Account, is_new: bool):
        if not is_new and self._sending_for(acct.id):
            first = acct.id not in self._deferred_accounts
            self._deferred_accounts[acct.id] = acct
            if first:
                def later():
                    if self._sending_for(acct.id):
                        return True
                    pending = self._deferred_accounts.pop(acct.id)
                    self._account_saved(pending, False)
                    return False
                GLib.timeout_add(250, later)
            self.say("Account settings will be saved after sending finishes.")
            return
        was_on = self._background_on()
        current = self.cfg.account(acct.id)
        if acct.notify_closed is None and current is not None:
            # The switch wasn't touched, and the question may have been answered while
            # the dialog was open: keep that answer.
            acct.notify_closed = current.notify_closed
        if is_new:
            self.cfg.accounts.append(acct)
        else:
            self.cfg.accounts = [acct if existing.id == acct.id else existing for existing in self.cfg.accounts]
        self.cfg.save()
        self._follow_switches(was_on)
        if not is_new and acct.id in self.sessions:
            self.sessions.pop(acct.id).shutdown()
            self.account = None
        self._reload_accounts(select_id=acct.id)
        self.say(f"Account {acct.name} {'added' if is_new else 'saved'}")

    def remove_account(self):
        if self.account and self._sending_for(self.account.id):
            return self.say("Wait for sending to finish before removing this account.", True)
        acct = self.account
        if not acct:
            return self.say("No account selected")

        def go():
            was_on = self._background_on()
            self.cfg.accounts = [a for a in self.cfg.accounts if a.id != acct.id]
            self.cfg.save()
            self._follow_switches(was_on)
            credentials.forget(acct)
            self.store.forget_account(acct.id)
            self.app.drafts.forget_account(acct.id)
            if hasattr(self.app, "rules_cfg"):
                self.app.rules_cfg.forget_account(acct.id)
            if hasattr(self.app, "rules_state"):
                self.app.rules_state.forget_account(acct.id)
            self.account = None
            self.folder = None
            self.folder_root.remove_all()
            self._reload_accounts()
            self.say(f"Removed {acct.name}")
        self._confirm(f"Remove the account {acct.name}?",
                      "Your mail stays on the server. Only this computer forgets the account.",
                      "_Remove", go)

    # ===== new mail while Postroom is closed ================================================
    def _background_on(self) -> set[str]:
        return {a.id for a in self.cfg.accounts if a.notify_closed is True}

    def _follow_switches(self, was_on: set[str]):
        """Start the background check at login (and now) while any switch is on; stop it
        when all are off (autostart.py)."""
        try:
            autostart.apply(self.cfg, was_on)
        except OSError as e:
            log.warning("following the new-mail switches failed: %s", e)
            self.say("Postroom couldn't set itself up to tell you about new mail while it is "
                     f"closed: {plain_error(e)}", important=True)

    def _ask_about_background(self):
        """Once for each account from before the switch existed: would you like to be told
        about its new mail while Postroom is closed? Nothing is turned on without asking."""
        acct = next((a for a in self.cfg.accounts
                     if a.notify_closed is None and a.id not in self._asking), None)
        if acct is None:
            return
        self._asking.add(acct.id)
        from .common import ask
        ask(self, f"New mail in {acct.name} while Postroom is closed?",
            f"Postroom can now keep watching the Inbox of {acct.name} after you close it, "
            "and tell you when new mail comes: with its sound, spoken words and a "
            "notification. It starts when you log in. You can change this any time in File, "
            "Edit Account.",
            "_Yes, tell me", "_No, thanks",
            lambda yes, a=acct: self._answered_background(a, yes))

    def _answered_background(self, acct: Account, yes: bool):
        self._asking.discard(acct.id)
        current = self.cfg.account(acct.id)
        if current is None or current.notify_closed is not None:
            return self._ask_about_background()
        was_on = self._background_on()
        current.notify_closed = yes
        self.cfg.save()
        self._follow_switches(was_on)
        self.say(f"Postroom will tell you about new mail in {acct.name} while it is closed"
                 if yes else f"Postroom will not tell you about new mail in {acct.name} while it "
                 "is closed. You can change this in File, Edit Account.")
        GLib.timeout_add(1500, lambda: self._ask_about_background() or False)

    def open_message(self, account_id: str, folder: str, uid: int, uidvalidity: int | None = None):
        """Show a message, from a new-mail notification: its account, its folder, the
        message selected, and then read in the reading pane."""
        acct = self.cfg.account(account_id)
        if acct is None:
            return self.say("That account is no longer in Postroom", important=True)
        known = self.store.uidvalidity(account_id, folder)
        if uidvalidity is not None and known is not None and known != uidvalidity:
            # The server numbered the folder anew since: that number may now be another
            # message.
            return self.say("That message is no longer in the Inbox")
        if self._search is not None:
            self.clear_search()
        self._open_target = (account_id, folder, uid)
        self._open_asked = time.monotonic()
        self._read_when_loaded = None
        if not (self.account and self.account.id == account_id):
            row = next((r for r in self._account_rows() if r.account.id == account_id), None)
            if row is not None:
                self.account_list.select_row(row)
        if self.folder and self.folder.path == folder:
            self._show_target()
            self.sync_current()
            return
        self._inbox_when_loaded = None
        if not self._open_folder(folder):
            self._inbox_when_loaded = account_id

    def _account_rows(self):
        i = 0
        while (row := self.account_list.get_row_at_index(i)) is not None:
            yield row
            i += 1

    def _open_folder(self, path: str) -> bool:
        for i in range(self.folder_model.get_n_items()):
            f = self.folder_model.get_item(i).get_item().folder
            if f and f.path == path:
                self.folder_sel.set_selected(i)
                self.focus_messages()
                return True
        return False

    def _show_target(self):
        target = self._open_target
        if not target or not (self.account and self.folder and
                              (self.account.id, self.folder.path) == target[:2]):
            return
        for i in range(self.msg_model.get_n_items()):
            item = self.msg_model.get_item(i).get_item()
            if any(m.key == target for m in item.messages):
                self._open_target = None
                self._read_when_loaded = item.message.key
                select_and_focus(self.msg_view, i)
                if self.shown_key == item.message.key and self.shown is not None:
                    self._read_when_loaded = None
                    self.focus_reading()
                return

    # ===== helpers ==========================================================================
    def _confirm(self, message: str, detail: str, ok_label: str, on_ok):
        from .common import confirm
        confirm(self, message, detail, "_Cancel", ok_label, on_ok)

    def show_shortcuts(self):
        from .pickers import ShortcutsWindow
        ShortcutsWindow(self).present()

    # ===== mail rules, alerts and Outbox ====================================================
    def create_rule_from_selected(self):
        msgs = self._selected_messages()
        if not msgs:
            return self.say("Select a message first, or use File, Manage Rules and Alerts")
        from .rules_ui import CreateRuleWindow
        is_sent = bool(self.folder and self.folder.special == "sent")
        CreateRuleWindow(self, msgs, is_sent_folder=is_sent).present()

    def open_rules_menu_for_parsed(self, pm: mime.ParsedMessage):
        if not self.cfg.accounts:
            return self.say("Add an account first", True)
        acct = self.account or self.cfg.accounts[0]
        syn = Message(account_id=acct.id, folder=self.folder.path if self.folder else "INBOX",
                      uid=0, subject=pm.subject, from_addr=pm.from_, to=pm.to, cc=pm.cc)
        from .rules_ui import CreateRuleWindow
        CreateRuleWindow(self, [syn], is_sent_folder=True).present()

    def quick_always_move(self, by_sender: bool):
        msgs = self._selected_messages()
        if not msgs:
            return self.say("Select a message first")
        from .rules_ui import QuickAlwaysMoveWindow
        QuickAlwaysMoveWindow(self, msgs, by_sender=by_sender).present()

    def explain_rules_for_selected(self):
        it = self._selected_item()
        if it is None:
            return self.say("Select a message first")
        from .rules_ui import ExplainRulesWindow
        ExplainRulesWindow(self, it.message).present()

    def open_run_rules_now(self):
        if not self.cfg.accounts:
            return self.say("Add an account first", True)
        from .rules_ui import RunRulesWindow
        RunRulesWindow(self, account=self.account or self.cfg.accounts[0],
                       initial_folder=self.folder.path if self.folder else "INBOX",
                       selected_messages=self._selected_messages() or None).present()

    def open_manage_rules(self):
        if not self.cfg.accounts:
            return self.say("Add an account first", True)
        from .rules_ui import RulesManagerWindow
        RulesManagerWindow(self, initial_account=self.account or self.cfg.accounts[0]).present()

    def open_new_item_alerts(self):
        from .rules_ui import NewItemAlertsWindow
        NewItemAlertsWindow(self).present()

    def open_outbox(self):
        from .rules_ui import OutboxWindow
        OutboxWindow(self).present()

    def _periodic_outbox(self):
        self.dispatch_due_outbox()
        return GLib.SOURCE_CONTINUE

    _OUTBOX_MAX_ATTEMPTS = 5

    def _outbox_send_failed(self, rules_state, item, draft, store_error: str,
                            spoken_error: str | None = None):
        """A scheduled send failed in a way that may pass (network down, server
        busy): schedule another attempt with a growing delay and SAY what
        happened. After the attempt cap the message is marked failed for good,
        also spoken. DeliveryUncertain never comes here: it is never retried
        automatically, because the message may already have been delivered."""
        subject = draft.subject or "(no subject)"
        attempts = int(item.get("attempts") or 0) + 1
        if attempts > self._OUTBOX_MAX_ATTEMPTS:
            rules_state.update_outbox_status(item["draft_id"], "failed", store_error)
            self.say(f"Scheduled message '{subject}' could not be sent after "
                     f"{self._OUTBOX_MAX_ATTEMPTS} tries and will not be tried again: "
                     f"{spoken_error or store_error}", important=True)
            return
        delay = min(3600, 300 * (2 ** (attempts - 1)))
        rules_state.retry_outbox(item["draft_id"], time.time() + delay, store_error)
        when = time.strftime("%-I:%M %p", time.localtime(time.time() + delay))
        self.say(f"Scheduled message '{subject}' failed to send: "
                 f"{spoken_error or store_error}. It will be tried again at {when}.",
                 important=True)

    def dispatch_due_outbox(self, force_draft_id: str | None = None):
        rules_state = getattr(self.app, "rules_state", None)
        if rules_state is None:
            return
        if force_draft_id:
            item = rules_state.get_outbox_item(force_draft_id)
            items = [item] if item else []
        else:
            items = rules_state.due_outbox()
        for item in items:
            did = item["draft_id"]
            if did in self._outbox_inflight:
                continue
            try:
                _a, draft, _cur = self.app.drafts.load(did)
            except KeyError:
                rules_state.remove_outbox(did)
                continue
            if did in self.composers:
                # The person is writing in this draft at this moment (its
                # window is open and autosaving). Never send it out from
                # under them: it stays scheduled and goes on a later pass,
                # once the window is closed or they send it themselves.
                if force_draft_id:
                    self.say("That message is open for editing. Close it to send it.",
                             important=True)
                continue
            acct = self.cfg.account(item["account"])
            sess = self.sessions.get(item["account"]) if acct else None
            if acct is None or sess is None:
                self._outbox_send_failed(rules_state, item, draft,
                                         "Sending account is not available.")
                continue
            self._outbox_inflight.add(did)
            rules_state.update_outbox_status(did, "sending")

            def _done(result, did=did, draft=draft, sess=sess, acct=acct):
                self._outbox_inflight.discard(did)
                if result and result.refused:
                    rules_state.update_outbox_status(
                        did, "partial",
                        "Refused for: " + ", ".join(result.refused),
                    )
                    self._set_status(f"Outbox partial delivery for '{draft.subject}': refused {', '.join(result.refused)}")
                    return
                rules_state.remove_outbox(did)
                self._set_status(f"Sent scheduled Outbox message: {draft.subject or '(no subject)'}")
                if result is not None:
                    sess.submit(
                        sess.file_sent_copy, draft, result.raw,
                        on_done=lambda w: w and self._set_status(w),
                        on_error=lambda _e: self._set_status(
                            "Scheduled message was sent, but its Sent copy could not be confirmed."
                        ),
                    )

            def _err(err, did=did, draft=draft, item=item):
                from .. import sending as _sending
                self._outbox_inflight.discard(did)
                if isinstance(err, _sending.DeliveryUncertain):
                    rules_state.update_outbox_status(did, "uncertain", str(err))
                    self.say(f"Scheduled message '{draft.subject or '(no subject)'}' may or "
                             f"may not have been sent: {plain_error(err)}. It will not be "
                             "tried again automatically; check Sent first.", important=True)
                else:
                    self._outbox_send_failed(rules_state, item, draft, str(err), plain_error(err))

            sess.submit(sess.send, draft, on_done=_done, on_error=_err)

    def say(self, text: str, important: bool = False):
        self._set_status(text)
        announce(self, text, important)

    def _error(self, e: Exception):
        log.warning("error: %s", e)
        self.say(plain_error(e), important=True)

    def _unexpected(self, e: Exception):
        """A mistake in Postroom itself, with nothing else to report it (session.unexpected_error)."""
        self.say(plain_error(e), important=True)

    def _quiet_error(self, acct: Account, e: Exception):
        """A check made by itself (every few minutes) failed. Said once, not every time:
        while a computer is offline, the same words every two minutes over whatever
        you are doing helped nobody. Said again only after a check has worked."""
        log.warning("%s: checking failed: %s", acct.name, e)
        if acct.id in self._failing:
            self._set_status(plain_error(e))
            return
        self._failing.add(acct.id)
        self._error(e)

    def _check_worked(self, acct: Account):
        if acct.id in self._failing:
            self._failing.discard(acct.id)
            self.say(f"{acct.name} can be reached again")

    def _set_status(self, text: str):
        self.status.set_text(text)

    def _update_status(self):
        if not self.folder:
            return
        unread = sum(1 for m in self.messages if not m.seen)
        parts = [self.folder.display_name, f"{len(self.messages)} search results" if self._search else f"{len(self.messages)} messages"]
        if unread:
            parts.append(f"{unread} unread")
        if getattr(self, "last_sync", None):
            parts.append("checked " + time.strftime("%-I:%M %p", time.localtime(self.last_sync)))
        self._set_status(", ".join(parts))

    def prepare_close(self):
        for composer in list(self.composers.values()):
            if not composer.send_btn.get_sensitive() and not getattr(composer, "send_stalled", False):
                composer.present()
                composer._say("Wait for sending to finish before quitting Postroom.", True)
                return False
            if not composer.save_draft(quiet=True):
                composer.present()
                return False
        for composer in list(self.composers.values()):
            composer.destroy()
        return True

    def _on_close(self, *_):
        if not self.prepare_close():
            return True
        self._clear_browser_pages()
        w, h = self.get_default_size()
        self.cfg.settings.window_width, self.cfg.settings.window_height = w, h
        self.cfg.save()
        for s in self.sessions.values():
            s.shutdown()
        # Closing the main window ends Postroom, whatever else is still open:
        # a window left over (a finished dialog, say) kept GTK, and so Postroom,
        # running with nothing to see (December 21, 2026).
        app = self.get_application()
        if app is not None:
            GLib.idle_add(lambda: app.quit() and False)
        return False
