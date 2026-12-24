"""Course library: course documents the user chose, for the tutor.

The user adds PDF, text and Markdown files from their own disk. Freefall reads
them here, on this computer, and keeps only the extracted text (split into
short passages) in the data folder (~/.freefall/course-library/, owner-only).
The original file is never copied, moved, changed or deleted, and no file is
ever sent anywhere. In Guide mode, the few passages that match the user's
request best are put into that request, and nothing else: at most
MAX_EXCERPTS passages and MAX_TOTAL_CHARS characters, and none at all when
nothing matches well enough or every document is switched off.

Document text is untrusted reference material. It is flattened to one plain
line and labelled as data before it reaches the model (brain/prompt.py), and
nothing here reads it as an instruction.

There is no PDF library in the brain's pinned dependencies, so PDF text is
read with a small parser built on the standard library (zlib for compressed
streams). It handles ordinary text PDFs: page trees, object streams, fonts
with a ToUnicode map or a simple encoding, and Form XObjects. It does not do
OCR, encrypted files, or fonts that carry no character map.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import re
import stat
import tempfile
import threading
import time
import unicodedata
import zlib
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows: msvcrt.locking below instead
    fcntl = None
try:
    import msvcrt
except ImportError:  # macOS and Linux: fcntl.flock above
    msvcrt = None

from .app_notes import AppNotesError, _lock_windows, _while_shared

DIR_NAME = "course-library"
INDEX_NAME = "index.json"
SUPPORTED = {".pdf": "pdf", ".txt": "text", ".text": "text", ".md": "markdown", ".markdown": "markdown"}

# Limits. Each one has a message that says what to do.
MAX_DOCS = 30
MAX_PDF_BYTES = 25 * 1024 * 1024
MAX_TEXT_BYTES = 5 * 1024 * 1024
MAX_PAGES = 1000
MAX_DOC_CHARS = 1_500_000  # extracted text of one document
MAX_LIBRARY_CHARS = 4_000_000  # extracted text of the whole library
MAX_STREAM_BYTES = 64 * 1024 * 1024  # one decompressed PDF stream (a zip bomb stops here)
MAX_PDF_OBJECTS = 300_000
MAX_NAME = 200

# What one request may take from the library.
CHUNK_CHARS = 800
CHUNK_OVERLAP = 100
MAX_EXCERPTS = 4
MAX_PER_DOC = 3
MAX_TOTAL_CHARS = 3000
MAX_QUERY_CHARS = 1500

FEW_ALNUM_CHARS = 20  # a PDF with fewer letters and digits than this is added, with a warning


class CourseLibraryError(ValueError):
    """A file or request the library refuses. `code` is one of: unsupported,
    unreadable, no_text, limit, duplicate, missing, not_found, ambiguous,
    store. The message says what to do about it."""

    def __init__(self, message: str, code: str = "unreadable"):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------- text
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_NIQQUD = re.compile("[\u0591-\u05c7]")
_HEBREW_WORD = re.compile("[\u05d0-\u05ea]+\\Z")
_HEBREW_PREFIXES = "והבלמשכ"
_STOP = frozenset(
    """a about after all also am an and any are as at be because been but by can could did do does for from had has have
    he her him his how i if in into is it its just me my no not of on or our out please she so some than that the their
    them then there these they this those to up us was we were what when where which who why will with would you your
    help explain tell show give need want like let get make""".split()
) | frozenset(
    """את אני אתה את הוא היא הם הן אנחנו של על עם או גם כי אם לא כן זה זאת זו אלה מה מי איך למה מתי איפה יש אין היה
    הייתי עד כל לי לך לו לה לנו בבקשה תסביר תעזור עזרה""".split()
)


# Words that ask for tutoring but say nothing about the subject: "help me solve
# this problem" has no subject, so nothing in the library can be said to match it.
_GENERIC = frozenset(
    """solve solving solution answer problem exercise question homework task check hint step example again more
    understand understood confused stuck clarify elaborate simpler further continue next wrong correct don doesn didn
    isn wasn won couldn wouldn shouldn come really mean means work works working true false hold holds sense reason
    פתור תפתור לפתור פתרון תרגיל שאלה בעיה תשובה שיעורי בית שוב עוד דוגמה צעד הבנתי מבין מבינה תבדוק""".split()
)
# What a request about an app asks for ("open Safari", "add a filter"). Course
# text holds these words too ("open set"), so one on its own is no match.
_APP_VERBS = frozenset(
    """add change choose click close copy create delete drag edit enter export find hide insert move name open paste
    pick press print put remove rename run save scroll search select send set share sort start stop switch turn type
    use view write""".split()
)
# Words that point back at the conversation ("explain that again"), as against
# "this", which points at the screen and so never inherits an earlier topic.
_BACK = frozenset(
    """again that those them it previous earlier above last more further continue next elaborate clarify simpler
    understand confused stuck שוב עוד הקודם קודם הלאה""".split()
)


# "why?" or "how come?" on its own asks about the answer just given; "why is the
# matrix invertible" names its own subject and is searched as it is.
_ASKS_WHY = frozenset("why how למה מדוע איך".split())


def _stem(word: str) -> str:
    """A rough, consistent stem (the same one for documents and requests):
    "vectors" and "vector" meet, nothing needs to be a real word."""
    if word.isascii():
        if len(word) > 4 and word.endswith("ies"):
            return word[:-3] + "y"
        if len(word) > 5 and word.endswith("ing"):
            return word[:-3]
        if len(word) > 4 and word.endswith("es") and word[-3] in "sxz":
            return word[:-2]
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            return word[:-1]
    return word


def _words(text: str) -> list[str]:
    text = _NIQQUD.sub("", unicodedata.normalize("NFKC", text)).casefold()
    return _WORD.findall(text)


def _variants(word: str) -> tuple[str, ...] | None:
    """The forms one word is indexed and searched under, or None for a word
    that says nothing (a stop word, one letter, or a stop word with a Hebrew
    prefix). A Hebrew word also counts without its one- or two-letter prefix
    (ה, ו, ב, ל, מ, ש, כ), so "הגבול", "בגבול" and "גבול" meet. All the forms
    of one word are ONE concept to the matcher (see concepts)."""
    if len(word) < 2 or word in _STOP:
        return None
    forms = [_stem(word)]
    if len(word) >= 4 and word[0] in _HEBREW_PREFIXES and _HEBREW_WORD.match(word):
        forms.append(word[1:])
        if len(word) >= 5 and word[1] in _HEBREW_PREFIXES:  # ו+ל, ש+ב, ...
            forms.append(word[2:])
        if any(f in _STOP for f in forms[1:]):
            return None
    return tuple(forms)


def terms(text: str) -> list[str]:
    """Every form of every word of `text` that can say what it is about:
    lower-case, no stop words, no one-letter words. This is what a passage is
    indexed under; to count what a request asks about, use concepts()."""
    return [form for w in _words(text) if (v := _variants(w)) for form in v]


def concepts(text: str) -> list[frozenset[str]]:
    """What `text` is about, one entry per independent concept: the forms of
    one word (with and without a Hebrew prefix) are one concept, and words that
    share a form ("הגבול", "גבול") are the same one. Words that ask for help
    but name no subject ("solve", "problem", "again", "פתור") count for nothing.
    The matcher's threshold counts these, never the forms."""
    groups: list[set[str]] = []
    before = ""
    for w in _words(text):
        v = _variants(w)
        noun = w == "mean" and before in ("a", "the")  # "explain the mean", not "what does it mean"
        before = w
        if v is None or (not noun and any(f in _GENERIC for f in v)):
            continue
        group = set(v)
        for other in [g for g in groups if g & group]:
            groups.remove(other)
            group |= other
        groups.append(group)
    return [frozenset(g) for g in groups]


def refers_back(text: str) -> bool:
    """Whether the request points back at the conversation ("explain that
    again", "why does that work", a bare "why?"), not at the screen ("solve
    this")."""
    words = _words(text)
    return any(w in _BACK for w in words) or (any(w in _ASKS_WHY for w in words) and not concepts(text))


