"""MCP-Server fuer die Haushalts-Ontologie: macht Ontologie-Abfragen und -Aenderungen
fuer KI-Clients (Claude Desktop, Gemini CLI, Home Assistant) als Tools verfuegbar.

Bewusst ein duenner HTTP-Client ueber die Flask-API (app.py) statt direktem
Kuzu-Zugriff: Kuzu erlaubt nur einen schreibenden Prozess, und der ist app.py.
app.py muss also laufen.

Start:
  python mcp-server/mcp_server.py            # stdio (Claude Desktop, Gemini CLI)
  python mcp-server/mcp_server.py --http     # Streamable HTTP auf http://127.0.0.1:8765/mcp
  python mcp-server/mcp_server.py --http --host 0.0.0.0   # im LAN erreichbar
  python mcp-server/mcp_server.py --sse --host 0.0.0.0    # SSE auf :8765/sse -- so spricht die
                                                           # MCP-Integration von Home Assistant
"""

import argparse
import os

import requests
from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, Field

API = os.environ.get("ONTOFAM_API", "http://localhost:5000").rstrip("/")

# Laeuft ontoFam in Home Assistant, will die API den Zugriffsschluessel sehen. Die
# Sitzung schickt ihn bei jeder Anfrage mit; auf dem PC bleibt er leer.
_http = requests.Session()
if os.environ.get("ONTOFAM_SCHLUESSEL"):
    _http.headers["Authorization"] = f"Bearer {os.environ['ONTOFAM_SCHLUESSEL']}"

server = MCPServer(
    name="ontofam",
    instructions=(
        "Haushalts-Ontologie einer Familie: Personen, Aufgaben, Termine, Zustaendigkeiten. "
        "Datumsangaben immer als ISO-Datum (YYYY-MM-DD) uebergeben; relative Angaben wie "
        "'naechsten Dienstag' vorher selbst in ein Datum aufloesen. Personen und Aufgaben "
        "werden ueber ihren Namen angesprochen. Bei einer Anweisung wie 'Max muss Lena am "
        "22.09. zum Hautarzt bringen' ist Max die zustaendige Person und Lena die "
        "betroffene ('betrifft'), die Aufgabe heisst 'Lena zum Hautarzt bringen'. "
        "Nennt jemand einen Ort ausserhalb des Hauses ('im Allgaeu'), gehoert der in "
        "das Feld ort -- nur so ist erkennbar, dass jemand hinfahren muss. "
        "Sagt jemand, dass etwas erledigt ist ('Muell ist draussen', 'Rasen ist "
        "gemaeht'), das mit als_erledigt_markieren festhalten. "
        "Gibt der Nutzer einen Stundenplan (PDF, Foto), den Plan mit "
        "stundenplan_setzen komplett uebernehmen -- nicht Stunde fuer Stunde. "
        "Abholtermine von Muelltonnen (Abfallkalender, Rhythmus) mit tonnentermine_setzen "
        "uebernehmen, ein Aufruf je Tonne -- nicht als einzelne Aufgaben. "
        "Neue Termine landen in der Regel von selbst im Familienkalender; soll etwas nicht "
        "hinein, aus_kalender_entfernen. "
        "Verschiebt sich ein Termin, termin_verschieben benutzen -- keine zweite Aufgabe "
        "anlegen. Faellt ein Termin weg, termin_loeschen; die ganze Aufgabe aufgabe_loeschen. "
        "Gibt es mehrere Aufgaben mit demselben Namen, das Datum eines ihrer Termine mitgeben. "
        "Geht etwas ueber mehrere Tage ('vom 24. bis 31.12.', 'eine Woche'), bis_datum setzen -- "
        "nicht nur den ersten Tag. "
        "Nimmt jemand fuer einen Termin eine Ressource ('nimmt den Mini', 'braucht ein Auto', "
        "Anhaenger, Beamer), ressource mitgeben (aufgabe_anlegen) oder ressource_belegen -- "
        "bei 'ein Auto' die Art angeben, ontoFam sucht ein freies. Meldet ontoFam, dass sie "
        "schon belegt ist, dem Nutzer sagen, wer sie hat und was frei waere; nicht "
        "eigenmaechtig doppelt belegen. "
        "Fuer Fragen, die keines der "
        "fertigen Werkzeuge abdeckt, zuerst schema_beschreiben aufrufen und dann "
        "mit graph_abfragen eine eigene Cypher-Abfrage stellen."
    ),
)


def _get(path: str, **params):
    r = _http.get(f"{API}{path}", params=params, timeout=15)
    r.raise_for_status()
    return r.json()


def _post(path: str, body: dict):
    r = _http.post(f"{API}{path}", json=body, timeout=60)
    if not r.ok:
        raise RuntimeError(r.json().get("error", r.text))
    return r.json()


def _finde(items: list[dict], name: str, was: str) -> dict:
    gesucht = name.strip().lower()
    vorhanden = ", ".join(i["name"] for i in items) or "(keine)"
    for kandidaten in (
        [i for i in items if i["name"].strip().lower() == gesucht],
        [i for i in items if gesucht in i["name"].lower()],
        # Langform, wie sie auf Dokumenten steht: "Nicolas" im Stundenplan fuer die
        # Person "Nico". Erst nach exakt und Teilwort, damit die Kurzform gewinnt.
        [i for i in items if i["name"].strip().lower() in gesucht],
    ):
        if len(kandidaten) == 1:
            return kandidaten[0]
        if len(kandidaten) > 1:
            raise ValueError(f"{was} '{name}' ist mehrdeutig. Vorhanden: {vorhanden}")
    raise ValueError(f"{was} '{name}' nicht gefunden. Vorhanden: {vorhanden}")


