"""Einlesen: Ordner durchgehen, neue und geänderte Dateien verarbeiten.

- Fortsetzbar: jede Datei wird einzeln abgeschlossen; nach Abbruch geht es beim
  nächsten Start mit der nächsten offenen Datei weiter.
- Originale werden nur gelesen.
- Ist der Ordner (z. B. die SSD) nicht erreichbar, wird nichts als gelöscht markiert.
  Verschwindet er mitten im Lauf, wird angehalten; die offenen Dateien bleiben offen.
- Verschobene oder doppelte Dateien werden am Inhalt (SHA-256) erkannt und nicht neu erkannt (OCR).
  Der alte Eintrag einer umbenannten oder verschobenen Datei wird danach entfernt (prune_renamed).
- E-Mail-Anhänge, deren Inhalt schon als Datei oder als Anhang einer anderen Mail eingelesen ist, werden
  ebenfalls nicht neu erkannt: der Hauptprozess sucht ihre Seiten vorab (_known_pages).
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import sqlite3
import stat
import time
import unicodedata
import weakref
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from multiprocessing.context import SpawnContext, SpawnProcess
from pathlib import Path
from typing import IO, Callable

from . import db as dbm
from .extract import (IMAGE_EXT, MAIL_EXT, NOTE_PREFIX, PDF_EXT, WORD_EXT, Extracted, ExtractError, MailInfo, PageText,
                      PartInfo, extract_full, extract_with_notes)

IGNORED_NAMES = {"$RECYCLE.BIN", "System Volume Information", "__MACOSX", "Thumbs.db", "desktop.ini", "Icon\r"}
MAX_ATTEMPTS = 3
MISSING_SAFETY_RATIO = 0.5   # mehr als die Hälfte verschwunden? -> vermutlich falscher/leerer Ordner
PERMANENT_ERRORS = ("PDF ist passwortgeschützt", "Word-Datei ist passwortgeschützt")   # Wiederholen hilft nicht
MOVED_SAMPLE = 50            # Stichprobe, um einen umgezogenen Ordner (umbenannte SSD) zu erkennen …
MOVED_MIN_RATIO = 0.8        # … so viel davon muss am neuen Ort liegen
BUMP_EVERY_FILES = 50        # laufende Suchserver sehen Neues spätestens nach so vielen Dateien …
BUMP_EVERY_SECONDS = 60      # … oder so vielen Sekunden
MAX_TASKS_PER_WORKER = 50    # Arbeitsprozess danach neu starten (gibt Speicher von Vision/pdfium sicher frei)
STALL_TIMEOUT = 600          # Sekunden ohne fertige Seite -> Datei hängt (pdfium/Vision), Arbeitsprozess wird beendet
STALL_TIMEOUT_RETRY = 120    # zweiter Versuch einer hängenden Datei, allein: so lange dauert keine einzelne Seite
OCR_PROBE_TIMEOUT = 300      # Sekunden für die Probe der Texterkennung in einem Arbeitsprozess
OCR_PROBE_ATTEMPTS = 3       # so oft darf die Probe nacheinander scheitern, dann gilt sie als ausgefallen
PROBE_SUFFIX = ".probe"      # Markierung: dieser Arbeitsprozess probiert gerade die Texterkennung aus
SETTLE_SECONDS = 30          # gerade erst geschriebene Dateien (laufendes Kopieren) erst beim nächsten Lauf vergleichen
COMPARE_CHUNK = 500          # so viele Dateien mit neuer Änderungskennung am Stück vergleichen
SF_DATALESS = 0x40000000     # macOS: Inhalt liegt nur in der Cloud – nicht zum Vergleichen herunterladen
HANG_LOG = "zeitlimit.log"   # Stapelspuren hängender Dateien, neben der Index-Datei (zur Fehlersuche)
ROOT_LOST_MSG = ("Ordner nicht mehr erreichbar (SSD getrennt?) – Einlesen angehalten. "
                 "Nach dem Anschließen erneut starten.")
_INDEX_LOCKS = weakref.WeakValueDictionary()


def _ignored(name: str) -> bool:
    return name.startswith((".", "~$")) or name in IGNORED_NAMES


def kind_for(ext: str) -> str:
    if ext in PDF_EXT:
        return "pdf"
    if ext in IMAGE_EXT:
        return "image"
    if ext in MAIL_EXT:
        return "mail"
    if ext in WORD_EXT:
        return "word"
    return "unsupported"


def _is_mail(r) -> bool:
    return os.path.splitext(r["relpath"])[1].lower() in MAIL_EXT


# --- eingelesene Ordner ------------------------------------------------------------------

def normalize_root(path: str | Path) -> str:
    """Einheitliche Schreibweise: ~ und Symlinks aufgelöst (/tmp -> /private/tmp), Unicode NFC."""
    return unicodedata.normalize("NFC", os.path.realpath(os.path.expanduser(str(path))))


def _ident(path: str) -> tuple[int, int] | None:
    try:
        s = os.stat(path)
    except OSError:
        return None
    return (s.st_dev, s.st_ino) if stat.S_ISDIR(s.st_mode) else None


def _ancestors(path: str) -> set[tuple[int, int]]:
    """Dateikennungen aller Elternordner (ohne den Ordner selbst)."""
    out = set()
    path = os.path.realpath(path)
    while (parent := os.path.dirname(path)) != path:
        path = parent
        if i := _ident(path):
            out.add(i)
    return out


def _relation(new: str, old: str) -> str | None:
    """Lage von Ordner `new` zu `old`: 'same', 'inside' (new liegt in old), 'contains' oder None."""
    a, b = _ident(new), _ident(old)
    if a and b:   # beide erreichbar: Dateikennung zählt (Groß/Klein, NFC/NFD, Symlinks egal)
        if a == b:
            return "same"
        if b in _ancestors(new):
            return "inside"
        if a in _ancestors(old):
            return "contains"
        return None
    new, old = normalize_root(new).rstrip("/"), normalize_root(old).rstrip("/")
    if new == old:
        return "same"
    if new.startswith(old + "/"):
        return "inside"
    if old.startswith(new + "/"):
        return "contains"
    return None


def _conflict(con, p: str, exclude_id: int | None = None):
    """(Zeile, Lage) des eingetragenen Ordners, der p entspricht oder sich damit überschneidet."""
    found = None, None
    for r in con.execute("SELECT id, path FROM roots ORDER BY id").fetchall():
        if r["id"] == exclude_id:
            continue
        rel = _relation(p, r["path"])
        if rel == "same":
            return r, rel
        if rel and found[0] is None:
            found = r, rel
    return found


def find_root_conflict(con, path: str | Path, exclude_id: int | None = None) -> str | None:
    """Meldung, wenn der Ordner schon eingetragen ist oder sich mit einem eingetragenen überschneidet."""
    r, rel = _conflict(con, normalize_root(path), exclude_id)
    if rel == "same":
        return f"Dieser Ordner ist bereits eingetragen (Ordner {r['id']}: {r['path']})."
    if rel:
        return f"Überschneidet sich mit bereits eingelesenem Ordner {r['id']}: {r['path']}"
    return None


def _moved_root(con, p: str, log: Callable[[str], None] = print):
    """Nicht erreichbarer Ordner, dessen Dateien jetzt unter p liegen (z. B. SSD als 'SSD 1' eingehängt)?

    Geprüft wird am Inhalt (SHA-256 einer Stichprobe), nicht nur an Name und Größe – sonst würde ein
    fremder Ordner mit gleich benannten Dateien fälschlich die alten Suchtexte erben. Passen mehrere
    Ordner, wird nichts automatisch umgezogen.
    """
    matches = []
    for r in con.execute("SELECT id, path FROM roots ORDER BY id").fetchall():
        if os.path.isdir(r["path"]):
            continue
        sample = con.execute("SELECT relpath, size, sha256 FROM files WHERE root_id = ? AND status = 'done'"
                             " AND sha256 IS NOT NULL ORDER BY random() LIMIT ?", (r["id"], MOVED_SAMPLE)).fetchall()
        if not sample:
            continue
        same_name = same_content = 0
        for f in sample:
            full = os.path.join(p, f["relpath"])
            try:
                if os.stat(full).st_size != f["size"]:
                    continue
                same_name += 1
                same_content += sha256_file(full) == f["sha256"]
            except OSError:
                pass
        if same_content >= MOVED_MIN_RATIO * len(sample):
            matches.append(r)
        elif same_name >= MOVED_MIN_RATIO * len(sample):
            log(f"Hinweis: {p} hat dieselben Dateinamen wie der nicht verbundene Ordner {r['id']} ({r['path']}), "
                "aber anderen Inhalt – wird als eigener Ordner eingelesen.")
    if len(matches) > 1:
        log(f"Hinweis: {p} passt zu mehreren nicht verbundenen Ordnern ({', '.join(str(m['id']) for m in matches)}) – "
            "nicht automatisch umgezogen. Von Hand: belegsuche ordner umziehen ID NEUER_PFAD")
        return None
    return matches[0] if matches else None


def add_root(con, path: str | Path, log: Callable[[str], None] = print) -> int:
    """Ordner eintragen. Ist er schon eingetragen (auch unter anderer Schreibweise), dessen ID."""
    p = normalize_root(path)
    if not os.path.isdir(p):
        raise SystemExit(f"Ordner nicht gefunden: {p}")
    r, rel = _conflict(con, p)
    if rel == "same":
        return r["id"]
    if rel:
        raise SystemExit(f"Überschneidet sich mit bereits eingelesenem Ordner {r['id']}: {r['path']}")
    old = _moved_root(con, p, log)
    if old is not None:
        con.execute("UPDATE roots SET path = ? WHERE id = ?", (p, old["id"]))
        con.commit()
        log(f"Ordner {old['id']} ist offenbar umgezogen (umbenannte SSD?): {old['path']} → {p}. "
            "Bereits eingelesene Dateien werden übernommen.")
        return old["id"]
    cur = con.execute("INSERT INTO roots(id, path, added_at) VALUES ("
                      "(SELECT CAST(value AS INTEGER)+1 FROM meta WHERE key='root_id_highwater'), ?, ?)",
                      (p, time.time()))
    con.commit()
    return cur.lastrowid


def move_root(con, root_id: int, new_path: str | Path) -> str | None:
    """Eingetragenen Ordner auf einen neuen Ort umstellen. None = erledigt, sonst Fehlermeldung."""
    if con.execute("SELECT 1 FROM roots WHERE id = ?", (root_id,)).fetchone() is None:
        return f"Unbekannte Ordner-ID {root_id} (siehe: belegsuche ordner)."
    p = normalize_root(new_path)
    if not os.path.isdir(p):
        return f"Ordner nicht gefunden: {p}"
    msg = find_root_conflict(con, p, exclude_id=root_id)
    if msg:
        return msg
    try:
        con.execute("UPDATE roots SET path = ? WHERE id = ?", (p, root_id))
        con.commit()
    except sqlite3.IntegrityError:
        con.rollback()
        return f"Dieser Ordner ist bereits eingetragen: {p}"
    return None


def acquire_lock(db_path: str | Path, *, roots=()) -> IO:
    """Sperre gegen zwei gleichzeitige Einlese-Läufe auf denselben Index.

    Die Sperrdatei hängt an der Datenbankdatei selbst (Gerät + Inode) und liegt in einem gemeinsamen
    Ordner – ein Symlink, ein anders geschriebener Pfad oder ein harter Link in einem anderen Ordner
    teilen sich dieselbe Sperre. Das zurückgegebene Handle offen halten, solange eingelesen wird.
    """
    import fcntl
    import tempfile
    lock_dir = Path(tempfile.gettempdir()) / "belegsuche-sperren"
    for root in roots:
        if dbm.path_inside(lock_dir, root):
            raise SystemExit(f"Der Temp-Ordner für die Indexsperre ({lock_dir}) liegt im eingelesenen Ordner "
                             f"{root}. TMPDIR auf einen anderen Ordner setzen.")
    p = Path(db_path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    real = Path(os.path.realpath(p))
    try:
        fd = os.open(real, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass                             # bestehende Dateien nicht einmal per touch verändern
    else:
        os.close(fd)                     # leere Datei ist für SQLite eine gültige neue Datenbank
    st = os.stat(real)
    lock_dir.mkdir(exist_ok=True)
    f = open(lock_dir / f"{st.st_dev}-{st.st_ino}.lock", "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        f.close()
        if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            raise SystemExit("Einlesen läuft bereits (anderes Fenster?).") from e
        raise SystemExit(f"Sperre für den Index konnte nicht gesetzt werden: {e}") from e
    _INDEX_LOCKS[(st.st_dev, st.st_ino)] = f
    return f


@contextmanager
def _processing_lock(con, root_ids: list[int] | None):
    """Eigener neuer Aktivitätsmarker; die bestehende CLI-Startsperre bleibt unverändert."""
    import fcntl
    import tempfile
    handle = None
    marker = None
    try:
        row = con.execute("PRAGMA database_list").fetchone()
        st = os.stat(row[2])
        handle = _INDEX_LOCKS.get((st.st_dev, st.st_ino))
        if handle is not None and handle.closed:
            handle = None
        if handle is not None:
            # Nur neue Dateien öffnen; niemals Inhalt einer vorgefundenen Lockdatei überschreiben.
            # Der Ordner wurde bereits durch acquire_lock außerhalb der eingelesenen Wurzeln gewählt.
            marker = tempfile.NamedTemporaryFile(mode="w+", encoding="utf-8", suffix=".active",
                                                prefix=f"{st.st_dev}-{st.st_ino}-", dir=Path(handle.name).parent)
            fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
            json.dump({"format": "belegsuche-index-activity-v1", "pid": os.getpid(),
                       "root_ids": root_ids}, marker)
            marker.flush()
    except OSError:
        # Eine fehlende Anzeigeinformation darf das Einlesen nicht verändern.
        if marker is not None:
            with suppress(OSError):
                marker.close()
            marker = None
    try:
        yield
    finally:
        if marker is not None:
            with suppress(OSError):
                marker.close()


# --- Ordner durchgehen -------------------------------------------------------------------

@dataclass
class ScanStats:
    root: str
    online: bool = True
    seen: int = 0
    new: int = 0
    changed: int = 0
    restored: int = 0
    missing: int = 0             # beim Durchgehen nicht mehr gefunden …
    missing_held_back: int = 0
    renamed: int = 0             # … davon (oder von früher) nach dem Verarbeiten als umbenannt/verschoben erkannt
    unsupported: int = 0
    reactivated: int = 0         # bisher „nicht unterstützt“, jetzt lesbar (E-Mail, Word) -> wieder offen
    rechecked: int = 0           # gleiche Größe und Zeit, aber neue Änderungskennung -> Inhalt verglichen
    unsettled: int = 0           # … gerade erst geschrieben, wird beim nächsten Lauf verglichen
    dir_errors: list[str] = field(default_factory=list)
    # Einträge, über deren Datei dieser Durchgang nichts Sicheres weiß (zurückgehalten, Ordner oder Datei nicht
    # lesbar): sie bleiben, wie sie sind, und werden auch nicht verarbeitet
    _protected_ids: set[int] = field(default_factory=set, repr=False)


def _delete_fts_for_file(con, file_id: int) -> None:
    dbm.delete_search_rows(con, file_id)


# Hinweise (z. B. "nur die ersten 1000 Seiten") bleiben stehen, bis die Datei neu eingelesen ist
_KEEP_NOTE = f"error=CASE WHEN error LIKE '{NOTE_PREFIX}%' THEN error END"


def _change_mark(s: os.stat_result) -> int:
    """Änderungskennung einer Datei: ctime setzt das System selbst, sie lässt sich beim Kopieren nicht mitnehmen. Auf
    exFAT und FAT ist sie nur die Änderungszeit, dort unterscheidet der Anlagezeitpunkt eine neue Kopie."""
    return s.st_ctime_ns + int(getattr(s, "st_birthtime", 0) * 1e9)


def _file_key(s: os.stat_result) -> str:
    """Kennung der Datei im Dateisystem; bleibt beim Umbenennen und Verschieben auf demselben Laufwerk gleich."""
    return f"{s.st_dev}:{s.st_ino}"


def _dataless(s: os.stat_result) -> bool:
    return bool(getattr(s, "st_flags", 0) & SF_DATALESS)


def _fold(relpath: str) -> str:
    """Gleichwertige Schreibweisen eines Pfads (Groß/Klein, zerlegte Umlaute) auf eine Form bringen."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", relpath).casefold())


