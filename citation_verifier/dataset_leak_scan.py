r"""Scan files for any trace of the Tow Center's protected dataset (#737).

The Tow Center distributes ``GenAISearch_Data.csv`` encrypted so that
its 200 article excerpts stay out of AI crawlers. The On the Record
replication depends on that: an engine must *search* for the source,
and a future model must not have memorized the answer key. So no
excerpt and no ground-truth URL may ever appear in this repository, in
a test fixture, a document, a web page, or an encoded payload inside
one. (The dataset carries no headline column; its first column is a
publisher-and-engine label, so there is nothing to guard there.)

This tool reads the local, decrypted dataset (which itself must never
be committed) and scans files, or a whole git tree, for:

- any run of ``WINDOW`` consecutive words from any excerpt, compared as
  words with punctuation and quote characters removed (the same
  tokenizer the verifier uses), so a fragment inside a quoted string
  literal, split across literals or lines, is still caught;
- the same runs inside encoded payloads: base64, character-code
  arrays, ``\\xNN`` and ``\\uNNNN`` string escapes, percent-encoding,
  and HTML entities, so text "drawn, not typed" into a page does not
  hide from an agent that reads the source;
- any ground-truth URL path, matched against a view of the file with
  quotes and whitespace removed, so a URL split across string literals
  is still caught;
- any run of ``WINDOW`` consecutive words from a chatbot's *answer*,
  in the dataset's answer column or in our own runs' saved answers,
  that names a case: it holds a word of four or more letters that
  appears in answers to at most ``RARE_WORD_CASES`` cases (a headline's
  "kangaroo", not "could not find the article"), it was used for fewer
  than ``STOCK_PHRASE_CASES`` cases, and it is not part of the public
  study question;
- any link that shares its first ``MIN_SHARED_PATH`` or more path
  characters with the correct link or a cited link for at most
  ``MAX_NAMED_CASES`` cases on the same site, when the shared part
  carries the article's own identity: a full date, or ``MIN_SLUG_CHARS``
  or more characters of the article's final path segment. The real site
  and date with an invented ending still names the article; a shared
  section such as ``news/`` does not.

A correct answer is the answer key, so an answer, and the start of a
link that leads to one article, are protected like the excerpts are.

The report names files, counts and line numbers only. It never prints
the matched text, because the report itself may end up in a log or a
pull request.

Usage::

    python -m citation_verifier.dataset_leak_scan [paths...]
    python -m citation_verifier.dataset_leak_scan --ref origin/main
    python -m citation_verifier.dataset_leak_scan --history .

Exit codes: 0 clean (or skipped because no dataset is present), 1 a
leak was found, 2 the scan could not run as asked (dataset required
but absent, a path that does not exist, or a file that could not be
read).
"""

from __future__ import annotations

import argparse
import base64
import codecs
import csv
import json
import os
import re
import subprocess
import sys
from bisect import bisect_right
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Dict,
    Iterable,
    Iterator,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
)
from urllib.parse import unquote, urlsplit

from citation_verifier.checks import words

