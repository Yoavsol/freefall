"""The website states the current release facts: Freefall runs on Mac, Windows and Linux.

AI answers quote these pages, so a page that still reads "macOS only" or names an old
release as the newest gets repeated as fact.
"""

import html
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# The site source; the public repo has no scripts/, it serves the same pages from docs/
# with {{REPO_URL}} filled in.
SITE = ROOT / "scripts" / "public" / "site"
if not SITE.is_dir():
    SITE = ROOT / "docs"
REPO_URL = r"(?:\{\{REPO_URL\}\}|https://github\.com/[\w.-]+/[\w.-]+)"

# The vendor app's name in page paths, split so the public export's renames leave it as is.
VENDOR = "sky" + "dive"

# Pages that compare Freefall with other products: their first paragraph answers
# what Freefall is and where it runs.
ANSWER_FIRST = [
    f"best-openai-{VENDOR}-alternatives/index.html",
    "freefall-vs-opensky/index.html",
    f"freefall-vs-openai-{VENDOR}/index.html",
    f"openai-{VENDOR}-alternative-windows/index.html",
    f"openai-{VENDOR}-alternative-linux/index.html",
]

# Phrases from before v0.3.0 that would tell a reader Freefall is Mac-only or out of date.
STALE = [
    "Freefall runs on macOS today",
    "Freefall runs on macOS 14 or later, and Windows",
    "in preview from v0.2.0",
    "v0.2.0 adds",
    "1,200+",
    "190+ forks",
    "Freefall is built from source today",
    # Star and fork counts from 17 Dec 2026: Freefall, Opensky, DeskDive.
    "24,000+",
    "4,300+ forks",
    "4,400+ stars",
    "2,000+ stars, 226 forks",
]

# A star or fork count, such as "38,000+ GitHub stars" or "530+ forks".
COUNT = re.compile(r"\b\d[\d,]*(\+?)\s+(?:GitHub\s+)?(?:stars|forks)\b")
# "As of 21 Dec 2026" or "(21 Dec 2026)".
DATED = re.compile(r"(?:\b[Aa]s of |\()\d{1,2} (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) 20\d\d\b")
# How far, in page text without tags, a count may sit from its date: the same
# sentence, or a table row under a dated caption.
NEAR = 1500


def pages():
    return sorted(SITE.rglob("*.html")) + [SITE / "llms.txt"]


def test_no_page_repeats_pre_release_platform_facts():
    found = [
        f"{p.relative_to(SITE)}: {phrase}"
        for p in pages()
        for phrase in STALE
        if phrase in p.read_text(encoding="utf-8")
    ]
    assert found == []


def test_star_and_fork_counts_are_rounded_down_with_a_plus_and_dated():
    """Counts move daily, so each one reads as a floor ("4,900+") with a date near it."""
    bare, undated = [], []
    for p in pages():
        # A space for each tag, so table cells do not run together ("forks39,000+").
        text = re.sub(r"<[^>]+>", " ", p.read_text(encoding="utf-8"))
        for m in COUNT.finditer(text):
            where = f"{p.relative_to(SITE)}: {m.group(0)}"
            if not m.group(1):
                bare.append(where)
            if not DATED.search(text[max(0, m.start() - NEAR) : m.end() + NEAR]):
                undated.append(where)
    assert bare == []
    assert undated == []


def test_comparison_pages_answer_first_with_all_three_platforms():
    for rel in ANSWER_FIRST:
        text = (SITE / rel).read_text(encoding="utf-8")
        after_h1 = text.split("</h1>", 1)[1]
        first = re.search(r"<p[^>]*>(.*?)</p>", after_h1, re.S).group(1)
        assert "Freefall" in first, rel
        assert "Mac, Windows and Linux" in first, rel


def test_platform_pages_name_the_downloads_first_and_give_install_steps():
    """AI answers for Windows, Linux and Opensky questions quote the first paragraph."""
    for rel in (
        f"openai-{VENDOR}-alternative-windows/index.html",
        f"openai-{VENDOR}-alternative-linux/index.html",
        "freefall-vs-opensky/index.html",
    ):
        text = (SITE / rel).read_text(encoding="utf-8")
        first = re.search(r"<p[^>]*>(.*?)</p>", text.split("</h1>", 1)[1], re.S).group(1)
        assert "Freefall-windows-x64.msi" in first, rel
        assert "Freefall-linux-x86_64.AppImage" in first, rel
        assert 'id="install"' in text, rel


def test_home_page_has_a_dated_whats_new_linking_the_release():
    text = (SITE / "index.html").read_text(encoding="utf-8")
    section = text.split('id="whats-new"', 1)[1].split("<h2", 1)[0]
    assert "v0.3.1" in text.split('id="whats-new"', 1)[1][:80]
    assert "23 Dec 2026" in section
    assert re.search(REPO_URL + r"/releases/tag/v0\.3\.1", section)
    assert '"softwareVersion": "0.3.1"' in text and "/releases/tag/v0.3.1" in text.split('"downloadUrl"', 1)[1][:80]


