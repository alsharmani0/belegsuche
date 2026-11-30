# Stand der Belegsuche

Bedienung und Messbefehle stehen in der [README](../README.md). Die früheren Messwerte sind unten
getrennt aufgeführt: Die beiden alten Fragenlisten sind kein Blindtest für den aktuellen Code.

## Einlesen absichern: Löschsicherung, Fehlerdateien, neu kopierte Dateien (30.11.2026)

Das Indexformat bleibt 13. Beim ersten `belegsuche index` kommen vier Spalten in `files` dazu (`change_mark`,
`file_key`, `held_id`, `failed_sha`); ältere Programmversionen lesen und schreiben den Index weiter.

- **Löschsicherung:** Ob eine Datei fehlt, entscheidet nur noch der Abgleich. Was er zurückhält oder nicht prüfen kann
  (nicht lesbarer Unterordner, auch unter anderer Schreibweise, beim Abgleich getrennter Ordner), bleibt unverändert:
  Es wird nicht verarbeitet, zählt nicht zum `--limit` und wird auch nach Abstürzen nicht zum Fehler. Das Zurückhalten
  gilt über Läufe hinweg, auch nach einem abgebrochenen Abgleich: Maßstab bleibt der Bestand von damals, ohne später
  Dazugekommenes. Es endet, wenn davon wieder die Mehrheit da ist (Umbenanntes zählt mit) oder mit
  `--fehlende-bestaetigen`.
- **Umbenennungen trotz Löschsicherung:** Es muss nachweislich dieselbe Datei sein (Laufwerk, Inode und Inhalt); eine
  Dublette genügt nicht. Das gilt auch, wenn die neuen Namen in Schritten (`--limit`) oder nach einem Abbruch eingelesen
  werden. Vor dem Entfernen muss das Ziel noch so daliegen, wie es eingelesen wurde. Nach Kopieren und Löschen (andere
  Inode) und bei einer Massenumbenennung noch vor dem ersten Lauf dieser Version bleibt der alte Eintrag bis zur
  Bestätigung stehen. Bei regulär fehlenden Dateien genügt wie bisher der gleiche Inhalt.
- **Lesefehler beweisen nur dann etwas, wenn die Datei da, lesbar und unverändert ist.** Sonst bleibt sie offen und mit
  ihrem bisherigen Text auffindbar. Scheitert das Neulesen einer unveränderten Datei, gilt ihr Text weiter.
- **Fehlerdateien:** Wird eine Datei zum Fehler, verschwinden ihre alten Zeilen aus dem Suchindex (bisher belegten sie
  Plätze der Vorauswahl und verdrängten lesbare Belege), die Seiten bleiben. Jeder Lauf gleicht Suchzeilen und Dateistand
  am Ende ab, auch Reste früherer Versionen: offene Dateien mit gespeicherten Seiten sind immer durchsuchbar.
- **Neu kopierte Dateien:** Bei gleicher Größe und Änderungszeit, aber neuer Änderungskennung (ctime und Anlagezeit) wird
  der Inhalt verglichen und nur bei anderem Inhalt neu gelesen oder erneut versucht. Gerade erst geschriebene Dateien (30
  Sekunden) kommen beim nächsten Lauf dran, nur in der Cloud liegende gar nicht. Beim ersten Lauf nach dem Update und nach
  einem Umzug wird einmal alles verglichen. Auf dem echten Bestand: 92.483 Dateien in 57 Sekunden, keine Abweichung;
  danach 3 Sekunden je Lauf.
- **Texterkennung:** Sie startet erst, wenn eine Datei sie braucht, und liest in jedem Arbeitsprozess zuerst ein Testbild.
  Scheitert später eine Erkennung oder liefert sie nichts, wird neu geprobt: liegt es an der Vorlage oder an ihr? Fällt
  sie aus (drei Proben ohne eine gelungene Erkennung dazwischen), bleiben die Dateien, die sie brauchen, ohne Fehler
  offen; alles andere wird eingelesen. `belegsuche index` nennt den Grund und endet mit Rückgabewert 1.
- **Abstürze:** Eine ausgetauschte Datei erbt die Absturzversuche ihrer Vorgängerin nicht. Was sich zuletzt nicht lesen
  ließ, kommt zuletzt an die Reihe, damit es nicht jeden Lauf mit `--limit` belegt.
- **Hängerprotokoll:** `zeitlimit.log` wird nie durch eine Verknüpfung geschrieben und ist nur für den Besitzer lesbar.
- **Ausgabe:** Ein geschlossenes Terminal macht gespeicherte Dateien nicht mehr zu Fehlern.

Nachweise: `tests/test_absichern_paket2.py`. Dazu ein Zufallstest mit 60 Startwerten (4.599 Schritte aus Löschen,
Umbenennen, Kopieren, Sperren, Abziehen, Abbrechen, SIGKILL; 132.719 geprüfte Dateiübergänge): kein verlorener Treffer.
Dieselben Schritte ergaben auf dem Stand davor 124 verlorene Treffer, 22 gelöschte Einträge und 244 als durchsuchbar
geführte Dateistände ohne Suchzeilen.

## Suche: Hausnummer, IBAN, Betrag, Rangfolge, Tempo (30.11.2026)

Ohne Änderung am Indexformat; gilt sofort für einen vorhandenen Index.

- **Hausnummer mit Buchstabe:** „Weg 12a“ wertet Belege mit „Weg 12“ oder „Weg 12b“ nur noch mit 0,6. Vorher
  zählten sie voll. Auf dem echten Index nannte Platz 1 in 16 von 40 solchen Suchen die Adresse nicht, jetzt in 1.
  Grenze: In einer Aufzählung („Weg 10, 12a“) kennt der Index den Buchstaben nicht, dort zählt auch 12a nur mit 0,6.
- **IBAN:** In Vierergruppen und zusammengeschrieben gilt als dieselbe Nummer (DE, AT, CH, LI, BE, DK, PL, CZ, ES, PT).
  Vorher fand die jeweils andere Schreibweise 2 bzw. 11 von 40 Belegen, jetzt jeweils 40. Steht die IBAN als Ganzes in
  keinem Beleg, wird sie wie bisher in ihren getippten Teilen gesucht.