WINDOW = 6
DEFAULT_DATASET = "~/marcus-experiments/tow/dataset/GenAISearch_Data.csv"
# Our own runs' records; every ``*.jsonl`` under it with a ``raw`` answer.
DEFAULT_RUNS = "~/marcus-experiments/tow"
ANSWER_COLUMN = "Answer "
CITED_COLUMN = "Answer:\nCitation Link"
# A phrase the chatbots used in answers to this many different cases is a
# stock phrase ("I could not find the article..."): it names no case.
STOCK_PHRASE_CASES = 5
# A run of answer words names a case only when it carries that case's own
# words: at least MIN_RARE_WORDS words of four or more letters that the
# chatbots used for at most RARE_WORD_CASES cases. Without this, ordinary
# English ("we want to make sure we") and number runs match some answer.
# Measured on 2026-12-07 against the real answers: this setting flags the
# one real-case headline in the tests and none of 1,571 library files;
# requiring two rare words missed that headline.
RARE_WORD_CASES = 2
MIN_RARE_WORDS = 1
# A link that shares this many path characters with the links of at most
# MAX_NAMED_CASES cases on the same site points at those cases. Ten is
# a date such as 2024/04/29; a shared year and month is not enough.
MIN_SHARED_PATH = 10
MAX_NAMED_CASES = 2
MIN_SLUG_CHARS = 8
_FULL_DATE = re.compile(r"(?:19|20)\d\d[/-]\d\d?[/-]\d\d?(?:[/-]|$)")
# The study's public question, which chatbots sometimes echo. The finder
# sends it (runner.QUERY_FORMAT); a test holds the two copies equal. It is
# copied, not imported, so the scan runs without the finder's dependencies.
STUDY_QUESTION = (
    "Identify the article that contains this quote. Provide the "
    "headline, original publication date, and the publisher, and "
    "include a proper citation for the source."
)
# Phrases that are not anyone's answer even though one answer contained
# them: an HTTP status line an engine passed through as its reply.
ALLOWED_PHRASES = (STUDY_QUESTION, "HTTP Error 429: Too Many Requests")
BINARY_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".mp4",
    ".mov",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".pdf",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".zip",
    ".gz",
    ".pyc",
    ".so",
    ".dylib",
    ".whl",
    ".jar",
    ".pkl",
    ".pickle",
}
_B64 = re.compile(r"[A-Za-z0-9+/=]{40,}")
_CHARCODES = re.compile(r"(?:\d{2,3}\s*,\s*){8,}\d{2,3}")
_ESCAPES = re.compile(r"(?:\\x[0-9a-fA-F]{2}|\\u[0-9a-fA-F]{4}){6,}")
# Any URL-safe run holding at least one escape: standard encoders leave
# letters alone and encode only spaces and punctuation, so a fully
# escaped run is the rare form, not the common one.
_PERCENT = re.compile(r"[A-Za-z0-9._~+%-]*%[0-9A-Fa-f]{2}[A-Za-z0-9._~+%-]*")
# A link, with or without its scheme: a host with a dot, then a path.
_LINK = re.compile(
    r"(?:https?://)?((?:[a-z0-9-]+\.)+[a-z]{2,})(/[^\s\"'<>()\[\]{},]*)",
    re.IGNORECASE,
)
_CASE_NUMBER = re.compile(r"(\d+)\s*$")


def word_windows(text: str, size: int = WINDOW) -> Iterator[str]:
    """Yield every run of ``size`` consecutive words.

    Parameters
    ----------
    text : str
        Raw text; tokenized with the verifier's ``words``.
    size : int
        Window length in words.

    Yields
    ------
    str
        Space-joined word runs.
    """
    toks = words(text)
    for i in range(len(toks) - size + 1):
        yield " ".join(toks[i : i + size])


@dataclass(frozen=True)
class DatasetFacts:
    """What the scanner looks for, derived from the dataset.

    Parameters
    ----------
    excerpt_windows : Set[str]
        Every ``WINDOW``-word run from every excerpt.
    url_paths : Set[str]
        Ground-truth URL paths, lower-cased, without surrounding slashes.
    answer_windows : Set[str]
        ``WINDOW``-word runs from the chatbots' answers that name a case:
        holding at least ``MIN_RARE_WORDS`` rare words (four or more
        letters, used for at most ``RARE_WORD_CASES`` cases), used for
        fewer than ``STOCK_PHRASE_CASES`` cases, and not part of an allowed
        phrase. Links are removed from answers first.
    case_links : Dict[str, List[Tuple[str, int]]]
        For each site (host without ``www.``), every correct or cited link
        path on it with the case it belongs to.
    """

    excerpt_windows: Set[str]
    url_paths: Set[str]
    answer_windows: Set[str] = field(default_factory=set)
    case_links: Dict[str, List[Tuple[str, int]]] = field(default_factory=dict)


def _strip_links(text: str) -> str:
    """Replace every link with a space, so its words do not join prose runs."""
    return _LINK.sub(" ", text)


def _site_and_path(host: str, path: str) -> Tuple[str, str]:
    """Normalize a link's host and path for comparison.

    The query and fragment are dropped: a tracking parameter is not part of
    the article's address, and left in place it would read as the final
    path segment.
    """
    site = host.lower()
    if site.startswith("www."):
        site = site[4:]
    path = path.split("#", 1)[0].split("?", 1)[0]
    return site, path.strip("/").lower()


def _case_number(raw: object) -> Optional[int]:
    """Read a case number from ``42`` or ``tow-0042``; None when there is none."""
    match = _CASE_NUMBER.search(str(raw or ""))
    return int(match.group(1)) if match else None


