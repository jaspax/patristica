"""
Page images for the OGPG pages that need new OCR (#719, #710, step 2 of #705).

The OGPG text is OCR of Google scans of Migne's PG.  The Internet Archive
mirrors many of those scans and holds other copies (Toronto's own scans and
others), each with its own Tesseract OCR per page.  Instead of tracing each
OGL scan to its Google id, every Internet Archive copy is mapped onto Migne's
columns the way the ingestor maps its own scans: the column numbers in the
running heads of the copy's OCR, through ``_ogpg_columns.map_columns``.  The
copy's volume is then identified, and the map checked, by matching its text
against our OGPG text at the same columns.  So any copy of a volume serves,
not only the one OGL's OCR came from, and a leaf our scan lacks (an
``unmapped`` page) can come from another copy::

    uv run python -m scripts.ogpg_images discover      # candidates, from IA search
    uv run python -m scripts.ogpg_images identify      # -> scripts/ingest/data/ogpg_images.csv
    uv run python -m scripts.ogpg_images locate --pages PAGES.jsonl   # -> a leaf per page
    uv run python -m scripts.ogpg_images fetch [--volume vol-075] [--limit N]

``PAGES.jsonl`` is ``scripts.ogpg_coverage --scans --pages``: every missing
page, with ``needs_ocr``.  ``locate`` picks one leaf for each page that needs
OCR (``data/cache/ogpg_images/pages.jsonl``), ``fetch`` downloads them into
``data/raw/_images/ogpg/{volume}/`` (gitignored, like the clones), one JPEG
2000 file per page named by its first column, with ``manifest.jsonl``
recording each page's source URL.  Every step is idempotent: the copies' OCR
and the search result are cached in ``data/cache/ogpg_images/``, and fetched
images are kept.  Requests to the Internet Archive are throttled.

The table is tracked: one row per copy that matched a volume, with how well
its map agrees with our text overall (``agree``: the share of matched
passages whose columns are where the copy's map puts them; ``ok`` when that
is high, with no shift).  ``locate`` uses only copies surely of their
volume (``usable``: no shift, agreement at least ``COPY_AGREE``) and judges
each of their leaves on its own (``Leaf.trusted``): its running head prints
its column, or, a hole having no text of ours, our text confirms the copy's
map at both edges of it; a head printing another column near its own rules a
leaf out.  Rows with a ``shift`` are copies of other volumes matched on stray
passages, or places where our column map is off (#756): for a person to
check.  The leaves chosen are right on about 9 in 10 checked by eye; the OCR
pipeline reads each page's printed columns and rejects a mismatch (#721).  Reads ``data/raw/ogpg``
(the work files), so it runs where the data is.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import logging
import re
import time
import unicodedata
import zlib
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

import httpx

from patristica.console import setup_logging

log = logging.getLogger(__name__)

RAW_DIR = Path("data/raw/ogpg")
CACHE_DIR = Path("data/cache/ogpg_images")
IMAGES_DIR = Path("data/raw/_images/ogpg")
TABLE = Path(__file__).resolve().parent / "ingest" / "data" / "ogpg_images.csv"

IA = "https://archive.org"
SEARCH_QUERY = 'title:(patrologiae cursus) AND mediatype:texts'
# Seconds between requests to the Internet Archive.
THROTTLE = 0.5
USER_AGENT = "patristica-ogpg-images/1.0 (research; throttled)"

# Identification: word 3-grams of folded Greek, sampled by hash (1 in SAMPLE)
# to keep the index of the whole OGPG small.
SAMPLE = 4
MIN_WORD = 3
# A copy is ``ok`` when at least this share of its matched passages sit at
# the columns its map gives (± NEAR pages), on at least MIN_HITS passages.
OK_AGREE = 0.85
MIN_HITS = 40
NEAR = 1
# A page "has Greek" in a copy's OCR when it has this many Greek letters.
GREEK_LETTERS = 300
# Trust is judged per leaf, not per copy (a copy whose heads mislead its map in
# one stretch is still right elsewhere), from the matched passages nearest to
# it on each side, within REACH leaves (``_side``).  A hole has no text of
# ours, so its leaves are judged by the passages at its edges.
SIDE_HITS = 5
REACH = 600
ZERO_SHARE = 0.25
# A head number within this many columns of a leaf's own, but not one of
# them, contradicts the copy's map at that leaf.
CONTRADICTION = 12
# ``locate`` uses only copies identified beyond doubt: no shift, at least this
# share of matched passages at their mapped columns, on MIN_HITS of them.  A
# copy of another volume (matched on a few stray passages) agrees on ~0 and
# has a large shift; a running head vouches for a leaf only within its copy.
COPY_AGREE = 0.25

_COL_REF = re.compile(r"\.c(\d+)\.\d+$")

# Reading a leaf's running head from its image (#845), where the copy's own OCR
# missed it: only the top HEAD_PCT % of the leaf, through IIIF, at HEAD_WIDTH px;
# Tesseract reads the top HEAD_FRACTIONS of that strip (9, 12 and 15 % of the
# page) and the numbers of at least MIN_HEAD on each first line with a digit.
HEAD_PCT = 15
HEAD_WIDTH = 2400
HEAD_FRACTIONS = (0.6, 0.8, 1.0)
MIN_HEAD = 7
# The walk for an unplaced page: a reading this many columns off moves to the
# leaf it implies; at most WALK_FIRST strips in the best copy, WALK_OTHER in
# each next one; a leaf whose head is unread is accepted when one up to
# NEIGHBOUR leaves away reads exactly the columns the map gives it.
WALK_NEAR = 40
WALK_FIRST = 5
WALK_OTHER = 3
NEIGHBOUR = 3
_HEAD_NUM = re.compile(r"\d{1,4}")


def page_of(col: int) -> int:
    return col if col % 2 else col - 1


# ---------------------------------------------------------------------------
# Internet Archive
# ---------------------------------------------------------------------------


class Archive:
    """Throttled, retrying GETs from the Internet Archive."""

    def __init__(self, throttle: float = THROTTLE) -> None:
        self.client = httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=120,
                                   follow_redirects=True)
        self.throttle, self._last = throttle, 0.0

    def get(self, url: str, attempts: int = 5, retry: tuple[int, ...] = (),
            **params) -> httpx.Response:
        """GET with retries; raises ``httpx.HTTPError`` (a transport error or the
        last 5xx/429 status) once ``attempts`` have failed.  Statuses in
        ``retry`` are retried too, and returned after the last attempt."""
        for attempt in range(attempts):
            wait = self._last + self.throttle - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            last = attempt == attempts - 1
            try:
                r = self.client.get(url, params=params or None)
            except httpx.TransportError as e:
                if last:
                    raise
                log.debug("%s: %s, retrying", url, e)
            else:
                if r.status_code < 500 and r.status_code != 429 and (
                        r.status_code not in retry or last):
                    return r
                if last:
                    r.raise_for_status()
                log.debug("%s: HTTP %d, retrying", url, r.status_code)
            time.sleep(2 ** attempt * 2)
        raise AssertionError("unreachable")


def _greek_item(doc: dict) -> bool:
    """Whether a search hit may be a volume of the Greek series."""
    def as_list(v) -> list:
        return v if isinstance(v, list) else ([v] if v else [])
    title = str(doc.get("title", "")).lower()
    if "latina" in title:
        return False
    langs = {str(x).lower() for x in as_list(doc.get("language"))}
    return ("el" in as_list(doc.get("ocr_detected_lang")) or bool(langs & {"gre", "grc", "greek"})
            or "graec" in title or "græc" in title)


def discover(ia: Archive, cache_dir: Path = CACHE_DIR) -> list[dict]:
    """Internet Archive items that may be PG volumes -> ``candidates.json``."""
    fields = ["identifier", "title", "volume", "imagecount", "language", "ocr_detected_lang",
              "source", "contributor", "date", "ppi"]
    r = ia.get(f"{IA}/advancedsearch.php", q=SEARCH_QUERY, **{"fl[]": fields},
               rows=10000, output="json")
    r.raise_for_status()
    docs = [d for d in r.json()["response"]["docs"] if _greek_item(d)]
    docs.sort(key=lambda d: d["identifier"])
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "candidates.json").write_text(json.dumps(docs, indent=0), encoding="utf-8")
    log.info("%d candidate items", len(docs))
    return docs


def item_pages(ia: Archive, item: str, cache_dir: Path = CACHE_DIR) -> list[str] | None:
    """The OCR text of every page (leaf) of an item, in leaf order; None if it has none.

    From the item's ``_hocr_searchtext.txt.gz`` and ``_hocr_pageindex.json.gz``
    (Tesseract), cached in ``cache_dir/ia/``.
    """
    d = cache_dir / "ia"
    d.mkdir(parents=True, exist_ok=True)
    out = d / f"{item}.json.gz"
    if out.exists():
        data = json.loads(gzip.decompress(out.read_bytes()))
        return data["pages"]
    files = {}
    for suffix in ("hocr_searchtext.txt.gz", "hocr_pageindex.json.gz"):
        r = ia.get(f"{IA}/download/{item}/{item}_{suffix}")
        if r.status_code in (401, 403, 404):    # no OCR, or a lending-library item
            out.write_bytes(gzip.compress(json.dumps({"pages": None}).encode()))
            return None
        r.raise_for_status()
        files[suffix] = gzip.decompress(r.content)
    text = files["hocr_searchtext.txt.gz"].decode("utf-8", errors="replace")
    index = json.loads(files["hocr_pageindex.json.gz"])
    pages = [text[a:b] for a, b, *_ in index]
    out.write_bytes(gzip.compress(json.dumps({"pages": pages}, ensure_ascii=False).encode()))
    return pages


# ---------------------------------------------------------------------------
# Matching text
# ---------------------------------------------------------------------------


def fold_words(text: str) -> list[str]:
    """Greek words, folded (no marks, lower case, final sigma), of MIN_WORD+ letters."""
    s = unicodedata.normalize("NFD", text.lower()).replace("ς", "σ")
    s = "".join(c if ("α" <= c <= "ω") else " " for c in s
                if not unicodedata.combining(c))
    return [w for w in s.split() if len(w) >= MIN_WORD]


def shingles(text: str) -> set[int]:
    """Sampled word 3-grams of a text, as stable hashes."""
    w = fold_words(text)
    out = set()
    for i in range(len(w) - 2):
        h = zlib.crc32(" ".join(w[i:i + 3]).encode())
        if h % SAMPLE == 0:
            out.add(h)
    return out


def greek_letters(text: str) -> int:
    return sum(1 for c in text if "Ͱ" <= c <= "Ͽ" or "ἀ" <= c <= "῿")


class OurText:
    """Where each sampled 3-gram of the OGPG work files is: (volume, page)."""

    def __init__(self, raw_dir: Path = RAW_DIR) -> None:
        self.volumes: list[str] = []
        self.where: dict[int, int] = {}    # shingle -> volume index * 10000 + page; -1 if ambiguous
        vdirs = sorted(p for p in raw_dir.iterdir() if p.is_dir() and p.name.startswith("vol-"))
        for vdir in vdirs:
            v = len(self.volumes)
            self.volumes.append(vdir.name)
            for f in sorted(vdir.glob("*.json")):
                for unit in json.loads(f.read_text(encoding="utf-8")).get("paragraphs") or []:
                    m = _COL_REF.search(unit["ref"])
                    if not m:
                        continue
                    key = v * 10000 + page_of(int(m.group(1)))
                    for h in shingles(unit["text"]):
                        old = self.where.get(h)
                        self.where[h] = key if old is None or old == key else -1
        log.info("indexed %d volumes, %d sampled 3-grams", len(self.volumes), len(self.where))

    def hits(self, text: str) -> list[tuple[str, int]]:
        out = []
        for h in shingles(text):
            k = self.where.get(h, -1)
            if k >= 0:
                out.append((self.volumes[k // 10000], k % 10000))
        return out


# ---------------------------------------------------------------------------
# A copy's column map, and its volume
# ---------------------------------------------------------------------------


@dataclass
class Copy:
    item: str
    volume: str
    leaves: int
    mapped: int             # leaves with a column
    first_col: int | None
    last_col: int | None
    hits: int               # matched passages in its volume
    agree: float            # share of them at the mapped columns (± NEAR pages)
    shift: int              # the most common (our page - mapped page), in columns
    other_hits: int         # matched passages in other volumes
    source: str = ""
    contributor: str = ""
    # Leaf -> (our page - the page the copy's map gives it) of each matched passage.
    diffs: dict[int, list[int]] | None = None

    @property
    def ok(self) -> bool:
        return self.hits >= MIN_HITS and self.agree >= OK_AGREE and self.shift == 0

    def row(self) -> dict:
        return {"volume": self.volume, "ia_id": self.item, "leaves": self.leaves,
                "mapped": self.mapped, "first_col": self.first_col or "",
                "last_col": self.last_col or "", "hits": self.hits,
                "agree": f"{self.agree:.3f}", "shift": self.shift,
                "other_hits": self.other_hits, "ok": "y" if self.ok else "n",
                "google_id": _google_id(self.source), "contributor": self.contributor}


TABLE_FIELDS = ["volume", "ia_id", "leaves", "mapped", "first_col", "last_col", "hits",
                "agree", "shift", "other_hits", "ok", "google_id", "contributor"]


def _google_id(source: str | list) -> str:
    src = " ".join(source) if isinstance(source, list) else str(source or "")
    m = re.search(r"books\?id=([A-Za-z0-9_-]{12})", src)
    return m.group(1) if m else ""


def column_map(pages: list[str]) -> dict[int, tuple[int, int]]:
    """Leaf index -> its two Migne columns, from the running heads of its OCR."""
    from scripts.ingest import _ogpg_columns as cols

    heads = [(f"{i:04d}", sorted(cols.head_numbers(t))) for i, t in enumerate(pages)]
    cmap = cols.map_columns(heads)
    return {int(s): span for s, span in cmap.columns.items() if span is not None}


def identify_copy(item: str, pages: list[str], ours: OurText, meta: dict) -> Copy | None:
    """The volume a copy is of, and how well its column map agrees with our text."""
    cmap = column_map(pages)
    by_vol: dict[str, list[tuple[int, int]]] = defaultdict(list)   # (leaf, our page)
    for leaf, text in enumerate(pages):
        for vol, page in ours.hits(text):
            by_vol[vol].append((leaf, page))
    if not by_vol:
        return None
    vol = max(by_vol, key=lambda v: (len(by_vol[v]), v))
    hits = by_vol[vol]
    diffs = Counter()
    per_leaf: dict[int, list[int]] = defaultdict(list)
    agree = 0
    for leaf, page in hits:
        span = cmap.get(leaf)
        if span is None:
            continue
        d = page - page_of(span[0])
        diffs[d] += 1
        per_leaf[leaf].append(d)
        # One column per page (PG 47-64): a page and its facing page share columns.
        if abs(d) <= 2 * NEAR:
            agree += 1
    with_col = sum(diffs.values())
    shift = diffs.most_common(1)[0][0] if diffs else 0
    spans = list(cmap.values())
    return Copy(item, vol, len(pages), len(cmap),
                min((s[0] for s in spans), default=None), max((s[1] for s in spans), default=None),
                with_col, agree / with_col if with_col else 0.0, shift,
                sum(len(h) for v, h in by_vol.items() if v != vol),
                meta.get("source", ""), str(meta.get("contributor", "")), dict(per_leaf))


def _side(diffs: dict[int, list[int]], leaf: int, step: int) -> bool:
    """Whether our text confirms the copy's map on the nearest leaves one way.

    Each leaf with matched passages votes once (``_vote``).  Walking away
    from ``leaf``, the map is confirmed once SIDE_HITS leaves vote for its
    columns, before SIDE_HITS vote for any one other offset (a map that is
    wrong there).  Leaves at scattered offsets match phrases our text has
    elsewhere too, and are ignored.
    """
    agree = 0
    wrong: Counter[int] = Counter()
    k = leaf
    while abs(k - leaf) <= REACH:
        if k in diffs and diffs[k]:
            d = _vote(diffs[k])
            if d == 0:
                agree += 1
                if agree >= SIDE_HITS:
                    return True
            else:
                wrong[d] += 1
                if wrong[d] >= SIDE_HITS:
                    return False
        k += step
    return False


def _vote(diffs: list[int]) -> int:
    """A leaf's offset from its matched passages: 0 (the map is right) when at
    least ZERO_SHARE of them sit exactly at its columns, else the most common
    other offset.

    Our text is referenced by the page a paragraph starts on, so a paragraph
    running onto the next leaf matches there two columns early even where the
    map is right; but a leaf the map puts one page off has no passage at 0 at
    all, so a page off is never taken for a match.
    """
    zero = sum(d == 0 for d in diffs)
    if zero and zero >= ZERO_SHARE * len(diffs):
        return 0
    return Counter(d for d in diffs if d != 0).most_common(1)[0][0]


def trust(diffs: dict[int, list[int]], leaf: int, supported: bool) -> tuple[bool, bool]:
    """Whether the copy's map is confirmed by our text (before, after) a leaf
    (``Leaf.trusted`` decides from these and the leaf's own head)."""
    return _side(diffs, leaf, -1), _side(diffs, leaf, 1)


def save_diffs(c: Copy, cache_dir: Path = CACHE_DIR) -> None:
    d = cache_dir / "maps"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{c.item}.json").write_text(json.dumps({"volume": c.volume, "diffs": c.diffs}))


def load_diffs(item: str, cache_dir: Path = CACHE_DIR) -> dict[int, list[int]]:
    f = cache_dir / "maps" / f"{item}.json"
    if not f.exists():
        return {}
    return {int(k): v for k, v in json.loads(f.read_text())["diffs"].items()}


def identify(ia: Archive, raw_dir: Path = RAW_DIR, cache_dir: Path = CACHE_DIR,
             table: Path = TABLE) -> list[Copy]:
    """Identify every candidate's volume -> ``table`` (one row per matched copy)."""
    cands = json.loads((cache_dir / "candidates.json").read_text(encoding="utf-8"))
    ours = OurText(raw_dir)
    copies: list[Copy] = []
    for n, meta in enumerate(cands, 1):
        item = meta["identifier"]
        try:
            pages = item_pages(ia, item, cache_dir)
        except httpx.HTTPError as e:
            log.error("%s: OCR not fetched (%s); left out", item, e)
            continue
        if not pages:
            log.debug("%s: no page OCR", item)
            continue
        c = identify_copy(item, pages, ours, meta)
        if c is None or c.hits < 5:
            log.debug("%s: no PG volume matched", item)
            continue
        copies.append(c)
        save_diffs(c, cache_dir)
        log.info("[%d/%d] %s -> %s hits %d agree %.2f shift %d", n, len(cands), item,
                  c.volume, c.hits, c.agree, c.shift)
    copies.sort(key=lambda c: (c.volume, not c.ok, -c.hits, c.item))
    write_table(copies, table)
    log.info("%d copies matched %d volumes (%d ok) -> %s", len(copies),
             len({c.volume for c in copies}), sum(c.ok for c in copies), table)
    return copies


def write_table(copies: list[Copy], table: Path = TABLE) -> None:
    with table.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, TABLE_FIELDS, lineterminator="\n")
        w.writeheader()
        for c in copies:
            w.writerow(c.row())