- **Betrag mit Leerzeichen:** „1 234,56“ am Anfang der Suche oder nach „EUR“, „Summe“ und Ähnlichem ist ein Betrag; der
  enthaltene Teil 234,56 bleibt ein schwächerer Treffer. Nach einem anderen Wort („Zähler 16 234,56“) ist es umgekehrt,
  nach Straße, „Wohnung“ oder „Nr.“ gilt die Zahl davor als eigene Angabe. Im Index bleiben beide
  Lesarten stehen: In digitalen PDFs ist das Leerzeichen dort fast immer ein Spaltenabstand (7.528 von 7.536
  gemessenen Stellen), „der längste Betrag gewinnt“ würde echte Beträge aus der Suche nehmen.
- **Nicht enthalten:** Ein Teilbetrag oder ein anderer Tag desselben Monats ist ein schwacher Treffer und steht jetzt
  unter „nicht enthalten“ statt als gefunden.
- **Rangfolge:** Auf 300 Gruppen gekürzt wird erst nach der endgültigen Sortierung. Vorher entschied bei gleich gut
  passenden Belegen die Datei-ID. Von 35 Testsuchen ändert sich bei 3 der erste Platz.
- **Laufendes Einlesen:** Ein Wortschatz, der älter ist als der Index, führt nicht mehr zum Abbruch der Suche. Wartende
  Dateien zählen als durchsuchbare Seiten mit.
- **Tempo:** SQLite sucht die Seitendaten über die Seiten statt über den Statusindex durch alle Dateien.
- **PDF mit einzelnen kaputten Seiten:** Lassen sich Seiten nicht laden, werden die übrigen eingelesen; der Bericht nennt
  die kaputten, auch in Mail-Anhängen. Ist keine Seite lesbar, oder sind es mehr als 50 kaputte und mehr als die Hälfte,
  bleibt die Datei ein Fehler. Fehler beim Rendern oder Lesen der Textebene können vorübergehend sein: Sie bleiben Fehler
  der Datei und werden wiederholt. Bereits als Fehler gemeldete Dateien liest
  `belegsuche index --fehler-wiederholen`.

Nachweise: `tests/test_suche_paket1.py`. Gegenprobe mit zufälligen Belegen: 960 Suchen gleich oder besser als vorher,
292 Vergleiche der gekürzten mit der vollständigen Rangfolge ohne Abweichung.

## Vermerke im Mailkopf (21.11.2026)

- **Gesendet statt Entwurf:** Das DOMUS-CRM legt auch seine gesendeten Mails mit `X-Unsent: 1` ab und vermerkt
  den Versand in `X-tblEMail-Typ: Sent`. Solche Mails zeigten „Entwurf (nicht gesendet)“. Jetzt steht dort
  „Aus dem CRM gesendet“; „Entwurf (nicht gesendet)“ bleibt, wenn der CRM-Typ fehlt oder anders lautet.
- **Speicherdatum:** Bei einer Mail ohne Date-Kopf heißt der Zusatz zur Speicherzeit der Datei jetzt
  „(Speicherdatum der Datei, nicht das Sendedatum)“, in der Trefferzeile „(Speicherdatum, nicht Sendedatum)“.
  Der alte Zusatz „(Änderungsdatum der Datei – Mail ohne Datum)“ und „(Dateidatum)“ ließen sich als Datum der
  Mail lesen. Die Trefferzeile gilt sofort, auch für einen vorhandenen Index.
- **Nicht durchsuchbar:** Beide Vermerke und das Ersatzdatum stehen im angezeigten Text, zählen aber nicht als
  Mailtext. Sonst träfe „gesendet“ jede Mail aus dem CRM.
- **Vorhandener Index:** Die Kopfzeilen stehen im gespeicherten Seitentext. Das Indexformat bleibt 13, und ein
  normaler Lauf liest unveränderte Mails nicht neu. `belegsuche index --mailkopf-erneuern` liest genau die Mails
  neu, deren Kopf noch einen alten Vermerk zeigt; die Seiten der Anhänge werden übernommen, ohne neue
  Texterkennung. Ein abgebrochener Lauf wird beim nächsten Einlesen fortgesetzt. Ein echter Entwurf behält
  seinen Vermerk und wird bei jedem Aufruf des Schalters erneut geprüft.

## Projektprüfung und Indexformat 13

- Entfernte Ordner- und Datei-IDs werden im selben Index künftig freigehalten. Ein alter Browserlink auf
  einen entfernten Beleg liefert HTTP 404. Ein wiederholter CLI-Befehl mit der alten Ordner-ID kann keinen
  neu hinzugekommenen Ordner entfernen. IDs, die vor der Umstellung bereits neu vergeben waren, lassen sich
  rückwirkend nicht zuordnen.
- Suchtreffer, Qualitätsauswertung, Ordnerübersicht und Bericht lesen jeweils aus einem konsistenten
  Datenbankstand. Zuvor konnte die Suche beim Erstellen des Ausschnitts abbrechen, wenn ein anderer Prozess
  die Seite zwischenzeitlich ersetzt oder entfernt hatte. Beim Einlesen und bei Ordneränderungen prüft
  die CLI den Ablageort der Indexsperre, bevor sie eine Datei im Archiv anlegen kann.
- Die Qualitätsauswertung erhält Anführungszeichen aus Excel-CSV-Dateien und unterscheidet eigenständige
  Dateien auch bei gleichlautenden normalisierten Pfaden. Für einen synthetischen Index mit 100.000 Dateien
  und einer Zielfrage sank der von Python gemessene Spitzenbedarf der Pfadzuordnung von 86 MiB auf unter
  0,1 MiB. Für die Auswahl eines Ausschnitts mit 20.000 Worttreffern sank die Laufzeit von 3,65 auf 0,11 s.
- Auf 120.000 synthetischen, kurzen Einzelseiten dauerte die erste Suche nach einer Rechnungsnummer
  einschließlich Wortschatzaufbau 0,19 s. Mit geladenem Wortschatz lagen die Mediane von vier
  Beispielanfragen bei 1 bis 62 ms (jeweils drei Wiederholungen). Die Suchdiagnose zählt die untersuchten
  Kandidatenseiten jetzt auch dann korrekt, wenn keine Mail auf den Treffer verweist.