def _finde_aufgabe(name: str, datum: str = "") -> dict:
    """Wie _finde, aber gleichnamige Aufgaben ("Zahnarzt" im Mai und im Oktober) lassen
    sich ueber das Datum eines ihrer Termine auseinanderhalten."""
    aufgaben = _get("/api/aufgaben")
    try:
        return _finde(aufgaben, name, "Aufgabe")
    except ValueError as e:
        if "mehrdeutig" not in str(e):
            raise
    gesucht = name.strip().lower()
    gleich = ([a for a in aufgaben if a["name"].strip().lower() == gesucht]
              or [a for a in aufgaben if gesucht in a["name"].lower()])
    termine = _get("/api/aufgabe-termine")
    daten = {a["id"]: sorted({t["datum"] for t in termine if t["aufgabe_id"] == a["id"]}) for a in gleich}
    if datum:
        passend = [a for a in gleich if datum in daten[a["id"]]]
        if len(passend) == 1:
            return passend[0]
    liste = "; ".join(f"{a['name']} ({', '.join(daten[a['id']]) or 'ohne Termin'})" for a in gleich)
    raise ValueError(f"Aufgabe '{name}' gibt es mehrfach: {liste}. "
                     "Mit datum (ein Termin der gemeinten Aufgabe) angeben, welche gemeint ist.")


def _termin_der_aufgabe(aufgabe: dict, datum: str) -> dict:
    """Der direkte Termin einer Aufgabe an einem Tag."""
    termine = [t for t in _get("/api/aufgabe-termine") if t["aufgabe_id"] == aufgabe["id"]]
    am_tag = [t for t in termine if t["datum"] == datum]
    if len(am_tag) == 1:
        return am_tag[0]
    vorhanden = ", ".join(f"{t['datum']} {t['beginn']}".strip() for t in termine) or "keine"
    if am_tag:
        raise ValueError(f"'{aufgabe['name']}' hat am {datum} mehrere Termine ({vorhanden}).")
    raise ValueError(f"'{aufgabe['name']}' hat am {datum} keinen Termin. Termine: {vorhanden}")


@server.tool()
def personen_auflisten() -> list[dict]:
    """Alle Personen des Haushalts mit Rolle."""
    return _get("/api/personen")


@server.tool()
def person_anlegen(name: str, rolle: str = "Sonstiges") -> dict:
    """Neue Person anlegen. rolle: Elternteil, Kind oder Sonstiges."""
    return _post("/api/personen", {"name": name, "rolle": rolle})


@server.tool()
def aufgaben_auflisten() -> list[dict]:
    """Alle Aufgaben mit Ort, Prozess und Kategorie (z.B. 'Kalender-Import'), dazu ihre
    Termine (datum, uhrzeit, im_kalender, ressourcen), Zustaendige, Betroffene und bei Muell die
    Tonnen mit dem naechsten Abholtag. Gleichnamige Aufgaben unterscheiden sich ueber
    ihre Termine."""
    return _get("/api/aufgaben")


@server.tool()
def anstehende_aufgaben(tage: int = 7, person: str | None = None) -> dict:
    """Was steht in den naechsten `tage` Tagen an? Optional auf eine Person gefiltert.
    Liefert pro Termin Aufgabe, Datum, Tage bis dahin, Kontext (z.B. Tonnenart),
    belegte Ressourcen (z.B. das Auto) und zustaendige Personen sowie status: 'offen', 'erledigt' (mit erledigt_von),
    'entfaellt' oder 'ohne_rueckmeldung' (Routinen wie Muell, deren Erledigung niemand
    meldet -- dem Nutzer nicht als offen vorhalten). Kalendertermine sind automatisch aktuell. Ist kalender_fehler
    gesetzt, war Google zuletzt nicht erreichbar -- dann dem Nutzer sagen, dass
    Kalendertermine auf dem Stand von kalender_stand sind."""
    params = {"tage": tage}
    if person:
        params["person"] = person
    return _get("/api/anstehend", **params)