def read_table(table: Path = TABLE) -> list[dict]:
    with table.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


# ---------------------------------------------------------------------------
# A leaf for every page that needs OCR
# ---------------------------------------------------------------------------


@dataclass
class Leaf:
    item: str
    leaf: int
    cols: tuple[int, int]
    supported: bool         # its running head prints one of its columns (IA's OCR or ours)
    greek: int              # Greek letters in the copy's OCR of it
    before: bool            # our text confirms the copy's map before it (``trust``)
    after: bool             # and after it
    contradicted: bool = False  # a head reading prints a nearby column, and none its own
    neighbour: bool = False  # its head is unread, but a leaf near it reads the mapped columns
    image_head: bool = False  # supported by our reading of its image, not IA's OCR

    @property
    def trusted(self) -> bool:
        """Its own running head prints its column, a leaf next to it reads the
        columns the copy's map gives it (``NEIGHBOUR``), or our text confirms
        the copy's map on both sides of it; never when a reading of its head
        prints another column near its own and none its own.

        The head alone suffices: the copy's map is read from its printed
        heads, and where our own column refs are off (#756) our text would
        wrongly reject it.
        """
        if self.contradicted:
            return False
        return self.supported or self.neighbour or (self.before and self.after)

    @property
    def how(self) -> str:
        """What placed it: ``ia_head``, ``image_head``, ``neighbour`` or ``both_sides``."""
        if self.supported:
            return "image_head" if self.image_head else "ia_head"
        return "neighbour" if self.neighbour else "both_sides"

    def rank(self) -> tuple:
        return (self.trusted, self.greek >= GREEK_LETTERS, self.supported,
                self.before + self.after, self.greek)


