"""Tests for scripts.ogpg_images (#719): identifying IA copies, choosing leaves, fetching."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import httpx
import pytest

from scripts import ogpg_images as oi

VOL = "vol-099"


def _passage(n: int) -> str:
    """A distinct Greek passage per page (words made from the page number)."""
    letters = "αβγδεζηθικλμνξοπρστυφχψω"
    words = []
    for i in range(100):
        k = n * 101 + i
        words.append("".join(letters[(k // 24 ** j + j) % 24] for j in range(4)))
    return " ".join(words)


def _raw(tmp_path: Path, pages: range) -> Path:
    raw = tmp_path / "ogpg"
    (raw / VOL).mkdir(parents=True)
    paras = [{"ref": f"ogpg.{VOL}.c{p:04d}.1", "text": _passage(p)} for p in pages]
    (raw / VOL / "a.json").write_text(json.dumps({"work": {}, "paragraphs": paras},
                                                 ensure_ascii=False), encoding="utf-8")
    return raw


def _copy_pages(cols: dict[int, int | None]) -> list[str]:
    """OCR pages of a copy: leaf -> first column printed (None: no text, no head)."""
    out = []
    for leaf in range(max(cols) + 1):
        c = cols.get(leaf)
        out.append("" if c is None else f"{c} TITLE {c + 1}\n{_passage(c)}")
    return out


def test_fold_words_and_shingles_ignore_accents() -> None:
    assert oi.fold_words("Καὶ ὁ Λόγος ἦν, τοῖς") == ["και", "λογοσ", "τοισ"]
    assert oi.shingles("καὶ λόγος ἦν θεὸς") == oi.shingles("ΚΑΙ ΛΟΓΟΣ ΗΝ ΘΕΟΣ")


def test_google_id() -> None:
    assert oi._google_id("http://books.google.com/books?id=tBYRAAAAYAAJ&oe=UTF-8") == "tBYRAAAAYAAJ"
    assert oi._google_id("") == ""


def test_identify_copy_finds_volume_and_checks_its_map(tmp_path: Path) -> None:
    ours = oi.OurText(_raw(tmp_path, range(11, 200, 2)))
    # Leaves 3.. print cols 11, 13, ...; leaf 0-2 are front matter.
    pages = _copy_pages({leaf: 11 + 2 * (leaf - 3) if leaf >= 3 else None for leaf in range(60)})
    c = oi.identify_copy("x", pages, ours, {"source": "", "contributor": "Harvard"})
    assert c.volume == VOL and c.shift == 0 and c.agree == 1.0 and c.ok
    assert c.first_col <= 11 and c.row()["ok"] == "y"
    # A copy whose heads are a page off from its text (a bad map) is not ok.
    bad = [f"{11 + 2 * (leaf - 3)} TITLE\n{_passage(13 + 2 * (leaf - 3))}" if leaf >= 3 else ""
           for leaf in range(60)]
    c = oi.identify_copy("y", bad, ours, {})
    assert c.volume == VOL and c.shift == 2 and not c.ok


def test_trust_comes_from_the_text_at_both_edges_of_a_hole() -> None:
    # Our text matches leaves 0-19 and 60-79 where the map puts them; 20-59 is a hole.
    diffs = {leaf: [0] for leaf in [*range(20), *range(60, 80)]}
    assert oi.trust(diffs, 40, False) == (True, True)
    assert oi.Leaf("x", 40, (91, 92), False, 0, True, True).trusted
    # A head printing a nearby column that isn't the leaf's own: never trusted.
    assert not oi.Leaf("x", 40, (91, 92), False, 0, True, True, contradicted=True).trusted
    # After the hole the map is a page off: only a leaf whose own head prints
    # its column is trusted.
    diffs = {leaf: [0] for leaf in range(20)} | {leaf: [4] for leaf in range(60, 80)}
    assert oi.trust(diffs, 40, False) == (True, False)
    assert not oi.Leaf("x", 40, (91, 92), False, 0, True, False).trusted
    assert oi.Leaf("x", 40, (91, 92), True, 0, True, False).trusted
    # Stray matches at scattered offsets (repeated phrases) don't outvote the edges.
    noisy = {leaf: [0] for leaf in [*range(20), *range(60, 80)]} | {
        leaf: [leaf * 7] for leaf in range(30, 55)}
    assert oi.trust(noisy, 40, False) == (True, True)
    # ... nor does one leaf matching a repeated passage many times.
    assert oi.trust(noisy | {45: [-300] * 9, 35: [-300] * 9}, 40, False) == (True, True)
    # Too far from any text: nothing.
    assert oi.trust({0: [0] * 9}, 0 + oi.REACH + 5, True) == (False, False)


def test_a_copy_one_page_off_is_not_trusted() -> None:
    # Review of #754: offsets of +-2 columns are a page off, not a match.
    off = {leaf: [2, 2, 2] for leaf in [*range(20), *range(60, 80)]}
    assert oi.trust(off, 40, True) == (False, False)
    off = {leaf: [-2, -2] for leaf in [*range(20), *range(60, 80)]}
    assert oi.trust(off, 40, True) == (False, False)
    # A right map whose leaves also match the paragraph run on from the page
    # before (two columns early) is still confirmed.
    right = {leaf: [0, -2, -2] for leaf in [*range(20), *range(60, 80)]}
    assert oi.trust(right, 40, False) == (True, True)
    assert oi._vote([0, -2, -2, -2]) == 0 and oi._vote([0, -2, -2, -2, -2]) == -2


def test_get_raises_the_transport_error_after_its_retries(monkeypatch) -> None:
    ia = oi.Archive(throttle=0)
    monkeypatch.setattr(oi.time, "sleep", lambda s: None)

    def down(url, params=None):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(ia.client, "get", down)
    with pytest.raises(httpx.ConnectError):
        ia.get("https://archive.org/x", attempts=2)
    def busy(url, params=None):
        return httpx.Response(503, request=httpx.Request("GET", url))
    monkeypatch.setattr(ia.client, "get", busy)
    with pytest.raises(httpx.HTTPStatusError):
        ia.get("https://archive.org/x", attempts=2)


def test_leaves_prefer_trusted_then_greek_then_head_support() -> None:
    pages = _copy_pages({leaf: 11 + 2 * leaf for leaf in range(20)})
    pages[5] = "21 TITLE\n"            # page 21: a head but no text
    ls = oi.leaves_of("x", pages, {leaf: [0] for leaf in range(20)})
    assert [lf.leaf for lf in ls[21]] == [5] and ls[21][0].supported and ls[21][0].trusted
    assert ls[21][0].greek < oi.GREEK_LETTERS
    other = oi.Leaf("y", 7, (23, 24), False, 1000, True, True)
    assert max(ls[23] + [other], key=oi.Leaf.rank).item == "x"   # a head beats no head
    untrusted = oi.Leaf("z", 7, (23, 24), False, 1000, True, False)
    assert not untrusted.trusted and max(ls[23] + [untrusted], key=oi.Leaf.rank).item == "x"


def test_a_leaf_whose_head_prints_another_column_is_never_trusted() -> None:
    pages = _copy_pages({leaf: 11 + 2 * leaf for leaf in range(20)})
    pages[5] = "25 TITLE 26\n" + _passage(21)      # the map says 21, its head 25
    ls = oi.leaves_of("x", pages, {leaf: [0] for leaf in range(20)})
    (lf,) = ls[21]
    assert lf.contradicted and not lf.trusted and lf.before and lf.after


class _FakeArchive:
    """Serves a jp2 zip listing, a scandata whose leaves start at ``first``, and
    image bytes; records URLs."""

    def __init__(self, jp2: list[str], first: int = 0, pages: int = 20) -> None:
        self.urls: list[str] = []
        self.jp2, self.first, self.pages = jp2, first, pages

    def get(self, url: str, **params) -> httpx.Response:
        self.urls.append(url)
        req = httpx.Request("GET", url)
        if url.endswith("_jp2.zip/"):
            if not self.jp2:
                return httpx.Response(404, request=req)
            body = "".join(f'<a href="//ia1.us.archive.org/view_archive.php?archive=/1/items/'
                           f'{n.rsplit("_", 1)[0]}/{n.rsplit("_", 1)[0]}_jp2.zip&amp;file='
                           f'{n.rsplit("_", 1)[0]}_jp2%2F{n}">{n}</a>' for n in self.jp2)
            return httpx.Response(200, text=body, request=req)
        if url.endswith("_scandata.xml"):
            leaves = "".join(f'<page leafNum="{self.first + i}"><x/></page>'
                             for i in range(self.pages))
            leaves += f'<page leafNum="{self.first + self.pages}">' \
                      "<addToAccessFormats>false</addToAccessFormats></page>"
            return httpx.Response(200, text=f"<book>{leaves}</book>", request=req)
        return httpx.Response(200, content=b"IMG" + url.encode(), request=req)


def _cache_item(cache: Path, item: str, pages: list[str]) -> None:
    (cache / "ia").mkdir(parents=True, exist_ok=True)
    (cache / "ia" / f"{item}.json.gz").write_bytes(
        gzip.compress(json.dumps({"pages": pages}).encode()))


def test_locate_and_fetch(tmp_path: Path) -> None:
    cache, images = tmp_path / "cache", tmp_path / "img"
    pages = _copy_pages({leaf: 11 + 2 * leaf for leaf in range(20)})
    _cache_item(cache, "good", pages)
    _cache_item(cache, "bad", pages)
    good = oi.Copy("good", VOL, 20, 20, 11, 50, 100, 0.95, 0, 0,
                   diffs={leaf: [0] for leaf in range(20)})
    bad = oi.Copy("bad", VOL, 20, 20, 11, 50, 100, 0.5, 4, 0,
                  diffs={leaf: [4] for leaf in range(20)})
    oi.save_diffs(good, cache)
    oi.save_diffs(bad, cache)
    table = tmp_path / "t.csv"
    oi.write_table([good, bad], table)
    assert [r["ok"] for r in oi.read_table(table)] == ["y", "n"]
    # The bad copy (shifted) is never used, however its heads read.
    assert [oi.usable(r) for r in oi.read_table(table)] == [True, False]
    wanted = tmp_path / "pages.jsonl"
    recs = [{"volume": VOL, "work": f"ogpg/{VOL}/a", "cols": [c, c + 1], "cause": "blank",
             "needs_ocr": True} for c in (15, 99)]
    recs.append({**recs[0], "cols": [17, 18], "needs_ocr": False})
    wanted.write_text("".join(json.dumps(r) + "\n" for r in recs))
    ia = _FakeArchive([f"good_{i:04d}.jp2" for i in range(20)])
    out = oi.locate(ia, wanted, cache, table)
    assert [(r["cols"][0], r["ia_id"]) for r in out] == [(15, "good"), (99, None)]
    assert out[0]["leaf"] == 2 and out[0]["supported"] and out[0]["options"] == 1
    assert out[1]["untrusted"] == 0

    assert oi.fetch(ia, cache, images) == 1
    f = images / VOL / "c0015.jp2"
    assert f.read_bytes().endswith(b"good_jp2%2Fgood_0002.jp2")
    man = [json.loads(line) for line in (images / VOL / "manifest.jsonl").read_text().splitlines()]
    assert man[0]["page"] == 2 and man[0]["url"].endswith("good_0002.jp2")
    n = len(ia.urls)
    assert oi.fetch(ia, cache, images) == 0 and len(ia.urls) == n   # idempotent
    # An interrupted download leaves only a .part file: the next run fetches it.
    f.unlink()
    (images / VOL / "c0015.jp2.part").write_bytes(b"half")
    assert oi.fetch(ia, cache, images) == 1 and f.exists()


def test_fetch_follows_a_new_locate(tmp_path: Path) -> None:
    cache, images = tmp_path / "cache", tmp_path / "img"
    pages = _copy_pages({leaf: 11 + 2 * leaf for leaf in range(20)})
    _cache_item(cache, "good", pages)
    ia = _FakeArchive([f"good_{i:04d}.jp2" for i in range(20)])

    def located(*recs):
        (cache / "pages.jsonl").write_text("".join(json.dumps(
            {"volume": VOL, "work": "w", "cols": [c, c + 1], "ia_id": "good", "leaf": leaf})
            + "\n" for c, leaf in recs))
    located((15, 2), (17, 3))
    assert oi.fetch(ia, cache, images) == 2
    # locate now picks another leaf for col 15 and drops col 17.
    located((15, 4))
    assert oi.fetch(ia, cache, images) == 1
    assert (images / VOL / "c0015.jp2").read_bytes().endswith(b"good_0004.jp2")
    assert not (images / VOL / "c0017.jp2").exists()
    man = [json.loads(line) for line in (images / VOL / "manifest.jsonl").read_text().splitlines()]
    assert [(m["file"], m["page"]) for m in man] == [("c0015.jp2", 4)]
    assert oi.fetch(ia, cache, images) == 0


def test_image_url_follows_the_scandata_leaf_numbers(tmp_path: Path) -> None:
    # Leaves numbered from 1: page 1 of the OCR is leaf 2, in the zip and in IIIF.
    ia = _FakeArchive([f"a_{i:04d}.jp2" for i in range(1, 4)], first=1, pages=3)
    assert oi.image_url(ia, "a", 1, 3, tmp_path) == (
        "https://archive.org/download/a/a_jp2.zip/a_jp2%2Fa_0002.jp2", 2)
    ia = _FakeArchive([], first=1, pages=3)
    assert oi.image_url(ia, "b", 1, 3, tmp_path) == (
        "https://iiif.archive.org/iiif/b$2/full/max/0/default.jpg", 2)
    # A scandata that doesn't match the OCR, and no zip: not guessed.
    assert oi.image_url(_FakeArchive([], pages=5), "c", 1, 3, tmp_path) is None


# --- #845: running heads read from the images --------------------------------


def test_our_reading_of_the_head_supports_a_leaf_ias_ocr_misread() -> None:
    pages = _copy_pages({leaf: 11 + 2 * leaf for leaf in range(20)})
    pages[5] = "25 TITLE 26\n" + _passage(21)      # IA's OCR misread the head (map: 21)
    (lf,) = oi.leaves_of("x", pages, {}, {5: [21]})[21]
    assert lf.supported and lf.image_head and not lf.contradicted and lf.trusted
    assert lf.how == "image_head"
    # Our reading of another nearby column contradicts it, as IA's would.
    (lf,) = oi.leaves_of("x", pages, {}, {5: [27]})[21]
    assert lf.contradicted and not lf.trusted


def test_an_unread_head_is_trusted_by_a_neighbour_reading_its_mapped_columns() -> None:
    pages = _copy_pages({leaf: 11 + 2 * leaf for leaf in range(20)})
    pages[5] = ""                                  # no OCR text, no head: a blank in IA's OCR
    pages[6] = ""
    assert not oi.leaves_of("x", pages, {})[21][0].trusted
    (lf,) = oi.leaves_of("x", pages, {}, {5: [], 6: [], 7: [25]})[21]
    assert lf.neighbour and lf.trusted and lf.how == "neighbour"
    # A neighbour more than NEIGHBOUR leaves away, or one that read nothing, doesn't count.
    assert not oi.leaves_of("x", pages, {}, {5: [], 9: [29]})[21][0].trusted
    assert not oi.leaves_of("x", pages, {}, {5: [], 6: []})[21][0].trusted


def test_the_neighbour_rule_needs_the_map_to_advance_evenly() -> None:
    cmap = {5: (21, 22), 6: (23, 24), 7: (29, 30)}   # a missing leaf between 6 and 7
    assert oi._neighbour_reads(5, cmap, {6: [23]})
    assert not oi._neighbour_reads(5, cmap, {7: [29]})


class _ReadAt:
    """Heads stand-in: fixed readings by position, recording what was read."""

    def __init__(self, readings: dict[int, list[int]]) -> None:
        self.fixed, self.readings, self.seen = readings, {}, []

    def read(self, ia, position: int, pages: int) -> list[int] | None:
        self.seen.append(position)
        self.readings[position] = self.fixed.get(position, [])
        return self.readings[position]


def test_the_walk_follows_an_off_reading_and_probes_past_an_unread_one() -> None:
    copy = oi._MappedCopy.__new__(oi._MappedCopy)
    copy.pages = [""] * 30
    copy.cmap = {k: (11 + 2 * k, 12 + 2 * k) for k in range(30)}
    # Columns 41/42 are wanted; leaf 8 reads 31 instead.
    copy.heads = _ReadAt({8: [31], 10: [], 11: [43]})
    oi._walk(None, copy, [41, 42], 8, 5)
    # 31 is 10 columns below 41: five pages, so leaf 13; it reads nothing, so ±1 are probed.
    assert copy.heads.seen[:2] == [8, 13]
    copy.heads = _ReadAt({8: [41]})
    oi._walk(None, copy, [41, 42], 8, 5)
    assert copy.heads.seen == [8]                  # found at once


def test_read_heads_places_a_page_and_lists_one_beyond_the_heads(tmp_path: Path,
                                                                  monkeypatch) -> None:
    cache = tmp_path / "cache"
    cols = {leaf: 11 + 2 * leaf for leaf in range(20)}
    pages = _copy_pages(cols)
    pages[5] = ""                                  # page 21: blank in IA's OCR
    for leaf in range(16, 20):                     # past the last head IA read: 41-49
        pages[leaf] = _passage(cols[leaf])
    _cache_item(cache, "good", pages)
    copy = oi.Copy("good", VOL, 20, 20, 11, 50, 100, 0.95, 0, 0, diffs={})
    oi.save_diffs(copy, cache)
    table = tmp_path / "t.csv"
    oi.write_table([copy], table)
    recs = [{"volume": VOL, "work": f"ogpg/{VOL}/a", "cols": [c, c + 1], "cause": "blank",
             "ia_id": None, "untrusted": 1} for c in (21, 45)]
    (cache / "pages.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs))
    ocr = tmp_path / "ocr"
    ocr.mkdir()
    readings = {"$5/": [21]}                       # leaf 5's image shows column 21

    def read(image: bytes) -> list[int]:
        return next((v for k, v in readings.items() if k.encode() in image), [])
    monkeypatch.setattr(oi, "read_head_numbers", read)
    ia = _FakeArchive([], pages=20)
    counts = oi.read_heads(ia, cache, table, ocr)
    out = [json.loads(line) for line in (cache / "pages.jsonl").read_text().splitlines()]
    assert out[0]["ia_id"] == "good" and out[0]["leaf"] == 5 and out[0]["how"] == "image_head"
    assert "untrusted" not in out[0] and out[1]["ia_id"] is None
    beyond = [json.loads(line) for line in (cache / "beyond_heads.jsonl").read_text().splitlines()]
    assert [b["cols"][0] for b in beyond] == [45]
    assert counts == {"image_head": 1, "beyond_heads": 1}
    # Readings are cached: a second run fetches no image, and locate reproduces the place.
    n = len(ia.urls)
    oi.read_heads(ia, cache, table, ocr)
    assert not [u for u in ia.urls[n:] if "iiif" in u]
    assert json.loads((cache / "heads" / "good.json").read_text())["5"] == [21]


def test_a_neighbour_does_not_override_a_contradicting_head() -> None:
    # #859: IA reads 25 on leaf 5 (mapped 21), our reading is blank, leaf 6 reads its 23.
    pages = _copy_pages({leaf: 11 + 2 * leaf for leaf in range(20)})
    pages[5] = "25 TITLE 26\n"
    (lf,) = oi.leaves_of("x", pages, {}, {5: [], 6: [23]})[21]
    assert lf.contradicted and not lf.neighbour and not lf.trusted


def test_a_leaf_the_walk_reaches_by_an_off_reading_is_a_candidate_for_its_page() -> None:
    # #859: the map gives leaf 5 columns 21/22, but its image reads 23: it prints 23/24.
    pages = _copy_pages({leaf: 11 + 2 * leaf for leaf in range(20)})
    pages[5] = pages[6] = ""
    ls = oi.leaves_of("x", pages, {}, {5: [23]})
    moved = [lf for lf in ls[23] if lf.leaf == 5]
    assert moved and moved[0].trusted and moved[0].how == "image_head" and moved[0].cols == (23, 24)
    assert not [lf for lf in ls[21] if lf.leaf == 5 and lf.trusted]
    copy = oi._MappedCopy.__new__(oi._MappedCopy)
    copy.item, copy.pages, copy.diffs = "x", pages, {}
    copy.cmap = oi.column_map(pages)
    copy.heads = _ReadAt({})
    copy.heads.readings = {5: [23]}
    assert [lf.leaf for lf in copy.leaves(23) if lf.trusted] == [5]


def test_walk_into_map_gap_survives_locate(monkeypatch) -> None:
    copy = oi._MappedCopy.__new__(oi._MappedCopy)
    copy.item, copy.pages, copy.diffs = "x", [""] * 10, {}
    copy.cmap = {5: (21, 22), 7: (23, 24)}
    copy.heads = _ReadAt({5: [19], 6: [21]})
    oi._walk(None, copy, [21, 22], 5, 3)
    assert copy.heads.seen == [5, 6]
    monkeypatch.setattr(oi, "column_map", lambda pages: copy.cmap)
    located = oi.leaves_of("x", copy.pages, {}, copy.heads.readings)
    for candidates in (copy.leaves(21), located[21]):
        assert [(lf.leaf, lf.cols, lf.how) for lf in candidates if lf.trusted] == [
            (6, (21, 22), "image_head")]
    copy.heads.readings.update({6: [21, 23], -1: [21], 10: [21]})
    assert not any(lf.trusted for lf in copy.leaves(21))


def test_page_lookup_only_scores_matching_destinations(monkeypatch) -> None:
    copy = oi._MappedCopy.__new__(oi._MappedCopy)
    copy.item, copy.pages, copy.diffs = "x", [str(i) for i in range(30)], {}
    copy.cmap = {i: (11 + 2 * i, 12 + 2 * i) for i in range(30)}
    copy.heads = _ReadAt({})
    copy.heads.readings = {i: [span[0]] for i, span in copy.cmap.items()}
    copy.heads.readings[6] = [22]
    scored = []
    monkeypatch.setattr(oi, "greek_letters", lambda text: scored.append(text) or 0)
    assert [lf.leaf for lf in copy.leaves(21)] == [5, 6]
    assert scored == ["5", "6"]
