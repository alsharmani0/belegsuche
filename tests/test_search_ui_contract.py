"""Such-UI-Verträge ausschließlich mit künstlichen temporären Indexdaten."""
from __future__ import annotations

import http.client
import json
import select
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer
from urllib.parse import quote

import pytest

from belegsuche import db as dbm
from belegsuche import search as search_module
from belegsuche import server as srv
from belegsuche.search import Searcher


def _index(tmp_path, documents):
    """(Wurzelname, relativer Pfad, Text, Status); keine echten Belege oder OCR."""
    db_path = tmp_path / "index.db"
    con = dbm.connect(db_path)
    roots = {}
    for i, (root_name, relpath, text, status) in enumerate(documents):
        root = tmp_path / root_name
        root.mkdir(exist_ok=True)
        if root_name not in roots:
            roots[root_name] = con.execute("INSERT INTO roots(path) VALUES (?)", (str(root),)).lastrowid
        original = root / relpath
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_text("künstlicher Beleg", encoding="utf-8")
        fid = con.execute(
            "INSERT INTO files(root_id, relpath, status, sha256, pages) VALUES (?, ?, ?, ?, 1)",
            (roots[root_name], relpath, status, f"synthetisch-{i}"),
        ).lastrowid
        con.execute("INSERT INTO pages(file_id, page_no, text) VALUES (?, 1, ?)", (fid, text))
        dbm.index_file_text(con, fid, relpath)
    con.commit()
    con.close()
    return Searcher(db_path)


def test_folder_hints_distinguish_equal_filenames_across_result_pages(tmp_path):
    searcher = _index(tmp_path, [("SSD", f"Haus-{i:02d}/Eingang/Beleg.pdf", "Kesselwartung", "done")
                                 for i in range(39)])
    first = searcher.search("Kesselwartung")
    second = searcher.search("Kesselwartung", offset=30)
    complete = searcher.search("Kesselwartung", limit=100)
    assert (len(first.hits), len(second.hits)) == (30, 9)
    assert first.total == second.total == 39
    assert first.ranking == second.ranking
    assert not first.limited
    assert [(h.file_id, h.folder_hint) for h in first.hits + second.hits] == [
        (h.file_id, h.folder_hint) for h in complete.hits]
    assert {h.folder_hint for h in complete.hits} == {f"Haus-{i:02d}/Eingang" for i in range(39)}


def test_folder_hints_include_root_only_when_required(tmp_path):
    searcher = _index(tmp_path, [
        ("SSD-A", "Eingang/Beleg.pdf", "Kesselwartung", "done"),
        ("SSD-B", "Eingang/Beleg.pdf", "Kesselwartung", "done"),
        ("SSD-A", "Archiv/Eindeutig.pdf", "Kesselwartung", "done"),
    ])
    hits = searcher.search("Kesselwartung").hits
    assert {h.folder_hint for h in hits if h.filename == "Beleg.pdf"} == {
        "SSD-A/Eingang", "SSD-B/Eingang"}
    assert next(h for h in hits if h.filename == "Eindeutig.pdf").folder_hint == ""
    # Eine gleichnamige Datei ohne Bezug zur Suche darf den Hinweis nicht verlängern.
    con = dbm.connect(searcher.db_path)
    con.execute("UPDATE pages SET text = 'Dachziegel' WHERE file_id=2")
    dbm.index_file_text(con, 2, "Eingang/Beleg.pdf")
    con.commit()
    con.close()
    assert next(h for h in searcher.search("Kesselwartung").hits if h.filename == "Beleg.pdf").folder_hint == ""


def test_grouped_copies_do_not_require_filename_disambiguation(tmp_path):
    searcher = _index(tmp_path, [("SSD", f"{folder}/Beleg.pdf", "Kesselwartung", "done")
                                 for folder in ("Alt", "Neu")])
    con = dbm.connect(searcher.db_path)
    con.execute("UPDATE files SET sha256 = 'identische-kuenstliche-kopien'")
    con.commit()
    con.close()
    [hit] = searcher.search("Kesselwartung").hits
    assert hit.duplicates and hit.folder_hint == ""