def _reopen(con, row, rel: str, kind: str, s: os.stat_result, now: float, keep_note: bool = True) -> None:
    """Bekannte Datei wieder als offen markieren (wieder da, geändert, jetzt unterstützt)."""
    con.execute("UPDATE files SET kind=?, size=?, mtime=?, change_mark=?, file_key=?, status='pending', attempts=0,"
                f" failed_sha=NULL, {_KEEP_NOTE if keep_note else 'error=NULL'}, seen_at=? WHERE id=?",
                (kind, s.st_size, s.st_mtime, _change_mark(s), _file_key(s), now, row["id"]))
    if row["status"] == "error":
        _restore_search_rows(con, row["id"], rel)


def _restore_search_rows(con, file_id: int, relpath: str) -> None:
    """Offene Dateien gelten mit ihrem bisherigen Text als durchsuchbar; ein Fehler hatte die Suchzeilen entfernt."""
    if _has_pages(con, file_id):
        dbm.index_file_text(con, file_id, relpath)
        dbm.bump_generation(con)


def _compare_content(con, rows: list[tuple], st_: ScanStats, now: float) -> None:
    """Dateien mit gleicher Größe und Änderungszeit, aber neuer (oder noch nicht gemerkter) Änderungskennung: neu
    kopiert oder nur angefasst (geöffnet, umbenannt, Etikett)? Entscheidet der Inhalt: fertige Dateien werden nur
    neu gelesen, fehlerhafte nur erneut versucht, wenn er ein anderer ist. Im Zweifel beim nächsten Abgleich."""
    for row, rel, full, kind, s in rows:
        known = row["sha256"] if row["status"] == "done" else row["failed_sha"]
        try:
            if _dataless(os.lstat(full)):
                continue                    # inzwischen in die Cloud ausgelagert
            same = known is not None and sha256_file(full) == known
            if _file_signature(os.lstat(full)) != _file_signature(s):
                continue
        except OSError as e:
            st_.dir_errors.append(f"{full}: {e.strerror}")
            continue
        st_.rechecked += 1
        if same:
            con.execute("UPDATE files SET change_mark=?, file_key=? WHERE id=?", (_change_mark(s), _file_key(s), row["id"]))
        else:
            _reopen(con, row, rel, kind, s, now)
            st_.changed += 1
    rows.clear()
    con.commit()


def scan_root(con, root_id: int, root_path: str, confirm_missing: bool = False,
              log: Callable[[str], None] = print) -> ScanStats:
    st_ = ScanStats(root_path)
    if not os.path.isdir(root_path):
        st_.online = False
        log(f"Ordner nicht erreichbar, übersprungen (nichts geändert): {root_path}")
        return st_
    now = time.time()
    known = {r["relpath"]: r for r in con.execute(
        "SELECT id, relpath, size, mtime, change_mark, file_key, status, sha256, failed_sha, held_id FROM files"
        " WHERE root_id = ?", (root_id,))}
    # Höchste Dateinummer vor diesem Durchgang – nach einem Abbruch die vor dem abgebrochenen: was er schon angelegt
    # hat, zählt bei der Löschsicherung nicht zum bisherigen Bestand
    base_key, renamed_key = f"scan_base:{root_id}", f"held_renamed:{root_id}"
    last_id = int(dbm.get_meta(con, base_key) or dbm.get_meta(con, "file_id_highwater", "0"))
    dbm.set_meta(con, base_key, str(last_id))
    con.commit()
    seen: set[str] = set()
    error_dirs: list[str] = []
    recheck: list[tuple] = []
    next_notice = 2000

    def onerror(err: OSError):
        error_dirs.append(os.path.relpath(err.filename, root_path) if err.filename else "?")
        st_.dir_errors.append(f"{err.filename}: {err.strerror}")

    batch = 0
    for dirpath, dirnames, filenames in os.walk(root_path, onerror=onerror, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not _ignored(d))
        for name in sorted(filenames):
            if _ignored(name):
                continue
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root_path)
            try:
                s = os.stat(full, follow_symlinks=False)
            except OSError as e:
                st_.dir_errors.append(f"{full}: {e.strerror}")
                # Ein aufgelisteter, vorübergehend nicht lesbarer Eintrag ist kein Löschungsnachweis.
                seen.add(rel)
                error_dirs.append(rel)       # es kann auch ein Ordner sein, den os.walk nicht als solchen erkannte
                continue
            if stat.S_ISDIR(s.st_mode):      # os.walk konnte den Eintrag nicht bestimmen und ging nicht hinein
                st_.dir_errors.append(f"{full}: Ordner konnte nicht durchgegangen werden")
                error_dirs.append(rel)
                continue
            if not stat.S_ISREG(s.st_mode):
                continue
            seen.add(rel)
            st_.seen += 1
            ext = os.path.splitext(name)[1].lower()
            kind = kind_for(ext)
            row = known.get(rel)
            if row is None:
                status = "pending" if kind != "unsupported" else "skipped"
                con.execute(
                    "INSERT INTO files(id, root_id, relpath, ext, kind, size, mtime, change_mark, file_key, status, error,"
                    " seen_at) VALUES ((SELECT CAST(value AS INTEGER)+1 FROM meta WHERE key='file_id_highwater'),"
                    " ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (root_id, rel, ext, kind, s.st_size, s.st_mtime, _change_mark(s), _file_key(s), status,
                     "Dateityp nicht unterstützt" if kind == "unsupported" else None, now))
                if kind == "unsupported":
                    st_.unsupported += 1
                else:
                    st_.new += 1
            else:
                changed = row["size"] != s.st_size or row["mtime"] != s.st_mtime
                # Beim erneuten Kopieren bleiben Größe und Änderungszeit oft gleich. Nur in der Cloud liegende Dateien
                # nicht zum Vergleichen laden.
                touched = (row["change_mark"] != _change_mark(s) and row["status"] in ("done", "error")
                           and not _dataless(s))
                if kind == "unsupported":
                    con.execute("UPDATE files SET size=?, mtime=?, change_mark=?, file_key=?, status='skipped', seen_at=?"
                                " WHERE id=?",
                                (s.st_size, s.st_mtime, _change_mark(s), _file_key(s), now, row["id"]))
                    st_.unsupported += 1
                elif row["status"] == "skipped":
                    # früher nicht unterstützt (E-Mail, Word), jetzt lesbar: auch unverändert wieder einlesen
                    _reopen(con, row, rel, kind, s, now, keep_note=False)
                    st_.reactivated += 1
                elif row["status"] == "missing":
                    _reopen(con, row, rel, kind, s, now)
                    st_.restored += 1
                elif changed:
                    _reopen(con, row, rel, kind, s, now)
                    st_.changed += 1
                elif touched:
                    con.execute("UPDATE files SET seen_at=? WHERE id=?", (now, row["id"]))
                    if 0 <= time.time_ns() - max(s.st_ctime_ns, int(getattr(s, "st_birthtime", 0) * 1e9)) \
                            < SETTLE_SECONDS * 1e9:
                        st_.unsettled += 1
                    else:
                        recheck.append((row, rel, full, kind, s))
                elif row["status"] in ("pending", "processing") and row["change_mark"] not in (None, _change_mark(s)):
                    # ausgetauscht oder angefasst, seit der letzte Versuch begann: frühere Abstürze zählen nicht weiter
                    _reopen(con, row, rel, kind, s, now)
                else:
                    con.execute("UPDATE files SET change_mark=coalesce(?, change_mark), file_key=?, seen_at=? WHERE id=?",
                                (None if row["status"] in ("done", "error") else _change_mark(s), _file_key(s), now,
                                 row["id"]))
                if row["held_id"] is not None:
                    con.execute("UPDATE files SET held_id=NULL WHERE id=?", (row["id"],))
                if len(recheck) >= COMPARE_CHUNK:
                    _compare_content(con, recheck, st_, now)
                    if st_.rechecked >= next_notice:
                        log(f"   {st_.rechecked} Dateien mit neuer Änderungskennung am Inhalt verglichen …")
                        next_notice += 10000
            batch += 1
            if batch % 2000 == 0:
                con.commit()
    con.commit()
    _compare_content(con, recheck, st_, now)

    gone = [r for rel, r in known.items() if rel not in seen and r["status"] != "missing"]
    # Was sich nicht prüfen ließ (auch unter einer anderen Schreibweise), gilt nicht als verschwunden und wird auch
    # nicht verarbeitet
    if error_dirs:
        whole = "." in error_dirs or "?" in error_dirs
        paths = {_fold(d) for d in error_dirs}
        prefixes = tuple(d.rstrip("/") + "/" for d in paths)
        st_._protected_ids.update(
            r["id"] for rel, r in known.items()
            if (whole and rel not in seen) or (f := _fold(rel)) in paths or f.startswith(prefixes))
        gone = [r for r in gone if r["id"] not in st_._protected_ids]
    # Schon zurückgehalten: Maßstab bleibt der damalige Bestand. Seitdem Dazugekommenes zählt nicht mit (sonst höbe
    # schon der zweite Lauf die Löschsicherung auf), nachweislich Umbenanntes gilt als vorhanden.
    held = [r for r in gone if r["held_id"] is not None]
    base = min([last_id, *(r["held_id"] for r in held)])
    total = sum(1 for r in known.values() if r["status"] != "missing")
    checked = [r for r in known.values() if r["status"] != "missing" and r["id"] not in st_._protected_ids]
    old = sum(1 for r in checked if r["id"] <= base) + (int(dbm.get_meta(con, renamed_key) or 0) if held else 0)
    old_gone = sum(1 for r in gone if r["id"] <= base)
    too_many = total >= 20 and (len(gone) > MISSING_SAFETY_RATIO * len(checked)
                                or old_gone > MISSING_SAFETY_RATIO * old)
    if gone and st_.seen == 0 and not confirm_missing:
        # Ordner ist da, aber leer: typischer leerer Einhängepunkt einer nicht angeschlossenen SSD
        st_.missing_held_back = len(gone)
        st_._protected_ids.update(r["id"] for r in gone)
        log(f"Achtung: {root_path} ist leer, bekannt sind {total} Dateien – vermutlich ist die SSD nicht richtig "
            "angeschlossen. Nichts wurde als gelöscht markiert. Falls der Ordner wirklich geleert wurde: "
            "erneut mit --fehlende-bestaetigen starten.")
        gone = []
    if gone and too_many and not confirm_missing:
        st_.missing_held_back = len(gone)
        st_._protected_ids.update(r["id"] for r in gone)
        # über Läufe hinweg nur Einträge mit Text, der sonst verloren ginge – alle anderen ließen sich auch nie zuordnen
        con.executemany("UPDATE files SET held_id=coalesce(held_id, ?) WHERE id=?",
                        [(last_id, r["id"]) for r in gone
                         if r["sha256"] is not None and r["status"] in dbm.SEARCHABLE_STATUS])
        log(f"Achtung: {len(gone)} von {total} bekannten Dateien fehlen in {root_path}. "
            "Das sieht nach einem falschen oder unvollständigen Ordner aus – nichts wurde als gelöscht markiert. "
            "Falls die Dateien wirklich weg sind: erneut mit --fehlende-bestaetigen starten.")
        gone = []
    if held and gone and not confirm_missing:
        # wieder die Mehrheit da: was nur umbenannt ist, wartet weiter, bis es unter dem neuen Namen eingelesen ist
        here = {k for (k,) in con.execute("SELECT file_key FROM files WHERE root_id=? AND seen_at=?", (root_id, now))}
        moved = {r["id"] for r in held if r["file_key"] is not None and r["file_key"] in here}
        st_._protected_ids.update(moved)
        gone = [r for r in gone if r["id"] not in moved]
        if moved:
            log(f"   {len(moved)} umbenannte Datei(en) warten darauf, unter dem neuen Namen eingelesen zu werden")
    if not held:
        con.execute("DELETE FROM meta WHERE key=?", (renamed_key,))
    con.execute("DELETE FROM meta WHERE key=?", (base_key,))
    for r in gone:
        _delete_fts_for_file(con, r["id"])
        con.execute("UPDATE files SET status='missing', held_id=NULL WHERE id=?", (r["id"],))
    st_.missing = len(gone)
    if gone:
        dbm.bump_generation(con)
    con.commit()
    return st_