@server.tool()
def aufgabe_anlegen(
    name: str,
    datum: str,
    person: str | None = None,
    betrifft: str | None = None,
    ort: str = "",
    uhrzeit: str = "",
    dauer_minuten: int = 0,
    beschreibung: str = "",
    vorlaufzeit_tage: int = 1,
    bis_datum: str = "",
    ressource: str = "",
) -> dict:
    """Neue einmalige Aufgabe mit Termin anlegen.

    datum: YYYY-MM-DD, bei mehrtaegigen Terminen der erste Tag. bis_datum: letzter Tag
    eines mehrtaegigen Termins ("vom 24. bis 31.12.", "eine Woche ab dem 24." -> 30.12.),
    sonst leer. uhrzeit: HH:MM, leer lassen bei ganztaegigen Terminen.
    person: wer die Aufgabe erledigt. betrifft: um wen es geht -- bei "Max bringt
    Lena zum Hautarzt" ist person=Max und betrifft=Lena.
    ort: wo der Termin stattfindet, z.B. "Allgaeu" -- wichtig, damit erkennbar ist,
    dass jemand hinfahren muss. dauer_minuten: wie lange der Termin dauert.
    vorlaufzeit_tage: wie viele Tage vorher erinnert werden soll.
    ressource: was der Termin belegt -- ein Name ("Mini") oder eine Art ("Auto", dann nimmt
    ontoFam ein an allen Tagen freies). Ist nichts frei, wird die Aufgabe trotzdem angelegt;
    ressource_hinweis sagt dann, wer die Ressource hat -- das dem Nutzer mitteilen."""
    # Beide Personen zuerst aufloesen, damit bei einem Tippfehler nichts Halbes
    # angelegt wird.
    try:
        personen = _get("/api/personen")
        p = _finde(personen, person, "Person") if person else None
        b = _finde(personen, betrifft, "Person") if betrifft else None
    except ValueError as e:
        return {"fehler": str(e)}

    aufgabe = _post("/api/aufgaben", {"name": name, "beschreibung": beschreibung, "kategorie": "Einmalig"})
    try:
        termin = _post("/api/aufgabe-termine", {
            "aufgabe_id": aufgabe["id"], "datum": datum, "bis_datum": bis_datum, "ort": ort,
            "beginn": uhrzeit, "dauer_minuten": dauer_minuten,
        })
    except RuntimeError as e:
        # Termin abgelehnt (z.B. unlesbare Uhrzeit): die leere Aufgabe wieder
        # entfernen, sonst bleibt eine Aufgabe ohne Datum zurueck.
        _http.delete(f"{API}/api/aufgaben/{aufgabe['id']}", timeout=15)
        return {"fehler": str(e)}

    ergebnis = {"aufgabe": name, "aufgabe_id": aufgabe["id"], "datum": termin["datum"],
                **({"bis_datum": termin["bis_datum"]} if termin.get("bis_datum") else {}),
                "uhrzeit": termin["beginn"], "ort": termin["ort"],
                "dauer_minuten": termin["dauer_minuten"]}
    if termin.get("im_kalender"):
        # Der Eintrag selbst folgt ein paar Sekunden spaeter im Hintergrund.
        ergebnis["im_kalender"] = termin["im_kalender"]
    if p:
        _post("/api/zustaendigkeiten", {
            "person_id": p["id"], "aufgabe_id": aufgabe["id"], "vorlaufzeit_tage": vorlaufzeit_tage,
        })
        ergebnis["erledigt_von"] = p["name"]
        ergebnis["vorlaufzeit_tage"] = vorlaufzeit_tage
    if b:
        _post("/api/betrifft", {"aufgabe_id": aufgabe["id"], "person_id": b["id"]})
        ergebnis["betrifft"] = b["name"]
    if ressource:
        belegung = _belegen(termin["termin_id"], ressource)
        if belegung.get("fehler"):
            # Den Termin gibt es trotzdem -- nur die Ressource nicht.
            ergebnis["ressource_hinweis"] = belegung["fehler"]
            for feld in ("konflikte", "frei"):
                if belegung.get(feld):
                    ergebnis[feld] = belegung[feld]
        else:
            ergebnis["ressource"] = belegung["ressource"]
    return ergebnis


@server.tool()
def betroffene_person_setzen(aufgabe: str, person: str, datum: str = "") -> dict:
    """Festhalten, um wen es bei einer bestehenden Aufgabe geht (BETRIFFT).
    Unterscheidet sich von zustaendigkeit_setzen: das ist, wer die Aufgabe erledigt.
    datum: nur noetig, wenn es mehrere Aufgaben mit dem Namen gibt -- ein Termin der gemeinten."""
    try:
        a = _finde_aufgabe(aufgabe, datum)
        p = _finde(_get("/api/personen"), person, "Person")
    except ValueError as e:
        return {"fehler": str(e)}
    _post("/api/betrifft", {"aufgabe_id": a["id"], "person_id": p["id"]})
    return {"aufgabe": a["name"], "betrifft": p["name"]}


@server.tool()
def stundenplan_abfragen(person: str | None = None, wochentag: str | None = None) -> list[dict]:
    """Stundenplan einer Person (oder aller), optional auf einen Wochentag gefiltert.
    Liefert Wochentag, Stundennummer, Fach, Raum und Uhrzeiten."""
    stunden = _get("/api/schulstunden", **({"person": person} if person else {}))
    if wochentag:
        gesucht = wochentag.strip().lower()
        stunden = [s for s in stunden if s["wochentag"].lower() == gesucht]
    return stunden


class Schulstunde(BaseModel):
    """Eine belegte Zelle im Stundenplan-Raster."""

    wochentag: str = Field(description="Montag bis Sonntag, ausgeschrieben")
    stunde: int = Field(description="Stundennummer aus dem Raster (1, 2, 3 ...). "
                                    "0 fuer Eintraege ohne Nummer, z.B. Betreuung")
    fach: str = Field(description="Fach wie im Plan; eindeutige Kuerzel ausschreiben "
                                  "(D -> Deutsch, M -> Mathematik)")
    raum: str = Field(default="", description="Raum wie im Plan")
    lehrer: str = Field(default="", description="Lehrkraft oder Kuerzel wie im Plan")
    beginn: str = Field(default="", description="Beginn HH:MM aus dem Zeitraster")
    ende: str = Field(default="", description="Ende HH:MM aus dem Zeitraster")
    woche: str = Field(default="", description="Leer = jede Woche. 'A' oder 'B' nur bei "
                                               "zweiwoechigem Rhythmus")


