# -*- coding: utf-8 -*-
"""
VitePDF: saved emails (.eml) and Markdown files (.md) to PDF.

  1. the file is read on this computer,
  2. everything that could run or reach out is taken out of it,
  3. Microsoft Edge, which is already part of Windows, draws the cleaned page
     without a window and prints it to a PDF,
  4. attached pictures, PDFs and emails are added behind it as extra pages.

Edge is always started with every route to the internet closed. Pictures an
email keeps on the internet are left out and shown as empty boxes. Nothing is
ever fetched: no picture, no link, no script, no tracking dot. The source
file is never changed.

Created by Atanu Sarkar. Made with Claude.
"""

import base64
import email
import email.policy
import email.utils
import html as html_mod
import io
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.parse
from pathlib import Path

MAX_EML = 60 * 1024 * 1024            # the email file
MAX_HTML = 8 * 1024 * 1024            # its HTML text
MAX_PARTS = 400
MAX_DEPTH = 8
MAX_PICTURE = 15 * 1024 * 1024        # one picture inside the email
MAX_EMBED = 45 * 1024 * 1024          # all pictures put into the page together
MAX_ATTACHED_PDF_PAGES = 300
EDGE_SECONDS = 90
MAX_INNER = 12                        # emails attached to the email that are drawn as well
MAX_INNER_DEPTH = 3
LONG_PAGE_MM = 5000                   # tallest page a PDF reader accepts is a little over this

PICTURE_TYPES = {"image/png": "png", "image/jpeg": "jpeg", "image/jpg": "jpeg", "image/gif": "gif",
                 "image/webp": "webp", "image/bmp": "bmp"}


class Problem(Exception):
    """Something the user should be told in plain words."""


# --------------------------------------------------------------------------
# Reading the email
# --------------------------------------------------------------------------

class Mail:
    def __init__(self):
        self.subject = self.sender = self.to = self.cc = self.date = ""
        self.html = None                  # text of the HTML body, if any
        self.text = None                  # text of the plain body, if any
        self.inline = {}                  # content id -> (mime type, bytes)
        self.files = []                   # [(name, mime type, bytes)] real attachments
        self.inner = []                   # emails attached to this email, as Mail objects
        self.parts = 0
        self.notes = []


def _clean_line(value, limit=600):
    value = "" if value is None else str(value)
    value = re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()
    return value if len(value) <= limit else value[:limit - 1] + "…"