- Format 13 liest ältere TNEF-Mails gezielt nach. UTF-16-HTML, RTF-Bilddaten und HTML-Anhänge mit frei
  vergebenem Anzeigenamen lieferten vorher abgeschnittenen Text oder HTML-Markup.
  Gekürzte Seiten dienen nicht mehr als Vorlage für eine vollständige Anlage. Bereits gekürzte Übernahmen
  lassen sich reparieren, wenn der Index den zugehörigen Kürzungshinweis der eigenständigen Datei noch enthält.

**Verifikation auf macOS.** Die vollständigen Läufe bestanden unter Python 3.12 mit 994 und unter
Python 3.11 mit 995 Tests. Nach den letzten Korrekturen bestanden auf beiden Versionen jeweils alle 135
betroffenen Such-, CLI-, Mail- und Indextests. Das installierte Wheel fand bei allen 26 Entwicklungs- und
16 Holdout-Fragen das erwartete Dokument auf Platz 1 und die richtige Seite. SHA-256 und Änderungszeit
aller 64 fiktiven Originale blieben erhalten. Beim zweiten Indexlauf wurden null Dateien neu verarbeitet.
Die Browserprüfung umfasste Desktop- und Handybreite, PDF- und Anhangsseiten, Offline-Treffer und die
Rückkehr zur Ordnerübersicht. Der produktive Index wurde für diese Prüfung nicht geöffnet.

## Korrekturen aus der Mail-/Word-Prüfung

- **Temp-Kopien:** Das Aufräumen verlangt ein passendes Besitzmanifest und prüft Datei-, Ordneridentität und
  Inhalt. Aktive Sitzungen, unbekannte Altordner und Überschneidungen mit Archivwurzeln werden ausgelassen.
  Ohne lesbare Archivgrenzen erfolgt beim Start keine Bereinigung. Schlägt eine erforderliche
  Quarantänemarkierung fehl, wird die Kopie nicht an eine App übergeben. Standalone-Word und verlinkte Word-Dokumente
  übernehmen eine vorhandene Markierung vom geöffneten Original.
- **Indexformat 12:** Der nächste Indexlauf prüft auf fehlerhaft klassifizierte Alt-Anhänge und wertet alte
  TNEF-Container neu aus. Wiederholbare Teilfehler werden separat gespeichert; ein solcher unvollständiger
  Mailstand ist keine Vorlage für eine Kopie. Nachträglich eingelesene Ziele von DOMUS-Platzhaltern werden
  ohne neue Mail-OCR zugeordnet.
- **Suchtest:** Dubletten werden über ihre tatsächliche Datei-, Teil- und Seitenidentität geprüft. Eine
  beschriftete Mailkopie kann damit ebenso zählen wie ein zusammengefasster identischer PDF-Anhang.
  Dateirang und korrekt gefundene Anhangsseite werden getrennt ausgewiesen.
- **Texterkennung und Formate:** Word-2003-XML verwendet die Kodierung der Originalbytes. Textbasierte
  Word-Anlagen werden indexiert und als Klartext bereitgestellt. Weiche MIME-Umbrüche werden korrekt
  entfaltet. TNEF berücksichtigt die eigene Internet-Codepage von binärem HTML und unterscheidet den
  sichtbaren Anzeigenamen vom Dateinamen für die Typbestimmung.

**Verifiziert mit fiktiven Belegen:** 964 Tests bestanden. Bei einer getrennten CLI-Probe lieferten ein
mit dem damaligen Code erzeugter Format-10-Index, dessen Format-11-Zwischenstand und ein neuer Format-12-Index
dieselben PDF-Teile; beim nächsten Lauf wurden null Dateien neu eingelesen. Ein frisch gebautes Wheel fand
drei vorgegebene Mail-/Teil-/Seitenziele korrekt. Bei SIGINT und SIGHUP während der parallelen Mailverarbeitung
blieben die fiktiven Originale unverändert; der Wiederanlauf las jeweils alle 40 Anhänge vollständig.
Es wurden nur temporäre Indexe verwendet. Native Mail-/Word-Starts wurden in den Öffnungstests abgefangen.

## Nachbesserung nach der Prüfung der winmail.dat-Unterstützung (16.11.2026)

Zwei Prüfungen (Code/Sicherheit und Probelauf mit echten Daten) ergaben keinen schweren Befund; behoben sind:

- **Umstellung übersah als PDF gelesene `winmail.dat`:** Format 10 suchte „%PDF-“ hinter einem Vorspann vor der
  TNEF-Kennung; eine kleine `winmail.dat` mit einem PDF vorn wurde als PDF gespeichert (nur dieses PDF, die übrigen
  Anhänge nie). Die Umstellung 10 → 11 merkt solche Teile jetzt vor; der nächste Lauf liest die Mail neu. Im echten
  Index gab es keinen solchen Teil.
- **Umstellung machte Mails „geändert“:** Schon `suche`, `start` und `bericht` stellen den Index um und setzten
  dabei alle Mails mit `winmail.dat` auf „wird neu eingelesen“. Jetzt merkt erst `belegsuche index` sie vor, nur in
  den Ordnern, die er einliest; bis dahin gelten sie als fertig, der Bericht nennt sie „noch nicht geöffnet“.
- **Präparierte Eigenschaftslisten:** Ein 100-MB-Strom aus Eigenschaftslisten kostete 8–12 s, auch im Hauptprozess
  ohne Zeitlimit und bei jedem Öffnen. Jetzt gilt ein Budget für alle `winmail.dat` einer Mail, nicht benötigte
  Werte fester Größe werden in einem Schritt übersprungen: 0,3–0,4 s.
- **Namen ohne Längengrenze:** Ein Name mit Millionen Zeichen landete in Teil, Zeile „Anhänge:“ und Suchindex.
  Jetzt höchstens 255 Zeichen (die Endung bleibt), auch bei Namen von Mail-Anhängen; die MIME-Art ebenso.
- **Anzeige und Bericht:** „auch unter“ nennt „(Anhang 2 aus winmail.dat)“; der Bericht schreibt „darin 1 Anhang“
  und unterscheidet die `winmail.dat` ohne lesbaren Anhang („davon 94 nur Logos, 20 ohne Anhänge“).
- **Mailtext aus RTF:** In Windows-1252 nicht belegte Bytes (meist Zeichen einer Symbolschrift) fallen weg statt
  „�“ zu werden; ein Fehler beim Lesen dieses Mailtexts wird ein Hinweis und kostet nicht die Mail.

