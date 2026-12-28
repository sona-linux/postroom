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

    def test_digest_navigation_in_both_views(self):
        raw = (b'Content-Type: multipart/alternative; boundary=B\r\n\r\n'
               b'--B\r\nContent-Type: text/plain\r\n\r\nTopics: News\r\n'
               b'--B\r\nContent-Type: text/html\r\n\r\n'
               b'<a name="topics"></a><p>Topics</p><table><tr><td>1.</td>'
               b'<td><a href="#item%201"> News </a></td></tr></table>'
               b'<h2 id="item 1">News</h2><p>Details</p><a href="#topics">Top</a>'
               b'<a href="#missing">Missing</a>\r\n--B--\r\n')
        for prefer_html in (False, True):
            pm = mime.parse(raw, prefer_html)
            self.assertEqual([link.url for link in pm.links], ["#item%201", "#topics"])
            self.assertEqual(pm.targets, {"topics": 0, "item 1": pm.text.rindex("News")})
            page = mime.reading_page("", pm)
            self.assertIn('<a href="#item%201">News</a>', page)
            self.assertIn('<span id="item 1" tabindex="-1"></span>News', page)
            self.assertIn('<a href="#topics">Top</a>', page)
            self.assertNotIn("#missing", page)
            html = mime.html_reading_page("", pm, remote_images=False, scripts=False)
            self.assertIn('<h2 id="item 1">News</h2>', html)
            self.assertIn('<a name="topics">', html)

    def test_mixed_sections_and_image_links(self):
        alt = "A detailed description " * 6
        pm = mime.parse((f'Content-Type: multipart/mixed; boundary=B\r\n\r\n'
                         f'--B\r\nContent-Type: text/plain\r\n\r\n<First>\r\n'
                         f'--B\r\nContent-Type: text/html\r\n\r\n'
                         f'<a href="https://example.org"><img src="CID:x%40y" alt="{alt}"></a>'
                         f'<a href="https://example.org/next" aria-label="Next"></a>\r\n'
                         f'--B\r\nContent-Type: image/png\r\nContent-ID: <x@y>\r\n\r\npic\r\n'
                         f'--B\r\nContent-Type: text/html\r\n\r\n<p>Last</p>\r\n'
                         f'--B\r\nContent-Type: text/html\r\nContent-Disposition: attachment\r\n\r\n'
                         f'Separate\r\n--B--\r\n').encode())
        self.assertEqual([link.text for link in pm.links], [alt.strip(), "Next"])
        for page in (mime.reading_page("", pm), mime.browser_page(pm)):
            self.assertLess(page.index("&lt;First&gt;"), page.index(alt.strip()))
            self.assertLess(page.index(alt.strip()), page.index("Last"))
            self.assertNotIn("Separate", page)
        self.assertIn("data:image/png;base64,cGlj", mime.browser_page(pm))

    def test_empty_alternative_falls_back_to_content(self):
        for plain, html, prefer_html in [(b"", b"<p>Content</p>", False), (b"Content", b"", True)]:
            raw = (b"Content-Type: multipart/alternative; boundary=B\r\n\r\n"
                   b"--B\r\nContent-Type: text/plain\r\n\r\n" + plain +
                   b"\r\n--B\r\nContent-Type: text/html\r\n\r\n" + html + b"\r\n--B--\r\n")
            self.assertEqual(mime.parse(raw, prefer_html).text, "Content")

    def test_html_charset_and_script_free_fallback(self):
        for markup in (b'<meta charset="windows-1252">caf\xe9', b'caf\xc3\xa9'):
            pm = mime.parse(b'Content-Type: text/html\r\n\r\n' + markup +
                            b'<script>ignore()</script><noscript> Details</noscript>')
            self.assertEqual(pm.text, "caf\u00e9 Details")
            self.assertIn("caf\u00e9", mime.browser_page(pm))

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