def test_indexing_status_preserves_pending_and_processing(tmp_path):
    searcher = _index(tmp_path, [("SSD", f"{status}.pdf", "Kesselwartung", status)
                                 for status in ("done", "pending", "processing")])
    hits = searcher.search("Kesselwartung").hits
    assert {(h.indexing_status, h.outdated) for h in hits} == {
        ("done", False), ("pending", True), ("processing", True)}


def test_unavailable_file_and_offline_root_are_distinct(tmp_path):
    searcher = _index(tmp_path, [(root, "Beleg.pdf", "Kesselwartung", "done")
                                 for root in ("Online", "Offline")])
    (tmp_path / "Online" / "Beleg.pdf").unlink()
    (tmp_path / "Offline").rename(tmp_path / "Abgezogen")
    hits = searcher.search("Kesselwartung").hits
    assert {(h.root_online, h.available) for h in hits} == {(True, False), (False, False)}


@pytest.mark.parametrize("candidate_limit,top_limit", [(3, 300), (400, 3)])
def test_limited_flag_does_not_present_truncated_results_as_complete(tmp_path, monkeypatch,
                                                                  candidate_limit, top_limit):
    searcher = _index(tmp_path, [("SSD", f"Beleg-{i}.pdf", "Kesselwartung", "done") for i in range(8)])
    monkeypatch.setattr(search_module, "CANDIDATE_LIMIT", candidate_limit)
    monkeypatch.setattr(search_module, "GROUP_FETCH_MAX_DF", 1)
    monkeypatch.setattr(search_module, "TF_TOP", top_limit)
    response = searcher.search("Kesselwartung")
    assert response.limited and response.total == 3
    assert len(response.hits) == 3


def test_unknown_removal_preserves_original_phrases_ids_amounts_and_unicode(tmp_path, monkeypatch):
    searcher = _index(tmp_path, [("SSD", "Beleg.pdf", 'Müller Öl RE-2021/00487 Betrag 1.234,56 €', "done")])
    query = '🧾 „Müller Öl“ RE-2021/00487 GlÖrps glörps 1.234,56 €'
    parsed = []
    original_parse = search_module.parse_query

    def count_parse(text):
        parsed.append(text)
        return original_parse(text)

    monkeypatch.setattr(search_module, "parse_query", count_parse)
    response = searcher.search(query)
    assert parsed == [query]
    assert response.unknown == ["gloerps"]
    assert response.query_without_unknown == query.replace("GlÖrps", "").replace("glörps", "").strip()
    assert [t["source"] for t in response.terms] == [
        '„Müller Öl“', 'RE-2021/00487', 'GlÖrps', '1.234,56 €']
    assert [t for t in response.terms if not t["known"]] == [{"source": "GlÖrps", "known": False}]
    assert all(set(t) == {"source", "known"} for t in response.terms)


def test_unknown_phrase_removal_includes_quotes_and_preserves_nfd_spelling(tmp_path):
    searcher = _index(tmp_path, [("SSD", "Beleg.pdf", "Müller Wartung", "done")])
    query = 'Mu\u0308ller „Quuxzzzz Unbekannt“ Wartung'
    response = searcher.search(query)
    assert response.query_without_unknown == "Mu\u0308ller  Wartung"
    assert next(t for t in response.terms if not t["known"])["source"] == '„Quuxzzzz Unbekannt“'


def test_unknown_removal_never_deletes_overlapping_known_amount(tmp_path):
    # Die Maskierung des Betrags kann ein späteres Parsermuster über mehrere Originalteile führen.
    searcher = _index(tmp_path, [("SSD", "Beleg.pdf", "Wartung 9142 Euro", "done")])
    response = searcher.search("Wartung RE 9142 Euro 500 Quuxzzzz")
    assert "9142 Euro" in response.query_without_unknown
    assert "Wartung" in response.query_without_unknown
    assert "500" not in response.query_without_unknown and "Quuxzzzz" not in response.query_without_unknown


