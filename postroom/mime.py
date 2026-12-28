"""Turn a raw RFC 822 message into readable text, links and attachments."""
from __future__ import annotations

import base64
import email
import email.header
import html as html_lib
import mimetypes
import re
from bisect import bisect_right
from dataclasses import dataclass, field
from email import policy
from email.message import EmailMessage
from html.parser import HTMLParser
from urllib.parse import unquote

_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.I)


@dataclass
class Attachment:
    filename: str
    content_type: str
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)


@dataclass
class Link:
    text: str
    url: str


@dataclass
class ParsedMessage:
    subject: str = ""
    from_: str = ""
    to: str = ""
    cc: str = ""
    reply_to: str = ""
    date: str = ""
    message_id: str = ""
    references: str = ""
    text: str = ""
    links: list[Link] = field(default_factory=list)
    link_ranges: list[tuple[int, int, str]] = field(default_factory=list)
    targets: dict[str, int] = field(default_factory=dict)
    attachments: list[Attachment] = field(default_factory=list)
    has_html: bool = False
    has_plain: bool = False
    #: The HTML body as it was sent, for opening in a web browser.
    html: str = ""
    # Attached messages are appended to the text but are not in the HTML part.
    attached_text: str = ""
    #: Pictures sent inside the message, by Content-ID: (content type, bytes).
    inline_images: dict[str, tuple[str, bytes]] = field(default_factory=dict)


_BLOCK = {"p", "div", "section", "article", "header", "footer", "main", "aside", "nav", "table",
          "tr", "ul", "ol", "dl", "dt", "dd", "blockquote", "pre", "form", "fieldset", "figure",
          "h1", "h2", "h3", "h4", "h5", "h6", "hr", "address", "center"}
_SKIP = {"script", "style", "head", "title", "template", "svg"}


class _HtmlToText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.links: list[Link] = []
        self.ranges: list[tuple[int, int, str]] = []
        self.targets: dict[str, int] = {}
        self.length = 0
        self.skip = 0
        self.pre = 0
        self.href: str | None = None
        self.link_text: list[str] = []
        self.quote = 0
        # How many newlines the output ends with, and whether it holds anything yet. Kept as
        # it grows: joining everything to look would make a long message take minutes.
        self._tail = 0
        self._any = False

    def _add(self, s: str):
        if not s:
            return
        self.out.append(s)
        self.length += len(s)
        kept = len(s.rstrip("\n"))
        self._tail = len(s) - kept + (0 if kept else self._tail)
        self._any = True

    def _nl(self, n=1):
        if self._any and self._tail < n:
            self._add("\n" * (n - self._tail))

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in _SKIP:
            self.skip += 1
        if self.skip:
            return
        for name in (a.get("id"), a.get("name") if tag == "a" else None):
            if name:
                self.targets.setdefault(name, self.length)
        if tag == "br":
            self._add("\n")
        elif tag == "li":
            self._nl()
            self._add("• ")
        elif tag in ("td", "th"):
            self._add("  ")
        elif tag == "pre":
            self.pre += 1
            self._nl()
        elif tag == "blockquote":
            self.quote += 1
            self._nl(2)
        elif tag in _BLOCK:
            self._nl(2 if tag in ("p", "h1", "h2", "h3", "table", "ul", "ol") else 1)
        elif tag == "a":
            self.anchor_start = self.length
            self.href = (a.get("href") or "").strip()
            self.link_text = []
            self.label = a.get("aria-label") or a.get("title") or self.href
        elif tag == "img":
            alt = (a.get("alt") or a.get("aria-label") or a.get("title") or "").strip()
            if alt:
                self._add(f" {alt} ")
                if self.href:
                    self.link_text.append(alt)

    def handle_endtag(self, tag):
        if tag in _SKIP:
            self.skip = max(0, self.skip - 1)
        elif self.skip:
            return
        elif tag == "pre":
            self.pre = max(0, self.pre - 1)
            self._nl()
        elif tag == "blockquote":
            self.quote = max(0, self.quote - 1)
            self._nl(2)
        elif tag == "a":
            if self.href and re.match(r"(?:(?:https?|mailto):|#.+)", self.href, re.I):
                if not "".join(self.link_text).strip():
                    self._add(self.label)
                    self.link_text.append(self.label)
                text = " ".join("".join(self.link_text).split()) or self.href
                self.links.append(Link(text, self.href))
                self.ranges.append((self.anchor_start, self.length, self.href))
            self.href = None
        elif tag in _BLOCK:
            self._nl(2 if tag in ("p", "h1", "h2", "h3", "table", "ul", "ol") else 1)

    def handle_data(self, data):
        if self.skip:
            return
        if not self.pre:
            data = re.sub(r"\s+", " ", data)
        if self.href is not None:
            self.link_text.append(data)
        self._add(data)

    def text(self, ranges=None, targets=None) -> str:
        raw = "".join(self.out)
        lines = raw.split("\n")
        clean = [ln.strip() if not self.pre else ln.rstrip() for ln in lines]
        text = re.sub(r"\n{3,}", "\n\n", "\n".join(clean)).strip()

        def valid(url):
            return not url.startswith("#") or unquote(url[1:]) in self.targets

        self.links = [link for link in self.links if valid(link.url)]
        if ranges is None or not self.ranges or not text:
            return text

        # Map anchors through line trimming and blank-line collapse. A label can
        # occur in ordinary prose or point to different URLs in the same message.
        starts, ends, shifts = [], [], []
        source = target = 0
        for line, visible in zip(lines, clean):
            if visible.strip():
                content = visible.strip()
                source_start = source + line.index(content)
                target_start = text.index(content, target)
                starts.append(source_start)
                ends.append(source_start + len(content))
                shifts.append(target_start - source_start)
                target = target_start + len(content)
            source += len(line) + 1

        def offset(pos):
            return pos + shifts[bisect_right(starts, pos) - 1]

        for start, end, url in self.ranges:
            if not valid(url):
                continue
            if targets is not None and url.startswith("#"):
                # An empty named anchor often precedes whitespace or a block boundary.
                name = unquote(url[1:])
                pos = self.targets[name]
                line = bisect_right(ends, pos)
                targets[name] = offset(max(pos, starts[line])) if line < len(starts) else len(text)
            label = raw[start:end]
            if label.strip():
                start += len(label) - len(label.lstrip())
                end -= len(label) - len(label.rstrip())
                ranges.append((offset(start), offset(end - 1) + 1, url))
        return text


