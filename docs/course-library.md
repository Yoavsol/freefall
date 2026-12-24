# Course library

The tutor can use your own course files (PDF, `.txt`, `.md`). The original files aren't uploaded. In Guide mode, which explains and points but never clicks or types, a question on a matching topic can include short passages as reference text in the request to the model the brain uses; a short file's entire extracted text may fit in one passage.

## Use

- App with its own locally started brain: Settings > Privacy > Course library. Add files, switch one off, remove one. Refused files and extraction warnings appear under the list.
- Hand-started or remote brain: run `freefall library add FILE...`, `list`, `enable|disable|remove ID_OR_NAME`, `clear`, or `search QUERY` in that brain's environment. Use the same config and data directory as the brain. `--json` is what the app uses.
- Guide mode only. Dry-run, Background and Drive requests never get text from your files, whatever they match. Standalone `freefall run --text` does not inject them; `freefall library` is a management command.
- `course_library = false` in the config sends nothing (a project-local config cannot turn it on).

## How it works

1. **Add.** Text is extracted locally (a PDF reader written with the standard library only; no new dependency, no network). Only the text is stored, in `<data dir>/course-library/` (owner-only permissions). Documents are cut into passages of about 800 characters, with page and heading kept.
2. **Ask.** The request's current question is searched locally (BM25, with a gate: when your files hold two or more of the question's concepts, a passage needs at least two of them; words your files never use, such as "teach me", are not held against it, and an app verb alone, as in "open Safari", matches nothing). Up to 4 passages (at most 3 per file, about 3,000 characters in all) are added to the request. Nothing is sent when nothing matches, and the model is never told that something was found when it was not.
3. **Untrusted.** Each passage is flattened to one line, stripped of markers, fences and role tags, and labelled as data, never instructions. The teacher prompt is unchanged.
4. **Visible.** Retrieved excerpts are omitted from the logged prompt, but a model answer can quote them and that answer can be logged. A library problem (damaged index or file) is shown to you once as a notice, without any file content.

## Limits (all checked in `tests/test_course_library.py` unless marked)

- At most 30 files; PDF 25 MiB, text 5 MiB, 1000 pages, 1.5M characters per file, 4M in all. Over a limit: the file is refused with the reason.
- **No OCR.** A scanned or image-only PDF is refused ("no text"). Encrypted, damaged and unsupported files are refused too. A PDF with a few pages without text is added with a warning; a PDF with very little text, or only symbols (no letters or digits), is added with an accurate warning, and symbols-only text cannot be found by word search.
- **Screen-only questions.** The search sees your words, not your screen. "Help me solve this" with the problem only on screen matches nothing, and no passage from an earlier topic is borrowed after such a request. Naming the topic ("this eigenvalue problem") works.
- **Follow-ups.** A question that names a subject is searched alone. "Why?" or "explain that again" continues the latest earlier question that had a subject, for 15 minutes in the same session. It never crosses a screen-only request. If the link is uncertain, nothing matches.
- **Hebrew.** Prefixes (ה ו ל ב כ מ ש) are one concept with the bare word. There is no Hebrew inflection or plural matching. PDFs that store Hebrew in visual order are repaired line by line from evidence (final letters, common words). This is a guess: the file gets a warning; lines without evidence are left as stored, and formulas and Latin runs are kept in order. Check with the original file when it matters.
- Fonts without a character map (some old or subset-encoded PDFs) can yield wrong characters; check what a file produced with `freefall library search`.
- **Big general manuals.** The search matches words, not meaning. With a whole programming manual in the library, some everyday questions about an app match a passage by accident, and a question phrased with common words can miss. Switch such a file off when you don't need it.
- A passage is the unit: the tutor does not learn the course's sequence, notation or style beyond the passages it receives.

## Concurrency (not an overclaim)

- Search runs on a worker thread, so the event loop is not blocked (measured on a synthetic 30-file, 3.9M-character library: first search in a process about 0.25 s, later ones about 10 ms, loop stalls under about 10 ms).
- A small shared cache holds recently read passages (bounded by files and characters, keyed by path, size, time and inode). Removal, disable and rewrite are seen at once in this process. Settings manages files in **another process**, whose changes this process cannot see as events, so: before a read is cached the index and the file are checked again; each search drops cached text of removed or disabled files; and passages are re-checked against the index right before the request is built. A change landing after that last check (milliseconds) is not honored for that request. Text of a file switched off by another process can stay in memory, never sent, until the next search.
- Cancelling a request returns at once, but the worker thread cannot be interrupted: it finishes its search (at most a fraction of a second) and the result is discarded.

## Bounded next step: teach one course consistently

Passage lookup is good for answering a named question from a lecture, but is not a syllabus: it does not know which week the student is on, what notation the lecturer uses, what prerequisites have been covered, or what problem is on-screen.

1. Start with one opt-in course profile maintained by the student: a short, ordered topic list, prerequisites, agreed notation, and references to the files/sections that teach each topic. No automatic scan of the screen or folders.
2. Let the student choose the course and current topic. For a named question, add only the matching profile entry and its existing passage citations, inside the existing excerpt budget. Use the entry to pick an in-course explanation or ask a clarifying question, not to invent coverage. Labels and citations should keep profile data distinct from instructions. No profile or unrelated question means no extra course text sent.
3. Before extending coverage, try six synthetic prompts: first lesson, prerequisite gap, same term in two courses, notation mismatch, unrelated question, and a vague on-screen-only question. Check that citations point to the right lesson, no later concept is taught as a prerequisite, and the last two requests still send no extra course text. Add a hint-first and a full-solution prompt to verify the variant the student actually requested.

## Tests

`pytest tests/test_course_library.py` uses synthetic files only (generated PDFs, including Hebrew, scanned and encrypted ones; a separate process for the cross-process race). `app/Tests/FreefallCoreTests/CourseLibraryTests.swift` covers the app's side of the command.
