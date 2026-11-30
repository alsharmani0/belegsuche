"""Hausnummer mit Buchstabe, IBAN, Betrag mit Leerzeichen, Rangfolge vor der Kürzung, Gewichte bei laufendem
Einlesen, Abfrageplan und PDF mit einzelnen kaputten Seiten. Nur erfundene Daten."""
import os
import re
from contextlib import closing

import pytest

from belegsuche import db as dbm
from belegsuche import search as search_module
from belegsuche.extract import ExtractError, extract_full, extract_pdf
from belegsuche.indexer import run_index
from belegsuche.search import Searcher, parse_query

from .conftest import BytesEngine, digital_pdf, make_eml

FILLER = "Schreiben der Hausverwaltung Beispiel an die Eigentümer"
IBAN = "DE00111122223333444455"                 # erfunden (Prüfziffer 00 gibt es nicht)
IBAN_GRUPPEN = "DE00 1111 2222 3333 4444 55"


def quiet(_):
    pass


def index(tmp_path, texte: dict[str, str], zeiten: dict[str, float] | None = None):
    root = tmp_path / "ordner"
    for name, text in texte.items():
        make_eml(root / name, subject="Vorgang", text=f"{FILLER}\n{text}", date=None)
        if zeiten:
            os.utime(root / name, (zeiten[name], zeiten[name]))
    db = tmp_path / "i.db"
    with closing(dbm.connect(db)) as con:
        run_index(con, [str(root)], engine=BytesEngine(), log=quiet)
    return Searcher(db)


def treffer(s, q):
    return [(h.relpath, h.missing) for h in s.search(q).hits]


# --- Hausnummer mit Buchstabe ------------------------------------------------------------------------------

@pytest.mark.parametrize("strasse", ["Lindenweg", "Lindenstraße"])
@pytest.mark.parametrize("schreibweise", ["12a", "12 a"])
def test_hausnummer_mit_buchstabe_steht_vor_haus_ohne_und_mit_anderem_buchstaben(tmp_path, strasse, schreibweise):
    # das gesuchte Haus ist die älteste Datei: bei Gleichstand stünde es hinten
    s = index(tmp_path, {"a.eml": f"Objekt {strasse} 12a", "b.eml": f"Objekt {strasse} 12b", "c.eml": f"Objekt {strasse} 12"},
              {"a.eml": 1e9, "b.eml": 1.1e9, "c.eml": 1.2e9})
    hits = s.search(f"{strasse} {schreibweise}").hits
    assert hits[0].relpath == "a.eml"
    assert all(h.score < hits[0].score - 0.2 for h in hits[1:])
    assert [h.missing for h in hits] == [[], [], []]           # die übrigen bleiben schwächere Treffer
    assert min(h.score for h in hits) > 0.5


def test_genannte_hausnummer_mit_buchstabe_steht_vor_gleichlautendem_betrag(tmp_path):
    s = index(tmp_path, {"haus.eml": "Finkenring 121, 123a", "betrag.eml": "Finkenring Materialkosten 123,95 EUR"},
              {"haus.eml": 1e9, "betrag.eml": 2e9})
    assert s.search("Finkenring 123a").hits[0].relpath == "haus.eml"
    assert treffer(s, "Finkenring 123")[0][1] == []             # ohne Buchstaben wie bisher auch als Betrag


@pytest.mark.parametrize("suche", ["Musterstraße 12a", "Musterstr. 12a", "Muster Str. 12a", "Muster Straße 12 a"])
@pytest.mark.parametrize("beleg", ["Musterstraße 12a", "Musterstr. 12 a", "Muster Str. 12a", "Muster Straße 12a"])
def test_hausnummer_mit_buchstabe_in_allen_schreibweisen_der_strasse(tmp_path, suche, beleg):
    s = index(tmp_path, {"a.eml": f"Objekt {beleg}", "b.eml": f"Objekt {beleg.replace('12', '14')}"})
    hits = s.search(suche).hits
    assert hits[0].relpath == "a.eml" and hits[0].missing == [] and hits[0].score > 0.95


def test_hausnummer_ohne_buchstabe_findet_weiter_alle(tmp_path):
    s = index(tmp_path, {"a.eml": "Objekt Lindenweg 12a", "b.eml": "Objekt Lindenweg 12", "c.eml": "Objekt Lindenweg 10-14"})
    assert {h.relpath for h in s.search("Lindenweg 12").hits if not h.missing} == {"a.eml", "b.eml", "c.eml"}