@server.tool()
def stundenplan_setzen(
    person: str,
    stunden: list[Schulstunde],
    quelle: str = "",
    dokument_titel: str = "",
    dokument_text: str = "",
) -> dict:
    """Kompletten Stundenplan einer Person setzen, z.B. aus einem hochgeladenen PDF.
    ERSETZT den bisherigen Plan dieser Person vollstaendig.

    Vorgehen bei einem Stundenplan (PDF oder Foto):
    1. Person bestimmen -- steht meist im Kopf des Plans, sonst nachfragen.
       Langformen werden erkannt ('Nicolas' findet 'Nico').
    2. Jede belegte Zelle des Rasters ist ein Eintrag. Doppelstunden sind zwei
       Eintraege mit aufeinanderfolgender Stundennummer. Pausen weglassen,
       Nachmittagsbetreuung und AGs mit aufnehmen.
    3. Uhrzeiten aus dem Zeitraster (meist die linke Spalte) jeder Stunde zuordnen.
    4. Bei A/B-Wochen das Feld woche setzen; was jede Woche stattfindet, bleibt leer.
    5. VOR dem Aufruf dem Nutzer die erkannte Woche als kompakte Tabelle zeigen und
       bestaetigen lassen -- Lesefehler lassen sich so noch korrigieren.

    quelle: Dateiname, z.B. 'Stundenplan Nico 7b.pdf'.
    dokument_text: alles vom Plan, das nicht in die Felder passt -- Schule, Klasse,
    Schuljahr/Halbjahr, Klassenlehrer, Hinweise. Wird als Dokument an die Person
    gehaengt und bleibt spaeter nachlesbar.

    Alles wird geprueft, bevor etwas gespeichert wird. Bei Problemen kommt
    {"fehler": [...]} mit allen Problemen auf einmal zurueck und nichts wurde
    geschrieben: korrigieren und erneut senden. Bei Erfolg kommt pro Tag die Zahl
    der Stunden und die Uhrzeit von erster bis letzter Stunde zurueck."""
    try:
        p = _finde(_get("/api/personen"), person, "Person")
    except ValueError as e:
        return {"fehler": str(e)}

    r = _http.put(f"{API}/api/stundenplan/{p['id']}", json={
        "stunden": [s.model_dump() for s in stunden],
        "quelle": quelle,
        "dokument": {"titel": dokument_titel, "text": dokument_text},
    }, timeout=60)
    daten = r.json()
    if not r.ok:
        return {"fehler": daten.get("fehler") or daten.get("error")}
    return daten


@server.tool()
def stundenplan_eintragen(
    person: str,
    wochentag: str,
    stunde: int,
    fach: str,
    raum: str = "",
    lehrer: str = "",
    beginn: str = "",
    ende: str = "",
    woche: str = "",
) -> dict:
    """Eine einzelne Schulstunde nachtragen -- fuer Korrekturen. Einen ganzen Plan
    mit stundenplan_setzen uebernehmen.
    wochentag: Montag bis Sonntag. stunde: Stundennummer (1, 2, 3 ...).
    beginn/ende als HH:MM. woche: leer = jede Woche, sonst 'A' oder 'B'."""
    try:
        p = _finde(_get("/api/personen"), person, "Person")
        return _post("/api/schulstunden", {
            "person_id": p["id"], "wochentag": wochentag, "stunde": stunde,
            "fach": fach, "raum": raum, "lehrer": lehrer,
            "beginn": beginn, "ende": ende, "woche": woche,
        })
    except (ValueError, RuntimeError) as e:
        return {"fehler": str(e)}


@server.tool()
def stundenplan_loeschen(person: str) -> dict:
    """Den kompletten Stundenplan einer Person loeschen -- z.B. beim Halbjahreswechsel,
    bevor der neue eingetragen wird."""
    try:
        p = _finde(_get("/api/personen"), person, "Person")
    except ValueError as e:
        return {"fehler": str(e)}
    r = _http.delete(f"{API}/api/schulstunden/person/{p['id']}", timeout=15)
    r.raise_for_status()
    return {"person": p["name"], **r.json()}


@server.tool()
def tonnentermine_setzen(tonne: str, termine: list[str], farbe: str = "",
                         aufgabe: str = "Müll rausbringen") -> dict:
    """Abholtermine EINER Tonne uebernehmen (Restmuell, Biotonne, Gelber Sack, Papier ...),
    z.B. aus einem Abfallkalender (PDF, Foto) oder aus einer Regel wie "alle 2 Wochen
    montags ab 13.10.". Fuer jede Tonne ein eigener Aufruf.

    termine: alle Abholtage als ISO-Datum (YYYY-MM-DD). Bei einer Regel die Tage selbst
    ausrechnen; bekannte Verschiebungen wegen Feiertagen beruecksichtigen.
    farbe: Farbe der Tonne, z.B. "schwarz" -- hilft beim Wiedererkennen.

    Die Tonne wird angelegt, falls es sie noch nicht gibt, und mit der Aufgabe (Standard
    "Muell rausbringen") verknuepft. Im Zeitraum vom ersten bis zum letzten Tag ersetzt
    die Liste die bisherigen Termine dieser Tonne; davor und danach bleibt alles stehen,
    ebenso Erledigungen an unveraenderten Tagen. Wer rausstellt, danach mit
    zustaendigkeit_setzen festlegen (Vorlaufzeit 1 = Erinnerung am Vorabend)."""
    r = _http.put(f"{API}/api/ressourcen/termine", json={
        "tonne": tonne, "farbe": farbe, "aufgabe": aufgabe, "termine": termine}, timeout=60)
    daten = r.json()
    if not r.ok:
        return {"fehler": daten.get("error")}
    return daten