def leaves_of(item: str, pages: list[str], diffs: dict[int, list[int]],
              heads: dict[int, list[int] | None] | None = None) -> dict[int, list[Leaf]]:
    """Every candidate leaf of a copy, by the page (first column) it prints.

    ``heads`` holds our own readings of some leaves' running heads from their
    images (``Heads``): a leaf is supported when IA's OCR or our reading prints
    one of its columns, contradicted only when neither does and one prints a
    nearby column (IA's OCR often misreads a digit, #845), and supported by a
    neighbour when its head is unread but a leaf up to ``NEIGHBOUR`` away, in a
    stretch where the map advances evenly, reads exactly its mapped columns.
    """
    heads = heads or {}
    cmap = column_map(pages)
    out: dict[int, list[Leaf]] = defaultdict(list)
    for lf in _leaf_candidates(item, pages, cmap, diffs, heads):
        out[page_of(lf.cols[0])].append(lf)
    return out


def _relocated(span: tuple[int, int], ours: set[int]) -> tuple[int, int] | None:
    """The columns a leaf prints when our reading of its head shows another page
    than the map gives it (one page within WALK_NEAR columns, none of its own)."""
    if ours & set(span):
        return None
    hit = {page_of(n) for n in ours if 0 < abs(n - span[0]) <= WALK_NEAR + 1}
    if len(hit) != 1:
        return None
    delta = hit.pop() - page_of(span[0])
    return span[0] + delta, span[1] + delta