Nicht geändert: Scheitert das Neulesen einer bisher fertigen Mail ganz (Status „Fehler“), ist ihr alter Stand bis zu
einem erfolgreichen Lauf nicht durchsuchbar – wie bei jeder geänderten Datei. Zeitlimit und wiederholte Abstürze
fängt schon das Lesen nur mit dem Mailtext ab, das die bekannten Seiten übernimmt; im Probelauf gab es keinen Fehler.

**Verifiziert:** 841 Tests grün, davon 12 neue (nur erfundene Daten; die alte Reihenfolge der Erkennung ist im Test
nachgebildet). Abschlussprobe mit echten Daten: die 20 Vorgangsordner mit den übrigen 32 Mails mit `winmail.dat`
(außerhalb der beiden schon geprüften Bereiche; 147 Dateien, eigener Index, `--parallel 3`, Domus nur gelesen).
Alter Stand als Format 10 eingelesen (0,2 min, 104 Seiten per Texterkennung, 0 Fehler). Danach stellte `bericht`
mit dem neuen Stand um: alle 147 Dateien weiter fertig, alle 32 Mails per Suche gefunden, keine als „geändert“, der
Bericht nannte „32 noch nicht geöffnet“. `index` las genau diese 32 Mails neu (unter 1 s, 0 Fehler), alle übrigen
Dateien unverändert; 22 Anhänge darin (21 PDF, 1 Word) mit 97 Seiten, 12 `winmail.dat` nur mit Logos. 63
OCR-Seiten übernommen, 1 Seite neu erkannt, Seitenbereiche lückenlos, die übrigen Teile aller 32 Mails unverändert.
Alle 22 Anhänge ließen sich über `find_part` mit passender sha256 öffnen; die 18, die es auch als eigene Datei
gibt, stehen dort unter „auch unter“ mit „(Anhang k aus winmail.dat)“. Ein zweiter Lauf las nichts; die alte
Version lehnt den Index ab. Größe, Änderungszeit, ctime und sha256 der 147 Dateien und der 40 Ordner waren vorher
und nachher gleich.

## winmail.dat aus Outlook (TNEF) (16.11.2026)

Eine Vermessung des echten Bestands (alle Mails nur gelesen) ergab: knapp 1 % der Mails tragen eine `winmail.dat`,
in den jüngsten Vorgangsordnern ein Drittel; darin stecken vor allem PDFs, von denen es viele sonst nirgends gibt.

- **Lesen:** eigenes Modul `belegsuche/tnef.py`, nur Standardbibliothek (MS-OXTNEF): Attribute mit Prüfsumme,
  MAPI-Eigenschaften (benannte Eigenschaften, Mehrfachwerte, PT_OBJECT), Anhänge mit Daten, Name (lange Form vor
  dem Titel, der Umlaute oft nur als „?“ hat), MIME-Tag, Content-ID, Kennzeichen, Methode; eingebettete
  Nachrichten und OLE-Objekte. Mailtext aus PR_BODY, PR_HTML oder PR_RTF_COMPRESSED (LZFu mit CRC, MELA; aus HTML
  oder Text gekapseltes RTF wird entkapselt, sonst schlichter RTF-zu-Text-Weg ohne Hilfsprogramm). Codepages,
  die Python nicht als `cpNNNNN` kennt (28591, 28605, 20127), werden abgebildet.
- **Teile:** Die `winmail.dat` bleibt ein Teil ohne Seiten (`kind 'tnef'`, Hinweis „ausgewertet: 3 Anhänge“ oder
  der Grund). Jeder Anhang darin ist ein eigener Teil und läuft durch dieselbe Verarbeitung wie ein Mail-Anhang
  (Art an den ersten Bytes, Logos und zu kleine Bilder übersprungen – Bild im Mailtext heißt hier: Content-ID,
  Kennzeichen 4 oder versteckt –, Grenzen, gleicher Inhalt in derselben Mail nur einmal, Übernahme bekannter Seiten
  über die sha256, Warten gleichzeitiger Mails auf denselben Inhalt). Eingebettete Outlook-Nachrichten sind wie
  angehängte Mails ein Teil `mail` mit eigener Seite; eine `winmail.dat` in der `winmail.dat` wird mit geöffnet
  (Tiefe 2).
- **Adresse:** `mime_path` „2!3“ = Anhang 3 der `winmail.dat` in Teil 2 (Reihenfolge im Strom, übersprungene Logos
  mitgezählt), auch verschachtelt („2!3!1“, „3/2!1“). `find_part` löst das auf; Öffnen und Ausliefern über den
  Server sind unverändert (sha-Prüfung mit 409, Typ-Allowlist, Quarantäne, Namensbereinigung).
- **Mailtext:** Hat die Mail keinen brauchbaren Text (weniger als drei Buchstaben oder Ziffern), gilt der Text der
  `winmail.dat`; sonst wird nichts doppelt gespeichert. Im Bestand hat jede dieser Mails eigenen Text.
- **Robustheit:** Der Leser wirft nie; Längen werden gegen den Rest geprüft, Attribute (100.000), Eigenschaften je
  Liste (20.000), Anhänge (1.000) und entpacktes RTF (4 MB) sind begrenzt, ebenso die Arbeit für
  Eigenschaftslisten (200.000 Eigenschaften und Werte für alle `winmail.dat` einer Mail zusammen; nicht benötigte
  Werte fester Größe werden in einem Schritt übersprungen) und Namen (2.048 Zeichen im Leser, 255 im Teil – auch
  bei Namen von Mail-Anhängen, die Endung bleibt). Kaputte oder abgeschnittene Ströme liefern das Lesbare, der Rest
  steht als Hinweis am Teil; eine falsche Prüfsumme ist nur ein Hinweis.
- **Erkennung:** `sniff` prüft die TNEF-Kennung jetzt vor der Suche nach „%PDF-“ hinter einem Vorspann – eine
  kleine `winmail.dat` mit einem PDF vorn galt sonst als PDF.
- **Anzeige:** Suche, `belegsuche suche` und Oberfläche zeigen „Anhang 3 · Rechnung.pdf (aus winmail.dat)“, „auch
  unter“ nennt „(Anhang 3 aus winmail.dat)“; die Logzeile zählt „2 Anhänge (1 aus winmail.dat)“; der Bericht zählt
  die `winmail.dat` getrennt (geöffnet, davon nur Logos bzw. ohne Anhänge, Anhänge darin, nicht ausgewertet mit
  Grund, noch nicht geöffnet).