def html_to_text(html: str, ranges=None, targets=None) -> tuple[str, list[Link]]:
    p = _HtmlToText()
    try:
        p.feed(html)
        p.close()
    except Exception:  # noqa: BLE001 - never fail on bad markup
        pass
    return p.text(ranges, targets), p.links


def _content(part) -> str:
    """A part's text, always as a str. get_content() gives bytes for a part
    that is not text (a mail sent as application/octet-stream, for
    example) and a message for message/rfc822; both used to crash
    opening the mail (December 23, 2026)."""
    if part.get_content_type() == "text/html" and not part.get_content_charset():
        # MIME defaults to ASCII. Many senders put the charset only in the HTML.
        data = part.get_payload(decode=True) or b""
        charset = re.search(rb"""<meta\b[^>]*?\bcharset\s*=\s*["']?([\w.-]+)""", data[:4096], re.I)
        if charset and re.fullmatch(rb"(?:utf-?8|windows-125[0-8]|iso-8859-\d+|shift_jis|gb18030|big5)", charset[1], re.I):
            try:
                return data.decode(charset[1].decode("ascii"), "replace")
            except (LookupError, UnicodeError, ValueError):
                pass
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.decode("windows-1252", "replace")
    try:
        content = part.get_content()
    except (LookupError, ValueError, AssertionError, KeyError):
        content = part.get_payload(decode=True) or b""
    if isinstance(content, bytes):
        charset = part.get_content_charset() or "utf-8"
        try:
            return content.decode(charset, "replace")
        except LookupError:
            return content.decode("utf-8", "replace")
    if not isinstance(content, str):
        return str(content)
    return content


def _links_in_text(text: str, ranges) -> list[Link]:
    seen, out = set(), []
    for match in _URL_RE.finditer(text):
        u = match.group().rstrip(".,;:")
        ranges.append((match.start(), match.start() + len(u), u))
        if u not in seen:
            seen.add(u)
            out.append(Link(u, u))
    return out