def _leaf_candidates(item: str, pages: list[str], cmap: dict[int, tuple[int, int]],
                     diffs: dict[int, list[int]], heads: dict[int, list[int] | None],
                     page: int | None = None) -> list[Leaf]:
    """Share placement between locate and read-heads. Check destinations before
    scanning OCR text or counting text votes for a particular page."""
    out = []
    for leaf, span in cmap.items():
        if page is None or page_of(span[0]) == page:
            out.append(_make_leaf(item, pages, cmap, diffs, heads, leaf))
    for leaf, nums in heads.items():
        if not nums or not 0 <= leaf < len(pages):
            continue
        if page is not None and not any(page_of(n) == page for n in nums):
            continue
        if leaf in cmap:
            moved = _relocated(cmap[leaf], set(nums))
            if moved is None:
                continue
        else:
            # A walk can land in a gap between map runs. Without a mapped
            # span to constrain the reading, require exactly one possible page.
            destinations = {page_of(n) for n in nums}
            if len(destinations) != 1:
                continue
            first = destinations.pop()
            if first < 1:
                continue
            moved = (first, first + 1)
        if page is None or page_of(moved[0]) == page:
            out.append(Leaf(item, leaf, moved, True, greek_letters(pages[leaf]),
                            *trust(diffs, leaf, True), image_head=True))
    return out