def retrieval_query(question: str, earlier=()) -> str:
    """What to search the library with.

    A question that names a subject of its own is searched alone, whatever
    else it says: "explain eigenvectors again" after a talk about limits is
    about eigenvectors, and gluing the old topic on would ask for a passage
    that holds both. Only a follow-up that names nothing ("why?", "explain
    that again", "why does that work?") borrows a subject, from the latest
    earlier question that named one.

    Going back stops at an earlier question that named nothing and did not
    point back either ("help me solve this" with the problem on screen only,
    "thanks"): the link to the topic before it is uncertain, so the follow-up
    is searched as it is and finds nothing, rather than reusing a stale
    subject. A request with no subject and no back-reference is never
    searched with a guess."""
    question = str(question)[:MAX_QUERY_CHARS]
    if concepts(question) or not refers_back(question):
        return question
    for earlier_question in reversed([str(q) for q in earlier][-6:]):
        if concepts(earlier_question):
            return f"{earlier_question[:MAX_QUERY_CHARS]} {question}"[:MAX_QUERY_CHARS]
        if not refers_back(earlier_question):
            break  # a screen-only or content-free request: a different topic may follow it
        # an earlier follow-up ("why?"): its own subject is further back
    return question


def _tidy(text: str) -> str:
    """Printable text with simple spacing: no control characters, one space
    between words, at most one blank line in a row."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    text = "".join(ch for ch in text if ch in "\n\t" or (ch.isprintable() and ch != "\ufffd"))
    text = re.sub(r"(?<=[a-z])-\n(?=[a-z])", "", text)  # a word broken by a hyphen at a line end
    text = "\n".join(re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def split_passages(text: str, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Cut `text` into passages of at most `size` characters, at a paragraph,
    line, sentence or word boundary when there is one, each passage starting
    `overlap` characters before the previous one ended so a sentence on the
    cut is whole in one of them."""
    text = text.strip()
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        end = min(n, i + size)
        cut = end
        if end < n:
            floor = i + int(size * 0.6)
            best = max(text.rfind(sep, floor, end) for sep in ("\n\n", "\n", ". ", "؟ ", "? ", "! ", " "))
            if best > i:
                cut = best + 1
        piece = text[i:cut].strip()
        if piece:
            out.append(piece)
        if cut >= n:
            break
        nxt = cut - overlap
        if nxt <= i:
            nxt = cut
        else:
            space = text.find(" ", nxt, cut)
            nxt = space + 1 if space != -1 else nxt
        i = nxt
    return out


# ---------------------------------------------------------------------- PDF
class _Corrupt(Exception):
    pass


class _TooLong(Exception):
    pass


class _Name(str):
    """A PDF name (/Type), apart from a string."""


@dataclass(frozen=True)
class _Ref:
    num: int


_WS = frozenset(b" \t\r\n\x0c\x00")
_DELIM = frozenset(b"()<>[]{}/%")
_NUM = re.compile(rb"[+-]?(?:\d+\.?\d*|\.\d+)\Z")
_ESC = {110: 10, 114: 13, 116: 9, 98: 8, 102: 12}


def _unescape_name(raw: bytes) -> _Name:
    raw = re.sub(rb"#([0-9A-Fa-f]{2})", lambda m: bytes([int(m[1], 16)]), raw)
    return _Name(raw.decode("latin-1"))


class _Lexer:
    """PDF tokens: ("num", int|float), ("name", _Name), ("str", bytes),
    ("op", bytes) for keywords and the delimiters << >> [ ]."""

    def __init__(self, buf: bytes):
        self.buf = buf
        self.pos = 0
        self.n = len(buf)

    def next(self):
        buf, n = self.buf, self.n
        i = self.pos
        while True:
            while i < n:
                c = buf[i]
                if c in _WS:
                    i += 1
                elif c == 0x25:  # % comment
                    while i < n and buf[i] not in b"\r\n":
                        i += 1
                else:
                    break
            if i >= n:
                self.pos = n
                return None
            c = buf[i]
            if c == 0x2F:  # /name
                j = i + 1
                while j < n and buf[j] not in _WS and buf[j] not in _DELIM:
                    j += 1
                self.pos = j
                return "name", _unescape_name(buf[i + 1 : j])
            if c == 0x28:  # (string)
                return "str", self._literal(i)
            if c == 0x3C:  # < hex string or <<
                if buf[i + 1 : i + 2] == b"<":
                    self.pos = i + 2
                    return "op", b"<<"
                j = buf.find(b">", i + 1)
                j = n if j < 0 else j
                digits = re.sub(rb"[^0-9A-Fa-f]", b"", buf[i + 1 : j])
                if len(digits) % 2:
                    digits += b"0"
                self.pos = j + 1
                return "str", bytes.fromhex(digits.decode("ascii"))
            if c == 0x3E:  # >>
                if buf[i + 1 : i + 2] == b">":
                    self.pos = i + 2
                    return "op", b">>"
                i += 1  # a stray > : skip it
                continue
            if c in b"[]":
                self.pos = i + 1
                return "op", bytes([c])
            if c in b"{})":  # not used by what is read here: skip
                i += 1
                continue
            j = i
            while j < n and buf[j] not in _WS and buf[j] not in _DELIM:
                j += 1
            tok = buf[i:j]
            self.pos = j
            if _NUM.match(tok):
                return "num", (float(tok) if b"." in tok else int(tok))
            return "op", tok

    def _literal(self, i: int) -> bytes:
        buf, n = self.buf, self.n
        out = bytearray()
        depth = 1
        i += 1
        while i < n:
            c = buf[i]
            if c == 0x5C:  # backslash
                i += 1
                if i >= n:
                    break
                e = buf[i]
                if e in _ESC:
                    out.append(_ESC[e])
                    i += 1
                elif 0x30 <= e <= 0x37:
                    j, v = i, 0
                    while j < n and j < i + 3 and 0x30 <= buf[j] <= 0x37:
                        v = v * 8 + buf[j] - 0x30
                        j += 1
                    out.append(v & 255)
                    i = j
                elif e == 13:
                    i += 1
                    if i < n and buf[i] == 10:
                        i += 1
                elif e == 10:
                    i += 1
                else:
                    out.append(e)
                    i += 1
                continue
            if c == 0x28:
                depth += 1
            elif c == 0x29:
                depth -= 1
                if depth == 0:
                    self.pos = i + 1
                    return bytes(out)
            out.append(c)
            i += 1
        self.pos = n
        return bytes(out)


def _value(lx: _Lexer, first=None, depth: int = 0):
    """One PDF object: number, name, string, array, dict, reference (_Ref),
    bool or None."""
    t = first if first is not None else lx.next()
    if t is None or depth > 40:
        return None
    kind, v = t
    if kind == "num":
        if isinstance(v, int):
            save = lx.pos
            t2 = lx.next()
            if t2 is not None and t2[0] == "num" and isinstance(t2[1], int):
                if lx.next() == ("op", b"R"):
                    return _Ref(v)
            lx.pos = save
        return v
    if kind in ("name", "str"):
        return v
    if v == b"<<":
        d: dict = {}
        while True:
            t = lx.next()
            if t is None or t == ("op", b">>"):
                break
            if t[0] != "name":
                continue
            t2 = lx.next()
            if t2 is None or t2 == ("op", b">>"):
                d[str(t[1])] = None
                break
            d[str(t[1])] = _value(lx, t2, depth + 1)
        return d
    if v == b"[":
        a: list = []
        while True:
            t = lx.next()
            if t is None or t == ("op", b"]"):
                break
            a.append(_value(lx, t, depth + 1))
        return a
    if v == b"true":
        return True
    if v == b"false":
        return False
    return None


def _inflate(raw: bytes) -> bytes:
    """zlib-decompress, keeping what was readable before damage, and refusing
    output beyond MAX_STREAM_BYTES."""
    d = zlib.decompressobj()
    out = bytearray()
    try:
        for i in range(0, len(raw), 8192):
            out += d.decompress(raw[i : i + 8192], MAX_STREAM_BYTES - len(out) + 1)
            if len(out) > MAX_STREAM_BYTES or d.unconsumed_tail:
                raise _Corrupt("a compressed stream is too large")
            if d.eof:
                break
    except zlib.error as exc:
        if not out:
            raise _Corrupt(f"damaged compressed stream: {exc}") from exc
    return bytes(out)