def safe_filename(name: str | None, fallback: str = "attachment") -> str:
    """A sender chooses an attachment's name, so it is cut down to a plain file name before
    it is shown or offered in a Save box: no folders (either kind of slash), no leading dots
    or "~", no control characters. Otherwise a name like ../../.bashrc could save the file
    somewhere other than the folder you chose."""
    name = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable())
    name = name.strip().lstrip(".~ ").strip()
    if len(name) > 150:
        stem, dot, ext = name.rpartition(".")
        name = stem[:150 - len(ext) - 1] + dot + ext if dot and len(ext) <= 10 else name[:150]
    return name or fallback


def _looks_like_text(data: bytes) -> bool:
    """Whether a part sent as "some file" (application/octet-stream) is really text."""
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _is_file(part, top: bool) -> bool:
    """Whether a part is a file to offer in Attachments rather than text to read.
    Besides parts that say so, a picture or other file sent without a name is one
    too (a PDF from a scanner, say): it used to be left out, or shown as a screen
    of nonsense characters when it was the whole message."""
    disp = part.get_content_disposition()
    filename = part.get_filename()
    maintype = part.get_content_maintype()
    if disp == "attachment" or (filename and disp != "inline") or \
            (filename and maintype not in ("text", "image")):
        return True
    if maintype == "image":
        # A picture with a Content-ID belongs to the HTML (see _inline_images).
        return not part.get("Content-ID")
    if maintype in ("text", "multipart", "message"):
        return False
    if top and part.get_content_type() == "application/octet-stream":
        return not _looks_like_text(part.get_payload(decode=True) or b"")
    return True


def _file_name(part) -> str:
    fallback = "attachment" + (mimetypes.guess_extension(part.get_content_type()) or "")
    return safe_filename(part.get_filename(), fallback)


def _attached_messages(msg: EmailMessage):
    """Messages sent inside this one (message/rfc822): a mail forwarded as an
    attachment, or the returned message in a bounce. Not the ones inside those:
    they are read out with the message they came in."""
    if msg.get_content_type() == "message/rfc822":   # the whole mail is one message
        inner = msg.get_payload()
        inner = inner[0] if isinstance(inner, list) and inner else inner
        if isinstance(inner, EmailMessage):
            yield msg, inner
        return
    for part in (msg.iter_parts() if msg.is_multipart() else ()):
        if part.get_content_type() == "message/rfc822":
            inner = part.get_payload()
            inner = inner[0] if isinstance(inner, list) and inner else inner
            if isinstance(inner, EmailMessage):
                yield part, inner
        elif part.get_content_maintype() == "multipart":
            yield from _attached_messages(part)


def _attachments(msg: EmailMessage) -> list[Attachment]:
    out = []
    for part, inner in _attached_messages(msg):
        name = header_text(inner, "Subject") or "attached message"
        name = safe_filename(part.get_filename() or name, "attached message")
        if not name.lower().endswith(".eml"):
            name += ".eml"
        try:
            data = inner.as_bytes()
        except Exception:  # noqa: BLE001 - a broken inner message is still offered
            data = part.get_payload(decode=False) if isinstance(part.get_payload(), str) else b""
            data = data.encode("utf-8", "surrogateescape") if isinstance(data, str) else data
        out.append(Attachment(name, "message/rfc822", data))
    for part in msg.walk():
        if part.is_multipart():
            continue
        if _is_file(part, part is msg):
            data = part.get_payload(decode=True) or b""
            out.append(Attachment(_file_name(part), part.get_content_type(), data))
    return out


def header_text(msg, name: str) -> str:
    """A header as one line of text. Python's own reader fails on some broken
    headers (an address list such as "a, :=?utf-8?b?x()" raises IndexError),
    and that stopped the message from opening at all: such a header is read the
    simple way instead."""
    try:
        text = str(msg.get(name, "") or "")
    except Exception:  # noqa: BLE001 - hostile or broken header
        raw = next((v for k, v in msg.raw_items() if k.lower() == name.lower()), "")
        try:
            text = str(email.header.make_header(email.header.decode_header(str(raw))))
        except Exception:  # noqa: BLE001
            text = str(raw)
    # Bytes that aren't UTF-8 come through as surrogates, which GTK refuses to show.
    text = text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    return " ".join(text.split())