# --- IBAN --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("beleg", [IBAN, IBAN_GRUPPEN])
@pytest.mark.parametrize("suche", [IBAN, IBAN_GRUPPEN, IBAN.lower(), "DE00 111122223333444455", f"IBAN {IBAN_GRUPPEN}"])
def test_iban_wird_in_jeder_schreibweise_gefunden(tmp_path, beleg, suche):
    s = index(tmp_path, {"treffer.eml": f"IBAN {beleg}", "andere.eml": "IBAN DE00 1111 2222 3333 4444 56",
                         "teil.eml": "Nummern 1111 2222 3333"})
    hits = s.search(suche).hits
    assert hits[0].relpath == "treffer.eml" and hits[0].missing == []
    assert [h.relpath for h in hits if not h.missing] == ["treffer.eml"]


@pytest.mark.parametrize("gruppen", ["DE23 0691 814 82608 4014 75", "DE23 06918148 2608401475", "DE 23 0691 8148 2608 4014 75"])
def test_iban_genau_wie_im_beleg_gruppiert_wird_gefunden(tmp_path, gruppen):
    s = index(tmp_path, {"treffer.eml": f"IBAN {gruppen} Bank", "andere.eml": "IBAN DE00 1111 2222 3333 4444 55"})
    hit = s.search(gruppen).hits[0]
    assert hit.relpath == "treffer.eml"
    if "DE23" in gruppen:                                       # als eine Nummer erkannt, nicht in Teilen
        assert hit.matched == ["de23069181482608401475"] and hit.missing == []


def test_iban_die_so_nirgends_steht_wird_in_ihren_teilen_gesucht(tmp_path):
    s = index(tmp_path, {"zweier.eml": "IBAN DE00 11 11 22 22 33 33 44 44 55 Bank", "ohne.eml": "Bank"})
    hits = s.search(IBAN_GRUPPEN).hits
    assert [h.relpath for h in hits] == ["zweier.eml"] and "de00" in hits[0].matched
    r = s.search("DE99 9999 9999 9999 9999 99 Bank")             # ganz unbekannt: das andere Wort findet weiter
    assert len(r.hits) == 2 and "de99" in r.unknown


def test_iban_verschluckt_keine_weiteren_suchwoerter(tmp_path):
    groups = parse_query(f"{IBAN_GRUPPEN} 2024 Kesselwartung 234,56")
    assert [g.kind for g in groups if g.kind == "id"] == ["id"]
    labels = {g.label for g in groups}
    assert {"2024", "kesselwartung", "234,56"} <= labels


@pytest.mark.parametrize("nummer", ["RE20210048700012", "RE-2021/00487", "AZ12 1234 5678 9012", "DE00 1111 2222",
                                    IBAN + "6", "X" + IBAN, IBAN_GRUPPEN + "66"])
def test_andere_nummern_gelten_nicht_als_iban(nummer):
    assert not any(" " in a and a.count(" ") >= 3 and g.kind == "id" for g in parse_query(nummer) for a in g.alts)


# --- Betrag mit Leerzeichen in der Anfrage -------------------------------------------------------------------

@pytest.mark.parametrize("suche", ["1 234,56", "1 234,56", "1 234,56", "€ 1 234,56", "1 234,56 €"])
def test_betrag_mit_leerzeichen_ist_ein_suchbegriff(tmp_path, suche):
    s = index(tmp_path, {"gross.eml": "Summe 1.234,56 EUR", "klein.eml": "Summe 234,56 EUR", "eins.eml": "Position 1"})
    assert [g.kind for g in parse_query(suche)] == ["amount"]
    hits = s.search(suche).hits
    assert hits[0].relpath == "gross.eml" and hits[0].missing == []
    assert "eins.eml" not in [h.relpath for h in hits]
    assert "klein.eml" in [h.relpath for h in hits]             # der enthaltene Teilbetrag bleibt ein schwächerer Treffer
    assert all(h.score < hits[0].score - 0.2 for h in hits[1:])


def test_teilbetrag_bleibt_auffindbar(tmp_path):
    """Im Beleg ist „19 234,56“ fast immer Spalte + Betrag: der Betrag 234,56 darf nie aus der Suche fallen."""
    s = index(tmp_path, {"tabelle.eml": "19 234,56", "ohne.eml": "Summe 300,00"})
    assert [h.relpath for h in s.search("234,56").hits] == ["tabelle.eml"]