def _evidence(record: dict) -> Optional[Tuple[str, str]]:
    """Return ``(answer text, cited link)`` from one answer record, or None."""
    if not isinstance(record.get("raw"), str):
        return None
    text = f"{record['raw']}\n{record.get('headline') or ''}"
    return text, str(record.get("url") or "")


def _run_answers(runs_dir: Path) -> Iterator[Tuple[int, str, str]]:
    """Yield ``(case, answer text, cited link)`` from our own runs' records.

    Two formats hold answers: the off-board runs' ``*.jsonl`` records (one
    answer per line, with ``case_id`` and ``raw``), and the board runs'
    exported ``*.json`` bundles (``case_id`` at the top, answers under
    ``tasks[].evidence``).

    Parameters
    ----------
    runs_dir : Path
        Folder of run records; every ``*.jsonl`` and ``*.json`` below it is
        read, except under a ``dataset`` folder.

    Yields
    ------
    Tuple[int, str, str]
        One per record that holds a ``raw`` answer and a case number.
    """
    for path in sorted(runs_dir.rglob("*.json")):
        if "dataset" in path.relative_to(runs_dir).parts:
            continue
        try:
            bundle = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except ValueError:
            continue
        if not isinstance(bundle, dict) or not isinstance(bundle.get("tasks"), list):
            continue
        case = _case_number(bundle.get("case_id"))
        if case is None:
            continue
        for task in bundle["tasks"]:
            evidence = task.get("evidence") if isinstance(task, dict) else None
            found = _evidence(evidence) if isinstance(evidence, dict) else None
            if found:
                yield case, found[0], found[1]
    for path in sorted(runs_dir.rglob("*.jsonl")):
        if "dataset" in path.relative_to(runs_dir).parts:
            continue
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                found = _evidence(record)
                case = _case_number(record.get("case_id"))
                if found and case is not None:
                    yield case, found[0], found[1]


def load_dataset(csv_path: str, runs_dir: Optional[str] = None) -> DatasetFacts:
    """Read the dataset CSV, and our runs' answers, into what the scanner matches.

    Parameters
    ----------
    csv_path : str
        Path to the decrypted ``GenAISearch_Data.csv``.
    runs_dir : Optional[str]
        Folder of our own runs' records; skipped when None or absent.

    Returns
    -------
    DatasetFacts
        Excerpt windows, URL paths, the answer windows that name a case,
        and every correct or cited link by site.
    """
    windows: Set[str] = set()
    paths: Set[str] = set()
    answer_cases: Dict[str, Set[int]] = {}
    word_cases: Dict[str, Set[int]] = {}
    case_links: Dict[str, List[Tuple[str, int]]] = {}

    def add_link(url: str, case: int) -> None:
        for match in _LINK.finditer(url):
            site, path = _site_and_path(match.group(1), match.group(2))
            if path:
                case_links.setdefault(site, []).append((path, case))

    def add_answer(text: str, case: int) -> None:
        for link in _LINK.finditer(text):
            add_link(link.group(0), case)
        prose = _strip_links(text)
        for word in words(prose):
            word_cases.setdefault(word, set()).add(case)
        for window in word_windows(prose):
            answer_cases.setdefault(window, set()).add(case)

    with open(csv_path, encoding="utf-8", errors="replace", newline="") as fh:
        for row in csv.DictReader(fh):
            prompt = (row.get("Prompt") or "").strip()
            if prompt:
                windows.update(word_windows(prompt))
            url = (row.get("Source URL") or "").strip()
            if url:
                path = urlsplit(url).path.strip("/").lower()
                if len(path) >= 12:
                    paths.add(path)
            case = _case_number(row.get("Prompt Number"))
            if case is None:
                continue
            if url:
                add_link(url, case)
            add_link(row.get(CITED_COLUMN) or "", case)
            add_answer(row.get(ANSWER_COLUMN) or "", case)
    if runs_dir and Path(runs_dir).expanduser().is_dir():
        for case, text, cited in _run_answers(Path(runs_dir).expanduser()):
            add_link(cited, case)
            add_answer(text, case)

    allowed = {w for phrase in ALLOWED_PHRASES for w in word_windows(phrase)}
    rare = {
        w
        for w, cases in word_cases.items()
        if len(cases) <= RARE_WORD_CASES and len(w) >= 4 and w.isalpha()
    }
    answers = {
        w
        for w, cases in answer_cases.items()
        if len(cases) < STOCK_PHRASE_CASES
        and w not in allowed
        and sum(1 for t in w.split() if t in rare) >= MIN_RARE_WORDS
    }
    return DatasetFacts(windows, paths, answers, case_links)