def _make_leaf(item: str, pages: list[str], cmap: dict[int, tuple[int, int]],
               diffs: dict[int, list[int]], heads: dict[int, list[int] | None],
               leaf: int) -> Leaf:
    """One mapped leaf of a copy, judged as ``leaves_of`` says."""
    from scripts.ingest import _ogpg_columns as cols

    span = cmap[leaf]
    ia = cols.head_numbers(pages[leaf])
    ours = set(heads.get(leaf) or ())
    ia_ok, ours_ok = bool(ia & set(span)), bool(ours & set(span))
    supported = ia_ok or ours_ok
    near = any(abs(n - span[0]) <= CONTRADICTION for n in ia | ours)
    # A neighbour vouches only for a leaf whose own head nothing contradicts (#859).
    neighbour = (not supported and not near and leaf in heads and not ours
                 and _neighbour_reads(leaf, cmap, heads))
    contradicted = not supported and near
    return Leaf(item, leaf, span, supported, greek_letters(pages[leaf]),
                *trust(diffs, leaf, supported), contradicted, neighbour, ours_ok and not ia_ok)


def _neighbour_reads(leaf: int, cmap: dict[int, tuple[int, int]],
                     heads: dict[int, list[int] | None]) -> bool:
    """Whether a leaf up to NEIGHBOUR away reads exactly the columns the map
    gives it, with the map advancing evenly from ``leaf`` to it (no plate or
    missing leaf between them)."""
    for d in range(1, NEIGHBOUR + 1):
        for k in (leaf - d, leaf + d):
            if k not in cmap or not set(heads.get(k) or ()) & set(cmap[k]):
                continue
            lo, hi = min(leaf, k), max(leaf, k)
            steps = {cmap[j + 1][0] - cmap[j][0] if j in cmap and j + 1 in cmap else None
                     for j in range(lo, hi)}
            if len(steps) == 1 and steps.pop() in (1, 2):     # one or two columns a leaf
                return True
    return False


def usable(row: dict) -> bool:
    """Whether a table row's copy is surely of its volume (``COPY_AGREE``)."""
    return (int(row["shift"]) == 0 and float(row["agree"]) >= COPY_AGREE
            and int(row["hits"]) >= MIN_HITS)


def locate(ia: Archive, pages_file: Path, cache_dir: Path = CACHE_DIR,
           table: Path = TABLE) -> list[dict]:
    """Choose a leaf for every page that needs OCR -> ``cache_dir/pages.jsonl``.

    The volume's ``usable`` copies are considered, and only their trusted
    leaves (``Leaf.trusted``).  Among those, a leaf with Greek in its OCR, then one whose
    head prints its column, then the best agreement wins.  A page with no
    trusted leaf is listed with no leaf, and the number of untrusted ones.
    """
    copies = defaultdict(list)
    for row in read_table(table):
        if usable(row):
            copies[row["volume"]].append(row)
    wanted = [json.loads(line) for line in pages_file.read_text(encoding="utf-8").splitlines()]
    wanted = [r for r in wanted if r["needs_ocr"]]
    by_vol: dict[str, dict[int, list[Leaf]]] = {}
    out = []
    for r in wanted:
        vol = r["volume"]
        if vol not in by_vol:
            found: dict[int, list[Leaf]] = defaultdict(list)
            for row in copies.get(vol, []):
                item = row["ia_id"]
                pages = item_pages(ia, item, cache_dir)
                for page, ls in leaves_of(item, pages or [], load_diffs(item, cache_dir),
                                          Heads(item, cache_dir).readings).items():
                    found[page].extend(ls)
            by_vol[vol] = found
        options = by_vol[vol].get(r["cols"][0], [])
        trusted = [lf for lf in options if lf.trusted]
        best = max(trusted, key=Leaf.rank, default=None)
        rec = {**{k: r[k] for k in ("volume", "work", "cols", "cause")}, "ia_id": None}
        if best is not None:
            rec.update(ia_id=best.item, leaf=best.leaf, supported=best.supported,
                       ia_greek=best.greek, both_sides=best.before and best.after,
                       options=len(trusted), how=best.how)
        else:
            rec["untrusted"] = len(options)
        out.append(rec)
    (cache_dir / "pages.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in out), encoding="utf-8")
    placed = [r for r in out if r["ia_id"]]
    log.info("%d pages need OCR: %d have a leaf (%d with Greek in its OCR, %d head-checked), "
             "%d none -> %s", len(out), len(placed),
             sum(r["ia_greek"] >= GREEK_LETTERS for r in placed),
             sum(r["supported"] for r in placed), len(out) - len(placed),
             cache_dir / "pages.jsonl")
    return out


# ---------------------------------------------------------------------------
# Reading running heads from the images (#845)
# ---------------------------------------------------------------------------


def read_head_numbers(image: bytes) -> list[int]:
    """The column numbers in a head strip's image (``HEAD_FRACTIONS``, ``MIN_HEAD``)."""
    import io
    import subprocess

    from PIL import Image, ImageOps

    g = ImageOps.grayscale(Image.open(io.BytesIO(image)))
    if g.width < HEAD_WIDTH:
        g = g.resize((HEAD_WIDTH, round(g.height * HEAD_WIDTH / g.width)))
    nums: set[int] = set()
    for frac in HEAD_FRACTIONS:
        buf = io.BytesIO()
        g.crop((0, 0, g.width, max(1, round(g.height * frac)))).save(buf, "PNG")
        text = subprocess.run(["tesseract", "stdin", "stdout", "-l", "eng", "--psm", "6"],
                              input=buf.getvalue(), capture_output=True, check=False
                              ).stdout.decode("utf-8", errors="replace")
        line = next((ln for ln in text.splitlines() if _HEAD_NUM.search(ln)), None)
        if line:
            nums |= {int(n) for n in _HEAD_NUM.findall(line) if int(n) >= MIN_HEAD}
    return sorted(nums)


class Heads:
    """Our readings of a copy's running heads from its images, by position in
    its OCR (``[]`` when no number could be read), cached in ``cache_dir/heads/``."""

    def __init__(self, item: str, cache_dir: Path = CACHE_DIR) -> None:
        self.item, self.cache_dir = item, cache_dir
        self.path = cache_dir / "heads" / f"{item}.json"
        self.readings: dict[int, list[int]] = (
            {int(k): v for k, v in json.loads(self.path.read_text()).items()}
            if self.path.exists() else {})
        self.fetched = 0

    def read(self, ia: Archive, position: int, pages: int) -> list[int] | None:
        """The numbers in the head of the leaf at ``position``; None when its image
        can't be had (no certain leaf number, or the request failed)."""
        if position in self.readings:
            return self.readings[position]
        nums = _leaf_numbers(ia, self.item, self.cache_dir)
        if len(nums) != pages or not 0 <= position < pages:
            return None
        url = (f"https://iiif.archive.org/iiif/{self.item}${nums[position]}"
               f"/pct:0,0,100,{HEAD_PCT}/{HEAD_WIDTH},/0/default.jpg")
        try:
            r = ia.get(url, retry=(403,))
        except httpx.HTTPError as e:
            log.warning("%s leaf %d: %s", self.item, nums[position], e)
            return None
        if not r.is_success:
            log.warning("%s leaf %d: HTTP %d", self.item, nums[position], r.status_code)
            return None
        self.fetched += 1
        self.readings[position] = read_head_numbers(r.content)
        return self.readings[position]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".part")
        tmp.write_text(json.dumps({str(k): v for k, v in sorted(self.readings.items())}))
        tmp.rename(self.path)