_OBJ = re.compile(rb"(?<![0-9])(\d{1,10})\s+(\d{1,5})\s+obj\b")
_STREAM = re.compile(rb"stream(?:\r\n|\n|\r)")
_LENGTH = re.compile(rb"/Length\s+(\d+)(?!\s+\d+\s+R)")
_PAGE_TYPE = re.compile(rb"/Type\s*/Page(?![A-Za-z])")


class _Pdf:
    """Just enough of a PDF to read the text of its pages."""

    def __init__(self, data: bytes):
        self.data = data
        self.raw: dict[int, tuple[bytes, bytes | None]] = {}
        self.vals: dict[int, object] = {}
        self._scan()
        self._object_streams()

    @property
    def encrypted(self) -> bool:
        return re.search(rb"/Encrypt\s*(?:\d+\s+\d+\s+R|<<)", self.data) is not None

    def _scan(self) -> None:
        data = self.data
        pos = 0
        while len(self.raw) < MAX_PDF_OBJECTS:
            m = _OBJ.search(data, pos)
            if m is None:
                break
            num, start = int(m[1]), m.end()
            end = data.find(b"endobj", start)
            stop = len(data) if end < 0 else end
            s = _STREAM.search(data, start, stop)
            if s is None:
                self.raw[num] = (data[start:stop], None)
                pos = stop + 6 if end >= 0 else len(data)
                continue
            head = data[start : s.start()]
            body = s.end()
            length = _LENGTH.search(head)
            chunk_end = -1
            if length:
                want = body + int(length[1])
                if data[want : want + 20].lstrip().startswith(b"endstream"):
                    chunk_end = want
            if chunk_end < 0:
                chunk_end = data.find(b"endstream", body)
                if chunk_end < 0:
                    chunk_end = stop if end >= 0 else len(data)
            self.raw[num] = (head, data[body:chunk_end])
            pos = chunk_end

    def obj(self, num: int):
        if num in self.vals:
            return self.vals[num]
        entry = self.raw.get(num)
        value = _value(_Lexer(entry[0])) if entry else None
        self.vals[num] = value
        return value

    def resolve(self, v, depth: int = 0):
        while isinstance(v, _Ref) and depth < 20:
            v = self.obj(v.num)
            depth += 1
        return v

    def stream(self, ref) -> bytes | None:
        """The decoded stream of the object `ref` names, or None."""
        if not isinstance(ref, _Ref):
            return None
        entry = self.raw.get(ref.num)
        d = self.obj(ref.num)
        if entry is None or entry[1] is None or not isinstance(d, dict):
            return None
        return self._decode(d, entry[1])

    def _decode(self, d: dict, raw: bytes) -> bytes:
        filters = self.resolve(d.get("Filter"))
        if filters is None:
            filters = []
        elif not isinstance(filters, list):
            filters = [filters]
        for f in filters:
            f = self.resolve(f)
            if f in ("FlateDecode", "Fl"):
                raw = _inflate(raw)
            elif f in ("ASCIIHexDecode", "AHx"):
                digits = re.sub(rb"[^0-9A-Fa-f]", b"", raw.split(b">")[0])
                raw = bytes.fromhex((digits + (b"0" if len(digits) % 2 else b"")).decode("ascii"))
            elif f in ("ASCII85Decode", "A85"):
                body = raw.strip()
                try:
                    raw = base64.a85decode(body, adobe=body.startswith(b"<~"))
                except (ValueError, binascii.Error) as exc:
                    raise _Corrupt("damaged ASCII85 stream") from exc
            else:
                raise _Corrupt(f"unsupported stream filter {f}")
        return raw

    def _object_streams(self) -> None:
        for num, (head, body) in list(self.raw.items()):
            if body is None or b"/ObjStm" not in head:
                continue
            try:
                d = self.obj(num)
                data = self._decode(d, body)
                count, first = int(self.resolve(d["N"])), int(self.resolve(d["First"]))
                header = _Lexer(data[:first])
                pairs = []
                for _ in range(min(count, 100_000)):
                    a, b = header.next(), header.next()
                    if not a or not b or a[0] != "num" or b[0] != "num":
                        break
                    pairs.append((int(a[1]), int(b[1])))
                for onum, off in pairs:
                    if onum not in self.vals and onum not in self.raw:
                        self.vals[onum] = _value(_Lexer(data[first + off :]))
            except (_Corrupt, KeyError, TypeError, ValueError):
                continue

    def pages(self) -> list[tuple[dict, object]]:
        """(page dictionary, inherited resources) in reading order."""
        out: list[tuple[dict, object]] = []
        seen: set = set()

        def walk(node_ref, inherited, depth: int) -> None:
            if len(out) > MAX_PAGES or depth > 40:
                return
            key = node_ref.num if isinstance(node_ref, _Ref) else id(node_ref)
            if key in seen:
                return
            seen.add(key)
            node = self.resolve(node_ref)
            if not isinstance(node, dict):
                return
            res = node.get("Resources", inherited)
            kids = self.resolve(node.get("Kids"))
            if isinstance(kids, list) and node.get("Type") != "Page":
                for kid in kids:
                    walk(kid, res, depth + 1)
            else:
                out.append((node, res))

        root = None
        for m in re.finditer(rb"/Root\s+(\d+)\s+\d+\s+R", self.data):
            root = int(m[1])
        if root is not None:
            catalog = self.obj(root)
            if isinstance(catalog, dict):
                walk(catalog.get("Pages"), None, 0)
        if not out:  # no usable page tree: every page object, in file order
            nums = {n for n, (head, _) in self.raw.items() if _PAGE_TYPE.search(head)}
            nums |= {n for n, v in self.vals.items() if isinstance(v, dict) and v.get("Type") == "Page"}
            for n in sorted(nums):
                d = self.obj(n)
                if isinstance(d, dict) and d.get("Type") == "Page":
                    out.append((d, d.get("Resources")))
        return out


_GLYPHS = {
    "space": " ", "hyphen": "-", "minus": "\u2212", "endash": "\u2013", "emdash": "\u2014", "bullet": "\u2022",
    "fi": "fi", "fl": "fl", "ff": "ff", "ffi": "ffi", "ffl": "ffl", "quoteright": "\u2019", "quoteleft": "\u2018",
    "quotedblleft": "\u201c", "quotedblright": "\u201d", "quotesingle": "'", "quotedbl": '"', "period": ".",
    "comma": ",", "colon": ":", "semicolon": ";", "exclam": "!", "question": "?", "parenleft": "(",
    "parenright": ")", "bracketleft": "[", "bracketright": "]", "braceleft": "{", "braceright": "}", "slash": "/",
    "backslash": "\\", "plus": "+", "equal": "=", "less": "<", "greater": ">", "asterisk": "*", "ampersand": "&",
    "percent": "%", "dollar": "$", "numbersign": "#", "at": "@", "underscore": "_", "asciitilde": "~",
    "asciicircum": "^", "bar": "|", "grave": "`", "ellipsis": "\u2026", "degree": "\xb0", "multiply": "\xd7",
    "divide": "\xf7", "plusminus": "\xb1", "periodcentered": "\xb7", "section": "\xa7", "copyright": "\xa9",
    "registered": "\xae", "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
    "seven": "7", "eight": "8", "nine": "9", "infinity": "\u221e", "summation": "\u2211", "product": "\u220f",
    "radical": "\u221a", "integral": "\u222b", "element": "\u2208", "universal": "\u2200", "existential": "\u2203",
    "arrowright": "\u2192", "arrowleft": "\u2190", "arrowdblright": "\u21d2", "equivalence": "\u2261",
    "lessequal": "\u2264", "greaterequal": "\u2265", "notequal": "\u2260", "emptyset": "\u2205",
}  # fmt: skip
_ACCENTS = {
    "acute": "ACUTE", "grave": "GRAVE", "circumflex": "CIRCUMFLEX", "dieresis": "DIAERESIS", "tilde": "TILDE",
    "ring": "RING ABOVE", "cedilla": "CEDILLA", "caron": "CARON",
}  # fmt: skip