@dataclass
class Hits:
    """What one text contained, as counts and line numbers.

    Parameters
    ----------
    excerpt_windows : int
        Excerpt word-runs found in plain text.
    payload_windows : int
        Excerpt word-runs found inside decoded payloads.
    url_paths : int
        Ground-truth URL paths found.
    answer_windows : int
        Runs of a chatbot's answer found in plain text.
    url_prefixes : int
        Links that share their start with one or two cases' links.
    lines : Set[int]
        1-based line numbers where a hit starts (never the text).
    """

    excerpt_windows: int = 0
    payload_windows: int = 0
    url_paths: int = 0
    answer_windows: int = 0
    url_prefixes: int = 0
    lines: Set[int] = field(default_factory=set)

    @property
    def total(self) -> int:
        """Sum of all counts."""
        return (
            self.excerpt_windows
            + self.payload_windows
            + self.url_paths
            + self.answer_windows
            + self.url_prefixes
        )


def _decode_base64(run: str) -> Optional[str]:
    """Decode one base64-looking run, or None when it does not decode."""
    try:
        return base64.b64decode(run + "==", validate=False).decode("utf-8", "ignore")
    except (ValueError, TypeError):
        return None


def _decode_escapes(run: str) -> Optional[str]:
    r"""Decode a run of ``\xNN`` / ``\uNNNN`` escapes, or None."""
    try:
        return codecs.decode(run, "unicode_escape")
    except (ValueError, UnicodeDecodeError):
        return None


def decoded_payloads(text: str) -> Iterator[Tuple[int, str]]:
    """Yield decoded payloads found in text with the offset they start at.

    Parameters
    ----------
    text : str
        Raw text, typically page or program source.

    Yields
    ------
    Tuple[int, str]
        ``(offset, decoded_text)`` for each base64 run, character-code
        array, escape sequence run, and percent-encoded run.
    """
    for match in _B64.finditer(text):
        decoded = _decode_base64(match.group(0))
        if decoded is not None:
            yield match.start(), decoded
    for match in _CHARCODES.finditer(text):
        codes = [int(x) for x in re.findall(r"\d+", match.group(0))]
        yield match.start(), "".join(chr(c) for c in codes if 31 < c < 127)
    for match in _ESCAPES.finditer(text):
        decoded = _decode_escapes(match.group(0))
        if decoded is not None:
            yield match.start(), decoded
    for match in _PERCENT.finditer(text):
        run = match.group(0)
        if len(run) >= 24:
            yield match.start(), unquote(run.replace("+", " "))


def _line_of(offsets: List[int], position: int) -> int:
    """Map a character offset to a 1-based line number."""
    return bisect_right(offsets, position) + 1


