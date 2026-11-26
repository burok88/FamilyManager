"""Web-App und HTTP-API der Haushalts-Ontologie -- der einzige Prozess, der die
Kùzu-Graphdatenbank oeffnet.

Auf dem PC: `python server/app.py`, dann http://localhost:5000 (nur vom eigenen Rechner
erreichbar). Als Home-Assistant-Add-on steuern Umgebungsvariablen Pfade, Adresse und
Zugriffsschutz (siehe ha-app/start.py).
"""

import hmac
import json
import os
import signal
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

import kuzu
import requests
from flask import Flask, g, jsonify, request, send_from_directory

from export_graph import export_edges, export_nodes
from graph_query import TIMEOUT_MS, beschreibe_schema, fuehre_lesend_aus, schema_als_text
from import_calendar import (
    IMPORT_KATEGORIE,
    SOURCES_PATH,
    clear_previous_import,
    entferne_verwaiste_erledigungen,
    fetch_events,
    massgeblicher_zeitraum,
    synchronisiere,
)
from erinnerungen import (
    faellige,
    homeassistant_zugang,
    kanal_fuer,
    lade_einstellungen,
    nachricht,
    plane,
    sende,
)
import kalender_schreiben
from schema import ERLEDIGUNG_STATUS, WOCHEN, WOCHENTAGE, migriere, wochentag_nummer

# Projektordner (eine Ebene ueber server/): dort liegen Datenbank und Einstellungen,
# ausserhalb von Git. Im Container setzt start.py die Pfade per Umgebungsvariable.
PROJEKT = Path(__file__).resolve().parent.parent
# Ueberschreibbar, damit sich die App gegen eine Kopie der Datenbank testen laesst --
# und damit die Datenbank im Add-on in einem Ordner liegt, der Updates ueberlebt.
DB_PATH = Path(os.environ.get("ONTOFAM_DB", PROJEKT / "kuzu_db"))
# Kuzu reserviert sich ohne Grenze bis zu 80 % des Arbeitsspeichers als Puffer. Auf dem
# Home-Assistant-Rechner teilt es sich den Speicher mit Home Assistant. 0 = Kuzu-Standard.
PUFFER_MB = int(os.environ.get("ONTOFAM_PUFFER_MB", 0))

# Zugriffsschutz. Auf dem PC hoert der Server nur auf localhost, jede Anfrage kommt also
# vom eigenen Rechner. Im Heimnetz (Add-on) braucht jede Anfrage den Zugriffsschluessel
# -- ausser sie kommt ueber die Seitenleiste von Home Assistant, die ihre Nutzer selbst
# anmeldet und von einer festen Adresse aus weiterreicht.
SCHLUESSEL = os.environ.get("ONTOFAM_SCHLUESSEL", "")
VERTRAUTE_ADRESSEN = {"127.0.0.1", "::1",
                      *filter(None, os.environ.get("ONTOFAM_VERTRAUTE_ADRESSEN", "").split(","))}

# Kalender-Sync: bei einer Abfrage, wenn der letzte Sync laenger zurueckliegt als
# SYNC_BEI_ABFRAGE, und im Hintergrund spaetestens nach SYNC_INTERVALL.
SYNC_BEI_ABFRAGE = timedelta(seconds=float(os.environ.get("ONTOFAM_SYNC_ABFRAGE_SEKUNDEN", 60)))
SYNC_INTERVALL = timedelta(minutes=float(os.environ.get("ONTOFAM_SYNC_INTERVALL_MINUTEN", 15)))

# Seit wann Erledigungen festgehalten werden. Davor konnte es niemand -- ein Termin ohne
# Erledigung ist dort "unbekannt", nicht "verpasst". Sonst stuende beim ersten
# Rueckblick die ganze Vergangenheit als verpasst da.
ERFASSUNG_SEIT = date.fromisoformat(os.environ.get("ONTOFAM_ERFASSUNG_SEIT", "2026-09-24"))

app = Flask(__name__, static_folder="static")


# Als erster before_request-Haken registriert: ohne Schluessel kein Kalender-Sync und
# keine Schreibsperre.
@app.before_request
def _zugriff_pruefen():
    if request.remote_addr in VERTRAUTE_ADRESSEN:
        return None
    angegeben = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    if SCHLUESSEL and hmac.compare_digest(angegeben.encode(), SCHLUESSEL.encode()):
        return None
    return jsonify({"error": "Zugriffsschluessel fehlt oder ist falsch."}), 401


_db = kuzu.Database(str(DB_PATH), buffer_pool_size=PUFFER_MB * 1024 * 1024)
_conn = kuzu.Connection(_db)

# Schema bei jedem Start angleichen. Die Anweisungen in schema.py sind idempotent,
# neue Tabellen und Felder kommen also im laufenden Betrieb dazu, ohne dass jemand
# die Datenbank neu aufbauen muss.
for _neu in migriere(_conn):
    print(f"Schema erweitert: {_neu}")

# Eigene Verbindung für die freien Abfragen: die laufen in einer READ-ONLY-
# Transaktion, und Transaktionen gelten pro Verbindung. Auf _conn würde eine
# offene Lese-Transaktion die Schreibzugriffe der Oberfläche abweisen.
_read_conn = kuzu.Connection(_db)
_read_conn.set_query_timeout(TIMEOUT_MS)
_read_lock = threading.Lock()


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "modell.html")


@app.get("/api/graph")
def get_graph():
    return jsonify({"nodes": export_nodes(_conn), "edges": export_edges(_conn)})


@app.get("/api/personen")
def list_personen():
    result = _conn.execute("MATCH (p:Person) RETURN p.id, p.name, p.rolle ORDER BY p.name")
    personen = []
    while result.has_next():
        pid, name, rolle = result.get_next()
        personen.append({"id": pid, "name": name, "rolle": rolle})
    return jsonify(personen)


@app.post("/api/personen")
def create_person():
    body = request.get_json(force=True)
    name = (body.get("name") or "").strip()
    rolle = (body.get("rolle") or "").strip()

    if not name:
        return jsonify({"error": "Name darf nicht leer sein."}), 400

    pid = new_id("p")
    _conn.execute(
        "CREATE (:Person {id: $id, name: $name, rolle: $rolle})",
        {"id": pid, "name": name, "rolle": rolle},
    )

    # Neue Person automatisch dem Haushalt zuordnen, falls genau ein
    # Struktur-Knoten vom Typ "Haushalt" existiert.
    haushalt = _conn.execute(
        "MATCH (s:Struktur {typ: 'Haushalt'}) RETURN s.id"
    )
    if haushalt.has_next():
        haushalt_id = haushalt.get_next()[0]
        _conn.execute(
            """
            MATCH (p:Person {id: $pid}), (s:Struktur {id: $sid})
            CREATE (p)-[:GEHOERT_ZU]->(s)
            """,
            {"pid": pid, "sid": haushalt_id},
        )

    return jsonify({"id": pid, "name": name, "rolle": rolle}), 201


@app.delete("/api/personen/<person_id>")
def delete_person(person_id: str):
    # Schulstunden gehoeren der Person -- ein DETACH DELETE auf die Person allein
    # wuerde sie als Waisen zuruecklassen.
    _entferne_stundenplan(person_id)
    _conn.execute("MATCH (p:Person {id: $id}) DETACH DELETE p", {"id": person_id})
    return "", 204


# --- Struktur, Prozess, Ressource: gleiches Muster (Name + ein Zusatzfeld) ---


def _list_simple(label: str, extra_field: str) -> list[dict]:
    result = _conn.execute(f"MATCH (n:{label}) RETURN n.id, n.name, n.{extra_field} ORDER BY n.name")
    items = []
    while result.has_next():
        nid, name, extra = result.get_next()
        items.append({"id": nid, "name": name, extra_field: extra})
    return items


@app.get("/api/struktur")
def list_struktur():
    return jsonify(_list_simple("Struktur", "typ"))


@app.post("/api/struktur")
def create_struktur():
    body = request.get_json(force=True)
    name = (body.get("name") or "").strip()
    typ = (body.get("typ") or "").strip()
    if not name:
        return jsonify({"error": "Name darf nicht leer sein."}), 400

    sid = new_id("s")
    _conn.execute(
        "CREATE (:Struktur {id: $id, name: $name, typ: $typ})",
        {"id": sid, "name": name, "typ": typ},
    )
    return jsonify({"id": sid, "name": name, "typ": typ}), 201


@app.delete("/api/struktur/<struktur_id>")
def delete_struktur(struktur_id: str):
    _conn.execute("MATCH (s:Struktur {id: $id}) DETACH DELETE s", {"id": struktur_id})
    return "", 204


@app.get("/api/prozesse")
def list_prozesse():
    return jsonify(_list_simple("Prozess", "beschreibung"))


@app.post("/api/prozesse")
def create_prozess():
    body = request.get_json(force=True)
    name = (body.get("name") or "").strip()
    beschreibung = (body.get("beschreibung") or "").strip()
    if not name:
        return jsonify({"error": "Name darf nicht leer sein."}), 400

    prid = new_id("pr")
    _conn.execute(
        "CREATE (:Prozess {id: $id, name: $name, beschreibung: $beschreibung})",
        {"id": prid, "name": name, "beschreibung": beschreibung},
    )
    return jsonify({"id": prid, "name": name, "beschreibung": beschreibung}), 201


@app.delete("/api/prozesse/<prozess_id>")
def delete_prozess(prozess_id: str):
    _conn.execute("MATCH (pr:Prozess {id: $id}) DETACH DELETE pr", {"id": prozess_id})
    return "", 204


MUELLTONNE = "Mülltonne"


def _ressourcen_liste() -> list[dict]:
    result = _conn.execute(
        "MATCH (r:Ressource) RETURN r.id, r.name, r.art, r.notiz, r.farbe, r.kalender_code ORDER BY r.name"
    )
    items = []
    while result.has_next():
        rid, name, art, notiz, farbe, code = result.get_next()
        items.append({"id": rid, "name": name, "art": art or "", "notiz": notiz or "",
                      "farbe": farbe or "", "kalender_code": code or ""})
    return items


@app.get("/api/ressourcen")
def list_ressourcen():
    """Alle Ressourcen, jeweils mit der naechsten Belegung (falls eine ansteht)."""
    items = _ressourcen_liste()
    heute = date.today()
    naechste: dict[str, dict] = {}
    for b in _belegungen(heute, heute + timedelta(days=366)):
        naechste.setdefault(b["ressource_id"], b)
    for r in items:
        b = naechste.get(r["id"])
        r["naechste_belegung"] = {k: b[k] for k in ("aufgabe", "datum", "bis_datum", "personen")} if b else None
    return jsonify(items)


@app.post("/api/ressourcen")
def create_ressource():
    body = request.get_json(force=True)
    name = (body.get("name") or "").strip()
    art = (body.get("art") or "").strip()
    notiz = (body.get("notiz") or "").strip()
    farbe = (body.get("farbe") or "").strip()
    kalender_code = (body.get("kalender_code") or "").strip()
    if not name:
        return jsonify({"error": "Name darf nicht leer sein."}), 400
    # Ressourcen werden ueber ihren Namen angesprochen ("nimmt den Mini") -- zwei gleiche
    # Namen waeren nicht mehr auseinanderzuhalten.
    if any(r["name"].lower() == name.lower() for r in _ressourcen_liste()):
        return jsonify({"error": f"Eine Ressource '{name}' gibt es schon."}), 409

    rid = new_id("res")
    _conn.execute(
        """CREATE (:Ressource {id: $id, name: $name, art: $art, notiz: $notiz, farbe: $farbe,
                               kalender_code: $code})""",
        {"id": rid, "name": name, "art": art, "notiz": notiz, "farbe": farbe, "code": kalender_code},
    )
    return jsonify({"id": rid, "name": name, "art": art, "notiz": notiz, "farbe": farbe,
                    "kalender_code": kalender_code}), 201


@app.delete("/api/ressourcen/<ressource_id>")
def delete_ressource(ressource_id: str):
    _conn.execute("MATCH (r:Ressource {id: $id}) DETACH DELETE r", {"id": ressource_id})
    return "", 204


def _kennung(*teile: str) -> str:
    """"Restmüll", "schwarz" -> "restmuell-schwarz" -- dieselbe Form wie die Codes aus
    data/tonnenarten.json, damit Datenbanken vom PC und aus der App zusammenpassen."""
    text = "-".join(t for t in teile if t).lower()
    for alt, neu in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        text = text.replace(alt, neu)
    return "-".join(filter(None, "".join(z if z.isalnum() else " " for z in text).split()))