def _mixed_text_parts(msg: EmailMessage, plain) -> list:
    """A message can come as text, a picture, then more text (Apple Mail does this).
    All the text parts at the top are read, in order, not only the first."""
    if msg.get_content_type() != "multipart/mixed":
        return [plain]
    parts = [p for p in msg.iter_parts()
             if p.get_content_type() == "text/plain" and not _is_file(p, False)]
    return parts if plain in parts else [plain]


def _mixed_html(msg: EmailMessage) -> str:
    """Inline parts are consecutive sections, unlike multipart/alternative."""
    if msg.get_content_type() != "multipart/mixed":
        return ""
    sections = []
    for part in msg.iter_parts():
        if part.is_attachment() or part.get_content_maintype() == "message":
            continue
        body = part.get_body(preferencelist=("html", "plain"))
        if body is None or _is_file(body, False):
            continue
        content = _content(body)
        if body.get_content_type() == "text/plain":
            ranges = []
            _links_in_text(content, ranges)
            content = f"<pre>{_linked_text(content, ranges)}</pre>"
        sections.append(content)
    return "<br>".join(sections) if len(sections) > 1 else ""


#: How deep messages inside messages are read out. Deeper ones are still attachments.
_NESTED_DEPTH = 3


def parse(raw: bytes, prefer_html: bool = False, _depth: int = 0) -> ParsedMessage:
    msg = email.message_from_bytes(raw, policy=policy.default)
    h = lambda k: header_text(msg, k)  # noqa: E731
    pm = ParsedMessage(subject=h("Subject"), from_=h("From"), to=h("To"), cc=h("Cc"),
                       reply_to=h("Reply-To"), date=h("Date"), message_id=h("Message-ID"),
                       references=h("References"))
    plain = msg.get_body(preferencelist=("plain",))
    html = msg.get_body(preferencelist=("html",))
    pm.has_plain, pm.has_html = plain is not None, html is not None
    if html is not None:
        pm.html = _mixed_html(msg)
        if pm.html:
            plain = None
        else:
            pm.html = _content(html)
        pm.inline_images = _inline_images(msg)
    # A plain alternative can omit an entire digest's internal navigation.
    use_html = bool(pm.html.strip()) and (prefer_html or plain is None or not _content(plain).strip())
    if use_html or re.search(r"""href\s*=\s*["']?\s*#""", pm.html, re.I):
        pm.text, pm.links = html_to_text(pm.html, pm.link_ranges, pm.targets)
        use_html = use_html or bool(pm.targets)
    if plain is not None and not use_html:
        pm.link_ranges.clear()
        pm.text = "\n\n".join(t for t in (_content(p).replace("\r\n", "\n").strip()
                                           for p in _mixed_text_parts(msg, plain)) if t)
        pm.text = re.sub(r"\n{3,}", "\n\n", pm.text)
        pm.links = _links_in_text(pm.text, pm.link_ranges)
        if html is not None and not pm.links:
            pm.links = [link for link in html_to_text(pm.html)[1] if not link.url.startswith("#")]
    elif html is None and not msg.is_multipart() and (msg.get_content_maintype() == "text" or not _is_file(msg, True)):
        pm.text = _content(msg).strip()
    body_end = len(pm.text)
    if _depth < _NESTED_DEPTH:
        for _part, inner in _attached_messages(msg):
            try:
                sub = parse(inner.as_bytes(), prefer_html, _depth + 1)
            except Exception:  # noqa: BLE001 - it is still offered as an attachment
                continue
            lines = ["---------- Attached message ----------"]
            lines += [f"{k}: {v}" for k, v in (("From", sub.from_), ("Date", sub.date),
                                               ("Subject", sub.subject), ("To", sub.to)) if v]
            pm.text = "\n\n".join(t for t in (pm.text, "\n".join(lines) + "\n\n" + sub.text) if t)
            base = len(pm.text) - len(sub.text)
            pm.link_ranges.extend((base + a, base + b, url) for a, b, url in sub.link_ranges
                                  if not url.startswith("#"))
            existing = {link.url for link in pm.links}
            pm.links += [link for link in sub.links
                         if not link.url.startswith("#") and link.url not in existing]
    pm.attached_text = pm.text[body_end:]
    pm.attachments = _attachments(msg)
    return pm


