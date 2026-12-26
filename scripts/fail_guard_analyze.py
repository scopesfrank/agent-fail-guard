#!/usr/bin/env python3
"""Fail-Guard Analyse (DESIGN.md v1.5): Signatur, Klasse, Korrelation, Trend, Report.

Zeitkonvention (v1.5 §4): jeder ts wird beim Parsen nach _TZ normalisiert (ts ohne
Offset gilt als Maschinenzone); jeder Vergleich (Fenster, Vorperiode, 24-h-Korrelation)
laeuft nur auf den normalisierten Werten. Redaktion (v1.5 §4): Sicherheitsnetz beim
Einlesen jeder Zeile ist idempotent - Signatur und Beispiel entstehen auf dem
redigierten Text. Ein-Lesung (v1.5 §3B): lade_events() wird genau einmal aufgerufen.

Liest events.jsonl (Standard: $FAIL_GUARD_HOME/events.jsonl, sonst
<Datenordner>/events.jsonl - harness-neutral, per --events ueberschreibbar) und
schreibt
  fail-guard/reports/fail_guard_YYYY-MM-DD.md
  fail-guard/reports/fail_guard_YYYY-MM-DD.json      (Schema fail-guard-report/1)

Fenster: letzte 7 Tage (--tage N) oder --seit YYYY-MM-DD; Vorperiode ist das gleich
lange Fenster davor. --bezugsdatum setzt den Bezugstag fest (Test/Wiederholung).

Retention v1.3: analyze rotiert NIE und schreibt nichts ausser dem Report; es gibt
kein Archiv mehr (events.older.jsonl existiert nicht). Verworfen wird ausschliesslich
in fail_guard_collect.py unter der Schreibsperre. Die verworfene Zahl steht in
ingest_state.json["letzter_lauf"]["verworfen"] und wird ueber --state gelesen
(Standard ingest_state.json neben events.jsonl; fehlend/unlesbar = 0, fail-open).
Sie erscheint nur bei N > 0 als Eintrag in hinweise[] - totals.rotated_out gibt es
nicht mehr (weder in totals noch im Report-Kopf).

Trend v1.3: Vorperiode ist verfuegbar, solange Fenster + Vorperiode <= 60 Tage sind
(Konstante VORPERIODE_MAX_TAGE = 30) -> ab --tage N mit N > 30 weist der Report
trend_vorperiode: null plus hinweise-Eintrag aus.

hook_dropped v1.3: Sonder-Events zaehlen in quellen.hook_dropped, NICHT in
totals.events; totals.dropped_min ist die Summe der meta.dropped_min-Werte aller
hook_dropped-Events im Analyse-Fenster (fensterbezogen). Die Summe der quellen kann
dadurch groesser als totals.events sein (im Report ausgewiesen).

Schema-Validierung v1.2: Zeilen ohne v=1, ohne parsebaren ts oder mit unbekannter
quelle werden uebersprungen, gezaehlt und als totals.invalid_lines ausgewiesen
(fail-open, kein Abbruch). Zeilen mit doppelter event_id werden einmal gezaehlt.

Signatur (Reihenfolge fix): (1) Timestamps -> <TS> (2) Pfade -> <PFAD>
(3) [0-9a-f]{8,} -> <HEX> (4) \\b\\d+\\b -> <N> (5) lowercase, Leerzeichen
normalisieren, 200 Zeichen.

Klassifikation §13a, first-match, Regelreihenfolge DESIGN v1.2:
 1 quota_blocked (rate_limited, rate limit, 429, quota, kontingent, credit)
 2 turn_cap (turn_cap, turn limit, max_turns, budget, exit=6; kanban-outcome timed_out
   mit Merkmal outcome_basiert)
 3 contract_error (contract, preflight, auftrag, pfad fehlt, does not exist, marker)
 4 capability_blocked (permission denied, access denied, zugriff verweigert, device,
   credential, login, firewall)
 5 gate_failed (gate, messwert, abnahme, threshold)
 6 hypothesis_wrong (hypothese, widerlegt)
 7 technique_failed (nur explizit gemeldet)
 8 unclassified (alles andere)
Grenzfallregel v1.2 (file not found / no such file): Auftragskontext ueber text +
objekt + meta gemeinsam (auftrag|preflight|contract|pfad). Treffer -> contract_error;
kein Treffer -> unclassified und SOFORT modellkandidat: true (nicht erst ab 2).

Cross-Source-Korrelation v1.2: gleicher objekt + gleiche Signatur + Zeitdifferenz
<= 24 h -> ein Vorkommen im Report, Quellenliste db|hook, kanonische Quelle = DB
(DB gewinnt). Regel gilt nur im Report, nicht im Store.

Aufruf:
  python scripts/fail_guard_analyze.py
  python scripts/fail_guard_analyze.py --tage 14
  python scripts/fail_guard_analyze.py --seit 2026-12-01 --json
  python scripts/fail_guard_analyze.py --bezugsdatum 2026-12-26

Exitcodes (v1.2): 0 = Report erzeugt (auch mit Befunden) | 1 = Eingabefehler (Args)
| 2 = Werkzeugfehler (stderr, kein Traceback). stdlib-only, kein Netz.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, time as dtime, timedelta, timezone, tzinfo
from pathlib import Path

_SELBST = Path(__file__).resolve()
_ROOT = _SELBST.parent.parent
_HOME = Path(os.path.expanduser("~"))


def datenordner() -> Path:
    """Harness-neutraler Datenordner (kein Harness-Name im Pfad).

    Reihenfolge: $FAIL_GUARD_HOME, sonst %LOCALAPPDATA%/fail-guard (Windows),
    sonst $XDG_DATA_HOME/fail-guard, sonst ~/.local/share/fail-guard.
    """
    roh = os.environ.get("FAIL_GUARD_HOME")
    if roh:
        return Path(roh).expanduser()
    if os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "fail-guard"
    if os.environ.get("XDG_DATA_HOME"):
        return Path(os.environ["XDG_DATA_HOME"]) / "fail-guard"
    return _HOME / ".local" / "share" / "fail-guard"


DATA_STD = datenordner()
EVENTS_STD = DATA_STD / "events.jsonl"
REPORTS_STD = _ROOT / "fail-guard" / "reports"

SCHEMA = "fail-guard-report/1"
TOP_N = 20
BEISPIEL_MAX = 160
VORPERIODE_MAX_TAGE = 30
_TZ: tzinfo = datetime.now().astimezone().tzinfo or timezone.utc

QUELLEN_BEKANNT = ("cron_exec", "kanban_run", "hook_tool", "hook_kanban", "hook_dropped")
DB_QUELLEN = ("cron_exec", "kanban_run")
HOOK_QUELLEN = ("hook_tool", "hook_kanban")
KORRELATION_SEKUNDEN = 24 * 3600

# --- Signatur-Regeln (Reihenfolge ist Teil der Spezifikation) ---------------
_TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?")
_PFAD_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"']*|(?<![\w:/*])/[^\s\"']+")
_HEX_RE = re.compile(r"[0-9a-f]{8,}")
_NUM_RE = re.compile(r"\b\d+\b")
_OFFSET_RE = re.compile(r"([+-]\d{2})(\d{2})$")

# --- §13a-Regeltabelle v1.2, first-match ------------------------------------
QUOTA_TRIGGER = ("rate_limited", "rate limit", "429", "quota", "kontingent", "credit")
TURN_CAP_TRIGGER = ("turn_cap", "turn limit", "max_turns", "budget", "exit=6")
CONTRACT_TRIGGER = ("contract", "preflight", "auftrag", "pfad fehlt", "does not exist", "marker")
CONTRACT_KONTEXT = ("auftrag", "preflight", "contract", "pfad")
CAPABILITY_TRIGGER = ("permission denied", "access denied", "zugriff verweigert", "device",
                      "credential", "login", "firewall")
GATE_TRIGGER = ("gate", "messwert", "abnahme", "threshold")
HYPOTHESE_TRIGGER = ("hypothese", "widerlegt")
TECHNIQUE_TRIGGER = ("technique_failed",)
DATEI_NICHT_GEFUNDEN = ("file not found", "no such file")

KLASSEN_NAME = ("quota_blocked", "turn_cap", "contract_error", "capability_blocked",
                "gate_failed", "hypothesis_wrong", "technique_failed", "unclassified")
UNCLASSIFIED = "unclassified"
KLASSEN_ORDNUNG = {k: i for i, k in enumerate(KLASSEN_NAME)}

VORSCHLAEGE = {
    "quota_blocked": "Kein Retry (§4a/§4b); Verteilung/Tagesdeckel pruefen; an den Betreiber melden.",
    "turn_cap": "Auftrag in Subtasks teilen (§13a); Budget/Zuschnitt anpassen.",
    "contract_error": "Preflight (§13a) um die betroffene Pruefung erweitern.",
    "capability_blocked": "Umgebungsentscheidung an den Betreiber (§13a); nicht umgehen (§4b).",
    "gate_failed": "Messwert/Schwellwert oder Auftrag pruefen.",
    "technique_failed": "Max. zwei variierte Versuche (§4), sonst Alternative/Eskalation.",
    "hypothesis_wrong": "Erkenntnis notieren, kein Fix.",
    "unclassified": "Kandidat fuer den woechentlichen Modell-Lauf (@debuggy, nur lesend).",
}
TURN_CAP_OUTCOME_ZUSATZ = (" Zusaetzlich (outcome_basiert): Infrastruktur-Timeout pruefen "
                           "(Wochenlauf).")

# --- Redaktion (DESIGN.md §4 v1.2.1, Reihenfolge fix: Bearer VOR Keyword) ----
_REDAKTION = (
    (re.compile(r"Bearer\s+\S+", re.I), "<REDACTED>"),
    (re.compile(r"[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "<REDACTED>"),
    (re.compile(r"(api[_-]?key|token|secret|password|passwd|authorization|bearer"
                r"|sk-[A-Za-z0-9_-]{8,})\s*[:=]?\s*\S*", re.I), "<REDACTED>"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "<MAIL>"),
)


class EingabeFehler(Exception):
    """Args-/Eingabefehler -> Exit 1."""


class WerkzeugFehler(Exception):
    """Werkzeug-/Lese-/Schreibfehler -> Exit 2."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # Args-Fehler = Exit 1
        self.print_usage(sys.stderr)
        print(f"{self.prog}: {message}", file=sys.stderr)
        raise SystemExit(1)