@server.tool()
def rueckmeldung_setzen(aufgabe: str, an: bool) -> dict:
    """Festlegen, ob fuer eine Aufgabe festgehalten wird, ob sie erledigt wurde.

    an=False fuer Routinen, bei denen niemand zurueckmeldet ("beim Muell brauchen wir
    keine Rueckmeldung"): ihre Termine sind dann weder 'offen' noch 'verpasst', sondern
    'ohne_rueckmeldung'. Erinnerungen kommen trotzdem. Muell-Aufgaben aus
    tonnentermine_setzen sind von Anfang an ohne Rueckmeldung. an=True schaltet das
    Verfolgen wieder ein."""
    try:
        a = _finde(_get("/api/aufgaben"), aufgabe, "Aufgabe")
    except ValueError as e:
        return {"fehler": str(e)}
    r = _http.put(f"{API}/api/aufgaben/{a['id']}/rueckmeldung", json={"an": an}, timeout=15)
    daten = r.json()
    if not r.ok:
        return {"fehler": daten.get("error")}
    return daten


@server.tool()
def in_kalender_eintragen(aufgabe: str, datum: str = "", erneut: bool = False) -> dict:
    """Kuenftige Termine einer Aufgabe in den Familienkalender (Google, ueber Home
    Assistant) eintragen.

    Neue Termine kommen in der Regel von selbst hinein (aufgabe_anlegen meldet das als
    im_kalender). Dieses Werkzeug ist fuer aeltere Aufgaben oder wenn ein Eintrag fehlt.
    datum: YYYY-MM-DD, nur dieser Termin; leer = alle kuenftigen Termine der Aufgabe.
    erneut=True legt auch Eintraege neu an, die im Kalender geloescht wurden.
    Muelltermine und Termine, die aus dem Kalender stammen, kommen nie hinein.
    Wird ein Termin in ontoFam geloescht oder geaendert, zieht ontoFam den Eintrag selbst nach."""
    return _kalender("post", aufgabe, datum, {"datum": datum, "erneut": erneut})


@server.tool()
def aus_kalender_entfernen(aufgabe: str, datum: str = "") -> dict:
    """Eintraege einer Aufgabe wieder aus dem Familienkalender nehmen ("das muss nicht in
    den Kalender"). Die Aufgabe und ihre Termine bleiben in ontoFam.
    datum: YYYY-MM-DD, nur dieser Termin; leer = alle kuenftigen."""
    return _kalender("delete", aufgabe, datum, {"datum": datum})


def _kalender(methode: str, aufgabe: str, datum: str, body: dict) -> dict:
    try:
        a = _finde_aufgabe(aufgabe, datum)
    except ValueError as e:
        return {"fehler": str(e)}
    r = _http.request(methode, f"{API}/api/aufgaben/{a['id']}/kalender", json=body, timeout=120)
    daten = r.json()
    if not r.ok:
        return {**{k: v for k, v in daten.items() if k != "error"}, "fehler": daten.get("error")}
    return daten


@server.tool()
def termin_verschieben(
    aufgabe: str,
    datum: str,
    neues_datum: str = "",
    uhrzeit: str | None = None,
    dauer_minuten: int | None = None,
    ort: str | None = None,
    neues_bis_datum: str | None = None,
) -> dict:
    """Einen bestehenden Termin verschieben oder aendern ("der Zahnarzt ist jetzt am 24.
    statt am 28."). KEINE neue Aufgabe anlegen, wenn sich nur der Termin aendert.

    datum: bisheriges Datum des Termins (YYYY-MM-DD) -- damit ist auch klar, welche von
    mehreren gleichnamigen Aufgaben gemeint ist. neues_datum: leer = Tag bleibt; bei einem
    mehrtaegigen Termin wandert das Ende mit, die Dauer bleibt. neues_bis_datum: letzter
    Tag ("geht bis zum 31.12."), "" = eintaegig, weglassen = bleibt.
    uhrzeit: neue Uhrzeit HH:MM, "" = ganztaegig, weglassen = bleibt. dauer_minuten und
    ort: weglassen = bleibt. Der Eintrag im Familienkalender wird automatisch ersetzt.
    Belegte Ressourcen (das Auto) ziehen mit; ist eine am neuen Tag schon vergeben, sagt
    ressourcen_hinweis, wer sie hat -- dem Nutzer mitteilen.
    Termine aus dem Google-Kalender (Kalender-Import) dort verschieben, nicht hier."""
    try:
        a = _finde_aufgabe(aufgabe, datum)
        t = _termin_der_aufgabe(a, datum)
    except ValueError as e:
        return {"fehler": str(e)}
    body = {k: v for k, v in (("datum", neues_datum or None), ("bis_datum", neues_bis_datum),
                              ("beginn", uhrzeit), ("dauer_minuten", dauer_minuten), ("ort", ort))
            if v is not None}
    if not body:
        return {"fehler": "Nichts zu aendern: neues_datum, neues_bis_datum, uhrzeit, dauer_minuten "
                          "oder ort angeben."}
    r = _http.put(f"{API}/api/aufgabe-termine/{t['termin_id']}", json=body, timeout=30)
    daten = r.json()
    return daten if r.ok else {"fehler": daten.get("error")}


