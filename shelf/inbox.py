"""The inbox: a folder under the root where PDFs wait to be catalogued.

A PDF dropped there is not part of the corpus yet, so ``shelf verify`` does
not call it an orphan and a whole-root ``shelf ingest`` leaves it alone.
``shelf inbox`` sorts what is waiting the way the ingest dry run does, by
content hash against the catalogue, and ``shelf add`` files a document it
takes from there under the folder recorded for its type.

Nothing here deletes a file, and no move replaces an existing one.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from shelf import ShelfError
from shelf.ingest import Candidate, find_pdfs, guess_id, guess_parts, guess_type, unique_id
from shelf.manifest import Document, Manifest
from shelf.pdf import PdfInfo, pdf_info, sha256_file


@dataclass
class Duplicate:
    file: str  # relative to root, posix
    doc: Document | None = None  # the catalogued document with the same content
    present: bool = False  # whether that document's own file is on disk
    twin: str = ""  # with no catalogued match: the earlier waiting file with the same content


@dataclass
class Waiting:
    new: list[str] = field(default_factory=list)  # relative paths, catalogued nowhere
    # (relative path, document): the content of a catalogued document whose
    # own file is missing. Moving it to the catalogued path restores the document.
    restore: list[tuple[str, Document]] = field(default_factory=list)
    duplicates: list[Duplicate] = field(default_factory=list)
    # Documents whose catalogued path is inside the inbox: catalogued in place.
    catalogued: list[Document] = field(default_factory=list)

    @property
    def pending(self) -> int:
        """Files in the inbox that the catalogue does not point at."""
        return len(self.new) + len(self.restore) + len(self.duplicates)

    def is_empty(self) -> bool:
        return not (self.pending or self.catalogued)


def inbox_dir(root: Path, manifest: Manifest) -> Path:
    return root / manifest.inbox


def contains(root: Path, manifest: Manifest, path: Path) -> bool:
    """Whether ``path`` lies inside the inbox, at any depth."""
    return path.resolve().is_relative_to(inbox_dir(root, manifest).resolve())


def filing_dir(root: Path, manifest: Manifest, doc_type: str) -> Path:
    """The folder a document of ``doc_type`` is filed under: its entry in the
    manifest's filing map, or the root when the type has none."""
    return root / manifest.filing.get(doc_type, "")


def scan(root: Path, manifest: Manifest) -> Waiting:
    """Classify every PDF in the inbox by content hash against the catalogue.

    Reads the files only to hash them, so it needs no poppler.
    """
    waiting = Waiting()
    folder = inbox_dir(root, manifest)
    if not folder.is_dir():
        return waiting
    by_sha = {d.sha256: d for d in manifest.documents if d.sha256}
    by_file = {d.file: d for d in manifest.documents}
    restoring: set[str] = set()  # ids a file earlier in this scan restores
    first_new: dict[str, str] = {}  # sha -> the first new file with that content

    for pdf in find_pdfs(root, [folder]):
        rel = pdf.relative_to(root).as_posix()
        if rel in by_file:
            waiting.catalogued.append(by_file[rel])
            continue
        sha = sha256_file(pdf)
        doc = by_sha.get(sha)
        if doc is None:
            if sha in first_new:
                waiting.duplicates.append(Duplicate(rel, twin=first_new[sha]))
            else:
                first_new[sha] = rel
                waiting.new.append(rel)
        elif (root / doc.file).is_file():
            waiting.duplicates.append(Duplicate(rel, doc=doc, present=True))
        elif doc.id in restoring:
            waiting.duplicates.append(Duplicate(rel, doc=doc, present=False))
        else:
            restoring.add(doc.id)
            waiting.restore.append((rel, doc))
    return waiting


def suggest(root: Path, manifest: Manifest, new: list[str]) -> list[Candidate]:
    """Guess an id and a type for each new file, as ``shelf ingest`` would.

    A starting point for the ``shelf add`` command line, not a record. A file
    pdfinfo cannot read is guessed from its name alone, so one bad download
    does not stop the listing.
    """
    taken = {d.id for d in manifest.documents}
    out: list[Candidate] = []
    for rel in new:
        try:
            info = pdf_info(root / rel)
        except ShelfError:
            info = PdfInfo(title="", pages=0)
        doc_id = unique_id(guess_id(rel, info.title), taken)
        taken.add(doc_id)
        out.append(Candidate(
            file=rel, sha256="", pages=info.pages, title=info.title, id=doc_id,
            type=guess_type(rel, info.title), parts=guess_parts(rel, info.title),
        ))
    return out


def move_file(src: Path, dest: Path) -> None:
    """Move ``src`` to ``dest``, creating parent folders.

    Raises if anything already exists at ``dest``; an existing file is never
    replaced.
    """
    clash = ShelfError(f"cannot move {src} to {dest}: {dest} already exists")
    if os.path.lexists(dest):
        raise clash
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        # A hard link fails, where a rename would replace, if the destination
        # appeared since the check.
        os.link(src, dest)
    except FileExistsError:
        raise clash from None
    except OSError:
        # No hard links here (another filesystem, FAT): copy into a file that
        # must not exist yet.
        try:
            fout = dest.open("xb")
        except FileExistsError:
            raise clash from None
        try:
            with fout, src.open("rb") as fin:
                shutil.copyfileobj(fin, fout)
            shutil.copystat(src, dest)
        except BaseException:
            dest.unlink(missing_ok=True)  # the partial copy this call created
            raise
    src.unlink()


def restore(root: Path, waiting: Waiting) -> tuple[list[tuple[str, Document]], list[str]]:
    """Move each restorable file to its document's catalogued path.

    The catalogue is not changed: the record already names that path and that
    hash. Returns the moves made and a message for each one that failed.
    """
    done: list[tuple[str, Document]] = []
    failed: list[str] = []
    for rel, doc in waiting.restore:
        try:
            move_file(root / rel, root / doc.file)
        except (ShelfError, OSError) as e:
            failed.append(f"{doc.id}: {e}")
            continue
        done.append((rel, doc))
    return done, failed