@pytest.mark.parametrize("suche", ["Lindenweg 16 234,56", "Lindenstr. 16 234,56", "Wohnung 16 234,56", "01 234,56",
                                   "Lindenweg 12a 234,56", "Zähler 16 234,56", "Position 3 234,56", "Kessel 16 234,56"])
def test_nummer_vor_dem_betrag_ist_kein_tausender(suche):
    amounts = [g for g in parse_query(suche) if g.kind == "amount"]
    assert [g.label for g in amounts] == ["234,56"]
    assert amounts[0].alts["0amt234c56"] == 1.0
    # nur nach einem beliebigen Wort bleibt die lange Lesart ein schwächerer Treffer
    lang = {a: w for a, w in amounts[0].alts.items() if a != "0amt234c56"}
    assert lang == ({"0amt16234c56": 0.5} if suche.startswith("Kessel") else {})


def test_anderes_wort_vor_der_zahl_bevorzugt_den_teilbetrag(tmp_path):
    s = index(tmp_path, {"ziel.eml": "Kessel 16, Summe 234,56 EUR", "andere.eml": "Kessel 88, Summe 16.234,56 EUR"},
              {"ziel.eml": 1e9, "andere.eml": 2e9})
    hits = s.search("Kessel 16 234,56").hits
    assert hits[0].relpath == "ziel.eml" and hits[0].missing == []
    assert "andere.eml" in [h.relpath for h in hits]            # die andere Lesart bleibt ein schwächerer Treffer


@pytest.mark.parametrize("davor", ["Summe", "Betrag:", "EUR", "Nachzahlung", "über"])
def test_nach_einem_betragswort_gilt_die_lange_lesart(davor):
    a = [g for g in parse_query(f"{davor} 1 234,56") if g.kind == "amount"]
    assert len(a) == 1 and a[0].alts["0amt1234c56"] == 1.0 and a[0].alts["0amt234c56"] == 0.5


def test_teilbetrag_und_anderer_tag_gelten_nicht_als_enthalten(tmp_path):
    s = index(tmp_path, {"klein.eml": "Summe 234,56 EUR vom 20.03.2024"})
    assert s.search("1 234,56").hits[0].missing == ["1 234,56"]
    assert s.search("05.03.2024").hits[0].missing == ["05.03.2024"]
    assert s.search("234,56").hits[0].missing == [] and s.search("20.03.2024").hits[0].missing == []
    assert s.search("März 2024").hits[0].missing == []


def test_sehr_viele_betraege_in_der_anfrage_bleiben_schnell():
    import time
    t0 = time.process_time()
    parse_query("1 234,56 EUR " * 2500)
    assert time.process_time() - t0 < 5


def test_strasse_hausnummer_und_betrag_finden_den_beleg(tmp_path):
    s = index(tmp_path, {"ziel.eml": "Lindenweg 16 Summe 234,56 EUR", "andere.eml": "Lindenweg 16 Summe 999,00 EUR"})
    assert treffer(s, "Lindenweg 16 234,56")[0] == ("ziel.eml", [])


# --- Rangfolge vor der Kürzung -------------------------------------------------------------------------------

def test_kuerzung_erst_nach_der_endgueltigen_rangfolge(tmp_path, monkeypatch):
    namen = [f"m{i}.eml" for i in range(8)]
    s = index(tmp_path, {n: f"Kesselwartung Nummer {i}" for i, n in enumerate(namen)},
              {n: 1e9 + i * 1e6 for i, n in enumerate(namen)})
    voll = [h.relpath for h in s.search("Kesselwartung").hits]
    assert voll[0] == "m7.eml"                                  # die neueste bei Gleichstand zuerst
    monkeypatch.setattr(search_module, "TF_TOP", 3)
    r = s.search("Kesselwartung")
    assert [h.relpath for h in r.hits] == voll[:3] and r.limited
    monkeypatch.setattr(search_module, "TF_TOP", 8)
    r = s.search("Kesselwartung")
    assert [h.relpath for h in r.hits] == voll and not r.limited


def test_naehe_der_begriffe_kann_unter_die_ersten_heben(tmp_path, monkeypatch):
    """Vor der Kürzung darf niemand wegfallen, den ein Zuschlag noch unter die ersten hebt."""
    weit = "Kessel " + "Blindtext " * 80 + " Wartung"
    nah = "Kessel Wartung " + "Blindtext " * 80                # gleich lang: allein die Nähe unterscheidet die Belege
    texte = {f"m{i}.eml": f"{weit} {i}" for i in range(6)} | {"nah.eml": f"{nah} 6"}
    s = index(tmp_path, texte, {n: 2e9 - i * 1e6 for i, n in enumerate(texte)})     # nah.eml ist die älteste Datei
    voll = [h.relpath for h in s.search("Kessel Wartung").hits]
    assert voll[0] == "nah.eml"
    monkeypatch.setattr(search_module, "TF_TOP", 2)
    assert [h.relpath for h in s.search("Kessel Wartung").hits] == voll[:2]


