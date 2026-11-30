"""Absichern (Paket 2): Löschsicherung auf allen Wegen, Fehlerdateien im Suchindex, neu kopierte Dateien, Probe der
Texterkennung, Hängerprotokoll. Nur erfundene Daten, keine echte Texterkennung."""
from __future__ import annotations

import os
import pickle
import shutil
import sqlite3
import stat
import subprocess
import sys
import unicodedata
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from belegsuche import cli
from belegsuche import db as dbm
from belegsuche import indexer, search
from belegsuche.extract import ExtractError, PageText
from belegsuche.ocr import OcrResult
from belegsuche.search import Searcher

from .conftest import make_eml, text_image, tree_state


def quiet(_):
    pass


@pytest.fixture
def welt(tmp_path, monkeypatch):
    """Ordner mit Textdateien, die sich als PDF ausgeben: eine Datei, eine Seite. „KAPUTT“ im Text = Lesefehler."""
    root = tmp_path / "belege"
    root.mkdir()
    gelesen = []

    def extract(path, engine):
        gelesen.append(path.name)
        text = path.read_text()
        if text.startswith("KAPUTT"):
            raise ExtractError("PDF beschädigt oder nicht lesbar (Test)")
        return [PageText(i, t, "text", None) for i, t in enumerate(text.split("\f"), 1)], []

    monkeypatch.setattr(indexer, "extract_with_notes", extract)
    monkeypatch.setattr(indexer, "SETTLE_SECONDS", 0)             # die Testdateien sind alle gerade erst geschrieben
    db = tmp_path / "ablage" / "index.db"
    con = dbm.connect(db)
    w = SimpleNamespace(root=root, db=db, con=con, gelesen=gelesen, log=[])

    def lauf(*ordner, **kw):
        w.log.clear()
        return indexer.run_index(con, [str(o) for o in ordner], engine=kw.pop("engine", object()),
                                 log=w.log.append, **kw)

    w.lauf = lauf
    w.status = lambda: {r["relpath"]: r["status"] for r in con.execute("SELECT relpath, status FROM files")}
    w.treffer = lambda q="Kowalski": sorted(h.filename for h in Searcher(db).search(q, limit=100).hits)
    w.generation = lambda: int(dbm.get_meta(con, "generation"))
    yield w
    con.close()


def viele(root, n, ab=0):
    root.mkdir(parents=True, exist_ok=True)
    for i in range(ab, ab + n):
        (root / f"r{i:02d}.pdf").write_text(f"Dachdecker Kowalski Rechnung Nummer {i}")


def oeffnen(w, sql="1"):
    """Wie nach einer Änderung oder einem Neu-Lesen-Auftrag: durchsuchbar, aber wieder offen."""
    w.con.execute(f"UPDATE files SET status='pending' WHERE {sql}")
    w.con.commit()


def fts_zeilen(con, relpath):
    return con.execute("SELECT count(*) FROM fts WHERE rowid IN (SELECT p.id FROM pages p JOIN files f"
                       " ON f.id=p.file_id WHERE f.relpath=?)", (relpath,)).fetchone()[0]


# --- Löschsicherung, Weg 1: zurückgehaltene Dateien werden nicht verarbeitet --------------------

def test_zurueckgehaltene_offene_dateien_bleiben_durchsuchbar(welt):
    viele(welt.root, 20)
    welt.lauf(welt.root)
    oeffnen(welt)
    for i in range(19):
        (welt.root / f"r{i:02d}.pdf").unlink()
    scans, ps = welt.lauf()
    assert scans[0].missing_held_back == 19 and scans[0].missing == 0
    assert ps.protected == 19 and ps.done == 1 and ps.errors == 0
    assert len(welt.treffer()) == 20
    assert list(welt.status().values()).count("missing") == 0
    assert any("19 offene Datei(en) waren nicht prüfbar" in s for s in welt.log)
    scans, _ = welt.lauf(confirm_missing=True)                   # ausdrücklich bestätigt: dann doch
    assert scans[0].missing == 19 and len(welt.treffer()) == 1


def test_zurueckgehaltene_zaehlen_nicht_zum_limit(welt):
    viele(welt.root, 20)
    welt.lauf(welt.root)
    for i in range(19):
        (welt.root / f"r{i:02d}.pdf").unlink()
    oeffnen(welt)
    (welt.root / "z-neu.pdf").write_text("Gartenpflege Grünwerk")
    _, ps = welt.lauf(limit=2)
    assert ps.done == 2 and welt.treffer("Grünwerk") == ["z-neu.pdf"]


def test_zweiter_ordner_wird_trotzdem_eingelesen(welt, tmp_path):
    zwei = tmp_path / "zwei"
    viele(welt.root, 20)
    viele(zwei, 1, ab=50)
    welt.lauf(welt.root, zwei)
    oeffnen(welt)
    for i in range(19):
        (welt.root / f"r{i:02d}.pdf").unlink()
    (zwei / "neu.pdf").write_text("Gartenpflege Grünwerk")
    _, ps = welt.lauf()
    assert ps.protected == 19 and ps.done == 3
    assert welt.treffer("Grünwerk") == ["neu.pdf"] and len(welt.treffer()) == 21


@pytest.mark.parametrize("rest", [None, ".DS_Store", ".fseventsd/x"], ids=["leer", "DS_Store", "versteckter Ordner"])
def test_leerer_einhaengepunkt_mit_versteckten_dateien(welt, rest):
    viele(welt.root, 3)
    welt.lauf(welt.root)
    oeffnen(welt)
    shutil.rmtree(welt.root)
    welt.root.mkdir()
    if rest:
        (welt.root / rest).parent.mkdir(exist_ok=True)
        (welt.root / rest).write_bytes(b"\0")
    assert indexer._root_gone(str(welt.root))
    scans, ps = welt.lauf()
    assert scans[0].missing_held_back == 3 and ps.protected == 3 and ps.errors == 0
    assert set(welt.status().values()) == {"pending"} and len(welt.treffer()) == 3


def test_ordner_mit_echtem_inhalt_gilt_nicht_als_weg(tmp_path):
    (tmp_path / ".DS_Store").write_bytes(b"\0")
    (tmp_path / "Ordner").mkdir()
    assert not indexer._root_gone(str(tmp_path))
    assert indexer._root_gone(str(tmp_path / "gibtsnicht"))


def test_beim_abgleich_getrennter_ordner_wird_nicht_ungeprueft_verarbeitet(welt, tmp_path, monkeypatch):
    """Der erste Ordner kommt erst nach dem Abgleich wieder – vielleicht nur als Teilkopie."""
    zwei = tmp_path / "zwei"
    viele(welt.root, 2)
    viele(zwei, 1, ab=50)
    welt.lauf(welt.root, zwei)
    oeffnen(welt)
    weg = tmp_path / "abgezogen"
    welt.root.rename(weg)
    echt = indexer._reset_crashed

    def wieder_da(*a, **kw):
        weg.rename(welt.root)
        (welt.root / "r00.pdf").write_text("")
        return echt(*a, **kw)

    monkeypatch.setattr(indexer, "_reset_crashed", wieder_da)
    _, ps = welt.lauf()
    assert ps.done == 1 and ps.skipped_offline == 2 and len(welt.treffer()) == 3


# --- Absturzreste: erst prüfen, dann als Fehler werten --------------------------------------------

def abgestuerzt(w, wo="1", versuche=3):
    w.con.execute(f"UPDATE files SET status='processing', attempts={versuche} WHERE {wo}")
    w.con.commit()


@pytest.mark.parametrize("wie", ["zurückgehalten", "getrennt", "leer"])
def test_absturzreste_in_nicht_pruefbaren_ordnern_bleiben_durchsuchbar(welt, tmp_path, wie):
    viele(welt.root, 20)
    welt.lauf(welt.root)
    abgestuerzt(welt)
    if wie == "zurückgehalten":
        for i in range(19):
            (welt.root / f"r{i:02d}.pdf").unlink()
    else:
        welt.root.rename(tmp_path / "abgezogen")
        if wie == "leer":
            welt.root.mkdir()
            (welt.root / ".DS_Store").write_bytes(b"\0")
    _, ps = welt.lauf()
    assert len(welt.treffer()) == (19 if wie == "zurückgehalten" else 20) and ps.errors == 0
    assert list(welt.status().values()).count("error") == (1 if wie == "zurückgehalten" else 0)


def test_absturzreste_ohne_abgleich_in_getrenntem_ordner(welt, tmp_path):
    viele(welt.root, 2)
    welt.lauf(welt.root)
    abgestuerzt(welt)
    welt.root.rename(tmp_path / "abgezogen")
    indexer.process_pending(welt.con, engine=object(), log=quiet)
    assert set(welt.status().values()) == {"processing"} and len(welt.treffer()) == 2


def test_absturzreste_eines_erst_nach_dem_abgleich_verbundenen_ordners(welt, tmp_path, monkeypatch):
    viele(welt.root, 2)
    welt.lauf(welt.root)
    abgestuerzt(welt)
    weg = tmp_path / "abgezogen"
    welt.root.rename(weg)
    echt = indexer._reset_crashed
    monkeypatch.setattr(indexer, "_reset_crashed", lambda *a, **kw: weg.rename(welt.root) and echt(*a, **kw))
    welt.lauf()
    assert welt.root.is_dir() and set(welt.status().values()) == {"processing"} and len(welt.treffer()) == 2


@pytest.mark.parametrize("versuche", [1, 3])
def test_ersatzdatei_erbt_die_abstuerze_ihres_vorgaengers_nicht(welt, versuche):
    a = welt.root / "a.pdf"
    a.write_text("Dachdecker Kowalski")
    welt.lauf(welt.root)
    abgestuerzt(welt, versuche=versuche)
    neu_kopieren(a, "Gartenpflege Grünw")
    _, ps = welt.lauf()
    assert ps.done == 1 and ps.errors == 0 and welt.treffer("Grünw") == ["a.pdf"]


def test_weniger_abstuerze_sind_nur_offen(welt):
    viele(welt.root, 2)
    welt.lauf(welt.root)
    abgestuerzt(welt, versuche=2)
    welt.lauf(limit=0)
    assert set(welt.status().values()) == {"pending"}


# --- Weg 2: Umbenennungen trotz Löschsicherung ----------------------------------------------------

def weg_und_dublette(welt):
    """14 von 21 Dateien fehlen (zurückgehalten); r00 hat eine inhaltsgleiche Kopie, die da ist."""
    viele(welt.root, 20)
    shutil.copy2(welt.root / "r00.pdf", welt.root / "kopie.pdf")
    welt.lauf(welt.root)
    for i in range(14):
        (welt.root / f"r{i:02d}.pdf").unlink()


@pytest.mark.parametrize("anlass", ["nichts", "Zeit geändert", "neue Kopie", "überschrieben"])
def test_eine_dublette_beweist_keine_umbenennung(welt, anlass):
    weg_und_dublette(welt)
    text = (welt.root / "kopie.pdf").read_text()
    for i in range(3):
        if anlass == "Zeit geändert":
            os.utime(welt.root / "kopie.pdf", (1_600_000_000 + i, 1_600_000_000 + i))
        elif anlass == "neue Kopie":
            (welt.root / f"neu{i}.pdf").write_text(text)
        elif anlass == "überschrieben":
            (welt.root / "r20.pdf").write_text(text)
        scans, _ = welt.lauf()
        assert scans[0].missing_held_back == 14 and scans[0].missing == 0 and scans[0].renamed == 0
    assert {f"r{i:02d}.pdf" for i in range(14)} <= set(welt.status())


def test_umbenannter_ordner_wird_trotz_loeschsicherung_erkannt(welt):
    viele(welt.root / "alt", 20)
    for i in range(3):                                            # Dubletten untereinander, dazu eine nicht lesbare Art
        shutil.copy2(welt.root / "alt" / "r00.pdf", welt.root / "alt" / f"k{i}.pdf")
    (welt.root / "alt" / "Liste.xlsx").write_bytes(b"PK")
    (welt.root / "alt" / "kaputt.pdf").write_text("KAPUTT")
    welt.lauf(welt.root)
    (welt.root / "alt").rename(welt.root / "neu")
    scans, ps = welt.lauf()
    assert scans[0].missing_held_back == 25 and scans[0].renamed == 23 and ps.reused == 23
    assert len(welt.treffer()) == 20                              # r00 und seine drei Kopien sind ein Treffer
    scans, _ = welt.lauf()                                        # der Rest hat keinen Text: regulär fehlend
    assert scans[0].missing_held_back == 0 and scans[0].missing == 2 and len(welt.treffer()) == 20
    assert {v for k, v in welt.status().items() if k.startswith("alt/")} == {"missing"}


@pytest.mark.parametrize("limit", [1, 3, 7])
def test_umbenennung_in_schritten_verliert_keinen_treffer(welt, limit):
    viele(welt.root / "alt", 20)
    welt.lauf(welt.root)
    (welt.root / "alt").rename(welt.root / "neu")
    for lauf in range(1, 40):
        scans, ps = welt.lauf(limit=limit)
        assert len(welt.treffer()) == 20, lauf
        assert scans[0].missing == 0
        if ps.done == 0:
            break
    assert set(welt.status()) == {f"neu/r{i:02d}.pdf" for i in range(20)}