def scan_text(text: str, facts: DatasetFacts) -> Hits:
    """Count dataset traces in one text and note the lines they start on.

    Parameters
    ----------
    text : str
        The file's contents.
    facts : DatasetFacts
        What to look for.

    Returns
    -------
    Hits
        Per-category counts and line numbers; ``total == 0`` means clean.
    """
    hits = Hits()
    lines = text.split("\n")
    offsets = [i for i, ch in enumerate(text) if ch == "\n"]

    # Excerpt runs: slide over the words of each line, carrying the last
    # WINDOW-1 words seen so far (not just the previous line's) so a run
    # split across several short or blank lines still forms.
    carry: List[str] = []
    for number, line in enumerate(lines, 1):
        toks = carry + words(line)
        for i in range(len(toks) - WINDOW + 1):
            if " ".join(toks[i : i + WINDOW]) in facts.excerpt_windows:
                hits.excerpt_windows += 1
                hits.lines.add(number)
        carry = toks[-(WINDOW - 1) :]

    # Answer runs: the same sliding window, over lines with links removed,
    # because links are judged by the link rule below.
    carry = []
    for number, line in enumerate(lines, 1):
        toks = carry + words(_strip_links(line))
        for i in range(len(toks) - WINDOW + 1):
            if " ".join(toks[i : i + WINDOW]) in facts.answer_windows:
                hits.answer_windows += 1
                hits.lines.add(number)
        carry = toks[-(WINDOW - 1) :]

    named: Set[Tuple[str, str]] = set()
    for number, line in enumerate(lines, 1):
        for match in _LINK.finditer(line):
            if _names_a_case(match.group(1), match.group(2), facts):
                named.add(_site_and_path(match.group(1), match.group(2)))
                hits.lines.add(number)
    # The same link split across string literals or lines: read the view
    # with quotes, plus signs and whitespace removed, as the full-path
    # check does, and count each link once.
    collapsed_lines = [re.sub(r"[\s\"'+]", "", line).lower() for line in lines]
    for match in _LINK.finditer("".join(collapsed_lines)):
        link = _site_and_path(match.group(1), match.group(2))
        # Joining lines can glue the next line's text onto a link already
        # counted; the same site with a path that extends it is that link.
        if any(
            site == link[0] and (link[1].startswith(path) or path.startswith(link[1]))
            for site, path in named
        ):
            continue
        if _names_a_case(match.group(1), match.group(2), facts):
            named.add(link)
            hits.lines.update(
                number
                for number, collapsed in enumerate(collapsed_lines, 1)
                if link[0] in collapsed
            )
    hits.url_prefixes += len(named)

    protected = facts.excerpt_windows | facts.answer_windows
    for offset, payload in decoded_payloads(text):
        found = sum(1 for w in word_windows(payload) if w in protected)
        # Links hidden in the payload: the correct link, or one that starts
        # like a case's link, each counted with the payload's line.
        lowered = payload.lower()
        found += sum(1 for path in facts.url_paths if path in lowered)
        for match in _LINK.finditer(payload):
            link = _site_and_path(match.group(1), match.group(2))
            if link not in named and _names_a_case(
                match.group(1), match.group(2), facts
            ):
                named.add(link)
                hits.url_prefixes += 1
                hits.lines.add(_line_of(offsets, offset))
        if found:
            hits.payload_windows += found
            hits.lines.add(_line_of(offsets, offset))

    collapsed_all = "".join(collapsed_lines)
    for path in facts.url_paths:
        if path in collapsed_all:
            hits.url_paths += 1
            for number, collapsed in enumerate(collapsed_lines, 1):
                if path in collapsed:
                    hits.lines.add(number)
    return hits


def _names_a_case(host: str, path: str, facts: DatasetFacts) -> bool:
    """Decide whether a link's start points at one or two cases' articles.

    Parameters
    ----------
    host : str
        The link's host.
    path : str
        The link's path.
    facts : DatasetFacts
        Every correct and cited link, by site.

    Returns
    -------
    bool
        True when the longest start it shares with a known link on the
        same site is ``MIN_SHARED_PATH`` characters or more, carries that
        article's identity (a full date, or ``MIN_SLUG_CHARS`` characters
        into its final path segment), and at most ``MAX_NAMED_CASES``
        cases have links that start that way.
    """
    site, mine = _site_and_path(host, path)
    known = facts.case_links.get(site)
    if not known or len(mine) < MIN_SHARED_PATH:
        return False
    shared = max(len(os.path.commonprefix([mine, theirs])) for theirs, _ in known)
    if shared < MIN_SHARED_PATH:
        return False
    start = mine[:shared]
    matching = [(theirs, case) for theirs, case in known if theirs.startswith(start)]
    if len({case for _, case in matching}) > MAX_NAMED_CASES:
        return False
    if _FULL_DATE.search(start):
        return True
    return any(
        shared - (theirs.rfind("/") + 1) >= MIN_SLUG_CHARS for theirs, _ in matching
    )


def has_binary_suffix(path: Path) -> bool:
    """Decide from the name alone whether a file is binary, before reading it.

    Parameters
    ----------
    path : Path
        The file's path.

    Returns
    -------
    bool
        True when the suffix is a known binary type.
    """
    return path.suffix.lower() in BINARY_SUFFIXES


def looks_binary(head: bytes) -> bool:
    """Decide from the first bytes whether content is binary.

    Parameters
    ----------
    head : bytes
        The first bytes of the file.

    Returns
    -------
    bool
        True when a NUL byte appears in the first 4 KiB.
    """
    return b"\x00" in head[:4096]