def _glyph(name: str) -> str | None:
    """The character a PDF glyph name stands for (Adobe glyph list, in part)."""
    if name in _GLYPHS:
        return _GLYPHS[name]
    if len(name) == 1:
        return name
    m = re.fullmatch(r"uni([0-9A-Fa-f]{4})", name) or re.fullmatch(r"u([0-9A-Fa-f]{4,6})", name)
    if m:
        return chr(int(m[1], 16))
    base = name.split(".")[0]
    if base != name:
        return _glyph(base) if base else None
    m = re.fullmatch(r"([A-Za-z])(acute|grave|circumflex|dieresis|tilde|ring|cedilla|caron)", name)
    greek = "LAMDA" if name.lower() == "lambda" else name.upper()
    for style in (("CAPITAL" if name[0].isupper() else "SMALL"),):
        for what in (
            f"LATIN {style} LETTER {m[1].upper()} WITH {_ACCENTS[m[2]]}" if m else "",
            f"GREEK {style} LETTER {greek}",
        ):
            if what:
                try:
                    return unicodedata.lookup(what)
                except KeyError:
                    pass
    return None


def _hex_text(h: bytes | str) -> str:
    h = h.decode() if isinstance(h, bytes) else h
    if len(h) % 2:
        h += "0"
    raw = bytes.fromhex(h)
    return raw.decode("utf-16-be", "replace") if len(raw) >= 2 else raw.decode("latin-1")


def _parse_cmap(data: bytes, two_byte_default: bool) -> tuple[dict[int, str], int]:
    """(code -> text, code width in bytes) from a ToUnicode CMap."""
    width = 2 if two_byte_default else 1
    m = re.search(rb"begincodespacerange\s*<([0-9A-Fa-f]+)>", data)
    if m:
        width = max(1, len(m[1]) // 2)
    table: dict[int, str] = {}
    for block in re.findall(rb"beginbfchar(.*?)endbfchar", data, re.S):
        for src, dst in re.findall(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]*)>", block):
            if len(table) < 200_000:
                table[int(src, 16)] = _hex_text(dst)
    for block in re.findall(rb"beginbfrange(.*?)endbfrange", data, re.S):
        for lo, hi, dst in re.findall(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(<[0-9A-Fa-f]*>|\[[^\]]*\])", block):
            a, b = int(lo, 16), int(hi, 16)
            if b < a or b - a > 65535 or len(table) > 200_000:
                continue
            if dst.startswith(b"["):
                for k, item in enumerate(re.findall(rb"<([0-9A-Fa-f]*)>", dst)[: b - a + 1]):
                    table[a + k] = _hex_text(item)
            else:
                base = _hex_text(dst[1:-1])
                if base:
                    for k in range(b - a + 1):
                        table[a + k] = base[:-1] + chr(ord(base[-1]) + k)
    return table, width


class _Font:
    def __init__(self, pdf: _Pdf, d: dict):
        self.cmap: dict[int, str] | None = None
        self.width = 1
        self.table: list[str] = []
        self.undecodable = False
        type0 = pdf.resolve(d.get("Subtype")) == "Type0"
        tu = d.get("ToUnicode")
        if isinstance(tu, _Ref):
            try:
                data = pdf.stream(tu)
                if data:
                    self.cmap, self.width = _parse_cmap(data, type0)
            except Exception:
                self.cmap = None
        if type0 and self.cmap is None:
            self.undecodable = True  # codes of a composite font mean nothing without a map
        if not type0:
            self.table = self._simple_table(pdf, d)

    @staticmethod
    def _simple_table(pdf: _Pdf, d: dict) -> list[str]:
        enc = pdf.resolve(d.get("Encoding"))
        base = enc.get("BaseEncoding") if isinstance(enc, dict) else enc
        codec = "mac_roman" if pdf.resolve(base) == "MacRomanEncoding" else "cp1252"
        table = []
        for b in range(256):
            ch = bytes([b]).decode(codec, "replace")
            table.append("" if b < 32 and b not in (9, 10, 13) else ch)
        if isinstance(enc, dict):
            diffs = pdf.resolve(enc.get("Differences"))
            code = 0
            for item in diffs if isinstance(diffs, list) else []:
                item = pdf.resolve(item)
                if isinstance(item, (int, float)):
                    code = int(item)
                elif isinstance(item, _Name) and 0 <= code < 256:
                    table[code] = _glyph(str(item)) or ""
                    code += 1
        return table

    def decode(self, s: bytes) -> str:
        if self.cmap is not None:
            w = self.width
            out = []
            for i in range(0, len(s) - w + 1, w):
                code = int.from_bytes(s[i : i + w], "big")
                ch = self.cmap.get(code)
                if ch is None and w == 1:
                    ch = s[i : i + 1].decode("cp1252", "replace")
                out.append(ch or "")
            return "".join(out)
        if self.undecodable:
            return ""
        return "".join(self.table[b] for b in s)


class _Interp:
    """Reads the text out of page content streams."""

    def __init__(self, pdf: _Pdf):
        self.pdf = pdf
        self.fonts: dict = {}
        self.out: list[str] = []
        self.chars = 0
        self.undecodable = 0
        self.tokens = 0

    def _newline(self) -> None:
        if self.out and self.out[-1] != "\n":
            self.out.append("\n")

    def _space(self) -> None:
        if self.out and self.out[-1] not in (" ", "\n"):
            self.out.append(" ")

    def _font(self, fonts, name):
        ref = fonts.get(str(name)) if isinstance(fonts, dict) else None
        key = ref.num if isinstance(ref, _Ref) else id(ref)
        if key not in self.fonts:
            d = self.pdf.resolve(ref)
            self.fonts[key] = _Font(self.pdf, d) if isinstance(d, dict) else None
        return self.fonts[key]

    def _show(self, font, s: bytes) -> None:
        if font is None:
            text = s.decode("cp1252", "replace")
        else:
            text = font.decode(s)
            if font.undecodable and s:
                self.undecodable += 1
        self.chars += len(text)
        if self.chars > MAX_DOC_CHARS * 2:
            raise _TooLong
        self.out.append(text)

    def page(self, node: dict, res) -> str:
        self.out = []
        contents = self.pdf.resolve(node.get("Contents"))
        parts = contents if isinstance(contents, list) else [node.get("Contents")]
        data = b"\n".join(filter(None, (self.pdf.stream(p) for p in parts)))
        self.run(data, self.pdf.resolve(res), 0)
        return _tidy("".join(self.out))

    def run(self, content: bytes, res, depth: int) -> None:
        pdf = self.pdf
        res = res if isinstance(res, dict) else {}
        fonts = pdf.resolve(res.get("Font"))
        xobjects = pdf.resolve(res.get("XObject"))
        lx = _Lexer(content)
        stack: list = []
        font = None
        last_y = None
        # Some writers (including Quartz) use a whole BT/ET object per word
        # and per space. Only join simple runs with an explicit word boundary
        # and matching horizontal baselines in the same coordinate system.
        offset = (0, 0)
        offsets = []
        start = baseline = previous = None
        while True:
            t = lx.next()
            if t is None:
                break
            self.tokens += 1
            if self.tokens > 5_000_000:
                raise _Corrupt("too many operators")
            kind, v = t
            if kind != "op":
                stack.append(v)
                continue
            if v in (b"[", b"<<"):
                stack.append(_value(lx, t))
                continue
            if v == b"q":
                offsets.append(offset)
            elif v == b"Q":
                offset = offsets.pop() if offsets else None
            elif v == b"cm":
                if (offset is not None and stack[-6:-2] == [1, 0, 0, 1]
                        and all(isinstance(n, (int, float)) for n in stack[-2:])):
                    offset = (offset[0] + stack[-2], offset[1] + stack[-1])
                else:
                    offset = None  # no guessing for rotated, scaled or skewed graphics
            if v in (b"cm", b"Q", b"q", b"Do", b"Td", b"TD", b"T*", b"'", b'"'):
                start = None  # not one simply positioned run
            if v == b"BT":
                start, baseline = len(self.out), None
            elif v == b"BI":  # inline image: skip its data
                m = re.compile(rb"\sEI(?=\s|$)").search(content, lx.pos)
                if m is None:
                    break
                lx.pos = m.end()
            elif v == b"Tf" and len(stack) >= 2:
                font = self._font(fonts, stack[-2])
            elif v == b"Tj" and stack and isinstance(stack[-1], bytes):
                self._show(font, stack[-1])
            elif v == b"TJ" and stack and isinstance(stack[-1], list):
                for item in stack[-1]:
                    if isinstance(item, bytes):
                        self._show(font, item)
                    elif isinstance(item, (int, float)) and item < -200:
                        self._space()
            elif v in (b"'", b'"') and stack and isinstance(stack[-1], bytes):
                self._newline()
                self._show(font, stack[-1])
            elif v == b"T*":
                self._newline()
            elif v in (b"Td", b"TD") and len(stack) >= 2 and all(isinstance(x, (int, float)) for x in stack[-2:]):
                if abs(stack[-1]) > 0.01:
                    self._newline()
                elif abs(stack[-2]) > 0.01:
                    self._space()
            elif v == b"Tm" and len(stack) >= 6 and isinstance(stack[-1], (int, float)):
                y = stack[-1]
                if (start == len(self.out) and baseline is None and offset is not None
                        and stack[-5:-3] == [0, 0] and all(isinstance(n, (int, float)) for n in stack[-6:])
                        and stack[-6] > 0 and stack[-3] > 0):
                    baseline = (offset, y)
                else:
                    start = None
                if last_y is None:
                    self._newline()  # text placed another way came before: a new line (nothing yet: no-op)
                else:
                    self._newline() if abs(y - last_y) > 1.0 else self._space()
                last_y = y
            elif v == b"ET":
                simple = start is not None and baseline is not None and len(self.out) > start
                if (simple and previous == (start - 1, baseline)
                        and (self.out[start][:1].isspace() or self.out[start - 2][-1:].isspace())):
                    self.out[start - 1] = ""  # the encoded space, not ET, separates these runs
                end = len(self.out)
                self._newline()
                previous = (end, baseline) if simple and len(self.out) > end else None
                start = baseline = None
            elif v == b"Do" and stack and depth < 4 and isinstance(xobjects, dict):
                ref = xobjects.get(str(stack[-1]))
                d = pdf.resolve(ref)
                if isinstance(d, dict) and d.get("Subtype") == "Form":
                    data = pdf.stream(ref)
                    if data:
                        self._newline()
                        self.run(data, d.get("Resources", res), depth + 1)
                        self._newline()
            stack.clear()