**Verifiziert:** 829 Tests grün, davon 64 neue in `tests/test_tnef.py` und `tests/test_winmail.py` (nur erfundene
Daten: Bauhelfer für TNEF, LZFu und MELA in `tests/conftest.py`, Testvektoren aus MS-OXRTFCP, kaputte und
abgeschnittene Ströme, riesige Längenfelder, Kompressionsbombe, Umstellung 10 → 11, Öffnen mit sha-Prüfung).
Probelauf mit echten Daten (derselbe Nummernbereich wie bei der Nachbesserung: 2.540 Dateien, davon 1.366 Mails,
eigener Index, `--parallel 3`, Domus nur gelesen): erst mit dem alten Stand als Format 10 eingelesen (4,9 min,
171 Mails mit `winmail.dat`, alle „nicht ausgewertet“), dann mit dem neuen Stand umgestellt und eingelesen: genau
diese 171 Mails neu gelesen (0,1 min), die Seiten aller übrigen Dateien unverändert, 0 Fehler. In den
`winmail.dat` stecken 145 Anhänge (98 PDF, 46 Bilder, 1 Word) mit 306 Seiten; 49 enthalten nur Logos, 12 gar
keine Anhänge. 218 Seiten mit Texterkennung wurden übernommen, 72 neu erkannt – keine davon mit schon bekanntem
Inhalt; die Seitenbereiche sind lückenlos. Suche nach den zwei seltensten Wörtern jedes PDFs aus einer
`winmail.dat`: 93 von 98 unter den ersten 10 Treffern (59 auf Platz 1, 41 davon unter einer gleichen
eigenständigen Datei als „auch unter“), die übrigen auf Platz 11–12. Ein zweiter Lauf liest nichts mehr; die
alte Version lehnt den umgestellten Index ab. Größe, Änderungszeit und sha256 aller 2.545 Dateien des Bereichs
waren vorher und nachher gleich.

## Nachbesserung nach der Prüfung von E-Mail und Word (16.11.2026)

Zwei Prüfungen (Code/Sicherheit und Probelauf mit echten Daten) haben Befunde geliefert; behoben sind:

- **Hänger nach Absturz (kritisch, schon vor E-Mail/Word):** Stürzte ein Arbeitsprozess ab, während der
  Hauptprozess die nächste Datei einreihte, hing der Lauf für immer (der Pool beendete die übrigen Prozesse mit
  SIGTERM, das sie ignorieren) oder brach mit `BrokenProcessPool` ab. Der Pool beendet seine Prozesse jetzt mit
  SIGKILL; ein kaputter Pool beim Einreihen gilt als Absturz der laufenden Dateien.
- **Doppelte Texterkennung:** Mails, deren Anhang gerade in einer anderen Mail oder als Datei erkannt wird, warten
  darauf und übernehmen dann den Text (Probelauf: etwa 30 % der frisch erkannten Anhangseiten waren doppelt).
- **Suche nach Dateinamen:** Die Zeilen „Anhänge: …“ und „Anhang in DOMUS abgelegt: …“ werden angezeigt, zählen
  aber nicht als Mailtext; die Namen stehen abgewertet in der Pfadspalte (ausgewertete Anhänge auf ihren eigenen
  Seiten). Liegt die Fundstelle im Mailtext und verweist die Mail auf eine Datei, die fast genauso gut passt
  (Platzhalter oder gleicher Anhang), steht die Datei vorn und die Mail unter „auch unter: … (Mail mit Verweis)“.
- **Öffnen:** Anhang-Kopien tragen `com.apple.quarantine` (Word: geschützte Ansicht). Word-Originale öffnen als
  schreibgeschützte Kopie im System-Temp (keine `~$`-Sperrdatei im Domus-Ordner, kein Speichern ins Original).
  DOMUS-Platzhalter werden im Treffer genannt und öffnen die verlinkte Datei. `belegsuche start` räumt die Kopien
  auch beim Schließen des Terminals (SIGHUP/SIGTERM) weg; Temp-Dateien der Arbeitsprozesse liegen im Ordner des
  Laufs und verschwinden mit ihm. Liegt TMPDIR in einem eingelesenen Ordner, wird nicht eingelesen.
- **Mails:** Mails ohne Date-Kopf haben kein Ersatzdatum mehr im Suchtext und in `mails.sent_at`; der Treffer
  zeigt „(Dateidatum)“. Rohe Latin-1-Kopfzeilen und falsch als UTF-8 deklarierte Texte werden richtig gelesen.
  Fehlende MIME-Grenze: kein base64 im Suchtext. Tief verschachtelte Mails: nur der Kopf statt Fehler. Angehängte
  Mails mit base64-Kodierung werden gelesen. Der Hinweis „verschlüsselt“ einer angehängten Mail steht an deren
  Teil. Übernommene Seiten, die am Seitenlimit gekürzt werden, tragen einen Hinweis und werden nicht weiter
  übernommen. Eine gleiche Mail an anderem Ort verweist nur auf Dateien neben sich.
- **Typerkennung:** BMP und PDF-mit-Vorspann werden strenger erkannt („BMW …“ als Text ist kein Bild).
- **Hauptprozess:** Der Vorabblick auf die Anhänge zerlegt Mails ohne die Kopfzeilen-Objekte von `policy.default`
  (gleiche sha256 auf 1.500 echten Mails geprüft, präparierte Kopfzeilen 0,1 s statt 5 s); reine Textmails werden
  gar nicht zerlegt.
- **Word:** Strict-OOXML, als `.doc` gespeichertes HTML/Word-2003-XML/Text werden gelesen; Feldbefehle aus
  `textutil` (`SYMBOL 215 \f "Symbol"`, `TIME \@ "…"`, `MERGEFIELD …`) werden entfernt.
- **Anzeige und Bericht:** „Scan“ bei Mail-Treffern nur, wenn die Fundseite erkannt wurde; die Logzeile zählt
  übernommene OCR-Seiten getrennt; doppelte Anhänge derselben Mail zählen im Bericht als „doppelt“.