@app.put("/api/ressourcen/termine")
def set_ressource_termine():
    """Abholtermine einer Tonne uebernehmen -- legt Tonne und Aufgabe an, wenn noetig.

    Ein Abgleich wie beim Kalender-Sync: im Zeitraum vom ersten bis zum letzten
    uebergebenen Tag gilt genau diese Liste, ausserhalb bleibt alles stehen. Bestehende
    Termine bleiben als Knoten erhalten -- und mit ihnen festgehaltene Erledigungen.
    """
    body = request.get_json(force=True)
    tonne = (body.get("tonne") or "").strip()
    farbe = (body.get("farbe") or "").strip()
    aufgabe_name = (body.get("aufgabe") or "Müll rausbringen").strip()
    if not tonne:
        return jsonify({"error": "Name der Tonne fehlt (z.B. 'Restmüll')."}), 400
    try:
        tage = sorted({date.fromisoformat(str(d).strip()) for d in body.get("termine") or []})
    except ValueError:
        return jsonify({"error": "Termine als ISO-Datum (JJJJ-MM-TT) angeben."}), 400
    if not tage:
        return jsonify({"error": "Keine Termine angegeben."}), 400

    def schritte():
        gefunden = _conn.execute(
            "MATCH (r:Ressource) WHERE lower(r.name) = lower($name) RETURN r.id, r.name",
            {"name": tonne})
        if gefunden.has_next():
            (rid, name), tonne_neu = gefunden.get_next(), False
        else:
            rid, name, tonne_neu = _kennung(tonne, farbe) or new_id("res"), tonne, True
            _conn.execute(
                """CREATE (:Ressource {id: $id, name: $name, farbe: $farbe, kalender_code: '',
                                       art: $art})""",
                {"id": rid, "name": tonne, "farbe": farbe, "art": MUELLTONNE})

        gefunden = _conn.execute(
            "MATCH (a:Aufgabe) WHERE lower(a.name) = lower($name) RETURN a.id, a.name",
            {"name": aufgabe_name})
        if gefunden.has_next():
            aid, aname = gefunden.get_next()
        else:
            aid, aname = new_id("a"), aufgabe_name
            _conn.execute(
                """CREATE (:Aufgabe {id: $id, name: $name, kategorie: 'Haushalt',
                                     beschreibung: 'Tonne an den Straßenrand stellen',
                                     rueckmeldung: false})""",
                {"id": aid, "name": aname})
        _conn.execute(
            """MATCH (a:Aufgabe {id: $aid}), (r:Ressource {id: $rid})
               WHERE NOT EXISTS { MATCH (a)-[:BEZIEHT_SICH_AUF]->(r) }
               CREATE (a)-[:BEZIEHT_SICH_AUF]->(r)""",
            {"aid": aid, "rid": rid})

        ist = {}
        ergebnis = _conn.execute(
            "MATCH (:Ressource {id: $rid})-[:RESSOURCE_HAT_TERMIN]->(t:Termin) RETURN t.id, t.datum",
            {"rid": rid})
        while ergebnis.has_next():
            tid, tag = ergebnis.get_next()
            ist[tag] = tid
        von, bis = tage[0], tage[-1]
        entfernt = [tid for tag, tid in ist.items() if von <= tag <= bis and tag not in tage]
        for tid in entfernt:
            _conn.execute("MATCH (t:Termin {id: $id}) DETACH DELETE t", {"id": tid})
        neu = [tag for tag in tage if tag not in ist]
        for tag in neu:
            tid = f"termin-{rid}-{tag.isoformat()}"
            _conn.execute(
                """CREATE (:Termin {id: $id, datum: $datum, ort: '', beginn: '', dauer_minuten: 0})""",
                {"id": tid, "datum": tag})
            _conn.execute(
                """MATCH (r:Ressource {id: $rid}), (t:Termin {id: $tid})
                   CREATE (r)-[:RESSOURCE_HAT_TERMIN]->(t)""",
                {"rid": rid, "tid": tid})
        entferne_verwaiste_erledigungen(_conn)
        return {"tonne": name, "ressource_id": rid, "tonne_neu_angelegt": tonne_neu,
                "aufgabe": aname, "zeitraum": [von.isoformat(), bis.isoformat()],
                "neu": len(neu), "entfernt": len(entfernt), "unveraendert": len(tage) - len(neu)}

    return jsonify(_in_transaktion(schritte))


# --- Aufgabe: kann direkt bei Anlage mit Struktur (Ort) und Prozess verknüpft werden ---


@app.get("/api/aufgaben")
def list_aufgaben():
    result = _conn.execute(
        """
        MATCH (a:Aufgabe)
        OPTIONAL MATCH (a)-[:AUFGABE_AN_ORT]->(s:Struktur)
        OPTIONAL MATCH (a)-[tv:TEIL_VON]->(pr:Prozess)
        RETURN a.id, a.name, a.beschreibung, a.kategorie, s.name, pr.name, tv.reihenfolge,
               a.rueckmeldung
        ORDER BY a.name
        """
    )
    items = []
    while result.has_next():
        aid, name, beschreibung, kategorie, ort, prozess, reihenfolge, rueckmeldung = result.get_next()
        items.append(
            {
                "id": aid,
                "name": name,
                "beschreibung": beschreibung,
                "kategorie": kategorie,
                "ort": ort,
                "prozess": prozess,
                "reihenfolge": reihenfolge,
                "rueckmeldung": rueckmeldung is not False,
                "termine": [],
                "zustaendig": [],
                "betrifft": [],
                "tonnen": [],
            }
        )
    _aufgaben_details({a["id"]: a for a in items})
    return jsonify(items)


def _aufgaben_details(nach_id: dict[str, dict]) -> None:
    """Termine und Personen je Aufgabe -- damit zwei gleichnamige Aufgaben ("Zahnarzt")
    in der Liste und fuer eine KI unterscheidbar sind. Je eine Abfrage statt einer grossen
    mit OPTIONAL MATCH: die wuerde Termine und Personen zu einem Kreuzprodukt vermehren."""
    def zeilen(cypher: str, params: dict | None = None):
        ergebnis = _conn.execute(cypher, params or {})
        while ergebnis.has_next():
            yield ergebnis.get_next()

    termin_nach_id: dict[str, dict] = {}
    for aid, tid, datum, bis_datum, beginn, im_kalender in zeilen(
            """MATCH (a:Aufgabe)-[:AUFGABE_HAT_TERMIN]->(t:Termin)
               RETURN a.id, t.id, t.datum, t.bis_datum, t.beginn, t.im_kalender
               ORDER BY t.datum, t.beginn"""):
        termin_nach_id[tid] = {"termin_id": tid, "datum": datum.isoformat(),
                               "bis_datum": bis_datum.isoformat() if bis_datum else "",
                               "uhrzeit": beginn or "", "im_kalender": bool(im_kalender), "ressourcen": []}
        nach_id[aid]["termine"].append(termin_nach_id[tid])
    for tid, ressource in zeilen("MATCH (t:Termin)-[:BELEGT]->(r:Ressource) RETURN t.id, r.name ORDER BY r.name"):
        if tid in termin_nach_id:
            termin_nach_id[tid]["ressourcen"].append(ressource)
    for aid, person in zeilen("MATCH (p:Person)-[:VERANTWORTLICH_FUER]->(a:Aufgabe) RETURN a.id, p.name ORDER BY p.name"):
        nach_id[aid]["zustaendig"].append(person)
    for aid, person in zeilen("MATCH (a:Aufgabe)-[:BETRIFFT]->(p:Person) RETURN a.id, p.name ORDER BY p.name"):
        nach_id[aid]["betrifft"].append(person)
    # Muell: die Termine haengen an der Tonne -- nur der naechste und wie viele noch kommen.
    for aid, tonne, naechster, anzahl in zeilen(
            """MATCH (a:Aufgabe)-[:BEZIEHT_SICH_AUF]->(r:Ressource)
               OPTIONAL MATCH (r)-[:RESSOURCE_HAT_TERMIN]->(t:Termin) WHERE t.datum >= $heute
               RETURN a.id, r.name, min(t.datum), count(t) ORDER BY r.name""", {"heute": date.today()}):
        nach_id[aid]["tonnen"].append({"tonne": tonne, "naechster": naechster.isoformat() if naechster else None,
                                       "kommende": anzahl})


@app.put("/api/aufgaben/<aufgabe_id>/rueckmeldung")
def set_rueckmeldung(aufgabe_id: str):
    """Ob fuer diese Aufgabe festgehalten wird, ob sie erledigt ist (offen/verpasst)."""
    an = (request.get_json(force=True) or {}).get("an")
    if not isinstance(an, bool):
        return jsonify({"error": "'an' muss true oder false sein."}), 400
    ergebnis = _conn.execute(
        "MATCH (a:Aufgabe {id: $id}) SET a.rueckmeldung = $an RETURN a.name",
        {"id": aufgabe_id, "an": an})
    if not ergebnis.has_next():
        return jsonify({"error": "Aufgabe nicht gefunden."}), 404
    return jsonify({"aufgabe": ergebnis.get_next()[0], "rueckmeldung": an})


# --- Familienkalender (Google, ueber Home Assistant) ---
# Termin.im_kalender ist der Wunsch: in welchen Kalender der Termin gehoert, leer = in
# keinen. Termin.kalender_stand ist der Fingerabdruck dessen, was zuletzt eingetragen
# wurde. Den Kalender selbst bringt kalender_eintraege_abgleichen auf diesen Stand --
# im Hintergrund nach jeder Aenderung, damit eine Anfrage nicht auf Google warten muss.

_kalender_wecker = threading.Event()
_kalender_schreib_zustand: dict = {"letzter_lauf": None, "letzter_fehler": None, "ergebnis": None}
# So weit voraus sucht der Abgleich nach eigenen Eintraegen, die weg muessen.
KALENDER_FENSTER = timedelta(days=400)


def _kalender_ziel(einstellungen: dict | None = None) -> tuple[dict | None, str]:
    einstellungen = einstellungen or lade_einstellungen()
    return homeassistant_zugang(einstellungen), (einstellungen.get("kalender_schreiben") or "").strip()


# Welche Kalender Home Assistant kennt, kurz zwischengespeichert: nicht jeder neue Termin
# soll dafuer bei Home Assistant nachfragen.
_bekannte_kalender: dict = {"zeit": None, "liste": []}
KALENDER_LISTE_GUELTIG = timedelta(minutes=5)


def _kalender_in_ha(ha: dict, frisch: bool = False) -> list[dict]:
    """Wirft, wenn Home Assistant nicht antwortet."""
    jetzt = datetime.now()
    if frisch or not _bekannte_kalender["zeit"] or jetzt - _bekannte_kalender["zeit"] > KALENDER_LISTE_GUELTIG:
        _bekannte_kalender.update(zeit=jetzt, liste=kalender_schreiben.kalender_liste(ha))
    return _bekannte_kalender["liste"]


def _unbekannter_kalender(ha: dict, ziel: str, frisch: bool = False) -> str | None:
    """Meldung, wenn es den Kalender in Home Assistant nicht gibt (z.B. vertippt).
    None, wenn es ihn gibt -- oder Home Assistant gerade nicht antwortet: dann zeigt der
    naechste Abgleich, was los ist."""
    try:
        liste = _kalender_in_ha(ha, frisch)
    except Exception:
        return None
    if any(k["entity_id"] == ziel for k in liste):
        return None
    vorhanden = ", ".join(f"{k['entity_id']} ({k['name']})" for k in liste) or "keine"
    return (f"Kalender '{ziel}' gibt es in Home Assistant nicht (Option 'kalender_schreiben'). "
            f"Vorhanden: {vorhanden}")


def _kalender_nicht_eingerichtet(ha: dict | None, ziel: str):
    """Antwort mit Hinweis, was fehlt -- oder None, wenn alles da ist."""
    if not ha:
        return jsonify({"error": "Keine Verbindung zu Home Assistant eingerichtet."}), 400
    if ziel:
        grund = _unbekannter_kalender(ha, ziel, frisch=True)
        return (jsonify({"error": grund}), 400) if grund else None
    try:
        vorhanden = ", ".join(f"{k['entity_id']} ({k['name']})"
                              for k in kalender_schreiben.kalender_liste(ha)) or "keine"
    except Exception as fehler:
        vorhanden = kalender_schreiben.fehlertext(fehler)
    return jsonify({"error": "Kein Kalender zum Eintragen festgelegt (Option "
                             f"'kalender_schreiben'). Kalender in Home Assistant: {vorhanden}"}), 400


def _nicht_fuer_kalender(aufgabe_id: str) -> str | None:
    """Warum die Aufgabe nicht in den Familienkalender gehoert -- sonst None."""
    zeile = _conn.execute(
        """MATCH (a:Aufgabe {id: $id})
           OPTIONAL MATCH (a)-[:BEZIEHT_SICH_AUF]->(r:Ressource)
           WHERE r.art = $muell OR EXISTS { MATCH (r)-[:RESSOURCE_HAT_TERMIN]->(:Termin) }
           RETURN a.name, a.kategorie, r.name LIMIT 1""", {"id": aufgabe_id, "muell": MUELLTONNE})
    if not zeile.has_next():
        return "Aufgabe nicht gefunden."
    name, kategorie, ressource = zeile.get_next()
    if kategorie == IMPORT_KATEGORIE:
        return f"'{name}' stammt aus dem Kalender und steht dort schon."
    if ressource:
        # Muelltermine haengen an der Tonne und wuerden den Kalender fluten.
        return f"Die Termine von '{name}' gehören zu '{ressource}' und kommen nicht in den Familienkalender."
    return None


def _automatisch_in(aufgabe_id: str) -> str:
    """Kalender, in den ein neuer Termin dieser Aufgabe von selbst kommt, sonst ''."""
    einstellungen = lade_einstellungen()
    ha, ziel = _kalender_ziel(einstellungen)
    if not (ha and ziel and einstellungen.get("kalender_automatisch")):
        return ""
    # Vertippter Kalender: nicht vormerken -- der Abgleich meldet den Fehler.
    if _nicht_fuer_kalender(aufgabe_id) or _unbekannter_kalender(ha, ziel):
        return ""
    return ziel


def _gewuenschte_eintraege(ziel: str, heute: date) -> dict[str, dict]:
    ergebnis = _conn.execute(
        """MATCH (a:Aufgabe)-[:AUFGABE_HAT_TERMIN]->(t:Termin)
           WHERE t.im_kalender = $ziel AND t.datum >= $heute
           OPTIONAL MATCH (p:Person)-[:VERANTWORTLICH_FUER]->(a)
           OPTIONAL MATCH (a)-[:BETRIFFT]->(b:Person)
           RETURN t.id, a.name, a.beschreibung, t.datum, t.bis_datum, t.beginn, t.dauer_minuten,
                  t.ort, t.kalender_stand, p.name, b.name""",
        {"ziel": ziel, "heute": heute})
    eintraege: dict[str, dict] = {}
    while ergebnis.has_next():
        tid, name, beschreibung, datum, bis_datum, beginn, dauer, ort, stand, person, betroffen = \
            ergebnis.get_next()
        eintrag = eintraege.setdefault(tid, {
            "termin_id": tid, "aufgabe": name, "beschreibung": beschreibung or "",
            "datum": datum.isoformat(), "bis_datum": bis_datum.isoformat() if bis_datum else "",
            "beginn": beginn or "", "dauer_minuten": dauer or 0,
            "ort": ort or "", "stand": stand or "", "personen": [], "betroffene": []})
        # Die OPTIONAL MATCH erzeugen ein Kreuzprodukt -- jeden Namen nur einmal.
        for name_, liste in ((person, "personen"), (betroffen, "betroffene")):
            if name_ and name_ not in eintrag[liste]:
                eintrag[liste].append(name_)
    ergebnis = _conn.execute(
        """MATCH (t:Termin)-[:BELEGT]->(r:Ressource)
           WHERE t.im_kalender = $ziel AND t.datum >= $heute RETURN t.id, r.name""",
        {"ziel": ziel, "heute": heute})
    while ergebnis.has_next():
        tid, ressource = ergebnis.get_next()
        if tid in eintraege:
            eintraege[tid].setdefault("ressourcen", []).append(ressource)
    for eintrag in eintraege.values():
        # Sortiert, sonst aendert sich der Fingerabdruck mit der Reihenfolge der Abfrage.
        eintrag["personen"].sort()
        eintrag["betroffene"].sort()
        if "ressourcen" in eintrag:
            eintrag["ressourcen"].sort()
    return eintraege