def _inline_images(msg: EmailMessage) -> dict[str, tuple[str, bytes]]:
    out = {}
    for part in msg.walk():
        cid = str(part.get("Content-ID", "") or "").strip().strip("<>")
        if cid and not part.is_multipart() and part.get_content_maintype() == "image":
            out[cid] = (part.get_content_type(), part.get_payload(decode=True) or b"")
    return out


#: What a web browser is allowed to do with a message opened in it: nothing is fetched from the
#: internet (so a sender can't tell that the message was opened, which is what hidden pictures
#: are for), no script runs and no form is sent. Pictures inside the message itself are shown.
BROWSER_POLICY = ("default-src 'none'; img-src data:; style-src 'unsafe-inline'; font-src data:; "
                  "form-action 'none'; base-uri 'none'")

#: Tags the policy above does not stop. A "refresh" meta tag sends the browser to another
#: address by itself, link can look an address up ahead of time, and base changes where every
#: link in the message goes. None of them is needed to read a message, so they are removed.
_PAGE_TAGS = re.compile(r"<\s*/?\s*(?:meta|link|base)\b[^>]*>?", re.I)


def _without_page_tags(html: str) -> str:
    # Again and again, until nothing is left: removing one tag can join the pieces of another
    # ("<me<meta>ta ...>").
    while True:
        cleaned = _PAGE_TAGS.sub("", html)
        if cleaned == html:
            return cleaned
        html = cleaned


def _reading_text(pm: ParsedMessage) -> tuple[str, list]:
    """Text as Linda should hear it in the reading document. The stored text and
    link list keep the sender's wording, so forwarding still has the addresses.

    Plain mail often puts a label on one line and its address in angle brackets
    on the next ("Check activity" then "<https://...>"). Read as written, Linda
    says the brackets and then the whole long address as the link. Use the label
    as the link text instead and drop that address line. An address in brackets
    with no such label keeps its text, minus the brackets."""
    text = pm.text
    ranges = [[a, b, u] for a, b, u in pm.link_ranges]
    ranges.extend([pos, pos, name] for name, pos in pm.targets.items())
    for r in sorted(ranges, key=lambda x: x[0], reverse=True):
        start, end, url = r
        shown = text[start:end]
        if not re.match(r"https?://\S+$", shown, re.I):
            continue
        bracketed = start > 0 and end < len(text) and text[start - 1] == "<" and text[end] == ">"
        if not bracketed:
            continue
        before = text[:start - 1]
        label, label_start = "", -1
        if before.endswith("\n"):
            label_start = before.rfind("\n", 0, len(before) - 1) + 1
            label = before[label_start:-1].strip()
            if not (1 <= len(label) <= 60 and "http" not in label.lower()
                    and not label.endswith(tuple(".,;:!?"))
                    and not any(a < label_start + len(label) and label_start < b
                                for a, b, _ in ranges if (a, b) != (start, end))):
                label, label_start = "", -1
        if label:
            at, old_len, new_text = label_start, end + 1 - label_start, label
        else:
            at, old_len, new_text = start - 1, end + 1 - (start - 1), shown
        text = text[:at] + new_text + text[at + old_len:]
        delta = len(new_text) - old_len
        for rr in ranges:
            if rr is not r and rr[0] >= at:
                rr[0] += delta
                rr[1] += delta
        r[0], r[1] = at, at + len(new_text)
    return text, sorted((tuple(r) for r in ranges), key=lambda x: (x[0], x[1]))


def _linked_text(text, ranges):
    esc = html_lib.escape
    parts = []
    pos = 0
    for start, end, url in ranges:
        if start == end:
            start = max(start, pos)
            parts.append(esc(text[pos:start]))
            parts.append(f'<span id="{esc(url)}" tabindex="-1"></span>')
            pos = start
            continue
        parts.append(esc(text[pos:start]))
        parts.append(f'<a href="{esc(url)}">{esc(text[start:end])}</a>')
        pos = end
    parts.append(esc(text[pos:]))
    return "".join(parts)