# --- Dateien verarbeiten -----------------------------------------------------------------

def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _nfc(s: str | None) -> str | None:
    return unicodedata.normalize("NFC", s) if s else s


def _write_pages(con, file_id: int, relpath: str, res: Extracted | list[PageText]) -> None:
    """Seiten, bei E-Mails auch Teile und Mailkopf, einer Datei ersetzen und den Suchindex neu schreiben."""
    if not isinstance(res, Extracted):
        res = Extracted(res)
    _delete_fts_for_file(con, file_id)
    con.execute("DELETE FROM pages WHERE file_id = ?", (file_id,))
    con.execute("DELETE FROM parts WHERE file_id = ?", (file_id,))
    con.execute("DELETE FROM mails WHERE file_id = ?", (file_id,))
    for p in res.pages:
        text = unicodedata.normalize("NFC", p.text)   # zerlegte Umlaute (u + ¨) aus PDF-Textebenen zusammenfügen
        con.execute("INSERT INTO pages(file_id, page_no, text, source, ocr_conf) VALUES (?, ?, ?, ?, ?)",
                    (file_id, p.page_no, text, p.source, p.ocr_conf))
    for t in res.parts:
        # Platzhalter: note ist der Pfad der Datei so wie auf der Platte (wie files.relpath), nicht umgeformt
        note = t.note if t.kind == "link" else _nfc(t.note)
        con.execute("INSERT INTO parts(file_id, part_no, first_page, n_pages, kind, name, mime, size, sha256,"
                    " mime_path, note, retryable, content_revision) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (file_id, t.part_no, t.first_page, t.n_pages, t.kind, _nfc(t.name), t.mime, t.size, t.sha256,
                     t.mime_path, note, int(t.retryable), int(dbm.INDEX_FORMAT)))
    if res.mail is not None:
        m = res.mail
        con.execute("INSERT INTO mails(file_id, subject, sender, recipients, sent_at, message_id)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (file_id, _nfc(m.subject), _nfc(m.sender), _nfc(m.recipients), m.sent_at, m.message_id))
    dbm.index_file_text(con, file_id, relpath)


def _pages_of(con, file_id: int, first: int | None = None, last: int | None = None) -> list[PageText]:
    """Seiten einer Datei; mit first/last nur dieser Bereich, dann ab 1 neu nummeriert (Anhang einer Mail)."""
    if first is None:
        rows = con.execute("SELECT page_no, text, source, ocr_conf FROM pages WHERE file_id = ? ORDER BY page_no",
                           (file_id,))
        return [PageText(r["page_no"], r["text"], r["source"], r["ocr_conf"]) for r in rows]
    rows = con.execute("SELECT page_no, text, source, ocr_conf FROM pages WHERE file_id = ? AND page_no BETWEEN ? AND ?"
                       " ORDER BY page_no", (file_id, first, last))
    return [PageText(i, r["text"], r["source"], r["ocr_conf"]) for i, r in enumerate(rows, 1)]


def _parts_of(con, file_id: int) -> list[PartInfo]:
    return [PartInfo(r["part_no"], r["kind"], r["first_page"], r["n_pages"], r["name"], r["mime"], r["size"],
                     r["sha256"], r["mime_path"], r["note"], bool(r["retryable"]))
            for r in con.execute("SELECT * FROM parts WHERE file_id = ? ORDER BY part_no", (file_id,))]


def _mail_of(con, file_id: int) -> MailInfo | None:
    r = con.execute("SELECT * FROM mails WHERE file_id = ?", (file_id,)).fetchone()
    return None if r is None else MailInfo(r["subject"], r["sender"], r["recipients"], r["sent_at"], r["message_id"])


def _stored(con, file_id: int) -> Extracted:
    """Gespeicherter Stand einer Datei (Seiten, Hinweis, Teile, Mailkopf) – zum Übernehmen bei gleichem Inhalt."""
    note = _note_of(con, file_id)
    return Extracted(_pages_of(con, file_id), [note] if note else [], _parts_of(con, file_id), _mail_of(con, file_id))


REUSE_KINDS = ("pdf", "image", "word")    # Anhänge, deren Seiten sich 1:1 von gleichem Inhalt übernehmen lassen
_TRUNCATED_FILE_NOTE = f"{NOTE_PREFIX} nur die ersten % von % Seiten eingelesen%"


def _incomplete_mail_sql(file_expr: str) -> str:
    """SQL-Ausdruck (interner Platzhalter/Spaltenname), danach Parameter für REUSED_NOTE und Begrenzungshinweis."""
    return ("EXISTS (SELECT 1 FROM parts t JOIN files short ON short.sha256=t.sha256"
            f" AND short.pages=t.n_pages WHERE t.file_id={file_expr} AND t.note=? AND short.error LIKE ?)")


def _pages_for_sha(con, sha: str, own_id: int | None = None) -> list[PageText] | None:
    """Seiten eines schon eingelesenen Inhalts: als eigene Datei oder als Anhang einer fertigen Mail – oder als
    Anhang der Mail own_id selbst (sie wird gerade neu gelesen, z. B. weil ihre winmail.dat jetzt ausgewertet wird)."""
    # Hinweise können gekürzte oder teilweise gelesene Dateien kennzeichnen. Reine Seitenübernahme könnte
    # diese Einschränkung nicht mitgeben und würde einen unvollständigen Anhang als vollständig ausweisen.
    row = con.execute(
        "SELECT f.id FROM files f WHERE f.sha256 = ? AND f.status IN ('done', 'missing') AND f.kind IN (?, ?, ?)"
        " AND f.error IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM files short WHERE short.sha256=f.sha256 AND short.pages=f.pages"
        " AND short.error LIKE ?)"
        " AND EXISTS (SELECT 1 FROM pages p WHERE p.file_id = f.id) LIMIT 1",
        (sha, *REUSE_KINDS, _TRUNCATED_FILE_NOTE)).fetchone()
    if row:
        return _pages_of(con, row[0])
    from .mail import REUSED_NOTE
    # nur vollständig gelesene Anhänge (ohne Hinweis wie „nur die ersten … Seiten“)
    row = con.execute(
        "SELECT t.file_id, t.first_page, t.n_pages FROM parts t JOIN files f ON f.id = t.file_id"
        " WHERE t.sha256 = ? AND t.n_pages > 0 AND t.first_page IS NOT NULL AND t.kind IN (?, ?, ?)"
        " AND (t.note IS NULL OR t.note = ?) AND (f.status = 'done' OR f.id = ?)"
        " AND NOT EXISTS (SELECT 1 FROM files short WHERE short.sha256=t.sha256 AND short.pages=t.n_pages"
        " AND short.error LIKE ?) LIMIT 1",
        (sha, *REUSE_KINDS, REUSED_NOTE, own_id, _TRUNCATED_FILE_NOTE)).fetchone()
    if row:
        pages = _pages_of(con, row[0], row[1], row[1] + row[2] - 1)
        if len(pages) == row[2]:
            return pages
    return None


def _pages_as_attachment(con, sha: str) -> list[PageText] | None:
    """Seiten einer Datei, deren Inhalt schon als Anhang einer fertigen Mail eingelesen ist."""
    try:
        if not con.execute("SELECT 1 FROM parts WHERE sha256 = ? LIMIT 1", (sha,)).fetchone():
            return None
        return _pages_for_sha(con, sha)
    except sqlite3.OperationalError:
        return None


def _known_pages(con, full: str, own_id: int | None = None) -> tuple[dict[str, list[PageText]], frozenset[str]]:
    """E-Mail: Seiten der Anhänge, deren Inhalt schon eingelesen ist (sha256 -> Seiten). Der Arbeitsprozess
    übernimmt sie statt erneuter Texterkennung. Dazu die sha256 der übrigen Anhänge (noch zu lesen): Mails mit
    demselben Anhang warten im parallelen Lauf, bis er einmal gelesen ist. Nur ein Vorabblick: Fehler hier
    verhindern nichts."""
    from .mail import MAX_MAIL_BYTES, attachment_shas
    try:
        if os.path.getsize(full) > MAX_MAIL_BYTES:
            return {}, frozenset()
        with open(full, "rb") as f:
            data = f.read()
        known, pending = {}, set()
        for sha in dict.fromkeys(attachment_shas(data)):
            pages = _pages_for_sha(con, sha, own_id)
            if pages:
                known[sha] = pages
            else:
                pending.add(sha)
        return known, frozenset(pending)
    except (OSError, ValueError, sqlite3.Error):
        return {}, frozenset()


def _note_of(con, file_id: int) -> str | None:
    row = con.execute("SELECT error FROM files WHERE id = ?", (file_id,)).fetchone()
    return row[0] if row and row[0] and row[0].startswith(NOTE_PREFIX) else None


@dataclass
class ProcessStats:
    done: int = 0
    reused: int = 0
    errors: int = 0
    pages: int = 0
    ocr_pages: int = 0
    skipped_offline: int = 0
    protected: int = 0           # offen, aber vom Abgleich nicht prüfbar (zurückgehalten, Ordner nicht lesbar)
    ocr_off: str | None = None   # Grund, aus dem die Texterkennung in diesem Lauf nicht arbeitet …
    ocr_waiting: int = 0         # … und so viele Dateien brauchen sie und bleiben deshalb offen
    interrupted: bool = False
    root_lost: bool = False      # Ordner (SSD) mitten im Lauf verschwunden -> angehalten
    retried: int = 0             # Dateien mit Fehler, die erneut versucht wurden
    seconds: float = 0.0


def _root_scope(root_ids: list[int] | None, column: str = "root_id") -> tuple[str, tuple]:
    if root_ids is None:
        return "", ()
    return f" AND {column} IN ({','.join('?' for _ in root_ids)})", tuple(root_ids)


def retry_errors(con, include_permanent: bool = False, *, root_ids: list[int] | None = None) -> int:
    """Dateien mit Fehler wieder als offen markieren (z. B. nach abgezogener SSD oder OCR-Aussetzer).

    Ohne include_permanent bleiben Fehler stehen, bei denen Wiederholen nicht hilft (passwortgeschützt).
    Rückgabe: Anzahl der Dateien.
    """
    sql = "UPDATE files SET status='pending', attempts=0, error=NULL WHERE status='error'"
    args: tuple = ()
    if not include_permanent:
        sql += f" AND coalesce(error, '') NOT IN ({','.join('?' * len(PERMANENT_ERRORS))})"
        args = PERMANENT_ERRORS
    scope, root_args = _root_scope(root_ids)
    sql += scope
    args += root_args
    failed = con.execute("SELECT id, relpath FROM files WHERE" + sql.partition(" WHERE")[2], args).fetchall()
    n = con.execute(sql, args).rowcount
    for f in failed:
        _restore_search_rows(con, f["id"], f["relpath"])
    # Mails, die nach Zeitlimit oder Absturz nur mit dem Mailtext eingelesen wurden: Anhänge noch einmal versuchen
    n += con.execute(f"UPDATE files SET status='pending', attempts=0, error=NULL WHERE status='done' AND {_SAFE_MAILS}"
                     + scope,
                     (_safe_note(), *root_args)).rowcount
    n += con.execute("UPDATE files SET status='pending', attempts=0, error=NULL WHERE status='done'"
                     " AND id IN (SELECT file_id FROM parts WHERE retryable=1)" + scope, root_args).rowcount
    con.commit()
    return n


_SAFE_MAILS = "id IN (SELECT file_id FROM parts WHERE note = ?)"


def _safe_note() -> str:
    from .mail import SAFE_NOTE
    return SAFE_NOTE


def count_safe_mails(con, root_ids: list[int] | None = None) -> int:
    """Mails, deren PDF-/Bild-Anhänge nach Zeitlimit oder Absturz nicht gelesen wurden (nur Mailtext)."""
    scope, args = _root_scope(root_ids)
    return con.execute(f"SELECT count(*) FROM files WHERE status='done' AND {_SAFE_MAILS}" + scope,
                       (_safe_note(), *args)).fetchone()[0]


def count_retryable_mails(con, root_ids: list[int] | None = None) -> int:
    """Fertige Mails mit ausdrücklich wiederholbaren technischen Teilfehlern (kein pauschales Wiederholen von Skips)."""
    scope, args = _root_scope(root_ids)
    return con.execute("SELECT count(*) FROM files WHERE status='done' AND id IN"
                       " (SELECT file_id FROM parts WHERE retryable=1)" + scope, args).fetchone()[0]


def _legacy_content_sql(alias: str = "t") -> str:
    """Kleine Zielmenge der alten Fehlklassifikationen; eindeutig benannte normale PDFs bleiben unangetastet."""
    if int(dbm.INDEX_FORMAT) < dbm.MAIL_CLASSIFICATION_REVISION:
        return "0"
    name = f"lower(coalesce({alias}.name,''))"
    mime = f"lower(coalesce({alias}.mime,''))"
    suspect_name = (f"{name}='' OR {mime} IN ('application/ms-tnef','application/vnd.ms-tnef') OR {name} LIKE '%.dat'"
                    f" OR ({alias}.kind='skipped' AND ({name} LIKE '%.doc' OR {name} LIKE '%.dot' OR "
                    f"{mime} IN ('application/msword','application/vnd.ms-word')))"
                    f" OR ({alias}.kind='pdf' AND {mime}='application/octet-stream' AND {name} NOT LIKE '%.pdf')")
    tnef_revision = min(int(dbm.INDEX_FORMAT), dbm.MAIL_CONTENT_REVISION)
    return (f"(({alias}.kind='tnef' AND {alias}.content_revision < {tnef_revision})"
            f" OR ({alias}.content_revision < {dbm.MAIL_CLASSIFICATION_REVISION}"
            f" AND {alias}.kind IN ('pdf','skipped') AND ({suspect_name})))")


def _repair_legacy_mail_parts(con, root_ids: list[int] | None = None) -> int:
    """Ausgewählte Alt-Teile einmal am tatsächlichen Inhalt prüfen; keine Texterkennung und kein FTS-Neuaufbau.

    Die MIME-Adresse gilt nur für genau den damals eingelesenen Mailinhalt (SHA-256 prüfen). Unerreichbare oder
    zwischenzeitlich geänderte Mails bleiben ungeprüft. Ein echtes neutrales PDF erhält nur die Prüfversion.
    Neu erkannte Arten und alte TNEF-Container (korrigierte Namen/Textkodierung) werden neu gelesen.
    """
    from . import mail as mailmod
    from itertools import groupby
    scope, args = _root_scope(root_ids, "f.root_id")
    rows = con.execute(
        "SELECT t.*,f.relpath,f.sha256 AS mail_sha,r.path AS root FROM parts t JOIN files f ON f.id=t.file_id"
        " JOIN roots r ON r.id=f.root_id WHERE f.kind='mail' AND f.status='done' AND " + _legacy_content_sql()
        + scope + " ORDER BY f.id,t.part_no", args).fetchall()
    changed = 0
    for file_id, grouped in groupby(rows, key=lambda r: r["file_id"]):
        parts = list(grouped)
        first = parts[0]
        full = os.path.join(first["root"], first["relpath"])
        try:
            if os.path.getsize(full) > mailmod.MAX_MAIL_BYTES:
                continue
            with open(full, "rb") as src:
                data = src.read(mailmod.MAX_MAIL_BYTES + 1)
            if len(data) > mailmod.MAX_MAIL_BYTES or hashlib.sha256(data).hexdigest() != first["mail_sha"]:
                continue
        except OSError:
            continue
        for part in parts:
            if part["note"] in dbm.OUTDATED_PART_NOTES:
                continue             # schon eindeutig vorgemerkt; wird gleich neu eingelesen
            raw = None if part["kind"] == "tnef" else mailmod.find_part(data, part["mime_path"] or "")
            new_kind = None
            if raw is not None:
                att = mailmod._Att(None, part["mime_path"] or "", part["name"] or "", part["mime"] or "",
                                   False, raw, "skipped")
                try:
                    new_kind = mailmod._classify_content(att, 0).kind
                except (ValueError, OSError):
                    continue
            reread = part["kind"] == "tnef" or (new_kind in (*mailmod.EVALUATED_KINDS, "tnef")
                                                and new_kind != part["kind"])
            note = (dbm.OUTDATED_PART_NOTES[0] if part["kind"] == "tnef" or new_kind == "tnef"
                    else dbm.LEGACY_CLASSIFICATION_NOTE)
            con.execute("UPDATE parts SET content_revision=?,note=CASE WHEN ? THEN ? ELSE note END"
                        " WHERE file_id=? AND part_no=?",
                        (dbm.MAIL_CONTENT_REVISION, reread, note, file_id, part["part_no"]))
            changed += bool(reread)
    return changed


def _repair_truncated_reuse(con, root_ids: list[int] | None = None) -> int:
    """Ältere Anhänge mit gekürzt übernommenen Seiten erkennen, solange der begrenzte Donor noch bekannt ist.

    Alle betroffenen Teile vor dem Neulesen markieren: so kann weder die Mail selbst noch eine andere alte
    Kopie ihre unvollständigen Anhangseiten erneut als vollständigen Inhalt anbieten.
    """
    from .mail import REUSED_NOTE
    scope, args = _root_scope(root_ids)
    return con.execute(
        "UPDATE parts SET note=? WHERE kind IN ('pdf','image','word') AND n_pages>0 AND note=?"
        " AND file_id IN (SELECT id FROM files WHERE kind='mail'" + scope + ")"
        " AND EXISTS (SELECT 1 FROM files donor WHERE donor.sha256=parts.sha256 AND donor.pages=parts.n_pages"
        " AND donor.kind IN ('pdf','image','word') AND donor.error LIKE ?)",
        (dbm.TRUNCATED_REUSE_NOTE, REUSED_NOTE, *args, _TRUNCATED_FILE_NOTE)).rowcount


def flag_stale_mail_heads(con, root_ids: list[int] | None = None) -> int:
    """Fertige Mails vormerken, deren Kopf noch einen Vermerk einer früheren Version zeigt: den alten Zusatz zum
    Ersatzdatum oder „Entwurf (nicht gesendet)“ – so hießen früher auch die Mails, die das DOMUS-CRM als gesendet
    führt. mark_outdated_mails liest sie danach neu; die Seiten der Anhänge werden über die sha256 übernommen.

    Nur auf ausdrücklichen Wunsch (index --mailkopf-erneuern), nie von selbst. Ein echter Entwurf behält seinen
    Vermerk und wird bei jedem Aufruf erneut geprüft. Rückgabe: Anzahl der Mails."""
    from .mail import DRAFT_LINE, OLD_NO_DATE_SUFFIX
    scope, args = _root_scope(root_ids, "f.root_id")
    # nur Seiten mit Mailkopf (Seite 1, angehängte Mails) ansehen, nicht die Texte der Anhänge
    return con.execute(
        "UPDATE parts SET note=? WHERE part_no=0 AND note IS NULL AND file_id IN"
        " (SELECT p.file_id FROM pages p JOIN files f ON f.id=p.file_id WHERE f.kind='mail' AND f.status='done'"
        + scope + " AND (p.page_no=1 OR EXISTS (SELECT 1 FROM parts t WHERE t.file_id=p.file_id AND t.kind='mail'"
        " AND t.first_page=p.page_no)) AND (instr(p.text, ?) > 0 OR instr(p.text, ?) > 0))",
        (dbm.STALE_MAIL_HEAD_NOTE, *args, OLD_NO_DATE_SUFFIX, DRAFT_LINE)).rowcount


def _refresh_unresolved_links(con, root_ids: list[int] | None = None) -> int:
    """Später kopierte DOMUS-Ziele finden, ohne unveränderte Mails zu zerlegen oder OCR zu wiederholen."""
    from .mail import _Folder
    scope, args = _root_scope(root_ids, "f.root_id")
    changed = 0
    folders = {}
    for row in con.execute(
            "SELECT t.file_id,t.part_no,t.name,f.relpath,r.path AS root FROM parts t JOIN files f ON f.id=t.file_id"
            " JOIN roots r ON r.id=f.root_id WHERE t.kind='link' AND t.note IS NULL AND t.name IS NOT NULL"
            f" AND f.status IN {dbm.SEARCHABLE_SQL}" + scope, args).fetchall():
        path = Path(row["root"], row["relpath"])
        folder = _Folder(path, row["root"])
        key = row["root"], str(folder.dir)
        target = folders.setdefault(key, folder).find(row["name"])
        if target is not None:
            con.execute("UPDATE parts SET note=? WHERE file_id=? AND part_no=?",
                        (target, row["file_id"], row["part_no"]))
            changed += 1
    if changed:
        dbm.bump_generation(con)
    return changed


def _has_pages(con, file_id: int) -> bool:
    return con.execute("SELECT 1 FROM pages WHERE file_id=? LIMIT 1", (file_id,)).fetchone() is not None


def _mark_error(con, file_id: int, msg: str, s: os.stat_result | None = None, sha: str | None = None) -> None:
    """Datei als fehlerhaft markieren. Ihre bisherigen Suchzeilen werden entfernt: die Suche zeigt die Datei nicht
    mehr, ihre alten Zeilen würden aber lesbare Belege aus der Vorauswahl verdrängen. Die gespeicherten Seiten
    bleiben für eine Wiederholung – außer sie waren gekürzt: der Hinweis darauf steht im selben Feld wie der Fehler,
    ohne ihn gälten sie später als vollständig. s, sha: der Stand, an dem das Lesen gescheitert ist."""
    if _has_pages(con, file_id):
        _delete_fts_for_file(con, file_id)
        dbm.bump_generation(con)
    con.execute(f"UPDATE files SET status='error', sha256=CASE WHEN error LIKE '{NOTE_PREFIX}%' THEN NULL ELSE sha256 END,"
                " error=?, failed_sha=? WHERE id=?", (msg, sha, file_id))
    if s is not None:
        con.execute("UPDATE files SET size=?, mtime=?, change_mark=?, file_key=? WHERE id=?",
                    (s.st_size, s.st_mtime, _change_mark(s), _file_key(s), file_id))


def _reset_crashed(con, root_ids: list[int] | None = None, skip_ids=frozenset(), skip_roots=frozenset()) -> None:
    """Dateien, bei denen ein früherer Lauf hart abgebrochen ist (Absturz, Strom weg). Als Fehler gilt eine Datei erst,
    wenn sie prüfbar ist: nicht bei getrenntem Ordner und nicht, solange der Abgleich sie zurückhält."""
    scope, args = _root_scope(root_ids, "f.root_id")
    gone: dict[str, bool] = {}
    for f in con.execute("SELECT f.id, f.root_id, r.path AS root FROM files f JOIN roots r ON r.id=f.root_id"
                         " WHERE f.status='processing' AND f.attempts >= ?" + scope, (MAX_ATTEMPTS, *args)).fetchall():
        if f["root"] not in gone:
            gone[f["root"]] = _root_gone(f["root"])
        if f["id"] not in skip_ids and f["root_id"] not in skip_roots and not gone[f["root"]]:
            _mark_error(con, f["id"], "Programm ist bei dieser Datei mehrfach abgebrochen")
    scope, args = _root_scope(root_ids)
    con.execute("UPDATE files SET status='pending' WHERE status='processing' AND attempts < ?" + scope,
                (MAX_ATTEMPTS, *args))
    con.commit()


def _sync_search_rows(con) -> None:
    """Suchzeilen und Dateistand abgleichen: Zeilen von Dateien, die die Suche nicht zeigt (Fehler, auch aus früheren
    Versionen), verdrängen lesbare Belege; offene Dateien mit gespeicherten Seiten (wieder da, Fehler wird wiederholt)
    gelten als durchsuchbar und brauchen ihre Zeilen, auch wenn der Lauf sie noch nicht erreicht hat."""
    rows = "EXISTS (SELECT 1 FROM pages p JOIN fts ON fts.rowid=p.id WHERE p.file_id=f.id)"
    stale = con.execute("SELECT f.id FROM files f WHERE f.status IN ('error', 'missing', 'skipped') AND"
                        f" ({rows} OR EXISTS (SELECT 1 FROM fts_doc d WHERE d.rowid=f.id))").fetchall()
    for f in stale:
        _delete_fts_for_file(con, f["id"])
    bare = con.execute("SELECT f.id, f.relpath FROM files f WHERE f.status IN ('pending', 'processing') AND"
                       f" EXISTS (SELECT 1 FROM pages p WHERE p.file_id=f.id) AND NOT {rows}").fetchall()
    for f in bare:
        dbm.index_file_text(con, f["id"], f["relpath"])
    if stale or bare:
        dbm.bump_generation(con)
    con.commit()


def _root_gone(root: str) -> bool:
    """Ordner weg oder leer (SSD abgezogen, nur noch der leere Einhängepunkt)? Versteckte und Systemdateien
    (.DS_Store) zählen nicht als Inhalt, genau wie beim Durchgehen."""
    try:
        with os.scandir(root) as it:
            return not any(not _ignored(e.name) for e in it)
    except OSError:
        return True


class _RootLost(Exception):
    """Der Ordner ist mitten im Lauf verschwunden."""


class _ChangedDuringRead(Exception):
    """Der Hash und die Texterkennung könnten zu verschiedenen Dateiständen gehören."""


def _file_signature(s: os.stat_result) -> tuple:
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def _prepare(con, r):
    """Markiert die Datei als 'in Arbeit', berechnet den Hash und prüft, ob der Text schon bekannt ist.

    Rückgabe: (stat, sha256, Extracted oder None, übernommen?, bekannte Anhangseiten (nur E-Mails) oder None,
    sha256 der noch nicht bekannten Anhänge (nur E-Mails)). Bei gleichem Inhalt werden auch Teile und Mailkopf
    übernommen.
    """
    fid = r["id"]
    con.execute("UPDATE files SET status='processing', attempts=attempts+1 WHERE id=?", (fid,))
    con.commit()
    full = os.path.join(r["root"], r["relpath"])
    s = os.stat(full)
    sha = sha256_file(full)
    none: frozenset[str] = frozenset()
    # Ein alter gekürzter Anhang bleibt auch außerhalb des gerade gewählten Ordners als Cache-Donor ungeeignet.
    from .mail import REUSED_NOTE
    # Nie übernommen wird ein Stand „nur Mailtext“ (Rückfall nach Zeitlimit/Absturz) – weder beim Wiederholen
    # derselben Mail noch für eine gleiche Kopie, sonst fehlten die Anhänge dauerhaft – und ein Stand einer früheren
    # Version mit einem nur vermerkten Teil (winmail.dat vor Format 11)
    if r["sha256"] == sha and con.execute("SELECT 1 FROM pages WHERE file_id=? LIMIT 1", (fid,)).fetchone() \
            and not con.execute("SELECT 1 FROM parts WHERE file_id=? AND note=? LIMIT 1", (fid, _safe_note())).fetchone() \
            and not dbm.has_outdated_parts(con, fid) \
            and not con.execute("SELECT 1 FROM parts t WHERE t.file_id=? AND (t.retryable=1 OR "
                                + _legacy_content_sql() + ") LIMIT 1", (fid,)).fetchone() \
            and not con.execute("SELECT 1 WHERE " + _incomplete_mail_sql("?"),
                                (fid, REUSED_NOTE, _TRUNCATED_FILE_NOTE)).fetchone():
        res = _stored(con, fid)
        if _is_mail(r):
            _relink(res, full, r["root"])
        return s, sha, res, True, None, none
    src = con.execute(
        "SELECT f.id FROM files f WHERE f.sha256 = ? AND f.id != ? AND f.status IN ('done', 'missing')"
        " AND EXISTS (SELECT 1 FROM pages p WHERE p.file_id = f.id)"
        f" AND NOT EXISTS (SELECT 1 FROM parts t WHERE t.file_id = f.id AND (t.note = ? OR t.note IN {dbm.OUTDATED_IN_SQL}))"
        " AND NOT EXISTS (SELECT 1 FROM parts t WHERE t.file_id=f.id AND (t.retryable=1 OR "
        + _legacy_content_sql() + "))"
        " AND NOT " + _incomplete_mail_sql("f.id")
        + " LIMIT 1", (sha, fid, _safe_note(), *dbm.OUTDATED_PART_NOTES,
                        REUSED_NOTE, _TRUNCATED_FILE_NOTE)).fetchone()
    if src:
        res = _stored(con, src[0])
        if _is_mail(r):
            _relink(res, full, r["root"])
        return s, sha, res, True, None, none
    if _is_mail(r):
        known, pending = _known_pages(con, full, fid)
        return s, sha, None, False, known, pending
    if pages := _pages_as_attachment(con, sha):
        return s, sha, Extracted(pages), True, None, none   # Inhalt schon als Mail-Anhang eingelesen
    return s, sha, None, False, None, none


def _relink(res: Extracted, full: str, root: str) -> None:
    """Gleiche Mail an anderem Ort übernommen: Verweise der DOMUS-Platzhalter auf den eigenen Vorgangsordner
    beziehen (die Kopie kennt nur die Dateien neben sich, nicht die neben der ersten Fassung)."""
    from .mail import link_target
    for t in res.parts:
        if t.kind == "link":
            t.note = link_target(Path(full), root, t.name) if t.name else None


def _row_get(r, key: str, default=None):
    return r[key] if key in r.keys() else default


def _safe_mode(r) -> bool:
    """E-Mail beim letzten Versuch (nach Abstürzen) oder nach Zeitlimit: nur Mailtext, ohne PDF-/Bild-Anhänge."""
    return _is_mail(r) and bool(_row_get(r, "safe") or (r["attempts"] or 0) >= MAX_ATTEMPTS - 1)


def _extract_local(r, engine, known) -> Extracted:
    path = Path(r["root"], r["relpath"])
    if _is_mail(r):
        return extract_full(path, engine, known=known, safe=_safe_mode(r), root=r["root"])
    pages, notes = extract_with_notes(path, engine)
    return Extracted(pages, notes)


class _Progress:
    def __init__(self, con, ps: ProcessStats, total: int, log):
        self.con, self.ps, self.total, self._log = con, ps, total, log
        self.i = 0
        self.prepared: dict[int, tuple] = {}   # Datei in Arbeit -> (stat, sha256) beim Vorbereiten
        self.t_start = time.time()
        self.unbumped = 0            # Änderungen am Suchindex, die Suchserver noch nicht gemeldet bekamen
        self.t_bump = self.t_start

    def log(self, msg: str) -> None:
        """Eine geschlossene Ausgabe (Terminal weg, Pipe zu) ist kein Fehler der gerade gespeicherten Datei."""
        try:
            self._log(msg)
        except OSError:
            self._log = lambda _: None

    def _tick(self):
        self.i += 1
        if self.i % 25 == 0 and self.i < self.total:
            elapsed = time.time() - self.t_start
            self.log(f"   … {self.i}/{self.total} Dateien, noch ca. {elapsed / self.i * (self.total - self.i) / 60:.0f} min")

    def _changed(self):
        """Laufende Suchserver regelmäßig neu laden lassen, nicht erst am Ende eines tagelangen Laufs."""
        self.unbumped += 1
        if self.unbumped >= BUMP_EVERY_FILES or time.time() - self.t_bump >= BUMP_EVERY_SECONDS:
            self.bump()

    def bump(self):
        dbm.bump_generation(self.con)
        self.unbumped = 0
        self.t_bump = time.time()

    def finish(self, r, s, sha, res: Extracted, reused: bool, t0: float):
        con, ps = self.con, self.ps
        current = os.stat(os.path.join(r["root"], r["relpath"]), follow_symlinks=False)
        if not stat.S_ISREG(current.st_mode) or _file_signature(current) != _file_signature(s):
            raise _ChangedDuringRead
        if not isinstance(res, Extracted):
            res = Extracted(*res)
        pages = res.pages
        note = "; ".join(res.notes) or None
        _write_pages(con, r["id"], r["relpath"], res)
        ocr_pages = sum(1 for p in pages if p.source != "text")
        confs = [p.ocr_conf for p in pages if p.ocr_conf is not None]
        chars = sum(len(p.text.strip()) for p in pages)
        con.execute(
            "UPDATE files SET status='done', error=?, attempts=0, sha256=?, failed_sha=NULL, size=?, mtime=?,"
            " change_mark=?, file_key=?, pages=?, ocr_pages=?, text_chars=?, min_conf=?, indexed_at=? WHERE id=?",
            (note, sha, s.st_size, s.st_mtime, _change_mark(s), _file_key(s), len(pages), ocr_pages, chars,
             min(confs) if confs else None, time.time(), r["id"]))
        self._changed()
        con.commit()
        self.prepared.pop(r["id"], None)
        ps.done += 1
        ps.reused += reused
        ps.pages += len(pages)
        ps.ocr_pages += 0 if reused else max(0, ocr_pages - res.reused_ocr_pages)
        if reused:
            info = "übernommen (gleicher Inhalt schon bekannt)"
        else:
            # Seiten, deren Text von gleichem Inhalt übernommen wurde, liefen nicht durch die Texterkennung
            fresh = max(0, ocr_pages - res.reused_ocr_pages)
            info = f"{len(pages)} S., {fresh} per OCR"
            if res.reused_ocr_pages:
                info += f", {res.reused_ocr_pages} OCR-Seiten übernommen"
        if not reused and res.mail is not None:
            # die winmail.dat selbst zählt nicht, ihre Anhänge schon (gekennzeichnet)
            atts = [t for t in res.parts[1:] if t.kind != "tnef"]
            n_att = len(atts)
            n_tnef = sum(1 for t in atts if "!" in (t.mime_path or "").rsplit("/", 1)[-1])
            if n_att > 0:
                info += f", {n_att} Anhang" if n_att == 1 else f", {n_att} Anhänge"
                if n_tnef:
                    info += " aus winmail.dat" if n_tnef == n_att else f" ({n_tnef} aus winmail.dat)"
        if chars == 0:
            info += ", KEIN TEXT"
        if note:
            info += f" – {note}"
        self.log(f"[{self.i + 1}/{self.total}] {r['relpath']} – {info} ({time.time() - t0:.1f}s)")
        self._tick()

    def _not_proven(self, r, e: BaseException, s, sha, final: bool) -> str | None:
        """Grund, aus dem ein Lesefehler nichts über die Datei beweist. Dann bleibt sie offen und mit ihrem bisherigen
        Text auffindbar; ob sie fehlt, entscheidet nur der Abgleich mit seiner Löschsicherung."""
        full = os.path.join(r["root"], r["relpath"])
        unreadable = "gerade nicht lesbar, der bisherige Text bleibt"
        try:
            cur = os.lstat(full)
            if not stat.S_ISREG(cur.st_mode) or (s is not None and _file_signature(cur) != _file_signature(s)):
                return "während des Lesens geändert, bleibt für den nächsten Lauf offen"
            os.close(os.open(full, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW))
        except (FileNotFoundError, NotADirectoryError):
            return "verschwunden, wird beim nächsten Lauf geprüft"
        except OSError:
            return unreadable if _has_pages(self.con, r["id"]) else None
        if isinstance(e, _ChangedDuringRead):
            return "während des Lesens geändert, bleibt für den nächsten Lauf offen"
        if _has_pages(self.con, r["id"]):
            if s is None and isinstance(e, OSError):
                return unreadable
            if sha is not None and sha == r["sha256"] and not final:
                return f"Neulesen gescheitert ({e}), der bisherige Text bleibt"   # Inhalt ist unverändert
        return None

    def fail(self, r, e: BaseException, final: bool = False):
        """Datei als fehlerhaft markieren – nur wenn feststeht, dass es an ihr liegt. Ist der ganze Ordner weg:
        _RootLost. final: Zeitlimit oder wiederholter Absturz, nicht noch einmal versuchen."""
        con = self.con
        con.rollback()
        s, sha = self.prepared.pop(r["id"], (None, None))
        if _root_gone(r["root"]):
            # SSD abgezogen o. Ä.: kein Fehler der Datei – offen lassen und anhalten
            self.back_to_pending(r)
            raise _RootLost(r["root"])
        if reason := self._not_proven(r, e, s, sha, final):
            self.back_to_pending(r)
            if reason.endswith("Text bleibt"):
                con.execute("UPDATE files SET failed_sha=? WHERE id=?", (sha or "nicht lesbar", r["id"]))
                con.commit()
            self.log(f"[{self.i + 1}/{self.total}] {r['relpath']} – {reason}")
        else:
            msg = str(e) if isinstance(e, ExtractError) else f"{type(e).__name__}: {e}"
            _mark_error(con, r["id"], msg[:500], s, sha)
            con.commit()
            self.ps.errors += 1
            self.log(f"[{self.i + 1}/{self.total}] {r['relpath']} – FEHLER: {msg}")
        self._tick()

    def ocr_off(self, reason) -> None:
        self.ps.ocr_off = str(reason)
        self.log(f"Die Texterkennung arbeitet nicht ({reason}). Dateien, die sie brauchen, bleiben offen; alles andere "
                 "wird eingelesen.")

    def wait_for_ocr(self, r) -> None:
        self.back_to_pending(r)
        self.ps.ocr_waiting += 1
        self._tick()

    def back_to_pending(self, r):
        """Datei, die gerade in Arbeit ist, wieder als offen markieren (Versuch zählt nicht)."""
        self.con.rollback()
        self.con.execute("UPDATE files SET status='pending', attempts=MAX(attempts-1, 0)"
                         " WHERE id=? AND status='processing'", (r["id"],))
        self.con.commit()

    def stop(self, msg: str, root_lost: bool = False):
        self.ps.interrupted = True
        self.ps.root_lost = self.ps.root_lost or root_lost
        self.log(msg)


def _todo(con, ps: ProcessStats, limit: int | None, root_ids: list[int] | None = None,
          skip_ids=frozenset(), skip_roots=frozenset()):
    """Offene Dateien in der Reihenfolge der Verarbeitung. skip_ids: Dateien, deren Zustand der Abgleich nicht prüfen
    konnte – sie zählen auch nicht zum Limit. skip_roots: Ordner, die beim Abgleich nicht erreichbar waren; sie werden
    auch dann nicht verarbeitet, wenn sie inzwischen wieder da sind (vielleicht nur zum Teil)."""
    scope, args = _root_scope(root_ids, "f.root_id")
    rows = con.execute(
        "SELECT f.id, f.root_id, f.relpath, f.kind, f.sha256, f.attempts, r.path AS root FROM files f"
        " JOIN roots r ON r.id = f.root_id"
        # E-Mails zuletzt: ihre Anhänge liegen oft auch als Datei im Vorgangsordner – deren Seiten werden dann
        # übernommen statt erneut erkannt
        " WHERE f.status = 'pending'" + scope + " ORDER BY r.id, f.failed_sha IS NOT NULL,"
        # (und ganz zuletzt, was sich beim letzten Mal nicht lesen ließ: sonst belegte es jeden Lauf mit --limit)
        " coalesce(f.kind, '') = 'mail', f.relpath",
        args).fetchall()
    online: dict[str, bool] = {}
    todo = []
    for r in rows:
        if r["id"] in skip_ids:
            ps.protected += 1
            continue
        if r["root"] not in online:
            online[r["root"]] = r["root_id"] not in skip_roots and os.path.isdir(r["root"])
        if online[r["root"]]:
            todo.append(r)
        else:
            ps.skipped_offline += 1
    return todo[:limit] if limit is not None else todo


def process_pending(con, engine_name: str = "apple", limit: int | None = None,
                    log: Callable[[str], None] = print, engine=None, workers: int = 1,
                    *, root_ids: list[int] | None = None,
                    skip_ids=frozenset(), skip_roots=frozenset()) -> ProcessStats:
    """Verarbeitet alle offenen Dateien außer skip_ids und denen in skip_roots (siehe _todo). `workers` > 1:
    Texterkennung in mehreren Prozessen parallel."""
    ps = ProcessStats()
    t_start = time.time()
    _reset_crashed(con, root_ids, skip_ids, skip_roots)
    with _processing_lock(con, root_ids):
        todo = _todo(con, ps, limit, root_ids, skip_ids, skip_roots)
        prog = _Progress(con, ps, len(todo), log)
        try:
            if todo:
                if workers > 1 and engine is None:
                    _process_parallel(con, todo, engine_name, workers, prog)
                else:
                    _process_sequential(con, todo, engine if engine is not None
                                        else _LazyEngine(engine_name, OCR_PROBE_ATTEMPTS), prog)
        finally:
            if prog.unbumped:
                prog.bump()
                con.commit()
    ps.seconds = time.time() - t_start
    return ps


def _process_sequential(con, todo, engine, prog: _Progress) -> None:
    try:
        for r in todo:
            t0 = time.time()
            try:
                if _root_gone(r["root"]):
                    raise _RootLost(r["root"])
                s, sha, res, reused, known, _ = _prepare(con, r)
                prog.prepared[r["id"]] = s, sha
                if res is None:
                    res = _extract_local(r, engine, known)
                prog.finish(r, s, sha, res, reused, t0)
            except KeyboardInterrupt:
                prog.back_to_pending(r)
                prog.stop("Unterbrochen. Beim nächsten Start geht es mit dieser Datei weiter.")
                return
            except _RootLost:
                raise
            except OcrNotReady as e:
                if prog.ps.ocr_off is None:
                    prog.ocr_off(e)
                prog.wait_for_ocr(r)
            except Exception as e:  # jede Datei einzeln: ein Fehler stoppt nicht den ganzen Lauf
                prog.fail(r, e)
    except _RootLost:
        prog.stop(ROOT_LOST_MSG, root_lost=True)


# --- Probe der Texterkennung --------------------------------------------------------------

OCR_PROBE_TEXT = "Rechnung 4711"


class OcrNotReady(BaseException):
    """Die Texterkennung fehlt oder arbeitet nicht. Keine Exception: das Lesen einer Datei (auch eines Mail-Anhangs)
    darf das nicht als Fehler dieser Datei verbuchen."""


def _probe_image():
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (130, 44), "white")     # eingebaute Bildschirmschrift: braucht kein FreeType
    ImageDraw.Draw(img).text((20, 16), OCR_PROBE_TEXT, fill="black", font=ImageFont.load_default_imagefont())
    return img.resize((1040, 352), Image.LANCZOS)