class _MappedCopy:
    """A usable copy of a volume, for the walk: its OCR, map, text votes and heads."""

    def __init__(self, ia: Archive, item: str, cache_dir: Path) -> None:
        from scripts.ingest import _ogpg_columns as cols

        self.item = item
        self.pages = item_pages(ia, item, cache_dir) or []
        self.cmap = column_map(self.pages)
        self.diffs = load_diffs(item, cache_dir)
        self.heads = Heads(item, cache_dir)
        read = [k for k in range(len(self.pages)) if cols.head_numbers(self.pages[k])]
        self.first_head, self.last_head = (read[0], read[-1]) if read else (None, None)

    def leaf(self, k: int) -> Leaf:
        return _make_leaf(self.item, self.pages, self.cmap, self.diffs, self.heads.readings, k)

    def mapped(self, page: int) -> list[int]:
        return [k for k, span in self.cmap.items() if page_of(span[0]) == page]

    def leaves(self, page: int) -> list[Leaf]:
        """The candidate leaves for a page: those the map gives it, and those our
        readings of their heads relocate to it (``_leaf_candidates``)."""
        candidates = _leaf_candidates(self.item, self.pages, self.cmap, self.diffs,
                                      self.heads.readings, page)
        return sorted(candidates, key=lambda lf: lf.leaf)

    def beyond_heads(self, k: int) -> bool:
        """Whether the map at leaf ``k`` is extrapolated past the copy's last (or
        before its first) leaf whose head IA's OCR read."""
        return self.first_head is None or not self.first_head <= k <= self.last_head

    def step(self, k: int) -> int:
        """Columns per leaf around ``k`` (2, or 1 in the volumes printed one
        column to a page)."""
        for a, b in ((k, k + 1), (k - 1, k)):
            if a in self.cmap and b in self.cmap and self.cmap[b][0] > self.cmap[a][0]:
                return self.cmap[b][0] - self.cmap[a][0]
        return 2


def _walk(ia: Archive, copy: _MappedCopy, cols: list[int], start: int, budget: int) -> None:
    """Read heads from ``start`` towards the leaf that prints ``cols``: a reading
    a few columns off moves to the leaf it implies, an unread one probes the
    neighbours; stops at a leaf that reads ``cols`` or after ``budget`` strips."""
    target, wanted, tried = cols[0], set(cols), set()
    cand: int | None = start
    for _ in range(budget):
        if cand is None or cand in tried:
            break
        tried.add(cand)
        nums = copy.heads.read(ia, cand, len(copy.pages))
        if nums and wanted & set(nums):
            return
        near = [n for n in (nums or []) if n not in wanted and 0 < abs(n - target) <= WALK_NEAR]
        if near:
            m = min(near, key=lambda n: abs(n - target))
            s = copy.step(cand)
            d = (page_of(target) - page_of(m)) // 2 if s == 2 else target - m
            cand = cand + (d or (1 if target > m else -1))
        else:
            probes = [cand + 1, cand - 1, start + 1, start - 1, start + 2, start - 2]
            cand = next((q for q in probes if q not in tried and 0 <= q < len(copy.pages)), None)