**Verifiziert:** 765 Tests grün, davon 48 neue in `tests/test_mail_review.py` (erfundene Daten; 43 davon
schlagen auf dem Stand vor der Nachbesserung fehl). Probelauf mit echten Daten (ein Nummernbereich mit 2.540
Dateien, davon 1.366 Mails, eigener Index, Domus nur gelesen): 132 s, 0 Fehler, 0 Abstürze, kein Original
verändert; 2.689 statt 2.791 Seiten per Texterkennung, kein Anhanginhalt mehr doppelt erkannt; Suche nach dem
Dateinamen eines Anhangs, der auch als Datei vorliegt: Datei auf Platz 1 in 28 von 34 Fällen (vorher 2 von 30),
bei Platzhaltern in 54 von 60 (vorher 6 von 40); keine Word-Seite mehr mit Feldbefehlen.

Offen (bewusst): Anhänge in `winmail.dat` (TNEF) blieben nach der Vorgabe unausgewertet (inzwischen umgesetzt,
siehe oben). Lange URLs und wiederkehrende Signaturbilder bleiben im
Index. Anhänge hinter einer falschen MIME-Grenze werden nicht gelesen (nur der Text bleibt, ohne base64).

## E-Mail und Word (16.11.2026)

- **Lesen:** `.eml` mit Kopf, Mailtext (HTML über `html.parser`, kein Netzzugriff) und Anhängen; Word über
  `zipfile` (docx/dotx/dotm) bzw. `textutil -stdin -stdout` (doc/dot/rtf/odt) mit eigenem Zeitlimit von 60 s.
  Anhänge werden an den ersten Bytes erkannt (PDF, PNG, JPEG, GIF, TIFF, HEIC, ZIP/docx, OLE/doc, RTF).
  PDF-Anhänge und Bilder werden im Speicher gelesen (Vision über `NSData`, auch HEIC), ohne Datei neben dem Original.
- **Seitenmodell:** `pages` bleibt fortlaufend (Seite 1 = Mailkopf + Mailtext, danach die Anhänge). Neue Tabellen
  `parts` (Teil, Seitenbereich, Art, Name, sha256, Lage im MIME-Baum, Hinweis) und `mails` (Kopf).
- **Sparen:** Der Hauptprozess bestimmt vor dem Einlesen die sha256 der Anhänge und gibt schon bekannte Seiten an
  den Arbeitsprozess. Mails werden nach den übrigen Dateien eines Laufs gelesen, damit Anhänge, die auch als
  Datei im Vorgangsordner liegen, übernommen werden. Umgekehrt übernimmt eine Datei die Seiten eines gleichen
  Anhangs.
- **Rückfall:** Hängt eine Datei, wird sie zuerst einmal allein wiederholt (Zeitlimit 2 min). Hängt eine Mail
  wieder oder ist es der letzte Versuch nach Abstürzen, wird sie nur mit Mailtext gelesen (Hinweis am Eintrag),
  statt als Fehler zu enden. `index` meldet solche Mails, `--fehler-wiederholen` liest sie ganz nach. Ein Stand
  „nur Mailtext“ wird nie übernommen (weder beim Wiederholen noch für eine gleiche Kopie). Stapelspuren der
  Hänger: `zeitlimit.log` neben der Index-Datei. Anlass: Im ersten Lauf über alle Domus-Mails hingen 2 von
  42.951 Mails je 10 min, die allein in 1–2 s durchgingen.
- **Suche:** Treffer in Mails nennen Teil, Seite im Teil, Betreff, Absender und Datum. Seiten verschiedener Anhänge
  stärken sich nicht gegenseitig. Derselbe Inhalt als eigene Datei und als Mail-Anhang ist ein Treffer
  („auch unter: …eml (Anhang 1)“).
- **Öffnen:** „Mail öffnen“ startet `open -b com.apple.mail <eml>` (sonst das Standardprogramm), „Im Finder
  zeigen“ zeigt die `.eml`. „Anhang öffnen“ liest die Mail nur lesend neu, findet den Teil über `parts.mime_path`,
  prüft die sha256 (Abweichung: 409 „Mail geändert – neu einlesen“) und schreibt ihn in ein eigenes
  `mkdtemp(prefix="belegsuche-anhang-")` unter `$TMPDIR` (0700, Datei 0400, `O_EXCL|O_NOFOLLOW`). Liegt der
  Temp-Ordner in einem eingelesenen Ordner, wird nichts geschrieben. Dateiname: nur Basisname, ohne Steuer- und
  Richtungszeichen, ohne führende Punkte, gekürzt, Endung aus den ersten Bytes (HTML-Anhänge werden `.txt`).
  Geöffnet werden nur PDF, Bilder, doc/docx/rtf/odt und Text. `/datei/<id>/teil/<n>` liefert PDF und Bilder aus
  dem Speicher (für `#page=`); Mails, Word und alle übrigen Typen gehen nur als Download mit CSP `sandbox` hinaus.

**Verifiziert:** 717 Tests grün (lokal, Python 3.12.14, macOS, mit Apples Texterkennung), davon 130 neue mit
erfundenen Mails und Word-Dateien (69 zum Öffnen). Lesetest auf einem echten Bestand, nur lesend und ohne
Texterkennung: eine Stichprobe von 10.000 Mails und 400 Word-Dateien ohne Fehler, Mail im Median 4 ms, docx
2 ms, doc 49 ms.
Inhalt und Änderungszeit der gelesenen Dateien blieben unverändert. Das Öffnen ist mit erfundenen Mails
geprüft (`tests/test_mail_open.py`: Befehle, Temp-Kopie außerhalb der Ordner, Namensbereinigung, sha-Abweichung,
abgelehnte Typen, Download statt Anzeige, fremde Seiten, Aufräumen, XSS über Betreff und Anhangname); die
Oberfläche wurde im Browser hell, dunkel und in Handybreite angesehen.

## Projektprüfung vom 11.11.2026

- **Einlesen:** Ein vorübergehend nicht lesbarer Dateieintrag gilt nicht als gelöscht. Ein während der
  Verarbeitung geänderter Beleg bleibt für den nächsten Lauf offen. Nach Massenumbenennungen werden belegte
  Gegenstücke bereinigt; fehlende Dateien ohne entsprechendes Gegenstück bleiben geschützt.
- **Index und Exporte:** Fremde oder neuere Datenbanken werden nicht als eigener Index initialisiert.
  Leseoperationen auf dem aktuellen Format benötigen keine schreibende Verbindung. Alte Seitentexte bleiben
  bei der Migration auch für offene Aktualisierungen auffindbar. CSV-/JSON-Exporte ersetzen weder die
  Quelldateien noch die Datenbank; ein fehlgeschlagener Export lässt den alten Bericht bestehen.