@dataclass
class Extracted:
    kind: str
    pages: list[tuple[int | None, str | None, str]]  # (page number, heading, text)
    page_count: int = 0
    empty_pages: int = 0
    notes: list[str] = field(default_factory=list)  # what the user should know about how it was read

    @property
    def chars(self) -> int:
        return sum(len(t) for _, _, t in self.pages)


_HEBREW_RUN = re.compile("[\u05d0-\u05ea]+")
_NOT_HEBREW_RUN = re.compile(r"[^\u0590-\u05ff]+")
_FINAL_LETTERS = "\u05da\u05dd\u05df\u05e3\u05e5"  # ך ם ן ף ץ: only ever at the end of a word
_HE_COMMON = frozenset("של את על עם הוא היא כי אם זה הם גם או מה".split())
_HE_COMMON_REVERSED = frozenset(w[::-1] for w in _HE_COMMON) - {"תא"}  # also a word of its own: "cell"
_MIRROR = str.maketrans("()[]{}<>", ")(][}{><")


def _hebrew_evidence(line: str) -> tuple[int, int]:
    """(signs the line is stored visually, signs it is in reading order). A
    final letter (ך ם ן ף ץ) opening a word, or a common word such as "של"
    written "לש", is a sign of the first; a final letter closing a word, or a
    common word the right way round, of the second. Most lines show neither."""
    visual = logical = 0
    for w in _HEBREW_RUN.findall(line):
        if len(w) >= 2:
            visual += w[0] in _FINAL_LETTERS
            logical += w[-1] in _FINAL_LETTERS
        visual += w in _HE_COMMON_REVERSED
        logical += w in _HE_COMMON
    return visual, logical


def _flip_run(m: re.Match) -> str:
    core = m.group()
    mid = core.strip()
    if not mid:
        return core
    # A lone bracket between Hebrew words was drawn mirrored: mirror it back.
    # Anything longer (a formula, a number, Latin words) was stored left to
    # right inside the reversed line, so reversing the line turned it around
    # and it is turned back, its edge spaces staying where they are.
    mid = mid.translate(_MIRROR) if len(mid) == 1 else mid[::-1]
    lead = len(core) - len(core.lstrip())
    return core[:lead] + mid + core[len(core.rstrip()) :]


def _reading_order(line: str) -> str:
    """One visually stored line in reading order. Lines without Hebrew stay."""
    if not _HEBREW_RUN.search(line):
        return line
    return _NOT_HEBREW_RUN.sub(_flip_run, line[::-1])


def _fix_hebrew_order(texts: list[str]) -> tuple[list[str], int, int]:
    """(pages, lines reversed, lines left uncertain). A guess, made line by
    line, never for a whole document at once: a line is reversed when it shows
    signs of visual order and none of reading order; a line that shows both is
    left as stored; a line that shows neither follows its page, but only when
    the page is unanimous (two or more signs of visual order, none of reading
    order), so a mixed or logical page is never flipped on a hunch. Lines
    without Hebrew (formulas, code) are never touched."""
    fixed, changed, unsure = [], 0, 0
    for text in texts:
        lines = text.split("\n")
        marks = [_hebrew_evidence(line) for line in lines]
        unanimous = sum(v for v, _ in marks) >= 2 and not sum(l for _, l in marks)
        out = []
        for line, (v, l) in zip(lines, marks):
            if not _HEBREW_RUN.search(line):
                out.append(line)
            elif v and l:
                unsure += 1
                out.append(line)
            elif v or (not l and unanimous):
                changed += 1
                out.append(_reading_order(line))
            else:
                out.append(line)
        fixed.append("\n".join(out))
    return fixed, changed, unsure


def _coverage_notes(visible: int, alnum: int) -> list[str]:
    """What the user should know when what was read is thin. Nothing read at
    all is an error, not a note; text that is only symbols (a page of formulas)
    is kept, but the search matches words made of letters and digits, so it
    cannot find that text."""
    if alnum == 0:
        return [f"Only symbols and punctuation ({visible} characters) were found, with no letters or digits: searching by words cannot match this text"]
    if alnum < FEW_ALNUM_CHARS:
        return [f"Only {alnum} letters and digits of text were found; if this is a scan, add a text version of it"]
    return []