def _ready_engine(engine_name: str):
    """Texterkennung starten und an einem Testbild ausprobieren. Es genügt, dass der Text ungefähr ankommt."""
    from rapidfuzz import fuzz

    from .ocr import make_engine
    try:
        engine = make_engine(engine_name)
        text = engine.recognize_image(_probe_image()).text
    except Exception as e:
        raise OcrNotReady(str(e) or type(e).__name__) from e
    if fuzz.ratio(text.strip().lower(), OCR_PROBE_TEXT.lower()) < 60:
        raise OcrNotReady("sie liest ein Testbild nicht")
    return engine


class _LazyEngine:
    """Texterkennung, die erst beim ersten Gebrauch startet und vorher ausprobiert wird – in jedem Arbeitsprozess. Wer
    sie nicht braucht (digitale PDFs, Word, Mailtext), wird auch ohne sie eingelesen. Scheitert eine Erkennung oder
    liefert sie nichts, wird neu geprobt: liegt es an der Vorlage oder an der Texterkennung?

    attempts: so oft darf die Probe nacheinander scheitern; danach gilt sie für diesen Lauf als ausgefallen. Im
    Arbeitsprozess 1, dort zählt der Hauptprozess. off: gar nicht erst versuchen."""
    guard = nullcontext          # läuft um die Probe herum (Zeitlimit und Markierung im Arbeitsprozess)

    def __init__(self, name: str, attempts: int = 1, off: str | None = None):
        self._name, self._attempts, self._engine, self.off = name, attempts, None, off

    def _ready(self):
        if self.off:
            raise OcrNotReady(self.off)
        if self._engine is None:
            with _LazyEngine.guard():
                for left in reversed(range(self._attempts)):
                    try:
                        self._engine = _ready_engine(self._name)
                        break
                    except OcrNotReady as e:
                        if not left:
                            self.off = str(e) if self._attempts > 1 else None
                            raise
        return self._engine

    def _read(self, method: str, source):
        from .ocr import ImageFormatError
        engine = self._ready()
        try:
            res = getattr(engine, method)(source)
        except ImageFormatError:
            raise
        except Exception:
            self._engine = None
            self._ready()
            raise
        if not res.text.strip():
            self._engine = None
            self._ready()
        return res

    def recognize_image(self, img):
        return self._read("recognize_image", img)

    def recognize_file(self, path):
        return self._read("recognize_file", path)

    def recognize_bytes(self, raw):
        return self._read("recognize_bytes", raw)