@server.tool()
def termin_loeschen(aufgabe: str, datum: str) -> dict:
    """Einen einzelnen Termin einer Aufgabe loeschen ("der Termin am 28.12. faellt weg").
    Der Eintrag im Familienkalender verschwindet mit. Bleibt eine einmalige Aufgabe
    danach ohne Termin zurueck, wird sie mitgeloescht.
    Termine aus dem Google-Kalender (Kalender-Import) dort loeschen, nicht hier."""
    try:
        a = _finde_aufgabe(aufgabe, datum)
        if a.get("kategorie") == "Kalender-Import":
            return {"fehler": f"'{a['name']}' stammt aus dem Google-Kalender. Bitte dort loeschen."}
        t = _termin_der_aufgabe(a, datum)
    except ValueError as e:
        return {"fehler": str(e)}
    _http.delete(f"{API}/api/aufgabe-termine/{t['termin_id']}", timeout=30).raise_for_status()
    ergebnis = {"aufgabe": a["name"], "geloescht": {"datum": t["datum"], "uhrzeit": t["beginn"]}}
    uebrig = [x for x in _get("/api/aufgabe-termine") if x["aufgabe_id"] == a["id"]]
    if not uebrig and a.get("kategorie") == "Einmalig":
        _http.delete(f"{API}/api/aufgaben/{a['id']}", timeout=30).raise_for_status()
        ergebnis["aufgabe_geloescht"] = True
    return ergebnis


@server.tool()
def aufgabe_loeschen(aufgabe: str, datum: str = "") -> dict:
    """Eine Aufgabe samt ihrer Termine, Zustaendigkeiten und Erledigungen loeschen.
    Ihre Eintraege im Familienkalender verschwinden mit. Nur auf ausdruecklichen Wunsch.
    datum: nur noetig, wenn es mehrere Aufgaben mit dem Namen gibt -- ein Termin der gemeinten.
    Fuer einen einzelnen Termin termin_loeschen nehmen. Termine aus dem Google-Kalender
    (Kalender-Import) dort loeschen, nicht hier."""
    try:
        a = _finde_aufgabe(aufgabe, datum)
    except ValueError as e:
        return {"fehler": str(e)}
    if a.get("kategorie") == "Kalender-Import":
        return {"fehler": f"'{a['name']}' stammt aus dem Google-Kalender. Bitte dort loeschen."}
    termine = sorted(t["datum"] for t in _get("/api/aufgabe-termine") if t["aufgabe_id"] == a["id"])
    _http.delete(f"{API}/api/aufgaben/{a['id']}", timeout=30).raise_for_status()
    return {"geloescht": a["name"], "termine": termine}


@server.tool()
def ressourcen_auflisten() -> list[dict]:
    """Alle Ressourcen (Autos, Anhaenger, Geraete, Muelltonnen ...) mit Art, Notiz und
    der naechsten Belegung."""
    return _get("/api/ressourcen")


@server.tool()
def ressource_anlegen(name: str, art: str = "", notiz: str = "") -> dict:
    """Neue Ressource anlegen, die Familienmitglieder fuer Termine nutzen -- z.B. ein Auto
    (name="Mini", art="Auto"), einen Anhaenger oder den Beamer.

    art: Oberbegriff, ueber den "ich brauche ein Auto" eine freie findet. Gleichartige
    Ressourcen mit derselben Schreibweise anlegen (vorher ressourcen_auflisten).
    notiz: Kennzeichen, Modell o.ae. Muelltonnen nicht hier, sondern mit tonnentermine_setzen."""
    try:
        return _post("/api/ressourcen", {"name": name, "art": art, "notiz": notiz})
    except RuntimeError as e:
        return {"fehler": str(e)}


@server.tool()
def ressource_loeschen(name: str) -> dict:
    """Eine Ressource samt ihrer Belegungen loeschen. Nur auf ausdruecklichen Wunsch."""
    try:
        r = _finde(_get("/api/ressourcen"), name, "Ressource")
    except ValueError as e:
        return {"fehler": str(e)}
    _http.delete(f"{API}/api/ressourcen/{r['id']}", timeout=15).raise_for_status()
    return {"geloescht": r["name"]}


def _belegen(termin_id: str, ressource: str, trotzdem: bool = False) -> dict:
    r = _http.post(f"{API}/api/aufgabe-termine/{termin_id}/ressourcen",
                   json={"ressource": ressource, "trotzdem": trotzdem}, timeout=30)
    daten = r.json()
    if not r.ok:
        return {**{k: v for k, v in daten.items() if k != "error"}, "fehler": daten.get("error")}
    return daten