def test_singleton_groups_only_check_file_availability_for_current_page(tmp_path, monkeypatch):
    searcher = _index(tmp_path, [("SSD", f"Beleg-{i:02d}.pdf", "Kesselwartung", "done")
                                 for i in range(39)])
    checked = []
    exists = search_module.os.path.exists

    def count_exists(path):
        checked.append(path)
        return exists(path)

    monkeypatch.setattr(search_module.os.path, "exists", count_exists)
    response = searcher.search("Kesselwartung")
    assert len(response.hits) == 30 and len(checked) == 30


def test_ranking_changes_when_main_copy_and_other_folder_hints_change(tmp_path):
    searcher = _index(tmp_path, [
        ("SSD", "Frueh/Beleg.pdf", "Kesselwartung", "done"),
        ("SSD", "Spaet/Kopie.pdf", "Kesselwartung", "done"),
        ("SSD", "Drittes/Beleg.pdf", "Kesselwartung", "done"),
    ])
    con = dbm.connect(searcher.db_path)
    con.execute("UPDATE files SET sha256 = 'kopie' WHERE id IN (1, 2)")
    con.commit()
    con.close()
    before = searcher.search("Kesselwartung")
    assert {h.folder_hint for h in before.hits} == {"Frueh", "Drittes"}
    (tmp_path / "SSD" / "Frueh" / "Beleg.pdf").unlink()
    after = searcher.search("Kesselwartung")
    assert {h.filename for h in after.hits} == {"Kopie.pdf", "Beleg.pdf"}
    assert {h.folder_hint for h in after.hits} == {""}
    assert before.ranking != after.ranking


def test_search_api_exposes_contract_and_paginates(tmp_path):
    searcher = _index(tmp_path, [("SSD", f"Haus-{i:02d}/Beleg.pdf", "Müller Wartung", "pending")
                                 for i in range(39)])
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), None)
    port = httpd.server_address[1]
    httpd.RequestHandlerClass = srv.make_handler(searcher, port)
    worker = threading.Thread(target=httpd.serve_forever, daemon=True)
    worker.start()
    try:
        responses = []
        for offset in (0, 30):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                connection.request("GET", f"/api/search?q={quote('Müller Quuxzzzz')}&offset={offset}")
                response = connection.getresponse()
                assert response.status == 200
                responses.append(json.loads(response.read()))
            finally:
                connection.close()
        first, second = responses
        assert (len(first["hits"]), len(second["hits"])) == (30, 9)
        assert first["ranking"] == second["ranking"]
        assert first["total"] == 39 and first["limited"] is False
        assert first["query_without_unknown"] == "Müller"
        assert next(t for t in first["terms"] if t["known"])["source"] == "Müller"
        assert all(h["folder_hint"] and h["indexing_status"] == "pending" and h["root_online"]
                   for h in first["hits"] + second["hits"])
    finally:
        httpd.shutdown()
        httpd.server_close()
        worker.join(5)