# --- parallele Verarbeitung -------------------------------------------------------------

_WORKER_ENGINE = None


def _init_worker(engine_name: str, temp_dir: str | None = None) -> None:
    global _WORKER_ENGINE
    import signal
    # Ctrl+C, Terminal-Fenster schließen, Abmelden: das regelt der Hauptprozess (setzt offene
    # Dateien zurück und beendet die Arbeitsprozesse). Sonst zählte jedes Schließen als Absturz.
    # Der Pool selbst beendet seine Prozesse mit SIGKILL (siehe _HardStopProcess).
    for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, signal.SIG_IGN)
    if temp_dir:
        # Temp-Dateien (HEIC für sips, Arbeitsordner von textutil) im Ordner des Laufs: den räumt der Hauptprozess
        # am Ende weg – auch wenn dieser Prozess hart beendet wurde (Zeitlimit, Absturz, Ctrl+C)
        import tempfile
        tempfile.tempdir = temp_dir
        os.environ["TMPDIR"] = temp_dir
    _WORKER_ENGINE = _LazyEngine(engine_name)


def _extract_job(path: str, marker: str | None = None, stall_timeout: float | None = None,
                 known: dict | None = None, safe: bool = False, root: str | None = None) -> Extracted:
    """Eine Datei im Arbeitsprozess einlesen. Das Ergebnis lässt sich wie bisher als (pages, notes) entpacken."""
    crash_on = os.environ.get("BELEGSUCHE_TEST_CRASH_ON")   # nur für Tests: harten Absturz simulieren
    if crash_on and path.endswith(crash_on) and not (safe and os.environ.get("BELEGSUCHE_TEST_CRASH_SAFE_OK")):
        os._exit(1)

    def run() -> Extracted:
        return extract_full(Path(path), _WORKER_ENGINE, known=known, safe=safe, root=root)
    if not marker or not stall_timeout:
        return run()
    import faulthandler
    from . import extract as extract_mod
    # Hängt pdfium oder Vision im C-Code, kommt Python selbst nicht mehr zum Zug. Der Wächter-Thread von
    # faulthandler braucht dafür keinen Python-Code: nach stall_timeout Sekunden ohne fertige Seite schreibt
    # er die Stapelspur in `marker` und beendet den Arbeitsprozess. Die nicht leere Datei zeigt dem
    # Hauptprozess, dass es eine Zeitüberschreitung war und kein Absturz.
    f = open(marker, "w")
    try:
        def arm() -> None:
            faulthandler.dump_traceback_later(stall_timeout, exit=True, file=f)
        @contextmanager
        def probing():
            # Stirbt oder hängt der Prozess hier, ist die Texterkennung schuld und nicht die Datei
            Path(marker + PROBE_SUFFIX).touch()
            faulthandler.dump_traceback_later(max(stall_timeout, OCR_PROBE_TIMEOUT), exit=True, file=f)
            try:
                yield
            finally:
                os.unlink(marker + PROBE_SUFFIX)
                arm()
        arm()
        extract_mod.on_page_done = arm
        _LazyEngine.guard = probing
        hang_on = os.environ.get("BELEGSUCHE_TEST_HANG_ON")   # nur für Tests: Hänger in C-Code simulieren
        if hang_on and path.endswith(hang_on) and not safe and _test_hang_now():
            import ctypes
            ctypes.PyDLL(None).sleep(3600)   # blockiert wie ein hängender Bibliotheksaufruf (hält den GIL)
        return run()
    finally:
        faulthandler.cancel_dump_traceback_later()
        extract_mod.on_page_done = None
        _LazyEngine.guard = nullcontext
        f.close()
        try:
            os.unlink(marker)
        except OSError:
            pass


