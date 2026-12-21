"""The inbox: classification, verify, filing on add, and restoring."""

from __future__ import annotations

from pathlib import Path

import pytest

from shelf import ShelfError
from shelf.cli import main
from shelf.inbox import move_file, restore, scan
from shelf.manifest import Document, Manifest
from shelf.pdf import sha256_file
from tests.conftest import make_pdf, poppler


def _pdf(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(make_pdf([text]))
    return path


def _catalogue(root: Path, rel: str, doc_id: str, doc_type: str = "paper", text: str | None = None) -> Document:
    """Write a PDF at ``rel`` and record it, without going through poppler."""
    pdf = _pdf(root / rel, text or f"the text of {doc_id}")
    manifest = Manifest.load(root / "shelf.json")
    doc = Document(id=doc_id, file=rel, type=doc_type, pages=1, sha256=sha256_file(pdf))
    manifest.add(doc)
    manifest.save(root / "shelf.json")
    return doc


def _files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in root.rglob("*.pdf") if ".shelf" not in p.parts}


# -- manifest settings --------------------------------------------------------


def test_settings_roundtrip_and_defaults_stay_out_of_the_manifest(tmp_path: Path) -> None:
    path = tmp_path / "shelf.json"
    m = Manifest()
    m.save(path)
    assert "inbox" not in path.read_text() and "filing" not in path.read_text()

    m.set_inbox("incoming/")
    m.set_filing("paper", "papers/")
    m.set_filing("datasheet", "data sheets/ICs")
    m.save(path)
    loaded = Manifest.load(path)
    assert loaded.inbox == "incoming"
    assert loaded.filing == {"paper": "papers", "datasheet": "data sheets/ICs"}

    loaded.remove_filing("paper")
    assert "paper" not in loaded.filing
    with pytest.raises(ShelfError, match="no filing entry"):
        loaded.remove_filing("paper")


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", ".shelf", "toc"])
def test_inbox_must_be_a_folder_directly_under_the_root(name: str) -> None:
    m = Manifest()
    with pytest.raises(ShelfError, match="inbox must name a folder"):
        m.set_inbox(name)
    assert m.inbox == "inbox"


@pytest.mark.parametrize("folder", [".", "/abs", "../out", "papers/../..", "inbox", "inbox/papers", ".shelf/x"])
def test_filing_folder_must_be_under_the_root_and_outside_the_inbox(folder: str) -> None:
    m = Manifest()
    with pytest.raises(ShelfError, match="filing"):
        m.set_filing("paper", folder)
    assert m.filing == {}


def test_malformed_settings_are_rejected_on_load() -> None:
    with pytest.raises(ShelfError, match="unknown type"):
        Manifest.from_dict({"version": 2, "filing": {"brochure": "x"}})
    with pytest.raises(ShelfError, match="filing"):
        Manifest.from_dict({"version": 2, "inbox": "in", "filing": {"paper": "in/papers"}})
    with pytest.raises(ShelfError, match="inbox must name a folder"):
        Manifest.from_dict({"version": 2, "inbox": "a/b"})


def test_inbox_cannot_be_renamed_onto_a_filing_folder() -> None:
    m = Manifest()
    m.set_filing("paper", "papers")
    with pytest.raises(ShelfError, match="filing"):
        m.set_inbox("papers")
    assert m.inbox == "inbox"


# -- classification -----------------------------------------------------------


def test_scan_classifies_by_content(shelf_root: Path) -> None:
    present = _catalogue(shelf_root, "papers/present.pdf", "present")
    gone = _catalogue(shelf_root, "papers/gone.pdf", "gone")
    held = _catalogue(shelf_root, "inbox/held.pdf", "held")
    inbox = shelf_root / "inbox"
    (inbox / "copy-of-present.pdf").write_bytes((shelf_root / present.file).read_bytes())
    (shelf_root / gone.file).rename(inbox / "a-gone.pdf")
    (inbox / "b-gone-again.pdf").write_bytes((inbox / "a-gone.pdf").read_bytes())
    _pdf(inbox / "fresh.pdf", "never seen before")
    _pdf(inbox / "sub" / "fresh-twin.pdf", "never seen before")
    (inbox / "notes.txt").write_text("not a PDF\n")

    w = scan(shelf_root, Manifest.load(shelf_root / "shelf.json"))
    assert w.new == ["inbox/fresh.pdf"]
    assert [(rel, d.id) for rel, d in w.restore] == [("inbox/a-gone.pdf", "gone")]
    assert [(d.file, d.doc.id if d.doc else None, d.present, d.twin) for d in w.duplicates] == [
        ("inbox/b-gone-again.pdf", "gone", False, ""),
        ("inbox/copy-of-present.pdf", "present", True, ""),
        ("inbox/sub/fresh-twin.pdf", None, False, "inbox/fresh.pdf"),
    ]
    assert [d.id for d in w.catalogued] == [held.id]
    assert w.pending == 5