def redigiere(text: object) -> str:
    s = "" if text is None else str(text)
    for muster, ersatz in _REDAKTION:
        s = muster.sub(ersatz, s)
    return s


def signatur(text: object) -> str:
    """Deterministische Signatur einer Fehlermeldung (Regeln 1-5 in fester Folge)."""
    s = "" if text is None else str(text)
    s = _TS_RE.sub("<TS>", s)
    s = _PFAD_RE.sub("<PFAD>", s)
    s = _HEX_RE.sub("<HEX>", s)
    s = _NUM_RE.sub("<N>", s)
    s = " ".join(s.lower().split())
    return s[:200]


def _meta_text(meta: object) -> str:
    if not isinstance(meta, dict):
        return ""
    teile = []
    for key, wert in meta.items():
        if isinstance(wert, (str, int, float, bool)):
            teile.append(f"{key}={wert}")
    return " ".join(teile)


def klassifiziere(text: object, hinweis: object = "", objekt: object = "",
                  meta: object = None) -> tuple[str, bool, bool]:
    """§13a-Klasse (first-match), outcome_basiert und Sofort-Modellkandidat.

    Rueckgabe (klasse, outcome_basiert, modellkandidat_sofort).
    outcome_basiert ist nur gesetzt, wenn die Klasse turn_cap allein ueber den
    kanban-Outcome timed_out zustande kam (kein Text-Trigger).
    modellkandidat_sofort ist gesetzt beim Grenzfall file not found / no such file
    ohne Auftragskontext (DESIGN.md v1.2).
    """
    t = ("" if text is None else str(text)).lower()
    h = ("" if hinweis is None else str(hinweis)).lower()
    heu = f"{t} {h}"
    # Grenzfallregel v1.2: text + objekt + meta gemeinsam auf Auftragskontext pruefen
    kontext = f"{t} {('' if objekt is None else str(objekt)).lower()} {_meta_text(meta).lower()}"

    if any(x in heu for x in QUOTA_TRIGGER):
        return "quota_blocked", False, False
    if any(x in t for x in TURN_CAP_TRIGGER):
        return "turn_cap", False, False
    if "timed_out" in h:
        return "turn_cap", True, False
    if any(x in t for x in DATEI_NICHT_GEFUNDEN):
        if any(x in kontext for x in CONTRACT_KONTEXT):
            return "contract_error", False, False
        return UNCLASSIFIED, False, True
    if any(x in heu for x in CONTRACT_TRIGGER):
        return "contract_error", False, False
    if any(x in heu for x in CAPABILITY_TRIGGER):
        return "capability_blocked", False, False
    if any(x in heu for x in GATE_TRIGGER):
        return "gate_failed", False, False
    if any(x in heu for x in HYPOTHESE_TRIGGER):
        return "hypothesis_wrong", False, False
    if any(x in heu for x in TECHNIQUE_TRIGGER):
        return "technique_failed", False, False
    return UNCLASSIFIED, False, False


