"""Mail and passwords stay private."""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("POSTROOM_PROFILE", tempfile.mkdtemp())
os.environ["POSTROOM_NO_KEYRING"] = "1"

from postroom import mime, passwords  # noqa: E402
from postroom.store import Store  # noqa: E402


class PrivateTests(unittest.TestCase):
    def test_mail_cache_is_only_yours(self):
        with tempfile.TemporaryDirectory() as d:
            old = os.umask(0o022)
            try:
                store = Store(Path(d) / "cache" / "cache.db")
                store.save_body("a", "INBOX", 1, b"Subject: private\r\n\r\nbank details")
            finally:
                os.umask(old)
            for name in ("cache.db", "cache.db-wal"):
                path = Path(d) / "cache" / name
                if path.exists():
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, name)
            store.db.close()

    def test_password_moved_to_the_keyring_leaves_no_copy_in_the_file(self):
        passwords.store("acct1", "x", "old-password")       # no keyring: the file
        self.assertIn("acct1", json.loads(passwords._file().read_text()))
        secret = Mock()
        with patch.object(passwords, "_keyring_available", return_value=True), \
                patch.object(passwords, "Secret", secret):
            passwords.store("acct1", "x", "new-password")
        secret.password_store_sync.assert_called_once()
        self.assertNotIn("acct1", json.loads(passwords._file().read_text()))
        self.assertNotIn("old-password", passwords._file().read_text())

    def test_reading_page_only_uses_visible_text_and_safe_links(self):
        pm = mime.parse(b'Content-Type: text/html\r\n\r\n'
                        b'<img src="https://tracker.example/pixel"><script>bad()</script>'
                        b'<a href="javascript:bad()">ignore</a>'
                        b'<a href="https://example.org/?a=1&amp;b=2">A &amp; B</a>')
        self.assertNotIn("autofocus", mime.reading_page("Subject: preview\n", pm))
        page = mime.reading_page("Subject: <img>\n", pm, focus_body=True)
        self.assertIn('Subject: &lt;img&gt;</p><p tabindex="-1" autofocus>ignore', page)
        self.assertIn('<a href="https://example.org/?a=1&amp;b=2">A &amp; B</a>', page)
        self.assertEqual(page.count("<a "), 1)
        self.assertNotIn("tracker.example", page)
        self.assertNotIn("bad()", page)
        self.assertIn("default-src 'none'", page)
        self.assertIn('http-equiv="x-dns-prefetch-control" content="off"', page)

    def test_plain_label_line_becomes_the_link_text(self):
        pm = mime.parse(b"Content-Type: text/plain\r\n\r\n"
                        b"A new sign-in on Linux\r\n\r\n\r\nserrebi101@gmail.com\r\n"
                        b"Check activity\r\n<https://accounts.example/abc?x=1>\r\n\r\n"
                        b"You can also see security activity at\r\n"
                        b"https://myaccount.example/notifications\r\n")
        self.assertNotIn("\n\n\n", pm.text)
        self.assertIn("<https://accounts.example/abc?x=1>", pm.text)  # forwarding keeps it
        page = mime.reading_page("", pm)
        self.assertIn('<a href="https://accounts.example/abc?x=1">Check activity</a>', page)
        self.assertNotIn("&lt;https://accounts.example", page)
        self.assertIn('<a href="https://myaccount.example/notifications">'
                      'https://myaccount.example/notifications</a>', page)

    def test_bracketed_address_without_a_label_loses_only_the_brackets(self):
        pm = mime.parse(b"Content-Type: text/plain\r\n\r\nSee <https://example.org/x> now\r\n")
        page = mime.reading_page("", pm)
        self.assertIn('<a href="https://example.org/x">https://example.org/x</a>', page)
        self.assertNotIn("&lt;https://example.org", page)

    def test_browser_page_does_not_look_links_up_ahead(self):
        page = mime.browser_page(mime.parse(
            b"Content-Type: text/html\r\n\r\n<a href='https://tracker.example/x'>hi</a>"))
        head = page.split("</head>", 1)[0]
        self.assertIn('http-equiv="x-dns-prefetch-control" content="off"', head)
        self.assertIn('name="referrer" content="no-referrer"', head)
        self.assertLess(head.index("Content-Security-Policy"), head.index("x-dns-prefetch-control"))

    def test_html_reader_options_are_independent(self):
        pm = mime.parse(b'Content-Type: text/html\r\n\r\n'
                        b'<h2>News</h2><img src="cid:logo"><img src="https://example.org/banner">'
                        b'<meta http-equiv="refresh" content="5"><script>document.title="News"</script>')
        pm.inline_images["logo"] = ("image/png", b"sample")
        for images in (False, True):
            for scripts in (False, True):
                page = mime.html_reading_page("Subject: <img>", pm, remote_images=images, scripts=scripts)
                self.assertEqual("img-src data: https: http:" in page, images)
                self.assertEqual("script-src 'unsafe-inline'" in page, scripts)
                self.assertIn("form-action 'none'", page)
                self.assertIn("data:image/png;base64,", page)
                self.assertIn("<h2>News</h2>", page)
                self.assertIn("Subject: &lt;img&gt;", page)
                self.assertNotIn('http-equiv="refresh"', page)
        self.assertNotIn("example.org/banner", mime.reading_page("", pm))
        self.assertIn(mime.BROWSER_POLICY, mime.browser_page(pm))


if __name__ == "__main__":
    unittest.main()