def read_heads(ia: Archive, cache_dir: Path = CACHE_DIR, table: Path = TABLE,
               ocr_dir: Path = Path("data/ocr/ogpg"), volumes: set[str] | None = None,
               limit: int | None = None) -> dict[str, int]:
    """Place the pages ``locate`` left unplaced although a usable copy maps a
    leaf to them, by reading running heads from the images (#845).

    For each such page (not one in ``ocr_dir`` already, nor a Hexapla page of
    PG 16.2/16.3, #722), the volume's usable copies are walked in the order of
    their best leaf for it (``_walk``: WALK_FIRST strips in the first, WALK_OTHER
    in each next), until one of its leaves is trusted (``leaves_of`` with our
    readings: the head, or a neighbour's).  The page's record in
    ``pages.jsonl`` then gets that leaf and ``how``, as ``locate`` would give it
    with the readings cached; ``locate`` reproduces it.  A page still unplaced
    whose leaf lies past the copy's head-read leaves (front or back matter, an
    index) is listed in ``beyond_heads.jsonl`` for the coverage pass instead.
    """
    pages_file = cache_dir / "pages.jsonl"
    recs = [json.loads(line) for line in pages_file.read_text(encoding="utf-8").splitlines()]
    filled: set[tuple[str, int]] = set()
    for f in ocr_dir.glob("vol-*.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            filled.add((f.stem, json.loads(line)["cols"][0]))
    usable_copies: dict[str, list[str]] = defaultdict(list)
    for row in read_table(table):
        if usable(row):
            usable_copies[row["volume"]].append(row["ia_id"])
    todo = [i for i, r in enumerate(recs)
            if not r["ia_id"] and r.get("untrusted")
            and r["volume"] not in ("vol-016-pt2", "vol-016-pt3")
            and (r["volume"], r["cols"][0]) not in filled
            and (not volumes or r["volume"] in volumes)]
    if limit is not None:
        todo = todo[:limit]
    log.info("%d unplaced pages with a usable copy to read heads for", len(todo))
    counts: Counter[str] = Counter()
    beyond = []
    loaded: dict[str, _MappedCopy] = {}
    for n, i in enumerate(sorted(todo, key=lambda i: (recs[i]["volume"], recs[i]["cols"][0])), 1):
        r = recs[i]
        if any(c.item not in usable_copies[r["volume"]] for c in loaded.values()):
            for c in loaded.values():
                c.heads.save()
            loaded = {}                     # a new volume: drop the last one's copies
        for item in usable_copies[r["volume"]]:
            if item not in loaded:
                loaded[item] = _MappedCopy(ia, item, cache_dir)
        page = r["cols"][0]
        order = sorted(loaded.values(), key=lambda c: max(
            (lf.rank() for lf in c.leaves(page)), default=(False,)), reverse=True)
        best: Leaf | None = None
        for j, copy in enumerate(order):
            mapped = copy.mapped(page)
            if not mapped:
                continue
            start = max(mapped, key=lambda k: copy.leaf(k).rank())
            _walk(ia, copy, r["cols"], start, WALK_FIRST if j == 0 else WALK_OTHER)
            trusted = [lf for c in order for lf in c.leaves(page) if lf.trusted]
            if trusted:
                best = max(trusted, key=Leaf.rank)
                break
        if best is not None:
            r.pop("untrusted", None)
            r.update(ia_id=best.item, leaf=best.leaf, supported=best.supported,
                     ia_greek=best.greek, both_sides=best.before and best.after,
                     options=1, how=best.how)
            counts[best.how] += 1
        else:
            first = next((c for c in order if c.mapped(page)), None)
            if first is not None and first.beyond_heads(min(first.mapped(page))):
                beyond.append({k: r[k] for k in ("volume", "work", "cols", "cause")})
                counts["beyond_heads"] += 1
            else:
                counts["unplaced"] += 1
        if n % 25 == 0:
            for c in loaded.values():
                c.heads.save()
            log.info("[%d/%d] %s", n, len(todo), dict(counts))
    for c in loaded.values():
        c.heads.save()
    tmp = pages_file.with_suffix(".part")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs),
                   encoding="utf-8")
    tmp.rename(pages_file)
    (cache_dir / "beyond_heads.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in beyond), encoding="utf-8")
    log.info("read heads for %d pages: %s -> %s", len(todo), dict(counts), pages_file)
    return dict(counts)


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------


def _jp2_names(ia: Archive, item: str, cache_dir: Path = CACHE_DIR) -> list[str]:
    """The JPEG 2000 files of an item's ``_jp2.zip``, in leaf order (cached)."""
    d = cache_dir / "jp2"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{item}.json"
    if f.exists():
        return json.loads(f.read_text())
    r = ia.get(f"{IA}/download/{item}/{item}_jp2.zip/")
    # Links are ``…view_archive.php?archive=…&file={item}_jp2%2F{item}_0001.jp2``.
    names = sorted(set(re.findall(r"(?:/|%2F)([A-Za-z0-9_.-]+_\d+\.jp2)\b", r.text))
                   ) if r.is_success else []
    f.write_text(json.dumps(names))
    return names


def _leaf_numbers(ia: Archive, item: str, cache_dir: Path = CACHE_DIR) -> list[int]:
    """The leaf number of each page of an item's OCR, in order (cached).

    From ``_scandata.xml``: its pages in order, without those left out of the
    access formats.  The OCR's page index, the JPEG 2000 file names and IIIF
    (``$n``) all follow it, but an item's leaves may start at 0 or at 1.
    """
    d = cache_dir / "leafnums"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{item}.json"
    if f.exists():
        return json.loads(f.read_text())
    r = ia.get(f"{IA}/download/{item}/{item}_scandata.xml")
    nums = []
    if r.is_success:
        for m in re.finditer(r'<page leafNum="(\d+)"(.*?)</page>', r.text, re.S):
            if "<addToAccessFormats>false" not in m.group(2):
                nums.append(int(m.group(1)))
    f.write_text(json.dumps(nums))
    return nums


def image_url(ia: Archive, item: str, position: int, pages: int,
              cache_dir: Path = CACHE_DIR) -> tuple[str, int] | None:
    """(URL, leaf number) of the image of the page at ``position`` in the
    item's OCR (``pages`` long): its JPEG 2000 from the item's zip, else IIIF's
    JPEG.  None when the leaf can't be told for certain."""
    nums = _leaf_numbers(ia, item, cache_dir)
    names = _jp2_names(ia, item, cache_dir)
    if len(nums) == pages:
        leaf = nums[position]
        by_num = {int(m.group(1)): n for n in names if (m := re.search(r"_(\d+)\.jp2$", n))}
        if leaf in by_num:
            return f"{IA}/download/{item}/{item}_jp2.zip/{item}_jp2%2F{by_num[leaf]}", leaf
        return f"https://iiif.archive.org/iiif/{item}${leaf}/full/max/0/default.jpg", leaf
    if len(names) == pages:      # no usable scandata: the zip's files in order
        return f"{IA}/download/{item}/{item}_jp2.zip/{item}_jp2%2F{names[position]}", position
    return None


def _read_manifest(vdir: Path) -> dict[str, dict]:
    """A volume's manifest: file stem -> its latest entry."""
    f = vdir / "manifest.jsonl"
    out: dict[str, dict] = {}
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            e = json.loads(line)
            out[e["file"].rsplit(".", 1)[0]] = e
    return out


def _write_manifest(vdir: Path, entries: dict[str, dict]) -> None:
    tmp = vdir / "manifest.jsonl.part"
    tmp.write_text("".join(json.dumps(entries[k]) + "\n" for k in sorted(entries)),
                   encoding="utf-8")
    tmp.rename(vdir / "manifest.jsonl")


def fetch(ia: Archive, cache_dir: Path = CACHE_DIR, images_dir: Path = IMAGES_DIR,
          volumes: set[str] | None = None, limit: int | None = None) -> int:
    """Make ``images_dir`` hold the chosen leaf of every located page (idempotent).

    A page whose image came from another copy or leaf than the one now chosen
    (``locate`` was re-run) is fetched again; images of pages no longer
    located are removed; each volume's ``manifest.jsonl`` lists its images.
    """
    recs = [json.loads(line) for line in
            (cache_dir / "pages.jsonl").read_text(encoding="utf-8").splitlines()]
    by_vol: dict[str, list[dict]] = defaultdict(list)
    for r in recs:
        if r["ia_id"] and (not volumes or r["volume"] in volumes):
            by_vol[r["volume"]].append(r)
    if images_dir.is_dir():                 # volumes with no located page left
        for vdir in images_dir.iterdir():
            if vdir.is_dir() and vdir.name not in by_vol and (
                    not volumes or vdir.name in volumes):
                by_vol[vdir.name] = []
    leaves: dict[str, int] = {}
    done = removed = 0
    for vol in sorted(by_vol):
        vdir = images_dir / vol
        vdir.mkdir(parents=True, exist_ok=True)
        manifest = _read_manifest(vdir)
        wanted = set()
        for r in by_vol[vol]:
            stem = f"c{r['cols'][0]:04d}"
            wanted.add(stem)
            item = r["ia_id"]
            have = [vdir / f"{stem}{ext}" for ext in (".jp2", ".jpg")
                    if (vdir / f"{stem}{ext}").exists()]
            e = manifest.get(stem)
            if have and e and (e["ia_id"], e["page"]) == (item, r["leaf"]):
                continue
            if limit is not None and done >= limit:
                continue
            if item not in leaves:
                leaves[item] = len(item_pages(ia, item, cache_dir) or [])
            found = image_url(ia, item, r["leaf"], leaves[item], cache_dir)
            if found is None:
                log.error("%s %s: can't tell which image of %s is page %d of its OCR; skipped",
                          vol, stem, item, r["leaf"])
                continue
            url, leaf_num = found
            try:
                resp = ia.get(url)
            except httpx.HTTPError as err:
                log.error("%s %s: %s", vol, stem, err)
                continue
            if not resp.is_success:
                log.error("%s %s: HTTP %d from %s", vol, stem, resp.status_code, url)
                continue
            ext = ".jp2" if url.endswith(".jp2") else ".jpg"
            for old in have:
                old.unlink()
            tmp = vdir / f"{stem}{ext}.part"
            tmp.write_bytes(resp.content)
            tmp.rename(vdir / f"{stem}{ext}")
            manifest[stem] = {"file": f"{stem}{ext}", "cols": r["cols"], "work": r["work"],
                              "ia_id": item, "page": r["leaf"], "leaf": leaf_num, "url": url}
            done += 1
            if done % 100 == 0:
                log.info("fetched %d pages", done)
                _write_manifest(vdir, manifest)
        for f in [*vdir.glob("c*.jp2"), *vdir.glob("c*.jpg"), *vdir.glob("c*.part")]:
            stem = f.name.split(".", 1)[0]
            if stem not in wanted or f.name.endswith(".part"):
                f.unlink()
                removed += stem not in wanted and not f.name.endswith(".part")
        manifest = {k: v for k, v in manifest.items() if k in wanted}
        _write_manifest(vdir, manifest)
    log.info("fetched %d pages into %s; removed %d no longer located", done, images_dir,
             removed)
    return done


# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m scripts.ogpg_images",
                                description=__doc__.split("\n\n")[0])
    p.add_argument("--raw-dir", type=Path, default=RAW_DIR)
    p.add_argument("--cache-dir", type=Path, default=CACHE_DIR)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("discover", help="find candidate items")
    sub.add_parser("identify", help="identify the candidates' volumes -> the table")
    lo = sub.add_parser("locate", help="choose a leaf for every page that needs OCR")
    lo.add_argument("--pages", type=Path, required=True,
                    help="scripts.ogpg_coverage --scans --pages output")
    rh = sub.add_parser("read-heads", help="place unplaced pages by reading running heads "
                        "from their images (#845)")
    rh.add_argument("--volume", action="append", help="only these volumes (vol-075)")
    rh.add_argument("--limit", type=int, help="at most this many pages")
    fe = sub.add_parser("fetch", help="download the located pages' images")
    fe.add_argument("--images-dir", type=Path, default=IMAGES_DIR)
    fe.add_argument("--volume", action="append", help="only these volumes (vol-075)")
    fe.add_argument("--limit", type=int, help="at most this many pages")
    args = p.parse_args(argv)
    setup_logging()
    ia = Archive()
    if args.cmd == "discover":
        discover(ia, args.cache_dir)
    elif args.cmd == "identify":
        identify(ia, args.raw_dir, args.cache_dir)
    elif args.cmd == "locate":
        locate(ia, args.pages, args.cache_dir)
    elif args.cmd == "read-heads":
        read_heads(ia, args.cache_dir, volumes=set(args.volume) if args.volume else None,
                   limit=args.limit)
    elif args.cmd == "fetch":
        fetch(ia, args.cache_dir, args.images_dir,
              set(args.volume) if args.volume else None, args.limit)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