def _parse_ts(wert: object) -> datetime | None:
    if not isinstance(wert, str) or not wert.strip():
        return None
    s = wert.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        s2 = _OFFSET_RE.sub(r"\1:\2", s)
        if s2 == s:
            return None
        try:
            dt = datetime.fromisoformat(s2)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_TZ)
    return dt.astimezone(_TZ)


def _zeile_zu_event(zeile: str) -> dict | None:
    """Schema-Validierung: v=1, parsebarer ts, bekannte quelle. Sonst None."""
    try:
        obj = json.loads(zeile)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    v = obj.get("v")
    if not (v == 1 or v == "1"):
        return None
    ts = _parse_ts(obj.get("ts"))
    if ts is None:
        return None
    quelle = obj.get("quelle")
    if not isinstance(quelle, str) or quelle not in QUELLEN_BEKANNT:
        return None
    text = obj.get("text")
    hinweis = obj.get("klassen_hinweis")
    meta = obj.get("meta")
    eid = obj.get("event_id")
    # HINWEIS H5: dieselbe Normalisierungskette wie collect.saeubern (redigieren,
    # Zeilenumbrueche/Tabs zu Leerzeichen, Kuerzung auf 500 Zeichen).
    text_fertig = redigiere(str(text or ""))
    for alt, neu in (("\r\n", " "), ("\n", " "), ("\r", " "), ("\t", " ")):
        text_fertig = text_fertig.replace(alt, neu)
    text_fertig = text_fertig.strip()[:500]
    return {
        "ts": ts,
        "quelle": quelle,
        "event_id": str(eid) if isinstance(eid, str) and eid else "",
        "referenz": str(obj.get("referenz") or ""),
        "objekt": str(obj.get("objekt") or ""),
        "klassen_hinweis": str(hinweis or ""),
        "text": text_fertig,
        "meta": meta if isinstance(meta, dict) else {},
    }