def reading_page(header: str, pm: ParsedMessage, *, focus_body: bool = False) -> str:
    """Build a local document from the same text as the reader. Never embed sender markup."""
    esc = html_lib.escape
    parts = [
        '<!doctype html><meta charset="utf-8"><title>Message</title>'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'
        '<meta http-equiv="x-dns-prefetch-control" content="off">'
        '<meta name="referrer" content="no-referrer">'
        '<style>body{font:1rem sans-serif;white-space:pre-wrap;overflow-wrap:anywhere;'
        'color-scheme:light dark;margin:8px 12px}</style>'
        '<body><p style="margin:0">',
        esc(header.rstrip("\n")),
        # Focus the paragraph itself so Linda starts here and Up reaches the subject.
        '</p><p tabindex="-1" autofocus>' if focus_body else '</p><p>',
    ]
    text, ranges = _reading_text(pm)
    parts.append(_linked_text(text, ranges) if text else "(This message has no text.)")
    parts.append("</p></body>")
    return "".join(parts)


def _message_html(pm: ParsedMessage) -> str:
    def inline(match):
        image = pm.inline_images.get(unquote(match.group(1)))
        if image is None:
            return match.group(0)
        return f"data:{image[0]};base64,{base64.b64encode(image[1]).decode('ascii')}"
    return re.sub(r"cid:([^\s\"'>)]+)", inline, _without_page_tags(pm.html), flags=re.I)


def html_reading_page(header: str, pm: ParsedMessage, *, remote_images: bool, scripts: bool) -> str:
    """Only for an opened message in the ephemeral reader. Never use for exported files."""
    images = "data: https: http:" if remote_images else "data:"
    script = "'unsafe-inline'" if scripts else "'none'"
    policy = (f"default-src 'none'; img-src {images}; script-src {script}; "
              "style-src 'unsafe-inline'; form-action 'none'; base-uri 'none'; object-src 'none'")
    return (
        '<!doctype html><meta charset="utf-8"><title>Message</title>'
        f'<meta http-equiv="Content-Security-Policy" content="{policy}">'
        '<meta http-equiv="x-dns-prefetch-control" content="off">'
        '<meta name="referrer" content="no-referrer">'
        '<style>body{font:1rem sans-serif;overflow-wrap:anywhere;margin:8px 12px}'
        'img{max-width:100%;height:auto}</style>'
        f'<p style="white-space:pre-wrap">{html_lib.escape(header.rstrip())}</p>'
        # Making the entire container focusable hides its descendants from Linda's quick navigation.
        '<p style="margin:0;height:0" tabindex="-1" autofocus>\u200b</p>'
        f'<div>{_message_html(pm)}</div>'
        f'<div style="white-space:pre-wrap">{html_lib.escape(pm.attached_text)}</div>')


def browser_page(pm: ParsedMessage) -> str:
    """A web page of a message, for reading in a browser: the sender's HTML if there is any,
    otherwise the plain text, under a heading with the subject and who it is from. The
    sender's HTML cannot take the browser anywhere by itself: see BROWSER_POLICY and
    _PAGE_TAGS. Links you follow yourself still work."""
    esc = html_lib.escape
    if pm.html.strip():
        body = _message_html(pm)
        if pm.attached_text:
            body += f"<pre>{esc(pm.attached_text)}</pre>"
    else:
        body = f'<pre style="white-space: pre-wrap; font: inherit">{esc(pm.text)}</pre>'
    subject = pm.subject or "(no subject)"
    lines = [("From", pm.from_), ("To", pm.to), ("Cc", pm.cc), ("Date", pm.date)]
    header = "".join(f"<p><b>{name}:</b> {esc(value)}</p>" for name, value in lines if value)
    # x-dns-prefetch-control: browsers look up the address of every link on a page ahead
    # of time, which tells a sender's name server that the message was opened.
    return ("<!DOCTYPE html>\n<html><head><meta charset=\"utf-8\">"
            f"<meta http-equiv=\"Content-Security-Policy\" content=\"{BROWSER_POLICY}\">"
            "<meta http-equiv=\"x-dns-prefetch-control\" content=\"off\">"
            "<meta name=\"referrer\" content=\"no-referrer\">"
            f"<title>{esc(subject)}</title></head><body>"
            f"<h1>{esc(subject)}</h1>{header}<hr>\n{body}\n</body></html>\n")


def human_size(n: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n} {unit}" if unit == "bytes" else f"{n:.0f} {unit}" if n >= 10 else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} bytes"