# --- Gewichte, während eingelesen wird -----------------------------------------------------------------------

def test_suche_mit_veraltetem_wortschatz_bricht_nicht_ab(tmp_path):
    s = index(tmp_path, {f"{i}.eml": f"Kesselwartung {i}" for i in range(2)})
    assert len(s.search("Kesselwartung").hits) == 2             # Wortschatz ist jetzt geladen
    for i in range(2, 42):
        make_eml(tmp_path / "ordner" / f"{i}.eml", text=f"Kesselwartung {i}", date=None)
    with closing(dbm.connect(tmp_path / "i.db")) as con:
        run_index(con, [], engine=BytesEngine(), log=quiet)
    s._vocab_checked = float("inf")                             # Nachladen im Hintergrund ausschließen
    assert len(s.search("Kesselwartung", limit=60).hits) == 42


def test_suche_mit_vielen_wartenden_dateien_bricht_nicht_ab(tmp_path):
    s = index(tmp_path, {f"{i}.eml": f"Kesselwartung {i}" for i in range(42)})
    with closing(dbm.connect(tmp_path / "i.db")) as con:
        con.execute("UPDATE files SET status='pending' WHERE id > 2")
        con.commit()
    assert s.search("Kesselwartung", limit=60).hits
    assert s._vocab.n_pages == 42                               # wartende Dateien sind durchsuchbar und zählen mit


# --- Abfrageplan ---------------------------------------------------------------------------------------------

def test_seitendaten_werden_ueber_die_seiten_gesucht(tmp_path, monkeypatch):
    """Über den Status gesucht läuft SQLite durch alle Dateien (im echten Index über 92.000) statt durch 900 Seiten."""
    s = index(tmp_path, {f"{i}.eml": f"Kesselwartung {i}" for i in range(6)})
    gesehen = []
    connect = s._connect

    def spion():
        con = connect()
        con.set_trace_callback(gesehen.append)
        return con
    monkeypatch.setattr(s, "_connect", spion)
    assert s.search("Kesselwartung").hits
    sql = [q for q in gesehen if re.search(r"FROM pages p JOIN files f.*p\.id IN", q, re.S)]
    assert sql
    with closing(dbm.connect(tmp_path / "i.db")) as con:
        for q in sql:                                           # so viele Seiten wie in einer echten Suche
            q = re.sub(r"p\.id IN \([^)]*\)", "p.id IN (" + ",".join(map(str, range(1, 901))) + ")", q)
            plan = [r[3] for r in con.execute("EXPLAIN QUERY PLAN " + q)]
            assert plan[0].startswith("SEARCH p USING INTEGER PRIMARY KEY"), plan


# --- PDF mit einzelnen kaputten Seiten ----------------------------------------------------------------------

def kaputte_pdf(path, seiten: int, kaputt: set[int]):
    """PDF, deren genannte Seiten (ab 1) ins Leere verweisen – PDFium meldet „Failed to load page“."""
    digital_pdf(path, [[f"Protokoll Seite {i} Kesselwartung Musterfirma Beispiel"] for i in range(1, seiten + 1)])
    data = path.read_bytes()
    m = re.search(rb"/Kids\s*\[([^\]]*)\]", data)
    refs = re.findall(rb"\d+ 0 R", m.group(1))
    assert len(refs) == seiten
    neu = m.group(1)
    for nr in kaputt:
        neu = neu.replace(refs[nr - 1], b"0" * (len(refs[nr - 1]) - 4) + b" 0 R", 1)
    path.write_bytes(data[:m.start(1)] + neu + data[m.end(1):])
    return path


def test_eine_kaputte_seite_kostet_nicht_die_ganze_pdf(tmp_path):
    notes = []
    pages = extract_pdf(kaputte_pdf(tmp_path / "a.pdf", 3, {2}), None, notes=notes)
    assert [p.page_no for p in pages] == [1, 2, 3]
    assert "Seite 1" in pages[0].text and pages[1].text == "" and "Seite 3" in pages[2].text
    assert len(notes) == 1 and "Seite 2" in notes[0] and "nicht lesbar" in notes[0]