def _extract_pdf(data: bytes) -> Extracted:
    if b"%PDF-" not in data[:1024]:
        raise CourseLibraryError("this does not look like a PDF (no PDF header); it may be damaged", "unreadable")
    try:
        pdf = _Pdf(data)
        if pdf.encrypted:
            raise CourseLibraryError(
                "this PDF is encrypted or password-protected; save an unprotected copy and add that", "unreadable"
            )
        pages = pdf.pages()
    except CourseLibraryError:
        raise
    except Exception as exc:
        raise CourseLibraryError(f"this PDF could not be read ({type(exc).__name__}); it may be damaged") from exc
    if not pages:
        raise CourseLibraryError("no pages were found in this PDF; it may be damaged", "unreadable")
    if len(pages) > MAX_PAGES:
        raise CourseLibraryError(f"this PDF has more than {MAX_PAGES} pages; split it and add the parts", "limit")
    interp = _Interp(pdf)
    texts: list[str] = []
    damaged = 0
    for node, res in pages:
        try:
            texts.append(interp.page(node, res))
        except _TooLong:
            raise CourseLibraryError(
                f"this PDF holds more than {MAX_DOC_CHARS:,} characters of text; split it and add the parts", "limit"
            ) from None
        except Exception:
            damaged += 1
            texts.append("")
    visible = sum(not ch.isspace() for t in texts for ch in t)  # extracted characters of any kind
    empty = sum(1 for t in texts if not any(not ch.isspace() for ch in t))
    alnum = sum(ch.isalnum() for t in texts for ch in t)
    if visible == 0:
        if interp.undecodable:
            raise CourseLibraryError(
                "this PDF's text uses fonts without a character map, so it cannot be read here; "
                "export it again as a text PDF, or add a .txt or .md copy",
                "no_text",
            )
        if damaged == len(pages):
            raise CourseLibraryError("this PDF could not be read; it may be damaged", "unreadable")
        raise CourseLibraryError(
            "this PDF has no text to read: it looks like scanned pages or images, and there is no OCR here. "
            "Add a version with selectable text, or a .txt or .md copy",
            "no_text",
        )
    notes = []
    texts, flipped, unsure = _fix_hebrew_order(texts)
    if flipped or unsure:
        notes.append(
            (f"Hebrew order is a guess: {flipped} line(s) looked reversed and were flipped" if flipped else "Hebrew order")
            + (f"; {unsure} mixed line(s) were left as stored" if unsure else "")
            + ". Check with `freefall library search`, or add a .txt copy if it reads wrong"
        )
    notes += _coverage_notes(visible, alnum)
    if empty:
        notes.append(f"{empty} of {len(pages)} pages have no text (scans or pictures) and are not searchable")
    return Extracted("pdf", [(i + 1, None, t) for i, t in enumerate(texts) if t], len(pages), empty, notes)


def _extract_text(data: bytes, kind: str) -> Extracted:
    if data.startswith(b"%PDF-"):
        raise CourseLibraryError("this is a PDF with a text file name; rename it to .pdf and add it again", "unsupported")
    if b"\x00" in data[:8192] and not data.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise CourseLibraryError("this is a binary file, not text", "unreadable")
    try:
        text = data.decode("utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
    except UnicodeDecodeError:
        raise CourseLibraryError("this file is not valid UTF-8 text; save it as UTF-8 and add it again", "unreadable") from None
    text = _tidy(text)
    visible = sum(not ch.isspace() for ch in text)
    if visible == 0:
        raise CourseLibraryError("this file has no text in it", "no_text")
    # A short note is fine; only text with no words at all needs a warning (never "scan": this is text).
    notes = [] if any(ch.isalnum() for ch in text) else _coverage_notes(visible, 0)
    sections: list[tuple[int | None, str | None, str]] = []
    if kind == "markdown":
        heading, buf = None, []
        for line in text.split("\n"):
            m = re.match(r"#{1,6}\s+(.+)", line)
            if m and buf:
                sections.append((None, heading, "\n".join(buf)))
                buf = []
            if m:
                heading = m[1].strip()[:80]
            buf.append(line)
        sections.append((None, heading, "\n".join(buf)))
    else:
        sections.append((None, None, text))
    return Extracted(kind, [s for s in sections if s[2].strip()], 0, 0, notes)


def extract_file(path: str | Path) -> tuple[Extracted, int, str]:
    """(extracted text, file size, SHA-256 of the file) for a document, or a
    CourseLibraryError that says why not. Reads the file; changes nothing."""
    p = Path(path).expanduser()
    kind = SUPPORTED.get(p.suffix.lower())
    if kind is None:
        shown = p.suffix or "no extension"
        raise CourseLibraryError(
            f"{shown} files are not supported; add a PDF, a .txt, or a .md (Markdown) file", "unsupported"
        )
    try:
        info = os.stat(p)
    except FileNotFoundError:
        raise CourseLibraryError("the file was not found; it may have been moved or renamed", "missing") from None
    except OSError as exc:
        raise CourseLibraryError(f"the file cannot be read ({exc.strerror or type(exc).__name__})") from None
    if stat.S_ISDIR(info.st_mode):
        raise CourseLibraryError("this is a folder; choose the files inside it", "unsupported")
    if not stat.S_ISREG(info.st_mode):
        raise CourseLibraryError("this is not a regular file", "unsupported")
    cap = MAX_PDF_BYTES if kind == "pdf" else MAX_TEXT_BYTES
    if info.st_size > cap:
        raise CourseLibraryError(
            f"the file is {info.st_size / 1048576:.1f} MB; the limit is {cap // 1048576} MB for this type. "
            "Split it or add the part you need",
            "limit",
        )
    try:
        with open(p, "rb") as fh:
            data = fh.read(cap + 1)
    except PermissionError:
        raise CourseLibraryError("Freefall is not allowed to read this file (permission denied)") from None
    except OSError as exc:
        raise CourseLibraryError(f"the file cannot be read ({exc.strerror or type(exc).__name__})") from None
    if len(data) > cap:
        raise CourseLibraryError("the file is larger than the limit", "limit")
    if not data.strip():
        raise CourseLibraryError("the file is empty", "no_text")
    extracted = _extract_pdf(data) if kind == "pdf" else _extract_text(data, kind)
    if extracted.chars > MAX_DOC_CHARS:
        raise CourseLibraryError(
            f"the file holds {extracted.chars:,} characters of text; the limit is {MAX_DOC_CHARS:,}. "
            "Split it and add the parts",
            "limit",
        )
    return extracted, info.st_size, hashlib.sha256(data).hexdigest()


# ------------------------------------------------------------------ library
@dataclass(frozen=True)
class Doc:
    id: str
    name: str
    kind: str
    source: str
    enabled: bool
    added: str
    chars: int
    chunks: int
    pages: int
    empty_pages: int
    size: int
    sha256: str
    problem: str = ""
    note: str = ""

    def to_json(self) -> dict:
        return {
            "id": self.id, "name": self.name, "kind": self.kind, "source": self.source, "enabled": self.enabled,
            "added": self.added, "chars": self.chars, "chunks": self.chunks, "pages": self.pages,
            "empty_pages": self.empty_pages, "size": self.size, "problem": self.problem, "note": self.note,
        }  # fmt: skip


@dataclass(frozen=True)
class Excerpt:
    doc_id: str
    doc: str
    locator: str
    text: str
    score: float

    @property
    def label(self) -> str:
        return f"{self.doc}, {self.locator}" if self.locator else self.doc


@dataclass
class _Chunk:
    page: int | None
    heading: str | None
    text: str
    tf: Counter = field(repr=False)
    length: int = 0


# The parsed passages of every document this process has searched, shared by
# every CourseLibrary (each brain makes its own) so a new task does not read
# and tokenize the whole library again. An entry is valid only for the file's
# modification time and size. Searches run in worker threads: the lock covers
# the dictionary, never the (slow) parsing.
_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, tuple[tuple[int, int, int], list[_Chunk]]] = {}
# Bumped (per library folder) whenever a document is removed, switched off or
# the library cleared. A load that began before the bump never enters the
# cache, so text deleted while it was being read is not put back.
_EPOCH: dict[str, int] = {}
MAX_CACHED_DOCS = 2 * MAX_DOCS
MAX_CACHED_CHARS = 2 * MAX_LIBRARY_CHARS  # passages held in memory, over every library in the process


def _printable_name(name: str) -> str:
    name = "".join(ch if ch.isprintable() else " " for ch in name)
    return " ".join(name.split())[:MAX_NAME] or "document"


