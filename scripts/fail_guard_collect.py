#!/usr/bin/env python3
"""Fail-Guard Collector (DESIGN.md v1.5): lesende Ingest der bestehenden Fehlerquellen.

Quellen (nur lesend, SQLite URI mode=ro + PRAGMA query_only=ON + busy_timeout=5000,
nie immutable=1 - die DBs sind live). Harness-neutrale Adapter, per Flag zu fuettern;
ohne Flag wird die Quelle uebersprungen:
  --cron-db    Tabelle executions, status IN ('failed','missed','unknown')
  --kanban-db  Tabelle task_runs, outcome IN ('crashed','rate_limited','timed_out','gave_up')

Senke (fester Ort fuer alle Schreiber, DESIGN.md §4): events.jsonl (--events;
Standard: $FAIL_GUARD_HOME/events.jsonl, sonst <Datenordner>/events.jsonl)
  Zustand:      ingest_state.json neben events.jsonl (--state)
  Drop-Zaehler: hook_dropped.counter neben events.jsonl

Erfassung v1.3 = immer Vollscan (DESIGN.md §3A1):
  vollstaendiges SELECT aller passenden Zeilen; kein High-Water-Mark, keine
  200er-Ueberlappung, kein 48-h-Fenster. Doppelaufnahme verhindert ausschliesslich
  die gesehen-Sicht: ingest_state.json = {gesehen: {event_id: ts},
  letzter_lauf: {ts, verworfen}}. gesehen gilt 70 Tage (Retention 60 + Puffer 10)
  und wird beim Schreiben bereinigt. Alte v1.2-Felder (letzte_id, letzte_pos,
  letzte_lesen_ts, rotation) werden beim Laden verworfen, nicht migriert;
  --reset-state leert gesehen und letzter_lauf.
  Backfill-Annahmen: A1 (AUTOINCREMENT) neue INSERTs landen im Vollscan; A2 UPDATE
  mit geaendertem Inhalt ergibt neue event_id -> zweite Fassung wird aufgenommen.

Verwerfen + Anhaengen - atomar unter demselben Lock, feste Reihenfolge (DESIGN v1.5 §3A1):
  (1) msvcrt.locking auf events.jsonl.lock (Retry <= 500 ms, dann Exit 2),
  (2) Hauptdatei vollstaendig gelesen,
  (3)+(4) NUR bei verworfene Zeilen > 0: bereinigte Zeilen (ohne ts aelter als
      60 Tage) nach events.jsonl.tmp schreiben, dann os.replace(tmp, Hauptdatei),
  (4a) die im selben Lauf gelesenen neuen Events per O_APPEND anhaengen - ts < jetzt - 60 Tage
      wird gar nicht erst geschrieben; fehlt der Schluss-Umbruch, geht ein "\n" voran,
  (5) gesehen bereinigen + letzter_lauf {ts, verworfen} schreiben - auch wenn (3)+(4)
      entfielen,
  (6) Lock freigeben.
  Zeilen ohne parsebaren ts werden NIE verworfen (Zaehlung ueber invalid_lines).
  verworfen = Anzahl der in (3) aus der Hauptdatei entfernten Zeilen; in (4a) nur wegen
  ts-Filter nicht geschriebene DB-Zeilen zaehlen nicht.
  Still-Lauf (0 Verwerfungen, 0 neue Events): die Hauptdatei bleibt byte-identisch und
  ungeschrieben (mtime unveraendert); die Umbruch-Normalisierung am Dateiende regelt
  allein (4a), nie ein Rewrite.
  Kein Archiv (events.older.jsonl existiert nicht mehr).

Hook-Schreibpfad (DESIGN.md §3A2/§4, Lauf 2 nutzt denselben Vertrag):
  genau EIN msvcrt.locking-Aufruf, kein Retry, kein Sleep, keine Schleife; bei
  Fehler -> Drop (hook_dropped.counter, {"n": N, "seit": ts}, ohne Lock
  inkrementiert, Semantik Mindestwert). Reihenfolge je Lock-Halt:
  (a) Lock, (b) bei n > 0 vollstaendiges Sonder-Event hook_dropped anhaengen und
  Zaehler = 0, (c) normales Event anhaengen, (d) Unlock.

Event-Felder (DESIGN.md §4): v, event_id, ts, quelle, referenz, objekt,
klassen_hinweis, text (redigiert, danach max. 500 Zeichen), meta (nur Whitelist-Keys).

Aufruf:
  python scripts/fail_guard_collect.py
  python scripts/fail_guard_collect.py --json
  python scripts/fail_guard_collect.py --reset-state   # bewusster Neustart

Exitcodes: 0 = verarbeitet (auch 0 Events) | 1 = Eingabefehler (Args/Vorbedingung)
| 2 = Werkzeugfehler (stderr, kein Traceback). stdlib-only, kein Netz.
Windows-only Betrieb: Sperre ausschliesslich ueber msvcrt.locking, kein O_EXCL-Fallback.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:  # Windows-Lock (einziger Sperrmechanismus, DESIGN.md §4 v1.3)
    import msvcrt
except ImportError:  # pragma: no cover - Nicht-Windows (nicht unterstuetzter Betrieb)
    msvcrt = None

_SCHEMA = "fail-guard-ingest/1"
_SELBST = Path(__file__).resolve()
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
STATE_STD = DATA_STD / "ingest_state.json"

CRON_STATUS = ("failed", "missed", "unknown")
KANBAN_OUTCOME = ("crashed", "rate_limited", "timed_out", "gave_up")
QUELLEN = ("cron_exec", "kanban_run")

TEXT_MAX = 500
ZEILE_MAX_BYTES = 64 * 1024
GESEHEN_TAGE = 70          # Retention 60 + Puffer 10 (DESIGN.md v1.3 §3A1)
RETENTION_TAGE = 60        # alles aelter als 60 Tage wird beim collect-Lauf verworfen
LOCK_MS = 500              # collect: Retry <= 500 ms, dann Exit 2
BUSY_TIMEOUT_MS = 5000
DROP_ZAEHLER_NAME = "hook_dropped.counter"

# meta-Whitelist (DESIGN.md §4): alles andere wird beim Schreiben verworfen.
META_WHITELIST = ("job_id", "task_id", "profile", "session_id", "tool_name", "status",
                  "outcome", "exit_code", "error_type", "heartbeat_stale", "retry_status",
                  "invalid_lines", "dropped_min")

# Redaktion vor dem Kuerzen (DESIGN.md §4 v1.2.1, Reihenfolge fix):
# (a) Bearer VOR dem Schluesselwort-Muster - das Schluesselwort-Muster endet auf \S* und
# schluckt bei "Authorization: Bearer <token>" nur das Wort "Bearer"; das Token bliebe
# sonst stehen. Danach (b) JWT-artig, (c) Schluesselwort/Secret, (d) E-Mail.
_REDAKTION = (
    (re.compile(r"Bearer\s+\S+", re.I), "<REDACTED>"),
    (re.compile(r"[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "<REDACTED>"),
    (re.compile(r"(api[_-]?key|token|secret|password|passwd|authorization|bearer"
                r"|sk-[A-Za-z0-9_-]{8,})\s*[:=]?\s*\S*", re.I), "<REDACTED>"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "<MAIL>"),
)

_TZ = datetime.now().astimezone().tzinfo or timezone.utc


class EingabeFehler(Exception):
    """Args-/Vorbedingungsfehler -> Exit 1."""


class WerkzeugFehler(Exception):
    """Werkzeug-/Lese-/Schreibfehler -> Exit 2."""


class SperreNichtErhalten(WerkzeugFehler):
    """Schreibsperre nicht erhalten (Hook wertet das als Drop)."""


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


def saeubern(text: object) -> str:
    """Redigieren -> Zeilenumbrueche zu Leerzeichen -> auf 500 Zeichen kuerzen."""
    s = redigiere(text)
    for alt, neu in (("\r\n", " "), ("\n", " "), ("\r", " "), ("\t", " ")):
        s = s.replace(alt, neu)
    return s.strip()[:TEXT_MAX]


def event_id(quelle: str, referenz: str, ts: str, text: str) -> str:
    """DESIGN.md §4: sha256(quelle|referenz|ts|text)[:32] (128 Bit)."""
    roh = f"{quelle}|{referenz}|{ts}|{text}".encode("utf-8")
    return hashlib.sha256(roh).hexdigest()[:32]


def hook_referenz(session_id: str, zaehler: dict, tool_call_id: str | None = None) -> str:
    """Referenz fuer Hook-Events: tool_call_id, sonst session_id + monotoner Laufzaehler.

    zaehler ist ein dict {session_id: letzter_zaehler} und wird fortgeschrieben
    (pro Session monoton, beginnt bei 1).
    """
    if tool_call_id:
        return str(tool_call_id)
    sid = str(session_id or "")
    naechste = int(zaehler.get(sid, 0)) + 1
    zaehler[sid] = naechste
    return f"{sid}#{naechste}"


def hook_event_von(quelle: str, session_id: str, zaehler: dict, *, ts: str, objekt: str = "",
                   klassen_hinweis: str = "", text: object = "", meta: dict | None = None,
                   tool_call_id: str | None = None) -> dict:
    """Hook-Event nach Vertrag v1.3 bauen (gemeinsamer Pfad fuer Lauf 2)."""
    referenz = hook_referenz(session_id, zaehler, tool_call_id)
    text_fertig = saeubern(text)
    meta_fertig = meta_gefiltert(meta or {})
    if session_id and "session_id" not in meta_fertig:
        meta_fertig["session_id"] = str(session_id)
    return {
        "v": 1,
        "event_id": event_id(quelle, referenz, ts, text_fertig),
        "ts": ts,
        "quelle": quelle,
        "referenz": referenz,
        "objekt": str(objekt or ""),
        "klassen_hinweis": str(klassen_hinweis or ""),
        "text": text_fertig,
        "meta": meta_fertig,
    }


def hook_dropped_event(zaehler: int, ts: str, referenz: str) -> dict:
    """Vollstaendiger Sonder-Event hook_dropped (DESIGN.md §3A2, v1.3).

    Ein Record wie jeder andere - er muss die Schema-Validierung bestehen, sonst
    waere die Metrik tot. zaehlt in quellen.hook_dropped, nicht in totals.events.
    """
    return {
        "v": 1,
        "event_id": event_id("hook_dropped", str(referenz), ts, ""),
        "ts": ts,
        "quelle": "hook_dropped",
        "referenz": str(referenz),
        "objekt": "",
        "klassen_hinweis": "",
        "text": "",
        "meta": {"dropped_min": int(zaehler)},
    }


def meta_gefiltert(meta: dict) -> dict:
    return {k: v for k, v in (meta or {}).items() if k in META_WHITELIST}


def _iso(wert: datetime) -> str:
    return wert.isoformat(timespec="seconds")


def _parse_iso(wert: object) -> datetime | None:
    if not isinstance(wert, str) or not wert.strip():
        return None
    s = wert.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_TZ)
    return dt.astimezone(_TZ)


def _connect_ro(pfad: Path) -> sqlite3.Connection:
    """Quelldatenbank nur lesend oeffnen; nie immutable (DBs sind live)."""
    import urllib.parse

    uri = "file:" + urllib.parse.quote(pfad.resolve().as_posix(), safe="/:") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.execute("PRAGMA query_only=ON")
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    return conn


class DateiSperre:
    """events.jsonl.lock per msvcrt.locking(fd, LK_NBLCK, 1) (DESIGN.md §4 v1.3).

    Einziger Sperrmechanismus - es gibt KEINEN O_EXCL-Fallback mehr (Windows-only).
    Der OS-Lock haengt an der offenen Datei-Hand und faellt bei Prozess-Crash
    automatisch - kein Stale-Lock. timeout_ms=0 ist der Hook-Pfad: genau EIN
    msvcrt-Aufruf, kein Retry, kein Sleep; collect nutzt Retry <= 500 ms.
    Die Lock-Datei bleibt liegen (Loeschen wuerde zwei Prozesse auf verschiedenen
    Datei-Handles sperren lassen).
    """

    def __init__(self, pfad: Path, timeout_ms: int = LOCK_MS) -> None:
        self.pfad = pfad
        self.timeout_ms = max(0, int(timeout_ms))
        self._fd: int | None = None

    def __enter__(self) -> "DateiSperre":
        self.pfad.parent.mkdir(parents=True, exist_ok=True)
        if msvcrt is None:  # pragma: no cover - Nicht-Windows
            raise WerkzeugFehler("msvcrt fehlt - Fail-Guard ist Windows-only (kein O_EXCL-Fallback)")
        try:
            fd = os.open(str(self.pfad), os.O_CREAT | os.O_RDWR)
        except OSError as exc:
            raise WerkzeugFehler(f"Schreibsperre {self.pfad} nicht anlegbar: {exc}") from exc
        try:
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            ende = time.monotonic() + self.timeout_ms / 1000.0
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= ende:
                        raise SperreNichtErhalten(
                            f"Schreibsperre {self.pfad.name} nicht erhalten "
                            f"(>{self.timeout_ms} ms)") from None
                    time.sleep(0.01)
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._fd is not None:
            try:
                try:
                    os.lseek(self._fd, 0, os.SEEK_SET)
                    msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            finally:
                os.close(self._fd)
                self._fd = None


# --------------------------------------------------------------------------
# Zustand (v1.3: {schema, gesehen, letzter_lauf})
# --------------------------------------------------------------------------
def _gesehen_dict(roh: dict) -> dict[str, str]:
    gesehen: dict[str, str] = {}
    jetzt_iso = _iso(datetime.now(_TZ))
    for eid, ts in roh.items():
        gesehen[str(eid)] = ts if isinstance(ts, str) and ts else jetzt_iso
    return gesehen


def lade_state(pfad: Path) -> dict:
    """Zustand v1.3 lesen; fehlende Datei = Erstlauf. Defekter Zustand = Eingabefehler.

    Altfelder aus v1.2 (letzte_id, letzte_pos, letzte_lesen_ts, rotation) werden
    verworfen, nicht migriert. Eine vorhandene gesehen-Sicht (auch verschachtelt
    unter quellen[*].gesehen aus v1.2) wird uebernommen, damit der erste v1.3-Lauf
    keine Dubletten in den Store schreibt.
    """
    if not pfad.is_file():
        return {"schema": _SCHEMA, "gesehen": {}, "letzter_lauf": {}}
    try:
        daten = json.loads(pfad.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise EingabeFehler(f"ingest_state unlesbar ({pfad}): {exc}") from exc
    if not isinstance(daten, dict):
        raise EingabeFehler(f"ingest_state: JSON ist kein Objekt ({type(daten).__name__})")
    if daten.get("schema") != _SCHEMA:
        raise EingabeFehler(f"ingest_state: falsches schema (erwartet {_SCHEMA})")

    gesehen: dict[str, str] = {}
    roh = daten.get("gesehen")
    if isinstance(roh, dict):
        gesehen = _gesehen_dict(roh)
    elif roh is not None:
        raise EingabeFehler("ingest_state: 'gesehen' ist kein Objekt")

    quellen = daten.get("quellen")
    if isinstance(quellen, dict):
        jetzt_iso = _iso(datetime.now(_TZ))
        for eintrag in quellen.values():
            if not isinstance(eintrag, dict):
                continue
            alt = eintrag.get("gesehen")
            if isinstance(alt, dict):
                for eid, ts in alt.items():
                    gesehen.setdefault(str(eid),
                                       ts if isinstance(ts, str) and ts else jetzt_iso)

    letzter = daten.get("letzter_lauf")
    if not isinstance(letzter, dict):
        letzter = {}
    verworf = letzter.get("verworfen")
    if isinstance(verworf, bool) or not isinstance(verworf, int):
        verworf = 0
    return {"schema": _SCHEMA, "gesehen": gesehen,
            "letzter_lauf": {"ts": letzter.get("ts") if isinstance(letzter.get("ts"), str) else "",
                             "verworfen": max(0, verworf)}}


def gesehen_bereinigen(gesehen: dict, jetzt: datetime) -> dict:
    """Dedup-Sicht auf 70 Tage bereinigen (v1.3: Retention 60 + Puffer 10)."""
    grenze = jetzt - timedelta(days=GESEHEN_TAGE)
    raus: dict[str, str] = {}
    for eid, ts in (gesehen or {}).items():
        dt = _parse_iso(ts)
        if dt is None:
            raus[str(eid)] = _iso(jetzt)
        elif dt >= grenze:
            raus[str(eid)] = ts
    return raus


# --------------------------------------------------------------------------
# Vollscan (v1.3): kein Fenster, kein High-Water-Mark, keine Ueberlappung
# --------------------------------------------------------------------------
def sammle_cron(conn: sqlite3.Connection, bekannt: set[str]) -> list[dict]:
    """Vollstaendiges SELECT aller Cron-Fehlerzeilen; bekannt = gesehen-Menge."""
    platzhalter = ",".join("?" * len(CRON_STATUS))
    sql = ("SELECT id, job_id, status, error, finished_at, claimed_at "
           f"FROM executions WHERE status IN ({platzhalter}) ORDER BY rowid")
    events: list[dict] = []
    for rid, job_id, status, fehler, finished_at, claimed_at in conn.execute(sql, list(CRON_STATUS)):
        ts_roh = str(finished_at or claimed_at or "")
        text = saeubern(fehler)
        kennung = event_id("cron_exec", str(rid), ts_roh, text)
        if kennung in bekannt:
            continue
        bekannt.add(kennung)
        events.append({
            "v": 1,
            "event_id": kennung,
            "ts": ts_roh,
            "quelle": "cron_exec",
            "referenz": str(rid),
            "objekt": str(job_id or ""),
            "klassen_hinweis": str(status or ""),
            "text": text,
            "meta": meta_gefiltert({"job_id": str(job_id or ""), "status": str(status or "")}),
        })
    return events


def sammle_kanban(conn: sqlite3.Connection, bekannt: set[str]) -> list[dict]:
    """Vollstaendiges SELECT aller Kanban-Fehlerzeilen; bekannt = gesehen-Menge."""
    platzhalter = ",".join("?" * len(KANBAN_OUTCOME))
    sql = ("SELECT id, task_id, profile, outcome, error, summary, ended_at, started_at "
           f"FROM task_runs WHERE outcome IN ({platzhalter}) ORDER BY id")
    events: list[dict] = []
    for rid, task_id, profile, outcome, fehler, summary, ended_at, started_at in conn.execute(
            sql, list(KANBAN_OUTCOME)):
        wert = ended_at if ended_at is not None else started_at
        ts_dt = None
        if wert not in (None, ""):
            try:
                ts_dt = datetime.fromtimestamp(float(wert), tz=timezone.utc).astimezone(_TZ)
            except (TypeError, ValueError, OSError):
                ts_dt = None
        ts_roh = _iso(ts_dt) if ts_dt is not None else ""
        roh_text = fehler if (fehler is not None and str(fehler).strip()) else summary
        text = saeubern(roh_text)
        kennung = event_id("kanban_run", str(rid), ts_roh, text)
        if kennung in bekannt:
            continue
        bekannt.add(kennung)
        events.append({
            "v": 1,
            "event_id": kennung,
            "ts": ts_roh,
            "quelle": "kanban_run",
            "referenz": str(rid),
            "objekt": str(task_id or ""),
            "klassen_hinweis": str(outcome or ""),
            "text": text,
            "meta": meta_gefiltert({"task_id": str(task_id or ""),
                                    "profile": str(profile or ""),
                                    "outcome": str(outcome or "")}),
        })
    return events


# --------------------------------------------------------------------------
# Store: Verwerfen (Schritte 2-4) und Anhaengen (4a)
# --------------------------------------------------------------------------
def _zeilen_ts(zeile: str) -> datetime | None:
    try:
        obj = json.loads(zeile)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(obj, dict):
        return None
    return _parse_iso(obj.get("ts"))


def _lese_zeilen(pfad: Path, was: str) -> list[str]:
    try:
        roh = pfad.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise WerkzeugFehler(f"{was} nicht lesbar ({pfad}): {exc}") from exc
    return [z for z in roh.splitlines() if z.strip()]


def _schreibe_zeilen(pfad: Path, zeilen: list[str]) -> None:
    """Schritt (3)+(4): bereinigte Zeilen nach events.jsonl.tmp, dann os.replace."""
    tmp = pfad.with_name(pfad.name + ".tmp")
    try:
        tmp.write_text("".join(z + "\n" for z in zeilen), encoding="utf-8", newline="\n")
        os.replace(tmp, pfad)
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise WerkzeugFehler(f"{pfad.name} nicht schreibbar ({pfad}): {exc}") from exc


def bereinige_store(pfad: Path, jetzt: datetime) -> int:
    """Verwerfen > 60 Tage, Schritte (2)-(4) - nur unter gehaltenem Lock aufrufen.

    Rueckgabe: Anzahl verworfener Zeilen (N fuer letzter_lauf.verworfen).
    Zeilen ohne parsebaren ts werden nie verworfen (laufen ueber invalid_lines).
    Still-Lauf (DESIGN v1.5 §3A1): (3)+(4) laufen NUR bei verworfen > 0; bei 0 bleibt
    die Hauptdatei byte-identisch und ungeschrieben (mtime unveraendert).
    Rewrite-Besonderheiten (HINWEIS H4, bewusst beibehalten): _lese_zeilen filtert
    Leerzeilen (z.strip()) und liest mit errors="replace", d.h. ungueltige UTF-8-Bytes
    in behaltenen Zeilen werden dauerhaft zu U+FFFD; _schreibe_zeilen schreibt den
    Bestand mit "\n" je Zeile neu. Beim Rewrite entfallen damit auch Leerzeilen.
    """
    if not pfad.is_file():
        return 0
    grenze = jetzt - timedelta(days=RETENTION_TAGE)
    bleibt: list[str] = []
    verworfen = 0
    for zeile in _lese_zeilen(pfad, "events.jsonl"):
        ts = _zeilen_ts(zeile)
        if ts is not None and ts < grenze:
            verworfen += 1
        else:
            bleibt.append(zeile)
    if verworfen > 0:
        _schreibe_zeilen(pfad, bleibt)                    # (3) tmp (4) os.replace
    return verworfen


def _nicht_zu_alt(ts: object, grenze: datetime) -> bool:
    """Schritt 4a: ts < jetzt - 60 Tage wird gar nicht erst geschrieben."""
    dt = _parse_iso(ts)
    if dt is None:
        return True  # ohne parsebaren ts nie verwerfen/filtern
    return dt >= grenze


def haenge_events_an(pfad: Path, events: list[dict]) -> None:
    """Append-Vertrag: O_APPEND, ein Write je Event, Zeile <= 64 KiB.

    Lock ist Sache des Aufrufers (collect haelt ihn ueber die gesamte Sequenz,
    der Hook-Schreibpfad ueber hook_append) - hier wird NICHT gesperrt.
    HINWEIS H1: alle Zeilen werden VOR dem Oeffnen gebaut und auf ZEILE_MAX_BYTES
    geprueft - eine zu grosse Zeile hinterlaesst keinen Teil-Append vor Exit 2.
    """
    if not events:
        return
    daten_liste: list[bytes] = []
    for ev in events:
        zeile = json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n"
        daten = zeile.encode("utf-8")
        if len(daten) > ZEILE_MAX_BYTES:
            raise WerkzeugFehler(f"Event-Zeile > {ZEILE_MAX_BYTES} Bytes "
                                 f"(referenz={ev.get('referenz')})")
        daten_liste.append(daten)
    braucht_umbruch = False
    if pfad.is_file() and pfad.stat().st_size > 0:
        try:
            with pfad.open("rb") as fh:
                fh.seek(-1, os.SEEK_END)
                braucht_umbruch = fh.read(1) != b"\n"
        except OSError as exc:
            raise WerkzeugFehler(f"events.jsonl nicht lesbar ({pfad}): {exc}") from exc
    try:
        # O_BINARY: ohne Flag uebersetzt der Windows-CRT im Textmodus "\n" -> "\r\n";
        # der Append-Vertrag (DESIGN v1.5 §4) verlangt genau ein "\n" als Zeilenende.
        fd = os.open(str(pfad),
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o644)
    except OSError as exc:
        raise WerkzeugFehler(f"events.jsonl nicht schreibbar ({pfad}): {exc}") from exc
    try:
        if braucht_umbruch:
            os.write(fd, b"\n")
        for daten in daten_liste:
            os.write(fd, daten)
    except OSError as exc:
        raise WerkzeugFehler(f"Schreiben in events.jsonl fehlgeschlagen: {exc}") from exc
    finally:
        os.close(fd)


def speichere_state(pfad: Path, state: dict) -> None:
    """Zustand atomar schreiben (temporaere Datei + os.replace)."""
    try:
        pfad.parent.mkdir(parents=True, exist_ok=True)
        tmp = pfad.with_name(pfad.name + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n",
                       encoding="utf-8", newline="\n")
        os.replace(tmp, pfad)
    except OSError as exc:
        raise WerkzeugFehler(f"ingest_state nicht schreibbar ({pfad}): {exc}") from exc


# --------------------------------------------------------------------------
# Hook-Schreibpfad v1.3: Drop-Zaehler + Ein-Versuch-Lock + hook_dropped
# --------------------------------------------------------------------------
def drop_zaehler_pfad(events_pfad: Path) -> Path:
    return events_pfad.with_name(DROP_ZAEHLER_NAME)


def drop_zaehler_lesen(zaehler_pfad: Path | None) -> int:
    """Zaehlerstand aus hook_dropped.counter ({"n": N, "seit": ts}); fehlend = 0."""
    if zaehler_pfad is None or not zaehler_pfad.is_file():
        return 0
    try:
        daten = json.loads(zaehler_pfad.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return 0
    if not isinstance(daten, dict):
        return 0
    n = daten.get("n")
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        return 0
    return n


def drop_zaehler_setzen(zaehler_pfad: Path | None, n: int, seit: str | None = None) -> None:
    """Zaehlerstand schreiben ({n, seit}); Fehler werden verschluckt (Mindestwert)."""
    if zaehler_pfad is None:
        return
    try:
        zaehler_pfad.parent.mkdir(parents=True, exist_ok=True)
        zaehler_pfad.write_text(
            json.dumps({"n": int(n), "seit": seit or _iso(datetime.now(_TZ))},
                       ensure_ascii=False) + "\n",
            encoding="utf-8", newline="\n")
    except OSError:
        pass


def drop_zaehlen(zaehler_pfad: Path | None, jetzt: datetime | None = None) -> int:
    """Drop zaehlen: read-modify-write OHNE Lock (deshalb Semantik Mindestwert).

    Rueckgabe: neuer Zaehlerstand. Wirft nie - ein fehlgeschlagener Zaehler darf
    den Hook (fail-open) nicht brechen.
    """
    if zaehler_pfad is None:
        return 0
    n = drop_zaehler_lesen(zaehler_pfad) + 1
    seit = _iso(jetzt or datetime.now(_TZ))
    try:
        if zaehler_pfad.is_file():
            alt = json.loads(zaehler_pfad.read_text(encoding="utf-8"))
            if isinstance(alt, dict) and isinstance(alt.get("seit"), str) and alt["seit"]:
                seit = alt["seit"]
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        pass
    drop_zaehler_setzen(zaehler_pfad, n, seit)
    return n


def hook_append(events_pfad: Path, event: dict, *, zaehler_pfad: Path | None = None,
                session_id: str = "", zaehler: dict | None = None,
                jetzt: datetime | None = None) -> bool:
    """Hook-Schreibpfad (DESIGN.md §3A2/§4 v1.3).

    (a) Lock mit GENAU EINEM msvcrt.locking-Aufruf (timeout_ms=0, kein Retry/Sleep),
    (b) bei Zaehler > 0 vollstaendiges Sonder-Event hook_dropped anhaengen, Zaehler = 0,
    (c) normales Event anhaengen,
    (d) Unlock.
    Ist der Lock belegt (oder schlaegt das Schreiben fehl), endet der Versuch im Drop:
    Zaehler +1, Rueckgabe False. Nie stiller Verlust.
    """
    zp = zaehler_pfad if zaehler_pfad is not None else drop_zaehler_pfad(events_pfad)
    moment = jetzt or datetime.now(_TZ)
    fuer_now = _iso(moment)
    try:
        with DateiSperre(events_pfad.with_name(events_pfad.name + ".lock"), timeout_ms=0):
            zaehlerstand = drop_zaehler_lesen(zp)
            if zaehlerstand > 0:
                ref = hook_referenz(session_id or "hook", zaehler if zaehler is not None else {})
                haenge_events_an(events_pfad,
                                 [hook_dropped_event(zaehlerstand, fuer_now, ref)])
                drop_zaehler_setzen(zp, 0, fuer_now)
            haenge_events_an(events_pfad, [event])
            return True
    except (SperreNichtErhalten, WerkzeugFehler):
        drop_zaehlen(zp, moment)
        return False


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = _Parser(
        prog="fail_guard_collect",
        description="Fail-Guard: lesende Ingest aus cron/executions.db und kanban.db nach events.jsonl",
    )
    ap.add_argument("--cron-db", default=None,
                    help="Cron-DB des Adapters (ohne Angabe wird die Quelle uebersprungen)")
    ap.add_argument("--kanban-db", default=None,
                    help="Kanban-DB des Adapters (ohne Angabe wird die Quelle uebersprungen)")
    ap.add_argument("--events", default=str(EVENTS_STD), help=f"Ziel events.jsonl (Standard: {EVENTS_STD})")
    ap.add_argument("--state", default=str(STATE_STD), help=f"Zustand (Standard: {STATE_STD})")
    ap.add_argument("--json", action="store_true", help="maschinenlesbare Ausgabe")
    ap.add_argument("--reset-state", action="store_true",
                    help="gesehen und letzter_lauf leeren (bewusster Neustart; events.jsonl bleibt)")
    a = ap.parse_args(argv)

    try:
        if a.reset_state:
            state: dict = {"schema": _SCHEMA, "gesehen": {}, "letzter_lauf": {}}
        else:
            state = lade_state(Path(a.state))
    except EingabeFehler as exc:
        print(f"fail_guard_collect: {exc}", file=sys.stderr)
        return 1

    jetzt = datetime.now(_TZ)
    neue_events: list[dict] = []
    bericht: dict[str, dict] = {}
    fehler: list[str] = []
    hoechster_fehler = 0
    # Dedup-Sicht gilt 70 Tage: abgelaufene Eintraege deduplizieren nicht mehr.
    bekannt: set[str] = set(gesehen_bereinigen(state.get("gesehen") or {}, jetzt))

    auftraege = []
    if a.cron_db:
        auftraege.append(("cron_exec", Path(a.cron_db), sammle_cron))
    if a.kanban_db:
        auftraege.append(("kanban_run", Path(a.kanban_db), sammle_kanban))
    if not auftraege:
        print("fail_guard_collect: keine Quelle angegeben (--cron-db und/oder --kanban-db)",
              file=sys.stderr)
        return 1
    for name, dbpfad, sammler in auftraege:
        if not dbpfad.is_file():
            meldung = f"{name}: Datenbank fehlt: {dbpfad}"
            print(f"fail_guard_collect: {meldung}", file=sys.stderr)
            fehler.append(meldung)
            hoechster_fehler = max(hoechster_fehler, 1)  # Vorbedingung -> Exit 1
            bericht[name] = {"neu": 0, "fehler": "Datenbank fehlt"}
            continue

        try:
            conn = _connect_ro(dbpfad)
            try:
                events = sammler(conn, bekannt)
            finally:
                conn.close()
        except sqlite3.Error as exc:
            meldung = f"{name}: Lesefehler ({dbpfad}): {exc}"
            print(f"fail_guard_collect: {meldung}", file=sys.stderr)
            fehler.append(meldung)
            hoechster_fehler = max(hoechster_fehler, 2)
            bericht[name] = {"neu": 0, "fehler": "Lesefehler"}
            continue

        neue_events.extend(events)
        bericht[name] = {"neu": 0}

    ev_pfad = Path(a.events)
    grenze = jetzt - timedelta(days=RETENTION_TAGE)
    zu_schreiben = [ev for ev in neue_events if _nicht_zu_alt(ev.get("ts"), grenze)]

    verworfen = 0
    try:
        with DateiSperre(ev_pfad.with_name(ev_pfad.name + ".lock")):
            verworfen = bereinige_store(ev_pfad, jetzt)        # (2) lesen (3) tmp (4) replace
            haenge_events_an(ev_pfad, zu_schreiben)           # (4a) neue Events, ts-gefiltert
            stempel = _iso(jetzt)
            gesehen = gesehen_bereinigen(state.get("gesehen") or {}, jetzt)
            for ev in zu_schreiben:
                gesehen[ev["event_id"]] = stempel
            state = {"schema": _SCHEMA, "gesehen": gesehen,
                     "letzter_lauf": {"ts": stempel, "verworfen": verworfen}}
            speichere_state(Path(a.state), state)             # (5)
    except WerkzeugFehler as exc:                             # (6) Unlock via __exit__
        print(f"fail_guard_collect: {exc}", file=sys.stderr)
        return 2

    neu_je_quelle: dict[str, int] = {}
    for ev in zu_schreiben:
        neu_je_quelle[ev["quelle"]] = neu_je_quelle.get(ev["quelle"], 0) + 1
    for name in QUELLEN:
        b = bericht.setdefault(name, {"neu": 0})
        b["neu"] = neu_je_quelle.get(name, 0)

    if a.json:
        print(json.dumps({
            "schema": _SCHEMA,
            "neu": len(zu_schreiben),
            "verworfen": verworfen,
            "gesehen": len(state["gesehen"]),
            "quellen": bericht,
            "events": str(ev_pfad),
            "state": a.state,
            "reset_state": bool(a.reset_state),
            "fehler": fehler,
        }, ensure_ascii=False, indent=1))
    else:
        print(f"fail_guard_collect: {len(zu_schreiben)} neue(s) Event(s) -> {ev_pfad}")
        for name in QUELLEN:
            b = bericht.get(name, {})
            zusatz = f"  FEHLER: {b['fehler']}" if b.get("fehler") else ""
            print(f"  {name}: {b.get('neu', 0)} neu{zusatz}")
        print(f"  Verworfen (> {RETENTION_TAGE} Tage): {verworfen} Zeile(n); "
              f"gesehen: {len(state['gesehen'])} Eintraege (TTL {GESEHEN_TAGE} Tage)")
        if not zu_schreiben:
            print("  keine neuen Fehlerzeilen in den Quellen")
    return hoechster_fehler


if __name__ == "__main__":
    raise SystemExit(main())