def test_ueberwiegend_kaputte_pdf_ist_ein_fehler(tmp_path, monkeypatch):
    """Sonst verbrauchen die leeren Seiten das Seitenlimit der Mail und verdrängen andere Anhänge."""
    from belegsuche import extract as extract_module
    monkeypatch.setattr(extract_module, "MAX_BROKEN_PAGES", 2)
    with pytest.raises(ExtractError, match="^PDF beschädigt"):
        extract_pdf(kaputte_pdf(tmp_path / "a.pdf", 5, {1, 2, 4}), None, notes=[])
    assert len(extract_pdf(kaputte_pdf(tmp_path / "b.pdf", 7, {1, 2, 4}), None, notes=[])) == 7


def test_hinweis_auf_kaputte_seiten_erreicht_die_datei(tmp_path):
    res = extract_full(kaputte_pdf(tmp_path / "a.pdf", 4, {2, 3}), None)
    assert len(res.notes) == 1 and "2, 3" in res.notes[0]


def test_pdf_ohne_eine_lesbare_seite_bleibt_ein_fehler(tmp_path):
    with pytest.raises(ExtractError, match="^PDF beschädigt"):
        extract_pdf(kaputte_pdf(tmp_path / "a.pdf", 2, {1, 2}), None, notes=[])


@pytest.mark.parametrize("stelle", ["get_textpage", "render"])
def test_voruebergehender_fehler_verliert_keinen_text(tmp_path, monkeypatch, stelle):
    """Rendern oder Textebene können vorübergehend scheitern: Die Datei bleibt ein Fehler, ein späterer Lauf liest sie
    ganz. Als „kaputte Seite“ gespeichert würde sie nie wieder gelesen."""
    import pypdfium2 as pdfium
    digital_pdf(tmp_path / "a.pdf", [["x"], ["Protokoll Kesselwartung Musterfirma Beispiel Hausverwaltung"]])
    echt = getattr(pdfium.PdfPage, stelle)
    anzahl = []

    def einmal(self, *a, **kw):
        anzahl.append(1)
        if len(anzahl) == 1:
            raise pdfium.PdfiumError("Failed to load page.")
        return echt(self, *a, **kw)
    monkeypatch.setattr(pdfium.PdfPage, stelle, einmal)
    with pytest.raises(pdfium.PdfiumError):
        extract_pdf(tmp_path / "a.pdf", BytesEngine("", 0.0), notes=[])
    notes = []
    pages = extract_pdf(tmp_path / "a.pdf", BytesEngine("", 0.0), notes=notes)
    assert [p.page_no for p in pages] == [1, 2] and "Kesselwartung" in pages[1].text and notes == []


def test_kaputte_seite_im_mail_anhang(tmp_path):
    root = tmp_path / "ordner"
    pdf = kaputte_pdf(tmp_path / "a.pdf", 3, {2})
    make_eml(root / "m.eml", text="Anbei", date=None, attachments=[("a.pdf", pdf.read_bytes(), "application/pdf")])
    with closing(dbm.connect(tmp_path / "i.db")) as con:
        run_index(con, [str(root)], engine=BytesEngine(), log=quiet)
        from belegsuche.report import build_report
        problems = build_report(con)["problems"]
        status, n, note = con.execute("SELECT f.status, p.n_pages, p.note FROM files f JOIN parts p ON p.file_id = f.id"
                                      " WHERE p.kind = 'pdf'").fetchone()
    assert status == "done" and n == 3 and "Seite 2" in note
    assert [p["grund"] for p in problems if p["pfad"].endswith("m.eml")] == ["Anhang 1: Seite 2 nicht lesbar (PDF beschädigt)"]
    h = Searcher(tmp_path / "i.db").search("Protokoll Kesselwartung").hits[0]
    assert h.part_name == "a.pdf" and h.part_page in (1, 3)


def test_kaputte_pdf_datei_ist_durchsuchbar_und_im_bericht(tmp_path):
    from belegsuche.report import build_report
    root = tmp_path / "ordner"
    root.mkdir()
    kaputte_pdf(root / "a.pdf", 3, {3})
    with closing(dbm.connect(tmp_path / "i.db")) as con:
        _, ps = run_index(con, [str(root)], engine=BytesEngine(), log=quiet)
        rep = build_report(con)
    assert ps.errors == 0
    assert any("Seite 3" in p["grund"] for p in rep["problems"])
    assert [h.relpath for h in Searcher(tmp_path / "i.db").search("Kesselwartung").hits] == ["a.pdf"]