def kalender_eintraege_abgleichen() -> dict:
    """Bringt den Familienkalender auf den Stand von ontoFam -- nur kuenftige Termine,
    nur eigene (markierte) Eintraege:

      gewuenscht, nie eingetragen       -> anlegen. Gibt es schon einen markierten
                                           Eintrag (etwa nach einem Absturz), wird er
                                           uebernommen statt verdoppelt.
      gewuenscht, in ontoFam geaendert  -> alten Eintrag loeschen, neuen anlegen
      gewuenscht, unveraendert          -> nichts. Auch nicht, wenn der Eintrag fehlt:
                                           dann hat ihn jemand im Kalender geloescht.
      nicht mehr gewuenscht (Termin geloescht, verschoben, ausgetragen) -> loeschen
    """
    ha, ziel = _kalender_ziel()
    if not ha or not ziel:
        return {"aktiv": False}
    heute = date.today()
    ergebnis = {"aktiv": True, "kalender": ziel, "angelegt": 0, "ersetzt": 0,
                "uebernommen": 0, "geloescht": 0, "umgehaengt": 0, "fehler": []}
    try:
        bekannt = {k["entity_id"] for k in _kalender_in_ha(ha, frisch=True)}
    except Exception as fehler:
        ergebnis["fehler"].append(kalender_schreiben.fehlertext(fehler))
        return _kalender_ergebnis(ergebnis)
    grund = _unbekannter_kalender(ha, ziel)
    if grund:
        ergebnis["fehler"].append(grund)
        return _kalender_ergebnis(ergebnis)
    loeschbar: list[bool] = []

    def loesche(uids: list[str]) -> None:
        if not loeschbar:
            loeschbar.append(kalender_schreiben.kann_loeschen(ha, ziel))
        if not loeschbar[0]:
            raise RuntimeError(f"{ziel} erlaubt Home Assistant kein Loeschen (Schreibzugriff "
                               "in der Integration 'Google Calendar' pruefen)")
        for uid in uids:
            kalender_schreiben.loesche(ha, ziel, uid)

    # Unter der Schreibsperre: sonst koennte ein Termin mitten im Abgleich verschwinden.
    with _schreib_lock:
        ergebnis["umgehaengt"] = _vormerkungen_umhaengen(ziel, bekannt, heute)
        gewuenscht = _gewuenschte_eintraege(ziel, heute)
        bis = max([date.fromisoformat(e["datum"]) for e in gewuenscht.values()]
                  + [heute + KALENDER_FENSTER]) + timedelta(days=1)
        try:
            vorhanden = kalender_schreiben.eigene_eintraege(ha, ziel, heute, bis)
        except Exception as fehler:
            ergebnis["fehler"].append(kalender_schreiben.fehlertext(fehler))
            return _kalender_ergebnis(ergebnis)

        for termin_id, eintrag in gewuenscht.items():
            felder = kalender_schreiben.ereignis(eintrag)
            stand = kalender_schreiben.fingerabdruck(felder)
            uids = vorhanden.get(termin_id, [])
            try:
                if uids[1:] and (eintrag["stand"] == stand or not eintrag["stand"]):
                    loesche(uids[1:])  # doppelt eingetragen: einen behalten
                if eintrag["stand"] == stand:
                    continue
                if not eintrag["stand"] and uids:
                    ergebnis["uebernommen"] += 1
                else:
                    if uids:
                        loesche(uids)
                    kalender_schreiben.trage_ein(ha, ziel, felder)
                    ergebnis["ersetzt" if eintrag["stand"] else "angelegt"] += 1
                _conn.execute("MATCH (t:Termin {id: $id}) SET t.kalender_stand = $stand",
                              {"id": termin_id, "stand": stand})
            except Exception as fehler:
                ergebnis["fehler"].append(
                    f"{eintrag['aufgabe']} am {eintrag['datum']}: {kalender_schreiben.fehlertext(fehler)}")

        for termin_id, uids in vorhanden.items():
            if termin_id in gewuenscht:
                continue
            try:
                loesche(uids)
                ergebnis["geloescht"] += len(uids)
            except Exception as fehler:
                ergebnis["fehler"].append(
                    f"Eintrag zu {termin_id} entfernen: {kalender_schreiben.fehlertext(fehler)}")
    return _kalender_ergebnis(ergebnis)


def _vormerkungen_umhaengen(ziel: str, bekannt: set[str], heute: date) -> int:
    """Kuenftige Termine, die fuer einen Kalender vorgemerkt sind, den Home Assistant nicht
    kennt (vertippt, Integration entfernt), gehoeren in den richtigen. Vorgemerkte fuer einen
    anderen vorhandenen Kalender bleiben, wo sie sind. bekannt muss frisch von Home
    Assistant stammen -- eine leere Liste nach einem Fehler wuerde alles umhaengen."""
    ergebnis = _conn.execute(
        """MATCH (:Aufgabe)-[:AUFGABE_HAT_TERMIN]->(t:Termin)
           WHERE t.im_kalender <> '' AND t.im_kalender <> $ziel AND t.datum >= $heute
           RETURN t.id, t.im_kalender""", {"ziel": ziel, "heute": heute})
    verwaist = []
    while ergebnis.has_next():
        termin_id, alt = ergebnis.get_next()
        if alt not in bekannt:
            verwaist.append(termin_id)
    for termin_id in verwaist:
        _conn.execute("MATCH (t:Termin {id: $id}) SET t.im_kalender = $ziel, t.kalender_stand = ''",
                      {"id": termin_id, "ziel": ziel})
    return len(verwaist)


def _kalender_ergebnis(ergebnis: dict) -> dict:
    _kalender_schreib_zustand.update({
        "letzter_lauf": datetime.now(), "ergebnis": ergebnis,
        "letzter_fehler": "; ".join(ergebnis["fehler"]) or None})
    return ergebnis


def _kalender_schreib_schleife() -> None:
    """Nach jeder Aenderung und sonst alle 15 Minuten -- dann wird auch nachgeholt, was
    scheiterte, weil Home Assistant oder Google gerade nicht erreichbar war."""
    while True:
        _kalender_wecker.wait(timeout=SYNC_INTERVALL.total_seconds())
        # Eine KI legt Aufgabe, Termin und Zustaendigkeit in mehreren Anfragen an. Erst
        # eintragen, wenn ein paar Sekunden Ruhe ist -- sonst wird der Eintrag gleich
        # wieder ersetzt, weil die Zustaendigkeit nachkommt.
        while True:
            _kalender_wecker.clear()
            if not _kalender_wecker.wait(timeout=3):
                break
        try:
            ergebnis = kalender_eintraege_abgleichen()
            if ergebnis.get("fehler") or any(ergebnis.get(k) for k in ("angelegt", "ersetzt", "geloescht", "umgehaengt")):
                print(f"Familienkalender: {ergebnis}", flush=True)
        except Exception as fehler:
            _kalender_schreib_zustand["letzter_fehler"] = f"{type(fehler).__name__}: {fehler}"
            print(f"Familienkalender: Fehler {type(fehler).__name__}: {fehler}", flush=True)


def _kuenftige_termine(aufgabe_id: str, datum: str) -> list[dict]:
    bedingung = "t.datum = date($datum) AND t.datum >= $heute" if datum else "t.datum >= $heute"
    ergebnis = _conn.execute(
        f"""MATCH (a:Aufgabe {{id: $id}})-[:AUFGABE_HAT_TERMIN]->(t:Termin) WHERE {bedingung}
            RETURN t.id, t.datum, t.beginn, t.im_kalender ORDER BY t.datum, t.beginn""",
        {"id": aufgabe_id, "heute": date.today(), **({"datum": datum} if datum else {})})
    termine = []
    while ergebnis.has_next():
        tid, tag, beginn, im_kalender = ergebnis.get_next()
        termine.append({"termin_id": tid, "datum": tag.isoformat(), "uhrzeit": beginn or "",
                        "im_kalender": im_kalender or ""})
    return termine


def _kalender_auswahl(aufgabe_id: str, datum: str):
    """Gemeinsamer Anfang von Ein- und Austragen: (ziel, name, termine) oder eine Fehlerantwort."""
    ha, ziel = _kalender_ziel()
    antwort = _kalender_nicht_eingerichtet(ha, ziel)
    if antwort:
        return antwort
    grund = _nicht_fuer_kalender(aufgabe_id)
    if grund:
        return jsonify({"error": grund}), 404 if grund == "Aufgabe nicht gefunden." else 400
    name = _conn.execute("MATCH (a:Aufgabe {id: $id}) RETURN a.name", {"id": aufgabe_id}).get_next()[0]
    termine = _kuenftige_termine(aufgabe_id, datum)
    if not termine:
        wann = f"am {datum}" if datum else "ab heute"
        return jsonify({"error": f"'{name}' hat keinen Termin {wann}."}), 400
    return ziel, name, termine


@app.post("/api/aufgaben/<aufgabe_id>/kalender")
def in_kalender_eintragen(aufgabe_id: str):
    """Kuenftige Termine einer Aufgabe in den Familienkalender eintragen.

    Neue Termine kommen mit kalender_automatisch von selbst hinein; das hier ist fuer
    aeltere Aufgaben. datum: nur dieser Termin. erneut=true: auch schon eingetragene
    pruefen und fehlende Eintraege neu anlegen (z.B. wenn sie im Kalender geloescht wurden).
    """
    body = request.get_json(silent=True) or {}
    auswahl = _kalender_auswahl(aufgabe_id, (body.get("datum") or "").strip())
    if not isinstance(auswahl[0], str):
        return auswahl
    ziel, name, termine = auswahl
    erneut = body.get("erneut") is True

    eingeplant, schon_da = [], []
    for termin in termine:
        kurz = {"datum": termin["datum"], "uhrzeit": termin["uhrzeit"]}
        if termin["im_kalender"] == ziel and not erneut:
            schon_da.append(kurz)
            continue
        # Ohne Fingerabdruck legt der Abgleich an -- oder uebernimmt einen vorhandenen Eintrag.
        _conn.execute("MATCH (t:Termin {id: $id}) SET t.im_kalender = $ziel, t.kalender_stand = ''",
                      {"id": termin["termin_id"], "ziel": ziel})
        eingeplant.append(kurz)

    abgleich = kalender_eintraege_abgleichen() if eingeplant else None
    antwort = {"aufgabe": name, "kalender": ziel, "eingetragen": eingeplant,
               "schon_eingetragen": schon_da}
    if abgleich and abgleich["fehler"]:
        return jsonify({**antwort, "error": "; ".join(abgleich["fehler"])}), 502
    return jsonify(antwort)


@app.delete("/api/aufgaben/<aufgabe_id>/kalender")
def aus_kalender_entfernen(aufgabe_id: str):
    """Eintraege kuenftiger Termine wieder aus dem Familienkalender nehmen. Die Termine
    bleiben in ontoFam. datum: nur dieser Termin."""
    body = request.get_json(silent=True) or {}
    auswahl = _kalender_auswahl(aufgabe_id, (body.get("datum") or "").strip())
    if not isinstance(auswahl[0], str):
        return auswahl
    ziel, name, termine = auswahl

    ausgetragen = []
    for termin in termine:
        if termin["im_kalender"]:
            _conn.execute("MATCH (t:Termin {id: $id}) SET t.im_kalender = '', t.kalender_stand = ''",
                          {"id": termin["termin_id"]})
            ausgetragen.append({"datum": termin["datum"], "uhrzeit": termin["uhrzeit"]})
    abgleich = kalender_eintraege_abgleichen() if ausgetragen else None
    antwort = {"aufgabe": name, "kalender": ziel, "ausgetragen": ausgetragen}
    if abgleich and abgleich["fehler"]:
        return jsonify({**antwort, "error": "; ".join(abgleich["fehler"])}), 502
    return jsonify(antwort)


@app.post("/api/aufgaben")
def create_aufgabe():
    body = request.get_json(force=True)
    name = (body.get("name") or "").strip()
    beschreibung = (body.get("beschreibung") or "").strip()
    kategorie = (body.get("kategorie") or "").strip()
    struktur_id = (body.get("struktur_id") or "").strip()
    prozess_id = (body.get("prozess_id") or "").strip()
    reihenfolge = body.get("reihenfolge")

    if not name:
        return jsonify({"error": "Name darf nicht leer sein."}), 400

    aid = new_id("a")
    _conn.execute(
        """
        CREATE (:Aufgabe {id: $id, name: $name, beschreibung: $beschreibung,
                           kategorie: $kategorie})
        """,
        {"id": aid, "name": name, "beschreibung": beschreibung, "kategorie": kategorie},
    )

    if struktur_id:
        _conn.execute(
            """
            MATCH (a:Aufgabe {id: $aid}), (s:Struktur {id: $sid})
            CREATE (a)-[:AUFGABE_AN_ORT]->(s)
            """,
            {"aid": aid, "sid": struktur_id},
        )

    if prozess_id:
        _conn.execute(
            """
            MATCH (a:Aufgabe {id: $aid}), (pr:Prozess {id: $prid})
            CREATE (a)-[:TEIL_VON {reihenfolge: $reihenfolge}]->(pr)
            """,
            {"aid": aid, "prid": prozess_id, "reihenfolge": int(reihenfolge) if reihenfolge else 1},
        )

    return jsonify({"id": aid, "name": name}), 201


@app.delete("/api/aufgaben/<aufgabe_id>")
def delete_aufgabe(aufgabe_id: str):
    # Direkte Termine der Aufgabe mitloeschen (Ressource-Termine gehoeren der Ressource).
    _conn.execute(
        "MATCH (a:Aufgabe {id: $id})-[:AUFGABE_HAT_TERMIN]->(t:Termin) DETACH DELETE t",
        {"id": aufgabe_id},
    )
    _conn.execute("MATCH (a:Aufgabe {id: $id}) DETACH DELETE a", {"id": aufgabe_id})
    entferne_verwaiste_erledigungen(_conn)
    return "", 204


# --- Zuständigkeiten: Person <-> Aufgabe, mit individueller Vorlaufzeit ---


