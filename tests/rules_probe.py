"""Real-key Linda/AT-SPI audit of the mail rules dialogs.

Run with no screen of its own:
    xvfb-run -a dbus-run-session -- python3 -m tests.rules_probe

Drives the fake account with xdotool keys only, prints every focus and
announcement a screen reader (Linda/Orca via AT-SPI) receives, and fails if
any focused control has no name or the rules windows never appear.
"""
import os
import re
import subprocess
import sys
import time

import gi

gi.require_version("Atspi", "2.0")
from gi.repository import Atspi, GLib  # noqa: E402

os.environ["GTK_A11Y"] = "atspi"
os.environ.pop("NO_AT_BRIDGE", None)

KEYS = [
    ("start", None),
    ("Ctrl+3 messages", "ctrl+3"),
    ("Down select message", "Down"),
    ("Message menu", "alt+m"),
    ("Mnemonic Unread", "u"),
    ("Mnemonic Rules", "u"),
    ("wait submenu", None), ("wait submenu", None),
    ("Expand Rules submenu", "Right"),
    ("Open Create Rule", "Return"),
    ("Tab", "Tab"), ("Tab", "Tab"), ("Tab", "Tab"), ("Tab", "Tab"),
    ("Tab", "Tab"), ("Tab", "Tab"),
    ("Escape Create Rule", "Escape"),
    ("File menu", "alt+f"),
    ("Seek Manage Rules", "SEEK_MANAGE"),
    ("Tab to New Rule", "Tab"),
    ("Open Wizard", "Return"),
    ("Tab", "Tab"), ("Tab", "Tab"), ("Tab", "Tab"), ("Tab", "Tab"),
    ("Tab", "Tab"), ("Tab", "Tab"),
    ("Escape Wizard", "Escape"),
    ("Escape Manage", "Escape"),
]

log: list[str] = []
latest_focus = [""]


def describe(acc) -> str:
    try:
        role = acc.get_role_name()
        name = acc.get_name() or ""
        desc = acc.get_description() or ""
        s = f"{role}: {name}"
        if desc:
            s += f" — {desc}"
        return s
    except GLib.Error as e:
        return f"(gone: {e.message})"


def on_focus(event):
    if event.detail1:
        text = describe(event.source)
        latest_focus[0] = text
        log.append("  focus → " + text)


def on_announce(event):
    text = event.any_data if isinstance(event.any_data, str) else str(event.any_data)
    log.append(f"  says  → {text}")


def main():
    Atspi.init()
    app = subprocess.Popen([sys.executable, "-m", "tests.fake_app"],
                           env=dict(os.environ, GTK_A11Y="atspi"),
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    fl = Atspi.EventListener.new(on_focus)
    fl.register("object:state-changed:focused")
    al = Atspi.EventListener.new(on_announce)
    al.register("object:announcement")
    loop = GLib.MainLoop()
    steps = iter(KEYS)

    def next_step():
        try:
            label, key = next(steps)
        except StopIteration:
            loop.quit()
            return False
        log.append(f"[{label}]")
        if key == "SEEK_MANAGE":
            seek_manage(0)
            return False
        if key:
            subprocess.run(["xdotool", "key", "--clearmodifiers", key], check=False)
        GLib.timeout_add(800, next_step)
        return False

    def seek_manage(tries):
        if "Manage Rules and Alerts" in latest_focus[0]:
            subprocess.run(["xdotool", "key", "--clearmodifiers", "Return"], check=False)
            GLib.timeout_add(800, next_step)
            return False
        if tries >= 12:
            GLib.timeout_add(800, next_step)
            return False
        subprocess.run(["xdotool", "key", "--clearmodifiers", "Down"], check=False)
        GLib.timeout_add(400, lambda: seek_manage(tries + 1))
        return False

    GLib.timeout_add(4000, next_step)
    GLib.timeout_add(90000, loop.quit)
    loop.run()
    app.terminate()
    try:
        out = app.communicate(timeout=5)[0]
    except subprocess.TimeoutExpired:
        app.kill()
        out = ""
    print("\n".join(log))
    if out.strip():
        print("app output:", out.strip()[:2000])
    failures = []
    # Only controls reached inside a rules window count: the main window's
    # pre-existing pane stops are audited by tests.a11y_probe, not here.
    seen_rules = False
    scoped = []
    for line in log:
        if "Create Rule" in line or "Manage Rules and Alerts" in line:
            seen_rules = True
        if seen_rules:
            scoped.append(line)
    unnamed = [line for line in scoped if "focus →" in line
               and re.search(r"→ [a-z ]+:\s*(\[|$)", line.strip())]
    for line in unnamed:
        print("FAIL nothing to read:", line.strip())
    failures += unnamed
    joined = "\n".join(log)
    for wanted in ("Create Rule", "Manage Rules and Alerts", "5. Finish"):
        if wanted not in joined:
            print(f"FAIL rules window never reached: {wanted}")
            failures.append(wanted)
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