def _when(value):
    try:
        d = email.utils.parsedate_to_datetime(str(value))
        text = "%d %s %d, %02d:%02d" % (d.day, d.strftime("%b"), d.year, d.hour, d.minute)
        off = d.utcoffset()
        if off is not None:
            minutes = int(off.total_seconds() // 60)
            sign = "+" if minutes >= 0 else "-"
            text += " (UTC%s%02d:%02d)" % (sign, abs(minutes) // 60, abs(minutes) % 60)
        return text
    except Exception:
        return _clean_line(value, 80)


def _bytes_of(part):
    try:
        data = part.get_payload(decode=True)
        return data if isinstance(data, bytes) else b""
    except Exception:
        return b""


def _text_of(part):
    try:
        return part.get_content()
    except Exception:
        raw = _bytes_of(part)
        for enc in (part.get_content_charset() or "utf-8", "utf-8", "latin-1"):
            try:
                return raw.decode(enc)
            except Exception:
                continue
        return raw.decode("latin-1", "replace")


def read_mail(data):
    """bytes of an .eml file -> Mail"""
    if len(data) > MAX_EML:
        raise Problem("The email file is larger than %d MB." % (MAX_EML // (1024 * 1024)))
    try:
        msg = email.message_from_bytes(data, policy=email.policy.default)
    except Exception as e:
        raise Problem("This file could not be read as an email (%s)." % type(e).__name__)
    if not (msg["From"] or msg["Subject"] or msg["Date"] or msg["To"]) and not msg.is_multipart():
        raise Problem("This file does not look like an email.")
    budget = {"parts": 0, "inner": 0}
    return _read_message(msg, 0, budget)


def _looks_like_mail(data):
    head = data[:4000].decode("latin-1", "replace").lower()
    return sum(1 for k in ("\nfrom:", "\nsubject:", "\ndate:", "\nto:", "\nmime-version:", "\nreceived:")
               if k in "\n" + head) >= 2


def _read_message(msg, level, budget):
    m = Mail()
    m.subject = _clean_line(msg["Subject"]) or "(no subject)"
    m.sender = _clean_line(msg["From"])
    m.to = _clean_line(msg["To"], 1500)
    m.cc = _clean_line(msg["Cc"], 1500)
    m.date = _when(msg["Date"]) if msg["Date"] else ""

    def inner(sub_msg, name):
        """An email attached to this email: drawn too, within limits; otherwise only listed."""
        if level + 1 > MAX_INNER_DEPTH or budget["inner"] >= MAX_INNER or sub_msg is None:
            m.files.append((name or "attached email.eml", "message/rfc822", b""))
            return
        budget["inner"] += 1
        try:
            child = _read_message(sub_msg, level + 1, budget)
            m.inner.append(child)
            m.files.append((name or (child.subject[:80] + ".eml"), "message/rfc822", b""))
        except Exception:
            m.files.append((name or "attached email.eml", "message/rfc822", b""))

    def walk(part, depth):
        budget["parts"] += 1
        m.parts = budget["parts"]
        if budget["parts"] > MAX_PARTS or depth > MAX_DEPTH:
            if "too many parts" not in m.notes:
                m.notes.append("too many parts")
            return
        ctype = (part.get_content_type() or "").lower()
        disp = (part.get_content_disposition() or "").lower()
        name = _clean_line(part.get_filename() or "", 180)
        if ctype == "message/rfc822":
            sub = None
            try:
                got = part.get_payload()
                sub = got[0] if isinstance(got, list) and got else None
            except Exception:
                sub = None
            inner(sub, name)
            return
        if part.is_multipart():
            for sub in part.iter_parts():
                walk(sub, depth + 1)
            return
        is_file = disp == "attachment" or (name and disp != "inline" and not ctype.startswith("text/"))
        if ctype == "text/html" and not is_file and m.html is None:
            m.html = _text_of(part)
            return
        if ctype == "text/plain" and not is_file and m.text is None:
            m.text = _text_of(part)
            return
        data_ = _bytes_of(part)
        if name.lower().endswith(".eml") and len(data_) <= MAX_EML and _looks_like_mail(data_):
            try:                                             # an email attached as an ordinary file
                inner(email.message_from_bytes(data_, policy=email.policy.default), name)
                return
            except Exception:
                pass
        cid = _clean_line(part["Content-ID"] or "", 300).strip("<> ")
        if cid and ctype in PICTURE_TYPES:
            # Gmail marks a picture pasted into the text as "attachment" and still gives it an
            # id. Whether it is shown in the text or added behind is decided when the page is
            # built: a picture the text never uses is treated as attached.
            m.inline[cid] = (ctype, data_, name)
            return
        m.files.append((name or "attachment", ctype, data_))

    walk(msg, 0)
    return m


# --------------------------------------------------------------------------
# Making the email's HTML safe
# --------------------------------------------------------------------------

DROP_WHOLE = {"script", "iframe", "frame", "frameset", "object", "embed", "applet", "link", "meta", "base",
              "video", "audio", "source", "track", "svg", "math", "template", "canvas", "portal",
              "input", "button", "select", "textarea", "option", "title", "head", "noembed", "xml",
              "param", "bgsound", "marquee", "dialog", "slot", "picture"}
# Tags that hold nothing themselves. Some readers of HTML wrongly put the rest of the page inside
# them, so they are taken away while whatever sits inside them is kept.
DROP_SHELL = {"embed", "source", "track", "param", "bgsound", "input", "link", "meta", "base", "frame",
              "keygen", "area", "wbr"}
KEEP_TEXT_ONLY = {"form", "noscript", "body", "html", "label", "fieldset", "blink", "layer", "ilayer"}
URL_ATTRS = {"href", "src", "background", "poster", "action", "formaction", "data", "ping", "srcset",
             "lowsrc", "dynsrc", "longdesc", "usemap", "cite", "manifest", "codebase", "classid",
             "profile", "icon", "xlink:href"}
_CSS_URL = re.compile(r"url\s*\(\s*(['\"]?)(.*?)\1\s*\)", re.I | re.S)
_CSS_BAD = re.compile(r"@import[^;]*;?|expression\s*\([^;}]*|behavior\s*:|-moz-binding\s*:|@font-face\s*\{[^}]*\}|"
                      r"image-set\s*\(|@charset[^;]*;?|@namespace[^;]*;?|@page[^{;]*\{[^}]*\}", re.I | re.S)
_CSS_VH = re.compile(r"(?<![\w.#-])(\d+(?:\.\d+)?|\.\d+)(?:[dsl]?vh|vmax|vb)\b", re.I)
_DATA_PICTURE = re.compile(r"^data:image/(png|jpeg|jpg|gif|webp|bmp);base64,[A-Za-z0-9+/=\s]+$", re.I)


def clean_css(css):
    if not css:
        return ""
    css = re.sub(r"/\*.*?\*/", "", str(css), flags=re.S)
    # Escapes are written out first, so that a hidden word (u\\72l for url) is seen for what it is.
    def unescape(mo):
        try:
            return chr(int(mo.group(1), 16)) if mo.group(1) else mo.group(2)
        except (ValueError, OverflowError):
            return ""
    for _ in range(3):
        if "\\" not in css:
            break
        css = re.sub(r"\\(?:([0-9a-fA-F]{1,6})\s?|(.))", unescape, css, flags=re.S)
    css = css.replace("\\", "")
    css = css.replace("<", "").replace("\x00", "")
    css = _CSS_BAD.sub("", css)

    def swap(mo):
        return mo.group(0) if _DATA_PICTURE.match(mo.group(2).strip()) else "none"

    css = _CSS_URL.sub(swap, css)
    # Sizes given in "page heights" are tied to an A4 page, whatever paper the email is drawn on.
    css = _CSS_VH.sub(lambda mo: "%.2fmm" % (float(mo.group(1)) * 2.69), css)
    # position:fixed would repeat a block on every printed page
    css = re.sub(r"position\s*:\s*(fixed|sticky)", "position:static", css, flags=re.I)
    return css


def _data_uri(ctype, data):
    return "data:%s;base64,%s" % (ctype, base64.b64encode(data).decode("ascii"))


def clean_html(source, inline, counts):
    """The email's HTML -> (style text, body HTML), with nothing left that can run,
    load from elsewhere or submit. counts gets what was found."""
    import lxml.html
    from lxml import etree
    if len(source) > MAX_HTML:
        raise Problem("The email's content is too large to draw (more than %d MB of text)."
                      % (MAX_HTML // (1024 * 1024)))
    source = source.replace("\x00", "")
    try:
        doc = lxml.html.document_fromstring(source)
    except Exception:
        try:
            doc = lxml.html.document_fromstring("<html><body>" + html_mod.escape(source) + "</body></html>")
        except Exception:
            raise Problem("The email's content could not be read.")
    styles = []
    for el in doc.iter("style"):
        styles.append(clean_css(el.text or ""))
    budget = [MAX_EMBED]
    body = doc.find("body")
    if body is None:
        body = doc
    for el in list(body.iter()):
        if not isinstance(el.tag, str):                      # comments, processing instructions
            parent = el.getparent()
            if parent is not None:
                tail = el.tail
                el.tail = None
                prev = el.getprevious()
                parent.remove(el)
                if tail:
                    if prev is not None:
                        prev.tail = (prev.tail or "") + tail
                    else:
                        parent.text = (parent.text or "") + tail
            continue
        tag = el.tag.lower()
        if ":" in tag:                                       # o:p, v:shape and the like
            el.drop_tag() if tag.startswith(("o:", "w:", "st1:")) else el.drop_tree()
            continue
        if tag == "style":
            el.drop_tree()
            continue
        if tag in DROP_SHELL:
            counts["removed"] = counts.get("removed", 0) + 1
            el.text = None if not (el.text or "").strip() else el.text
            el.drop_tag()
            continue
        if tag in DROP_WHOLE:
            counts["removed"] = counts.get("removed", 0) + 1
            if tag == "script":
                counts["scripts"] = counts.get("scripts", 0) + 1
            el.drop_tree()
            continue
        if tag in KEEP_TEXT_ONLY and el is not body:
            el.drop_tag()
            continue
        for key in list(el.attrib.keys()):
            low = key.lower()
            val = el.attrib[key]
            if low.startswith("on") or low in ("srcdoc", "sandbox", "target", "download", "contenteditable",
                                               "autofocus", "tabindex", "accesskey", "is", "nonce",
                                               "integrity", "crossorigin", "referrerpolicy", "loading"):
                del el.attrib[key]
                continue
            if low == "style":
                el.attrib[key] = clean_css(val)
                continue
            if low in URL_ATTRS and not (tag == "img" and low == "src") and not (tag == "a" and low == "href"):
                del el.attrib[key]
                continue
        if tag == "a":
            href = (el.attrib.get("href") or "").strip()
            plain = re.sub(r"[\x00-\x20]+", "", href).lower()
            if not plain.startswith(("http://", "https://", "mailto:", "tel:")):
                if "href" in el.attrib:
                    del el.attrib["href"]
            else:
                counts["links"] = counts.get("links", 0) + 1
        elif tag == "img":
            src = (el.attrib.get("src") or "").strip()
            new = None
            if src.lower().startswith("cid:"):
                cid = urllib.parse.unquote(src[4:]).strip("<> ")
                got = inline.get(cid)
                if got and len(got[1]) <= MAX_PICTURE and budget[0] >= len(got[1]):
                    budget[0] -= len(got[1])
                    new = _data_uri(got[0], got[1])
                    counts["inside"] = counts.get("inside", 0) + 1
                    counts.setdefault("used", set()).add(cid)
            elif _DATA_PICTURE.match(src) and len(src) <= MAX_PICTURE * 4 // 3 and budget[0] >= len(src):
                budget[0] -= len(src)
                new = re.sub(r"\s+", "", src)
                counts["inside"] = counts.get("inside", 0) + 1
            if new:
                el.attrib["src"] = new
                continue

            def number(v):
                mo = re.match(r"\s*(\d+)\s*(px)?\s*$", v or "", re.I)
                return int(mo.group(1)) if mo else None

            wide, high = number(el.attrib.get("width")), number(el.attrib.get("height"))
            tiny = (wide is not None and wide <= 3) or (high is not None and high <= 3)
            flat = re.sub(r"[\x00-\x20]+", "", src)
            is_remote = flat.lower().startswith(("http:", "https:", "//"))
            look = re.sub(r"\s+", "", el.attrib.get("style") or "").lower()
            if re.search(r"(?:^|;)(?:max-)?(?:width|height):[0-3](?:px)?(?:;|!|$)", look) or \
                    "display:none" in look or "visibility:hidden" in look:
                tiny = True
            if is_remote and not tiny and wide is None and high is None and \
                    not (el.attrib.get("alt") or "").strip():
                # No size and no description: a picture nobody is meant to see. With an address
                # that does not end like a picture file, it is a tracking dot.
                path = urllib.parse.urlsplit(flat).path.lower()
                if not path.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")) or \
                        re.search(r"track|pixel|beacon|/open|/o\.gif|/wf/|spacer", path):
                    tiny = True
            if tiny or not src:
                if is_remote:
                    counts["trackers"] = counts.get("trackers", 0) + 1
                el.drop_tree()                               # a tracking dot: never loaded
                continue
            if is_remote:
                counts["outside"] = counts.get("outside", 0) + 1
            mark = etree.Element("span")
            alt = _clean_line(el.attrib.get("alt") or "", 80)

            def styled(name):
                mo = re.search(r"(?:^|;)%s:(\d+)px" % name, look)
                return int(mo.group(1)) if mo else None

            wide = wide if wide is not None else styled("width")
            high = high if high is not None else styled("height")
            if wide is not None and wide < 130:
                # A small picture such as an icon: an empty box of the same size keeps the layout.
                mark.set("class", "vp-nopic vp-small")
                mark.set("style", "width:%dpx;height:%dpx" % (max(8, wide), max(8, min(high or wide, 130))))
                mark.text = ""
            elif wide is not None:
                # A larger picture of known size: a box of that size, with its description inside.
                mark.set("class", "vp-nopic vp-sized")
                mark.set("style", "width:%dpx;height:%dpx" % (min(wide, 640), max(18, min(high or 40, 400))))
                mark.text = "[picture not loaded%s]" % (": " + alt if alt else "")
            else:
                mark.set("class", "vp-nopic")
                mark.text = "[picture not loaded%s]" % (": " + alt if alt else "")
            mark.tail = el.tail
            parent = el.getparent()
            if parent is not None:
                parent.replace(el, mark)
    inner = (body.text or "")
    inner = html_mod.escape(inner, quote=False)
    for child in body:
        inner += lxml.html.tostring(child, encoding="unicode")
    return "\n".join(s for s in styles if s.strip()), inner


# --------------------------------------------------------------------------
# The page that gets printed
# --------------------------------------------------------------------------

CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"

PAGE_CSS = """
@page { size: A4; margin: 14mm 12mm; }
html, body { margin: 0; padding: 0; background: #ffffff; }
body { font-family: "Segoe UI", Arial, Helvetica, sans-serif; font-size: 10.5pt; color: #1b1b1f;
       -webkit-print-color-adjust: exact; print-color-adjust: exact; }
.vp-mail { overflow-wrap: anywhere; max-width: 100%; }
.vp-mail img { max-width: 100% !important; height: auto !important; }
.vp-mail table { max-width: 100% !important; }
.vp-mail pre, .vp-plain { white-space: pre-wrap; overflow-wrap: anywhere; font-family: Consolas, "Courier New", monospace;
       font-size: 9.5pt; margin: 0; }
.vp-nopic { display: inline-block; border: 0.75pt dashed #b0b0b6; color: #5c5f66; font-size: 8.5pt;
       padding: 2pt 6pt; border-radius: 3pt; white-space: nowrap; overflow-wrap: normal; font-family: "Segoe UI", Arial, sans-serif;
       font-weight: 400; line-height: 1.3; background: #ffffff; }
.vp-small { padding: 0; box-sizing: border-box; vertical-align: middle; background: transparent; }
.vp-sized { box-sizing: border-box; max-width: 100%; overflow: hidden; white-space: normal; text-align: center;
       vertical-align: middle; background: transparent; }
.vp-att { break-before: page; }
"""

HEAD_CSS = """
#vp-head, #vp-head * { all: unset !important; }
#vp-head { display: block !important; border-bottom: 1.5pt solid #b3262a !important; padding: 0 0 8pt !important;
       margin: 0 0 12pt !important; font-family: "Segoe UI", Arial, Helvetica, sans-serif !important;
       color: #1b1b1f !important; font-size: 9.5pt !important; }
#vp-head h1 { display: block !important; font-size: 15pt !important; margin: 0 0 7pt !important;
       font-weight: 600 !important; line-height: 1.25 !important; overflow-wrap: anywhere !important; }
#vp-head table { display: table !important; border-collapse: collapse !important; }
#vp-head tr { display: table-row !important; }
#vp-head td { display: table-cell !important; padding: 1pt 0 !important; vertical-align: top !important;
       overflow-wrap: anywhere !important; }
#vp-head td.k { color: #5c5f66 !important; padding-right: 10pt !important; white-space: nowrap !important; }
#vp-head p { display: block !important; font-size: 8.5pt !important; color: #5c5f66 !important; margin: 6pt 0 0 !important; }
.vp-att { break-before: page; }
.vp-att h2 { font-size: 10pt; color: #5c5f66; font-weight: 600; margin: 0 0 8pt; }
.vp-att img { max-width: 100%; max-height: 240mm; }
"""


def _size_text(n):
    if n >= 1024 * 1024:
        return "%.1f MB" % (n / (1024.0 * 1024.0))
    return "%d KB" % max(1, round(n / 1024.0))


def _pdf_locked(data):
    """True when an attached PDF needs a password to open."""
    try:
        import pikepdf
        try:
            pikepdf.open(io.BytesIO(data)).close()
            return False
        except pikepdf.PasswordError:
            return True
    except Exception:
        return False


def build_page(mail, counts, long=False, header=True):
    """Mail -> (complete HTML text, [bytes of attached PDFs to add behind])"""
    e = html_mod.escape
    style_text, body_html = "", ""
    if mail.html is not None and mail.html.strip():
        style_text, body_html = clean_html(mail.html, mail.inline, counts)
        counts["kind"] = "html"
    elif mail.text is not None:
        body_html = '<div class="vp-plain">%s</div>' % e(mail.text[:MAX_HTML], quote=False)
        counts["kind"] = "plain"
    else:
        body_html = '<p style="color:#5c5f66">This email has no text.</p>'
        counts["kind"] = "empty"

    used = counts.get("used", set())
    files = list(mail.files)
    for cid, (ctype, data, name) in mail.inline.items():
        if cid not in used:                      # a picture the text never shows: treat it as attached
            files.append((name or "picture", ctype, data))
    rows = [("From", mail.sender), ("To", mail.to), ("Cc", mail.cc), ("Date", mail.date)]
    locked = set()
    for i, (n, c, d) in enumerate(files):
        if (c == "application/pdf" or n.lower().endswith(".pdf")) and d[:5] == b"%PDF-" and _pdf_locked(d):
            locked.add(i)
    if files:
        rows.append(("Attached", ", ".join("%s%s%s" % (n, " (%s)" % _size_text(len(d)) if d else "",
                                                       " [password-protected, not added]" if i in locked else "")
                                           for i, (n, _c, d) in enumerate(files[:40]))
                     + (" and more" if len(files) > 40 else "")))
    if locked:
        counts["att_pdf_locked"] = len(locked)
    head = "".join('<tr><td class="k">%s</td><td>%s</td></tr>' % (k, e(v)) for k, v in rows if v)
    notes = []
    if counts.get("outside"):
        n = counts["outside"]
        notes.append("%d picture%s stored on the internet %s not loaded."
                     % (n, "" if n == 1 else "s", "was" if n == 1 else "were"))
    extra, pdfs, budget = [], [], MAX_EMBED
    for i, (name, ctype, data) in enumerate(files):
        low = name.lower()
        if i in locked:
            continue
        if ctype in PICTURE_TYPES and data and len(data) <= MAX_PICTURE and budget >= len(data):
            budget -= len(data)
            extra.append('<div class="vp-att"><h2>Attached: %s</h2><img src="%s" alt=""></div>'
                         % (e(name), _data_uri(ctype, data)))
            counts["att_pictures"] = counts.get("att_pictures", 0) + 1
        elif (ctype == "application/pdf" or low.endswith(".pdf")) and data[:5] == b"%PDF-":
            pdfs.append((name, data))
        else:
            counts["att_other"] = counts.get("att_other", 0) + 1
    note_html = "".join('<p>%s</p>' % e(n) for n in notes)
    head_html = ("<div id=\"vp-head\"><h1>%s</h1><table>%s</table>%s</div>" % (e(mail.subject), head, note_html)
                 if header else "")
    page = ("<!DOCTYPE html>\n<html><head><meta charset=\"utf-8\"><meta name=\"referrer\" content=\"no-referrer\">"
            "<meta http-equiv=\"Content-Security-Policy\" content=\"%s\">"
            "<title>%s</title><style>%s</style>%s<style>%s</style>%s</head><body>"
            "%s<div class=\"vp-mail\">%s</div>%s</body></html>"
            % (CSP, e(mail.subject), PAGE_CSS,
               ("<style>%s</style>" % style_text.replace("</", "<\\/")) if style_text else "",
               HEAD_CSS, ("<style>%s</style>" % LONG_CSS) if long else "",
               head_html, body_html, "".join(extra)))
    return page, pdfs


# --------------------------------------------------------------------------
# Printing with Edge, without a window and without the internet
# --------------------------------------------------------------------------

def find_browser():
    """-> (path, name) of Edge, or of Chrome if Edge is missing."""
    found = []
    if os.name == "nt":
        roots = [os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"),
                 os.environ.get("LOCALAPPDATA")]
        for sub, name in ((r"Microsoft\Edge\Application\msedge.exe", "Edge"),
                          (r"Google\Chrome\Application\chrome.exe", "Chrome")):
            for root in roots:
                if root:
                    p = Path(root) / sub
                    if p.is_file():
                        found.append((str(p), name))
        try:
            import winreg
            for exe, name in (("msedge.exe", "Edge"), ("chrome.exe", "Chrome")):
                for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                    try:
                        with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\\" + exe) as k:
                            p = winreg.QueryValue(k, None)
                            if p and Path(p).is_file():
                                found.append((p, name))
                    except OSError:
                        pass
        except Exception:
            pass
        found.sort(key=lambda f: f[1] != "Edge")
    else:
        for exe in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser"):
            p = shutil.which(exe)
            if p:
                found.append((p, "Edge" if "edge" in exe else "Chrome"))
    return found[0] if found else (None, None)


LONG_CSS = "@page { size: 210mm %dmm !important; margin: 14mm 12mm !important; }" % LONG_PAGE_MM


def long_page_ready():
    try:
        import pypdfium2, pikepdf            # noqa: F401
        from PIL import Image                # noqa: F401
        return True
    except Exception:
        return False


def trim_pages(data, keep_mm=14):
    """Cut the empty paper below the last drawn line off every page. Only the page edge
    moves; nothing that was drawn is touched."""
    import pikepdf
    import pypdfium2 as pdfium
    from PIL import Image, ImageChops
    scale = 0.5
    bottoms = []
    doc = pdfium.PdfDocument(data)
    try:
        for i in range(len(doc)):
            page = doc[i]
            img = page.render(scale=scale).to_pil().convert("RGB")
            box = ImageChops.difference(img, Image.new("RGB", img.size, (255, 255, 255))).getbbox()
            bottoms.append((box[3] / scale) if box else None)
            page.close()
    finally:
        doc.close()
    pdf = pikepdf.open(io.BytesIO(data))
    try:
        keep = keep_mm * 72 / 25.4
        for page, bottom in zip(pdf.pages, bottoms):
            x0, y0, x1, y1 = [float(v) for v in page.mediabox]
            used = (x1 - x0) * 1.4142 if bottom is None else bottom + keep      # nothing drawn: one A4
            cut = max(y0, y1 - max(used, 120))
            # The page is moved down so that its lower edge is at zero again, links included.
            page.contents_add(pikepdf.Stream(pdf, ("q 1 0 0 1 0 %.3f cm\n" % -cut).encode("ascii")), prepend=True)
            page.contents_add(pikepdf.Stream(pdf, b"\nQ\n"))
            for annot in page.get("/Annots", []):
                try:
                    r = [float(v) for v in annot["/Rect"]]
                    annot["/Rect"] = pikepdf.Array([r[0], r[1] - cut, r[2], r[3] - cut])
                    if "/QuadPoints" in annot:
                        q = [float(v) for v in annot["/QuadPoints"]]
                        annot["/QuadPoints"] = pikepdf.Array([v - cut if i % 2 else v for i, v in enumerate(q)])
                    dest = annot.get("/Dest")
                    if isinstance(dest, pikepdf.Array) and len(dest) >= 4 and str(dest[1]) == "/XYZ":
                        dest[3] = float(dest[3]) - cut       # close enough for a jump inside the email
                except Exception:
                    pass
            for key in ("/MediaBox", "/CropBox"):
                page[key] = pikepdf.Array([x0, y0, x1, y1 - cut])
            for key in ("/TrimBox", "/BleedBox", "/ArtBox"):
                if key in page:
                    del page[key]
        buf = io.BytesIO()
        pdf.save(buf)
        return buf.getvalue()
    finally:
        pdf.close()


def print_page(page_html, browser=None, seconds=EDGE_SECONDS):
    """HTML text -> PDF bytes. The browser runs hidden, with its own empty profile, with
    every route to the internet closed, and is given only this one local file."""
    path, name = (browser, "browser") if browser else find_browser()
    if not path:
        raise Problem("Microsoft Edge was not found on this computer. It is needed to draw the page.")
    work = Path(tempfile.mkdtemp(prefix="vitepdf-eml-"))
    try:
        src = work / "mail.html"
        out = work / "mail.pdf"
        src.write_text(page_html, encoding="utf-8")
        base = [path,
                "--disable-gpu", "--no-first-run", "--no-default-browser-check", "--disable-extensions",
                "--disable-sync", "--disable-background-networking", "--disable-component-update",
                "--disable-default-apps", "--disable-client-side-phishing-detection", "--no-pings",
                "--disable-domain-reliability", "--disable-breakpad", "--disable-features=Translate,"
                "OptimizationHints,MediaRouter,AutofillServerCommunication,InterestFeedContentSuggestions",
                "--user-data-dir=" + str(work / "profile"),
                "--print-to-pdf=" + str(out)]
        # No route out, ever: every name lookup fails, and anything else is sent to a dead address.
        base += ["--host-resolver-rules=MAP * ~NOTFOUND",
                 "--proxy-server=http://127.0.0.1:9", "--proxy-bypass-list=<-loopback>"]
        flags = 0x08000000 if os.name == "nt" else 0           # no console window
        if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0:
            base.append("--no-sandbox")                        # only ever true on a Linux test machine
        last = ""
        for head in (["--headless=new", "--no-pdf-header-footer"],
                     ["--headless", "--print-to-pdf-no-header"]):
            try:
                if out.exists():
                    out.unlink()
            except OSError:
                pass
            try:
                res = subprocess.run(base + head + [src.as_uri()], stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, timeout=seconds, creationflags=flags)
                last = "exit %s" % res.returncode
            except subprocess.TimeoutExpired:
                last = "no answer after %d seconds" % seconds
            except OSError as e:
                last = type(e).__name__
            for _ in range(20):                                # the file can appear a moment later
                if out.is_file() and out.stat().st_size > 200:
                    break
                time.sleep(0.1)
            if out.is_file():
                data = out.read_bytes()
                if data[:5] == b"%PDF-":
                    return data, name
        raise Problem("%s could not draw the page (%s)." % (name, last))
    finally:
        for _ in range(5):
            shutil.rmtree(work, ignore_errors=True)
            if not work.exists():
                break
            time.sleep(0.3)


# --------------------------------------------------------------------------
# Putting it together
# --------------------------------------------------------------------------

def _draw(mail, counts, browser, level=0, long=False, header=True):
    """One email -> PDF bytes, followed by the emails attached to it. Each email is drawn on
    its own, so the styles of one can never change the look of another."""
    own = {}
    page, pdfs = build_page(mail, own, long, header)
    main, name = print_page(page, browser)
    if long:
        main = trim_pages(main)
    counts["browser"] = name
    counts["drawn"] = counts.get("drawn", 0) + 1
    if level == 0:
        counts["kind"] = own.get("kind")
    for key in ("inside", "outside", "trackers", "links", "scripts", "removed", "att_pictures", "att_other", "att_pdf_locked"):
        if own.get(key):
            counts[key] = counts.get(key, 0) + own[key]
    counts["page_bytes"] = counts.get("page_bytes", 0) + len(page.encode("utf-8"))
    out = [main]
    for name_, data in pdfs:
        out.append((name_, data))
    for child in mail.inner:
        try:
            out.extend(_draw(child, counts, browser, level + 1, long, True))
        except Problem:
            counts["inner_failed"] = counts.get("inner_failed", 0) + 1
    return out


def join_pdf(pieces, title, counts):
    """[PDF bytes of an email | (name, bytes of an attached PDF)] -> one PDF"""
    import pikepdf
    pdf = pikepdf.new()
    added = 0
    counts["pages"] = 0
    opened = []                              # the pieces stay open until the result is saved
    try:
        for piece in pieces:
            attached = isinstance(piece, tuple)
            data = piece[1] if attached else piece
            try:
                extra = pikepdf.open(io.BytesIO(data))
                opened.append(extra)
                n = len(extra.pages)
                if attached and added + n > MAX_ATTACHED_PDF_PAGES:
                    counts["att_pdf_skipped"] = counts.get("att_pdf_skipped", 0) + 1
                    continue
                pdf.pages.extend(extra.pages)
                if attached:
                    added += n
                    counts["att_pdf"] = counts.get("att_pdf", 0) + 1
                else:
                    counts["pages"] += n
            except Exception:
                if not attached:
                    raise Problem("The drawn email could not be put together.")
                counts["att_pdf_skipped"] = counts.get("att_pdf_skipped", 0) + 1
        counts["att_pdf_pages"] = added
        try:
            pdf.docinfo["/Title"] = title[:200]
            pdf.docinfo["/Producer"] = "VitePDF"
        except Exception:
            pass
        buf = io.BytesIO()
        pdf.save(buf)
        return buf.getvalue()
    finally:
        for extra in opened:
            try:
                extra.close()
            except Exception:
                pass


def email_to_pdf(data, long=False, header=True, browser=None):
    """bytes of an .eml file -> (PDF bytes, counts). Nothing is written to disk here."""
    counts = {}
    if long and not long_page_ready():
        long = False
    counts["long"] = bool(long)
    counts["bytes"] = len(data)
    mail = read_mail(data)
    counts["parts"] = mail.parts
    pieces = _draw(mail, counts, browser, long=long, header=header)
    counts["inner"] = counts["drawn"] - 1
    final = join_pdf(pieces, mail.subject, counts)
    counts["pdf_bytes"] = len(final)
    return final, counts


# --------------------------------------------------------------------------
# Markdown (.md) to PDF
# --------------------------------------------------------------------------

MD_CSS = """
.vp-mail { font-family: "Segoe UI", Arial, Helvetica, sans-serif; font-size: 10.5pt; line-height: 1.5; color: #1b1b1f; }
.vp-mail h1, .vp-mail h2, .vp-mail h3, .vp-mail h4, .vp-mail h5, .vp-mail h6 { font-weight: 600; line-height: 1.25;
       margin: 16pt 0 6pt; break-after: avoid; }
.vp-mail h1 { font-size: 20pt; border-bottom: 0.75pt solid #d0d0d6; padding-bottom: 4pt; margin-top: 0; }
.vp-mail h2 { font-size: 15pt; border-bottom: 0.75pt solid #e2e2e8; padding-bottom: 3pt; }
.vp-mail h3 { font-size: 12.5pt; } .vp-mail h4, .vp-mail h5, .vp-mail h6 { font-size: 10.5pt; }
.vp-mail p { margin: 0 0 8pt; } .vp-mail ul, .vp-mail ol { margin: 0 0 8pt; padding-left: 20pt; }
.vp-mail li { margin: 2pt 0; } .vp-mail a { color: #0b57d0; text-decoration: none; }
.vp-mail code { font-family: Consolas, "Courier New", monospace; font-size: 9.5pt; background: #f3f3f6;
       padding: 0.5pt 3pt; border-radius: 2pt; }
.vp-mail pre { background: #f6f6f9; border: 0.75pt solid #e2e2e8; border-radius: 4pt; padding: 8pt 10pt;
       margin: 0 0 10pt; white-space: pre-wrap; overflow-wrap: anywhere; break-inside: avoid; }
.vp-mail pre code { background: transparent; padding: 0; }
.vp-mail blockquote { margin: 0 0 8pt; padding: 2pt 0 2pt 10pt; border-left: 2.5pt solid #c8c8d0; color: #4a4d55; }
.vp-mail table { border-collapse: collapse; margin: 0 0 10pt; }
.vp-mail th, .vp-mail td { border: 0.75pt solid #c8c8d0; padding: 4pt 8pt; text-align: left; vertical-align: top; }
.vp-mail th { background: #f3f3f6; font-weight: 600; } .vp-mail tr { break-inside: avoid; }
.vp-mail hr { border: 0; border-top: 0.75pt solid #d0d0d6; margin: 12pt 0; }
.vp-mail img { max-width: 100% !important; height: auto !important; }
"""

MAX_MD = 4 * 1024 * 1024


def _local_pictures(html_text, base_dir, counts):
    """Pictures named in a Markdown file by a path inside its own folder are read from disk
    and put into the page. Nothing outside that folder is read."""
    if not base_dir:
        return html_text
    base = Path(base_dir).resolve()
    budget = [MAX_EMBED]
    kinds = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
             ".webp": "image/webp", ".bmp": "image/bmp"}

    def swap(mo):
        src = html_mod.unescape(mo.group(2)).strip()
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", src) or src.startswith(("//", "\\\\", "#")):
            return mo.group(0)
        try:
            p = (base / urllib.parse.unquote(src.split("?")[0].split("#")[0])).resolve()
            p.relative_to(base)                               # must stay inside the folder
            ctype = kinds.get(p.suffix.lower())
            if not ctype or not p.is_file():
                return mo.group(0)
            size = p.stat().st_size
            if size > MAX_PICTURE or size > budget[0]:
                return mo.group(0)
            budget[0] -= size
            counts["local_pictures"] = counts.get("local_pictures", 0) + 1
            return '%s"%s"' % (mo.group(1), _data_uri(ctype, p.read_bytes()))
        except (OSError, ValueError):
            return mo.group(0)

    return re.sub(r'(<img\b[^>]*?\bsrc=)"([^"]*)"', swap, html_text, flags=re.I)


_MD_TAGS = ("a|abbr|b|blockquote|br|caption|center|code|col|colgroup|dd|del|details|div|dl|dt|em|font|"
            "h1|h2|h3|h4|h5|h6|hr|i|img|ins|kbd|li|mark|ol|p|pre|q|s|small|span|strike|strong|sub|summary|"
            "sup|table|tbody|td|tfoot|th|thead|tr|tt|u|ul")
_MD_REAL_TAG = re.compile(r"<(?:/?(?:%s)(?=[\s/>])|!--|https?://[^\s<>]+>|mailto:[^\s<>]+>|"
                          r"[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+>)" % _MD_TAGS, re.I)
_MD_BARE_URL = re.compile(r"(?<!\]\()(?<![<\[\"'=\w/])https?://[^\s<>()\[\]\"'`]*[^\s<>()\[\]\"'`.,;:!?]")
_MD_NUMBERED = re.compile(r"^(\d{1,9})([.)])( +)(\S.*)$")
_MD_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def prepare_markdown(text):
    """Small repairs before the text is formatted, so that what was typed is what is shown.
    -> (text, keep_line_breaks)

      - words in pointed brackets that are not formatting, such as <date> or <last 4>, are
        kept as text instead of vanishing;
      - a numbered line standing alone between empty lines, such as "3. How to transfer", is
        a title and keeps its own number instead of being counted into the list above it;
      - a list set in by two or three spaces under another list item is accepted as a list;
      - line breaks inside a paragraph are kept, unless the file was typed with every line
        cut at a fixed width."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out, fence = [], None
    code = [False] * len(lines)
    for i, line in enumerate(lines):
        mo = _MD_FENCE.match(line)
        if fence:
            code[i] = True
            if mo and mo.group(1)[0] == fence[0] and len(mo.group(1)) >= len(fence) and \
                    not line.strip().strip(fence[0]):
                fence = None
            continue
        if mo:
            fence, code[i] = mo.group(1), True
            continue
        if (line.startswith("    ") or line.startswith("\t")) and (i == 0 or not lines[i - 1].strip() or code[i - 1]) \
                and not re.match(r"^\s+(?:[*+-]|\d+[.)]) ", line):
            code[i] = True                                    # an indented code block

    def blank(i):
        return i < 0 or i >= len(lines) or not lines[i].strip()

    def near(i, step):
        j = i + step
        while 0 <= j < len(lines) and not lines[j].strip():
            j += step
        return j if 0 <= j < len(lines) and not code[j] else None

    def keep_brackets(line):
        parts = re.split(r"(`+.+?`+)", line)                  # text typed as `code` is left alone
        for k in range(0, len(parts), 2):
            parts[k] = re.sub(r"<(?!%s)" % _MD_REAL_TAG.pattern[1:], "&lt;", parts[k], flags=re.I)
            # A web address typed as plain text becomes a link that can be clicked. Addresses
            # that already are links, in either way of writing them, are left alone.
            parts[k] = _MD_BARE_URL.sub(lambda mo: "<%s>" % mo.group(0), parts[k])
        return "".join(parts)

    for i, line in enumerate(lines):
        if code[i]:
            out.append(line)
            continue
        line = keep_brackets(line)
        mo = _MD_NUMBERED.match(line)
        if mo and blank(i - 1) and blank(i + 1):
            n = int(mo.group(1))

            def item(j, want):
                """Is line j the neighbouring item of a list typed with empty lines between items?"""
                got = _MD_NUMBERED.match(lines[j]) if j is not None else None
                return bool(got) and int(got.group(1)) == want and blank(j - 1) and blank(j + 1)

            in_list = item(near(i, 1), n + 1) or item(near(i, -1), n - 1)
            if not in_list:                                   # a title with a number, not a list item
                line = "%s\\%s%s%s" % (mo.group(1), mo.group(2), mo.group(3), mo.group(4))
        mo = re.match(r"^( {2,3}| {5,7})((?:[*+-]|\d+[.)]) .*)$", line)
        if mo and i > 0 and lines[i - 1].strip():
            line = " " * (4 if len(mo.group(1)) < 4 else 8) + mo.group(2)
        out.append(line)

    # Was every line cut at a fixed width? Then the line ends are not meant as breaks.
    runs, wrapped, run = 0, 0, []
    for i, line in enumerate(lines + [""]):
        plain = line.strip() and not code[i] if i < len(lines) else False
        if plain and not re.match(r"^\s*(?:[#>|*+-]|\d+[.)] )", line):
            run.append(len(line.rstrip()))
            continue
        if len(run) >= 3:
            runs += 1
            body = run[:-1]
            if min(body) >= 50 and max(body) <= 120 and max(body) - min(body) <= 25:
                wrapped += 1
        run = []
    keep_breaks = not (runs and wrapped * 2 >= runs)
    return "\n".join(out), keep_breaks


def markdown_to_pdf(data, title="", base_dir=None, browser=None):
    """bytes of a .md file -> (PDF bytes, counts). The text is turned into a page, cleaned
    with the same rules as an email, and drawn offline."""
    import markdown
    if len(data) > MAX_MD:
        raise Problem("The file is larger than %d MB." % (MAX_MD // (1024 * 1024)))
    text = None
    for enc in ("utf-8-sig", "utf-16", "cp1252"):
        try:
            text = data.decode(enc)
            break
        except (UnicodeDecodeError, UnicodeError):
            continue
    if text is None:
        text = data.decode("latin-1", "replace")
    text = text.replace("\x00", "")
    counts = {"bytes": len(data)}
    try:
        text, keep_breaks = prepare_markdown(text)
        body = markdown.markdown(text, extensions=["extra", "sane_lists"] + (["nl2br"] if keep_breaks else []),
                                 output_format="html")
    except Exception as e:
        raise Problem("The Markdown text could not be read (%s)." % type(e).__name__)
    body = _local_pictures(body, base_dir, counts)
    style_text, body_html = clean_html("<html><body>%s</body></html>" % body, {}, counts)
    e = html_mod.escape
    page = ("<!DOCTYPE html>\n<html><head><meta charset=\"utf-8\"><meta name=\"referrer\" content=\"no-referrer\">"
            "<meta http-equiv=\"Content-Security-Policy\" content=\"%s\">"
            "<title>%s</title><style>%s</style><style>%s</style></head><body>"
            "<div class=\"vp-mail\">%s</div></body></html>"
            % (CSP, e(title), PAGE_CSS, MD_CSS, body_html))
    pdf, name = print_page(page, browser)
    counts["browser"] = name
    final = join_pdf([pdf], title, counts)
    counts["pdf_bytes"] = len(final)
    return final, counts