@pytest.mark.parametrize("stop", ["finish", "kill"])
def test_processing_api_requires_live_processing_phase_and_matching_root(tmp_path, monkeypatch, stop):
    searcher = _index(tmp_path, [(root, "Beleg.pdf", "Kesselwartung", "processing")
                                 for root in ("Aktiv", "Andere-Root")])
    script = f'''
import sys
from pathlib import Path
from belegsuche import db as dbm
from belegsuche import indexer
path = Path({str(searcher.db_path)!r})
with indexer.acquire_lock(path):
    print("locked", flush=True)
    sys.stdin.readline()
    con = dbm.connect(path)
    def working(con, todo, engine, progress):
        con.execute("UPDATE files SET status='processing' WHERE root_id=1")
        con.commit()
        print("processing", flush=True)
        sys.stdin.readline()
    indexer._process_sequential = working
    indexer.process_pending(con, engine=object(), root_ids=[1], log=lambda s: None)
    print("finished", flush=True)
    sys.stdin.readline()
    con.close()
'''
    worker = subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), None)
    port = httpd.server_address[1]
    httpd.RequestHandlerClass = srv.make_handler(searcher, port)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def marker(expected):
        assert select.select([worker.stdout], [], [], 10)[0], "temporärer Indexworker antwortet nicht"
        actual = worker.stdout.readline().strip()
        assert actual == expected, actual or worker.stderr.read()

    def statuses():
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request("GET", "/api/search?q=Kesselwartung")
            response = connection.getresponse()
            assert response.status == 200
            return {h["root"].rsplit("/", 1)[-1]: h["indexing_status"]
                    for h in json.loads(response.read())["hits"]}
        finally:
            connection.close()

    def advance():
        worker.stdin.write("\n")
        worker.stdin.flush()

    try:
        marker("locked")
        # Dieselbe Exklusivsperre wird auch vor der Verarbeitung und zur Ordnerverwaltung gehalten.
        assert statuses() == {"Aktiv": "interrupted", "Andere-Root": "interrupted"}
        advance()
        marker("processing")
        assert srv._processing_roots(searcher.db_path) == (False, {1})
        assert statuses() == {"Aktiv": "processing", "Andere-Root": "interrupted"}
        # Ein Such-Snapshot von vor dem Zurücksetzen darf keine aktuelle Verarbeitung vortäuschen.
        original_search = searcher.search

        def stale_search(*args, **kwargs):
            response = original_search(*args, **kwargs)
            writer = dbm.connect(searcher.db_path)
            writer.execute("UPDATE files SET status='pending' WHERE id=1")
            writer.commit()
            writer.close()
            return response

        with monkeypatch.context() as patch:
            patch.setattr(searcher, "search", stale_search)
            assert statuses() == {"Aktiv": "interrupted", "Andere-Root": "interrupted"}
        writer = dbm.connect(searcher.db_path)
        writer.execute("UPDATE files SET status='processing' WHERE id=1")
        writer.commit()
        writer.close()
        if stop == "finish":
            advance()
            marker("finished")
            # Nach der Verarbeitungsphase ist eine weiter gehaltene Sperre ebenfalls kein Beleg.
            assert statuses() == {"Aktiv": "interrupted", "Andere-Root": "interrupted"}
            advance()
        else:
            worker.kill()
        worker.wait(timeout=10)
        assert srv._processing_roots(searcher.db_path) == (False, set())
        assert statuses() == {"Aktiv": "interrupted", "Andere-Root": "interrupted"}
        # Die Anzeige darf die in SQLite gespeicherten Zustände nicht umschreiben.
        con = dbm.connect(searcher.db_path, readonly=True)
        try:
            assert [r[0] for r in con.execute("SELECT status FROM files ORDER BY id")] == ["processing"] * 2
        finally:
            con.close()
    finally:
        if worker.poll() is None:
            worker.kill()
        worker.wait(timeout=10)
        httpd.shutdown()
        httpd.server_close()
        thread.join(5)


def test_activity_marker_is_new_and_never_changes_or_locks_cli_start_lock(tmp_path, monkeypatch):
    from pathlib import Path
    from belegsuche.indexer import _processing_lock, acquire_lock
    searcher = _index(tmp_path, [("SSD", "Beleg.pdf", "Kesselwartung", "processing")])
    with acquire_lock(searcher.db_path) as lock:
        original = Path(lock.name).read_bytes()
        lock_stat = srv.os.fstat(lock.fileno())
        con = dbm.connect(searcher.db_path)
        try:
            with _processing_lock(con, [1]):
                original_flock = srv.fcntl.flock

                def marker_only(fd, operation):
                    checked = srv.os.fstat(fd if isinstance(fd, int) else fd.fileno())
                    assert (checked.st_dev, checked.st_ino) != (lock_stat.st_dev, lock_stat.st_ino)
                    return original_flock(fd, operation)

                with monkeypatch.context() as patch:
                    patch.setattr(srv.fcntl, "flock", marker_only)
                    assert srv._processing_roots(searcher.db_path) == (False, {1})
                    markers = list(Path(lock.name).parent.glob(Path(lock.name).stem + "-*.active"))
                    assert len(markers) == 1
                    markers[0].write_text('{"root_ids":')
                    assert srv._processing_roots(searcher.db_path) == (False, set())
            assert not markers[0].exists()
            assert Path(lock.name).read_bytes() == original
        finally:
            con.close()