def lade_events(pfad: Path) -> tuple[list[dict], int, int, bool]:
    """Events lesen (nur lesen - Rotation macht collect.py).

    Rueckgabe: (Events, invalid_lines, doppelte event_ids, Datei fehlte).
    """
    fehlte = not pfad.exists()
    if fehlte:
        return [], 0, 0, True
    if not pfad.is_file():
        raise EingabeFehler(f"events ist keine Datei: {pfad}")
    try:
        roh = pfad.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise WerkzeugFehler(f"events nicht lesbar ({pfad}): {exc}") from exc

    events: list[dict] = []
    ungueltig = 0
    dubletten = 0
    gesehen: set[str] = set()
    for zeile in roh.splitlines():
        if not zeile.strip():
            continue
        ev = _zeile_zu_event(zeile)
        if ev is None:
            ungueltig += 1
            continue
        if ev["event_id"]:
            if ev["event_id"] in gesehen:
                dubletten += 1
                continue
            gesehen.add(ev["event_id"])
        events.append(ev)
    return events, ungueltig, dubletten, fehlte


def lade_verworfen(state_pfad: Path) -> int:
    """Verworfene Zeilen (> 60 Tage) aus ingest_state["letzter_lauf"]["verworfen"].

    Nur lesend; fehlende oder unlesbare Datei = 0 (kein Abbruch, fail-open).
    """
    if not state_pfad.is_file():
        return 0
    try:
        daten = json.loads(state_pfad.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return 0
    if not isinstance(daten, dict):
        return 0
    letzter = daten.get("letzter_lauf")
    if not isinstance(letzter, dict):
        return 0
    wert = letzter.get("verworfen")
    if isinstance(wert, bool) or not isinstance(wert, int):
        return 0
    return max(0, wert)


def baue_fenster(tage: int, seit: str | None, bezug: date) -> tuple[datetime, datetime, datetime]:
    """(Fensterbeginn, Fensterende, Beginn der Vorperiode)."""
    ende = datetime.combine(bezug, dtime(23, 59, 59, 999999), tzinfo=_TZ)
    if seit:
        try:
            tag = date.fromisoformat(seit)
        except ValueError as exc:
            raise EingabeFehler(f"--seit ist kein Datum YYYY-MM-DD: {seit!r}") from exc
        beginn = datetime.combine(tag, dtime(0, 0, 0), tzinfo=_TZ)
        if beginn > ende:
            raise EingabeFehler(f"--seit {seit} liegt nach dem Bezugsdatum {bezug.isoformat()}")
    else:
        if tage < 1:
            raise EingabeFehler("--tage muss >= 1 sein")
        beginn = ende - timedelta(days=tage)
    laenge = ende - beginn
    return beginn, ende, beginn - laenge


def _vorkommen(kern: dict, partner: list[dict]) -> dict:
    quellen = ["db"] if kern["quelle"] in DB_QUELLEN else ["hook"]
    if partner and "hook" not in quellen:
        quellen.append("hook")
    return {
        "signatur": kern["signatur"],
        "klasse": kern["klasse"],
        "outcome_basiert": kern["outcome_basiert"],
        "modellkandidat_sofort": kern["modellkandidat_sofort"],
        "ts": kern["ts"],
        "quelle": kern["quelle"],
        "quellen": quellen,
        "objekt": kern["objekt"],
        "klassen_hinweis": kern["klassen_hinweis"],
        "referenz": kern["referenz"],
        "text": kern["text"],
        "event_ids": [kern["event_id"]] + [p["event_id"] for p in partner],
    }


def vorkommen_bilden(events: list[dict]) -> list[dict]:
    """Cross-Source-Korrelation v1.2: Hook-Vorkommen im 24-h-Umkreis eines DB-Vorkommens
    desselben objekts und derselben Signatur gehen in diesem auf (DB gewinnt)."""
    gruppen: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for ev in events:
        gruppen[(ev["objekt"], ev["signatur"])].append(ev)

    ergebnis: list[dict] = []
    for evs in gruppen.values():
        evs.sort(key=lambda x: x["ts"])
        db_evs = [e for e in evs if e["quelle"] in DB_QUELLEN]
        offen = [e for e in evs if e["quelle"] in HOOK_QUELLEN]
        for db in db_evs:
            partner = [h for h in offen
                       if abs((h["ts"] - db["ts"]).total_seconds()) <= KORRELATION_SEKUNDEN]
            verbraucht = {id(h) for h in partner}
            offen = [h for h in offen if id(h) not in verbraucht]
            ergebnis.append(_vorkommen(db, partner))
        for h in offen:
            ergebnis.append(_vorkommen(h, []))
    ergebnis.sort(key=lambda x: x["ts"])
    return ergebnis


def analysiere(im_fenster: list[dict], vorperiode: list[dict],
               trend_verfuegbar: bool = True) -> dict:
    """Klassen, Signaturen (nach Korrelation), Trend, Wiederholfall, Modellkandidat."""
    occ = vorkommen_bilden(im_fenster)
    occ_vor = vorkommen_bilden(vorperiode)
    vor_zaehler = Counter(o["signatur"] for o in occ_vor)

    gruppen: dict[str, list[dict]] = defaultdict(list)
    for o in occ:
        gruppen[o["signatur"]].append(o)

    eintraege: list[dict] = []
    outcome_basiert: dict[str, bool] = {}
    for sig, os_ in gruppen.items():
        anzahl = len(os_)
        klasse = max(Counter(o["klasse"] for o in os_).items(),
                     key=lambda kv: (kv[1], -KLASSEN_ORDNUNG.get(kv[0], 99)))[0]
        kern = next(o for o in os_ if o["klasse"] == klasse)
        outcome_basiert[sig] = any(o["outcome_basiert"] for o in os_)
        sofort = any(o["modellkandidat_sofort"] for o in os_)
        eintraege.append({
            "sig": sig,
            "klasse": klasse,
            "anzahl": anzahl,
            "trend_vorperiode": vor_zaehler.get(sig, 0) if trend_verfuegbar else None,
            "wiederholfall": anzahl >= 3,
            "modellkandidat": sofort or (klasse == UNCLASSIFIED and anzahl >= 2),
            "beispiel": {
                "ts": kern["ts"].isoformat(timespec="seconds"),
                "quelle": kern["quelle"],
                "quellen": kern["quellen"],
                "objekt": kern["objekt"],
                "klassen_hinweis": kern["klassen_hinweis"],
                "referenz": kern["referenz"],
                "text": redigiere(kern["text"])[:BEISPIEL_MAX],
            },
        })
    eintraege.sort(key=lambda x: (-x["anzahl"], x["sig"]))

    klassen_zaehler = Counter(o["klasse"] for o in occ)
    klassen = [{"klasse": k, "anzahl": n}
               for k, n in sorted(klassen_zaehler.items(),
                                  key=lambda kv: (-kv[1], KLASSEN_ORDNUNG.get(kv[0], 99)))]

    vorschlaege = []
    for i, k in enumerate(klassen, 1):
        klasse = k["klasse"]
        belege = [s["sig"] for s in eintraege if s["klasse"] == klasse][:5]
        vorschlag = VORSCHLAEGE.get(klasse, "")
        if klasse == "turn_cap" and any(outcome_basiert.get(s["sig"], False)
                                        for s in eintraege if s["klasse"] == klasse):
            vorschlag += TURN_CAP_OUTCOME_ZUSATZ
        vorschlaege.append({"nr": i, "klasse": klasse, "vorschlag": vorschlag, "beleg": belege})

    return {"vorkommen": occ, "klassen": klassen, "signaturen": eintraege,
            "vorschlaege": vorschlaege}


def _md(text: object) -> str:
    return str(text).replace("`", "'").replace("|", "\\|")


def report_md(bericht: dict, events_datei: str, zusatz: dict) -> str:
    z = zusatz
    zeilen: list[str] = []
    add = zeilen.append
    t = bericht["totals"]
    q = bericht["quellen"]

    add(f"# Fail-Guard Report {z['bezugsdatum']}")
    add("")
    add(f"- Zeitraum: {bericht['fenster']['von']} bis {bericht['fenster']['bis']} ({z['tage']} Tage)")
    add(f"- Vorperiode: {z['vor_von']} bis {z['vor_bis']}")
    add(f"- Events im Fenster: {t['events']}")
    add("- Quellen: " + ", ".join(f"{k} {v}" for k, v in q.items() if v)
        + ("" if any(q.values()) else "keine"))
    add("- Hinweis Quellen: die Summe der Quellen kann groesser als Events sein - "
        "hook_dropped ist eine Metrik (gezaehlte Drops), kein Fehlervorkommen, und "
        "zaehlt in quellen, nicht in totals.events")
    add(f"- invalid_lines: {t['invalid_lines']}")
    add(f"- dropped_min (hook_dropped im Fenster, Mindestwert): {t['dropped_min']}")
    if z["dubletten"]:
        add(f"- doppelte event_id (einmal gezaehlt): {z['dubletten']}")
    add(f"- Datenbasis: {events_datei}" + (" (Datei fehlt)" if z["fehlt"] else ""))
    if bericht["hinweise"]:
        add("")
        add("## Hinweise")
        add("")
        for h in bericht["hinweise"]:
            add(f"- {h}")
    add("")
    add("## Klassenverteilung")
    add("")
    if bericht["klassen"]:
        gesamt = sum(k["anzahl"] for k in bericht["klassen"]) or 1
        add("| Klasse | Anzahl | Anteil |")
        add("|---|---|---|")
        for k in bericht["klassen"]:
            add(f"| {k['klasse']} | {k['anzahl']} | {k['anzahl'] * 100.0 / gesamt:.1f}% |")
    else:
        add("Keine Vorkommen im Fenster.")
    add("")
    add("## Top-Signaturen")
    add("")
    if bericht["signaturen"]:
        add("| # | Signatur | Klasse | Anzahl | Vorperiode | Trend | Wiederholfall | Modellkandidat |")
        add("|---|---|---|---|---|---|---|---|")
        for i, s in enumerate(bericht["signaturen"][:TOP_N], 1):
            if s["trend_vorperiode"] is None:
                vor, trend = "n/a", "n/a"
            else:
                vor = str(s["trend_vorperiode"])
                trend = f"{s['anzahl'] - s['trend_vorperiode']:+d}"
            add(f"| {i} | `{_md(s['sig'])}` | {s['klasse']} | {s['anzahl']} | "
                  f"{vor} | {trend} | {'ja' if s['wiederholfall'] else 'nein'} | "
                  f"{'ja' if s['modellkandidat'] else 'nein'} |")
        rest = len(bericht["signaturen"]) - TOP_N
        if rest > 0:
            add("")
            add(f"Weitere {rest} Signatur(en) im JSON-Report.")
        add("")
        add("### Beispiel-Events (Top-Signaturen)")
        add("")
        for i, s in enumerate(bericht["signaturen"][:TOP_N], 1):
            b = s["beispiel"]
            add(f"{i}. `{_md(s['sig'])}` ({s['anzahl']}x, Quellen: {'|'.join(b['quellen'])}) - "
                f"[{b['quelle']}] {b['ts']} ref={b['referenz']} objekt={b['objekt']} "
                f"hinweis={b['klassen_hinweis']}: {_md(b['text'])}")
    else:
        add("Keine Vorkommen im Fenster.")
    add("")
    add("## Verbesserungsvorschlaege")
    add("")
    if bericht["vorschlaege"]:
        for v in bericht["vorschlaege"]:
            add(f"{v['nr']}. **{v['klasse']}** - {v['vorschlag']}")
            belege = ", ".join(f"`{_md(x)}`" for x in v["beleg"])
            add(f"   - Beleg: {belege if belege else 'keine Signatur'}")
    else:
        add("Keine Vorkommen - keine Vorschlaege.")
    add("")
    add("## Modellkandidaten (Wochenlauf)")
    add("")
    kandidaten = [s for s in bericht["signaturen"] if s["modellkandidat"]]
    if kandidaten:
        for s in kandidaten:
            vor = "n/a" if s["trend_vorperiode"] is None else s["trend_vorperiode"]
            add(f"- `{_md(s['sig'])}` ({s['anzahl']}x, {s['klasse']}, "
                f"Vorperiode {vor})")
    else:
        add("Keine.")
    add("")
    return "\n".join(zeilen)


def main(argv: list[str] | None = None) -> int:
    ap = _Parser(
        prog="fail_guard_analyze",
        description="Fail-Guard: Signatur/Klasse/Korrelation/Trend aus events.jsonl und Report erzeugen",
    )
    ap.add_argument("--events", default=str(EVENTS_STD), help=f"events.jsonl (Standard: {EVENTS_STD})")
    ap.add_argument("--state", default=None,
                    help="ingest_state.json fuer letzter_lauf.verworfen (Standard: neben events.jsonl)")
    ap.add_argument("--out-dir", default=str(REPORTS_STD), help=f"Report-Verzeichnis (Standard: {REPORTS_STD})")
    ap.add_argument("--tage", type=int, default=7, help="Fenster in Tagen (Standard: 7)")
    ap.add_argument("--seit", default=None, help="Fensterbeginn YYYY-MM-DD statt --tage")
    ap.add_argument("--bezugsdatum", default=None,
                    help="Bezugsdatum YYYY-MM-DD (Standard: heute; fuer Test/Wiederholung)")
    ap.add_argument("--json", action="store_true", help="Report-Daten als JSON auf stdout")
    a = ap.parse_args(argv)

    try:
        if a.bezugsdatum:
            try:
                bezug = date.fromisoformat(a.bezugsdatum)
            except ValueError as exc:
                raise EingabeFehler(f"--bezugsdatum ist kein Datum YYYY-MM-DD: {a.bezugsdatum!r}") from exc
        else:
            bezug = datetime.now(_TZ).date()

        beginn, ende, vor_beginn = baue_fenster(a.tage, a.seit, bezug)
        pfad = Path(a.events)
        events, ungueltig, dubletten, fehlte = lade_events(pfad)
        state_pfad = Path(a.state) if a.state else pfad.with_name("ingest_state.json")
        verworfen = lade_verworfen(state_pfad)
        if ungueltig:
            print(f"fail_guard_analyze: {ungueltig} ungueltige Zeile(n) in {pfad} uebersprungen",
                  file=sys.stderr)
        if fehlte:
            print(f"fail_guard_analyze: {pfad} fehlt - noch keine Events erfasst", file=sys.stderr)

        # Hook-Drop-Sonder-Events sind Metrik, keine Fehlervorkommen (DESIGN.md v1.3 §5).
        # dropped_min wird spaeter FENSTERBEZOGEN aus den hook_dropped-Events im Fenster summiert.
        drops: list[tuple[datetime, int]] = []
        fachlich: list[dict] = []
        for ev in events:
            if ev["quelle"] == "hook_dropped":
                wert = ev["meta"].get("dropped_min")
                zahl = wert if (isinstance(wert, int) and not isinstance(wert, bool)) else 0
                drops.append((ev["ts"], max(0, zahl)))
                continue
            text = ev["text"] or ev["klassen_hinweis"]
            klasse, outcome_basiert, sofort = klassifiziere(
                ev["text"], ev["klassen_hinweis"], ev["objekt"], ev["meta"])
            ev.update({"signatur": signatur(text), "klasse": klasse,
                       "outcome_basiert": outcome_basiert, "modellkandidat_sofort": sofort})
            fachlich.append(ev)

        fenster_tage = (ende - beginn).total_seconds() / 86400.0
        vorperiode_vollstaendig = fenster_tage <= VORPERIODE_MAX_TAGE
        im_fenster = [e for e in fachlich if beginn <= e["ts"] <= ende]
        vorperiode = [e for e in fachlich if vor_beginn <= e["ts"] < beginn]
        drops_im_fenster = [n for ts, n in drops if beginn <= ts <= ende]
        dropped = sum(drops_im_fenster)

        lage = analysiere(im_fenster, vorperiode, trend_verfuegbar=vorperiode_vollstaendig)

        hinweise: list[str] = []
        if not vorperiode_vollstaendig:
            hinweise.append(
                f"Vorperiode unvollstaendig: Fenster {fenster_tage:.2f} Tage > "
                f"{VORPERIODE_MAX_TAGE} - trend_vorperiode nicht ausgewiesen (null).")
        if verworfen:
            hinweise.append(f"{verworfen} Zeile(n) aelter als 60 Tage verworfen.")
        if dropped:
            hinweise.append(f"{dropped} Hook-Event(s) gedroppt (dropped_min, Mindestwert).")

        quellen = {k: 0 for k in QUELLEN_BEKANNT}
        for ev in im_fenster:
            quellen[ev["quelle"]] = quellen.get(ev["quelle"], 0) + 1
        quellen["hook_dropped"] = len(drops_im_fenster)
        if sum(quellen.values()) > len(im_fenster):
            hinweise.append(
                "Summe quellen > totals.events: hook_dropped ist eine Metrik und zaehlt "
                "in quellen, nicht in totals.events.")

        bericht = {
            "schema": SCHEMA,
            "generated_at": datetime.now(_TZ).isoformat(timespec="seconds"),
            "fenster": {"von": beginn.isoformat(timespec="seconds"),
                        "bis": ende.isoformat(timespec="seconds")},
            "totals": {"events": len(im_fenster), "invalid_lines": ungueltig,
                       "dropped_min": dropped},
            "hinweise": hinweise,
            "quellen": quellen,
            "klassen": lage["klassen"],
            "signaturen": lage["signaturen"],
            "vorschlaege": lage["vorschlaege"],
        }
        md = report_md(bericht, str(pfad), {
            "bezugsdatum": bezug.isoformat(),
            "tage": round(fenster_tage, 2),
            "vor_von": vor_beginn.isoformat(timespec="seconds"),
            "vor_bis": beginn.isoformat(timespec="seconds"),
            "dubletten": dubletten,
            "fehlt": fehlte,
        })

        out_dir = Path(a.out_dir)
        md_pfad = out_dir / f"fail_guard_{bezug.isoformat()}.md"
        json_pfad = md_pfad.with_suffix(".json")
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            md_pfad.write_text(md, encoding="utf-8", newline="\n")
            json_pfad.write_text(json.dumps(bericht, ensure_ascii=False, indent=1) + "\n",
                                 encoding="utf-8", newline="\n")
        except OSError as exc:
            raise WerkzeugFehler(f"Report nicht schreibbar ({md_pfad}): {exc}") from exc
    except EingabeFehler as exc:
        print(f"fail_guard_analyze: {exc}", file=sys.stderr)
        return 1
    except WerkzeugFehler as exc:
        print(f"fail_guard_analyze: {exc}", file=sys.stderr)
        return 2

    if a.json:
        print(json.dumps(bericht, ensure_ascii=False, indent=1))
    else:
        print(f"fail_guard_analyze: {bericht['totals']['events']} Event(s) im Fenster, "
              f"{len(bericht['signaturen'])} Signatur(en), "
              f"{len([s for s in bericht['signaturen'] if s['wiederholfall']])} Wiederholfaelle, "
              f"{len([s for s in bericht['signaturen'] if s['modellkandidat']])} Modellkandidaten")
        for k in bericht["klassen"]:
            print(f"  {k['klasse']:<20} {k['anzahl']}")
        print(f"  Report: {md_pfad}")
        print(f"  JSON:   {json_pfad}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