def test_llms_txt_says_freefall_is_not_macos_only():
    text = (SITE / "llms.txt").read_text(encoding="utf-8")
    assert "Mac, Windows and Linux" in text.split("\n\n", 2)[1]
    assert "not macOS only" in text


def canonical(p: Path) -> str:
    return re.search(r'<link rel="canonical" href="([^"]+)"', p.read_text(encoding="utf-8")).group(1)


def test_every_page_with_a_site_canonical_is_in_the_sitemap():
    """Pages whose canonical is on this site are listed; pages that point elsewhere are not."""
    base = canonical(SITE / "index.html").rstrip("/")  # {{SITE_URL}}, or the URL the export wrote
    sitemap = (SITE / "sitemap.xml").read_text(encoding="utf-8")
    listed = set(re.findall(r"<loc>([^<]+)</loc>", sitemap))
    own = set()
    for p in SITE.rglob("index.html"):
        href = canonical(p)
        if href.startswith(base + "/"):
            assert href == base + "/" + "".join(f"{part}/" for part in p.relative_to(SITE).parts[:-1]), p
            own.add(href)
    assert f"{base}/openai-{VENDOR}-alternative-windows/" in own
    assert own == listed


def test_json_ld_parses_and_every_faq_question_is_on_the_page():
    """Structured data is valid JSON, and each FAQ entry is also a visible question."""
    for p in sorted(SITE.rglob("index.html")):
        text = p.read_text(encoding="utf-8")
        for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', text, re.S):
            data = json.loads(block)
            for node in data.get("@graph", [data]):
                if node.get("@type") != "FAQPage":
                    continue
                shown = re.findall(r"<h3>(.*?)</h3>", text)
                for q in node["mainEntity"]:
                    assert html.escape(q["name"], quote=False) in shown, f"{p.relative_to(SITE)}: {q['name']}"


def main_of(text: str) -> str:
    return re.split(r"<main[^>]*>", text, maxsplit=1)[1].split("</main>", 1)[0]


def test_home_and_alternatives_link_the_opensky_page():
    home = main_of((SITE / "index.html").read_text(encoding="utf-8"))
    assert 'href="freefall-vs-opensky/"' in home
    main = main_of((SITE / f"best-openai-{VENDOR}-alternatives/index.html").read_text(encoding="utf-8"))
    assert 'href="../freefall-vs-opensky/"' in main


def test_vs_opensky_dates_the_safety_changes_since_22_dec():
    text = (SITE / "freefall-vs-opensky/index.html").read_text(encoding="utf-8")
    section = text.split('id="since-22-dec"', 1)[1].split("<h2", 1)[0]
    items = re.findall(r"<li>(.*?)</li>", section, re.S)
    assert len(items) >= 5
    for item in items:
        assert DATED.search(item), item
    for phrase in ("always ask", "Password managers blacked out", "Typed text kept out of logs", "Wayland"):
        assert phrase in section


def test_every_page_starts_with_a_skip_link_to_main():
    """The first focusable element skips the header and lands on <main id="main">."""
    for p in sorted(SITE.rglob("*.html")):
        text = p.read_text(encoding="utf-8")
        body = text.split("<body>", 1)[1]
        first = re.search(r"<(a|button|input|select|textarea)\b[^>]*>", body).group(0)
        assert 'class="skip"' in first and 'href="#main"' in first, p.relative_to(SITE)
        assert re.search(r'<main id="main"', body), p.relative_to(SITE)


def luminance(hex_color: str) -> float:
    rgb = [int(hex_color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a: str, b: str) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def test_button_text_has_at_least_4_5_to_1_contrast_in_both_themes():
    css = (SITE / "style.css").read_text(encoding="utf-8")
    assert "background: var(--btn-bg)" in css.split(".btn {", 1)[1].split("}", 1)[0]
    themes = re.findall(
        r"(?:^:root|:root:not\(\[data-theme=\"light\"\]\)|^:root\[data-theme=\"dark\"\]) \{(.*?)\}", css, re.S | re.M
    )
    assert len(themes) == 2
    for block in themes:
        var = dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6})", block))
        for bg in ("btn-bg", "btn-hover"):
            assert contrast(var["accent-ink"], var[bg]) >= 4.5, (bg, var[bg])


def test_narrow_tables_label_every_cell_for_the_stacked_phone_layout():
    """On phones the narrow tables stack, so each body cell carries its column name."""
    for p in sorted(SITE.rglob("*.html")):
        text = p.read_text(encoding="utf-8")
        for wrapper, attrs, table in re.findall(r'<div class="([^"]*)">\s*<table([^>]*)>(.*?)</table>', text, re.S):
            if "compare" in attrs or "<thead>" not in table:
                continue
            assert "stack" in wrapper.split(), p.relative_to(SITE)
            tbody = table.split("<tbody>", 1)[1]
            cells = re.findall(r"<td\b[^>]*>", tbody)
            assert cells and all("data-label=" in c for c in cells), p.relative_to(SITE)
