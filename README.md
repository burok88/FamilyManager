# FamilyManager (ontoFam)

Haushalts-Ontologie für Familien: Personen, Aufgaben, Termine und Stundenpläne als
Kùzu-Graph — mit Google-Kalender-Abgleich, Erinnerungen über Home Assistant und einem
MCP-Server für Claude. Läuft als Home-Assistant-App oder lokal auf dem PC. Details zum
Datenmodell: [docs/ontologie-design.md](docs/ontologie-design.md).

> **Nur für private, persönliche und akademische, nicht-kommerzielle Nutzung.** Jede
> kommerzielle Nutzung ist strikt untersagt. Das Projekt ist *source-available*, nicht
> Open Source — siehe [Lizenz](#lizenz).

## Projektstruktur

```
├── server/            Flask-API + Kùzu-Datenbank — der Dienst selbst (PC und Container)
│   └── static/        Weboberfläche
├── ha-app/            Home-Assistant-App: config.yaml, Dockerfile, start.py, Übersetzungen
├── mcp-server/        Anbindung an Claude Desktop/Code (MCP), Bau der Desktop-Erweiterung
├── tools/             Kommandozeilen-Skripte: Datenbank anlegen, Müllkalender, Auswertungen
├── data/              Rohdaten (Müllkalender)
├── docs/              Designentscheidungen, früher Visualisierungs-Prototyp
├── repository.yaml    macht das Repository zur App-Quelle für Home Assistant
└── *.example.json     Vorlagen für die lokalen Einstellungen (Kalender, Erinnerungen)
```

Lokale Daten liegen im Projektordner und nie in Git: `kuzu_db` (Datenbank),
`calendar_sources.json`, `erinnerungen.json`.

## Setup

```bash
pip install -r requirements.txt
python tools/setup_schema.py   # NUR für den Neuanfang: löscht die Datenbank
python tools/load_data.py      # lädt Beispieldaten + Müllkalender-Quelldaten
```

Für eine bestehende Datenbank ist `setup_schema.py` **nicht** nötig: `app.py` führt beim
Start die Migration aus `schema.py` aus. Alle Anweisungen dort sind idempotent
(`CREATE ... IF NOT EXISTS`, `ALTER TABLE ... ADD IF NOT EXISTS`), neue Tabellen und
Felder kommen also ohne Datenverlust dazu. Was neu angelegt wurde, steht beim Start im
Log.

## Live-Modellierung (Web-App)

```bash
python server/app.py      # startet lokal auf http://localhost:5000
```

Web-Oberfläche zum Anlegen/Löschen aller Bausteine (Personen, Struktur, Prozesse,
Ressourcen, Aufgaben, Zuständigkeiten, Termine) direkt gegen die echte Kùzu-Datenbank,
inkl. Live-Graph. **`app.py` ist der einzige Prozess, der die Datenbank hält** — Kùzu
erlaubt nur einen Schreiber. Kalender-Import und MCP-Server laufen deshalb *über* die
Flask-API, nicht direkt gegen die DB. Nur die Skripte in `tools/` und
`server/import_calendar.py` als Kommandozeile brauchen einen gestoppten Server.

## Betrieb als Home-Assistant-App

Ziel ist, dass ontoFam rund um die Uhr läuft — auf dem Home-Assistant-Rechner statt auf
dem PC.

**Installieren:** In Home Assistant *Einstellungen → Apps → App-Store → ⋮ → Repositories*
die URL `https://github.com/burok88/FamilyManager` eintragen, dann ontoFam installieren.
Home Assistant lädt das fertige Image `ghcr.io/burok88/ontofam-amd64` — gebaut und
geprüft von `.github/workflows/app-image.yml` bei jedem Push auf `main`. **Nach jeder
Änderung die `version` in `ha-app/config.yaml` erhöhen**, sonst bietet Home Assistant
kein Update an.

Das Image entsteht aus dem Projektordner (`docker build -f ha-app/Dockerfile .`) und
enthält nur `requirements.txt`, `server/` und `ha-app/start.py` — `.dockerignore` hält
Datenbank und Einstellungen heraus.

| | PC | App |
|---|---|---|
| Datenbank | `kuzu_db` im Projektordner | `/config/kuzu_db` = Samba `addon_configs/<kennung>_ontofam/` |
| Kalender, Erinnerungs-Zeiten | `calendar_sources.json`, `erinnerungen.json` | Reiter *Konfiguration* (`start.py` schreibt daraus dieselben Dateien nach `/data`) |
| Zustellung der Erinnerungen | langlebiges Token in `erinnerungen.json` | Token der App (`homeassistant_api`) — nichts einzutragen |
| Oberfläche | http://localhost:5000 | Seitenleiste (Ingress) |
| Claude Desktop | `http://localhost:5000` | `http://<HA-Adresse>:5000` + Zugriffsschlüssel |

**Zugriffsschutz nach Herkunft.** Anfragen von localhost und von der Seitenleiste
(Supervisor, `172.30.32.2`) sind schon angemeldet. Alles andere braucht
`Authorization: Bearer <Zugriffsschlüssel>`, sonst 401 — auch die Oberfläche. Ohne
eingetragenen Schlüssel ist Port 5000 damit zu. Der Schlüssel geht im Heimnetz
unverschlüsselt über HTTP; für das Heimnetz reicht das, nach außen gehört Port 5000 nie.

**Beim Stoppen** (auch vor jedem Backup, `backup: cold`) schreibt `app.py` das
Write-Ahead-Log in die Datenbankdatei. Danach ist `kuzu_db` allein vollständig.

Umgebungsvariablen, über die `start.py` das steuert (auf dem PC alle ungesetzt):
`ONTOFAM_DB`, `ONTOFAM_DATEN`, `ONTOFAM_HOST`, `ONTOFAM_PORT`, `ONTOFAM_SCHLUESSEL`,
`ONTOFAM_VERTRAUTE_ADRESSEN`, `ONTOFAM_PUFFER_MB` (Kùzu nimmt sich sonst bis zu 80 % des
Arbeitsspeichers).

Getestet unter Linux (WSL, glibc): Die Datenbankdatei vom Windows-PC öffnet dort
unverändert, Kalender-Abgleich in Ortszeit, Zugriffsschutz, Stoppen mit Checkpoint.
Kùzu braucht neuere Prozessorbefehle; läuft Home Assistant in einer Proxmox-VM mit
CPU-Typ `kvm64`, meldet `start.py` das und rät zu CPU-Typ `host`.

## KI-Anbindung per MCP (Claude Desktop, Gemini CLI, Home Assistant)

`mcp-server/mcp_server.py` stellt die Ontologie als 26 Tools bereit (u.a. `erinnerungen_vorschau`,
`erinnerung_testen`): `personen_auflisten`,
`person_anlegen`, `aufgaben_auflisten`, `anstehende_aufgaben(tage, person)`,
`aufgabe_anlegen(name, datum, person, betrifft, ort, uhrzeit, dauer_minuten, …)`,
`termin_verschieben(aufgabe, datum, neues_datum, uhrzeit, …)`, `termin_loeschen`, `aufgabe_loeschen`,
`zustaendigkeit_setzen`, `betroffene_person_setzen`, `als_erledigt_markieren`,
`erledigung_zuruecksetzen`, `rueckblick(tage, person)`, `stundenplan_setzen`,
`stundenplan_abfragen`, `stundenplan_eintragen`, `stundenplan_loeschen`,
`tonnentermine_setzen(tonne, termine)`, `rueckmeldung_setzen(aufgabe, an)`, `in_kalender_eintragen(aufgabe, datum)`, `aus_kalender_entfernen`, `kalender_synchronisieren`, `schema_beschreiben`,
`graph_abfragen(cypher)`.
Damit funktioniert z.B. *"Max muss Lena am Dienstag den 22. September zum Hautarzt
bringen"* → die KI legt Aufgabe + Termin an und ordnet Max zu; *"Was steht diese Woche
an?"* → Abfrage. Voraussetzung: `app.py` läuft.

Gleichnamige Aufgaben („Zahnarzt“ im Mai und im Oktober) unterscheiden die Werkzeuge über
das Datum eines ihrer Termine; ohne Datum nennt die Meldung alle mit ihren Terminen.
Verschiebt sich ein Termin, ändert `termin_verschieben` den bestehenden
(`PUT /api/aufgabe-termine/<id>`) — so bleibt es eine Aufgabe, und der Kalendereintrag
wird ersetzt. Termine aus dem Google-Kalender werden dort verschoben und gelöscht.

**Mehrtägige Termine** („vom 24. bis 31.12.“) tragen `bis_datum` (letzter Tag,
einschließlich; leer = eintägig). Sie erscheinen in „Was steht an?“ an jedem Tag des
Zeitraums und gelten bis zum letzten Tag als offen. Im Familienkalender stehen sie
ganztägig über den ganzen Zeitraum, eine Uhrzeit als „Beginn: …“ in der Beschreibung.
Beim Verschieben des ersten Tags wandert das Ende mit. Mehrtägige Google-Termine
(Urlaub) bekommen ihr Ende beim Import.

- **Claude Desktop**: `python mcp-server/build_mcpb.py` baut `dist/ontofam.mcpb`; installiert wird
  es über Einstellungen → Erweiterungen → Erweiterte Einstellungen → "Erweiterung
  installieren". Der Weg über `claude_desktop_config.json` funktioniert in aktuellen
  Versionen nicht mehr — die App überschreibt die Datei. Wichtig: die Erweiterung enthält
  eine **Kopie** von `mcp_server.py`; nach Änderungen daran neu bauen und neu installieren.
  Bei der Installation fragt sie nach Adresse und Zugriffsschlüssel (lokal:
  `http://localhost:5000`, Schlüssel leer).
- **Claude Code**: `.mcp.json` im Projektverzeichnis registriert den Server automatisch.
- **Gemini CLI**: gleicher stdio-Aufruf in den Gemini-CLI-Settings (`mcpServers`).
- **Handy / Home Assistant (Assist mit Gemini)**: Die Gemini-Handy-App kann keine
  eigenen MCP-Server einbinden; der Weg führt über Home Assistant. Die App startet
  `mcp_server.py --sse` neben dem Server (Option *Werkzeuge für Assist*, Port 8765, nur im
  internen Netz von Home Assistant). Die Integration „Model Context Protocol“ — sie
  spricht nur SSE — verbindet sich damit und reicht die Werkzeuge an den
  Gesprächsagenten (z.B. Google Generative AI / Gemini) weiter, nutzbar per Assist in der
  Companion-App. Einrichtung und Anweisungen für den Agenten: [ha-app/DOCS.md](ha-app/DOCS.md). Claude-Handy-App ginge alternativ über einen Remote-Connector, dann
  müsste der Server aber aus dem Internet erreichbar und abgesichert sein.

## Termine mit Ort und Dauer, Betroffene, Stundenpläne

Drei Erweiterungen, damit alltägliche Sätze überhaupt abbildbar sind:

- **`Termin` hat `ort`, `beginn` und `dauer_minuten`.** Ohne sie ließe sich aus
  "Handwerkertermin am 02.10. im Allgäu" nicht ableiten, dass jemand hinfahren muss und
  wie lange er weg ist. `beginn` ist Text im Format `HH:MM` (leer = ganztägig) und
  bewusst kein `TIMESTAMP`: `datum` bleibt so der eine Schlüssel für alle Zeitfenster,
  und Bestandstermine mussten nicht umgeschrieben werden.
- **`BETRIFFT` (Aufgabe → Person)** trennt *um wen es geht* von *wer es erledigt*
  (`VERANTWORTLICH_FUER`). Bei "Max bringt Lena zum Hautarzt" ist Max zuständig und
  Lena betroffen. `GET /api/anstehend?person=Lena` findet den Termin deshalb auch dann,
  wenn Lena selbst nichts erledigt.
- **`Schulstunde` + `HAT_STUNDE` (Person → Schulstunde)** für die Stundenpläne der
  Kinder. Eine Schulstunde ist bewusst **kein** `Termin`: sie hat kein Datum, sondern
  Wochentag und Stundennummer. Als Termine modelliert wären das ~1200 Knoten pro
  Schuljahr und Kind.

Der Kalender-Import übernimmt Uhrzeit, Dauer (aus `DTSTART`/`DTEND`) und `LOCATION`
automatisch mit.

## Erinnerungen, die von selbst kommen

Der Server erinnert selbst — niemand muss fragen. Eine Schleife in `app.py` sieht jede
Minute nach, was fällig ist; die Planung steckt in `erinnerungen.py` (reine Logik, ohne
Datenbank testbar).

| | wann | Beispiel |
|---|---|---|
| **Vorlauf** | am Tag *Termin minus Vorlaufzeit* um 19:00, bei Vorlauf 0 um 07:00 am Tag selbst | "Morgen: Müll rausbringen (Papiertonne)" |
| **bald** | bei Terminen mit Uhrzeit 2 Stunden vorher | "In 2 Stunden: Zahnarzt Lena um 15:00" |

- **Wer:** die Zuständigen mit ihrer Vorlaufzeit. Ohne Zuständige die betroffenen
  Erwachsenen, sonst alle Elternteile — ein Elternabend, für den niemand eingetragen ist,
  soll nicht untergehen. Kinder nur, wenn sie selbst zuständig sind.
- **Nicht:** an Erledigtes, Entfallenes und an nichts, das schon begonnen hat.
- **Eine Nachricht je Person und Anlass**, eine Zeile je Termin. "Morgen"/"In 2 Stunden"
  wird beim Senden berechnet — eine nachgeholte Erinnerung sagt nicht "Morgen", wenn es
  schon heute ist.
- **Nachholen:** lief der Rechner um 19 Uhr nicht, kommt die Erinnerung beim nächsten
  Start, solange der Termin noch nicht begonnen hat. Sind dann Vorabend- und
  "bald"-Erinnerung zugleich fällig, gewinnt die genauere; die andere wird verbucht, aber
  nicht gesendet.
- **Nichts doppelt:** gesendete Erinnerungen stehen im Protokoll (`Erinnerung`-Knoten,
  90 Tage). Scheitert die Zustellung, gilt sie nicht als gesendet und wird nach 10 Minuten
  erneut versucht.

**Zustellung über Home Assistant.** ontoFam schickt an Home Assistant
(`POST /api/services/notify/<dienst>`), nicht umgekehrt — ontoFam muss dafür im
Heimnetz nicht erreichbar sein. Einrichten: `erinnerungen.example.json` nach
`erinnerungen.json` kopieren (nicht in Git) und Adresse, langlebiges Zugriffstoken und je
Person den Benachrichtigungsdienst der Companion-App eintragen. Die Datei wird bei jedem
Lauf neu gelesen, ein Neustart ist nicht nötig. Ohne Datei — oder für Personen ohne
Eintrag — landen Erinnerungen im Serverprotokoll (`flask.log`).

Vorschau: `GET /api/erinnerungen?tage=2`; Testnachricht: `POST /api/erinnerungen/testen`
mit `{"person": "Max"}`. Zeiten einstellbar in `erinnerungen.json` (`abend`, `morgen`,
`stunden_vorher`).

Solange ontoFam auf dem PC läuft, gibt es Erinnerungen nur, wenn der Server läuft.

## Erledigt, entfallen, verpasst

*"Anna hat den Müll rausgebracht"* → `als_erledigt_markieren`; *"Was wurde diese Woche
verpasst?"* → `rueckblick`. `anstehende_aufgaben` zeigt den Status mit.

- **Gespeichert wird nur, was jemand festhält:** `erledigt` oder `entfaellt`, als eigener
  Knoten `Erledigung` an Aufgabe **und** Termin, optional mit der Person (`ERLEDIGT_DURCH`).
  Ein Mülltermin gehört der Tonne, nicht der Aufgabe — deshalb beides.
- **Der Rest wird abgeleitet:** ohne Erledigung ist ein Termin `offen`, solange sein Tag
  nicht vorbei ist, danach `verpasst` — oder `unbekannt`, wenn er vor Beginn der
  Erfassung lag (`ONTOFAM_ERFASSUNG_SEIT`, Standard 24.09.2026). Sonst stünde beim ersten
  Rückblick die ganze Vergangenheit als verpasst da. Kein Hintergrundprozess muss um
  Mitternacht etwas umstempeln.
- **Ohne Rückmeldung:** Bei Routinen, deren Erledigung niemand meldet, wäre jeder Termin
  danach „verpasst“. `Aufgabe.rueckmeldung = false` (Werkzeug `rueckmeldung_setzen`)
  ersetzt offen/verpasst durch `ohne_rueckmeldung`; Erinnerungen kommen trotzdem, und wer
  doch meldet, wird als `erledigt` festgehalten. Müll-Aufgaben sind von Anfang an ohne
  Rückmeldung — beim Update bestehender Datenbanken setzt die Migration das einmalig.
- **Müll:** Tonnen werden am Vorabend rausgestellt. Gibt es am genannten Tag keinen
  Termin, liefert der Server die Termine der Woche davor und danach mit, damit die KI den
  richtigen findet.
- **Erledigungen überleben den Kalender-Sync.** Dafür legt der Sync Termine nicht mehr
  bei jedem Abgleich neu an, sondern gleicht sie ab. Und er ist nur für den abgerufenen
  Zeitraum maßgeblich: ein gestriger Termin fehlt im Abruf, weil er vorbei ist, nicht
  weil er gelöscht wurde — er bleibt samt Erledigung als Verlauf stehen.
- **Freie Abfrage "wer macht wie viel":**
  `MATCH (e:Erledigung {status: 'erledigt'})-[:ERLEDIGT_DURCH]->(p:Person) RETURN p.name, count(e)`

`POST /api/erledigungen`, `DELETE /api/erledigungen`, `GET /api/rueckblick?tage=7&person=`.

## Stundenplan aus einem PDF übernehmen

In Claude Desktop den Stundenplan (PDF oder Foto) in den Chat ziehen und z.B. sagen:
*"Das ist Nicos Stundenplan, übernimm ihn."* Claude liest das Raster, zeigt die erkannte
Woche zur Kontrolle und ruft dann `stundenplan_setzen` auf.

- **Das Lesen macht das Modell, nicht der Server.** Claude Desktop sieht das PDF als
  Bild und als Text. Beides ist nötig: in der Textebene gehen leere Zellen verloren,
  sodass sich aus "SP, E, BI" nicht ablesen lässt, ob Biologie am Mittwoch oder
  Donnerstag liegt — das Raster zeigt es. Ein eigener PDF-Parser im Server hätte genau
  dieses Problem.
- **Ein Aufruf für den ganzen Plan.** `PUT /api/stundenplan/<person_id>` prüft alle
  Einträge, bevor irgendetwas geschrieben wird, und meldet *alle* Fehler auf einmal
  (unbekannter Wochentag, Ende vor Beginn, doppelt belegter Platz im Raster). Geschrieben
  wird in einer Transaktion — ein Fehler in Eintrag 17 hinterlässt keinen halben Plan.
  Der neue Plan ersetzt den alten vollständig.
- **Die Quelle wird Teil des Graphen.** Das PDF hängt als `Dokument` an der Person
  (`DOKUMENT_BETRIFFT`), jede Stunde trägt den Dateinamen in `quelle`. Was nicht in die
  Felder passt — Klasse, Klassenlehrer, Hinweise wie "Sportzeug montags" — steht im Text
  des Dokuments und bleibt nachlesbar. Das ist der GraphRAG-Kern: der Graph findet über
  die Person das richtige Dokument, der Text beantwortet, was die Struktur nicht kann.
- **A/B-Wochen und Betreuung.** `woche` ist leer (jede Woche), `A` oder `B`. Einträge
  ohne Stundennummer (`stunde = 0`) sind Betreuung/OGS; die Rückmeldung nennt pro Tag
  Unterrichtsende und Ende inklusive Betreuung getrennt, weil das die Abholzeit ist.
- **Namen aus Dokumenten.** Auf Plänen steht meist die Langform. "Nicolas Muster" findet
  die Person "Nico".

## Freie Abfragen (Stufe 1 Richtung GraphRAG)

Die festen Tools beantworten nur, wofür jemand eine Funktion geschrieben hat. Mit
`schema_beschreiben` bekommt die KI den Aufbau des Graphen (aus dem Katalog der Datenbank
erzeugt, veraltet also nie) und formuliert mit `graph_abfragen` selbst Cypher. Damit gehen
auch Fragen wie *"wer hat die meisten Aufgaben?"* oder *"welche Aufgaben hängen am Garten?"*.

Schreibschutz auf zwei Ebenen (`graph_query.py`):

1. Eine Stichwortprüfung weist `CREATE`, `DELETE`, `SET` … mit einer verständlichen
   Meldung ab. Kommentare **und Zeichenketten** werden vorher entfernt — sonst würde die
   Kategorie `'Kalender-Import'` die Prüfung auslösen, weil `IMPORT` darin vorkommt.
2. Die eigentliche Sicherung ist die Datenbank: jede Abfrage läuft in
   `BEGIN TRANSACTION READ ONLY`, dort scheitert ein Schreibversuch an Kùzu selbst.

Dazu ein Limit von 200 Zeilen und 10 Sekunden Laufzeit. Die freien Abfragen nutzen eine
**eigene** Kùzu-Verbindung — Transaktionen gelten pro Verbindung, sonst würde eine offene
Lese-Transaktion die Schreibzugriffe der Weboberfläche abweisen.

Direkt per HTTP: `GET /api/schema` und `POST /api/query` mit `{"cypher": "MATCH …"}`.

## Kalender-Import (Google Calendar, ICS)

`calendar_sources.json` (gitignored, Vorlage: `calendar_sources.example.json`) enthält die
privaten ICS-Adressen.

**Der Server hält den Kalender selbst aktuell** — die KI muss nicht daran denken. Die
ICS-Adresse ist ein reiner Abo-Feed, Google meldet Änderungen nicht aktiv; also fragt
`app.py` selbst nach, auf zwei Wegen:

| Auslöser | wann | wofür |
|---|---|---|
| bei einer Abfrage | letzter Abgleich älter als 60 s | Fragen sehen praktisch den aktuellen Google-Stand |
| im Hintergrund | spätestens alle 15 min | Erinnerungen, die ohne Frage entstehen |

Ein Abgleich dauert etwa eine halbe Sekunde. Einstellbar über die Umgebungsvariablen
`ONTOFAM_SYNC_ABFRAGE_SEKUNDEN` und `ONTOFAM_SYNC_INTERVALL_MINUTEN`. Stand und letzter
Fehler: `GET /api/kalender/status`; `GET /api/anstehend` liefert `kalender_stand` und
`kalender_fehler` mit, damit eine KI sagen kann, wenn Google zuletzt nicht erreichbar war.

Worauf es dabei ankommt:

- **Kùzu erlaubt nur einen Schreibvorgang gleichzeitig — und ein zweiter wartet nicht,
  sondern scheitert sofort.** Deshalb laufen alle schreibenden Anfragen und der Sync unter
  einer gemeinsamen Sperre. Der Sync schreibt auf einer eigenen Verbindung in einer
  Transaktion; Leser sehen bis zum Abschluss den alten, vollständigen Stand.
- **Google wird vor dem Sperren abgefragt**, damit kein Schreibzugriff auf das Netz wartet.
- **Hängt Google, warten Fragen nicht.** Ein laufender Sync gilt schon als frisch; die Frage
  antwortet mit dem letzten Stand. Nach einem Fehler wird erst nach Ablauf der Frist erneut
  versucht, nicht bei jeder Frage.
- **Fehlermeldungen enthalten keine Kalenderadresse.** Die Meldungen der Netzwerkbibliothek
  nennen die vollständige URL; weitergegeben werden nur Fehlerart und HTTP-Status.

Sofort abgleichen, unabhängig vom Takt: Tool `kalender_synchronisieren` oder
`curl -X POST http://localhost:5000/api/kalender/sync`. CLI ohne laufenden Server:
`python server/import_calendar.py`.

Importierte Termine werden als Aufgaben mit Kategorie `Kalender-Import` angelegt (60-Tage-
Fenster, wiederkehrende Ereignisse werden aufgelöst, Uhrzeit/Dauer/`LOCATION` kommen mit,
ganztägige Termine ebenso).

**Uhrzeiten in Haushaltszeit.** Google liefert alle Zeiten in UTC (`20260924T130000Z`).
Der Import rechnet sie nach `Europe/Berlin` um, bevor Datum und Uhrzeit abgelesen werden —
sonst stünde ein Termin um 15:00 als 13:00 in der Ontologie, und einer um 00:30 am
Vortag. Die Zeitzone des Kalenders (`X-WR-TIMEZONE`) wird dafür bewusst ignoriert: beim
Familienkalender steht dort selbst `UTC`.

**Betroffene aus dem Titel.** Steht ein Personenname am Wortanfang im Titel ("Zahnarzt
Lena", "Elternabend Nicolas"), setzt der Sync `BETRIFFT` zu dieser Person. Ohne diese
Kante findet "was steht für Lena an?" ihren Termin nicht, wenn jemand anderes ihn
erledigt. Es wird nur ergänzt, nie entfernt. Bekannte Grenze: "Nicole" würde auch
Nico treffen — die Langform "Nicolas" zu erkennen ist wichtiger.

**Ein Sync gleicht ab, er baut nicht neu auf.** Die Aufgaben-ID wird aus der Kalender-UID
abgeleitet und ist damit über Läufe hinweg stabil. Ein bestehendes Ereignis wird deshalb
wiedererkannt: Titel und Termine werden nachgezogen, der Knoten selbst bleibt stehen — und
mit ihm alles, was von Hand daran hängt (Zuständigkeit samt Vorlaufzeit, Betroffene, Ort,
Prozess, Ressource). Was im Kalender nicht mehr vorkommt, wird entfernt.

Zwei Feinheiten:

- Beim Ersetzen der Termine werden nur die selbst importierten gelöscht (ID-Präfix
  `termin-cal-`). Ein von Hand an dieselbe Aufgabe gehängter Termin bleibt erhalten.
- `synchronisiere()` bekommt **alle** Quellen auf einmal. "Was ist entfallen?" lässt sich
  nur beantworten, wenn alle Kalender bekannt sind — sonst hielte die erste Quelle die
  Aufgaben der zweiten für gelöscht.

Notnagel, falls der Importstand kaputt ist: `POST /api/kalender/sync` mit
`{"neu_aufbauen": true}` wirft alles weg und legt es neu an — dabei gehen manuelle
Zuordnungen verloren.

## In den Familienkalender eintragen (über Home Assistant)

Neue Termine landen von selbst im Google-Kalender (Option `kalender_automatisch`, sonst
nur auf Wunsch); ändert oder löscht man sie in ontoFam, zieht ontoFam den Eintrag nach.
Werkzeuge `in_kalender_eintragen(aufgabe, datum)` für ältere Aufgaben und
`aus_kalender_entfernen(aufgabe, datum)` bzw. `POST`/`DELETE /api/aufgaben/<id>/kalender`.
Müll- und importierte Termine kommen nie hinein.

- **ontoFam meldet sich nicht selbst bei Google an.** Das erledigt die Integration
  „Google Calendar“ in Home Assistant — am besten mit einem eigenen Google-Konto für
  ontoFam, dem der Familienkalender freigegeben ist. ontoFam legt über die Aktion
  `calendar.create_event` an, findet seine Einträge über `GET /api/calendars/<kalender>`
  und löscht über die Websocket-Schnittstelle (`calendar/event/delete`). Als App mit dem
  Token, das Home Assistant ihr gibt; auf dem PC mit dem aus `erinnerungen.json`.
- **Nur eigene Einträge.** Jeder trägt am Ende der Beschreibung
  `ontoFam-Termin: <termin-id>`. Nur so markierte Einträge werden je gelöscht oder
  ersetzt; alles andere im Familienkalender bleibt unberührt. Der ICS-Import überspringt
  sie — die Aufgabe gibt es ja schon.
- **Wunsch und Stand am Termin.** `Termin.im_kalender` sagt, in welchen Kalender er
  gehört, `Termin.kalender_stand` ist der Fingerabdruck des zuletzt Eingetragenen. Ein
  Abgleich im Hintergrund (nach jeder Änderung, wenn ein paar Sekunden Ruhe ist, sonst
  alle 15 Minuten) bringt den Kalender auf diesen Stand: anlegen, bei Änderung in ontoFam
  löschen und neu anlegen, nicht mehr Gewünschtes löschen. Ändern kann Home Assistant
  einen Google-Eintrag nicht — daher ersetzen.
- **Wer im Kalender etwas ändert, behält recht.** Ein dort verschobener oder gelöschter
  Eintrag wird nicht zurückgedreht, solange sich der Termin in ontoFam nicht ändert.
  `in_kalender_eintragen` mit `erneut: true` legt fehlende Einträge wieder an.
- **Vergangenes bleibt, wie es ist.** Der Abgleich betrachtet nur Termine ab heute.
- Was scheitert (Home Assistant oder Google nicht erreichbar), holt der nächste Lauf
  nach; Stand und letzter Fehler unter `GET /api/kalender/status` → `eintragen`.
- **Vertippter Kalendername** (`calender.familie`): Der Abgleich meldet, dass es ihn nicht
  gibt, und nennt die vorhandenen. Neue Termine werden solange nicht vorgemerkt; schon
  für einen unbekannten Kalender vorgemerkte gehen nach der Korrektur von selbst an den
  richtigen.

## Ressourcen belegen (Auto, Anhänger, Beamer …)

Eine Ressource hat einen Namen und eine **Art** (`Auto`, `Gerät` …), dazu eine freie
Notiz (Kennzeichen o.ä.). Ein **Termin belegt** eine Ressource (Kante
`(:Termin)-[:BELEGT]->(:Ressource)`) — am Termin, nicht an der Aufgabe, denn dieselbe
Aufgabe kann an verschiedenen Tagen verschiedene Autos brauchen.

- „Max fährt am Wochenende ins Allgäu und nimmt den Mini“ →
  `aufgabe_anlegen(..., ressource="Mini")`. Mit einer Art (`ressource="Auto"`) nimmt
  ontoFam ein Auto, das an allen Tagen des Termins frei ist.
- **Konflikt:** Ist die Ressource an einem der Tage schon belegt — oder kein Auto mehr
  frei —, wird die Aufgabe trotzdem angelegt, aber nicht belegt; `ressource_hinweis`
  sagt, wer was wofür hat, und nennt freie Autos derselben Art. Doppelt belegen nur
  ausdrücklich (`trotzdem: true`).
- Geprüft wird **tagesgenau**: wer abends mit dem Auto zum Klassentreffen fährt, hat es den
  ganzen Abend, nicht nur so lange, wie der Termin eingetragen ist.
- Verschiebt sich ein Termin, zieht die Belegung mit; ist die Ressource am neuen Tag schon
  vergeben, meldet `termin_verschieben` das.
- Werkzeuge: `ressource_anlegen`, `ressourcen_auflisten`, `ressource_belegen`,
  `ressource_freigeben`, `ressourcen_belegung` („ist am Samstag ein Auto frei?“),
  `ressource_loeschen`. API: `POST /api/aufgabe-termine/<id>/ressourcen`
  (`ressource` = Name oder Art, oder `ressource_id`), `DELETE …/ressourcen/<ressource_id>`,
  `GET /api/ressourcen/belegung?von=&bis=&art=`.
- Im Familienkalender steht die Ressource in der Beschreibung (`Belegt: Mini`).
- Mülltonnen sind ebenfalls Ressourcen (Art `Mülltonne`); nur sie halten die Aufgabe aus
  dem Familienkalender heraus.

## Ausprobieren

```bash
python tools/queries.py         # Beispiel-Abfragen (u.a. "wer ist wann für welche Tonne zuständig")
python tools/digest.py          # Erinnerungs-Digest pro Person -> export/digest.json
python server/export_graph.py   # Graph-Export für die Visualisierungs-Seite -> export/graph.json
```

Der frühe Prototyp `docs/visualisierung.html` bettet den Export als statischen Snapshot
ein. Nach Änderungen an den Daten: `export_graph.py` und
`digest.py` neu ausführen und die JSON-Ausgaben erneut in `visualisierung.html` einbetten
(`__INSTANCE_GRAPH__` / `__DIGEST__` ersetzen), dann erneut veröffentlichen.

## Müllkalender-Daten

`data/muellkalender.csv` wird **regelbasiert generiert** (`tools/generate_muellkalender_csv.py`),
nicht aus dem Kalenderbild abgetippt — Pixelfarben ließen sich nicht zuverlässig genug
unterscheiden. Bestätigte Rhythmen (Stand 2026):

| Tonnenart | Rhythmus |
|---|---|
| Restmüll (schwarzes C) | alle 2 Wochen, Montag, ab 13.07.2026 |
| Gelber Sack (gelbes C) | wie Restmüll |
| Biotonne (braunes B) | alle 2 Wochen, Donnerstag, ab 09.07.2026 (Ausnahme: 24.12. → 23.12.) |
| Papiertonne (grünes C) | alle 4 Wochen, Mittwoch, ab 08.07.2026 |

Nach einer Regeländerung: `python tools/generate_muellkalender_csv.py` (schreibt die CSV neu) und
`python tools/reload_muellkalender.py` (ersetzt nur die Termin-Knoten in der laufenden DB, lässt
Personen/Struktur/Aufgaben unangetastet — dafür vorher `app.py` stoppen, da Kùzu nur einen
schreibenden Prozess gleichzeitig zulässt).

**Im laufenden Betrieb (auch in der Home-Assistant-App)** geht es ohne Skript: Werkzeug
`tonnentermine_setzen` bzw. `PUT /api/ressourcen/termine` mit
`{"tonne": "Restmüll", "farbe": "schwarz", "termine": ["2026-10-19", …]}`. Legt Tonne
und Aufgabe „Müll rausbringen“ an, wenn nötig, und gleicht wie der Kalender-Sync nur den
Zeitraum der übergebenen Tage ab — Erledigungen an unveränderten Tagen bleiben.

## Geplante spätere Schritte

- **GraphRAG weiter**: Längere Freitexte (Elternbriefe, Anleitungen) als `Dokument`
  mit Zerlegung in Abschnitte und Volltextsuche über die `fts`-Erweiterung (deutscher
  Stemmer), danach optional Embeddings über die `vector`-Erweiterung von Kùzu — beide
  laufen in derselben Datenbankdatei. Für Stundenpläne ist das nicht nötig: dort landet
  das Wissen strukturiert im Graphen, und der kurze Dokumenttext lässt sich direkt lesen.

## Lizenz

**Die kommerzielle Nutzung ist strikt untersagt.** Das gilt auch für Verkauf, Vermietung
und den Einbau in kommerzielle Produkte, Dienstleistungen oder Unternehmensabläufe;
Ausnahmen nur mit schriftlicher Genehmigung des Repository-Inhabers.

FamilyManager (ontoFam) steht unter einer eigenen, nicht-kommerziellen Lizenz:
[LICENSE.txt](LICENSE.txt) (englisch, maßgeblich). Der Quelltext ist öffentlich
einsehbar (*source-available*), aber keine Open-Source-Software — es gilt keine MIT-,
Apache- oder GPL-Lizenz. Kostenfreie Nutzung nur für private, persönliche und
akademische Zwecke. Das Projekt wurde mit Hilfe von KI-Systemen erstellt (Vibe Coding)
und wird ohne Gewähr bereitgestellt.
