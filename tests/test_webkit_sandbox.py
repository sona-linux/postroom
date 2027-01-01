"""Telling whether WebKit's sandbox can start, with stand-in bubblewraps."""
import os
import tempfile
import unittest

from postroom import webkit_sandbox


class SandboxTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def bwrap(self, body: str) -> str:
        path = os.path.join(self.dir.name, "bwrap")
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(path, 0o755)
        return path

    def test_a_failing_bubblewrap_is_found(self):
        path = self.bwrap("echo \"bwrap: Can't read /proc/sys/kernel/overflowuid\" >&2; exit 1")
        self.assertTrue(webkit_sandbox.sandbox_fails(env={}, bwrap=path))

    def test_a_working_bubblewrap_is_left_alone(self):
        self.assertFalse(webkit_sandbox.sandbox_fails(env={}, bwrap=self.bwrap("exit 0")))

    def test_no_bubblewrap_is_left_to_webkit(self):
        missing = os.path.join(self.dir.name, "none")
        self.assertFalse(webkit_sandbox.sandbox_fails(env={}, bwrap=missing))

    def test_the_sandbox_turned_off_needs_no_bubblewrap(self):
        path = self.bwrap("exit 1")
        env = {webkit_sandbox.DISABLE_VARIABLE: "1"}
        self.assertFalse(webkit_sandbox.sandbox_fails(env=env, bwrap=path))


if __name__ == "__main__":
    unittest.main()