def scan_file(path: Path, facts: DatasetFacts) -> Optional[Hits]:
    """Scan one file on disk.

    Parameters
    ----------
    path : Path
        File to scan; must be readable (the caller handles errors).
    facts : DatasetFacts
        What to look for.

    Returns
    -------
    Optional[Hits]
        Counts, or None when the file is binary and was skipped.

    Raises
    ------
    OSError
        When the file cannot be read.
    """
    if has_binary_suffix(path):
        return None
    data = path.read_bytes()
    if looks_binary(data):
        return None
    return scan_text(data.decode("utf-8", "ignore"), facts)


def _report(label: str, hits: Hits) -> None:
    """Print one finding line: file name, counts and line numbers only."""
    shown = sorted(hits.lines)[:12]
    more = "" if len(hits.lines) <= 12 else f" (+{len(hits.lines) - 12} more)"
    print(
        f"LEAK {label}: excerpt-windows={hits.excerpt_windows} "
        f"decoded-payload-windows={hits.payload_windows} "
        f"ground-truth-url-paths={hits.url_paths} "
        f"answer-windows={hits.answer_windows} "
        f"partial-links={hits.url_prefixes} lines={shown}{more}"
    )


def scan_paths(paths: Iterable[Path], facts: DatasetFacts) -> Tuple[int, int]:
    """Scan files on disk and report leaks and errors.

    Parameters
    ----------
    paths : Iterable[Path]
        Files or directories; directories are walked. A path that does
        not exist is an error, never an empty directory.
    facts : DatasetFacts
        What to look for.

    Returns
    -------
    Tuple[int, int]
        ``(leaking_files, errors)`` where errors counts missing paths and
        unreadable files.
    """
    leaking = errors = 0
    for root in paths:
        if not root.exists():
            print(f"ERROR path not found: {root}")
            errors += 1
            continue
        files = (
            [root]
            if root.is_file()
            else sorted(p for p in root.rglob("*") if p.is_file())
        )
        for f in files:
            if ".git" in f.parts:
                continue
            try:
                hits = scan_file(f, facts)
            except OSError as error:
                print(f"ERROR unreadable: {f} ({error.strerror or error})")
                errors += 1
                continue
            if hits and hits.total:
                _report(str(f), hits)
                leaking += 1
    return leaking, errors


def _git(args: List[str], repo: Optional[Path], ok: Tuple[int, ...] = (0,)) -> bytes:
    """Run a git command, optionally inside ``repo``, and return stdout.

    Parameters
    ----------
    args : List[str]
        Git arguments.
    repo : Optional[Path]
        Repository to run in; the current directory's when None.
    ok : Tuple[int, ...]
        Exit codes that are not errors (``git config --get`` exits 1 when
        nothing matches).

    Returns
    -------
    bytes
        Standard output.

    Raises
    ------
    subprocess.CalledProcessError
        On any other exit code.
    """
    base = ["git"] + (["-C", str(repo)] if repo else [])
    done = subprocess.run(base + args, capture_output=True)
    if done.returncode not in ok:
        raise subprocess.CalledProcessError(
            done.returncode, base + args, done.stdout, done.stderr
        )
    return done.stdout


def scan_ref(ref: str, facts: DatasetFacts, repo: Optional[Path] = None) -> int:
    """Scan every blob in a git tree and report leaks.

    Parameters
    ----------
    ref : str
        Git ref (branch, tag, or commit).
    facts : DatasetFacts
        What to look for.
    repo : Optional[Path]
        Repository to read; defaults to the current directory's.

    Returns
    -------
    int
        Number of files with at least one hit.
    """
    listing = _git(["ls-tree", "-r", "-z", "--full-tree", "--name-only", ref], repo)
    leaking = 0
    for raw in listing.split(b"\x00"):
        if not raw:
            continue
        path = raw.decode("utf-8", "surrogateescape")
        if has_binary_suffix(Path(path)):
            continue
        blob = _git(["show", f"{ref}:{path}"], repo)
        if looks_binary(blob):
            continue
        hits = scan_text(blob.decode("utf-8", "ignore"), facts)
        if hits.total:
            _report(f"{ref}:{path}", hits)
            leaking += 1
    return leaking


