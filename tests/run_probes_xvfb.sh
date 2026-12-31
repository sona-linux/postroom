#!/usr/bin/env bash
# Run the AT-SPI probes on a private Xvfb display, reusing the desktop
# session's accessibility bus (a bare dbus-run-session over SSH cannot
# activate org.a11y.Bus under SELinux on SerrebiOS).
set -u
cd -- "$(dirname -- "$0")/.." || exit 1
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
export GTK_A11Y=atspi
unset NO_AT_BRIDGE
result=0
for mod in tests.menu_probe tests.a11y_probe tests.completion_probe tests.rules_probe; do
    echo "=== $mod ==="
    timeout 240 xvfb-run -a python3 -m "$mod" > "/tmp/xvfb-$(basename $mod).log" 2>&1
    st=$?
    echo "$mod exit $st"
    grep -E "^FAIL|FAILED|PASSED" "/tmp/xvfb-$(basename $mod).log" | head -10 || true
    if [ "$st" -ne 0 ]; then result=1; fi
done
exit "$result"