@app.get("/api/zustaendigkeiten")
def list_zustaendigkeiten():
    result = _conn.execute(
        """
        MATCH (p:Person)-[v:VERANTWORTLICH_FUER]->(a:Aufgabe)
        RETURN p.id, p.name, a.id, a.name, v.vorlaufzeit_tage
        ORDER BY p.name, a.name
        """
    )
    items = []
    while result.has_next():
        pid, pname, aid, aname, vorlauf = result.get_next()
        items.append(
            {"person_id": pid, "person": pname, "aufgabe_id": aid, "aufgabe": aname,
             "vorlaufzeit_tage": vorlauf}
        )
    return jsonify(items)


@app.post("/api/zustaendigkeiten")
def create_zustaendigkeit():
    body = request.get_json(force=True)
    person_id = (body.get("person_id") or "").strip()
    aufgabe_id = (body.get("aufgabe_id") or "").strip()
    vorlaufzeit_tage = int(body.get("vorlaufzeit_tage") or 0)

    if not person_id or not aufgabe_id:
        return jsonify({"error": "Person und Aufgabe sind erforderlich."}), 400

    # Bestehende Zuordnung für dieses Paar ersetzen (Upsert), statt Duplikate anzulegen.
    _conn.execute(
        """
        MATCH (p:Person {id: $pid})-[v:VERANTWORTLICH_FUER]->(a:Aufgabe {id: $aid})
        DELETE v
        """,
        {"pid": person_id, "aid": aufgabe_id},
    )
    _conn.execute(
        """
        MATCH (p:Person {id: $pid}), (a:Aufgabe {id: $aid})
        CREATE (p)-[:VERANTWORTLICH_FUER {vorlaufzeit_tage: $vorlauf}]->(a)
        """,
        {"pid": person_id, "aid": aufgabe_id, "vorlauf": vorlaufzeit_tage},
    )
    return jsonify({"person_id": person_id, "aufgabe_id": aufgabe_id,
                     "vorlaufzeit_tage": vorlaufzeit_tage}), 201


@app.delete("/api/zustaendigkeiten/<person_id>/<aufgabe_id>")
def delete_zustaendigkeit(person_id: str, aufgabe_id: str):
    _conn.execute(
        """
        MATCH (p:Person {id: $pid})-[v:VERANTWORTLICH_FUER]->(a:Aufgabe {id: $aid})
        DELETE v
        """,
        {"pid": person_id, "aid": aufgabe_id},
    )
    return "", 204


# --- Aufgabe <-> Ressource (z.B. "Müll rausbringen" bezieht sich auf "Gelber Sack") ---


@app.get("/api/aufgabe-ressource")
def list_aufgabe_ressource():
    result = _conn.execute(
        """
        MATCH (a:Aufgabe)-[:BEZIEHT_SICH_AUF]->(r:Ressource)
        RETURN a.id, a.name, r.id, r.name
        ORDER BY a.name, r.name
        """
    )
    items = []
    while result.has_next():
        aid, aname, rid, rname = result.get_next()
        items.append({"aufgabe_id": aid, "aufgabe": aname, "ressource_id": rid, "ressource": rname})
    return jsonify(items)


@app.post("/api/aufgabe-ressource")
def create_aufgabe_ressource():
    body = request.get_json(force=True)
    aufgabe_id = (body.get("aufgabe_id") or "").strip()
    ressource_id = (body.get("ressource_id") or "").strip()
    if not aufgabe_id or not ressource_id:
        return jsonify({"error": "Aufgabe und Ressource sind erforderlich."}), 400

    _conn.execute(
        """
        MATCH (a:Aufgabe {id: $aid}), (r:Ressource {id: $rid})
        CREATE (a)-[:BEZIEHT_SICH_AUF]->(r)
        """,
        {"aid": aufgabe_id, "rid": ressource_id},
    )
    return jsonify({"aufgabe_id": aufgabe_id, "ressource_id": ressource_id}), 201


@app.delete("/api/aufgabe-ressource/<aufgabe_id>/<ressource_id>")
def delete_aufgabe_ressource(aufgabe_id: str, ressource_id: str):
    _conn.execute(
        """
        MATCH (a:Aufgabe {id: $aid})-[b:BEZIEHT_SICH_AUF]->(r:Ressource {id: $rid})
        DELETE b
        """,
        {"aid": aufgabe_id, "rid": ressource_id},
    )
    return "", 204


# --- Einmalige Termine direkt an einer Aufgabe (z.B. "Rasen mähen am 20.09.") ---
# Unabhängig vom Ressource-Weg (Müllkalender): AUFGABE_HAT_TERMIN statt
# RESSOURCE_HAT_TERMIN, für Aufgaben ohne zugehörige Tonnenart.


def _pruefe_uhrzeit(wert: str) -> str:
    """Leer = ganztaegig. Sonst muss es HH:MM sein, sonst wird spaeter irgendwo
    sortiert oder gerechnet und liefert stillschweigend Unsinn."""
    if not wert:
        return ""
    try:
        return datetime.strptime(wert, "%H:%M").strftime("%H:%M")
    except ValueError:
        raise ValueError(f"Uhrzeit '{wert}' nicht lesbar, erwartet wird HH:MM (z.B. 14:30).")


# Leeres bis_datum (eintaegig) als NULL speichern, sonst als Datum.
_BIS_DATUM = "CASE WHEN $bis = '' THEN NULL ELSE date($bis) END"


def _pruefe_bis_datum(datum: str, bis_datum) -> str:
    """'' fuer eintaegig. Ein bis_datum gleich dem Starttag ist ebenfalls eintaegig."""
    bis = str(bis_datum or "").strip()
    if not bis:
        return ""
    try:
        bis = date.fromisoformat(bis).isoformat()
    except ValueError:
        raise ValueError(f"bis_datum '{bis}' nicht lesbar, erwartet wird JJJJ-MM-TT.")
    if bis < datum:
        raise ValueError(f"bis_datum {bis} liegt vor dem ersten Tag {datum}.")
    return "" if bis == datum else bis


@app.get("/api/aufgabe-termine")
def list_aufgabe_termine():
    result = _conn.execute(
        """
        MATCH (a:Aufgabe)-[:AUFGABE_HAT_TERMIN]->(t:Termin)
        RETURN a.id, a.name, t.id, t.datum, t.bis_datum, t.ort, t.beginn, t.dauer_minuten
        ORDER BY t.datum, t.beginn
        """
    )
    items = []
    while result.has_next():
        aid, aname, tid, datum, bis_datum, ort, beginn, dauer = result.get_next()
        items.append({"aufgabe_id": aid, "aufgabe": aname, "termin_id": tid,
                      "datum": str(datum), "bis_datum": str(bis_datum) if bis_datum else "",
                      "ort": ort, "beginn": beginn, "dauer_minuten": dauer, "ressourcen": []})
    belegt: dict[str, list[str]] = {}
    result = _conn.execute("MATCH (t:Termin)-[:BELEGT]->(r:Ressource) RETURN t.id, r.name ORDER BY r.name")
    while result.has_next():
        tid, ressource = result.get_next()
        belegt.setdefault(tid, []).append(ressource)
    for item in items:
        item["ressourcen"] = belegt.get(item["termin_id"], [])
    return jsonify(items)


@app.post("/api/aufgabe-termine")
def create_aufgabe_termin():
    body = request.get_json(force=True)
    aufgabe_id = (body.get("aufgabe_id") or "").strip()
    datum = (body.get("datum") or "").strip()
    ort = (body.get("ort") or "").strip()
    if not aufgabe_id or not datum:
        return jsonify({"error": "Aufgabe und Datum sind erforderlich."}), 400
    try:
        beginn = _pruefe_uhrzeit((body.get("beginn") or "").strip())
    except ValueError as fehler:
        return jsonify({"error": str(fehler)}), 400
    dauer = int(body.get("dauer_minuten") or 0)
    try:
        bis_datum = _pruefe_bis_datum(datum, body.get("bis_datum"))
    except ValueError as fehler:
        return jsonify({"error": str(fehler)}), 400

    tid = new_id("t")
    im_kalender = _automatisch_in(aufgabe_id)
    _conn.execute(
        f"""CREATE (:Termin {{id: $id, datum: date($datum), bis_datum: {_BIS_DATUM}, ort: $ort,
                             beginn: $beginn, dauer_minuten: $dauer, im_kalender: $kal}})""",
        {"id": tid, "datum": datum, "bis": bis_datum, "ort": ort, "beginn": beginn, "dauer": dauer,
         "kal": im_kalender},
    )
    _conn.execute(
        """
        MATCH (a:Aufgabe {id: $aid}), (t:Termin {id: $tid})
        CREATE (a)-[:AUFGABE_HAT_TERMIN]->(t)
        """,
        {"aid": aufgabe_id, "tid": tid},
    )
    return jsonify({"aufgabe_id": aufgabe_id, "termin_id": tid, "datum": datum,
                    "bis_datum": bis_datum, "ort": ort, "beginn": beginn, "dauer_minuten": dauer,
                    "im_kalender": im_kalender}), 201


@app.put("/api/aufgabe-termine/<termin_id>")
def update_aufgabe_termin(termin_id: str):
    """Termin verschieben oder aendern: datum, bis_datum ('' = eintaegig), beginn
    ('' = ganztaegig), dauer_minuten, ort. Fehlende Felder bleiben, wie sie sind.
    Verschiebt sich nur der erste Tag, wandert ein bis_datum mit, die Laenge bleibt. Der Termin behaelt seine ID -- daran
    haengen Erledigungen und der Kalendereintrag, den der Abgleich danach ersetzt."""
    body = request.get_json(force=True) or {}
    zeile = _conn.execute(
        """MATCH (a:Aufgabe)-[:AUFGABE_HAT_TERMIN]->(t:Termin {id: $id})
           RETURN a.name, a.kategorie, t.datum, t.bis_datum, t.beginn, t.dauer_minuten, t.ort""",
        {"id": termin_id})
    if not zeile.has_next():
        return jsonify({"error": "Termin nicht gefunden."}), 404
    name, kategorie, datum, bis_datum, beginn, dauer, ort = zeile.get_next()
    if kategorie == IMPORT_KATEGORIE:
        # Der naechste Abgleich wuerde es zuruecksetzen -- die Quelle ist der Kalender.
        return jsonify({"error": f"'{name}' stammt aus dem Google-Kalender. Bitte dort verschieben."}), 400

    neu = {"datum": datum.isoformat(), "bis_datum": bis_datum.isoformat() if bis_datum else "",
           "beginn": beginn or "", "dauer_minuten": dauer or 0, "ort": ort or ""}
    try:
        if "datum" in body:
            neu["datum"] = date.fromisoformat(str(body["datum"]).strip()).isoformat()
            if bis_datum and "bis_datum" not in body:
                # "Die Woche bei Oma ist eine Woche frueher": die Dauer bleibt.
                neu["bis_datum"] = (bis_datum + (date.fromisoformat(neu["datum"]) - datum)).isoformat()
        if "bis_datum" in body:
            neu["bis_datum"] = body["bis_datum"] or ""
        neu["bis_datum"] = _pruefe_bis_datum(neu["datum"], neu["bis_datum"])
        if "beginn" in body:
            neu["beginn"] = _pruefe_uhrzeit(str(body["beginn"] or "").strip())
        if "dauer_minuten" in body:
            neu["dauer_minuten"] = max(0, int(body["dauer_minuten"] or 0))
    except ValueError as fehler:
        return jsonify({"error": str(fehler)}), 400
    if "ort" in body:
        neu["ort"] = str(body["ort"] or "").strip()

    _conn.execute(
        f"""MATCH (t:Termin {{id: $id}})
            SET t.datum = date($datum), t.bis_datum = {_BIS_DATUM}, t.beginn = $beginn,
                t.dauer_minuten = $dauer, t.ort = $ort""",
        {"id": termin_id, "datum": neu["datum"], "bis": neu["bis_datum"], "beginn": neu["beginn"],
         "dauer": neu["dauer_minuten"], "ort": neu["ort"]})
    antwort = {"termin_id": termin_id, "aufgabe": name, **neu,
               "vorher": {"datum": datum.isoformat(), "bis_datum": bis_datum.isoformat() if bis_datum else "",
                          "beginn": beginn or ""}}
    # Die Belegung zieht mit -- am neuen Tag kann die Ressource aber schon vergeben sein.
    konflikte = _konflikte_des_termins(termin_id)
    if konflikte:
        antwort["ressourcen_hinweis"] = ("Am neuen Termin schon belegt: "
                                         + "; ".join(_belegung_text(b) for b in konflikte))
        antwort["konflikte"] = konflikte
    return jsonify(antwort)


@app.delete("/api/aufgabe-termine/<termin_id>")
def delete_aufgabe_termin(termin_id: str):
    _conn.execute("MATCH (t:Termin {id: $id}) DETACH DELETE t", {"id": termin_id})
    entferne_verwaiste_erledigungen(_conn)
    return "", 204


# --- Belegung: ein Termin nimmt eine Ressource in Anspruch (BELEGT) ---
# "Max faehrt am Wochenende ins Allgaeu und nimmt den Mini." Ueberschneiden sich zwei
# Termine an einem Tag, koennen sie nicht dieselbe Ressource belegen. Bewusst tagesgenau:
# wer mit dem Auto zum Klassentreffen faehrt, hat es den ganzen Abend, nicht nur so lange,
# wie der Termin eingetragen ist.


def _termin_zeitraum(termin_id: str) -> tuple[date, date] | None:
    zeile = _conn.execute(
        "MATCH (t:Termin {id: $id}) RETURN t.datum, coalesce(t.bis_datum, t.datum)", {"id": termin_id})
    return tuple(zeile.get_next()) if zeile.has_next() else None