class CourseLibrary:
    def __init__(self, path: str | Path):
        # Absolute: the cache is keyed by file path, and a relative path would
        # name different libraries after a change of working directory.
        self.path = Path(path).expanduser().absolute()
        # Why the last search() could not use the whole library ("" when it
        # could): names and error types only, never anything a file says.
        # lookup() returns it instead, for callers that search from threads.
        self.problem = ""

    @classmethod
    def in_data_dir(cls, data_dir: str | Path) -> CourseLibrary:
        return cls(Path(data_dir).expanduser() / DIR_NAME)

    @property
    def index_path(self) -> Path:
        return self.path / INDEX_NAME

    def _chunk_path(self, doc_id: str) -> Path:
        return self.path / f"{doc_id}.json"

    # ------------------------------------------------------------------ read
    def _read_index(self) -> list[Doc]:
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            raise CourseLibraryError(
                f"cannot read the course library index {self.index_path}: {exc}. "
                "Fix or delete it, or run: freefall library clear",
                "store",
            ) from exc
        docs = raw.get("docs") if isinstance(raw, dict) else None
        if not isinstance(docs, list) or raw.get("version") != 1:
            raise CourseLibraryError(
                f"cannot read the course library index {self.index_path}: unexpected format. "
                "Fix or delete it, or run: freefall library clear",
                "store",
            )
        out: list[Doc] = []
        for item in docs[:MAX_DOCS]:
            try:
                doc = Doc(
                    id=str(item["id"]), name=_printable_name(str(item["name"])), kind=str(item["kind"]),
                    source=str(item.get("source", "")), enabled=bool(item["enabled"]), added=str(item.get("added", "")),
                    chars=int(item["chars"]), chunks=int(item["chunks"]), pages=int(item.get("pages", 0)),
                    empty_pages=int(item.get("empty_pages", 0)), size=int(item.get("size", 0)),
                    sha256=str(item.get("sha256", "")), note=str(item.get("note", ""))[:300],
                )  # fmt: skip
            except (KeyError, TypeError, ValueError):
                continue
            if re.fullmatch(r"[0-9a-f]{12}", doc.id):
                out.append(doc)
        return out

    def docs(self) -> list[Doc]:
        """Every document, with `problem` set when its stored text is gone."""
        out = []
        for doc in self._read_index():
            if not self._chunk_path(doc.id).is_file():
                doc = Doc(**{**doc.__dict__, "problem": "its stored text is missing; remove it and add the file again"})
            out.append(doc)
        return out

    # ----------------------------------------------------------------- write
    @contextmanager
    def _locked(self):
        """One writer at a time: an exclusive lock on a lock file for the
        whole read-modify-write (same scheme as the per-app notes)."""
        try:
            self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.path / ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            raise CourseLibraryError(f"cannot write to {self.path}: {exc.strerror or exc}", "store") from exc
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            elif msvcrt is not None:
                try:
                    _lock_windows(fd)
                except AppNotesError as exc:
                    raise CourseLibraryError(str(exc), "store") from exc
                try:
                    yield
                finally:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                yield
        finally:
            os.close(fd)

    def _write_json(self, target: Path, payload: dict) -> None:
        fd, tmp = tempfile.mkstemp(dir=self.path, prefix=target.name + ".", suffix=".tmp")  # 0600
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
            _while_shared(lambda: os.replace(tmp, target))
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def _write_index(self, docs: list[Doc]) -> None:
        rows = [{k: v for k, v in d.to_json().items() if k != "problem"} | {"sha256": d.sha256} for d in docs]
        self._write_json(self.index_path, {"version": 1, "docs": rows})

    def _unlink(self, path: Path) -> None:
        try:
            _while_shared(path.unlink)
        except FileNotFoundError:
            pass

    def add(self, path: str | Path) -> Doc:
        """Read one file and add its text. Raises CourseLibraryError (with a
        `code`) when the file is unsupported, unreadable, has no text, is
        already there, or would break a limit."""
        source = Path(path).expanduser()
        try:
            source = source.resolve()
        except OSError:
            pass
        extracted, size, digest = extract_file(source)
        passages: list[tuple[int | None, str | None, str]] = []
        for page, heading, text in extracted.pages:
            passages.extend((page, heading, piece) for piece in split_passages(text))
        doc = Doc(
            id=digest[:12], name=_printable_name(source.name), kind=extracted.kind, source=str(source), enabled=True,
            added=time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z", chars=extracted.chars,
            chunks=len(passages), pages=extracted.page_count, empty_pages=extracted.empty_pages, size=size,
            sha256=digest, note="; ".join(extracted.notes)[:300],
        )  # fmt: skip
        with self._locked():
            docs = self._read_index()
            same = next((d for d in docs if d.id == doc.id), None)
            if same is not None:
                raise CourseLibraryError(f"this file is already in the library as {same.name}", "duplicate")
            if len(docs) >= MAX_DOCS:
                raise CourseLibraryError(f"the library holds at most {MAX_DOCS} documents; remove one first", "limit")
            if sum(d.chars for d in docs) + doc.chars > MAX_LIBRARY_CHARS:
                raise CourseLibraryError(
                    f"adding this would pass the library's limit of {MAX_LIBRARY_CHARS:,} characters of text; "
                    "remove a document first",
                    "limit",
                )
            self._write_json(self._chunk_path(doc.id), {"version": 1, "chunks": [list(p) for p in passages]})
            try:
                self._write_index([*docs, doc])
            except BaseException:
                self._unlink(self._chunk_path(doc.id))
                raise
        return doc

    def add_many(self, paths) -> tuple[list[Doc], list[dict]]:
        """Add each file; one that fails does not stop the others. Returns
        (documents added, [{"path", "name", "code", "error"}])."""
        added: list[Doc] = []
        failed: list[dict] = []
        for p in paths:
            try:
                added.append(self.add(p))
            except CourseLibraryError as exc:
                failed.append({"path": str(p), "name": _printable_name(Path(str(p)).name), "code": exc.code, "error": str(exc)})
            except OSError as exc:
                failed.append({"path": str(p), "name": _printable_name(Path(str(p)).name), "code": "store", "error": str(exc)})
        return added, failed

    def _find(self, docs: list[Doc], ref: str) -> Doc:
        ref = (ref or "").strip()
        if not ref:
            raise CourseLibraryError("name a document: its id or its file name (see: freefall library list)", "not_found")
        exact = [d for d in docs if d.id == ref]
        if not exact and len(ref) >= 4:
            exact = [d for d in docs if d.id.startswith(ref.lower())]
        if not exact:
            exact = [d for d in docs if d.name.casefold() == ref.casefold()]
        if not exact:
            raise CourseLibraryError(f"no document {ref!r} in the library", "not_found")
        if len(exact) > 1:
            raise CourseLibraryError(f"{ref!r} names {len(exact)} documents; use an id: " + ", ".join(d.id for d in exact), "ambiguous")
        return exact[0]

    def set_enabled(self, ref: str, enabled: bool) -> Doc:
        with self._locked():
            docs = self._read_index()
            doc = self._find(docs, ref)
            new = Doc(**{**doc.__dict__, "enabled": enabled})
            self._write_index([new if d.id == doc.id else d for d in docs])
            self._bump()
            if not enabled:
                self._forget(keep=[d for d in docs if d.id != doc.id and d.enabled])
        return new

    def remove(self, ref: str) -> Doc:
        """Take a document out of the library: its stored text goes, the
        original file is not touched."""
        with self._locked():
            docs = self._read_index()
            doc = self._find(docs, ref)
            self._write_index([d for d in docs if d.id != doc.id])
            self._unlink(self._chunk_path(doc.id))
            self._bump()
        with _CACHE_LOCK:
            _CACHE.pop(str(self._chunk_path(doc.id)), None)
        return doc

    def clear(self) -> None:
        """Delete every stored passage and the index. Original files stay."""
        with self._locked():
            for f in self.path.glob("*.json"):
                self._unlink(f)
            self._bump()
        self._forget(keep=())

    # ---------------------------------------------------------------- search
    def _load(self, doc: Doc) -> list[_Chunk] | None:
        """The passages of a document, or None when its stored text cannot be read."""
        path = self._chunk_path(doc.id)
        try:
            with _CACHE_LOCK:
                epoch = _EPOCH.get(str(self.path), 0)
            info = path.stat()
            # The inode too: every write here replaces the file, so a rewrite
            # of the same size within one timestamp tick is still noticed.
            key = (info.st_mtime_ns, info.st_size, info.st_ino)
            with _CACHE_LOCK:
                cached = _CACHE.get(str(path))
            if cached and cached[0] == key:
                return cached[1]
            rows = json.loads(path.read_text(encoding="utf-8"))["chunks"]
            chunks = []
            for page, heading, text in rows:
                words = [v for w in _words(text) if (v := _variants(w))]
                tf = Counter(form for v in words for form in v)
                chunks.append(_Chunk(page, heading, text, tf, len(words) or 1))
        except (OSError, ValueError, KeyError, TypeError):
            return None
        with _CACHE_LOCK:
            if _EPOCH.get(str(self.path), 0) != epoch or not self._same_file(path, key) or not self._listed(doc):
                return chunks  # removed, switched off or rewritten while it was read: use it once, keep nothing
            _CACHE.pop(str(path), None)
            _CACHE[str(path)] = (key, chunks)  # newest last
            held = sum(len(c.text) for _, cs in _CACHE.values() for c in cs)
            while len(_CACHE) > 1 and (len(_CACHE) > MAX_CACHED_DOCS or held > MAX_CACHED_CHARS):
                oldest = next(iter(_CACHE))
                held -= sum(len(c.text) for c in _CACHE.pop(oldest)[1])
        return chunks

    def _listed(self, doc: Doc) -> bool:
        """Whether the index on disk, as it is now, still lists `doc` as enabled.
        Other processes (Settings runs the `library` command) change that file
        without touching this process's epoch."""
        try:
            return any(d.id == doc.id and d.enabled for d in self._read_index())
        except CourseLibraryError:
            return False

    @staticmethod
    def _same_file(path: Path, key: tuple[int, int, int]) -> bool:
        try:
            info = path.stat()
        except OSError:
            return False
        return (info.st_mtime_ns, info.st_size, info.st_ino) == key

    def _bump(self) -> None:
        with _CACHE_LOCK:
            _EPOCH[str(self.path)] = _EPOCH.get(str(self.path), 0) + 1

    def still_enabled(self, excerpts: list[Excerpt]) -> list[Excerpt]:
        """`excerpts` minus those of a document that is no longer in the
        library, is switched off, or has lost its stored text, judged by the
        index as it is now. Call it as late as possible before text is used."""
        try:
            live = {d.id for d in self._read_index() if d.enabled and self._chunk_path(d.id).is_file()}
        except CourseLibraryError:
            return []
        return [e for e in excerpts if e.doc_id in live]

    def _forget(self, keep) -> None:
        """Drop this library's cached passages, except those of the files in
        `keep`: a removed or switched-off document leaves memory with its entry."""
        mine = {str(self._chunk_path(d.id)) for d in keep}
        with _CACHE_LOCK:
            for key in [k for k in _CACHE if Path(k).parent == self.path and k not in mine]:
                del _CACHE[key]

    def search(self, query: str, *, max_excerpts: int = MAX_EXCERPTS) -> list[Excerpt]:
        """lookup() that keeps its problem in `self.problem` (for one caller at a time)."""
        found, self.problem = self.lookup(query, max_excerpts=max_excerpts)
        return found

    def lookup(self, query: str, *, max_excerpts: int = MAX_EXCERPTS) -> tuple[list[Excerpt], str]:
        """(excerpts, problem). The passages of the enabled documents that best match `query`: at
        most max_excerpts (never more than MAX_EXCERPTS), MAX_PER_DOC from one
        document, MAX_TOTAL_CHARS in all. Empty when nothing matches well.

        A request with two or more concepts that the library holds needs a
        passage with at least two of them; words no document holds ("teach",
        "quiz") are not held against it. A concept found in more than half of a
        large library counts for nothing while a more specific one is asked
        for, and an app verb is no match on its own, so "open Safari" does not
        pull in a passage that merely says "open". A request that names no subject
        ("help me solve this") has nothing to match and gets nothing. Never
        raises: a broken library means no excerpts, not a failed request, and
        `problem` says why so the caller can tell the user. Safe to call from
        several threads at once."""
        problem = ""
        try:
            docs = [d for d in self._read_index() if d.enabled]
        except CourseLibraryError:
            problem = (
                "The course library could not be read, so no course excerpts were used. "
                "Check Settings > Privacy > Course library, or run: freefall library list"
            )
            return [], problem
        self._forget(keep=docs)  # a document removed or switched off elsewhere leaves memory too
        q = concepts(str(query)[:MAX_QUERY_CHARS])
        if not docs or not q:
            return [], problem
        pool: list[tuple[Doc, _Chunk]] = []
        broken: list[str] = []
        for d in docs:
            chunks = self._load(d)
            if chunks is None:
                broken.append(d.name)
            else:
                pool.extend((d, c) for c in chunks)
        if broken:
            shown = ", ".join(broken[:3]) + (f" and {len(broken) - 3} more" if len(broken) > 3 else "")
            problem = (
                f"{len(broken)} course document(s) could not be used because their stored text is missing or "
                f"damaged: {shown}. Remove them and add the files again."
            )
        n = len(pool)
        if n == 0:
            return [], problem
        # A concept is found in a passage under any of its forms; the thresholds
        # below count concepts, so "הגבול" (one concept, two forms) asks for
        # one match, not two.
        df = [sum(1 for _, c in pool if any(f in c.tf for f in g)) for g in q]
        common = {i for i in range(len(q)) if n >= 10 and df[i] / n > 0.5}  # says nothing about which passage
        specific = [i for i in range(len(q)) if i not in common]
        if any(df[i] for i in specific):
            # Concepts found in most passages are set aside; what is asked for is counted among the rest.
            usable = [i for i in specific if df[i]]
            lone_verb = len(usable) == 1 < len(q) and q[usable[0]] & _APP_VERBS
            need = 2 if lone_verb else min(2, len(usable))
        else:
            # Nothing specific was asked about (or nothing specific is in the library): the common
            # concepts are all there is ("matrix" in a library about matrices), and still need
            # two of them when two were asked.
            usable, need = [i for i in range(len(q)) if df[i]], min(2, len(q))
        if len(usable) < need:
            return [], problem
        avg = sum(c.length for _, c in pool) / n
        k1, b = 1.5, 0.75
        scored: list[tuple[float, int, Doc, _Chunk]] = []
        for idx, (d, c) in enumerate(pool):
            hit = [i for i in usable if any(f in c.tf for f in q[i])]
            if len(hit) < need:
                continue
            score = 0.0
            for i in hit:
                idf = math.log(1 + (n - df[i] + 0.5) / (df[i] + 0.5))
                f = max(c.tf.get(form, 0) for form in q[i])
                score += idf * f * (k1 + 1) / (f + k1 * (1 - b + b * c.length / avg))
            scored.append((score, -idx, d, c))
        scored.sort(key=lambda s: (s[0], s[1]), reverse=True)
        out: list[Excerpt] = []
        per_doc: Counter = Counter()
        total = 0
        seen: set[str] = set()
        for score, _, d, c in scored:
            if len(out) >= min(max_excerpts, MAX_EXCERPTS):
                break
            if per_doc[d.id] >= MAX_PER_DOC or c.text in seen:
                continue
            text = c.text[:CHUNK_CHARS]
            if total + len(text) > MAX_TOTAL_CHARS:
                continue
            locator = f"p. {c.page}" if c.page else (f"section: {c.heading}" if c.heading else "")
            out.append(Excerpt(d.id, d.name, locator, text, round(score, 3)))
            per_doc[d.id] += 1
            seen.add(c.text)
            total += len(text)
        return self.still_enabled(out), problem  # a document switched off or removed meanwhile is out

    def search_conversation(self, question: str, earlier=(), *, max_excerpts: int = MAX_EXCERPTS) -> list[Excerpt]:
        """search() for the current question of a conversation: see
        retrieval_query for when an earlier question lends its subject."""
        return self.search(retrieval_query(question, earlier), max_excerpts=max_excerpts)

    def lookup_conversation(self, question: str, earlier=()) -> tuple[list[Excerpt], str]:
        """(excerpts, problem) for the current question of a conversation."""
        return self.lookup(retrieval_query(question, earlier))