@server.tool()
def ressource_belegen(aufgabe: str, datum: str, ressource: str, trotzdem: bool = False) -> dict:
    """Ein bestehender Termin nimmt eine Ressource in Anspruch ("Max nimmt fuers Allgaeu
    den Mini"). Fuer neue Termine reicht ressource bei aufgabe_anlegen.

    datum: (erster) Tag des Termins, YYYY-MM-DD. ressource: Name ("Mini") oder Art ("Auto")
    -- bei einer Art nimmt ontoFam eine, die an allen Tagen des Termins frei ist.
    Geprueft wird tagesgenau. Ist sie vergeben oder nichts frei, kommt fehler mit
    konflikte (wer sie wann wofuer hat) und frei (Alternativen gleicher Art) -- das dem
    Nutzer sagen. trotzdem=True belegt eine namentlich genannte Ressource dennoch; nur
    wenn der Nutzer das ausdruecklich will."""
    try:
        a = _finde_aufgabe(aufgabe, datum)
        t = _termin_der_aufgabe(a, datum)
    except ValueError as e:
        return {"fehler": str(e)}
    return {"aufgabe": a["name"], **_belegen(t["termin_id"], ressource, trotzdem)}


@server.tool()
def ressource_freigeben(aufgabe: str, datum: str, ressource: str) -> dict:
    """Ein Termin braucht eine Ressource nicht mehr ("Max nimmt doch nicht den Mini").
    datum: (erster) Tag des Termins."""
    try:
        a = _finde_aufgabe(aufgabe, datum)
        t = _termin_der_aufgabe(a, datum)
        r = _finde(_get("/api/ressourcen"), ressource, "Ressource")
    except ValueError as e:
        return {"fehler": str(e)}
    antwort = _http.delete(f"{API}/api/aufgabe-termine/{t['termin_id']}/ressourcen/{r['id']}", timeout=15)
    daten = antwort.json()
    return {"aufgabe": a["name"], **daten} if antwort.ok else {"fehler": daten.get("error")}


@server.tool()
def ressourcen_belegung(von: str = "", bis: str = "", art: str = "") -> dict:
    """Wer hat wann welche Ressource -- und was ist frei? ("Ist am Samstag ein Auto frei?")
    von/bis: YYYY-MM-DD, Standard heute bis in 30 Tagen; fuer einen Tag von = bis.
    art: z.B. "Auto", leer = alle. frei_im_ganzen_zeitraum: an keinem Tag des Zeitraums belegt."""
    params = {k: v for k, v in (("von", von), ("bis", bis), ("art", art)) if v}
    r = _http.get(f"{API}/api/ressourcen/belegung", params=params, timeout=15)
    daten = r.json()
    return daten if r.ok else {"fehler": daten.get("error")}


def _mit_id(pfad: str, name: str, was: str) -> dict:
    return _finde(_get(pfad), name, was)


@server.tool()
def als_erledigt_markieren(
    aufgabe: str,
    datum: str,
    person: str | None = None,
    status: str = "erledigt",
    notiz: str = "",
    ressource: str | None = None,
) -> dict:
    """Festhalten, dass eine Aufgabe an einem Termin erledigt wurde -- z.B. "Anna hat
    den Muell rausgebracht", "Rasen ist gemaeht", "Lena war beim Zahnarzt".

    datum: das Datum des TERMINS (YYYY-MM-DD), nicht zwingend heute. Beim Muell ist das
    der Abholtag -- Tonnen werden meist am Vorabend rausgestellt, "Muell ist draussen"
    am Abend meint also den Termin von morgen.
    person: wer es erledigt hat, falls bekannt (sonst weglassen, nicht raten).
    status: 'erledigt' oder 'entfaellt' (fand nicht statt, war nicht noetig).
    ressource: nur eine bestimmte Tonne; ohne Angabe gilt es fuer alle Termine der
    Aufgabe an diesem Tag.

    Hat die Aufgabe an dem Datum keinen Termin, kommen die Termine der Woche davor und
    danach zurueck (termine_in_der_naehe) -- dann den passenden waehlen und erneut
    aufrufen, im Zweifel nachfragen."""
    try:
        a = _finde_aufgabe(aufgabe, datum)
        p = _mit_id("/api/personen", person, "Person") if person else None
        r = _mit_id("/api/ressourcen", ressource, "Ressource") if ressource else None
    except ValueError as e:
        return {"fehler": str(e)}
    antwort = _http.post(f"{API}/api/erledigungen", json={
        "aufgabe_id": a["id"], "datum": datum, "status": status, "notiz": notiz,
        "person_id": p["id"] if p else "", "ressource_id": r["id"] if r else "",
    }, timeout=30)
    daten = antwort.json()
    if not antwort.ok:
        return {"fehler": daten.get("error"), **{k: v for k, v in daten.items() if k != "error"}}
    return daten


@server.tool()
def erledigung_zuruecksetzen(aufgabe: str, datum: str) -> dict:
    """Eine versehentlich festgehaltene Erledigung zuruecknehmen. Der Termin gilt danach
    wieder als offen (oder als verpasst, wenn sein Tag vorbei ist)."""
    try:
        a = _finde_aufgabe(aufgabe, datum)
    except ValueError as e:
        return {"fehler": str(e)}
    antwort = _http.delete(f"{API}/api/erledigungen",
                              json={"aufgabe_id": a["id"], "datum": datum}, timeout=30)
    return antwort.json() if antwort.ok else {"fehler": antwort.json().get("error")}