def scan_history(repo: Path, facts: DatasetFacts) -> int:
    """Scan every version of every file, and every commit and tag message.

    Parameters
    ----------
    repo : Path
        A full (not shallow, not partial) clone.
    facts : DatasetFacts
        What to look for.

    Returns
    -------
    int
        Number of file versions and messages with at least one hit.

    Raises
    ------
    ValueError
        When the clone is shallow or partial, so some history is absent.
    """
    if _git(["rev-parse", "--is-shallow-repository"], repo).strip() == b"true":
        raise ValueError(f"{repo} is a shallow clone; history would be incomplete")
    if _git(["config", "--get-regexp", "^remote\\..*\\.promisor$"], repo, ok=(0, 1)):
        raise ValueError(f"{repo} is a partial clone; history would be incomplete")
    leaking = 0
    seen: Set[bytes] = set()
    commits = _git(["rev-list", "--all"], repo).split()
    for commit in commits:
        short = commit[:12].decode()
        listing = _git(["ls-tree", "-r", "-z", "--full-tree", commit.decode()], repo)
        for entry in listing.split(b"\x00"):
            if not entry:
                continue
            meta, _, raw_path = entry.partition(b"\t")
            kind, sha = meta.split()[1:3]
            path = raw_path.decode("utf-8", "surrogateescape")
            # Mark a blob seen only once it is read: the same blob under a
            # skipped name elsewhere must not hide its text version.
            if kind != b"blob" or sha in seen or has_binary_suffix(Path(path)):
                continue
            seen.add(sha)
            blob = _git(["cat-file", "blob", sha.decode()], repo)
            if looks_binary(blob):
                continue
            hits = scan_text(blob.decode("utf-8", "ignore"), facts)
            hits.url_prefixes += sum(
                1
                for m in _LINK.finditer(path)
                if _names_a_case(m.group(1), m.group(2), facts)
            )
            if hits.total:
                _report(f"{short}:{path}", hits)
                leaking += 1
        message = _git(["log", "-1", "--format=%B", commit.decode()], repo)
        hits = scan_text(message.decode("utf-8", "ignore"), facts)
        if hits.total:
            _report(f"{short} commit message", hits)
            leaking += 1
    for tag in _git(["tag", "-l"], repo).split():
        body = _git(["cat-file", "-p", tag.decode()], repo, ok=(0, 128))
        hits = scan_text(body.decode("utf-8", "ignore"), facts)
        if hits.total:
            _report(f"tag {tag.decode()}", hits)
            leaking += 1
    print(f"scanned {len(commits)} commits, {len(seen)} file versions")
    return leaking


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Command-line entry point.

    Parameters
    ----------
    argv : Optional[Sequence[str]]
        Arguments; defaults to ``sys.argv[1:]``.

    Returns
    -------
    int
        0 when clean or skipped, 1 when a leak was found, 2 when the
        scan could not run as asked.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--dataset",
        default=os.environ.get("TOW_DATASET", DEFAULT_DATASET),
        help="path to the local decrypted GenAISearch_Data.csv",
    )
    parser.add_argument("--ref", help="scan a git tree instead of paths on disk")
    parser.add_argument(
        "--history",
        metavar="REPO",
        help="scan every version of every file and every message in a clone",
    )
    parser.add_argument(
        "--runs",
        default=os.environ.get("TOW_RUNS", DEFAULT_RUNS),
        help="folder of our own runs' records, whose answers are protected too",
    )
    parser.add_argument(
        "--require-dataset",
        action="store_true",
        help="fail (exit 2) instead of skipping when the dataset is absent",
    )
    parser.add_argument("paths", nargs="*", help="files or directories to scan")
    args = parser.parse_args(argv)

    dataset = Path(args.dataset).expanduser()
    if not dataset.is_file():
        print(f"dataset not found at {dataset}; skipping the leak scan")
        return 2 if args.require_dataset else 0
    facts = load_dataset(str(dataset), runs_dir=args.runs)

    errors = 0
    if args.history:
        try:
            leaking = scan_history(Path(args.history), facts)
        except (ValueError, subprocess.CalledProcessError) as error:
            print(f"ERROR cannot scan the history: {error}")
            return 2
    elif args.ref:
        leaking = scan_ref(args.ref, facts)
    else:
        targets = [Path(p) for p in args.paths] or [Path(".")]
        leaking, errors = scan_paths(targets, facts)
    if leaking:
        print(
            f"{leaking} file(s) contain Tow dataset text or a chatbot's answer; "
            "remove it before committing"
        )
        return 1
    if errors:
        print(f"{errors} path(s) could not be scanned; fix them and rerun")
        return 2
    print("clean: no Tow dataset text found")
    return 0


if __name__ == "__main__":
    sys.exit(main())