def _extract_without_ocr(*args) -> Extracted:
    """Wie _extract_job, aber ohne Texterkennung: wer sie braucht, meldet sich sofort mit OcrNotReady zurück."""
    global _WORKER_ENGINE
    engine, _WORKER_ENGINE = _WORKER_ENGINE, _LazyEngine("", off="ausgefallen")
    try:
        return _extract_job(*args)
    finally:
        _WORKER_ENGINE = engine


def _test_hang_now() -> bool:
    """Nur für Tests: mit BELEGSUCHE_TEST_HANG_ONCE_FLAG hängt die Datei nur beim ersten Versuch (wie ein
    gelegentlicher Hänger unter Last), sonst bei jedem."""
    flag = os.environ.get("BELEGSUCHE_TEST_HANG_ONCE_FLAG")
    if not flag:
        return True
    try:
        os.close(os.open(flag, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        return True
    except FileExistsError:
        return False


def _timed_out(marker: str) -> bool:
    """Hat der Arbeitsprozess wegen Zeitüberschreitung aufgegeben (siehe _extract_job)?"""
    try:
        return os.path.getsize(marker) > 0
    except OSError:
        return False


def _stall_timeout(r) -> float:
    """Zeitlimit ohne Fortschritt: beim Wiederholen einer hängenden Datei (allein) kürzer."""
    return min(STALL_TIMEOUT, STALL_TIMEOUT_RETRY) if _row_get(r, "hang_retry") else STALL_TIMEOUT


def _log_hang(con, r, marker: str) -> None:
    """Stapelspur einer hängenden Datei in HANG_LOG neben der Index-Datei sichern – der Ordner mit den
    Markierungsdateien wird am Ende des Laufs gelöscht, die Ursache wäre sonst nicht mehr zu sehen."""
    try:
        with open(marker, errors="replace") as f:
            trace = f.read(20000)
        db_file = con.execute("PRAGMA database_list").fetchone()[2]
        if not db_file:
            return
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        attempt = "Wiederholung allein" if _row_get(r, "hang_retry") else "erster Versuch"
        # Nie durch eine Verknüpfung (symbolisch oder hart) in eine andere Datei schreiben
        fd = os.open(os.path.join(os.path.dirname(db_file), HANG_LOG),
                     os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as out:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid():
                return
            os.fchmod(fd, 0o600)                 # enthält Dateinamen; frühere Versionen legten es lesbar für alle an
            out.write(f"--- {stamp}  {r['relpath']}  ({attempt}, Zeitlimit {_stall_timeout(r):g} s)\n{trace.rstrip()}\n\n")
    except Exception:
        pass   # nur zur Fehlersuche – darf das Einlesen nie stören


def _timeout_msg() -> str:
    t = STALL_TIMEOUT
    dauer = f"{t / 60:g} min" if t >= 120 else f"{t:g} s"
    return (f"Zeitlimit überschritten ({dauer} ohne Fortschritt) – Datei hängt beim Lesen oder bei der "
            "Texterkennung")


def _start_resource_tracker() -> None:
    """Hilfsprozess von multiprocessing so starten, dass auch er SIGHUP (Fenster schließen) übersteht."""
    import signal
    from multiprocessing import resource_tracker
    try:
        old = signal.signal(signal.SIGHUP, signal.SIG_IGN)   # wird beim Start vererbt
    except ValueError:   # nicht im Hauptthread
        return
    try:
        resource_tracker.ensure_running()
    finally:
        signal.signal(signal.SIGHUP, old)


class _HardStopProcess(SpawnProcess):
    """Arbeitsprozess, den der Pool mit SIGKILL statt SIGTERM beendet.

    Die Arbeitsprozesse ignorieren SIGTERM (Abmelden soll nicht als Absturz zählen). Stürzt einer ab, beendet
    concurrent.futures die übrigen aber mit terminate() und wartet dann – mit gesperrtem Pool – auf ihr Ende.
    Mit SIGTERM käme das nie: der Hauptprozess hinge beim Einreihen der nächsten Datei für immer."""

    def terminate(self):
        self.kill()


class _HardStopContext(SpawnContext):
    Process = _HardStopProcess


def _make_pool(engine_name: str, workers: int, temp_dir: str | None = None):
    from concurrent.futures import ProcessPoolExecutor
    _start_resource_tracker()
    return ProcessPoolExecutor(workers, mp_context=_HardStopContext(),
                               initializer=_init_worker, initargs=(engine_name, temp_dir),
                               max_tasks_per_child=MAX_TASKS_PER_WORKER)


def _kill_pool(pool) -> None:
    for p in list((getattr(pool, "_processes", None) or {}).values()):   # None: schon beendet
        try:
            p.kill()   # SIGKILL: die Arbeitsprozesse ignorieren SIGTERM
        except Exception:
            pass
    pool.shutdown(wait=False, cancel_futures=True)


def _process_parallel(con, todo, engine_name: str, workers: int, prog: _Progress) -> None:
    import shutil
    import tempfile
    # Markierungsdateien für Zeitüberschreitungen und Temp-Dateien der Arbeitsprozesse: in einem eigenen Ordner
    # im System-Temp, nie neben den Originalen; er wird am Ende des Laufs ganz entfernt
    marker_dir = tempfile.mkdtemp(prefix="belegsuche-")
    try:
        _process_parallel_run(con, todo, engine_name, workers, prog, marker_dir)
    finally:
        shutil.rmtree(marker_dir, ignore_errors=True)


def _process_parallel_run(con, todo, engine_name: str, workers: int, prog: _Progress, marker_dir: str) -> None:
    from collections import deque
    from concurrent.futures import FIRST_COMPLETED, wait
    from concurrent.futures.process import BrokenProcessPool

    queue = deque(todo)
    solo: deque = deque()      # nach einem Absturz: einzeln verarbeiten, damit nur die schuldige Datei zählt
    # gleicher Inhalt (Datei oder Mail-Anhang) ist gerade in Arbeit -> warten und danach übernehmen statt erneut
    # erkennen: sha256 -> wartende Dateien
    waiting: dict[str, list] = {}
    inflight: dict = {}        # future -> (row, stat, sha, t0, sha256 der Datei und ihrer noch unbekannten Anhänge)
    inflight_sha: set[str] = set()
    current = None             # Datei, die der Hauptprozess gerade vorbereitet
    crashed: list = []
    pool = _make_pool(engine_name, workers, marker_dir)
    solo_running = False
    ocr_failures = 0           # gescheiterte Proben der Texterkennung ohne eine gelungene Erkennung dazwischen
    broken_at_submit, broken_from_solo = None, False   # Datei, deren Einreihen der Absturz eines Prozesses verhinderte

    def marker(r) -> str:
        return os.path.join(marker_dir, f"{r['id']}.zeitlimit")

    def release(shas) -> None:
        """Dateien, die auf diesen Inhalt gewartet haben, wieder vorn einreihen."""
        for x in shas:
            for w in reversed(waiting.pop(x, [])):
                queue.appendleft(w)

    def release_all() -> None:
        release(list(waiting))

    def ocr_failed(reason) -> None:
        nonlocal ocr_failures
        ocr_failures += 1
        if ocr_failures >= OCR_PROBE_ATTEMPTS:
            prog.ocr_off(reason)
    try:
        while queue or solo or inflight or waiting:
            broken_at_submit = None
            while not solo_running and ((solo and not inflight) or (queue and not solo and len(inflight) < workers * 2)):
                from_solo = bool(solo)
                r = solo.popleft() if from_solo else queue.popleft()
                if _root_gone(r["root"]):
                    raise _RootLost(r["root"])
                current, t0 = r, time.time()
                try:
                    s, sha, res, reused, known, pending = _prepare(con, r)
                    prog.prepared[r["id"]] = s, sha
                    if res is not None:
                        prog.finish(r, s, sha, res, reused, t0)
                        current = None
                        continue
                except Exception as e:
                    prog.fail(r, e)
                    current = None
                    continue
                # Rückfall „nur Mailtext“ liest keine PDF-/Bild-Anhänge: dann wartet die Mail auf nichts davon
                blockers = {sha} if _safe_mode(r) else {sha, *pending}
                busy = blockers & inflight_sha
                if busy:
                    prog.back_to_pending(r)
                    current = None
                    waiting.setdefault(min(busy), []).append(r)
                    continue
                try:
                    fut = pool.submit(_extract_without_ocr if prog.ps.ocr_off else _extract_job, os.path.join(r["root"], r["relpath"]), marker(r),
                                      _stall_timeout(r), known, _safe_mode(r), r["root"])
                except BrokenProcessPool:
                    # Ein Arbeitsprozess ist abgestürzt, während diese Datei vorbereitet wurde
                    broken_at_submit, broken_from_solo = r, from_solo
                    current = None
                    break
                inflight[fut] = (r, s, sha, t0, blockers)
                current = None
                inflight_sha.update(blockers)
                solo_running = from_solo
            if broken_at_submit is not None and inflight:
                # Die Datei ist nicht schuld (sie lief noch gar nicht): ohne Versuch zurück, die Absturzfolgen zeigen
                # die laufenden Dateien (ihre Ergebnisse melden den kaputten Pool)
                prog.back_to_pending(broken_at_submit)
                (solo if broken_from_solo else queue).appendleft(broken_at_submit)
                broken_at_submit = None
            if not inflight and broken_at_submit is None:
                if waiting:
                    release_all()
                    continue
                if not queue and not solo:
                    break
                continue
            crashed = []
            if inflight:
                done, _ = wait(list(inflight), return_when=FIRST_COMPLETED)
                if not inflight.keys() - done:
                    solo_running = False
                for fut in done:
                    current = inflight[fut][0]   # vor dem pop festhalten: Abbruch kann jederzeit eintreffen
                    r, s, sha, t0, blockers = inflight.pop(fut)
                    inflight_sha.difference_update(blockers)
                    try:
                        res = fut.result()
                        prog.finish(r, s, sha, res, False, t0)
                        if any(p.source != "text" for p in (res.pages if isinstance(res, Extracted) else res[0])):
                            ocr_failures = 0
                    except BrokenProcessPool:
                        crashed.append(r)
                    except OcrNotReady as e:
                        if prog.ps.ocr_off is None:
                            ocr_failed(e)
                        if prog.ps.ocr_off:
                            prog.wait_for_ocr(r)
                        else:
                            prog.back_to_pending(r)
                            queue.appendleft(r)
                    except Exception as e:
                        prog.fail(r, e)
                    current = None
                    release(blockers)
            else:
                # Pool brach ohne laufende Datei (Prozess im Leerlauf beendet): diese Datei zählt den Versuch
                crashed, broken_at_submit = [broken_at_submit], None
            if crashed:
                # Ein Prozess ist abgestürzt: alle laufenden Dateien sind betroffen
                for fut, (r, s, sha, t0, _b) in list(inflight.items()):
                    crashed.append(r)
                inflight.clear()
                inflight_sha.clear()
                release_all()
                solo_running = False
                _kill_pool(pool)
                if any(_root_gone(r["root"]) for r in crashed):
                    raise _RootLost(crashed[0]["root"])   # SSD weg: die Dateien sind nicht schuld
                # Starb der Prozess, während er die Texterkennung ausprobierte? Waren mehrere Dateien in Arbeit, ist offen,
                # wer den Absturz ausgelöst hat: alle einzeln wiederholen, ohne Versuch zu zählen. Einzeln ist es klar.
                probing = [p for p in (marker(r) + PROBE_SUFFIX for r in crashed)
                           if prog.ps.ocr_off is None and os.path.exists(p)]
                if probing:
                    for p in probing:
                        os.unlink(p)
                    for r in crashed:
                        prog.back_to_pending(r)
                        solo.append(r)
                    if len(crashed) == 1:
                        ocr_failed("der Arbeitsprozess antwortet dabei nicht oder stürzt ab")
                    crashed = []
                pool = _make_pool(engine_name, workers, marker_dir)
                if not crashed:
                    continue
                hung = {r["id"] for r in crashed if _timed_out(marker(r))}
                if hung:
                    # Schuldige Datei(en) bekannt, die übrigen ohne Versuch zurück in die Reihe. Unter Last hängt
                    # Vision/pdfium gelegentlich bei Dateien, die allein in Sekunden durchgehen: die hängende Datei
                    # wird deshalb zuerst einmal allein wiederholt (kürzeres Zeitlimit). Hängt sie wieder, wird eine
                    # E-Mail nur mit dem Mailtext (ohne PDF-/Bild-Anhänge) eingelesen, jede andere Datei ist Fehler.
                    for r in crashed:
                        if r["id"] in hung:
                            _log_hang(con, r, marker(r))
                        if r["id"] in hung and not _row_get(r, "hang_retry") and not _safe_mode(r):
                            con.execute("UPDATE files SET status='pending' WHERE id=?", (r["id"],))
                            con.commit()
                            solo.append(dict(r) | {"hang_retry": True})
                            prog.log(f"   {r['relpath']} – Zeitlimit, wird allein wiederholt")
                        elif r["id"] in hung and _is_mail(r) and not _safe_mode(r):
                            con.execute("UPDATE files SET status='pending' WHERE id=?", (r["id"],))
                            con.commit()
                            solo.append(dict(r) | {"safe": True})
                            prog.log(f"   {r['relpath']} – Zeitlimit beim Lesen der Anhänge, "
                                     "wird nur mit dem Mailtext eingelesen")
                        elif r["id"] in hung:
                            prog.fail(r, ExtractError(_timeout_msg()), final=True)
                    for r in reversed([r for r in crashed if r["id"] not in hung]):
                        prog.back_to_pending(r)
                        queue.appendleft(r)
                    crashed = []
                    continue
                for r in crashed:
                    att = con.execute("SELECT attempts FROM files WHERE id=?", (r["id"],)).fetchone()[0]
                    if att >= MAX_ATTEMPTS:
                        prog.fail(r, ExtractError("Programm ist bei dieser Datei mehrfach abgebrochen"), final=True)
                    else:
                        con.execute("UPDATE files SET status='pending' WHERE id=?", (r["id"],))
                        con.commit()
                        solo.append(dict(r) | {"attempts": att})
                crashed = []
                prog.log(f"   Ein Verarbeitungsprozess ist abgestürzt – {len(solo)} Datei(en) werden einzeln wiederholt.")
    except BaseException as e:
        # nur Dateien, die noch 'processing' sind, gehen zurück (back_to_pending prüft das)
        for r in [current, broken_at_submit, *(v[0] for v in inflight.values()), *crashed]:
            if r is not None:
                prog.back_to_pending(r)
        _kill_pool(pool)
        if isinstance(e, _RootLost):
            prog.stop(ROOT_LOST_MSG, root_lost=True)
        elif not isinstance(e, KeyboardInterrupt):
            raise
        else:
            prog.stop("Unterbrochen. Beim nächsten Start geht es mit den offenen Dateien weiter.")
        return
    try:
        pool.shutdown(wait=True)
    except KeyboardInterrupt:   # alles erledigt, nur das Aufräumen wurde unterbrochen
        _kill_pool(pool)
        prog.ps.interrupted = True


# --- umbenannte und verschobene Dateien ----------------------------------------------------

def _replaced_by(old: str, new: str, target) -> bool:
    """Liegt `new` noch so vor, wie es eingelesen wurde (target: Eintrag), und unter `old` nichts mehr – oder nur noch
    dieselbe Datei (gleiche Kennung, z. B. nach reiner Änderung von Groß/Klein auf APFS)? Ein nicht lesbarer alter
    Pfad gilt nicht als frei."""
    try:
        n = os.lstat(new)
    except OSError:
        return False
    if not stat.S_ISREG(n.st_mode) or (n.st_size, n.st_mtime) != (target["size"], target["mtime"]) \
            or target["change_mark"] not in (None, _change_mark(n)):
        return False
    try:
        o = os.lstat(old)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return (o.st_dev, o.st_ino) == (n.st_dev, n.st_ino)


def prune_renamed(con, root_id: int, root_path: str, log: Callable[[str], None] = print) -> int:
    """Einträge entfernen, deren Datei nur umbenannt oder innerhalb des Ordners verschoben wurde.

    Erst nach dem Verarbeiten aufrufen, wenn die SHA-256 der neuen Dateien feststehen. Umbenannt heißt: derselbe
    Inhalt ist im selben Ordner unter einem anderen Pfad fertig eingelesen (Text übernommen), und unter dem alten
    Pfad liegt wirklich nichts mehr. Nicht angefasst werden: fertig eingelesene Dubletten, fehlende Dateien ohne
    Gegenstück und alles in einem Ordner, der nicht erreichbar oder leer ist (SSD abgezogen).
    Hält die Löschsicherung Einträge zurück (Massenumbenennung, aber auch eine Teilkopie), genügt gleicher Inhalt
    nicht, sonst hebelte jede vorhandene Dublette sie aus: Es muss nachweislich dieselbe Datei sein (gleiche Kennung
    im Dateisystem, file_key). Das gilt auch, wenn die neuen Namen erst in späteren Läufen eingelesen werden.
    Rückgabe: Anzahl entfernter Einträge.
    """
    if _root_gone(root_path):
        return 0
    target = "d.relpath, d.size, d.mtime, d.change_mark"
    has_text = ("(EXISTS (SELECT 1 FROM pages p WHERE p.file_id = d.id)"
                " OR NOT EXISTS (SELECT 1 FROM pages p WHERE p.file_id = ?))")
    removed = found_again = 0

    def drop(m, d) -> bool:
        nonlocal removed
        if not _replaced_by(os.path.join(root_path, m["relpath"]), os.path.join(root_path, d["relpath"]), d):
            return False
        dbm.delete_search_rows(con, m["id"])
        con.execute("DELETE FROM files WHERE id = ?", (m["id"],))   # Seiten per ON DELETE CASCADE
        removed += 1
        log(f"   umbenannt/verschoben: {m['relpath']} → {d['relpath']}")
        return True

    for m in con.execute("SELECT id, relpath, sha256 FROM files WHERE root_id = ? AND status = 'missing'"
                         " AND sha256 IS NOT NULL ORDER BY relpath", (root_id,)).fetchall():
        # Gegenstück muss Seiten haben, wenn der alte Eintrag welche hat: nie Text wegwerfen, der sonst fehlt
        for d in con.execute(f"SELECT {target} FROM files d WHERE d.root_id = ? AND d.sha256 = ? AND d.status = 'done'"
                             f" AND d.id != ? AND {has_text} ORDER BY d.relpath",
                             (root_id, m["sha256"], m["id"], m["id"])).fetchall():
            if drop(m, d):
                break
    held = con.execute("SELECT id, relpath, sha256, file_key FROM files WHERE root_id = ? AND held_id IS NOT NULL"
                       " AND status != 'missing' AND sha256 IS NOT NULL AND file_key IS NOT NULL ORDER BY relpath",
                       (root_id,)).fetchall()
    if held:
        done = {(d["sha256"], d["file_key"]): d["id"] for d in con.execute(
            "SELECT id, sha256, file_key FROM files WHERE root_id = ? AND status = 'done' AND held_id IS NULL", (root_id,))}
        for m in held:
            if (found := done.get((m["sha256"], m["file_key"]))) is not None:
                d = con.execute(f"SELECT {target} FROM files d WHERE d.id = ? AND {has_text}", (found, m["id"])).fetchone()
                if d is not None:
                    found_again += drop(m, d)
        if found_again:
            key = f"held_renamed:{root_id}"
            dbm.set_meta(con, key, str(int(dbm.get_meta(con, key) or 0) + found_again))
    if removed:
        dbm.bump_generation(con)
    con.commit()
    return removed


def check_temp_outside(roots) -> None:
    """Temp-Dateien (Zeitlimit-Markierungen, HEIC für sips, Arbeitsordner von textutil) dürfen nie in einem
    eingelesenen Ordner landen: liegt TMPDIR darin, wird nicht eingelesen."""
    import tempfile
    tmp = tempfile.gettempdir()
    for root in roots:
        if dbm.path_inside(tmp, root):
            raise SystemExit(f"Der Temp-Ordner ({tmp}) liegt im eingelesenen Ordner {root} – dort wird nichts "
                             "geschrieben. TMPDIR auf einen anderen Ordner setzen.")


def _count_outdated(con, root_ids: list[int] | None, notes: tuple[str, ...] | None = None) -> int:
    """Offene Mails mit einem Teil aus einer früheren Version (werden in diesem Lauf neu gelesen)."""
    if not dbm.has_table(con, "parts"):
        return 0
    scope, args = _root_scope(root_ids)
    notes = dbm.OUTDATED_PART_NOTES if notes is None else notes
    placeholders = ",".join("?" for _ in notes)
    return con.execute(f"SELECT count(*) FROM files WHERE status = 'pending'{scope} AND id IN"
                       f" (SELECT file_id FROM parts WHERE note IN ({placeholders}))", (*args, *notes)).fetchone()[0]


def run_index(con, folders: list[str], engine_name: str = "apple", confirm_missing: bool = False,
              limit: int | None = None, log: Callable[[str], None] = print, engine=None, workers: int = 1,
              retry: bool = False, refresh_mail_heads: bool = False):
    """Ordner eintragen, durchgehen und offene Dateien verarbeiten.

    retry: Dateien mit Fehler (außer passwortgeschützten) vorher erneut als offen markieren.
    refresh_mail_heads: Mails mit einem Kopfvermerk einer früheren Version neu lesen (flag_stale_mail_heads).
    """
    ids = [add_root(con, f, log) for f in folders]
    roots = con.execute("SELECT id, path FROM roots ORDER BY id").fetchall()
    if folders:
        roots = [r for r in roots if r["id"] in ids]
    check_temp_outside(r["path"] for r in roots)
    scans = [scan_root(con, r["id"], r["path"], confirm_missing, log) for r in roots]
    for s in scans:
        if s.online:
            log(f"{s.root}: {s.seen} Dateien – {s.new} neu, {s.changed} geändert, {s.restored} wieder da, "
                f"{s.missing} fehlen, {s.unsupported} nicht unterstützt")
            if s.reactivated:
                log(f"   {s.reactivated} bisher nicht unterstützte Dateien (E-Mail, Word) werden jetzt eingelesen")
        for e in s.dir_errors[:10]:
            log(f"   nicht lesbar: {e}")
        if s.unsettled:
            log(f"   {s.unsettled} Datei(en) wurden gerade erst geschrieben und werden beim nächsten Lauf verglichen")
    scope = ids if folders else None
    _repair_legacy_mail_parts(con, scope)
    _repair_truncated_reuse(con, scope)
    _refresh_unresolved_links(con, scope)
    if refresh_mail_heads:
        flag_stale_mail_heads(con, scope)
    # Mails mit einer nur vermerkten winmail.dat (Format 10, auch von einem älteren Lauf nach der Umstellung)
    dbm.mark_outdated_mails(con, scope)
    con.commit()
    stale_heads = _count_outdated(con, scope, (dbm.STALE_MAIL_HEAD_NOTE,))
    if stale_heads:
        log(f"{stale_heads} E-Mail(s) mit einem Kopfvermerk einer früheren Version werden neu gelesen "
            "(schon erkannte Seiten werden übernommen).")
    outdated = _count_outdated(con, scope, dbm.OUTDATED_PART_NOTES[:1])
    if outdated:
        log(f"{outdated} E-Mail(s) mit winmail.dat werden neu gelesen – die Anhänge darin werden jetzt ausgewertet "
            "(schon erkannte Seiten werden übernommen).")
    legacy = _count_outdated(con, scope, (dbm.LEGACY_CLASSIFICATION_NOTE,))
    if legacy:
        log(f"{legacy} E-Mail(s) mit früher nicht erkannten Anhängen werden neu gelesen "
            "(schon erkannte Seiten werden übernommen).")
    truncated = _count_outdated(con, scope, (dbm.TRUNCATED_REUSE_NOTE,))
    if truncated:
        log(f"{truncated} E-Mail(s) mit früher gekürzt übernommenen Anhängen werden neu gelesen.")
    retried = retry_errors(con, root_ids=scope) if retry else 0
    if retried:
        log(f"{retried} Datei(en) mit Fehler werden erneut versucht.")
    try:
        ps = process_pending(con, engine_name, limit, log, engine, workers, root_ids=scope,
                             skip_ids={i for s in scans for i in s._protected_ids},
                             skip_roots={r["id"] for r, s in zip(roots, scans) if not s.online})
    finally:
        con.rollback()
        _sync_search_rows(con)
    ps.retried = retried
    if ps.protected:
        log(f"{ps.protected} offene Datei(en) waren nicht prüfbar (Ordner unvollständig oder nicht lesbar) und "
            "bleiben unverändert.")
    for r, s in zip(roots, scans):
        if s.online:
            s.renamed = prune_renamed(con, r["id"], r["path"], log)
    return scans, ps