- **Texterkennung:** Transparente Bilder werden auf weißem Hintergrund gelesen. Fehler bei der Prüfung
  eingebetteter PDF-Bilder und stark beschädigte Textebenen lösen einen OCR-Versuch aus. Ein identischer
  zweiter OCR-Durchgang bei schwachen Bildresultaten entfällt.
- **Suche und Oberfläche:** Hausnummernlisten erfinden keine Zwischenwerte mehr. Die Bewertung großer
  Sammel-PDFs vermeidet wiederholtes lineares Suchen nach der Position derselben Seite. Die Qualitätsauswertung
  meldet ungültige CSV-Zeilen, statt Fragen aus der Quote verschwinden zu lassen. Oberfläche und Bericht
  zählen weiterhin auffindbare ältere Texte einheitlich; beim Leeren der Suche bleiben keine alten Treffer stehen.
- **Testwerkzeuge:** Determinismusprüfungen erzeugen zwei getrennte temporäre Bestände; ein bestehender
  Testkorpus wird nicht mehr gelöscht. Die Holdout-Fragen fließen standardmäßig nicht in Inhaltsdiagnosen ein.

**Verifiziert:** 416 bestehende Tests auf dem unveränderten Ausgangscommit, 580 bestandene Tests nach den
Korrekturen, lokal mit Python 3.12.14 auf macOS. Das Wheel wurde gebaut, isoliert installiert und mit dem
synthetischen Korpus ausgeführt: 26/26 Entwicklungs- und 16/16 Holdout-Fragen fanden die richtige Datei
auf Platz 1 und der erwarteten Seite. Inhalt und Änderungszeit der 64 Eingabedateien blieben unverändert.
Die installierte Oberfläche wurde im Browser mit Suche und anschließendem Leeren des Suchfelds überprüft.
Ein privater Suchindex wurde für diese Projektprüfung nicht geöffnet oder migriert.

## Historische Messwerte

- **Tests:** 384 grün (lokal auf macOS, mit Apples Texterkennung). Die Nachweise der letzten Korrekturen stehen in
  `tests/test_claude_fixes.py` und `tests/test_claude_runde3.py`.
- **Künstlicher Testbestand** (`testdata/`, 64 Dateien: Scans, Fotos, HEIC, Fax-TIFF, Sammel-PDF, kaputte
  Scanner-Textebenen, verschlüsselte und beschädigte PDFs): 26/26 Entwicklungs- und 16/16 zurückgehaltene
  Suchfragen auf Platz 1, jeweils auf der richtigen Seite. Zuletzt am 28.09.2026 nachgemessen.
- **Echte Belege**, zwei Sätze mit je 30 Suchfragen (gemessen vor den Prüfrunden vom 27./28.09.):
  - erster Satz: 25/30 auf Platz 1, 29/30 unter den ersten 5;
  - zweiter Satz: 22/30 auf Platz 1, 27/30 unter den ersten 5, 29/30 unter den ersten 20.

  Beide Sätze wurden für die Fehlersuche benutzt und sind nicht mehr blind. Die Fragen hat eine KI formuliert, die
  die Belege vor sich hatte; sie sind daher eher leichter als echte Suchen aus dem Gedächtnis.
- **Suchzeit:** auf einem echten Index mit ≈12.600 Seiten im Mittel ≈0,3 s, längste Anfrage ≈0,8 s. Bei 100.000
  synthetischen Seiten braucht jede Anfrageart unter 0,5 s. Bei 1 Mio. Seiten lagen Suchen bei 0,7–2 s, gemessen
  vor späteren Korrekturen und seitdem nicht wiederholt.

## Indexformat

Aktuell ist **Format 13**. Format 10 führte Mailteile und Mailköpfe ein, Format 11 die separat
durchsuchbaren Anhänge aus `winmail.dat`. Format 12 ergänzt pro Teil den Status für wiederholbare Fehler
und die Revision der Inhaltserkennung. Format 13 markiert die aktuelle TNEF-Erkennung und hält vergebene
Ordner- und Datei-IDs fest. Für die Umstellung aus den Formaten 9 bis 12 bleiben die vorhandenen FTS-Zeilen
erhalten. Der erste schreibende Zugriff stellt die Datenbankstruktur um. Ältere Programmversionen lehnen
den aktualisierten Index ab.

Erst beim Einlesen der ausgewählten Ordner prüft Belegsuche verdächtige Altteile gegen die erreichbare
Originalmail. Eine neutral benannte echte PDF bleibt eine PDF; ein früher als PDF gespeicherter TNEF-Strom
wird als Container samt Anlagen neu eingelesen. Alte, schon erkannte TNEF-Container werden einmal auf die
neue Text-/Dateinamenerkennung gebracht. Vollständige, unveränderte PDF- und Bildseiten können übernommen
werden. Unveränderte Mailtexte oder Word-Dokumente außerhalb dieser gezielten Nachprüfung werden nicht
pauschal neu extrahiert. Zum Vergleich aller Texte dient ein separater frischer Index.

## Bekannte Grenzen

- Excel, ZIP und Outlook-`.msg` werden nicht gelesen; der Bericht zählt sie als „nicht unterstützt“. In Mails
  bleiben Excel-, ZIP- und Video-Anhänge, Anhänge über 50 MB und passwortgeschützte PDFs unausgewertet (Hinweis am
  Anhang). Verschlüsselte Mails (S/MIME): nur der Kopf.
- `winmail.dat`: über 100 MB nicht geöffnet; OLE-Objekte und Verweis-Anhänge darin werden nicht ausgewertet (nur
  ein Hinweis), ebenso verschlüsselte Outlook-Nachrichten (S/MIME); bei Kalendereinladungen werden nur die Anhänge
  gelesen, nicht die Termindaten. Eingebettete Nachrichten und `winmail.dat` in der `winmail.dat` bis Tiefe 2. Der
  Text der `winmail.dat` zählt nur, wenn die Mail keinen eigenen hat. Die Nachrichtenattribute (Absender, Datum)
  der `winmail.dat` werden nicht ausgewertet; Kopf und Datum kommen aus der Mail. Bei Dateien, die das Budget für Eigenschaften
  aufbrauchen, fehlen Name und Art der übrigen Anhänge (Name dann aus dem Titel); ihre Daten werden gelesen.