def test_scan_without_an_inbox_folder_is_empty(shelf_root: Path) -> None:
    _catalogue(shelf_root, "a.pdf", "a")
    w = scan(shelf_root, Manifest.load(shelf_root / "shelf.json"))
    assert w.is_empty() and w.pending == 0


def test_scan_follows_the_recorded_inbox_name(shelf_root: Path) -> None:
    _pdf(shelf_root / "incoming" / "x.pdf", "x")
    _pdf(shelf_root / "inbox" / "y.pdf", "y")
    m = Manifest.load(shelf_root / "shelf.json")
    m.set_inbox("incoming")
    assert scan(shelf_root, m).new == ["incoming/x.pdf"]


@poppler
def test_cli_inbox_lists_each_class(shelf_root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = str(shelf_root)
    assert main(["--root", root, "inbox"]) == 0
    assert "no inbox" in capsys.readouterr().out
    (shelf_root / "inbox").mkdir()
    assert main(["--root", root, "inbox"]) == 0
    assert "inbox/ is empty" in capsys.readouterr().out

    present = _catalogue(shelf_root, "papers/present.pdf", "present")
    gone = _catalogue(shelf_root, "papers/gone.pdf", "gone")
    inbox = shelf_root / "inbox"
    (inbox / "copy.pdf").write_bytes((shelf_root / present.file).read_bytes())
    (shelf_root / gone.file).rename(inbox / "gone.pdf")
    _pdf(inbox / "A New Paper.pdf", "never seen before")
    _pdf(inbox / "rm0433-stm32h7.pdf", "a reference manual")
    before = _files(shelf_root)

    assert main(["--root", root, "inbox"]) == 0
    out = capsys.readouterr().out
    assert "restore (1)" in out and "inbox/gone.pdf  ->  papers/gone.pdf  (gone)" in out
    assert "duplicates (1)" in out and "inbox/copy.pdf  ==  present  (present at papers/present.pdf)" in out
    assert "new (2)" in out
    assert "shelf add" in out and "'A New Paper.pdf'" not in out  # the path is quoted whole
    assert "A New Paper.pdf' --id a-new-paper --type <type>" in out
    assert "rm0433-stm32h7.pdf --id rm0433 --type reference-manual" in out
    assert "dry run" in out and "--apply" in out
    assert _files(shelf_root) == before, "listing moves nothing"


# -- verify -------------------------------------------------------------------


def test_verify_reports_inbox_files_apart_from_problems(shelf_root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = str(shelf_root)
    present = _catalogue(shelf_root, "papers/present.pdf", "present")
    _pdf(shelf_root / "inbox" / "fresh.pdf", "never seen before")
    (shelf_root / "inbox" / "copy.pdf").write_bytes((shelf_root / present.file).read_bytes())

    assert main(["--root", root, "verify"]) == 0, "waiting files are not a failure"
    out = capsys.readouterr().out
    assert "ORPHAN" not in out
    assert "1 documents, 0 problem(s)" in out
    assert "2 PDF(s) waiting in inbox/ (see `shelf inbox`)" in out

    # A stray PDF outside the inbox is still an orphan.
    _pdf(shelf_root / "stray.pdf", "stray")
    assert main(["--root", root, "verify"]) == 1
    out = capsys.readouterr().out
    assert "ORPHAN   stray.pdf" in out and "inbox/fresh.pdf" not in out
    assert "1 problem(s)" in out


def test_verify_says_when_a_missing_file_is_in_the_inbox(shelf_root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = str(shelf_root)
    gone = _catalogue(shelf_root, "papers/gone.pdf", "gone")
    lost = _catalogue(shelf_root, "papers/lost.pdf", "lost")
    (shelf_root / "inbox").mkdir()
    (shelf_root / gone.file).rename(shelf_root / "inbox" / "gone.pdf")
    (shelf_root / lost.file).rename(shelf_root.parent / "lost.pdf")

    assert main(["--root", root, "verify"]) == 1, "a missing file is still a problem"
    out = capsys.readouterr().out
    assert "MISSING  gone: papers/gone.pdf (waiting in the inbox as inbox/gone.pdf; `shelf inbox --apply`" in out
    assert "MISSING  lost: papers/lost.pdf\n" in out
    assert "2 problem(s)" in out
    assert "1 PDF(s) waiting in inbox/" in out


def test_verify_without_waiting_files_prints_no_inbox_line(shelf_root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _catalogue(shelf_root, "a.pdf", "a")
    (shelf_root / "inbox").mkdir()
    assert main(["--root", str(shelf_root), "verify"]) == 0
    assert "waiting" not in capsys.readouterr().out


# -- filing on add ------------------------------------------------------------


@poppler
def test_add_files_an_inbox_document_under_its_types_folder(shelf_root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = str(shelf_root)
    assert main(["--root", root, "filing"]) == 0
    assert "no filing map" in capsys.readouterr().out
    assert main(["--root", root, "filing", "set", "paper", "papers"]) == 0
    assert main(["--root", root, "filing", "set", "user-manual", "manuals/"]) == 0
    assert main(["--root", root, "filing"]) == 0
    out = capsys.readouterr().out
    assert "paper" in out and "papers/" in out and "manuals/" in out

    inbox = shelf_root / "inbox"
    paper = _pdf(inbox / "A Paper.pdf", "a paper about bows")
    manual = _pdf(inbox / "sub" / "manual.pdf", "a manual")
    sheet = _pdf(inbox / "sheet.pdf", "a datasheet")
    content = paper.read_bytes()

    assert main(["--root", root, "add", str(paper), "--id", "a-paper", "--type", "paper"]) == 0
    out = capsys.readouterr().out
    assert "filed inbox/A Paper.pdf -> papers/A Paper.pdf" in out
    assert not paper.exists()
    assert (shelf_root / "papers" / "A Paper.pdf").read_bytes() == content
    assert Manifest.load(shelf_root / "shelf.json").get("a-paper").file == "papers/A Paper.pdf"

    # A file in a subfolder of the inbox files the same way; --filename renames it.
    assert main(["--root", root, "add", str(manual), "--id", "man", "--type", "user-manual",
                 "--filename", "Manual.pdf"]) == 0
    assert Manifest.load(shelf_root / "shelf.json").get("man").file == "manuals/Manual.pdf"

    # A type without an entry files at the root.
    assert main(["--root", root, "add", str(sheet), "--id", "sheet", "--type", "datasheet"]) == 0
    assert Manifest.load(shelf_root / "shelf.json").get("sheet").file == "sheet.pdf"
    assert (shelf_root / "sheet.pdf").is_file()

    assert list(inbox.rglob("*.pdf")) == [], "nothing stays in the inbox after a successful add"
    capsys.readouterr()
    assert main(["--root", root, "verify"]) == 0
    assert main(["--root", root, "search", "bows"]) == 0
    assert "a-paper" in capsys.readouterr().out

    assert main(["--root", root, "filing", "rm", "paper"]) == 0
    assert Manifest.load(shelf_root / "shelf.json").filing == {"user-manual": "manuals"}


@poppler
def test_add_outside_the_inbox_is_unchanged_by_the_filing_map(shelf_root: Path, sample_pdf: Path) -> None:
    root = str(shelf_root)
    assert main(["--root", root, "filing", "set", "paper", "papers"]) == 0
    # Under the root: catalogued where it is.
    here = _pdf(shelf_root / "loose" / "here.pdf", "already under the root")
    assert main(["--root", root, "add", str(here), "--id", "here", "--type", "paper"]) == 0
    # Outside the root: copied to the root, the original kept.
    assert main(["--root", root, "add", str(sample_pdf), "--id", "there", "--type", "paper"]) == 0
    m = Manifest.load(shelf_root / "shelf.json")
    assert m.get("here").file == "loose/here.pdf" and here.is_file()
    assert m.get("there").file == "sample.pdf" and sample_pdf.is_file()
    assert not (shelf_root / "papers").exists()


@poppler
def test_add_from_the_inbox_never_overwrites(shelf_root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = str(shelf_root)
    assert main(["--root", root, "filing", "set", "paper", "papers"]) == 0
    taken = _pdf(shelf_root / "papers" / "p.pdf", "the file already there")
    waiting = _pdf(shelf_root / "inbox" / "p.pdf", "the file being added")
    before = _files(shelf_root)
    manifest_before = (shelf_root / "shelf.json").read_text()
    capsys.readouterr()

    assert main(["--root", root, "add", str(waiting), "--id", "p", "--type", "paper"]) == 1
    err = capsys.readouterr().err
    assert str(waiting) in err and str(taken) in err and "already exists" in err
    assert _files(shelf_root) == before
    assert (shelf_root / "shelf.json").read_text() == manifest_before

    # An id that is taken is refused before the file moves.
    _catalogue(shelf_root, "papers/q.pdf", "q")
    other = _pdf(shelf_root / "inbox" / "other.pdf", "another paper")
    assert main(["--root", root, "add", str(other), "--id", "q", "--type", "paper"]) == 1
    assert other.is_file() and not (shelf_root / "papers" / "other.pdf").exists()

    # So is a --filename that leaves the root or stays in the inbox.
    assert main(["--root", root, "add", str(other), "--id", "o", "--type", "paper",
                 "--filename", "../../escaped.pdf"]) == 1
    assert main(["--root", root, "add", str(other), "--id", "o", "--type", "paper",
                 "--filename", "../inbox/still-here.pdf"]) == 1
    assert other.is_file() and not Manifest.load(shelf_root / "shelf.json").has("o")


def test_add_points_at_restore_for_a_missing_documents_file(shelf_root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = str(shelf_root)
    gone = _catalogue(shelf_root, "papers/gone.pdf", "gone")
    (shelf_root / "inbox").mkdir()
    waiting = shelf_root / "inbox" / "gone.pdf"
    (shelf_root / gone.file).rename(waiting)
    assert main(["--root", root, "add", str(waiting), "--id", "again", "--type", "paper"]) == 1
    err = capsys.readouterr().err
    assert "already catalogued as 'gone'" in err and "`shelf inbox --apply` restores it" in err
    assert waiting.is_file()


# -- restoring ----------------------------------------------------------------


@poppler
def test_inbox_apply_restores_and_leaves_the_rest(shelf_root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = str(shelf_root)
    present = _catalogue(shelf_root, "papers/present.pdf", "present")
    gone = _catalogue(shelf_root, "deep/er/gone.pdf", "gone")
    inbox = shelf_root / "inbox"
    inbox.mkdir()
    (inbox / "copy.pdf").write_bytes((shelf_root / present.file).read_bytes())
    (shelf_root / gone.file).rename(inbox / "renamed-on-the-way.pdf")
    (shelf_root / "deep" / "er").rmdir()
    (shelf_root / "deep").rmdir()
    _pdf(inbox / "fresh.pdf", "never seen before")
    manifest_before = (shelf_root / "shelf.json").read_text()
    contents_before = sorted(_files(shelf_root).values())

    assert main(["--root", root, "inbox"]) == 0
    capsys.readouterr()
    assert (inbox / "renamed-on-the-way.pdf").is_file(), "the dry run moves nothing"

    assert main(["--root", root, "inbox", "--apply"]) == 0
    out = capsys.readouterr().out
    assert "restored 1 file(s); 2 left in inbox/" in out
    assert "not indexed: gone; run `shelf index`" in out
    assert "fresh.pdf --id fresh --type <type>" in out
    assert sha256_file(shelf_root / gone.file) == gone.sha256
    assert sorted(p.name for p in inbox.iterdir()) == ["copy.pdf", "fresh.pdf"]
    assert (shelf_root / "shelf.json").read_text() == manifest_before, "restoring needs no catalogue change"
    assert sorted(_files(shelf_root).values()) == contents_before, "no file deleted or altered"

    assert main(["--root", root, "verify"]) == 0
    assert "2 PDF(s) waiting in inbox/" in capsys.readouterr().out
    assert main(["--root", root, "inbox", "--apply"]) == 0
    assert "restored 0 file(s); 2 left in inbox/" in capsys.readouterr().out


def test_restore_reports_a_blocked_path_and_carries_on(shelf_root: Path) -> None:
    a = _catalogue(shelf_root, "papers/a.pdf", "a")
    b = _catalogue(shelf_root, "papers/b.pdf", "b")
    inbox = shelf_root / "inbox"
    inbox.mkdir()
    (shelf_root / a.file).rename(inbox / "a.pdf")
    (shelf_root / b.file).rename(inbox / "b.pdf")
    manifest = Manifest.load(shelf_root / "shelf.json")
    waiting = scan(shelf_root, manifest)
    # Something lands on a's catalogued path between the scan and the move.
    (shelf_root / a.file).mkdir()

    done, failed = restore(shelf_root, waiting)
    assert [d.id for _, d in done] == ["b"]
    assert len(failed) == 1
    assert str(inbox / "a.pdf") in failed[0] and str(shelf_root / a.file) in failed[0]
    assert (inbox / "a.pdf").is_file() and (shelf_root / b.file).is_file()


def test_move_file_refuses_an_existing_destination(tmp_path: Path) -> None:
    src = tmp_path / "src.pdf"
    src.write_bytes(b"new")
    dest = tmp_path / "sub" / "dest.pdf"
    move_file(src, dest)
    assert dest.read_bytes() == b"new" and not src.exists()

    src.write_bytes(b"newer")
    with pytest.raises(ShelfError) as e:
        move_file(src, dest)
    assert str(src) in str(e.value) and str(dest) in str(e.value)
    assert dest.read_bytes() == b"new" and src.read_bytes() == b"newer"

    # A dangling symlink occupies the name too.
    link = tmp_path / "link.pdf"
    link.symlink_to(tmp_path / "nowhere.pdf")
    with pytest.raises(ShelfError, match="already exists"):
        move_file(src, link)
    assert link.is_symlink() and src.is_file()


def test_move_file_copies_where_hard_links_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_link(src: object, dst: object) -> None:
        raise OSError(18, "Invalid cross-device link")

    monkeypatch.setattr("shelf.inbox.os.link", no_link)
    src = tmp_path / "src.pdf"
    src.write_bytes(b"new")
    dest = tmp_path / "dest.pdf"
    move_file(src, dest)
    assert dest.read_bytes() == b"new" and not src.exists()

    src.write_bytes(b"newer")
    with pytest.raises(ShelfError, match="already exists"):
        move_file(src, dest)
    assert dest.read_bytes() == b"new" and src.read_bytes() == b"newer"


# -- ingest and the inbox folder name -----------------------------------------


@poppler
def test_whole_root_ingest_leaves_the_inbox_alone(shelf_root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = str(shelf_root)
    gone = _catalogue(shelf_root, "papers/gone.pdf", "gone")
    inbox = shelf_root / "inbox"
    inbox.mkdir()
    (shelf_root / gone.file).rename(inbox / "gone.pdf")
    _pdf(inbox / "fresh.pdf", "never seen before")

    assert main(["--root", root, "ingest", "--apply"]) == 0
    out = capsys.readouterr().out
    assert "nothing to ingest" in out and "2 PDF(s) waiting in inbox/" in out
    m = Manifest.load(shelf_root / "shelf.json")
    assert [d.id for d in m.documents] == ["gone"] and m.get("gone").file == "papers/gone.pdf"

    # A path given explicitly is scanned as before.
    assert main(["--root", root, "ingest", str(inbox)]) == 0
    out = capsys.readouterr().out
    assert "relocated (1)" in out and "new (1)" in out


def test_cli_inbox_dir_records_the_folder_name(shelf_root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = str(shelf_root)
    _pdf(shelf_root / "incoming" / "x.pdf", "x")
    assert main(["--root", root, "verify"]) == 1
    assert "ORPHAN   incoming/x.pdf" in capsys.readouterr().out

    assert main(["--root", root, "inbox", "--dir", "incoming"]) == 0
    assert Manifest.load(shelf_root / "shelf.json").inbox == "incoming"
    assert main(["--root", root, "verify"]) == 0
    assert "1 PDF(s) waiting in incoming/" in capsys.readouterr().out

    assert main(["--root", root, "inbox", "--dir", "a/b"]) == 1
    assert "inbox must name a folder" in capsys.readouterr().err
    assert Manifest.load(shelf_root / "shelf.json").inbox == "incoming"