def _belegungen(von: date, bis: date) -> list[dict]:
    """Welche Ressource an Tagen zwischen von und bis (einschliesslich) von welchem Termin
    belegt ist -- mit Aufgabe und Personen, damit ein Konflikt sagen kann, wer sie hat."""
    ergebnis = _conn.execute(
        """MATCH (t:Termin)-[:BELEGT]->(r:Ressource)
           WHERE t.datum <= $bis AND coalesce(t.bis_datum, t.datum) >= $von
           OPTIONAL MATCH (a:Aufgabe)-[:AUFGABE_HAT_TERMIN]->(t)
           OPTIONAL MATCH (p:Person)-[:VERANTWORTLICH_FUER]->(a)
           OPTIONAL MATCH (a)-[:BETRIFFT]->(b:Person)
           RETURN r.id, r.name, r.art, t.id, t.datum, t.bis_datum, t.beginn, a.name, p.name, b.name
           ORDER BY t.datum, t.beginn, r.name""", {"von": von, "bis": bis})
    belegt: dict[tuple, dict] = {}
    while ergebnis.has_next():
        rid, rname, art, tid, datum, bis_datum, beginn, aname, person, betroffen = ergebnis.get_next()
        eintrag = belegt.setdefault((rid, tid), {
            "ressource_id": rid, "ressource": rname, "art": art or "", "termin_id": tid,
            "aufgabe": aname or "", "datum": datum.isoformat(),
            "bis_datum": bis_datum.isoformat() if bis_datum else "", "uhrzeit": beginn or "",
            "personen": [], "betroffene": []})
        # Die OPTIONAL MATCH erzeugen ein Kreuzprodukt -- jeden Namen nur einmal.
        for name_, liste in ((person, "personen"), (betroffen, "betroffene")):
            if name_ and name_ not in eintrag[liste]:
                eintrag[liste].append(name_)
    return list(belegt.values())


def _tage_de(von: str, bis: str = "") -> str:
    kurz = lambda iso: f"{iso[8:10]}.{iso[5:7]}."  # noqa: E731
    return f"{kurz(von)}–{kurz(bis)}" if bis and bis != von else kurz(von)


def _belegung_text(b: dict) -> str:
    """'Mini: Max (Allgaeu-Wochenende, 05.12.–06.12.)'"""
    wer = ", ".join(b["personen"] or b["betroffene"]) or "ohne Zuständige"
    return f"{b['ressource']}: {wer} ({b['aufgabe']}, {_tage_de(b['datum'], b['bis_datum'])})"


def _eigene_ressourcen(termin_id: str) -> set[str]:
    ergebnis = _conn.execute("MATCH (:Termin {id: $id})-[:BELEGT]->(r:Ressource) RETURN r.id", {"id": termin_id})
    ids = set()
    while ergebnis.has_next():
        ids.add(ergebnis.get_next()[0])
    return ids


def _konflikte_des_termins(termin_id: str) -> list[dict]:
    """Andere Termine, die eine Ressource dieses Termins an einem seiner Tage belegen."""
    zeitraum, eigene = _termin_zeitraum(termin_id), _eigene_ressourcen(termin_id)
    if not zeitraum or not eigene:
        return []
    return [b for b in _belegungen(*zeitraum) if b["termin_id"] != termin_id and b["ressource_id"] in eigene]


def _ressourcen_zu(angabe: str) -> tuple[list[dict], bool]:
    """Was mit einer Angabe gemeint ist: ein Name ("Mini") -> genau diese Ressource, eine
    Art ("Auto") -> alle dieser Art, von denen dann eine freie genommen wird.
    Gibt (Kandidaten, nach_art) zurueck, wirft ValueError mit dem, was es gibt."""
    alle = _ressourcen_liste()
    gesucht = angabe.strip().lower()
    genau = [r for r in alle if r["name"].lower() == gesucht]
    if genau:
        return genau, False
    der_art = [r for r in alle if r["art"].lower() == gesucht]
    if der_art:
        return der_art, True
    teilwort = [r for r in alle if gesucht in r["name"].lower()]
    if len(teilwort) == 1:
        return teilwort, False
    vorhanden = ", ".join(f"{r['name']} ({r['art']})" if r["art"] else r["name"]
                          for r in alle if r["art"] != MUELLTONNE) or "keine"
    if teilwort:
        raise ValueError(f"Ressource '{angabe}' ist mehrdeutig. Vorhanden: {vorhanden}")
    raise ValueError(f"Ressource '{angabe}' gibt es nicht. Vorhanden: {vorhanden}")


@app.post("/api/aufgabe-termine/<termin_id>/ressourcen")
def belege_ressource(termin_id: str):
    """Termin belegt eine Ressource. body: {"ressource": Name oder Art} oder
    {"ressource_id": ...}, dazu optional "trotzdem": true.

    Ist eine Art angegeben ("Auto"), nimmt ontoFam eine an allen Tagen des Termins freie
    Ressource dieser Art. Ist nichts frei -- oder die genannte Ressource schon vergeben --,
    kommt 409 mit den Konflikten: wer sie hat und wofuer. trotzdem=true belegt eine
    namentlich genannte Ressource dennoch (der Nutzer klaert es selbst)."""
    body = request.get_json(force=True) or {}
    zeitraum = _termin_zeitraum(termin_id)
    if not zeitraum:
        return jsonify({"error": "Termin nicht gefunden."}), 404
    try:
        if body.get("ressource_id"):
            kandidaten = [r for r in _ressourcen_liste() if r["id"] == body["ressource_id"]]
            if not kandidaten:
                return jsonify({"error": "Ressource nicht gefunden."}), 404
            nach_art = False
        else:
            kandidaten, nach_art = _ressourcen_zu(str(body.get("ressource") or ""))
    except ValueError as fehler:
        return jsonify({"error": str(fehler)}), 404

    von, bis = zeitraum
    tage = _tage_de(von.isoformat(), bis.isoformat())
    antwort = {"termin_id": termin_id, "datum": von.isoformat(),
               "bis_datum": bis.isoformat() if bis != von else ""}
    eigene = _eigene_ressourcen(termin_id)
    schon = [r for r in kandidaten if r["id"] in eigene]
    if schon:
        return jsonify({**antwort, "ressource": schon[0]["name"], "art": schon[0]["art"], "unveraendert": True})

    andere = [b for b in _belegungen(von, bis) if b["termin_id"] != termin_id]
    vergeben = {b["ressource_id"] for b in andere}
    frei = [r for r in kandidaten if r["id"] not in vergeben]
    konflikte = [b for b in andere if b["ressource_id"] in {r["id"] for r in kandidaten}]
    if frei or (body.get("trotzdem") is True and not nach_art):
        wahl = (frei or kandidaten)[0]
        _conn.execute(
            """MATCH (t:Termin {id: $tid}), (r:Ressource {id: $rid}) CREATE (t)-[:BELEGT]->(r)""",
            {"tid": termin_id, "rid": wahl["id"]})
        antwort.update(ressource=wahl["name"], art=wahl["art"])
        if not frei:
            antwort["konflikte"] = konflikte
            antwort["hinweis"] = "Trotz Überschneidung belegt: " + "; ".join(map(_belegung_text, konflikte))
        return jsonify(antwort), 201

    if nach_art:
        art = kandidaten[0]["art"]
        text = f"Am {tage} ist kein(e) {art} mehr frei. " + "; ".join(map(_belegung_text, konflikte))
        alternativen = []
    else:
        r = kandidaten[0]
        text = f"{r['name']} ist am {tage} schon belegt. " + "; ".join(map(_belegung_text, konflikte))
        # Gleiche Art, aber frei -- "nimm doch den Peugeot".
        alternativen = [x["name"] for x in _ressourcen_liste()
                        if r["art"] and x["art"] == r["art"] and x["id"] not in vergeben]
        if alternativen:
            text += f" Frei wäre: {', '.join(alternativen)}."
    return jsonify({**antwort, "error": text, "konflikte": konflikte, "frei": alternativen}), 409


@app.delete("/api/aufgabe-termine/<termin_id>/ressourcen/<ressource_id>")
def gib_ressource_frei(termin_id: str, ressource_id: str):
    ergebnis = _conn.execute(
        """MATCH (:Termin {id: $tid})-[b:BELEGT]->(r:Ressource {id: $rid}) DELETE b RETURN r.name""",
        {"tid": termin_id, "rid": ressource_id})
    if not ergebnis.has_next():
        return jsonify({"error": "Diese Ressource ist für den Termin nicht belegt."}), 404
    return jsonify({"termin_id": termin_id, "freigegeben": ergebnis.get_next()[0]})


@app.get("/api/ressourcen/belegung")
def ressourcen_belegung():
    """Wer welche Ressource wann hat, und was im ganzen Zeitraum frei ist.
    ?von=JJJJ-MM-TT (Standard heute) &bis= (Standard von + 30 Tage) &art= (optional)."""
    try:
        von = date.fromisoformat(request.args.get("von") or date.today().isoformat())
        bis = date.fromisoformat(request.args.get("bis") or (von + timedelta(days=30)).isoformat())
    except ValueError:
        return jsonify({"error": "von/bis als ISO-Datum (JJJJ-MM-TT) angeben."}), 400
    if bis < von:
        return jsonify({"error": "bis liegt vor von."}), 400
    art = (request.args.get("art") or "").strip().lower()
    belegungen = [b for b in _belegungen(von, bis) if not art or b["art"].lower() == art]
    vergeben = {b["ressource_id"] for b in belegungen}
    frei = [{"name": r["name"], "art": r["art"]} for r in _ressourcen_liste()
            if r["art"] != MUELLTONNE and (not art or r["art"].lower() == art) and r["id"] not in vergeben]
    return jsonify({"von": von.isoformat(), "bis": bis.isoformat(), "belegungen": belegungen,
                    "frei_im_ganzen_zeitraum": frei})


# --- Wer ist betroffen? (BETRIFFT) -- getrennt von "wer erledigt es" ---
# Bei "Max bringt Lena zum Hautarzt" ist Max verantwortlich und Lena betroffen.
# Ohne diese Trennung stuende Lena als Erledigende im Modell.


@app.get("/api/betrifft")
def list_betrifft():
    result = _conn.execute(
        """
        MATCH (a:Aufgabe)-[:BETRIFFT]->(p:Person)
        RETURN a.id, a.name, p.id, p.name
        ORDER BY a.name, p.name
        """
    )
    items = []
    while result.has_next():
        aid, aname, pid, pname = result.get_next()
        items.append({"aufgabe_id": aid, "aufgabe": aname, "person_id": pid, "person": pname})
    return jsonify(items)


@app.post("/api/betrifft")
def create_betrifft():
    body = request.get_json(force=True)
    aufgabe_id = (body.get("aufgabe_id") or "").strip()
    person_id = (body.get("person_id") or "").strip()
    if not aufgabe_id or not person_id:
        return jsonify({"error": "Aufgabe und Person sind erforderlich."}), 400

    # Vorhandene Kante zuerst entfernen, sonst entstehen Duplikate bei Doppelklick.
    _conn.execute(
        "MATCH (a:Aufgabe {id: $aid})-[b:BETRIFFT]->(p:Person {id: $pid}) DELETE b",
        {"aid": aufgabe_id, "pid": person_id},
    )
    _conn.execute(
        """
        MATCH (a:Aufgabe {id: $aid}), (p:Person {id: $pid})
        CREATE (a)-[:BETRIFFT]->(p)
        """,
        {"aid": aufgabe_id, "pid": person_id},
    )
    return jsonify({"aufgabe_id": aufgabe_id, "person_id": person_id}), 201


@app.delete("/api/betrifft/<aufgabe_id>/<person_id>")
def delete_betrifft(aufgabe_id: str, person_id: str):
    _conn.execute(
        "MATCH (a:Aufgabe {id: $aid})-[b:BETRIFFT]->(p:Person {id: $pid}) DELETE b",
        {"aid": aufgabe_id, "pid": person_id},
    )
    return "", 204


# --- Stundenplan: wiederkehrende Wochenstruktur, bewusst kein Termin ---
# Eine Schulstunde hat kein Datum, sondern Wochentag und Stundennummer. Sie als
# Termin zu modellieren haette pro Schuljahr ~1200 Termin-Knoten erzeugt.


@app.get("/api/schulstunden")
def list_schulstunden():
    person_filter = (request.args.get("person") or "").strip().lower()
    # Eintraege ohne Stundennummer (Betreuung) nach dem Unterricht einsortieren,
    # nicht vor die erste Stunde.
    result = _conn.execute(
        """
        MATCH (p:Person)-[:HAT_STUNDE]->(s:Schulstunde)
        RETURN p.id, p.name, s.id, s.wochentag, s.wochentag_nr, s.stunde,
               s.fach, s.raum, s.beginn, s.ende, s.lehrer, s.woche, s.quelle
        ORDER BY p.name, s.wochentag_nr,
                 CASE WHEN s.stunde = 0 THEN 99 ELSE s.stunde END, s.woche
        """
    )
    items = []
    while result.has_next():
        (pid, pname, sid, tag, tag_nr, stunde, fach, raum, beginn, ende,
         lehrer, woche, quelle) = result.get_next()
        if person_filter and pname.lower() != person_filter:
            continue
        items.append({"person_id": pid, "person": pname, "id": sid, "wochentag": tag,
                      "wochentag_nr": tag_nr, "stunde": stunde, "fach": fach,
                      "raum": raum, "beginn": beginn, "ende": ende,
                      "lehrer": lehrer, "woche": woche, "quelle": quelle})
    return jsonify(items)


def _schulstunde_aus(eintrag: dict) -> dict:
    """Prueft und normalisiert eine Schulstunde, wirft ValueError mit lesbarer Meldung.

    Gemeinsam fuer die einzelne Stunde aus der Oberflaeche und den ganzen Plan aus
    einem PDF -- sonst wuerden zwei Wege unterschiedlich streng pruefen.
    """
    fach = (eintrag.get("fach") or "").strip()
    if not fach:
        raise ValueError("Fach fehlt.")
    wochentag = (eintrag.get("wochentag") or "").strip().capitalize()
    tag_nr = wochentag_nummer(wochentag)
    woche = (eintrag.get("woche") or "").strip().upper()
    if woche not in WOCHEN:
        raise ValueError(f"Woche '{woche}' unbekannt, erlaubt: leer (jede Woche), A oder B.")
    try:
        stunde = int(eintrag.get("stunde") or 0)
    except (TypeError, ValueError):
        raise ValueError(f"Stunde '{eintrag.get('stunde')}' ist keine Zahl.")
    beginn = _pruefe_uhrzeit((eintrag.get("beginn") or "").strip())
    ende = _pruefe_uhrzeit((eintrag.get("ende") or "").strip())
    # HH:MM laesst sich als Text vergleichen. Ein vertauschtes Paar ist ein typischer
    # Lesefehler aus einem PDF-Raster.
    if beginn and ende and ende <= beginn:
        raise ValueError(f"Ende {ende} liegt nicht nach Beginn {beginn}.")
    return {"wochentag": wochentag, "wochentag_nr": tag_nr, "stunde": stunde, "fach": fach,
            "raum": (eintrag.get("raum") or "").strip(),
            "lehrer": (eintrag.get("lehrer") or "").strip(),
            "woche": woche, "beginn": beginn, "ende": ende}


