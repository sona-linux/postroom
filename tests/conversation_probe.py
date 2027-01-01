"""Conversations in the real window: the message you are on stays the message you are on.
And the menu bar, by Alt alone.

    xvfb-run -a dbus-run-session -- python3 -m tests.conversation_probe

Real keys (xdotool) against the fake server. Mail comes in, and mail is taken away, while
one message is chosen; the row that has the keyboard must go on being that message, and
what Enter opens must be what the row says.
"""
import os
import subprocess
import sys
import tempfile
import time

os.environ["POSTROOM_PROFILE"] = tempfile.mkdtemp()
os.environ["POSTROOM_NO_KEYRING"] = "1"
os.environ.setdefault("GTK_A11Y", "none")

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402

from postroom import autostart, passwords, session, sounds  # noqa: E402
from postroom.config import Account, Config  # noqa: E402
from postroom.ui.common import select_and_focus  # noqa: E402
from tests.fake_imap import FakeClient, _raw  # noqa: E402

session.ImapClient = FakeClient
sounds.play_new_mail = lambda: True  # never play aloud in tests
autostart.start_now = lambda: True
autostart.stop_running = lambda: None

cfg = Config()
acct = Account(name="Personal", email="me@gmail.com", full_name="Me", notify_closed=False)
cfg.accounts.append(acct)
cfg.save()
passwords.store(acct.id, "x", "secret")

from postroom.app import PostroomApp  # noqa: E402

failures = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if not cond else ""), flush=True)
    if not cond:
        failures.append(name)


def body_of(raw):
    return raw.split(b"\n\n", 1)[1].decode().strip()


def press(*keys):
    for k in keys:
        subprocess.run(["xdotool", "key", k], check=True)
        yield 250


def focused(win):
    """The list row that has the keyboard: what a screen reader is on."""
    w = win.get_focus()
    child = w.get_first_child() if w is not None else None
    row = child.get_list_row() if isinstance(child, Gtk.TreeExpander) else None
    return row.get_item() if row is not None else None


def where(win):
    """What the row with the keyboard is, and whether it is also the chosen one."""
    it = focused(win)
    sel = win._selected_item()
    if it is None or sel is None:
        return f"keyboard on {it and it.message.sender}, chosen {sel and sel.message.sender}"
    kind = f"conversation of {len(it.messages)}" if it.is_thread else "message"
    text = f"{kind}: {it.message.sender}, {it.message.subject}, uid {it.message.uid}"
    return text if it is sel else text + f" BUT chosen is uid {sel.message.uid}"


def shown(win):
    b = win.body.get_buffer()
    return b.get_text(b.get_start_iter(), b.get_end_iter(), False)


def mail(frm, subject, body, thread, age=0, seen=False):
    mb = FakeClient.mailbox
    return mb.add("INBOX", _raw(mb.next_uid, f"{frm} <{frm.lower()}@example.com>", subject, body,
                                time.time() - age, thread), {"\\seen"} if seen else set(), thread)


def go_to(win, text):
    """Put the keyboard on the row of one message, by what is written in it."""
    inbox = FakeClient.mailbox.folders["INBOX"]
    uid = next(u for u, (raw, _f) in inbox.items() if body_of(raw) == text)
    for i in range(win.msg_model.get_n_items()):
        it = win.msg_model.get_item(i).get_item()
        if not it.is_thread and it.message.uid == uid:
            select_and_focus(win.msg_view, i)
            return uid
    raise AssertionError(f"no row for {text!r}")


def spoken(win, item):
    for i in range(win.msg_model.get_n_items()):
        row = win.msg_model.get_item(i)
        if row.get_item() is item:
            return win._message_speech(row)
    return ""