- Bilder in Word-Dateien werden nicht per Texterkennung gelesen (eingescannte Belege in Word bleiben ohne Text,
  mit Hinweis). Seiten einer Word-Datei gibt es nur an harten Seitenumbrüchen; sonst ist sie eine Seite.
- Zitierte Vorgänger-Mails bleiben im Mailtext und werden mit durchsucht.
- Keine Suche nach Bedeutung, nur Synonyme, Wortteile und Tippfehler.
- Ein Umlautfehler zusammen mit einem Buchstabendreher im selben Wort wird nicht gefunden.
- Handschrift wird nur teilweise erkannt, auch mit Tesseract.
- Echte Mehrdeutigkeit: Jahresabrechnungen nennen dieselben Begriffe wörtlich, während der gesuchte Beleg andere
  Wörter benutzt. Sie stehen dann vor dem gesuchten Beleg.
- „Mail öffnen“ übergibt die `.eml` an Apple Mail. Je nach Einstellung lädt Mail dabei Bilder aus dem Netz
  (Zählpixel). Eine eigene, sichere Mailansicht in der Belegsuche gibt es noch nicht. Geöffnete Anhänge liegen bis
  zum Beenden der Suchoberfläche als Kopie im Temp-Ordner.
- Die Suchoberfläche hat kein Passwort. Sie ist nur auf diesem Mac erreichbar (127.0.0.1) und lehnt Anfragen mit
  fremder `Origin`/`Referer` ab, andere Benutzerkonten auf demselben Mac könnten sie aber aufrufen, solange sie läuft.
- Das Zeitlimit beim Einlesen (10 Minuten ohne fertige Seite) gilt nur bei paralleler Verarbeitung, nicht bei
  `--parallel 1`.

## Offene Punkte

1. **Echte Suchqualität:** Ein neuer, unbenutzter Satz echter Suchfragen fehlt, am besten aus dem Gedächtnis
   gestellt. Die beiden bisherigen Sätze sind mit dem aktuellen Stand nicht nachgemessen; die Regeln aus 2ff2489
   (kurzes Wort vor Zahl, führende Nullen, getrennt geschriebene Straße) können dort Plätze verschieben.
2. **Apple gegen Tesseract:** Ein früherer Vergleich auf 25 echten Bild-PDFs (73 Seiten) prüfte 50 visuell
   abgelesene Kennungen, Daten und Beträge. Beide Engines lieferten alle 50 Werte; Apple verwendete bei einem
   Betrag einen Punkt statt des gedruckten Kommas. Das war kein Vergleich vollständiger Transkripte und kein
   Qualitätsnachweis für die inzwischen geänderte Extraktion.
3. **Große Bestände über 100.000 Seiten:** Für kurze synthetische Seiten liegen aktuelle Zeiten vor.
   Offen ist die Suchzeit bei einem vergleichbar großen, gemischten Archiv mit mehrseitigen Scans und Mails.
4. **Originalschutz unter echten Bedingungen:** exFAT-SSD, sehr große Ordner, lange Läufe mit `--parallel`.
5. **Zeitlimit beim Einlesen:** Ob 10 Minuten je Seite auf dem Zielgerät passen (große Scans, schwache Hardware),
   ist nicht gemessen.
6. **Schreibweisen und Suchregeln:** „7/11“ wird weiterhin wie ein Bereich behandelt; „7, 11“ ist eine
   Aufzählung. Festlegen, was Schrägstriche im tatsächlichen Bestand bedeuten. Eigene Synonymgruppen mit
   Mehrwort-Ausdrücken greifen vom Einzelwort zur Phrase; die umgekehrte Suche ist nicht symmetrisch.
   Eine Entscheidung über Phrasenerkennung und Gewichtung fehlt.
7. **Vollständigkeit oder Laufzeit:** Unveränderte Größe, Änderungszeit und Änderungskennung lösen keinen neuen
   Hashvergleich aus. Auf Dateisystemen ohne verlässliche ctime und Anlagezeit bleiben Ersetzungen mit gleicher Größe
   und Zeit unerkannt; ein optionaler vollständiger Integritätslauf fehlt. Auch das gezielte erneute Erkennen bereits
   eingelesener Scans wäre eine eigene Option; heute geht das mit einem separaten neuen Index.
8. **Gemeinsam genutzte Macs:** Festlegen, ob der lokale Server zusätzlich eine Sitzungsauthentisierung
   braucht. Für einen einzelnen Benutzer ist das eine andere Abwägung als für mehrere Benutzerkonten.
9. **Kleine API-/Bediengrenzen:** Der Aufruf des macOS-Programms `open` hat kein eigenes Zeitlimit.
   Außerdem verwenden Browser und Server numerische Datei-IDs: JavaScript kann oberhalb von
   `2^53 - 1` nicht mehr jede ID exakt darstellen; der Downloadpfad lässt höchstens 18 Ziffern zu.
   Für normale, automatisch vergebene IDs ist das praktisch unerheblich. Falls importierte IDs dieser
   Größe unterstützt werden sollen, ist ein einheitlicher String- oder Wertebereichsvertrag nötig.
10. **JSON-Auswertung.** Für bestehende Auswertungen behält ein Treffer auf der falschen Gesamtseite die
    Dateikategorie `ok`. Die Felder `ziel_erfuellt` und `seite_falsch` geben den Seitenfehler korrekt an.
    Vor einer Vereinheitlichung mit der Kategorie `Fundstelle` für falsche Anhangsseiten ist zu klären,
    welche Auswertungen noch die bisherige Kategorie verwenden.
11. **Öffnen auf dem Arbeitsplatz.** Die Browser- und HTTP-Prüfungen verwenden erfundene Dateien und
    fangen native Öffnungsbefehle ab. Das sichtbare Verhalten von Apple Mail, Word und Finder auf dem
    Zielgerät ist noch zu prüfen.
12. **Verteilung als Wheel.** Bisherige Pakete und der aktuelle Build tragen dieselbe Versionsnummer
    `0.1.0`. Vor einer Verteilung braucht der neue Build eine eigene Paketversion, damit sich Stände
    mit unterschiedlichen Indexformaten bei Installation und Support unterscheiden lassen.
