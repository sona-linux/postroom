"""Whether WebKitGTK can start its sandbox here.

WebKitGTK 6.0 starts its helpers inside bubblewrap, always by the full path it was built
with. Where bubblewrap cannot work, as in a proot container such as LinDeck's, WebKit stops
the whole program the first time a message is shown, before any window appears. Postroom
checks first and shows mail as text instead.
"""
from __future__ import annotations

import os
import subprocess

#: Where WebKitGTK looks for bubblewrap; it does not search PATH, so a shim earlier on PATH
#: (LinDeck puts one in /usr/local/bin) does not help it.
BWRAP = "/usr/bin/bwrap"

#: Set by you to run WebKit without its sandbox; then it does not need bubblewrap.
DISABLE_VARIABLE = "WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS"


def sandbox_fails(env=None, bwrap: str = BWRAP) -> bool:
    """True when WebKit would try bubblewrap and bubblewrap cannot start."""
    env = os.environ if env is None else env
    if env.get(DISABLE_VARIABLE):
        return False
    if not os.access(bwrap, os.X_OK):
        return False  # WebKit built without bubblewrap: nothing for Postroom to check.
    try:
        done = subprocess.run([bwrap, "--ro-bind", "/", "/", "true"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return True
    return done.returncode != 0