def _lege_schulstunde_an(person_id: str, stunde: dict, quelle: str) -> str:
    sid = new_id("sst")
    _conn.execute(
        """CREATE (:Schulstunde {id: $id, wochentag: $wochentag, wochentag_nr: $wochentag_nr,
                                 stunde: $stunde, fach: $fach, raum: $raum,
                                 lehrer: $lehrer, woche: $woche,
                                 beginn: $beginn, ende: $ende, quelle: $quelle})""",
        {"id": sid, "quelle": quelle, **stunde},
    )
    _conn.execute(
        """
        MATCH (p:Person {id: $pid}), (s:Schulstunde {id: $sid})
        CREATE (p)-[:HAT_STUNDE]->(s)
        """,
        {"pid": person_id, "sid": sid},
    )
    return sid


@app.post("/api/schulstunden")
def create_schulstunde():
    body = request.get_json(force=True)
    person_id = (body.get("person_id") or "").strip()
    if not person_id:
        return jsonify({"error": "Person ist erforderlich."}), 400
    try:
        stunde = _schulstunde_aus(body)
    except ValueError as fehler:
        return jsonify({"error": str(fehler)}), 400

    sid = _lege_schulstunde_an(person_id, stunde, (body.get("quelle") or "").strip())
    return jsonify({"id": sid, "person_id": person_id, **stunde}), 201


@app.delete("/api/schulstunden/<schulstunde_id>")
def delete_schulstunde(schulstunde_id: str):
    _conn.execute("MATCH (s:Schulstunde {id: $id}) DETACH DELETE s", {"id": schulstunde_id})
    return "", 204


def _entferne_stundenplan(person_id: str) -> int:
    """Stunden einer Person und ihre Stundenplan-Quelle loeschen. Gibt die Zahl der
    geloeschten Stunden zurueck.

    Erst die Kante zur Person, dann jedes Stundenplan-Dokument, das danach niemanden
    mehr betrifft. So bleibt ein Dokument, das an mehreren Personen haengt, fuer die
    anderen erhalten.
    """
    result = _conn.execute(
        "MATCH (p:Person {id: $pid})-[:HAT_STUNDE]->(s:Schulstunde) RETURN count(s)",
        {"pid": person_id},
    )
    anzahl = result.get_next()[0] if result.has_next() else 0
    _conn.execute(
        "MATCH (p:Person {id: $pid})-[:HAT_STUNDE]->(s:Schulstunde) DETACH DELETE s",
        {"pid": person_id},
    )
    _conn.execute(
        """MATCH (d:Dokument {typ: 'Stundenplan'})-[r:DOKUMENT_BETRIFFT]->(p:Person {id: $pid})
           DELETE r""",
        {"pid": person_id},
    )
    _conn.execute(
        """MATCH (d:Dokument {typ: 'Stundenplan'})
           WHERE NOT EXISTS { MATCH (d)-[:DOKUMENT_BETRIFFT]->(:Person) }
           DELETE d"""
    )
    return anzahl


@app.delete("/api/schulstunden/person/<person_id>")
def delete_schulstunden_von_person(person_id: str):
    """Ganzen Stundenplan einer Person loeschen -- fuer den Wechsel zum Halbjahr."""
    return jsonify({"geloescht": _entferne_stundenplan(person_id)})


def _in_transaktion(schritte, conn=None):
    """Fuehrt schritte() atomar aus: alles oder nichts.

    Kuzu rollt bei einem Datenbankfehler selbst zurueck -- ein anschliessendes
    ROLLBACK findet dann keine offene Transaktion mehr und scheitert. Das ist kein
    zweiter Fehler, sondern bestaetigt nur, dass schon zurueckgerollt wurde.
    """
    conn = conn or _conn
    conn.execute("BEGIN TRANSACTION")
    try:
        ergebnis = schritte()
        conn.execute("COMMIT")
        return ergebnis
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except RuntimeError:
            pass
        raise


def _pruefe_stundenplan(eintraege: list) -> tuple[list[dict], list[str]]:
    """Alle Eintraege pruefen, bevor irgendetwas geschrieben wird.

    Sammelt *alle* Fehler statt beim ersten abzubrechen: eine KI, die ein PDF
    gelesen hat, kann so alle Lesefehler in einem Durchgang korrigieren.
    """
    gueltig, fehler = [], []
    for nr, eintrag in enumerate(eintraege, start=1):
        try:
            gueltig.append(_schulstunde_aus(eintrag))
        except ValueError as e:
            fach = (eintrag.get("fach") or "?") if isinstance(eintrag, dict) else "?"
            fehler.append(f"Eintrag {nr} ({fach}): {e}")

    # Doppelt belegte Plaetze im Raster sind fast immer Lesefehler. "Jede Woche"
    # belegt den Platz in Woche A und B. Stunde 0 heisst "ohne Nummer" (z.B.
    # Betreuung) und wird nicht geprueft.
    belegt: dict[tuple, str] = {}
    for nr, st in enumerate(gueltig, start=1):
        if st["stunde"] <= 0:
            continue
        for woche in (("A", "B") if st["woche"] == "" else (st["woche"],)):
            platz = (st["wochentag_nr"], st["stunde"], woche)
            if platz in belegt:
                fehler.append(
                    f"{st['wochentag']} {st['stunde']}. Stunde ist doppelt belegt: "
                    f"{belegt[platz]} und {st['fach']}"
                    + ("" if st["woche"] else " (fuer A/B-Wochen das Feld woche setzen)")
                )
                break
            belegt[platz] = st["fach"]
    return gueltig, fehler


def _tagesuebersicht(stunden: list[dict]) -> list[dict]:
    """Pro Tag: Zahl der Stunden, Beginn, Unterrichtsende und Ende inkl. Betreuung.

    Unterrichtsende und Betreuungsende getrennt, weil genau das die Abholzeit
    bestimmt. Eintraege ohne Stundennummer (Betreuung, OGS) zaehlen nicht als
    Unterricht; A- und B-Stunde auf demselben Platz zaehlen als eine Stunde.
    """
    tage: dict[int, dict] = {}
    plaetze: dict[int, set] = {}
    for st in stunden:
        tag = tage.setdefault(st["wochentag_nr"], {
            "wochentag": st["wochentag"], "stunden": 0, "von": "",
            "unterricht_bis": "", "bis": ""})
        if st["stunde"] > 0:
            plaetze.setdefault(st["wochentag_nr"], set()).add(st["stunde"])
            if st["ende"] > tag["unterricht_bis"]:
                tag["unterricht_bis"] = st["ende"]
        if st["beginn"] and (not tag["von"] or st["beginn"] < tag["von"]):
            tag["von"] = st["beginn"]
        if st["ende"] > tag["bis"]:
            tag["bis"] = st["ende"]
    for nr, tag in tage.items():
        tag["stunden"] = len(plaetze.get(nr, ()))
    return [tage[nr] for nr in sorted(tage)]


@app.put("/api/stundenplan/<person_id>")
def setze_stundenplan(person_id: str):
    """Ersetzt den kompletten Stundenplan einer Person -- gedacht fuer einen Plan, den
    eine KI aus einem PDF gelesen hat.

    Body: {"stunden": [...], "quelle": "Dateiname.pdf",
           "dokument": {"titel": ..., "text": ...}}   (quelle und dokument optional)

    Erst wird alles geprueft, dann in einer Transaktion geschrieben. Ein Fehler in
    Eintrag 17 hinterlaesst also keinen halben Plan.
    """
    body = request.get_json(force=True)
    person = _conn.execute("MATCH (p:Person {id: $id}) RETURN p.name", {"id": person_id})
    if not person.has_next():
        return jsonify({"error": f"Person {person_id} nicht gefunden."}), 404
    person_name = person.get_next()[0]

    eintraege = body.get("stunden") or []
    if not eintraege:
        return jsonify({"error": "Keine Stunden uebergeben. Zum Loeschen "
                                 "DELETE /api/schulstunden/person/<id> benutzen."}), 400

    gueltig, fehler = _pruefe_stundenplan(eintraege)
    if fehler:
        return jsonify({"error": f"{len(fehler)} Problem(e), nichts gespeichert.",
                        "fehler": fehler}), 400

    dokument = body.get("dokument") or {}
    quelle = (body.get("quelle") or "").strip()
    text = (dokument.get("text") or "").strip()
    titel = (dokument.get("titel") or "").strip() or f"Stundenplan {person_name}"

    def schreiben():
        ersetzt = _entferne_stundenplan(person_id)
        for st in gueltig:
            _lege_schulstunde_an(person_id, st, quelle)
        dokument_id = None
        # Ein Dokument nur anlegen, wenn es etwas festzuhalten gibt -- ein Plan, der
        # von Hand eingegeben wurde, hat keine Quelle.
        if quelle or text:
            dokument_id = new_id("dok")
            _conn.execute(
                """CREATE (:Dokument {id: $id, titel: $titel, typ: 'Stundenplan',
                                      quelle: $quelle, datum: date($datum), text: $text})""",
                {"id": dokument_id, "titel": titel, "quelle": quelle,
                 "datum": date.today().isoformat(), "text": text},
            )
            _conn.execute(
                """MATCH (d:Dokument {id: $did}), (p:Person {id: $pid})
                   CREATE (d)-[:DOKUMENT_BETRIFFT]->(p)""",
                {"did": dokument_id, "pid": person_id},
            )
        return ersetzt, dokument_id

    ersetzt, dokument_id = _in_transaktion(schreiben)
    return jsonify({
        "person": person_name,
        "gespeichert": len(gueltig),
        "ersetzt": ersetzt,
        "quelle": quelle,
        "dokument_id": dokument_id,
        "tage": _tagesuebersicht(gueltig),
    })


@app.get("/api/dokumente")
def list_dokumente():
    result = _conn.execute(
        """
        MATCH (d:Dokument)
        OPTIONAL MATCH (d)-[:DOKUMENT_BETRIFFT]->(p:Person)
        RETURN d.id, d.titel, d.typ, d.quelle, d.datum, collect(p.name)
        ORDER BY d.datum DESC, d.titel
        """
    )
    items = []
    while result.has_next():
        did, titel, typ, quelle, datum, personen = result.get_next()
        items.append({"id": did, "titel": titel, "typ": typ, "quelle": quelle,
                      "datum": str(datum) if datum else "",
                      "personen": [n for n in (personen or []) if n]})
    return jsonify(items)


@app.get("/api/wochentage")
def list_wochentage():
    return jsonify(WOCHENTAGE)


# --- Kalender aktuell halten: der Server synchronisiert selbst, nicht die KI ---
# Zwei Ausloeser: bei einer Abfrage, wenn der letzte Sync laenger als SYNC_BEI_ABFRAGE
# zurueckliegt -- Fragen sehen so praktisch den aktuellen Google-Stand --, und im
# Hintergrund spaetestens nach SYNC_INTERVALL, weil Erinnerungen ohne Frage entstehen.
#
# Kuzu erlaubt nur einen Schreibvorgang gleichzeitig, und ein zweiter wartet nicht,
# sondern scheitert sofort. Deshalb laufen alle Schreibzugriffe unter _schreib_lock.
# Der Sync schreibt auf einer eigenen Verbindung in einer Transaktion: Leser sehen bis
# zum Abschluss den alten, vollstaendigen Stand. Google fragt er vor dem Sperren ab,
# damit kein Schreibzugriff auf das Netz warten muss.
#
# Sperren immer in dieser Reihenfolge: erst _sync_lock, dann _schreib_lock. Wer
# _schreib_lock haelt, startet keinen Sync -- sonst koennten sich zwei Threads
# gegenseitig blockieren.

_schreib_lock = threading.RLock()
_sync_lock = threading.Lock()
_sync_conn = kuzu.Connection(_db)
_sync_zustand: dict = {"letzter_versuch": None, "letzter_erfolg": None,
                       "letzter_fehler": None, "ergebnis": None}


def _fehlertext(fehler: Exception) -> str:
    """Fehlermeldungen von requests enthalten die Kalenderadresse -- und die ist so
    geheim wie ein Passwort. Deshalb nur die Art des Fehlers und ggf. den HTTP-Status."""
    if isinstance(fehler, requests.HTTPError) and fehler.response is not None:
        return f"Kalender antwortet mit HTTP {fehler.response.status_code}"
    if isinstance(fehler, requests.RequestException):
        return f"Kalender nicht erreichbar ({type(fehler).__name__})"
    return f"{type(fehler).__name__}: {fehler}"


def kalender_abgleichen(max_alter: timedelta | None = None, neu_aufbauen: bool = False):
    """Gleicht die Kalender ab, wenn der letzte Versuch aelter als max_alter ist.

    max_alter=None erzwingt den Sync und meldet Fehler als Exception (manueller
    Aufruf). Sonst wird ein Fehler nur vermerkt: eine Abfrage soll mit dem letzten
    Stand antworten, statt zu scheitern, weil Google gerade nicht erreichbar ist.
    """
    if not SOURCES_PATH.exists():
        return None

    def noetig() -> bool:
        letzter = _sync_zustand["letzter_versuch"]
        return max_alter is None or letzter is None or datetime.now() - letzter >= max_alter

    # Schneller Weg ohne Sperre. Laeuft gerade ein Sync, gilt sein Start schon als
    # frisch: die Abfrage antwortet sofort mit dem letzten vollstaendigen Stand, statt
    # zu warten -- haengt Google, waeren das bis zu zehn Sekunden.
    if not noetig():
        return None
    # Nach dem Warten auf die Sperre noch einmal pruefen: kommen zehn Anfragen
    # gleichzeitig, synchronisiert nur die erste.
    with _sync_lock:
        if not noetig():
            return None
        jetzt = datetime.now()
        # Der Versuch zaehlt, nicht der Erfolg: ist Google nicht erreichbar, soll nicht
        # jede Abfrage erneut bis zum Timeout warten.
        _sync_zustand["letzter_versuch"] = jetzt
        try:
            quellen = [(q["name"], fetch_events(q["url"]))
                       for q in json.loads(SOURCES_PATH.read_text(encoding="utf-8"))]

            def schritte():
                if neu_aufbauen:
                    clear_previous_import(_sync_conn)
                return synchronisiere(_sync_conn, quellen, massgeblicher_zeitraum())

            with _schreib_lock:
                ergebnis = _in_transaktion(schritte, _sync_conn)
        except Exception as fehler:
            _sync_zustand["letzter_fehler"] = f"{datetime.now():%d.%m. %H:%M} {_fehlertext(fehler)}"
            print(f"Kalender-Sync fehlgeschlagen: {_sync_zustand['letzter_fehler']}", flush=True)
            if max_alter is None:
                raise
            return None

        ergebnis["quellen"] = [name for name, _ in quellen]
        ergebnis["neu_aufgebaut"] = neu_aufbauen
        _sync_zustand.update(letzter_erfolg=jetzt, letzter_fehler=None, ergebnis=ergebnis)
        if ergebnis["aufgaben_neu"] or ergebnis["aufgaben_aktualisiert"] or ergebnis["aufgaben_entfernt"]:
            print(f"{jetzt:%H:%M:%S} Kalender: {ergebnis['aufgaben_neu']} neu, "
                  f"{ergebnis['aufgaben_aktualisiert']} geaendert, "
                  f"{ergebnis['aufgaben_entfernt']} entfernt", flush=True)
        return ergebnis


