"""Synthetic PDFs for the course library tests, written byte by byte here.

Nothing real is read: every page says something invented about linear algebra,
discrete math or intro CS. `assemble` writes a valid cross-reference table, so
the files are well-formed PDFs, though the library's reader never needs it.
"""

from __future__ import annotations

import zlib


def stream(entries: str, data: bytes, flate: bool = True) -> bytes:
    if flate:
        data = zlib.compress(data)
        entries += " /Filter /FlateDecode"
    return f"<< {entries} /Length {len(data)} >>".encode() + b"\nstream\n" + data + b"\nendstream"


def assemble(objs: dict[int, bytes], trailer: str = "/Root 1 0 R") -> bytes:
    out = bytearray(b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n")
    offsets = {}
    for num, body in objs.items():
        offsets[num] = len(out)
        out += f"{num} 0 obj\n".encode() + body + b"\nendobj\n"
    size = max(objs) + 1
    xref = len(out)
    out += f"xref\n0 {size}\n0000000000 65535 f \n".encode()
    for n in range(1, size):
        out += (f"{offsets[n]:010d} 00000 n \n" if n in offsets else "0000000000 65535 f \n").encode()
    out += f"trailer\n<< /Size {size} {trailer} >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def _escape(text: str) -> bytes:
    raw = text.encode("cp1252")
    return raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def _content(lines: list[str], hexed: dict[str, int] | None = None) -> bytes:
    out = [b"BT /F1 12 Tf 14 TL 72 720 Td"]
    for line in lines:
        if hexed is not None:
            out.append(b"<" + b"".join(f"{hexed[c]:04x}".encode() for c in line) + b"> Tj T*")
        else:
            out.append(b"(" + _escape(line) + b") Tj T*")
    out.append(b"ET")
    return b"\n".join(out)


def _tounicode(codes: dict[str, int]) -> bytes:
    rows = "\n".join(f"<{code:04x}> <{ord(ch):04x}>" for ch, code in codes.items())
    return (
        "/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
        "1 begincodespacerange <0000> <FFFF> endcodespacerange\n"
        f"{len(codes)} beginbfchar\n{rows}\nendbfchar\nendcmap end end"
    ).encode()


def text_pdf(pages: list[list[str]], *, flate: bool = True, type0: bool = True, to_unicode: bool = True) -> bytes:
    """One text page per list of lines. type0: a composite font whose two-byte
    codes only a ToUnicode map explains (to_unicode False leaves it out)."""
    chars = sorted({c for page in pages for line in page for c in line})
    codes = {c: i + 1 for i, c in enumerate(chars)}
    objs: dict[int, bytes] = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: f"<< /Type /Pages /Count {len(pages)} /Kids [{' '.join(f'{10 + 2 * i} 0 R' for i in range(len(pages)))}] >>".encode(),
    }
    if type0:
        tu = " /ToUnicode 4 0 R" if to_unicode else ""
        objs[3] = f"<< /Type /Font /Subtype /Type0 /BaseFont /Synthetic /Encoding /Identity-H /DescendantFonts [5 0 R]{tu} >>".encode()
        objs[4] = stream("", _tounicode(codes), flate)
        objs[5] = b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /Synthetic /CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> >>"
    else:
        objs[3] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"
    for i, lines in enumerate(pages):
        objs[10 + 2 * i] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {11 + 2 * i} 0 R "
            "/Resources << /Font << /F1 3 0 R >> >> >>"
        ).encode()
        objs[11 + 2 * i] = stream("", _content(lines, codes if type0 else None), flate)
    return assemble(objs)


def raw_pdf(content: bytes, font: str = "/Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding",
            extra: dict[int, bytes] | None = None, xobjects: str = "") -> bytes:
    """A one-page PDF around any content stream, font dictionary and extra objects."""
    objs = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        3: (
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            f"/Resources << /Font << /F1 5 0 R >> {xobjects} >> >>"
        ).encode(),
        4: stream("", content),
        5: f"<< {font} >>".encode(),
        **(extra or {}),
    }
    return assemble(objs)


def image_only_pdf(pages: int = 2) -> bytes:
    """Pages that are one picture each and have no text at all (a scan)."""
    objs = {1: b"<< /Type /Catalog /Pages 2 0 R >>", 3: stream("/Type /XObject /Subtype /Image /Width 8 /Height 8 /ColorSpace /DeviceGray /BitsPerComponent 8", bytes(range(64)))}
    kids = []
    for i in range(pages):
        objs[10 + 2 * i] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {11 + 2 * i} 0 R "
            "/Resources << /XObject << /Im0 3 0 R >> >> >>"
        ).encode()
        objs[11 + 2 * i] = stream("", b"q 612 0 0 792 0 0 cm /Im0 Do Q")
        kids.append(f"{10 + 2 * i} 0 R")
    objs[2] = f"<< /Type /Pages /Count {pages} /Kids [{' '.join(kids)}] >>".encode()
    return assemble(objs)


def object_stream_pdf(lines: list[str]) -> bytes:
    """The catalog, page tree, page and font live inside an object stream (as
    in most PDFs written since 2004); only the content stream is top level."""
    inner = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        5: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    }
    header, body = [], b""
    for num, text in inner.items():
        header.append(f"{num} {len(body)}")
        body += text + b"\n"
    head = " ".join(header).encode() + b"\n"
    objs = {4: stream("", _content(lines)), 6: stream(f"/Type /ObjStm /N {len(inner)} /First {len(head)}", head + body)}
    return assemble(objs)


def encrypted_pdf() -> bytes:
    """A text PDF whose trailer names an Encrypt dictionary."""
    base = text_pdf([["Secret lecture notes about vector spaces."]], type0=False)
    return base.replace(b"/Root 1 0 R", b"/Root 1 0 R /Encrypt 9 0 R", 1)