@server.tool()
def rueckblick(tage: int = 7, person: str | None = None) -> dict:
    """Was in den letzten `tage` Tagen anstand und was daraus wurde: erledigt (mit wer),
    entfaellt, verpasst oder -- fuer heute -- noch offen. 'unbekannt' heisst: der Termin
    lag vor Beginn der Erfassung, ob er erledigt wurde, weiss niemand.
    'ohne_rueckmeldung': Routine ohne Rueckmeldung (z.B. Muell) -- nicht als verpasst
    werten. Mit Zusammenfassung.
    person filtert auf alles, wofuer die Person zustaendig war, worum es bei ihr ging
    oder was sie erledigt hat."""
    params = {"tage": tage}
    if person:
        params["person"] = person
    return _get("/api/rueckblick", **params)


@server.tool()
def erinnerungen_vorschau(tage: int = 2) -> dict:
    """Welche Erinnerungen in den naechsten `tage` Tagen an wen gehen (mit Text und
    Kanal), was zuletzt gesendet wurde und wie die Zeiten eingestellt sind.
    Erinnerungen laufen automatisch: abends vor dem Termin (je nach Vorlaufzeit der
    zustaendigen Person) und bei Terminen mit Uhrzeit ein paar Stunden vorher.
    Kanal 'protokoll' heisst: noch keine Zustellung aufs Handy eingerichtet."""
    return _get("/api/erinnerungen", tage=tage)


@server.tool()
def erinnerung_testen(person: str) -> dict:
    """Einer Person eine Testnachricht schicken, um die Zustellung zu pruefen."""
    try:
        p = _mit_id("/api/personen", person, "Person")
    except ValueError as e:
        return {"fehler": str(e)}
    antwort = _http.post(f"{API}/api/erinnerungen/testen", json={"person": p["name"]}, timeout=30)
    daten = antwort.json()
    return daten if antwort.ok else {"fehler": daten.get("error"), "kanal": daten.get("kanal")}


@server.tool()
def zustaendigkeit_setzen(person: str, aufgabe: str, vorlaufzeit_tage: int = 1, datum: str = "") -> dict:
    """Eine bestehende Aufgabe einer Person zuordnen (oder die Vorlaufzeit aendern).
    Ersetzt eine bestehende Zuordnung dieses Paars.
    datum: nur noetig, wenn es mehrere Aufgaben mit dem Namen gibt -- ein Termin der gemeinten."""
    try:
        p = _finde(_get("/api/personen"), person, "Person")
        a = _finde_aufgabe(aufgabe, datum)
    except ValueError as e:
        return {"fehler": str(e)}
    _post("/api/zustaendigkeiten", {
        "person_id": p["id"], "aufgabe_id": a["id"], "vorlaufzeit_tage": vorlaufzeit_tage,
    })
    return {"person": p["name"], "aufgabe": a["name"], "vorlaufzeit_tage": vorlaufzeit_tage}


@server.tool()
def schema_beschreiben() -> str:
    """Aufbau des Graphen: Knotentypen, Kantentypen und Beispielabfragen.
    Vor der ersten freien Abfrage mit graph_abfragen einmal aufrufen."""
    return _get("/api/schema")["text"]


@server.tool()
def graph_abfragen(cypher: str) -> dict:
    """Freie, nur lesende Cypher-Abfrage auf der Ontologie -- fuer alles, wofuer es
    kein eigenes Werkzeug gibt, z.B. 'wer hat die meisten Aufgaben?' oder
    'welche Aufgaben haengen am Garten?'. Vorher schema_beschreiben aufrufen.

    Schreibende Abfragen (CREATE, DELETE, SET ...) werden abgewiesen -- zum Anlegen
    von Daten die dafuer vorgesehenen Werkzeuge benutzen. Bei einem Fehler kommt
    {"fehler": ...} zurueck: Abfrage anhand der Meldung korrigieren und erneut senden."""
    try:
        return _post("/api/query", {"cypher": cypher})
    except RuntimeError as e:
        return {"fehler": str(e)}


@server.tool()
def kalender_synchronisieren(neu_aufbauen: bool = False) -> dict:
    """Termine aus den konfigurierten Google-Kalendern (ICS) sofort abgleichen.

    Normalerweise NICHT noetig: der Server gleicht selbst ab, vor jeder Abfrage, deren
    letzter Abgleich laenger als eine Minute zurueckliegt, und sonst alle 15 Minuten.
    Nur aufrufen, wenn der Nutzer es ausdruecklich moechte.

    Es ist ein Abgleich: bestehende Aufgaben bleiben erhalten, sodass zugeordnete
    Personen und Betroffene den Sync ueberleben. Was im Kalender nicht mehr
    vorkommt, wird entfernt.

    neu_aufbauen=True wirft den gesamten Importstand weg und legt ihn neu an --
    dabei gehen alle manuellen Zuordnungen an importierten Aufgaben verloren.
    Nur benutzen, wenn der Nutzer das ausdruecklich moechte."""
    return _post("/api/kalender/sync", {"neu_aufbauen": neu_aufbauen})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--http", action="store_true", help="Streamable HTTP statt stdio")
    # Die MCP-Integration von Home Assistant kennt nur SSE.
    parser.add_argument("--sse", action="store_true", help="SSE statt stdio (Home Assistant)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    if args.sse:
        server.run(transport="sse", host=args.host, port=args.port)
    elif args.http:
        server.run(transport="streamable-http", host=args.host, port=args.port)
    else:
        server.run(transport="stdio")