def _kalender_stand() -> dict:
    """Wie aktuell die Kalendertermine sind -- damit eine KI ehrlich sagen kann,
    wenn Google zuletzt nicht erreichbar war."""
    erfolg = _sync_zustand["letzter_erfolg"]
    return {"kalender_stand": erfolg.isoformat(timespec="seconds") if erfolg else None,
            "kalender_fehler": _sync_zustand["letzter_fehler"]}


def _hintergrund_sync() -> None:
    """Prueft regelmaessig, ob der letzte Sync aelter als SYNC_INTERVALL ist.

    Jede Minute pruefen statt alle 15 Minuten schlafen: ein Sync bei einer Abfrage
    verschiebt sonst den Takt, und der Stand koennte fast doppelt so alt werden.
    """
    while True:
        kalender_abgleichen(max_alter=SYNC_INTERVALL)
        time.sleep(min(60.0, SYNC_INTERVALL.total_seconds()))


# Anfragen, die zwar per POST kommen, aber nur lesen.
LESENDE_POSTS = {"/api/query"}


@app.before_request
def _vor_anfrage():
    # Die Kalender-Endpunkte kuemmern sich selbst um Sperren und Sync.
    if not request.path.startswith("/api/") or request.path.startswith("/api/kalender/"):
        return
    if request.method == "GET" or request.path in LESENDE_POSTS:
        kalender_abgleichen(max_alter=SYNC_BEI_ABFRAGE)
    else:
        _schreib_lock.acquire()
        g.haelt_schreib_lock = True


@app.teardown_request
def _nach_anfrage(_fehler):
    if g.pop("haelt_schreib_lock", False):
        _schreib_lock.release()
        _kalender_wecker.set()


@app.post("/api/kalender/sync")
def sync_kalender():
    """Sofort abgleichen, unabhaengig vom Takt. neu_aufbauen ist der Notnagel, wenn der
    Importstand kaputt ist -- er wirft alle importierten Aufgaben samt manueller
    Zuordnungen weg."""
    if not SOURCES_PATH.exists():
        return jsonify({"error": f"{SOURCES_PATH.name} fehlt (siehe calendar_sources.example.json)."}), 400
    neu_aufbauen = bool((request.get_json(silent=True) or {}).get("neu_aufbauen"))
    try:
        return jsonify(kalender_abgleichen(neu_aufbauen=neu_aufbauen))
    except Exception as fehler:
        return jsonify({"error": _fehlertext(fehler)}), 502


@app.get("/api/kalender/status")
def kalender_status():
    versuch = _sync_zustand["letzter_versuch"]
    return jsonify({
        **_kalender_stand(),
        "letzter_versuch": versuch.isoformat(timespec="seconds") if versuch else None,
        "letztes_ergebnis": _sync_zustand["ergebnis"],
        "abgleich_bei_abfrage_nach_sekunden": SYNC_BEI_ABFRAGE.total_seconds(),
        "hintergrund_intervall_minuten": SYNC_INTERVALL.total_seconds() / 60,
        "eintragen": {
            **_kalender_schreib_zustand,
            "letzter_lauf": (_kalender_schreib_zustand["letzter_lauf"].isoformat(timespec="seconds")
                             if _kalender_schreib_zustand["letzter_lauf"] else None),
        },
    })


# --- "Was steht an?": alle Termine im Zeitfenster, mit zustaendigen Personen ---
# Anders als digest.py (individuelle Vorlaufzeit) nimmt dieser Endpunkt ein festes
# Fenster in Tagen -- das ist die natuerliche Frage einer KI ("was ist diese Woche?").

# Die Datumsgrenze steht in der Abfrage, nicht erst in Python: sonst liest jede Frage
# alle Termine aller Jahre. Ein mehrtaegiger Termin zaehlt, solange er ins Fenster ragt --
# "was steht diese Woche an?" am 27.12. soll die Woche bei Oma (24.-31.12.) zeigen.
_TERMIN_ZUSATZ = """
    WHERE t.datum <= $bis AND coalesce(t.bis_datum, t.datum) >= $von
    OPTIONAL MATCH (p:Person)-[v:VERANTWORTLICH_FUER]->(a)
    OPTIONAL MATCH (a)-[:BETRIFFT]->(b:Person)
    OPTIONAL MATCH (a)<-[:ERLEDIGUNG_ZU_AUFGABE]-(e:Erledigung)-[:ERLEDIGUNG_ZU_TERMIN]->(t)
    OPTIONAL MATCH (e)-[:ERLEDIGT_DURCH]->(d:Person)
    RETURN a.id AS aufgabe_id, t.id AS termin_id, a.name AS aufgabe, a.kategorie AS kategorie,
           t.datum AS datum, t.bis_datum AS bis_datum, t.ort AS ort, t.beginn AS beginn,
           t.dauer_minuten AS dauer_minuten,
           p.name AS verantwortlich, v.vorlaufzeit_tage AS vorlauf,
           b.name AS betroffen, {kontext} AS kontext,
           e.status AS status, d.name AS erledigt_von, a.rueckmeldung AS rueckmeldung
"""

TERMIN_QUERIES = [
    # Direkte Termine einer Aufgabe (einmalige Termine, Kalender-Import)
    "MATCH (a:Aufgabe)-[:AUFGABE_HAT_TERMIN]->(t:Termin)" + _TERMIN_ZUSATZ.format(kontext="null"),
    # Termine, die ueber eine Ressource haengen (Muellkalender)
    "MATCH (a:Aufgabe)-[:BEZIEHT_SICH_AUF]->(r:Ressource)-[:RESSOURCE_HAT_TERMIN]->(t:Termin)"
    + _TERMIN_ZUSATZ.format(kontext="r.name"),
]


def _abgeleiteter_status(datum: date, heute: date, rueckmeldung: bool = True) -> str:
    # Ohne Rueckmeldung weiss niemand, ob es erledigt ist -- also weder offen noch verpasst.
    if rueckmeldung is False:
        return "ohne_rueckmeldung"
    if datum >= heute:
        return "offen"
    return "verpasst" if datum >= ERFASSUNG_SEIT else "unbekannt"


def _termine_im_zeitraum(von: date, bis: date, person: str = "") -> list[dict]:
    """Alle Termine zwischen von und bis, je Aufgabe und Termin ein Eintrag, mit Status.

    Gespeichert ist nur "erledigt" oder "entfaellt". Alles andere wird hier abgeleitet:
    ohne Erledigung ist ein Termin "offen", solange sein Tag nicht vorbei ist, danach
    "verpasst" -- oder "unbekannt", wenn er vor ERFASSUNG_SEIT lag.
    """
    heute = date.today()
    eintraege: dict[tuple, dict] = {}
    for cypher in TERMIN_QUERIES:
        result = _conn.execute(cypher, {"von": von, "bis": bis})
        spalten = result.get_column_names()
        while result.has_next():
            zeile = dict(zip(spalten, result.get_next()))
            eintrag = eintraege.setdefault(
                (zeile["aufgabe_id"], zeile["termin_id"]),
                {
                    "aufgabe": zeile["aufgabe"],
                    "aufgabe_id": zeile["aufgabe_id"],
                    "termin_id": zeile["termin_id"],
                    "kategorie": zeile["kategorie"],
                    "datum": zeile["datum"].isoformat(),
                    "bis_datum": zeile["bis_datum"].isoformat() if zeile["bis_datum"] else "",
                    "tage_bis": (zeile["datum"] - heute).days,
                    "ort": zeile["ort"] or "",
                    "beginn": zeile["beginn"] or "",
                    "dauer_minuten": zeile["dauer_minuten"] or 0,
                    "kontext": zeile["kontext"],
                    # Mehrtaegig: offen bis zum letzten Tag, nicht schon ab dem zweiten verpasst.
                    "status": zeile["status"] or _abgeleiteter_status(
                        zeile["bis_datum"] or zeile["datum"], heute, zeile["rueckmeldung"]),
                    "erledigt_von": zeile["erledigt_von"],
                    "personen": [],
                    "vorlauf": {},
                    "betroffene": [],
                },
            )
            if zeile["verantwortlich"]:
                eintrag["vorlauf"][zeile["verantwortlich"]] = zeile["vorlauf"]
            # Die OPTIONAL MATCH erzeugen ein Kreuzprodukt aus Verantwortlichen und
            # Betroffenen -- deshalb jeden Namen nur einmal aufnehmen.
            for feld, liste in (("verantwortlich", "personen"), ("betroffen", "betroffene")):
                name = zeile[feld]
                if name and name not in eintrag[liste]:
                    eintrag[liste].append(name)

    nach_termin: dict[str, list[dict]] = {}
    for eintrag in eintraege.values():
        eintrag["ressourcen"] = []
        nach_termin.setdefault(eintrag["termin_id"], []).append(eintrag)
    for b in _belegungen(von, bis):
        for eintrag in nach_termin.get(b["termin_id"], []):
            eintrag["ressourcen"].append(b["ressource"])

    liste = list(eintraege.values())
    if person:
        # Eine Person gehoert dazu, wenn sie zustaendig ist, wenn es um sie geht oder wenn
        # sie es erledigt hat -- "was hat Anna gemacht" soll auch Aufgaben zeigen, die
        # eigentlich jemand anderem zugeordnet waren.
        gesucht = person.strip().lower()
        liste = [e for e in liste
                 if any(n.lower() == gesucht
                        for n in e["personen"] + e["betroffene"] + [e["erledigt_von"] or ""])]
    liste.sort(key=lambda e: (e["datum"], e["beginn"], e["aufgabe"]))
    return liste


@app.get("/api/anstehend")
def anstehend():
    tage = int(request.args.get("tage", 7))
    heute = date.today()
    bis = heute + timedelta(days=tage)
    liste = _termine_im_zeitraum(heute, bis, request.args.get("person") or "")
    return jsonify({"von": heute.isoformat(), "bis": bis.isoformat(), "eintraege": liste,
                    **_kalender_stand()})


@app.get("/api/rueckblick")
def rueckblick():
    """Was in den letzten Tagen anstand -- und ob es erledigt, entfallen oder verpasst ist."""
    tage = int(request.args.get("tage", 7))
    heute = date.today()
    von = heute - timedelta(days=tage)
    liste = _termine_im_zeitraum(von, heute, request.args.get("person") or "")
    zusammenfassung = {status: sum(1 for e in liste if e["status"] == status)
                       for status in ("erledigt", "entfaellt", "verpasst", "offen", "unbekannt",
                                      "ohne_rueckmeldung")}
    return jsonify({"von": von.isoformat(), "bis": heute.isoformat(), "eintraege": liste,
                    "zusammenfassung": zusammenfassung, **_kalender_stand()})


def _termine_der_aufgabe_am(aufgabe_id: str, datum: str, ressource_id: str = "") -> list[str]:
    """IDs aller Termine einer Aufgabe an einem Tag -- direkt oder ueber eine Tonne."""
    ids = []
    for cypher in (
        """MATCH (a:Aufgabe {id: $aid})-[:AUFGABE_HAT_TERMIN]->(t:Termin)
           WHERE t.datum = date($datum) AND $rid = '' RETURN t.id""",
        """MATCH (a:Aufgabe {id: $aid})-[:BEZIEHT_SICH_AUF]->(r:Ressource)
                 -[:RESSOURCE_HAT_TERMIN]->(t:Termin)
           WHERE t.datum = date($datum) AND ($rid = '' OR r.id = $rid) RETURN t.id""",
    ):
        result = _conn.execute(cypher, {"aid": aufgabe_id, "datum": datum, "rid": ressource_id})
        while result.has_next():
            ids.append(result.get_next()[0])
    return ids


def _naechste_termine(aufgabe_id: str, datum: str) -> list[str]:
    """Die Termine rund um ein Datum -- damit eine KI, die den Tag verfehlt hat (Muell
    wird am Vorabend rausgestellt), den richtigen findet, statt aufzugeben."""
    naechste = set()
    for weg in ("(a)-[:AUFGABE_HAT_TERMIN]->(t:Termin)",
                "(a)-[:BEZIEHT_SICH_AUF]->(:Ressource)-[:RESSOURCE_HAT_TERMIN]->(t:Termin)"):
        result = _conn.execute(
            f"""MATCH (a:Aufgabe {{id: $aid}}), {weg}
                WHERE t.datum >= date($datum) - INTERVAL('7 days')
                  AND t.datum <= date($datum) + INTERVAL('7 days')
                RETURN DISTINCT t.datum""",
            {"aid": aufgabe_id, "datum": datum},
        )
        while result.has_next():
            naechste.add(result.get_next()[0].isoformat())
    return sorted(naechste)