def script(win):
    """The test itself; each yield waits that many milliseconds."""
    inbox = FakeClient.mailbox.folders["INBOX"]
    yield 1500
    for wid in subprocess.run(["xdotool", "search", "--onlyvisible", "--name", "Postroom"],
                              capture_output=True, text=True).stdout.split()[-1:]:
        subprocess.run(["xdotool", "windowfocus", "--sync", wid], check=False)
    yield 300
    check("starts on the newest conversation", where(win).startswith("conversation of 3: Ann Lee"), where(win))

    # Alt alone goes to the menus and Escape comes back; Alt as part of something else does not.
    def in_bar():
        f = win.get_focus()
        return f is not None and f.is_ancestor(win.menubar)
    yield from press("Alt_L")
    check("Alt alone goes to the menu bar", in_bar())
    yield from press("Down", "Escape")
    check("Down opened the menu, Escape closed it", in_bar())
    yield from press("Escape")
    check("Escape goes back to the list", where(win).startswith("conversation of 3: Ann Lee"), where(win))
    for other in ("F24", "Control_L", "Shift_L"):
        subprocess.run(["xdotool", "keydown", "Alt_L", "key", other, "keyup", "Alt_L"], check=True)
        yield 300
        check(f"Alt with {other} does not", not in_bar())
    yield from press("F10")
    check("F10 as before", in_bar())
    yield from press("Escape")

    # Each message of a conversation says which one it is.
    yield from press("Right", "Right")
    first = spoken(win, focused(win))
    yield from press("Down", "Down")
    third = spoken(win, focused(win))
    check("the messages of a conversation say their place", "1 of 3" in first and "3 of 3" in third,
          f"{first} / {third}")
    yield from press("Up")
    check("Down and Up reach Bob's message", where(win).startswith("message: Bob"), where(win))
    bob = focused(win).message.uid

    # New mail elsewhere, then in the same conversation.
    mail("Zed", "Something else", "Unrelated.", "t7")
    win.sync_current()
    yield 1200
    check("new mail elsewhere: still on Bob's message", where(win).endswith(f"uid {bob}"), where(win))
    mail("Dan", "Re: Lunch on Friday?", "Can I come?", "t1")
    win.sync_current()
    yield 1200
    check("a new reply in the conversation: still on Bob's message", where(win).endswith(f"uid {bob}"), where(win))
    yield from press("Return")
    yield 600
    check("Enter opens that message", "Count me in." in shown(win), shown(win)[:80])
    yield from press("Escape")
    yield 300
    check("Escape comes back to it", where(win).endswith(f"uid {bob}"), where(win))

    # A message on its own becomes a conversation when its answer comes.
    plan = next(u for u, (raw, _f) in inbox.items() if b"Project plan" in raw)
    for i in range(win.msg_model.get_n_items()):
        if win.msg_model.get_item(i).get_item().message.uid == plan:
            select_and_focus(win.msg_view, i)
    yield 400
    check("on the message Project plan", where(win).startswith("message: Carol"), where(win))
    mail("Eve", "Re: Project plan", "Looks good.", "t2")
    win.sync_current()
    yield 1200
    check("an answer comes to the message you are on: still on that message",
          where(win) == f"message: Carol, Project plan, uid {plan}", where(win))

    # ...and a conversation becomes one message when the rest is taken away.
    eve = next(u for u, (raw, _f) in inbox.items() if body_of(raw) == "Looks good.")
    del inbox[eve]
    win.sync_current()
    yield 1200
    check("the answer is taken away again: still on that message",
          where(win) == f"message: Carol, Project plan, uid {plan}", where(win))

    # Delete one of two: the one that is left is next to it, so that is where you are.
    mail("Eve", "Re: Project plan", "Looks good again.", "t2")
    win.sync_current()
    yield 1200
    yield from press("Delete")
    yield 900
    check("one of two deleted: on the other one of the same conversation",
          "Re: Project plan" in where(win) and "Eve" in where(win) and "BUT" not in where(win), where(win))

    # The newest message of a conversation deleted: on the one before it, not the next conversation.
    go_to(win, "Can I come?")
    yield 400
    last = where(win)
    yield from press("Delete")
    yield 900
    check("the last one of a conversation deleted: on the one before it",
          "Dan" in last and where(win).startswith("message: Ann Lee, Re: Lunch"), f"{last} -> {where(win)}")

    # Chosen, then away to a search and back: still chosen.
    yield from press("Up")
    check("Up from there reaches Bob's message", where(win).endswith(f"uid {bob}"), where(win))
    win._search_place = win._place()
    win._search = object()
    win._populate([m for m in win.messages if m.subject == "This week"])
    yield 300
    win.clear_search()
    yield 600
    check("after a search: still on Bob's message", where(win).endswith(f"uid {bob}"), where(win))

    # A whole conversation stays a whole conversation.
    yield from press("Left", "Left")
    check("Left twice: on the conversation, closed", where(win).startswith("conversation of 3") and
          not win.msg_sel.get_selected_item().get_expanded(), where(win))
    mail("Fay", "Re: Lunch on Friday?", "Me too.", "t1")
    win.sync_current()
    yield 1200
    check("on a closed conversation, a reply comes: still on it, and closed",
          where(win) == "conversation of 4: Fay, Re: Lunch on Friday?, uid " + str(max(inbox)) and
          not win.msg_sel.get_selected_item().get_expanded(), where(win))

    # Newest first inside conversations, and back.
    go_row = win.msg_sel.get_selected_item()
    go_row.set_expanded(True)
    yield 300
    go_to(win, "Count me in.")
    yield 400
    sort = win.lookup_action("newest-first-inside")

    def order():
        found = []
        for i in range(win.msg_model.get_n_items()):
            row = win.msg_model.get_item(i)
            if row.get_parent() is not None:
                found.append((row.get_item().message.from_name, win._message_speech(row).rsplit("message ", 1)[1]))
        return found
    old = order()
    check("oldest first to begin with", [n for n, _ in old] == ["Ann Lee", "Bob Stone", "Ann Lee", "Fay"] and
          old[0][1] == "1 of 4", old)
    sort.change_state(GLib.Variant.new_boolean(True))
    yield 500
    new = order()
    check("newest first: Fay's message is the first", [n for n, _ in new] == ["Fay", "Ann Lee", "Bob Stone", "Ann Lee"]
          and new[0][1] == "1 of 4", new)
    check("turning it on: still on Bob's message", where(win).endswith(f"uid {bob}"), where(win))
    check("it is remembered", Config.load().settings.newest_first_inside is True)
    mail("Gus", "Re: Lunch on Friday?", "Is it still on?", "t1")
    win.sync_current()
    yield 1200
    check("newest first, a reply comes: it is first, and you are still on Bob's message",
          order()[0][0] == "Gus" and where(win).endswith(f"uid {bob}"), f"{order()} {where(win)}")
    yield from press("Left", "Right")
    check("Right from the conversation goes to the newest", "message: Gus" in where(win), where(win))
    yield from press("Return")
    yield 600
    check("Enter opens it", "Is it still on?" in shown(win), shown(win)[:80])
    yield from press("Escape")
    yield 300
    yield from press("Delete")
    yield 900
    check("the first one deleted: on the one below it", "message: Fay" in where(win), where(win))
    sort.change_state(GLib.Variant.new_boolean(False))
    yield 500
    check("turned off: oldest first again", order() == old, order())

    print("ALL PASSED" if not failures else f"{len(failures)} FAILED", flush=True)


app = PostroomApp()


def begin():
    win = app.props.active_window
    if win is None:
        return GLib.SOURCE_CONTINUE
    run = script(win)

    def go():
        try:
            wait = next(run)
        except StopIteration:
            os._exit(1 if failures else 0)
        except BaseException:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            os._exit(1)
        GLib.timeout_add(wait, go)
        return GLib.SOURCE_REMOVE
    go()
    return GLib.SOURCE_REMOVE


GLib.timeout_add(200, begin)
GLib.timeout_add_seconds(90, lambda: (print("FAIL took too long", flush=True), os._exit(1)))
sys.exit(app.run([]))