def test_wenige_umbenannt_viele_weg_und_unterbrochen(welt, monkeypatch):
    viele(welt.root, 20)
    welt.lauf(welt.root)
    for i in range(3):
        (welt.root / f"r{i:02d}.pdf").rename(welt.root / f"z{i:02d}.pdf")
    for i in range(3, 17):
        (welt.root / f"r{i:02d}.pdf").unlink()
    with monkeypatch.context() as m:                              # bricht zwischen Abgleich und Verarbeitung ab
        m.setattr(indexer, "process_pending", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            welt.lauf()
    welt.lauf(limit=1)
    welt.lauf()
    scans, _ = welt.lauf()
    assert scans[0].missing_held_back == 14 and scans[0].missing == 0
    assert {p for p in welt.status() if p < "r03"} == set() and len(welt.treffer()) == 20


def test_zweiter_lauf_hebt_die_loeschsicherung_nicht_auf(welt):
    viele(welt.root, 20)
    welt.lauf(welt.root)
    for i in range(12):
        (welt.root / f"r{i:02d}.pdf").unlink()
    viele(welt.root, 30, ab=50)                                   # viele andere kommen hinzu
    for _ in range(3):
        scans, _ = welt.lauf(limit=0)
        assert scans[0].missing_held_back == 12 and scans[0].missing == 0
    scans, _ = welt.lauf()
    assert scans[0].missing_held_back == 12 and len(welt.treffer()) == 50
    scans, _ = welt.lauf(confirm_missing=True)
    assert scans[0].missing == 12 and len(welt.treffer()) == 38
    assert welt.con.execute("SELECT count(*) FROM files WHERE held_id IS NOT NULL").fetchone()[0] == 0


def test_abgebrochener_abgleich_zaehlt_nicht_zum_bisherigen_bestand(welt, monkeypatch):
    """Der erste Teil der neuen Namen steht schon im Index, wenn der Abgleich abbricht."""
    viele(welt.root / "b-alt", 40)
    viele(welt.root / "c", 20, ab=50)
    welt.lauf(welt.root)
    (welt.root / "b-alt").rename(welt.root / "a-neu")
    echt, n = os.stat, [0]

    def abbruch(path, *a, **kw):
        if "a-neu" in str(path) and kw.get("follow_symlinks") is False:
            n[0] += 1
            if n[0] == 35:
                welt.con.commit()                                  # wie der Zwischenstand nach je 2.000 Dateien
                raise KeyboardInterrupt
        return echt(path, *a, **kw)

    with monkeypatch.context() as m:
        m.setattr(indexer.os, "stat", abbruch)
        with pytest.raises(KeyboardInterrupt):
            welt.lauf()
    for _ in range(2):
        scans, _ = welt.lauf(limit=0)
        assert scans[0].missing == 0 and scans[0].missing_held_back == 40 and len(welt.treffer()) == 60
    welt.lauf()
    assert {p for p in welt.status() if p[0] != "c"} == {f"a-neu/r{i:02d}.pdf" for i in range(40)}
    assert len(welt.treffer()) == 60
    assert [r[0] for r in welt.con.execute("SELECT key FROM meta WHERE key LIKE 'scan_base%'")] == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root darf alles lesen")
def test_zusaetzlicher_lesefehler_hebt_die_loeschsicherung_nicht_auf(welt):
    viele(welt.root / "a", 12)
    viele(welt.root / "b", 8, ab=50)
    welt.lauf(welt.root)
    for p in [*sorted((welt.root / "a").iterdir())[:7], *(welt.root / "b").iterdir()]:
        p.unlink()
    scans, _ = welt.lauf()
    assert scans[0].missing_held_back == 15
    (welt.root / "b").chmod(0)
    try:
        scans, _ = welt.lauf()
    finally:
        (welt.root / "b").chmod(0o755)
    assert scans[0].missing == 0 and scans[0].missing_held_back == 7 and len(welt.treffer()) == 20


def test_umbenannt_und_einige_geloescht_loest_sich_auf(welt):
    viele(welt.root / "alt", 20)
    welt.lauf(welt.root)
    for p in sorted((welt.root / "alt").iterdir())[16:]:
        p.unlink()
    (welt.root / "alt").rename(welt.root / "neu")
    scans, _ = welt.lauf()
    assert scans[0].missing_held_back == 20 and scans[0].renamed == 16 and len(welt.treffer()) == 20
    scans, _ = welt.lauf()                                        # 16 von 20 sind nachweislich da: die vier sind gelöscht
    assert scans[0].missing == 4 and scans[0].missing_held_back == 0 and len(welt.treffer()) == 16
    scans, _ = welt.lauf()
    assert scans[0].missing_held_back == 0 and not any("Achtung" in s for s in welt.log)
    assert [r[0] for r in welt.con.execute("SELECT key FROM meta WHERE key LIKE 'held_renamed%'")] == []


def test_schrittweise_umbenanntes_zaehlt_ueber_mehrere_laeufe_als_vorhanden(welt):
    viele(welt.root / "alt", 20)
    welt.lauf(welt.root)
    for p in sorted((welt.root / "alt").iterdir())[12:]:
        p.unlink()
    (welt.root / "alt").rename(welt.root / "neu")
    for erwartet in (20, 14):
        scans, _ = welt.lauf(limit=6)
        assert scans[0].missing_held_back == erwartet and scans[0].renamed == 6 and len(welt.treffer()) == 20
    scans, _ = welt.lauf()                                        # 12 von 20 sind da, 8 gelöscht
    assert scans[0].missing_held_back == 0 and scans[0].missing == 8 and len(welt.treffer()) == 12


def test_ein_neuer_massenausfall_wird_auch_bei_alten_resten_zurueckgehalten(welt, tmp_path):
    viele(welt.root, 20)
    welt.lauf(welt.root)
    lager = tmp_path / "lager"
    lager.mkdir()
    for i in range(12):
        (welt.root / f"r{i:02d}.pdf").rename(lager / f"r{i:02d}.pdf")
    welt.lauf()
    for i in range(100):
        (welt.root / f"n{i:03d}.pdf").write_text(f"Gartenpflege Kowalski {i}")
    welt.lauf()
    for i in range(1, 12):
        (lager / f"r{i:02d}.pdf").rename(welt.root / f"r{i:02d}.pdf")
    for i in range(90):
        (welt.root / f"n{i:03d}.pdf").unlink()
    scans, _ = welt.lauf()
    assert scans[0].missing == 0 and scans[0].missing_held_back == 91


@pytest.mark.skipif(os.geteuid() == 0, reason="root darf alles lesen")
def test_nicht_lesbares_zaehlt_zur_groesse_aber_nicht_zum_vergleich(welt):
    viele(welt.root / "zu", 4)
    viele(welt.root, 16, ab=20)
    welt.lauf(welt.root)
    for i in range(20, 30):
        (welt.root / f"r{i:02d}.pdf").unlink()
    (welt.root / "zu").chmod(0)
    try:
        scans, _ = welt.lauf()
    finally:
        (welt.root / "zu").chmod(0o755)
    assert scans[0].missing == 0 and scans[0].missing_held_back == 10   # 10 von 16 prüfbaren


def test_spaetere_zugaenge_verlaengern_das_zurueckhalten_nicht(welt, tmp_path):
    viele(welt.root, 20)
    welt.lauf(welt.root)
    lager = tmp_path / "lager"
    lager.mkdir()
    for i in range(12):
        (welt.root / f"r{i:02d}.pdf").rename(lager / f"r{i:02d}.pdf")
    welt.lauf()
    for i in range(100):
        (welt.root / f"n{i:03d}.pdf").write_text(f"Gartenpflege Kowalski {i}")
    welt.lauf()
    for i in range(1, 12):
        (lager / f"r{i:02d}.pdf").rename(welt.root / f"r{i:02d}.pdf")
    for i in range(20):
        (welt.root / f"n{i:03d}.pdf").unlink()
    scans, _ = welt.lauf()                                        # 19 von 20 alten und 80 von 100 neuen sind da
    assert scans[0].missing_held_back == 0 and scans[0].missing == 21


def test_spaeter_verschwundene_neuzugaenge_sind_auch_geschuetzt(welt):
    viele(welt.root, 20)
    welt.lauf(welt.root)
    for i in range(12):
        (welt.root / f"r{i:02d}.pdf").unlink()
    welt.lauf()
    viele(welt.root, 30, ab=50)
    welt.lauf()
    for i in range(50, 80):
        (welt.root / f"r{i:02d}.pdf").unlink()
    scans, _ = welt.lauf()
    assert scans[0].missing == 0 and scans[0].missing_held_back == 42 and len(welt.treffer()) == 50


def test_umbenannte_unter_der_haelfte_warten_auf_ihr_gegenstueck(welt):
    """Schon aufgelöstes Zurückhalten: was nachweislich nur umbenannt ist, behält seinen Treffer, bis es gelesen ist."""
    viele(welt.root / "alt", 20)
    welt.lauf(welt.root)
    (welt.root / "alt").rename(welt.root / "neu")
    welt.lauf(limit=15)
    oeffnen(welt, "relpath LIKE 'alt/%'")
    scans, ps = welt.lauf(limit=0)
    assert ps.protected == 5 and scans[0].missing == 0 and scans[0].missing_held_back == 0 and len(welt.treffer()) == 20
    assert any("5 umbenannte Datei(en) warten" in s for s in welt.log)
    scans, _ = welt.lauf(confirm_missing=True, limit=0)           # ausdrücklich bestätigt
    assert scans[0].missing == 5


def test_aktive_loeschsicherung_bremst_den_abgleich_nicht(welt, monkeypatch):
    n = 20000
    welt.con.execute("INSERT INTO roots(id, path) VALUES (1, ?)", (str(welt.root),))
    (welt.root / "da.pdf").write_text("x")
    welt.con.executemany("INSERT INTO files(root_id, relpath, status, sha256, file_key, held_id, size, mtime)"
                         " VALUES (1, ?, 'done', ?, ?, ?, 1, 1)", [(f"{i}.pdf", str(i), str(i), n) for i in range(n)])
    welt.con.commit()
    start = indexer.time.process_time()
    st_ = indexer.scan_root(welt.con, 1, str(welt.root), log=quiet)
    assert st_.missing_held_back == n and indexer.time.process_time() - start < 2   # quadratisch wären es > 5 s


def test_wiedergekehrte_dateien_heben_das_zurueckhalten_auf(welt, tmp_path):
    viele(welt.root, 20)
    welt.lauf(welt.root)
    lager = tmp_path / "lager"
    lager.mkdir()
    for i in range(12):
        (welt.root / f"r{i:02d}.pdf").rename(lager / f"r{i:02d}.pdf")
    welt.lauf()
    for i in range(1, 12):
        (lager / f"r{i:02d}.pdf").rename(welt.root / f"r{i:02d}.pdf")
    scans, _ = welt.lauf()                                        # nur noch eine von 20 fehlt: wirklich gelöscht
    assert scans[0].missing_held_back == 0 and scans[0].missing == 1 and len(welt.treffer()) == 19
    assert welt.con.execute("SELECT count(*) FROM files WHERE held_id IS NOT NULL").fetchone()[0] == 0


def test_kleiner_geleerter_ordner_bleibt_nicht_haengen(welt):
    """Ohne echte Massenlöschung (unter 20 Dateien) gilt nach dem Wiederbefüllen die normale Regel."""
    viele(welt.root, 3)
    welt.lauf(welt.root)
    for i in range(3):
        (welt.root / f"r{i:02d}.pdf").unlink()
    scans, _ = welt.lauf()
    assert scans[0].missing_held_back == 3
    viele(welt.root, 2, ab=50)
    scans, _ = welt.lauf()
    assert scans[0].missing_held_back == 0 and scans[0].missing == 3


@pytest.mark.parametrize("gehalten", [True, False], ids=["zurückgehalten", "fehlt"])
@pytest.mark.parametrize("ziel", ["ausgetauscht", "angefasst", "weg", "Verknüpfung"])
def test_vor_dem_loeschen_muss_das_ziel_noch_so_da_sein(welt, monkeypatch, gehalten, ziel):
    viele(welt.root, 20)
    welt.lauf(welt.root)
    fuer = range(14) if gehalten else range(1)
    for i in fuer:
        (welt.root / f"r{i:02d}.pdf").rename(welt.root / f"n{i:02d}.pdf")
    echt = indexer.process_pending

    def danach(*a, **kw):
        ps = echt(*a, **kw)
        n = welt.root / "n00.pdf"
        if ziel == "ausgetauscht":
            neu_kopieren(n, n.read_text()[::-1])
        elif ziel == "angefasst":
            os.utime(n, (1_600_000_000, 1_600_000_000))
        else:
            n.rename(welt.root.parent / "weg.pdf")
            if ziel == "Verknüpfung":
                n.symlink_to(welt.root.parent / "weg.pdf")
        return ps

    monkeypatch.setattr(indexer, "process_pending", danach)
    scans, _ = welt.lauf()
    assert welt.status()["r00.pdf"] == ("done" if gehalten else "missing")
    assert scans[0].renamed == (13 if gehalten else 0)
    assert welt.con.execute("SELECT count(*) FROM pages p JOIN files f ON f.id=p.file_id"
                            " WHERE f.relpath='r00.pdf'").fetchone()[0] == 1


def test_umbenannt_und_zugleich_geaendert_ist_nicht_dieselbe_fassung(welt):
    """Gleiche Datei im Dateisystem, aber anderer Inhalt: der zurückgehaltene Text ist nirgends sonst gespeichert."""
    viele(welt.root, 20)
    welt.lauf(welt.root)
    for i in range(14):
        (welt.root / f"r{i:02d}.pdf").rename(welt.root / f"n{i:02d}.pdf")
    with open(welt.root / "n00.pdf", "r+") as f:
        f.write("Gartenpflege Petersen neu")
    scans, _ = welt.lauf()
    assert scans[0].renamed == 13 and welt.status()["r00.pdf"] == "done"
    assert "r00.pdf" in welt.treffer() and welt.treffer("Petersen") == ["n00.pdf"]


@pytest.mark.parametrize("wie, erwartet", [("gleich", True), ("andere Größe", False), ("andere Zeit", False),
                                           ("andere Kennung", False), ("Ordner", False), ("Verknüpfung", False),
                                           ("weg", False), ("alter Pfad belegt", False)])
@pytest.mark.parametrize("kennung", [True, False], ids=["mit Kennung", "ohne Kennung"])
def test_ersetzt_durch(tmp_path, wie, erwartet, kennung):
    alt, neu = tmp_path / "alt", tmp_path / "neu"
    neu.write_text("Inhalt")
    s = os.lstat(neu)
    ziel = {"size": s.st_size, "mtime": s.st_mtime, "change_mark": indexer._change_mark(s) if kennung else None}
    if wie == "andere Größe":
        ziel["size"] += 1
    elif wie == "andere Zeit":
        ziel["mtime"] += 1
    elif wie == "andere Kennung":
        ziel["change_mark"], erwartet = (ziel["change_mark"] + 1, False) if kennung else (None, True)
    elif wie == "alter Pfad belegt":
        alt.write_text("wieder da")
    elif wie != "gleich":
        neu.unlink()
        if wie == "Ordner":
            neu.mkdir()
        elif wie == "Verknüpfung":
            neu.symlink_to("Inhalt")                               # ebenso lang wie der Inhalt
        if wie != "weg":
            os.utime(neu, ns=(s.st_atime_ns, s.st_mtime_ns), follow_symlinks=False)
            ziel["size"] = os.lstat(neu).st_size
    assert indexer._replaced_by(str(alt), str(neu), ziel) is erwartet


def test_grosse_dublettengruppe_kostet_keine_quadratische_arbeit(welt):
    n = 1500
    welt.con.execute("INSERT INTO roots(id, path) VALUES (1, ?)", (str(welt.root),))
    (welt.root / "da.pdf").write_text("x")
    welt.con.executemany("INSERT INTO files(root_id, relpath, status, sha256, file_key, held_id, size, mtime)"
                         " VALUES (1, ?, 'done', 'gleich', ?, ?, 1, 1)",
                         [(f"{'alt' if i < n else 'neu'}/{i}.pdf", i, 1 if i < n else None) for i in range(2 * n)])
    welt.con.commit()
    schritte = [0]
    welt.con.set_progress_handler(lambda: schritte.__setitem__(0, schritte[0] + 1) or 0, 1000)
    assert indexer.prune_renamed(welt.con, 1, str(welt.root), quiet) == 0
    welt.con.set_progress_handler(None, 0)
    assert schritte[0] < 300                                      # tausend SQLite-Schritte je Einheit; vorher > 10.000


# --- Weg 3: nicht lesbare Ordner und Einträge ----------------------------------------------------

@pytest.fixture
def gesperrt(welt):
    viele(welt.root / "offen", 1)
    viele(welt.root / "zu", 3, ab=10)
    welt.lauf(welt.root)
    oeffnen(welt)
    os.chmod(welt.root / "zu", 0)
    yield welt
    os.chmod(welt.root / "zu", 0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root darf alles lesen")
def test_nicht_lesbarer_unterordner_bleibt_unveraendert(gesperrt):
    scans, ps = gesperrt.lauf()
    assert scans[0].dir_errors and scans[0].missing == 0
    assert ps.protected == 3 and ps.errors == 0 and ps.done == 1
    assert len(gesperrt.treffer()) == 4
    assert {v for k, v in gesperrt.status().items() if k.startswith("zu/")} == {"pending"}
    os.chmod(gesperrt.root / "zu", 0o755)
    _, ps = gesperrt.lauf()
    assert ps.done == 3 and ps.protected == 0


@pytest.mark.skipif(os.geteuid() == 0, reason="root darf alles lesen")
def test_nicht_lesbarer_unterordner_auch_nicht_mit_bestaetigung(gesperrt):
    """--fehlende-bestaetigen bestätigt fehlende Dateien, nicht unlesbare Ordner."""
    scans, ps = gesperrt.lauf(confirm_missing=True)
    assert scans[0].missing == 0 and ps.protected == 3 and len(gesperrt.treffer()) == 4


def test_nur_der_betroffene_unterordner_ist_geschuetzt(welt, monkeypatch):
    viele(welt.root / "ab", 2)
    viele(welt.root / "abc", 2, ab=10)
    welt.lauf(welt.root)
    (welt.root / "abc" / "r10.pdf").unlink()
    echt = os.walk

    def walk(top, onerror=None, **kw):
        for d, dn, fn in echt(top, onerror=onerror, **kw):
            if d.endswith("/ab"):
                onerror(OSError(5, "Ein-/Ausgabefehler", d))
                continue
            yield d, dn, fn

    monkeypatch.setattr(indexer.os, "walk", walk)
    scans, _ = welt.lauf()
    assert scans[0].missing == 1 and welt.status()["abc/r10.pdf"] == "missing"
    assert welt.status()["ab/r00.pdf"] == "done"


def test_unlesbare_wurzel_schuetzt_alles(welt, monkeypatch):
    viele(welt.root, 3)
    welt.lauf(welt.root)
    oeffnen(welt)

    def walk(top, onerror=None, **kw):
        onerror(OSError(5, "Ein-/Ausgabefehler", str(top)))
        return iter(())

    monkeypatch.setattr(indexer.os, "walk", walk)
    scans, ps = welt.lauf()
    assert scans[0].missing == 0 and ps.protected == 3 and ps.done == 0 and len(welt.treffer()) == 3


def test_fehler_ohne_ortsangabe_schuetzt_alles_nicht_gesehene(welt, monkeypatch):
    """Weiß man nicht, welcher Ordner unlesbar war, gilt nichts Ungesehenes als verschwunden – Gesehenes läuft weiter."""
    viele(welt.root, 22)
    viele(welt.root / "x", 2, ab=50)
    welt.lauf(welt.root)
    oeffnen(welt)
    echt = os.walk

    def walk(top, onerror=None, **kw):
        for d, dn, fn in echt(top, onerror=onerror, **kw):
            dn.clear()
            yield d, dn, fn
        onerror(OSError(5, "Ein-/Ausgabefehler"))

    monkeypatch.setattr(indexer.os, "walk", walk)
    scans, ps = welt.lauf()
    assert scans[0].missing == 0 and ps.protected == 2 and ps.done == 22 and len(welt.treffer()) == 24


@pytest.mark.parametrize("bekannt, gemeldet", [("Rechnungen", "rechnungen"), ("Übergabe", "Übergabe"),
                                               ("Straße", "STRASSE")], ids=["Groß/Klein", "Unicode", "ß"])
@pytest.mark.parametrize("ist_ordner", [False, True], ids=["Datei", "Ordner"])
def test_nicht_lesbar_unter_anderer_schreibweise(welt, monkeypatch, bekannt, gemeldet, ist_ordner):
    """Nach einer Änderung von Groß/Klein oder der Umlautform meldet das System den Fehler unter dem neuen Namen."""
    gemeldet = unicodedata.normalize("NFD", gemeldet)
    viele(welt.root / unicodedata.normalize("NFC", bekannt), 2)
    viele(welt.root, 2, ab=20)
    welt.lauf(welt.root)
    oeffnen(welt)
    echt_walk, echt_stat = os.walk, os.stat

    def walk(top, onerror=None, **kw):
        for d, dn, fn in echt_walk(top, onerror=onerror, **kw):
            if d == str(welt.root):
                dn.clear()
                if ist_ordner:
                    onerror(PermissionError(13, "Permission denied", os.path.join(d, gemeldet)))
            yield d, dn, fn
        if not ist_ordner:
            yield os.path.join(str(welt.root), gemeldet), [], ["r00.pdf", "r01.pdf"]

    def gesperrt(path, *a, **kw):
        if gemeldet in str(path):
            raise PermissionError(13, "Permission denied", str(path))
        return echt_stat(path, *a, **kw)

    monkeypatch.setattr(indexer.os, "walk", walk)
    monkeypatch.setattr(indexer.os, "stat", gesperrt)
    scans, ps = welt.lauf()
    assert scans[0].missing == 0 and ps.protected == 2 and len(welt.treffer()) == 4


@pytest.mark.parametrize("ist_ordner", [False, True], ids=["Datei", "Ordner"])
def test_einzelner_nicht_pruefbarer_eintrag(welt, monkeypatch, ist_ordner):
    viele(welt.root / "x", 2)
    viele(welt.root, 1, ab=20)
    welt.lauf(welt.root)
    oeffnen(welt)
    ziel = str(welt.root / ("x" if ist_ordner else "r20.pdf"))
    echt_walk, echt_stat = os.walk, os.stat

    def walk(top, **kw):
        for d, dn, fn in echt_walk(top, **kw):
            if ist_ordner and "x" in dn:                          # os.walk hält den Ordner für eine Datei
                dn.remove("x")
                fn = [*fn, "x"]
            yield d, dn, fn

    def fehlerhaft(path, *a, **kw):
        if str(path) == ziel and kw.get("follow_symlinks") is False:
            raise OSError(5, "Ein-/Ausgabefehler", ziel)
        return echt_stat(path, *a, **kw)

    monkeypatch.setattr(indexer.os, "walk", walk)
    monkeypatch.setattr(indexer.os, "stat", fehlerhaft)
    scans, ps = welt.lauf()
    assert scans[0].missing == 0 and scans[0].dir_errors
    assert ps.protected == (2 if ist_ordner else 1) and ps.errors == 0
    assert len(welt.treffer()) == 3


def test_ordner_den_walk_nicht_bestimmen_konnte(welt, monkeypatch):
    """Der Ordner steht unter den Dateien, lässt sich aber abfragen: sein Inhalt ist nicht verschwunden."""
    viele(welt.root / "x", 2)
    viele(welt.root, 1, ab=20)
    welt.lauf(welt.root)
    echt = os.walk

    def walk(top, **kw):
        for d, dn, fn in echt(top, **kw):
            if "x" in dn:
                dn.remove("x")
                fn = [*fn, "x"]
            yield d, dn, fn

    monkeypatch.setattr(indexer.os, "walk", walk)
    scans, _ = welt.lauf()
    assert scans[0].missing == 0 and scans[0].dir_errors and len(welt.treffer()) == 3


# --- Weg 4: Datei verschwindet erst während der Verarbeitung -------------------------------------

def test_waehrend_des_laufs_verschwunden_entscheidet_der_naechste_abgleich(welt, monkeypatch):
    viele(welt.root, 3)
    welt.lauf(welt.root)
    oeffnen(welt)
    echt = indexer.sha256_file

    def weg(path):
        if path.endswith("r01.pdf") and os.path.exists(path):
            os.unlink(path)
        return echt(path)

    monkeypatch.setattr(indexer, "sha256_file", weg)
    _, ps = welt.lauf()
    assert ps.done == 2 and ps.errors == 0
    assert welt.status()["r01.pdf"] == "pending" and len(welt.treffer()) == 3
    assert welt.con.execute("SELECT attempts FROM files WHERE relpath='r01.pdf'").fetchone()[0] == 0
    assert any("wird beim nächsten Lauf geprüft" in s for s in welt.log)
    scans, _ = welt.lauf()
    assert scans[0].missing == 1 and welt.status()["r01.pdf"] == "missing" and len(welt.treffer()) == 2


def test_waehrend_des_laufs_wird_ein_elternordner_zur_datei(welt, monkeypatch):
    viele(welt.root / "x", 1)
    viele(welt.root, 1, ab=20)
    welt.lauf(welt.root)
    oeffnen(welt)
    echt = indexer.sha256_file

    def weg(path):
        if path.endswith("x/r00.pdf") and os.path.isdir(welt.root / "x"):
            shutil.rmtree(welt.root / "x")
            (welt.root / "x").write_text("jetzt Datei")
        return echt(path)

    monkeypatch.setattr(indexer, "sha256_file", weg)
    _, ps = welt.lauf()
    assert ps.errors == 0 and welt.status()["x/r00.pdf"] == "pending" and len(welt.treffer()) == 2


@pytest.mark.parametrize("wie", ["weg", "gesperrt", "ausgetauscht", "Ordner gesperrt", "Verknüpfung"])
@pytest.mark.parametrize("fehler", [ExtractError("Bild nicht lesbar"), PermissionError(13, "Permission denied")],
                         ids=["verpackt", "direkt"])
@pytest.mark.skipif(os.geteuid() == 0, reason="root darf alles lesen")
def test_lesefehler_beweist_nichts_wenn_die_datei_sich_aendert(welt, monkeypatch, wie, fehler):
    viele(welt.root / "x", 2)
    welt.lauf(welt.root)
    a = welt.root / "x" / "r00.pdf"
    a.write_text("Dachdecker Kowalski, neue Fassung")

    def extract(path, engine):
        if path.name == "r00.pdf":
            if wie == "weg":
                path.unlink()
            elif wie == "gesperrt":
                path.chmod(0)
            elif wie == "ausgetauscht":
                neu_kopieren(path, path.read_text()[::-1])
            elif wie == "Verknüpfung":
                path.rename(welt.root.parent / "weg.pdf")
                path.symlink_to(welt.root.parent / "weg.pdf")
            else:
                path.parent.chmod(0)
            raise fehler
        return [PageText(1, path.read_text(), "text", None)], []

    monkeypatch.setattr(indexer, "extract_with_notes", extract)
    try:
        _, ps = welt.lauf()
    finally:
        a.parent.chmod(0o755)
    assert ps.errors == 0 and welt.status()["x/r00.pdf"] == "pending" and len(welt.treffer()) == 2
    assert welt.con.execute("SELECT attempts FROM files WHERE relpath='x/r00.pdf'").fetchone()[0] == 0


def test_stabiler_kaputter_beleg_wird_weiter_ein_fehler(welt):
    viele(welt.root, 1)
    welt.lauf(welt.root)
    (welt.root / "r00.pdf").write_text("KAPUTT")
    _, ps = welt.lauf()
    assert ps.errors == 1 and welt.status()["r00.pdf"] == "error"


@pytest.mark.skipif(os.geteuid() == 0, reason="root darf alles lesen")
@pytest.mark.parametrize("vorher", [True, False], ids=["durchsuchbar", "noch nie gelesen"])
def test_nicht_lesbare_datei(welt, vorher):
    viele(welt.root, 2)
    if vorher:
        welt.lauf(welt.root)
        (welt.root / "r00.pdf").write_text("Dachdecker Kowalski, neue Fassung")
    (welt.root / "r00.pdf").chmod(0)
    _, ps = welt.lauf(welt.root)
    (welt.root / "r00.pdf").chmod(0o644)
    assert welt.status()["r00.pdf"] == ("pending" if vorher else "error")
    assert ps.errors == (0 if vorher else 1) and len(welt.treffer()) == (2 if vorher else 1)


def test_lesefehler_beim_hashen_kostet_keinen_treffer(welt, monkeypatch):
    viele(welt.root, 2)
    welt.lauf(welt.root)
    oeffnen(welt)
    monkeypatch.setattr(indexer, "sha256_file", lambda p: (_ for _ in ()).throw(OSError(5, "Ein-/Ausgabefehler")))
    _, ps = welt.lauf()
    assert ps.errors == 0 and len(welt.treffer()) == 2 and set(welt.status().values()) == {"pending"}


@pytest.mark.parametrize("fehler, erwartet", [
    (RuntimeError("kurzer Aussetzer"), "pending"),                # Inhalt unverändert: der bisherige Text gilt weiter
    (None, "error"),                                              # Zeitlimit: nicht in jedem Lauf wieder hängen
])
def test_neulesen_einer_unveraenderten_mail_scheitert(welt, monkeypatch, fehler, erwartet):
    make_eml(welt.root / "m.eml", text="Mailtext Kowalski")
    welt.lauf(welt.root)
    welt.con.execute("UPDATE parts SET note=? WHERE part_no=0", (dbm.STALE_MAIL_HEAD_NOTE,))
    welt.con.commit()

    def scheitert(*a, **kw):
        raise fehler or ExtractError("Zeitlimit überschritten")

    monkeypatch.setattr(indexer, "extract_full", scheitert)
    if fehler is None:
        echt = indexer._Progress.fail
        monkeypatch.setattr(indexer._Progress, "fail", lambda self, r, e: echt(self, r, e, final=True))
    welt.lauf()
    assert welt.status() == {"m.eml": erwartet} and len(welt.treffer()) == (1 if fehler else 0)
    if fehler:                                                    # auch sie belegt nicht jeden Lauf mit --limit
        make_eml(welt.root / "z.eml", text="Mailtext Petersen")
        monkeypatch.undo()
        indexer.run_index(welt.con, [], engine=object(), log=quiet, limit=1)
        assert welt.status() == {"m.eml": "pending", "z.eml": "done"}
        indexer.run_index(welt.con, [], engine=object(), log=quiet)
        assert welt.status() == {"m.eml": "done", "z.eml": "done"}
        assert welt.con.execute("SELECT count(*) FROM files WHERE failed_sha IS NOT NULL").fetchone()[0] == 0


def test_ausgetauschter_ordner_bindet_den_fehler_nicht_an_die_falsche_datei(welt, monkeypatch):
    """Während des Lesens liegt kurz ein anderer Ordner an dieser Stelle; danach ist die gute Datei zurück."""
    viele(welt.root / "x", 1)
    welt.lauf(welt.root)
    gut, fremd = welt.root / "x", welt.root.parent / "fremd"
    (gut / "r00.pdf").write_text("Dachdecker Kowalski, neue Fassung")
    fremd.mkdir()
    (fremd / "r00.pdf").write_text("KAPUTT")
    beiseite = welt.root.parent / "beiseite"
    echt_prepare, echt_fail = indexer._prepare, indexer._Progress.fail

    def prepare(con, r):
        gut.rename(beiseite)
        fremd.rename(gut)
        return echt_prepare(con, r)

    def fail(self, r, e, **kw):
        echt_fail(self, r, e, **kw)
        gut.rename(fremd)
        beiseite.rename(gut)

    with monkeypatch.context() as m:
        m.setattr(indexer, "_prepare", prepare)
        m.setattr(indexer._Progress, "fail", fail)
        welt.lauf()
    assert welt.status() == {"x/r00.pdf": "error"}
    welt.lauf()
    assert welt.status() == {"x/r00.pdf": "done"} and welt.treffer("Fassung") == ["r00.pdf"]


@pytest.mark.parametrize("wie", ["Ordner statt Datei", "Elternordner ist Datei"])
def test_noch_nie_gelesene_datei_wird_vor_dem_lesen_ersetzt(welt, monkeypatch, wie):
    viele(welt.root / "x", 1)
    viele(welt.root, 1, ab=20)
    echt = indexer._prepare

    def prepare(con, r):
        if r["relpath"] == "x/r00.pdf":
            shutil.rmtree(welt.root / "x")
            if wie == "Ordner statt Datei":
                (welt.root / "x" / "r00.pdf").mkdir(parents=True)
            else:
                (welt.root / "x").write_text("jetzt Datei")
        return echt(con, r)

    monkeypatch.setattr(indexer, "_prepare", prepare)
    _, ps = welt.lauf(welt.root)
    assert ps.errors == 0 and ps.done == 1 and welt.status()["x/r00.pdf"] == "pending"


def test_entzogenes_leserecht_ohne_spur_an_der_datei(welt, monkeypatch):
    """Datenschutzeinstellung oder Netzlaufwerk: die Datei ist unverändert da, lässt sich aber nicht mehr öffnen."""
    viele(welt.root, 1)
    welt.lauf(welt.root)
    (welt.root / "r00.pdf").write_text("KAPUTT")
    echt = os.open

    def gesperrt(path, *a, **kw):
        if str(path).endswith("r00.pdf"):
            raise PermissionError(1, "Operation not permitted", str(path))
        return echt(path, *a, **kw)

    monkeypatch.setattr(indexer.os, "open", gesperrt)
    _, ps = welt.lauf()
    assert ps.errors == 0 and welt.status() == {"r00.pdf": "pending"} and welt.treffer() == ["r00.pdf"]


def test_waehrend_des_lesens_geaendert_ist_nie_ein_fehler(welt):
    viele(welt.root, 1)
    indexer.add_root(welt.con, welt.root, quiet)
    indexer.scan_root(welt.con, 1, str(welt.root), log=quiet)
    ps = indexer.ProcessStats()
    r = indexer._todo(welt.con, ps, None)[0]
    welt.con.execute("UPDATE files SET status='processing', attempts=1")
    welt.con.commit()
    indexer._Progress(welt.con, ps, 1, quiet).fail(r, indexer._ChangedDuringRead())
    assert welt.status() == {"r00.pdf": "pending"} and ps.errors == 0


@pytest.mark.parametrize("ende", ["normal", "Strg+C", "Absturz"])
def test_jeder_lauf_meldet_seine_aenderungen_an_laufende_suchen(welt, monkeypatch, ende):
    viele(welt.root, 2)
    vorher, echt = welt.generation(), indexer.extract_with_notes

    def extract(path, engine):
        if path.name == "r01.pdf" and ende != "normal":
            raise KeyboardInterrupt if ende == "Strg+C" else SystemExit(3)
        return echt(path, engine)

    monkeypatch.setattr(indexer, "extract_with_notes", extract)
    if ende == "Absturz":
        with pytest.raises(SystemExit):
            welt.lauf(welt.root)
    else:
        welt.lauf(welt.root)
    assert welt.status()["r00.pdf"] == "done" and welt.generation() > vorher


def test_geschlossene_ausgabe_macht_gespeicherte_dateien_nicht_zu_fehlern(welt):
    viele(welt.root, 3)

    def zu(_):
        raise BrokenPipeError(32, "Broken pipe")

    ps = None
    indexer.add_root(welt.con, welt.root, quiet)
    indexer.scan_root(welt.con, 1, str(welt.root), log=quiet)
    ps = indexer.process_pending(welt.con, engine=object(), log=zu)
    assert ps.done == 3 and ps.errors == 0 and len(welt.treffer()) == 3


def test_fehlendes_hilfsprogramm_gilt_nicht_als_fehlende_datei(welt, monkeypatch):
    viele(welt.root, 1)

    def kein_programm(path, engine):
        raise FileNotFoundError(2, "No such file or directory", "textutil")

    monkeypatch.setattr(indexer, "extract_with_notes", kein_programm)
    _, ps = welt.lauf(welt.root)
    assert ps.errors == 1
    r = welt.con.execute("SELECT status, error FROM files").fetchone()
    assert r["status"] == "error" and "textutil" in r["error"]


# --- Fehlerdateien verdrängen keine lesbaren Belege ----------------------------------------------

def stapel_und_beleg(welt):
    """Mehr Seiten im Stapel, als die Vorauswahl je ansieht – der einzelne Beleg steht dahinter."""
    (welt.root / "z-stapel.pdf").write_text("\f".join(["Kowalski Kowalski"] * 60))
    (welt.root / "a-einzeln.pdf").write_text("Ein Beleg von Kowalski aus dem Archiv mit langem Text " + "und mehr " * 40)
    welt.lauf(welt.root)


@pytest.fixture
def kleine_vorauswahl(monkeypatch):
    monkeypatch.setattr(search, "CANDIDATE_LIMIT", 5)
    monkeypatch.setattr(search, "GROUP_FETCH_MAX_DF", 5)
    monkeypatch.setattr(search, "BM25_MAX_DF", 5)                 # zuletzt Eingelesenes zuerst, wie bei vielen Treffern


def fts_doc_zeilen(con, relpath):
    return con.execute("SELECT count(*) FROM fts_doc WHERE rowid=(SELECT id FROM files WHERE relpath=?)",
                       (relpath,)).fetchone()[0]


def test_fehlerdatei_verdraengt_lesbaren_beleg_nicht(welt, kleine_vorauswahl):
    stapel_und_beleg(welt)
    vorher = welt.generation()
    (welt.root / "z-stapel.pdf").write_text("KAPUTT")
    welt.lauf()
    assert welt.status() == {"z-stapel.pdf": "error", "a-einzeln.pdf": "done"}
    assert welt.treffer() == ["a-einzeln.pdf"]
    assert fts_zeilen(welt.con, "z-stapel.pdf") == 0 and fts_doc_zeilen(welt.con, "z-stapel.pdf") == 0
    assert welt.con.execute("SELECT count(*) FROM pages").fetchone()[0] == 61   # für eine Wiederholung
    assert welt.generation() > vorher


def test_alte_fehlerzeilen_frueherer_versionen_werden_bereinigt(welt, kleine_vorauswahl):
    """Frühere Versionen ließen die Suchzeilen stehen: ohne Bereinigung fehlte der lesbare Beleg dauerhaft."""
    stapel_und_beleg(welt)
    welt.con.execute("UPDATE files SET status='error', error='alt' WHERE relpath='z-stapel.pdf'")
    welt.con.commit()
    assert welt.treffer() == []                                   # so war es
    vorher = welt.generation()
    welt.lauf()
    assert welt.treffer() == ["a-einzeln.pdf"] and welt.generation() > vorher
    assert fts_zeilen(welt.con, "z-stapel.pdf") == 0 and fts_doc_zeilen(welt.con, "z-stapel.pdf") == 0
    nachher = welt.generation()
    welt.lauf()
    assert welt.generation() == nachher                           # nur einmal


def test_verwaiste_dokumentzeile_einer_fehlerdatei_wird_entfernt(welt):
    (welt.root / "a.pdf").write_text("Kowalski 1\fKowalski 2")
    welt.lauf(welt.root)
    welt.con.execute("UPDATE files SET status='error'")
    welt.con.execute("DELETE FROM fts")
    welt.con.commit()
    assert fts_doc_zeilen(welt.con, "a.pdf") == 1
    welt.lauf()
    assert fts_doc_zeilen(welt.con, "a.pdf") == 0


@pytest.mark.parametrize("wie", ["wiederholen", "wieder da"])
def test_offene_dateien_mit_gespeicherten_seiten_sind_durchsuchbar(welt, tmp_path, wie):
    (welt.root / "a.pdf").write_text("Kowalski Seite 1\fKowalski Seite 2")
    viele(welt.root, 1)
    welt.lauf(welt.root)
    if wie == "wiederholen":
        (welt.root / "a.pdf").write_text("KAPUTT")
        welt.lauf()
        assert welt.status()["a.pdf"] == "error" and welt.treffer() == ["r00.pdf"]
        welt.lauf(retry=True, limit=0)
    else:
        (welt.root / "a.pdf").rename(tmp_path / "a.pdf")
        welt.lauf()
        assert welt.status()["a.pdf"] == "missing"
        (tmp_path / "a.pdf").rename(welt.root / "a.pdf")
        welt.lauf(limit=0)
    assert welt.status()["a.pdf"] == "pending" and welt.treffer() == ["a.pdf", "r00.pdf"]
    assert fts_zeilen(welt.con, "a.pdf") == 2 and fts_doc_zeilen(welt.con, "a.pdf") == 1


def test_abgebrochener_abgleich_laesst_wieder_lesbare_datei_durchsuchbar(welt, monkeypatch):
    (welt.root / "a.pdf").write_text("Kowalski Seite 1\fKowalski Seite 2")
    welt.lauf(welt.root)
    (welt.root / "a.pdf").write_text("KAPUTT")
    welt.lauf()
    (welt.root / "a.pdf").write_text("Kowalski Seite 1\fKowalski Seite 2")
    vorher = welt.generation()
    assert welt.con.execute("SELECT failed_sha FROM files").fetchone()[0] is not None

    def abbruch(con, rows, *rest):
        con.commit()                                               # wie der Zwischenstand nach je 2.000 Dateien
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(indexer, "_compare_content", abbruch)
        with pytest.raises(KeyboardInterrupt):
            welt.lauf()
    assert welt.status()["a.pdf"] == "pending" and welt.treffer() == ["a.pdf"] and welt.generation() > vorher
    assert fts_zeilen(welt.con, "a.pdf") == 2 and fts_doc_zeilen(welt.con, "a.pdf") == 1
    assert welt.con.execute("SELECT failed_sha FROM files").fetchone()[0] is None   # neue Fassung, neuer Versuch


def test_fehler_wiederholen_macht_den_alten_text_im_selben_schritt_durchsuchbar(welt):
    (welt.root / "a.pdf").write_text("Kowalski Seite 1\fKowalski Seite 2")
    (welt.root / "b.pdf").write_text("KAPUTT")
    welt.lauf(welt.root)
    (welt.root / "a.pdf").write_text("KAPUTT")
    welt.lauf()
    vorher = welt.generation()
    assert indexer.retry_errors(welt.con) == 2
    assert welt.treffer() == ["a.pdf"] and fts_doc_zeilen(welt.con, "a.pdf") == 1 and welt.generation() > vorher


@pytest.mark.skipif(os.geteuid() == 0, reason="root darf alles lesen")
def test_dauerhaft_unlesbare_datei_belegt_nicht_jeden_lauf_mit_limit(welt):
    viele(welt.root, 1)
    make_eml(welt.root / "m.eml", text="Mailtext Petersen")
    welt.lauf(welt.root)
    a = welt.root / "r00.pdf"
    a.write_text("Dachdecker Kowalski, neue Fassung")
    a.chmod(0)
    (welt.root / "z.pdf").write_text("Gartenpflege Grünwerk")
    welt.lauf(limit=1)
    welt.lauf(limit=1)
    assert welt.status()["z.pdf"] == "done" and welt.status()["r00.pdf"] == "pending" and welt.treffer() == ["r00.pdf"]
    a.chmod(0o644)
    _, ps = welt.lauf()
    assert ps.done == 1 and welt.treffer("Fassung") == ["r00.pdf"]
    assert welt.con.execute("SELECT count(*) FROM files WHERE failed_sha IS NOT NULL").fetchone()[0] == 0


def test_fehler_und_signal_an_laufende_suchen_in_einem_schritt(welt, monkeypatch):
    """Ein harter Abbruch direkt nach dem Speichern darf keine Suche mit altem Wortschatz zurücklassen."""
    viele(welt.root, 2)
    welt.lauf(welt.root)
    (welt.root / "r00.pdf").write_text("KAPUTT")
    vorher, danach = welt.generation(), []
    zweite = sqlite3.connect(welt.db)
    echt = indexer._Progress._tick

    def nach_dem_speichern(self):
        danach.append(zweite.execute("SELECT value FROM meta WHERE key='generation'").fetchone()[0])
        echt(self)

    monkeypatch.setattr(indexer._Progress, "_tick", nach_dem_speichern)
    welt.lauf()
    zweite.close()
    assert danach and int(danach[0]) > vorher


def test_gekuerzter_text_gilt_nach_einem_fehler_nicht_als_vollstaendig(welt, monkeypatch):
    (welt.root / "a.pdf").write_text("Kowalski gekürzt")
    echt = indexer.extract_with_notes
    hinweis = indexer.NOTE_PREFIX + " nur die ersten 2 von 3 Seiten eingelesen"
    monkeypatch.setattr(indexer, "extract_with_notes", lambda p, e: (echt(p, e)[0], [hinweis]))
    welt.lauf(welt.root)
    assert welt.con.execute("SELECT error FROM files").fetchone()[0] == hinweis
    (welt.root / "a.pdf").write_text("KAPUTT")
    welt.lauf()
    assert welt.status()["a.pdf"] == "error"
    (welt.root / "a.pdf").write_text("Kowalski gekürzt")
    welt.lauf()
    assert tuple(welt.con.execute("SELECT status, error FROM files").fetchone()) == ("done", hinweis)


def test_fehlerdatei_wieder_lesbar_uebernimmt_den_gespeicherten_text(welt):
    (welt.root / "a.pdf").write_text("Dachdecker Kowalski")
    welt.lauf(welt.root)
    (welt.root / "a.pdf").write_text("KAPUTT")
    welt.lauf()
    assert welt.treffer() == []
    welt.gelesen.clear()
    (welt.root / "a.pdf").write_text("Dachdecker Kowalski")
    _, ps = welt.lauf()
    assert ps.reused == 1 and welt.gelesen == [] and welt.treffer() == ["a.pdf"]
    assert fts_zeilen(welt.con, "a.pdf") == 1


def test_mehrfach_abgebrochene_dateien_verlieren_ihre_suchzeilen(welt):
    viele(welt.root, 4)
    (welt.root / "lang.pdf").write_text("Kowalski 1\fKowalski 2")
    welt.lauf(welt.root)
    abgestuerzt(welt, "relpath IN ('r00.pdf', 'r01.pdf', 'lang.pdf')")
    vorher = welt.generation()
    indexer.process_pending(welt.con, engine=object(), log=quiet)
    assert welt.status() == {"lang.pdf": "error", "r00.pdf": "error", "r01.pdf": "error",
                             "r02.pdf": "done", "r03.pdf": "done"}
    assert welt.treffer() == ["r02.pdf", "r03.pdf"] and welt.generation() > vorher
    for name in ("r00.pdf", "r01.pdf", "lang.pdf"):
        assert fts_zeilen(welt.con, name) == 0 and fts_doc_zeilen(welt.con, name) == 0


def test_neuer_fehler_ohne_alten_text_meldet_keine_aenderung(welt):
    (welt.root / "a.pdf").write_text("KAPUTT")
    vorher = welt.generation()
    welt.lauf(welt.root)
    assert welt.status()["a.pdf"] == "error" and welt.generation() == vorher


# --- Neu kopierte Dateien ------------------------------------------------------------------------

def neu_kopieren(path, text):
    """Anderer Inhalt, gleiche Größe und gleiche Änderungszeit – wie beim zweiten Kopieren über die Windows App."""
    s = os.stat(path)
    assert len(text.encode()) == s.st_size
    path.unlink()
    path.write_text(text)
    os.utime(path, ns=(s.st_atime_ns, s.st_mtime_ns))
    neu = os.stat(path)
    assert (neu.st_size, neu.st_mtime) == (s.st_size, s.st_mtime) and neu.st_ctime_ns != s.st_ctime_ns


def test_neu_kopierte_fehlerdatei_wird_wieder_gelesen(welt):
    a = welt.root / "a.pdf"
    a.write_text("KAPUTT Dachdecker x")
    welt.lauf(welt.root)
    assert welt.status()["a.pdf"] == "error"
    welt.gelesen.clear()
    scans, _ = welt.lauf()                                        # unverändert: kein neuer Versuch
    assert welt.gelesen == [] and scans[0].changed == 0
    neu_kopieren(a, "Dachdecker Kowalski")
    scans, ps = welt.lauf()
    assert scans[0].changed == 1 and ps.done == 1
    assert welt.status()["a.pdf"] == "done" and welt.treffer() == ["a.pdf"]
    assert welt.con.execute("SELECT failed_sha FROM files").fetchone()[0] is None


def test_nur_angefasste_fehlerdatei_wird_nicht_wieder_versucht(welt):
    a = welt.root / "a.pdf"
    a.write_text("KAPUTT")
    welt.lauf(welt.root)
    welt.con.execute("UPDATE files SET attempts=3")
    welt.con.commit()
    welt.gelesen.clear()
    a.chmod(0o600)
    scans, _ = welt.lauf()
    assert welt.gelesen == [] and scans[0].rechecked == 1 and scans[0].changed == 0
    assert tuple(welt.con.execute("SELECT status, attempts FROM files").fetchone()) == ("error", 3)
    scans, _ = welt.lauf()
    assert scans[0].rechecked == 0


@pytest.mark.parametrize("wie", ["kopiert", "geklont", "ctime rückwärts", "nur Anlagezeit"])
def test_neu_kopierte_fertige_datei_wird_neu_gelesen(welt, monkeypatch, wie):
    a = welt.root / "a.pdf"
    a.write_text("Dachdecker Kowalski")
    welt.lauf(welt.root)
    if wie == "geklont":
        quelle = welt.root.parent / "quelle.pdf"
        quelle.write_text("Gartenpflege Grünw")
        shutil.copystat(a, quelle)
        if subprocess.run(["cp", "-c", "-p", str(quelle), str(a)], capture_output=True).returncode:
            pytest.skip("Dateisystem kann nicht klonen")
    else:
        neu_kopieren(a, "Gartenpflege Grünw")
    if wie in ("ctime rückwärts", "nur Anlagezeit"):
        echt = os.stat

        def anders(s):
            if not stat.S_ISREG(s.st_mode):
                return s
            werte = {k: getattr(s, k) for k in dir(s) if k.startswith("st_")}
            if wie == "ctime rückwärts":
                werte["st_ctime_ns"] -= 10**15
            else:                                                 # exFAT: ctime ist nur die Änderungszeit
                werte |= {"st_ctime_ns": alt_ctime, "st_birthtime": s.st_birthtime + 7}
            return SimpleNamespace(**werte)

        alt_ctime = welt.con.execute("SELECT change_mark FROM files").fetchone()[0]
        alt_ctime -= int(a.stat().st_birthtime * 1e9)
        echt_lstat = os.lstat
        monkeypatch.setattr(indexer.os, "stat", lambda p, *x, **k: anders(echt(p, *x, **k)))
        monkeypatch.setattr(indexer.os, "lstat", lambda p, *x, **k: anders(echt_lstat(p, *x, **k)))
    scans, ps = welt.lauf()
    assert scans[0].changed == 1 and scans[0].rechecked == 1 and ps.done == 1
    assert welt.treffer() == [] and welt.treffer("Grünw") == ["a.pdf"]
    scans, ps = welt.lauf()                                       # danach ist Ruhe
    assert scans[0].changed == 0 and scans[0].rechecked == 0 and ps.done == 0


def test_kennung_ist_auf_exfat_der_anlagezeitpunkt():
    """exFAT meldet als ctime die Änderungszeit: zwei Kopien mit gleicher Zeit unterscheiden sich nur dort."""
    eins = SimpleNamespace(st_ctime_ns=5, st_birthtime=1_700_000_000.5)
    zwei = SimpleNamespace(st_ctime_ns=5, st_birthtime=1_700_000_100.5)
    assert indexer._change_mark(eins) != indexer._change_mark(zwei)
    assert indexer._change_mark(SimpleNamespace(st_ctime_ns=5)) == 5
    assert indexer._file_key(SimpleNamespace(st_dev=1, st_ino=2**64 - 1)) != indexer._file_key(
        SimpleNamespace(st_dev=2, st_ino=2**64 - 1))               # gleiche Nummer auf einem anderen Laufwerk


def test_gerade_geschriebene_datei_wird_erst_spaeter_verglichen(welt, monkeypatch):
    """Während eine Kopie noch läuft, darf ihr halber Inhalt den bisherigen Text nicht ersetzen."""
    a = welt.root / "a.pdf"
    a.write_text("Dachdecker Kowalski")
    welt.lauf(welt.root)
    monkeypatch.setattr(indexer, "SETTLE_SECONDS", 600)
    neu_kopieren(a, "\0" * 19)
    for _ in range(2):
        scans, ps = welt.lauf()
        assert scans[0].unsettled == 1 and scans[0].rechecked == 0 and ps.done == 0 and welt.treffer() == ["a.pdf"]
        assert any("beim nächsten Lauf verglichen" in s for s in welt.log)
    neu_kopieren(a, "Gartenpflege Grünw")
    monkeypatch.setattr(indexer, "SETTLE_SECONDS", 0)
    welt.lauf()
    assert welt.treffer("Grünw") == ["a.pdf"]


def test_kennung_in_der_zukunft_blockiert_den_vergleich_nicht(welt, monkeypatch):
    a = welt.root / "a.pdf"
    a.write_text("Dachdecker Kowalski")
    welt.lauf(welt.root)
    neu_kopieren(a, "Gartenpflege Grünw")
    monkeypatch.setattr(indexer, "SETTLE_SECONDS", 600)
    monkeypatch.setattr(indexer.time, "time_ns", lambda: 10**18)  # Uhr steht vor der Kennung
    scans, _ = welt.lauf()
    assert scans[0].unsettled == 0 and scans[0].changed == 1


@pytest.mark.parametrize("wann", ["vor dem Vergleich", "während des Vergleichs"])
def test_aenderung_waehrend_des_vergleichs_wartet_auf_den_naechsten_lauf(welt, monkeypatch, wann):
    viele(welt.root, 2)
    welt.lauf(welt.root)
    a = welt.root / "r00.pdf"
    a.chmod(0o600)
    echt_hash, echt_vergleich = indexer.sha256_file, indexer._compare_content

    def hash_und_aendern(p):
        h = echt_hash(p)
        a.chmod(0o644)
        return h

    def vergleich(con, rows, *rest):
        if rows:
            a.chmod(0o644)
        return echt_vergleich(con, rows, *rest)

    with monkeypatch.context() as m:
        if wann == "vor dem Vergleich":
            m.setattr(indexer, "_compare_content", vergleich)
        else:
            m.setattr(indexer, "sha256_file", hash_und_aendern)
        scans, _ = welt.lauf()
    assert scans[0].rechecked == 0 and scans[0].changed == 0
    scans, _ = welt.lauf()
    assert scans[0].rechecked == 1 and scans[0].changed == 0


def test_vergleich_in_gruppen_ueber_die_gruppengrenze_hinaus(welt, monkeypatch):
    monkeypatch.setattr(indexer, "COMPARE_CHUNK", 4)
    viele(welt.root, 11)
    welt.lauf(welt.root)
    for i in range(11):
        if i in (0, 3, 4, 10):
            neu_kopieren(welt.root / f"r{i:02d}.pdf", (welt.root / f"r{i:02d}.pdf").read_text().replace("Kowalski", "Petersen"))
        else:
            (welt.root / f"r{i:02d}.pdf").chmod(0o600)
    gruppen = []
    echt = indexer._compare_content
    monkeypatch.setattr(indexer, "_compare_content", lambda con, rows, *r: gruppen.append(len(rows)) or echt(con, rows, *r))
    scans, ps = welt.lauf()
    assert scans[0].rechecked == 11 and scans[0].changed == 4 and ps.done == 4
    assert welt.treffer("Petersen") == ["r00.pdf", "r03.pdf", "r04.pdf", "r10.pdf"]
    assert max(gruppen) == 4 and sum(gruppen) == 11               # nie alles gleichzeitig im Speicher


def test_abbruch_mitten_im_vergleich_behaelt_das_bisherige(welt, monkeypatch):
    monkeypatch.setattr(indexer, "COMPARE_CHUNK", 2)
    viele(welt.root, 6)
    welt.lauf(welt.root)
    for i in range(6):
        (welt.root / f"r{i:02d}.pdf").chmod(0o600)
    echt, aufrufe = indexer.sha256_file, []

    def abbruch(p):
        aufrufe.append(p)
        if len(aufrufe) == 5:
            raise KeyboardInterrupt
        return echt(p)

    with monkeypatch.context() as m:
        m.setattr(indexer, "sha256_file", abbruch)
        with pytest.raises(KeyboardInterrupt):
            welt.lauf()
    welt.con.rollback()
    scans, _ = welt.lauf()
    assert scans[0].rechecked == 2 and len(welt.treffer()) == 6


def test_nur_angefasste_datei_wird_verglichen_aber_nicht_neu_gelesen(welt, monkeypatch):
    viele(welt.root, 3)
    welt.lauf(welt.root)
    vorher = tree_state(welt.root)
    os.chmod(welt.root / "r01.pdf", 0o600)                        # neue Änderungskennung, gleicher Inhalt
    gehasht = []
    echt = indexer.sha256_file
    monkeypatch.setattr(indexer, "sha256_file", lambda p: gehasht.append(os.path.basename(p)) or echt(p))
    welt.gelesen.clear()
    generation = welt.generation()
    scans, ps = welt.lauf()
    assert gehasht == ["r01.pdf"] and scans[0].rechecked == 1 and scans[0].changed == 0
    assert ps.done == 0 and welt.gelesen == [] and welt.generation() == generation
    gehasht.clear()
    scans, _ = welt.lauf()
    assert gehasht == [] and scans[0].rechecked == 0
    assert tree_state(welt.root) == vorher


def test_aelterer_index_vergleicht_einmal_alles(welt):
    """Ohne gemerkte Kennung ist unbekannt, ob der Text noch zur Datei gehört."""
    viele(welt.root, 3)
    (welt.root / "kaputt.pdf").write_text("KAPUTT")
    welt.lauf(welt.root)
    welt.con.execute("UPDATE files SET change_mark=NULL, file_key=NULL, failed_sha=NULL")
    welt.con.commit()
    neu_kopieren(welt.root / "r01.pdf", (welt.root / "r01.pdf").read_text().replace("Kowalski", "Petersen"))
    welt.gelesen.clear()
    scans, ps = welt.lauf()
    assert sorted(welt.gelesen) == ["kaputt.pdf", "r01.pdf"]      # nur der Fehler und die ausgetauschte Datei
    assert scans[0].rechecked == 4 and scans[0].changed == 2 and welt.treffer("Petersen") == ["r01.pdf"]
    assert welt.con.execute("SELECT count(*) FROM files WHERE change_mark IS NULL OR file_key IS NULL").fetchone()[0] == 0
    welt.gelesen.clear()
    scans, ps = welt.lauf()
    assert welt.gelesen == [] and scans[0].rechecked == 0


def test_nicht_lesbar_beim_vergleich_bleibt_wie_es_ist(welt, monkeypatch):
    viele(welt.root, 2)
    welt.lauf(welt.root)
    os.chmod(welt.root / "r00.pdf", 0o600)
    echt = indexer.sha256_file

    def kaputt(path):
        if path.endswith("r00.pdf"):
            raise OSError(5, "Ein-/Ausgabefehler", path)
        return echt(path)

    monkeypatch.setattr(indexer, "sha256_file", kaputt)
    scans, _ = welt.lauf()
    assert scans[0].dir_errors and scans[0].rechecked == 0
    assert welt.status()["r00.pdf"] == "done" and len(welt.treffer()) == 2
    monkeypatch.setattr(indexer, "sha256_file", echt)
    scans, _ = welt.lauf()                                        # beim nächsten Mal wird wieder verglichen
    assert scans[0].rechecked == 1


@pytest.mark.parametrize("status", ["done", "error"])
def test_cloud_datei_wird_zum_vergleichen_nicht_geladen(welt, monkeypatch, status):
    a = welt.root / "a.pdf"
    a.write_text("Dachdecker Kowalski" if status == "done" else "KAPUTT Dachdecker x")
    welt.lauf(welt.root)
    neu_kopieren(a, "Gartenpflege Grünw")
    echt = os.stat

    def nur_in_der_cloud(path, *x, **kw):
        s = echt(path, *x, **kw)
        if str(path).endswith("a.pdf") and kw.get("follow_symlinks") is False:
            werte = {k: getattr(s, k) for k in dir(s) if k.startswith("st_")}
            return SimpleNamespace(**werte | {"st_flags": s.st_flags | indexer.SF_DATALESS})
        return s

    with monkeypatch.context() as m:
        m.setattr(indexer.os, "stat", nur_in_der_cloud)
        m.setattr(indexer, "sha256_file", lambda p: pytest.fail("Datei nicht herunterladen"))
        for _ in range(2):
            scans, _ = welt.lauf()
            assert scans[0].rechecked == 0 and welt.status()["a.pdf"] == status
    welt.lauf()                                                   # wieder auf dem Mac: jetzt wird verglichen
    assert welt.treffer("Grünw") == ["a.pdf"]


def test_zwischen_abgleich_und_vergleich_ausgelagert(welt, monkeypatch):
    viele(welt.root, 2)
    welt.lauf(welt.root)
    (welt.root / "r00.pdf").chmod(0o600)
    echt = os.lstat

    def ausgelagert(path, *a, **kw):
        s = echt(path, *a, **kw)
        werte = {k: getattr(s, k) for k in dir(s) if k.startswith("st_")}
        return SimpleNamespace(**werte | {"st_flags": s.st_flags | indexer.SF_DATALESS})

    with monkeypatch.context() as m:
        m.setattr(indexer.os, "lstat", ausgelagert)
        m.setattr(indexer, "sha256_file", lambda p: pytest.fail("Datei nicht herunterladen"))
        scans, _ = welt.lauf()
    assert scans[0].rechecked == 0
    scans, _ = welt.lauf()
    assert scans[0].rechecked == 1


@pytest.mark.parametrize("wie", ["von Hand", "erkannt"])
def test_umgezogener_ordner_wird_verglichen_und_behaelt_seine_seiten(welt, tmp_path, wie):
    viele(welt.root, 8)
    zwei = tmp_path / "zwei"
    viele(zwei, 3, ab=50)
    welt.lauf(welt.root, zwei)
    ids = {r["relpath"]: r["id"] for r in welt.con.execute("SELECT id, relpath FROM files")}
    neu = tmp_path / "SSD 1"
    shutil.copytree(welt.root, neu)
    shutil.rmtree(welt.root)
    neu_kopieren(zwei / "r51.pdf", (zwei / "r51.pdf").read_text().replace("Kowalski", "Petersen"))
    if wie == "von Hand":
        assert indexer.move_root(welt.con, 1, neu) is None
    else:
        indexer.add_root(welt.con, neu, quiet)
    neu_kopieren(neu / "r03.pdf", (neu / "r03.pdf").read_text().replace("Kowalski", "Petersen"))
    welt.gelesen.clear()
    scans, ps = welt.lauf()
    assert sorted(welt.gelesen) == ["r03.pdf", "r51.pdf"] and ps.done == 2
    assert welt.treffer("Petersen") == ["r03.pdf", "r51.pdf"] and len(welt.treffer()) == 9
    assert {r["relpath"]: r["id"] for r in welt.con.execute("SELECT id, relpath FROM files")} == ids


NEUE_SPALTEN = ("change_mark", "file_key", "held_id", "failed_sha")


def spalten(con):
    return {r[1]: r[2] for r in con.execute("PRAGMA table_info(files)")}


def test_alter_index_bekommt_die_spalten_und_bleibt_ohne_sie_lesbar(welt):
    viele(welt.root, 2)
    welt.lauf(welt.root)
    neu_angelegt = spalten(welt.con)
    for name in NEUE_SPALTEN:
        welt.con.execute(f"ALTER TABLE files DROP COLUMN {name}")
    welt.con.commit()
    assert len(welt.treffer()) == 2                               # Suche öffnet nur lesend, ohne Umstellung
    con = dbm.connect(welt.db)
    assert spalten(con) == neu_angelegt
    assert con.execute("SELECT count(*) FROM files WHERE status='done'").fetchone()[0] == 2
    con.close()
    welt.gelesen.clear()
    scans, _ = welt.lauf()
    assert scans[0].rechecked == 2 and welt.gelesen == []
    scans, _ = welt.lauf()
    assert scans[0].rechecked == 0                                # gespeicherte Kennung ist wiedererkennbar


@pytest.mark.parametrize("umgestellt", [False, True], ids=["neu angelegt", "umgestellt"])
def test_aeltere_programmversion_kann_weiter_schreiben(welt, umgestellt):
    viele(welt.root, 1)
    welt.lauf(welt.root)
    if umgestellt:
        for name in NEUE_SPALTEN:
            welt.con.execute(f"ALTER TABLE files DROP COLUMN {name}")
        welt.con.commit()
        dbm.connect(welt.db).close()
    (welt.root / "neu.pdf").write_text("Gartenpflege Petersen")
    s = os.stat(welt.root / "neu.pdf")
    alt = sqlite3.connect(welt.db)                                # schreibt genau die Spalten der früheren Version
    alt.execute("INSERT INTO files(id, root_id, relpath, ext, kind, size, mtime, status, error, seen_at) VALUES"
                " ((SELECT CAST(value AS INTEGER)+1 FROM meta WHERE key='file_id_highwater'), 1, 'neu.pdf', '.pdf',"
                " 'pdf', ?, ?, 'pending', NULL, 1)", (s.st_size, s.st_mtime))
    alt.commit()
    alt.close()
    _, ps = welt.lauf()
    assert ps.done == 1 and welt.treffer("Petersen") == ["neu.pdf"]


# --- Probe der Texterkennung ----------------------------------------------------------------------

class Liest:
    def __init__(self, text=indexer.OCR_PROBE_TEXT, fehler=None):
        self.text, self.fehler, self.bilder = text, fehler, []

    def recognize_image(self, img):
        self.bilder.append(img)
        if self.fehler:
            raise self.fehler
        return OcrResult(self.text, 0.9)

    recognize_file = recognize_bytes = recognize_image


def fotos(root, n, ab=0):
    root.mkdir(parents=True, exist_ok=True)
    for i in range(ab, ab + n):
        text_image([f"Bon {i}"], size=(300, 200), font_size=20).save(root / f"foto{i}.png")


def mit_engine(monkeypatch, machen):
    from belegsuche import ocr
    monkeypatch.setattr(ocr, "make_engine", machen)


def nicht_installiert(name):
    raise RuntimeError("Tesseract ist nicht installiert (brew install tesseract).")


@pytest.fixture
def echt(tmp_path, monkeypatch):
    """Wie welt, aber mit dem richtigen Leser."""
    root = tmp_path / "belege"
    root.mkdir()
    monkeypatch.setattr(indexer, "SETTLE_SECONDS", 0)
    db = tmp_path / "ablage" / "index.db"
    con = dbm.connect(db)
    w = SimpleNamespace(root=root, db=db, con=con, log=[])
    w.lauf = lambda **kw: indexer.run_index(con, [str(root)], log=w.log.append, **kw)
    w.stand = lambda: {r["relpath"]: (r["status"], r["attempts"])
                       for r in con.execute("SELECT relpath, status, attempts FROM files")}
    yield w
    con.close()


@pytest.mark.parametrize("machen, grund", [
    (nicht_installiert, "nicht installiert"),
    (lambda n: Liest(fehler=RuntimeError("Vision-Fehler: Modell fehlt")), "Modell fehlt"),
    (lambda n: Liest(fehler=RuntimeError()), "RuntimeError"),
    (lambda n: Liest(text=""), "Testbild"),
    (lambda n: Liest(text="X"), "Testbild"),
    (lambda n: Liest(text="abc 12345"), "Testbild"),
])
def test_fehlende_oder_defekte_texterkennung(monkeypatch, machen, grund):
    mit_engine(monkeypatch, machen)
    with pytest.raises(indexer.OcrNotReady, match=grund):
        indexer._ready_engine("apple")


@pytest.mark.parametrize("text", [indexer.OCR_PROBE_TEXT, "Rechnunq 47ll", " rechnung 4711\n", "Reehnung 471l",
                                  "RECHNUNG 4711"])
def test_verlesene_zeichen_sind_kein_grund_anzuhalten(monkeypatch, text):
    engine = Liest(text=text)
    mit_engine(monkeypatch, lambda name: engine)
    assert indexer._ready_engine("apple") is engine


def test_testbild_braucht_kein_freetype(monkeypatch):
    from PIL import ImageFont
    monkeypatch.setattr(ImageFont, "truetype", nicht_installiert)
    monkeypatch.setattr(ImageFont, "load_default", nicht_installiert)
    bild = indexer._probe_image().convert("L")
    dunkel = sum(bild.histogram()[:128]) / (bild.width * bild.height)
    assert bild.width > 800 and 0.01 < dunkel < 0.3               # schwarze Schrift auf weißem Grund


@pytest.mark.vision
def test_probe_mit_echter_texterkennung():
    assert "4711" in indexer._ready_engine("apple").recognize_image(indexer._probe_image()).text


def test_texterkennung_startet_erst_bei_bedarf_und_wird_einmal_geprobt(monkeypatch):
    innen, gemacht = Liest(), []
    mit_engine(monkeypatch, lambda name: gemacht.append(name) or innen)
    engine = indexer._LazyEngine("apple")
    assert gemacht == []
    for methode in (engine.recognize_image, engine.recognize_file, engine.recognize_bytes):
        assert methode("x").text == indexer.OCR_PROBE_TEXT
    assert gemacht == ["apple"] and len(innen.bilder) == 4 and innen.bilder[1:] == ["x"] * 3


def test_gescheiterte_probe_wird_beim_naechsten_gebrauch_wiederholt(monkeypatch):
    engine = indexer._LazyEngine("apple")
    mit_engine(monkeypatch, nicht_installiert)
    for _ in range(2):
        with pytest.raises(indexer.OcrNotReady):
            engine.recognize_image("x")
    mit_engine(monkeypatch, lambda name: Liest())
    assert engine.recognize_image("x").text


@pytest.mark.parametrize("arbeiter", [1, 2])
def test_ohne_texterkennung_wird_eingelesen_was_sie_nicht_braucht(echt, monkeypatch, arbeiter):
    from .conftest import digital_pdf
    digital_pdf(echt.root / "a.pdf", [["Dachdecker Kowalski Rechnung", "Sehr geehrte Damen und Herren"]])
    make_eml(echt.root / "m.eml", text="Mailtext Kowalski")
    mit_engine(monkeypatch, nicht_installiert)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")                   # auch der Arbeitsprozess findet kein Tesseract
    _, ps = echt.lauf(engine_name="tesseract", workers=arbeiter)
    assert ps.done == 2 and set(echt.stand().values()) == {("done", 0)}


@pytest.mark.parametrize("arbeiter", [1, 2])
def test_fehlende_texterkennung_macht_dateien_nicht_zu_fehlern(echt, monkeypatch, arbeiter):
    from .conftest import digital_pdf
    digital_pdf(echt.root / "z.pdf", [["Dachdecker Kowalski Rechnung", "Sehr geehrte Damen und Herren"]])
    make_eml(echt.root / "m.eml", text="Mailtext Kowalski")
    fotos(echt.root, 5)
    mit_engine(monkeypatch, nicht_installiert)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    _, ps = echt.lauf(engine_name="tesseract", workers=arbeiter)
    assert "nicht installiert" in ps.ocr_off and ps.ocr_waiting == 5 and ps.done == 2 and ps.errors == 0
    stand = echt.stand()
    assert stand.pop("z.pdf") == stand.pop("m.eml") == ("done", 0) and set(stand.values()) == {("pending", 0)}
    assert len(Searcher(echt.db).search("Kowalski").hits) == 2
    _, ps = echt.lauf(engine=Liest(text="Quittung Baumarkt Nord Silikon Schrauben"))   # nach der Behebung geht es weiter
    assert ps.done == 5 and ps.errors == 0 and ps.ocr_off is None


@pytest.mark.parametrize("arbeiter", [1, 2])
@pytest.mark.parametrize("art", ["Foto", "Mail mit Foto", "Scan"])
def test_ausfall_gilt_nie_als_fehler_der_datei(echt, monkeypatch, art, arbeiter):
    """Auch nicht als „Anhang nicht lesbar“: sonst stünde die Mail ohne ihren Anhang als fertig im Index."""
    foto = echt.root.parent / "bon.png"
    text_image(["Bon"], size=(300, 200), font_size=20).save(foto)
    if art == "Foto":
        shutil.copy(foto, echt.root)
    elif art == "Scan":
        text_image(["Bon"], size=(300, 200)).save(echt.root / "scan.pdf", "PDF")
    else:
        make_eml(echt.root / "m.eml", text="Mailtext", attachments=[("bon.png", foto.read_bytes(), "image/png")])
    mit_engine(monkeypatch, nicht_installiert)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    _, ps = echt.lauf(engine_name="tesseract", workers=arbeiter)
    assert ps.ocr_off and ps.ocr_waiting == 1 and set(echt.stand().values()) == {("pending", 0)}
    assert echt.con.execute("SELECT count(*) FROM pages").fetchone()[0] == 0


class Wackelt(Liest):
    """Arbeitet erst, fällt dann aus: ab dem n-ten Bild wirft sie oder liefert nichts mehr."""

    def __init__(self, ab, wie, bis=10**9):
        super().__init__()
        self.ab, self.wie, self.bis, self.n = ab, wie, bis, 0

    def recognize_image(self, img):
        self.n += 1
        if self.ab <= self.n < self.bis:
            if self.wie == "wirft":
                raise RuntimeError("Vision-Dienst weg")
            return OcrResult("", 0.0)
        if getattr(img, "size", None) == indexer._probe_image().size:
            return OcrResult(indexer.OCR_PROBE_TEXT, 1.0)
        return OcrResult("Quittung Baumarkt Nord Musterstadt Schrauben Silikon Summe 11,48 EUR", 0.9)

    recognize_file = recognize_bytes = recognize_image


@pytest.mark.parametrize("wie", ["wirft", "liefert nichts"])
def test_spaeterer_ausfall_gilt_nicht_als_fehler_der_dateien(echt, monkeypatch, wie):
    fotos(echt.root, 5)
    foto = (echt.root / "foto0.png").read_bytes()
    make_eml(echt.root / "m.eml", text="Mailtext", attachments=[("bon.png", foto + b"x", "image/png")])
    engine = Wackelt(4, wie)                                       # Probe, zwei Fotos – dann ist sie weg
    mit_engine(monkeypatch, lambda n: engine)
    _, ps = echt.lauf()
    assert ps.ocr_off and ps.errors == 0 and ps.done == 2 and ps.ocr_waiting == 4
    assert sorted(echt.stand().values()) == [("done", 0)] * 2 + [("pending", 0)] * 4


def test_ein_unlesbares_bild_bei_arbeitender_texterkennung_ist_ein_fehler_der_datei(echt, monkeypatch):
    fotos(echt.root, 3)
    boese = [False]

    class Empfindlich(Wackelt):                                    # genau ein Bild bringt sie aus dem Tritt
        def recognize_file(self, path):
            boese[0] = path.name == "foto1.png"
            return self.recognize_image(path)

        def recognize_image(self, img):
            if boese[0] and getattr(img, "size", None) != indexer._probe_image().size:
                raise RuntimeError("Vision-Fehler: Bild")
            return super().recognize_image(img)

    mit_engine(monkeypatch, lambda n: Empfindlich(10**9, ""))
    _, ps = echt.lauf()
    assert ps.ocr_off is None and ps.errors == 1 and ps.done == 2 and echt.stand()["foto1.png"][0] == "error"


def test_leeres_blatt_bei_arbeitender_texterkennung(echt, monkeypatch):
    fotos(echt.root, 1)
    engine = Wackelt(2, "liefert nichts", bis=3)
    mit_engine(monkeypatch, lambda n: engine)
    _, ps = echt.lauf()
    assert ps.ocr_off is None and ps.done == 1


def test_kaputtes_bildformat_ist_kein_ausfall(monkeypatch):
    from belegsuche.ocr import ImageFormatError
    innen = Liest()
    mit_engine(monkeypatch, lambda n: innen)
    engine = indexer._LazyEngine("apple")
    engine.recognize_image("x")
    innen.fehler = ImageFormatError("Bildformat nicht lesbar")
    with pytest.raises(ImageFormatError):
        engine.recognize_image("y")
    assert len(innen.bilder) == 3                                  # ohne neue Probe


def test_ein_aussetzer_beim_start_haelt_auch_einen_einzelnen_prozess_nicht_an(echt, monkeypatch):
    fotos(echt.root, 2)
    engine = Wackelt(1, "wirft", bis=indexer.OCR_PROBE_ATTEMPTS)   # alle Versuche bis auf den letzten
    mit_engine(monkeypatch, lambda n: engine)
    _, ps = echt.lauf()
    assert ps.ocr_off is None and ps.done == 2


def test_ausgefallene_texterkennung_wird_nicht_bei_jeder_datei_neu_versucht(monkeypatch):
    versuche = []
    mit_engine(monkeypatch, lambda n: versuche.append(n) or nicht_installiert(n))
    engine = indexer._LazyEngine("tesseract", indexer.OCR_PROBE_ATTEMPTS)
    for _ in range(10):
        with pytest.raises(indexer.OcrNotReady):
            engine.recognize_image("x")
    assert len(versuche) == indexer.OCR_PROBE_ATTEMPTS


def test_auftrag_ohne_texterkennung(tmp_path, monkeypatch):
    from .conftest import digital_pdf
    monkeypatch.setattr(indexer, "_WORKER_ENGINE", vorher := Liest())
    fotos(tmp_path, 1)
    digital_pdf(tmp_path / "a.pdf", [["Dachdecker Kowalski Rechnung"]])
    with pytest.raises(indexer.OcrNotReady):
        indexer._extract_without_ocr(str(tmp_path / "foto0.png"))
    assert "Kowalski" in indexer._extract_without_ocr(str(tmp_path / "a.pdf")).pages[0].text
    assert indexer._WORKER_ENGINE is vorher and vorher.bilder == []


class Pool:
    """Führt die Aufträge im eigenen Prozess aus. arbeit(Datei, Markierung) liefert das Ergebnis oder wirft."""
    _processes = {}

    def __init__(self, arbeit, log):
        self.arbeit, self.log, self.beendet = arbeit, log, False

    def submit(self, fn, path, marker, *_):
        f = Future()
        self.log.append(os.path.basename(path))
        if fn is indexer._extract_without_ocr and self.arbeit(os.path.basename(path), None) is not DIGITAL:
            f.set_exception(indexer.OcrNotReady("ausgefallen"))
            return f
        try:
            f.set_result(self.arbeit(os.path.basename(path), marker))
        except BaseException as e:
            f.set_exception(e)
        return f

    def shutdown(self, **kw):
        self.beendet = True


@pytest.fixture
def mit_pool(echt, monkeypatch):
    pools, auftraege = [], []

    def lauf(arbeit, n=2, **kw):
        fotos(echt.root, n)
        monkeypatch.setattr(indexer, "_make_pool", lambda *a: pools.append(Pool(arbeit, auftraege)) or pools[-1])
        return echt.lauf(workers=2, **kw)

    return SimpleNamespace(lauf=lauf, pools=pools, auftraege=auftraege, stand=echt.stand, echt=echt)


GELESEN = [PageText(1, "Quittung Baumarkt", "ocr", 0.9)], []
DIGITAL = [PageText(1, "Quittung Baumarkt", "text", None)], []


def probe_laeuft(marker):
    Path(marker + indexer.PROBE_SUFFIX).touch()


@pytest.mark.parametrize("wie", ["scheitert", "stürzt ab", "hängt"])
def test_ausgefallene_texterkennung_im_arbeitsprozess(mit_pool, wie):
    """Was sie braucht, bleibt offen; was sie nicht braucht, wird eingelesen – auch wenn es weiter hinten kommt."""
    fotos(mit_pool.echt.root, 8, ab=90)                            # „foto9x“ brauchen keine Texterkennung

    def arbeit(name, marker):
        if name.startswith("foto9"):
            return DIGITAL
        if marker is None:
            return None
        if wie == "scheitert":
            raise indexer.OcrNotReady("Modell fehlt")
        probe_laeuft(marker)
        if wie == "hängt":
            Path(marker).write_text("Stapelspur")
        raise BrokenProcessPool("tot")

    _, ps = mit_pool.lauf(arbeit, n=4)
    assert ("Modell fehlt" if wie == "scheitert" else "antwortet dabei nicht") in ps.ocr_off
    stand = mit_pool.stand()
    assert {v for k, v in stand.items() if not k.startswith("foto9")} == {("pending", 0)} and len(stand) == 12
    assert {v for k, v in stand.items() if k.startswith("foto9")} == {("done", 0)}
    assert ps.ocr_waiting == 4 and ps.errors == 0 and ps.done == 8
    assert sum("arbeitet nicht" in s for s in mit_pool.echt.log) == 1
    assert len(mit_pool.auftraege) <= 12 + 2 * indexer.OCR_PROBE_ATTEMPTS + 4   # kein Endloslauf


def test_einzelne_aussetzer_der_probe_halten_den_lauf_nicht_an(mit_pool):
    """Unter Last hängt Vision gelegentlich; erst mehrere Ausfälle ohne Erfolg dazwischen sind ein Ausfall."""
    aufrufe = [0]

    def arbeit(name, marker):
        aufrufe[0] += 1
        if aufrufe[0] % 4 == 0:                                    # jeder vierte Versuch
            raise indexer.OcrNotReady("Aussetzer")
        return GELESEN

    _, ps = mit_pool.lauf(arbeit, n=16)
    assert ps.done == 16 and ps.errors == 0 and aufrufe[0] >= 20   # also deutlich mehr als drei Aussetzer


def test_dateien_ohne_texterkennung_sind_kein_erfolg_der_texterkennung(mit_pool):
    fotos(mit_pool.echt.root, 30, ab=10)

    def arbeit(name, marker):
        if name == "foto0.png":
            if marker is None:
                return None
            raise indexer.OcrNotReady("Modell fehlt")
        return DIGITAL

    _, ps = mit_pool.lauf(arbeit, n=1)
    assert ps.ocr_off == "Modell fehlt" and ps.ocr_waiting == 1
    assert mit_pool.auftraege.count("foto0.png") == indexer.OCR_PROBE_ATTEMPTS
    assert mit_pool.stand()["foto0.png"] == ("pending", 0)


def test_probe_eines_anderen_prozesses_entschuldigt_die_abstuerzende_datei_nicht(mit_pool):
    """Nach einem Neustart proben alle Prozesse gleichzeitig. Stürzt dabei eine Datei ab, reißt sie die anderen mit –
    trotzdem zählt ihr Absturz, sonst käme kein Lauf je an ihr vorbei."""
    def arbeit(name, marker):
        if name == "foto0.png":
            raise BrokenProcessPool("tot")
        if mit_pool.auftraege.count("foto0.png") < 2 and len(mit_pool.auftraege) < 4:
            probe_laeuft(marker)
            raise BrokenProcessPool("mitgerissen")
        return GELESEN

    _, ps = mit_pool.lauf(arbeit, n=3)
    stand = mit_pool.stand()
    assert stand["foto0.png"] == ("error", 3) and ps.errors == 1
    assert {stand["foto1.png"], stand["foto2.png"]} == {("done", 0)}


def test_mitgerissene_proben_sind_kein_ausfall(mit_pool):
    """Mehrere Abstürze, bei denen andere Prozesse gerade probten, sagen nichts über die Texterkennung."""
    def arbeit(name, marker):
        if mit_pool.auftraege.count(name) == 1:
            probe_laeuft(marker)
            raise BrokenProcessPool("mitgerissen")
        return DIGITAL

    _, ps = mit_pool.lauf(arbeit, n=16)
    assert ps.ocr_off is None and ps.done == 16 and ps.errors == 0


def test_mitgerissene_probe_gilt_nicht_fuer_den_naechsten_absturz(mit_pool):
    """Die Markierung einer mitgerissenen Probe muss weg: Stürzt die Datei danach selbst ab, liegt es an ihr."""
    def arbeit(name, marker):
        if name == "foto0.png":
            if mit_pool.auftraege.count(name) == 1:
                probe_laeuft(marker)
            raise BrokenProcessPool("tot")
        return GELESEN if mit_pool.auftraege.count(name) > 1 else (_ for _ in ()).throw(BrokenProcessPool("mitgerissen"))

    _, ps = mit_pool.lauf(arbeit, n=2)
    assert mit_pool.stand() == {"foto0.png": ("error", 3), "foto1.png": ("done", 0)} and ps.ocr_off is None


@pytest.mark.parametrize("wie", ["hängt", "stürzt ab"])
def test_unveraenderte_mail_die_das_neulesen_zum_absturz_bringt_wird_ein_fehler(echt, monkeypatch, wie):
    """Sonst hinge oder stürzte jeder weitere Lauf an ihr."""
    make_eml(echt.root / "m.eml", text="Mailtext Kowalski")
    echt.lauf(engine=Liest())
    echt.con.execute("UPDATE parts SET note=? WHERE part_no=0", (dbm.STALE_MAIL_HEAD_NOTE,))
    echt.con.commit()

    def arbeit(name, marker):
        if wie == "hängt":
            Path(marker).write_text("Stapelspur")
        raise BrokenProcessPool("tot")

    monkeypatch.setattr(indexer, "_make_pool", lambda *a: Pool(arbeit, []))
    _, ps = echt.lauf(workers=2)
    assert echt.stand()["m.eml"][0] == "error" and ps.errors == 1


def test_pool_zweimal_beenden_ist_erlaubt():
    beendet = []
    indexer._kill_pool(SimpleNamespace(_processes=None, shutdown=lambda **kw: beendet.append(kw)))
    assert beendet


def test_absturz_bei_ausgefallener_texterkennung_zaehlt_als_versuch(mit_pool):
    """Sonst liefe eine abstürzende Datei endlos im Kreis, sobald die Texterkennung als ausgefallen gilt."""
    def arbeit(name, marker):
        mit_pool.auftraege.append(name)
        assert len(mit_pool.auftraege) < 60, "Endloslauf"
        if marker is None:
            raise AssertionError
        probe_laeuft(marker)
        raise BrokenProcessPool("tot")

    with pytest.MonkeyPatch.context() as m:
        m.setattr(indexer, "_extract_without_ocr", lambda *a: None)   # die Attrappe hält es für einen normalen Auftrag
        m.setattr(Pool, "submit", lambda self, fn, path, marker, *_: _roh_einreihen(self, path, marker))
        _, ps = mit_pool.lauf(arbeit, n=1)
    assert ps.ocr_off and mit_pool.stand()["foto0.png"] == ("error", 3)


def _roh_einreihen(pool, path, marker):
    f = Future()
    try:
        f.set_result(pool.arbeit(os.path.basename(path), marker))
    except Exception as e:
        f.set_exception(e)
    return f


def test_haengende_datei_bleibt_eine_haengende_datei(mit_pool):
    def arbeit(name, marker):
        if name == "foto0.png":
            Path(marker).write_text("Stapelspur")
            raise BrokenProcessPool("Zeitlimit")
        return GELESEN

    _, ps = mit_pool.lauf(arbeit, n=2)
    assert mit_pool.stand()["foto0.png"][0] == "error" and mit_pool.stand()["foto1.png"] == ("done", 0)
    assert mit_pool.auftraege.count("foto0.png") == 2
    protokoll = (mit_pool.echt.db.parent / indexer.HANG_LOG).read_text()
    assert "foto0.png  (erster Versuch, Zeitlimit 600 s)" in protokoll
    assert "foto0.png  (Wiederholung allein, Zeitlimit 120 s)" in protokoll


@pytest.mark.parametrize("fehler", [SystemExit(7), KeyboardInterrupt()])
def test_abbruch_aus_dem_arbeitsprozess_raeumt_auf(mit_pool, fehler):
    def arbeit(name, marker):
        raise fehler

    if isinstance(fehler, SystemExit):
        with pytest.raises(SystemExit):
            mit_pool.lauf(arbeit)
    else:
        _, ps = mit_pool.lauf(arbeit)
        assert ps.interrupted
    assert set(mit_pool.stand().values()) == {("pending", 0)} and mit_pool.pools[0].beendet


@pytest.mark.parametrize("geaendert", [True, False])
def test_lesefehler_im_arbeitsprozess(mit_pool, geaendert):
    def arbeit(name, marker):
        if name == "foto0.png":
            if geaendert:
                (mit_pool.echt.root / name).write_bytes(b"wird gerade neu geschrieben")
            raise ExtractError("Bild nicht lesbar")
        return GELESEN

    _, ps = mit_pool.lauf(arbeit)
    assert mit_pool.stand()["foto0.png"][0] == ("pending" if geaendert else "error") and ps.done == 1
    sha = mit_pool.echt.con.execute("SELECT failed_sha FROM files WHERE relpath='foto0.png'").fetchone()[0]
    assert (sha is None) == geaendert


def test_ausfall_kommt_aus_dem_arbeitsprozess_an():
    e = pickle.loads(pickle.dumps(indexer.OcrNotReady("Modell fehlt")))
    assert str(e) == "Modell fehlt" and not isinstance(e, Exception)


def test_zeitlimit_und_markierung_waehrend_der_probe(tmp_path, monkeypatch):
    import faulthandler
    marker, gesehen = tmp_path / "7.zeitlimit", []
    monkeypatch.setattr(faulthandler, "dump_traceback_later", lambda t, **kw: gesehen.append(t))
    monkeypatch.setattr(indexer, "_ready_engine",
                        lambda n: gesehen.append(Path(f"{marker}{indexer.PROBE_SUFFIX}").exists()) or Liest())
    monkeypatch.setattr(indexer, "_WORKER_ENGINE", indexer._LazyEngine("apple"))
    fotos(tmp_path / "x", 1)
    indexer._extract_job(str(tmp_path / "x" / "foto0.png"), str(marker), 5)
    assert gesehen[:4] == [5, indexer.OCR_PROBE_TIMEOUT, True, 5]
    assert list(tmp_path.glob("7.*")) == []                       # beide Markierungen sind wieder weg
    assert indexer._LazyEngine.guard is nullcontext               # und außerhalb der Datei gilt nichts davon


@pytest.mark.parametrize("was", ["stirbt", "scheitert", "liest Unsinn"])
def test_echte_arbeitsprozesse_mit_defekter_texterkennung(echt, monkeypatch, tmp_path, was):
    """Ein untergeschobenes tesseract: tötet seinen Arbeitsprozess, meldet einen Fehler oder liest Unsinn."""
    ordner = tmp_path / "bin"
    ordner.mkdir()
    t = ordner / "tesseract"
    t.write_text({"stirbt": "#!/bin/sh\nkill -9 $PPID\n", "scheitert": "#!/bin/sh\necho Modell fehlt >&2\nexit 1\n",
                  "liest Unsinn": "#!/bin/sh\ncat > /dev/null\necho kopf\n"}[was])
    t.chmod(0o755)
    monkeypatch.setenv("PATH", f"{ordner}:/usr/bin:/bin")
    fotos(echt.root, 3)
    make_eml(echt.root / "m.eml", text="Mailtext Kowalski")
    _, ps = echt.lauf(engine_name="tesseract", workers=2)
    assert {"stirbt": "antwortet dabei nicht", "scheitert": "Modell fehlt", "liest Unsinn": "Testbild"}[was] in ps.ocr_off
    stand = echt.stand()
    assert stand.pop("m.eml")[0] == "done" and set(stand.values()) == {("pending", 0)} and len(stand) == 3
    assert ps.ocr_waiting == 3 and ps.errors == 0


def test_kommandozeile_meldet_fehlende_texterkennung(tmp_path):
    fotos(tmp_path / "belege", 1)
    r = subprocess.run([sys.executable, "-c", "import sys; from belegsuche.cli import main; sys.exit(main())",
                        "--db", str(tmp_path / "i.db"), "index", str(tmp_path / "belege"), "--ocr", "tesseract"],
                       capture_output=True, text=True, env=os.environ | {"PATH": "/usr/bin:/bin"}, timeout=120,
                       cwd=Path(indexer.__file__).parent.parent)
    assert r.returncode == 1 and "Texterkennung arbeitet nicht" in r.stderr and "bleiben offen" in r.stderr
    assert "Traceback" not in r.stderr
    assert not list(Path(os.environ.get("TMPDIR", "/tmp")).glob(f"belegsuche-*/{tmp_path.name}"))


# --- Hängerprotokoll ------------------------------------------------------------------------------

@pytest.fixture
def haenger(welt, tmp_path):
    marker = tmp_path / "7.zeitlimit"
    marker.write_text("Stapelspur Zeile 1\n")
    protokoll = welt.db.parent / indexer.HANG_LOG
    schreiben = lambda: indexer._log_hang(welt.con, {"relpath": "a.pdf"}, str(marker))   # noqa: E731
    return SimpleNamespace(protokoll=protokoll, schreiben=schreiben, tmp=tmp_path)


def test_haengerprotokoll_wird_fortgeschrieben(haenger):
    haenger.schreiben()
    haenger.schreiben()
    text = haenger.protokoll.read_text()
    assert text.count("Stapelspur Zeile 1") == 2 and text.count("  a.pdf  (erster Versuch, Zeitlimit 600 s)") == 2
    assert stat.S_IMODE(haenger.protokoll.stat().st_mode) == 0o600


def test_haengerprotokoll_einer_frueheren_version_wird_nur_fuer_den_besitzer_lesbar(haenger):
    haenger.protokoll.write_text("alt\n")
    haenger.protokoll.chmod(0o644)
    haenger.schreiben()
    assert haenger.protokoll.read_text().startswith("alt\n---")
    assert stat.S_IMODE(haenger.protokoll.stat().st_mode) == 0o600


def test_haengerprotokoll_eines_anderen_benutzers_bleibt_unberuehrt(haenger, monkeypatch):
    haenger.protokoll.write_text("fremd\n")
    monkeypatch.setattr(indexer.os, "geteuid", lambda: os.getuid() + 1)
    haenger.schreiben()
    assert haenger.protokoll.read_text() == "fremd\n"


@pytest.mark.parametrize("art", ["symbolisch", "hart"])
def test_haengerprotokoll_schreibt_nie_durch_eine_verknuepfung(haenger, art):
    original = haenger.tmp / "original.txt"
    original.write_text("Original")
    (haenger.protokoll.symlink_to if art == "symbolisch" else haenger.protokoll.hardlink_to)(original)
    haenger.schreiben()
    assert original.read_text() == "Original"


def test_haengerprotokoll_legt_hinter_einer_verknuepfung_nichts_an(haenger):
    haenger.protokoll.symlink_to(haenger.tmp / "neu.txt")
    haenger.schreiben()
    assert not (haenger.tmp / "neu.txt").exists()


def test_haengerprotokoll_bleibt_an_einer_roehre_nicht_haengen(haenger):
    os.mkfifo(haenger.protokoll)
    haenger.schreiben()                                            # ohne Leser würde open() sonst ewig warten
    assert stat.S_ISFIFO(haenger.protokoll.stat().st_mode)