@app.post("/api/erledigungen")
def setze_erledigung():
    """Festhalten, dass eine Aufgabe an einem Termin erledigt wurde (oder entfiel).

    Body: {"aufgabe_id", "datum", "status": "erledigt"|"entfaellt", "person_id"?,
           "notiz"?, "ressource_id"?}
    Ohne ressource_id gilt es fuer alle Termine der Aufgabe an diesem Tag -- "Muell ist
    draussen" betrifft alle Tonnen, die an dem Tag abgeholt werden.
    """
    body = request.get_json(force=True)
    aufgabe_id = (body.get("aufgabe_id") or "").strip()
    datum = (body.get("datum") or "").strip()
    status = (body.get("status") or "erledigt").strip().lower()
    person_id = (body.get("person_id") or "").strip()
    ressource_id = (body.get("ressource_id") or "").strip()
    if not aufgabe_id or not datum:
        return jsonify({"error": "Aufgabe und Datum sind erforderlich."}), 400
    if status not in ERLEDIGUNG_STATUS:
        return jsonify({"error": f"Status '{status}' unbekannt, erlaubt: {', '.join(ERLEDIGUNG_STATUS)}."}), 400
    try:
        date.fromisoformat(datum)
    except ValueError:
        return jsonify({"error": f"Datum '{datum}' nicht lesbar, erwartet YYYY-MM-DD."}), 400

    aufgabe = _conn.execute("MATCH (a:Aufgabe {id: $id}) RETURN a.name", {"id": aufgabe_id})
    if not aufgabe.has_next():
        return jsonify({"error": f"Aufgabe {aufgabe_id} nicht gefunden."}), 404
    aufgabe_name = aufgabe.get_next()[0]
    person_name = None
    if person_id:
        person = _conn.execute("MATCH (p:Person {id: $id}) RETURN p.name", {"id": person_id})
        if not person.has_next():
            return jsonify({"error": f"Person {person_id} nicht gefunden."}), 404
        person_name = person.get_next()[0]

    termine = _termine_der_aufgabe_am(aufgabe_id, datum, ressource_id)
    if not termine:
        return jsonify({
            "error": f"'{aufgabe_name}' hat am {datum} keinen Termin.",
            "termine_in_der_naehe": _naechste_termine(aufgabe_id, datum),
        }), 404

    zeitpunkt = datetime.now()

    def schreiben():
        for termin_id in termine:
            # Eine Erledigung je Aufgabe und Termin: erneutes Festhalten ersetzt die alte.
            erl_id = f"erl-{aufgabe_id}-{termin_id}"
            _conn.execute("MATCH (e:Erledigung {id: $id}) DETACH DELETE e", {"id": erl_id})
            _conn.execute(
                """CREATE (:Erledigung {id: $id, status: $status, zeitpunkt: $zeit, notiz: $notiz})""",
                {"id": erl_id, "status": status, "zeit": zeitpunkt,
                 "notiz": (body.get("notiz") or "").strip()},
            )
            _conn.execute(
                """MATCH (e:Erledigung {id: $eid}), (t:Termin {id: $tid}), (a:Aufgabe {id: $aid})
                   CREATE (e)-[:ERLEDIGUNG_ZU_TERMIN]->(t), (e)-[:ERLEDIGUNG_ZU_AUFGABE]->(a)""",
                {"eid": erl_id, "tid": termin_id, "aid": aufgabe_id},
            )
            if person_id:
                _conn.execute(
                    """MATCH (e:Erledigung {id: $eid}), (p:Person {id: $pid})
                       CREATE (e)-[:ERLEDIGT_DURCH]->(p)""",
                    {"eid": erl_id, "pid": person_id},
                )

    _in_transaktion(schreiben)
    return jsonify({"aufgabe": aufgabe_name, "datum": datum, "status": status,
                    "erledigt_von": person_name, "termine": len(termine)}), 201


@app.delete("/api/erledigungen")
def loesche_erledigung():
    """Eine Erledigung zuruecknehmen -- der Termin gilt dann wieder als offen/verpasst."""
    body = request.get_json(force=True)
    aufgabe_id = (body.get("aufgabe_id") or "").strip()
    datum = (body.get("datum") or "").strip()
    if not aufgabe_id or not datum:
        return jsonify({"error": "Aufgabe und Datum sind erforderlich."}), 400
    termine = _termine_der_aufgabe_am(aufgabe_id, datum, (body.get("ressource_id") or "").strip())
    for termin_id in termine:
        _conn.execute("MATCH (e:Erledigung {id: $id}) DETACH DELETE e",
                      {"id": f"erl-{aufgabe_id}-{termin_id}"})
    return jsonify({"zurueckgesetzt": len(termine)})


# --- Erinnerungen: der Server erinnert von selbst, zugestellt ueber Home Assistant ---
# Die Planung steckt in erinnerungen.py. Hier: welche Termine, was schon gesendet wurde,
# und die Schleife, die jede Minute nachsieht.

_erinnerungs_zustand: dict = {"letzter_lauf": None, "letzter_fehler": None, "aufgeschoben": {}}
# Scheitert die Zustellung (Home Assistant nicht erreichbar, Dienstname falsch), wird es
# erst nach dieser Pause erneut versucht -- sonst jede Minute derselbe Fehler.
ERINNERUNG_WIEDERHOLEN_NACH = timedelta(minutes=10)
ERINNERUNG_VORAUS_TAGE = 14


def _rollen() -> dict[str, str]:
    result = _conn.execute("MATCH (p:Person) RETURN p.name, p.rolle")
    rollen = {}
    while result.has_next():
        name, rolle = result.get_next()
        rollen[name] = rolle
    return rollen


def _erinnerungsplan(jetzt: datetime, einstellungen: dict) -> list[dict]:
    heute = jetzt.date()
    eintraege = _termine_im_zeitraum(heute, heute + timedelta(days=ERINNERUNG_VORAUS_TAGE))
    return plane(eintraege, _rollen(), einstellungen)


def _schon_gesendet(ids: list[str]) -> set[str]:
    if not ids:
        return set()
    result = _conn.execute("MATCH (e:Erinnerung) WHERE e.id IN $ids RETURN e.id", {"ids": ids})
    gesendet = set()
    while result.has_next():
        gesendet.add(result.get_next()[0])
    return gesendet


def erinnerungen_senden(jetzt: datetime | None = None) -> list[dict]:
    """Sendet, was jetzt faellig und noch nicht gesendet ist. Gibt das Gesendete zurueck."""
    jetzt = jetzt or datetime.now()
    einstellungen = lade_einstellungen()
    aufgeschoben = _erinnerungs_zustand["aufgeschoben"]

    def offene():
        dran = faellige(_erinnerungsplan(jetzt, einstellungen), jetzt)
        gesendet = _schon_gesendet([x["id"] for x in dran])
        return [x for x in dran if x["id"] not in gesendet and aufgeschoben.get(x["id"], jetzt) <= jetzt]

    if not offene():
        return []
    # Vor dem Senden den Kalender auffrischen: ein gerade verschobener Termin soll nicht
    # mit der alten Uhrzeit angekuendigt werden. Nur hier, nicht jede Minute.
    kalender_abgleichen(max_alter=SYNC_BEI_ABFRAGE)

    gruppen: dict[tuple, list] = {}
    for x in offene():
        gruppen.setdefault((x["person"], x["art"]), []).append(x)

    protokoll = []
    for (person, _art), gruppe in gruppen.items():
        titel, text = nachricht(gruppe, jetzt)
        try:
            # Nur Ueberholtes in der Gruppe: nichts zu senden, trotzdem verbuchen.
            kanal = sende(person, titel, text, einstellungen) if text else "ueberholt"
        except Exception as fehler:
            _erinnerungs_zustand["letzter_fehler"] = (
                f"{jetzt:%d.%m. %H:%M} an {person}: {type(fehler).__name__} {fehler}")
            print(f"Erinnerung nicht zugestellt: {_erinnerungs_zustand['letzter_fehler']}", flush=True)
            for x in gruppe:
                aufgeschoben[x["id"]] = jetzt + ERINNERUNG_WIEDERHOLEN_NACH
            continue
        with _schreib_lock:
            for x in gruppe:
                _conn.execute(
                    """CREATE (:Erinnerung {id: $id, art: $art, person: $person, termin_id: $tid,
                                            faellig: $faellig, gesendet: $gesendet,
                                            kanal: $kanal, text: $text})""",
                    {"id": x["id"], "art": x["art"], "person": person,
                     "tid": x["eintrag"]["termin_id"], "faellig": x["faellig"], "gesendet": jetzt,
                     "kanal": "ueberholt" if x.get("ueberholt") else kanal, "text": text},
                )
                aufgeschoben.pop(x["id"], None)
        protokoll.append({"person": person, "kanal": kanal, "text": text})
    return protokoll


def _erinnerungs_schleife() -> None:
    """Jede Minute nachsehen. Einmal am Tag alte Protokolleintraege aufraeumen."""
    zuletzt_aufgeraeumt = None
    while True:
        jetzt = datetime.now()
        try:
            erinnerungen_senden(jetzt)
            if zuletzt_aufgeraeumt != jetzt.date():
                with _schreib_lock:
                    _conn.execute("MATCH (e:Erinnerung) WHERE e.gesendet < $grenze DELETE e",
                                  {"grenze": jetzt - timedelta(days=90)})
                zuletzt_aufgeraeumt = jetzt.date()
        except Exception as fehler:
            _erinnerungs_zustand["letzter_fehler"] = f"{jetzt:%d.%m. %H:%M} {type(fehler).__name__}: {fehler}"
            print(f"Erinnerungsschleife: {_erinnerungs_zustand['letzter_fehler']}", flush=True)
        _erinnerungs_zustand["letzter_lauf"] = jetzt
        time.sleep(60)


@app.get("/api/erinnerungen")
def erinnerungen_vorschau():
    """Was demnaechst an wen geht und was zuletzt gesendet wurde."""
    tage = int(request.args.get("tage", 2))
    jetzt = datetime.now()
    einstellungen = lade_einstellungen()
    plan = _erinnerungsplan(jetzt, einstellungen)
    gesendet_ids = _schon_gesendet([x["id"] for x in plan])
    bis = jetzt + timedelta(days=tage)
    geplant = [
        {"faellig": x["faellig"].isoformat(timespec="minutes"), "person": x["person"],
         "art": x["art"], "kanal": kanal_fuer(x["person"], einstellungen),
         "text": nachricht([x], max(jetzt, x["faellig"]))[1]}
        for x in plan
        if x["id"] not in gesendet_ids and x["faellig"] <= bis and jetzt < x["relevant_bis"]
    ]
    result = _conn.execute(
        """MATCH (e:Erinnerung) WHERE e.kanal <> 'ueberholt'
           RETURN e.gesendet, e.person, e.kanal, e.text ORDER BY e.gesendet DESC LIMIT 20""")
    zuletzt = []
    while result.has_next():
        gesendet, person, kanal, text = result.get_next()
        eintrag = {"gesendet": gesendet.isoformat(timespec="minutes"), "person": person,
                   "kanal": kanal, "text": text}
        # Eine Nachricht mit mehreren Zeilen erzeugt mehrere Protokolleintraege.
        if eintrag not in zuletzt:
            zuletzt.append(eintrag)
    lauf = _erinnerungs_zustand["letzter_lauf"]
    return jsonify({
        "geplant": geplant,
        "zuletzt_gesendet": zuletzt,
        "zeiten": {k: einstellungen[k] for k in ("abend", "morgen", "stunden_vorher")},
        "empfaenger": {name: kanal_fuer(name, einstellungen) for name in _rollen()},
        "letzter_lauf": lauf.isoformat(timespec="seconds") if lauf else None,
        "letzter_fehler": _erinnerungs_zustand["letzter_fehler"],
    })


@app.post("/api/erinnerungen/testen")
def erinnerung_testen():
    """Schickt einer Person eine Testnachricht -- zum Pruefen der Home-Assistant-Anbindung."""
    person = (request.get_json(force=True).get("person") or "").strip()
    if person not in _rollen():
        return jsonify({"error": f"Person '{person}' nicht gefunden."}), 404
    einstellungen = lade_einstellungen()
    try:
        kanal = sende(person, "ontoFam", "Test: Erinnerungen kommen an.", einstellungen)
    except Exception as fehler:
        return jsonify({"error": f"{type(fehler).__name__}: {fehler}",
                        "kanal": kanal_fuer(person, einstellungen)}), 502
    return jsonify({"person": person, "kanal": kanal})


@app.get("/api/schema")
def get_schema():
    """Schema des Graphen -- die Vorlage, aus der eine KI ihre Abfragen baut."""
    with _read_lock:
        return jsonify({"text": schema_als_text(_read_conn), **beschreibe_schema(_read_conn)})


@app.post("/api/query")
def run_query():
    cypher = (request.get_json(force=True).get("cypher") or "").strip()
    try:
        with _read_lock:
            return jsonify(fuehre_lesend_aus(_read_conn, cypher))
    except (ValueError, RuntimeError) as fehler:
        # Syntaxfehler und abgewiesene Schreibversuche kommen hier an. Die
        # Originalmeldung weitergeben: für die KI ist sie die beste Korrekturhilfe.
        return jsonify({"error": str(fehler)}), 400


if __name__ == "__main__":
    # Daemon: der Thread endet mit dem Server, statt ihn am Beenden zu hindern.
    threading.Thread(target=_hintergrund_sync, daemon=True, name="kalender-sync").start()
    threading.Thread(target=_erinnerungs_schleife, daemon=True, name="erinnerungen").start()
    threading.Thread(target=_kalender_schreib_schleife, daemon=True, name="familienkalender").start()
    def _beenden(*_):
        # Home Assistant stoppt das Add-on mit SIGTERM (auch vor jedem Backup). Vorher
        # das Write-Ahead-Log in die Datenbankdatei schreiben: dann ist kuzu_db allein
        # vollstaendig und laesst sich kopieren oder sichern.
        if _schreib_lock.acquire(timeout=10):
            _conn.execute("CHECKPOINT")
        os._exit(0)

    signal.signal(signal.SIGTERM, _beenden)
    host = os.environ.get("ONTOFAM_HOST", "127.0.0.1")
    port = int(os.environ.get("ONTOFAM_PORT", 5000))
    try:
        from waitress import serve
    except ImportError:
        # Auf dem PC reicht der Entwicklungsserver. Kein debug=True: dessen Konsole
        # fuehrt beliebigen Python-Code aus. use_reloader=False: der Reloader startet
        # den Prozess doppelt -- nur ein Prozess darf die Kuzu-Datenbank oeffnen.
        app.run(host=host, port=port, use_reloader=False)
    else:
        # Im Add-on: waitress statt Entwicklungsserver.
        serve(app, host=host, port=port, threads=8)
