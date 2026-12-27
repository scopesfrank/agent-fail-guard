#!/usr/bin/env python3
"""Fail-Guard Wiki (Stufe C): freigegebene Erkenntnisse als Wiki-Seiten, decisions.jsonl, --active.

Liest einen Report (Schema fail-guard-report/1) und approvals.json. Fuer jede
freigegebene Signatur entsteht eine Wiki-Seite fail-guard-<slug>.md im Ordner
--wiki, dazu die Indexseite fail-guard-erkenntnisse.md und eine abgeleitete
decisions.jsonl (eine Zeile je freigegebener Signatur, sortiert nach id).

Schreibregel: Ohne --apply wird nur eine Vorschau auf stdout ausgegeben und
nichts geschrieben. Mit --apply werden ausschliesslich Seiten fuer freigegebene
Signaturen geschrieben; Report-Signaturen ohne Approval werden als Kandidaten
gezaehlt. Das Schreiben ist idempotent: gleiche Eingabe zweimal angewendet
ergibt beim zweiten Lauf 0 Aenderungen.

Shelf-Life (first-match, deterministisch):
  1 Override im Approval-Eintrag (shelf_life durable|dated, ttl_days)
  2 Klasse quota_blocked -> dated, 7 Tage
  3 Klasse gate_failed -> dated, 30 Tage
  4 Textsignal in Signatur oder Statement (Ziffer, ISO-Datum, Version x.y,
    credit/quota/kontingent/guthaben, Modellname mit '/', Port, Pfad) -> dated 14 Tage
  5 Klasse contract_error|capability_blocked|hypothesis_wrong|technique_failed -> durable
  6 alles andere (unclassified; turn_cap ohne Textsignal) nur mit Override,
    sonst ueberspringen und melden
dated: expires_at = approved_at + ttl_days, review_interval_days = ttl_days.
durable: ttl_days null, expires_at null, review_interval_days 365.

Namensregel (Frank 27.12.2026): alle neuen Feldnamen, JSON-Keys, Dateinamen und
CLI-Flags englisch. Die bestehenden Vertragsfelder des Reports bleiben deutsch
und werden nur gelesen (sig, klasse, anzahl, vorschlaege, beispiel, ...).

Aufruf:
  python scripts/fail_guard_wiki.py --report fail_guard_2026-12-27.json --wiki <dir> \
      --approvals approvals.json [--decisions decisions.jsonl] [--apply] [--today YYYY-MM-DD]
  python scripts/fail_guard_wiki.py --active --decisions decisions.jsonl \
      [--scope global|project:<name>] [--text "<fehlertext>"] [--limit 3] [--today YYYY-MM-DD]

Exitcodes: 0 = ok | 1 = Eingabefehler (Args/Eingabe) | 2 = Werkzeugfehler.
stdlib-only, offline, kein pip, keine Hermes-Imports.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

SLUG_MAX = 48
INDEX_STAMM = "fail-guard-erkenntnisse"
INDEX_TITEL = "Fail-Guard Erkenntnisse"
DURABLE_KLASSEN = ("contract_error", "capability_blocked", "hypothesis_wrong", "technique_failed")
DATED_STANDARD = 14
REVIEW_DURABLE = 365
WIKI_PRAEFIX = "memory/default"

# Textsignale (Reihenfolge nur fuer die Meldung; Treffer = dated 14)
_TEXT_SIGNALE: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ziffer", re.compile(r"\d")),
    ("datum", re.compile(r"\d{4}-\d{2}-\d{2}")),
    ("version", re.compile(r"\d+\.\d+")),
    ("guthaben", re.compile(r"\b(?:credit|credits|quota|kontingent|guthaben)\b", re.I)),
    ("modell", re.compile(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*", re.I)),
    ("port", re.compile(r"\bport\b|(?<!\d):\d{2,5}\b", re.I)),
    ("pfad", re.compile(r"[a-z]:[\\/]|\\\\[a-z0-9_.-]|(?:^|\s)/[a-z0-9_.-]+", re.I)),
)

# Verbotene Zeichen in Dateiname und Titel
_VERBOTEN = re.compile(r'[<>:"/\\|?*#]')


class EingabeFehler(Exception):
    """Args-/Eingabefehler -> Exit 1."""


class WerkzeugFehler(Exception):
    """Werkzeug-/Lese-/Schreibfehler -> Exit 2."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # Args-Fehler = Exit 1
        self.print_usage(sys.stderr)
        print(f"{self.prog}: {message}", file=sys.stderr)
        raise SystemExit(1)


# ---------------------------------------------------------------------------
# Text-, Slug- und Shelf-Life-Regeln
# ---------------------------------------------------------------------------
def _einzeilig(text: Any) -> str:
    return " ".join(str("" if text is None else text).split())


def titel_text(text: Any, max_len: int = 120) -> str:
    """Titel ohne verbotene Zeichen, einzeilig, gekuerzt."""
    t = " ".join(_VERBOTEN.sub(" ", _einzeilig(text)).split())
    t = t[:max_len].rstrip(" -")
    return t or "Fail-Guard"


def _md_inline(text: Any) -> str:
    return _einzeilig(text).replace("`", "'")


def slug_basis(sig: str) -> str:
    """Signatur klein, Nicht-Alphanumerisches zu '-', Mehrfachstriche zusammengezogen, max 48."""
    s = re.sub(r"[^a-z0-9]+", "-", sig.lower()).strip("-")
    s = s[:SLUG_MAX].strip("-")
    return s or "signatur"


def slugs_bilden(signaturen: list[str]) -> dict[str, str]:
    """Slug je Signatur; bei Kollision beider Signaturen 8 Hex aus sha256(sig) anhaengen."""
    basis: dict[str, list[str]] = {}
    for sig in signaturen:
        basis.setdefault(slug_basis(sig), []).append(sig)
    ergebnis: dict[str, str] = {}
    for sig in signaturen:
        b = slug_basis(sig)
        if len(basis[b]) > 1:
            hex8 = hashlib.sha256(sig.encode("utf-8")).hexdigest()[:8]
            ergebnis[sig] = f"{b[:SLUG_MAX - 9].rstrip('-')}-{hex8}"
        else:
            ergebnis[sig] = b
    return ergebnis


def text_signal(text: str) -> str | None:
    """Name des ersten passenden Textsignals oder None."""
    for name, muster in _TEXT_SIGNALE:
        if muster.search(text):
            return name
    return None


def shelf_life_regel(sig: str, klasse: str, statement: str,
                     eintrag: dict[str, Any]) -> tuple[str | None, int | None, str]:
    """(shelf_life, ttl_days, quelle). shelf_life None = ueberspringen.

    quelle ist der Kurzgrund fuer die Laufmeldung (override/quota_blocked/...).
    """
    sl = eintrag.get("shelf_life")
    ttl = eintrag.get("ttl_days")
    if sl == "durable":
        return "durable", None, "override"
    if sl == "dated":
        n = ttl if isinstance(ttl, int) and not isinstance(ttl, bool) and ttl > 0 else DATED_STANDARD
        return "dated", n, "override"
    if klasse == "quota_blocked":
        return "dated", 7, "quota_blocked"
    if klasse == "gate_failed":
        return "dated", 30, "gate_failed"
    signal = text_signal(f"{sig} {statement}")
    if signal:
        return "dated", DATED_STANDARD, f"textsignal:{signal}"
    if klasse in DURABLE_KLASSEN:
        return "durable", None, klasse
    return None, None, "keine Regel"


# ---------------------------------------------------------------------------
# Ein-/Ausgabe
# ---------------------------------------------------------------------------
def _lade_json(pfad: Path, name: str) -> dict[str, Any]:
    if not pfad.exists():
        raise EingabeFehler(f"{name} fehlt: {pfad}")
    if not pfad.is_file():
        raise EingabeFehler(f"{name} ist keine Datei: {pfad}")
    try:
        roh = pfad.read_bytes()
    except OSError as exc:
        raise WerkzeugFehler(f"{name} nicht lesbar ({pfad}): {exc}") from exc
    try:
        text = roh.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EingabeFehler(f"{name} ist nicht UTF-8 ({pfad}): {exc}") from exc
    try:
        daten = json.loads(text)
    except json.JSONDecodeError as exc:
        raise EingabeFehler(f"{name} ist kein gueltiges JSON ({pfad}): {exc}") from exc
    if not isinstance(daten, dict):
        raise EingabeFehler(f"{name} muss ein JSON-Objekt sein: {pfad}")
    return daten


def _lese_text(pfad: Path) -> str:
    if not pfad.is_file():
        return ""
    try:
        return pfad.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _schreibe(pfad: Path, inhalt: str) -> bool:
    """Schreibt nur bei Abweichung (idempotent). True = Datei geschrieben."""
    if pfad.is_file() and _lese_text(pfad) == inhalt:
        return False
    try:
        pfad.parent.mkdir(parents=True, exist_ok=True)
        pfad.write_text(inhalt, encoding="utf-8", newline="\n")
    except OSError as exc:
        raise WerkzeugFehler(f"nicht schreibbar ({pfad}): {exc}") from exc
    return True


def _yaml_str(wert: str) -> str:
    return json.dumps(str(wert), ensure_ascii=False)


def _scope_ok(scope: str) -> bool:
    return scope == "global" or (scope.startswith("project:") and len(scope) > len("project:"))


def _historie_lesen(text: str) -> list[str]:
    """Bestandszeilen unter '## Historie' (fuer das Append)."""
    if not text:
        return []
    treffer = re.search(r"^## Historie\s*$(.*?)(?=^## |\Z)", text, re.M | re.S)
    if not treffer:
        return []
    return [z.rstrip() for z in treffer.group(1).splitlines() if z.startswith("- ")]


# ---------------------------------------------------------------------------
# Seiten und Index
# ---------------------------------------------------------------------------
def seite_bauen(e: dict[str, Any]) -> str:
    z: list[str] = []
    add = z.append
    add("---")
    add(f"title: {_yaml_str(e['titel'])}")
    add("spine: memory")
    add("type: memory")
    add("status: verified")
    add("owner: default")
    add("source: fail-guard")
    add(f"last_verified: {e['approved_at']}")
    add(f"review_interval_days: {e['review']}")
    add(f"tags: [fail-guard, {e['klasse']}]")
    add(f"signature: {_yaml_str(e['sig'])}")
    add(f"class: {e['klasse']}")
    add(f"shelf_life: {e['shelf_life']}")
    add(f"expires_at: {e['expires_at'] if e['expires_at'] else 'null'}")
    add(f"approved_at: {e['approved_at']}")
    add(f"report: {e['report_stem']}")
    if e["event_ids"]:
        add(f"event_ids: {json.dumps(e['event_ids'], ensure_ascii=False)}")
    add("---")
    add("")
    add(f"# Fail-Guard: {e['titel']}")
    add("")
    add("## Regel")
    add("")
    add(e["statement"])
    add("")
    add("## Vorschlag")
    add("")
    add(e["vorschlag"] or "Kein Vorschlag im Report.")
    add("")
    add("## Belege")
    add("")
    add(f"- Signatur: `{_md_inline(e['sig'])}`")
    add(f"- Klasse: {e['klasse']}")
    add(f"- Anzahl: {e['anzahl']}")
    add(f"- Quellen: {', '.join(e['quellen']) if e['quellen'] else 'keine'}")
    add("")
    add("## Historie")
    add("")
    for h in e["historie"]:
        add(h)
    add("")
    return "\n".join(z)


def index_bauen(eintraege: list[dict[str, Any]], heute: str) -> str:
    """Indexseite der Erkenntnisse, nach Signatur sortiert, Wikilinks auf fail-guard-<slug>."""
    daten = sorted(eintraege, key=lambda e: e["sig"])
    letzte = max((e["approved_at"] for e in daten), default=heute)
    z: list[str] = []
    add = z.append
    add("---")
    add(f"title: {_yaml_str(INDEX_TITEL)}")
    add("spine: memory")
    add("type: memory")
    add("status: verified")
    add("owner: default")
    add("source: fail-guard")
    add(f"last_verified: {letzte}")
    add(f"review_interval_days: {REVIEW_DURABLE}")
    add("tags: [fail-guard, index]")
    add("---")
    add("")
    add(f"# {INDEX_TITEL}")
    add("")
    if daten:
        for e in daten:
            add(f"- [[fail-guard-{e['slug']}]] - {_md_inline(e['statement'])}")
    else:
        add("Keine freigegebenen Erkenntnisse.")
    add("")
    return "\n".join(z)


# ---------------------------------------------------------------------------
# Plan (Report + Approvals -> Seiten, Kandidaten, Uebersprungen)
# ---------------------------------------------------------------------------
def plan_bauen(report: dict[str, Any], approvals: dict[str, Any], report_stem: str,
               wiki: Path) -> dict[str, Any]:
    signaturen = report.get("signaturen")
    if not isinstance(signaturen, list):
        raise EingabeFehler("report.signaturen fehlt oder ist keine Liste")
    sig_objekte = [s for s in signaturen if isinstance(s, dict) and isinstance(s.get("sig"), str)]
    slugs = slugs_bilden([s["sig"] for s in sig_objekte])

    vorschlag_map: dict[str, list[str]] = {}
    roh_vorschlaege = report.get("vorschlaege")
    if isinstance(roh_vorschlaege, list):
        for v in roh_vorschlaege:
            if isinstance(v, dict) and isinstance(v.get("klasse"), str):
                text = _einzeilig(v.get("vorschlag"))
                if text and text not in vorschlag_map.setdefault(v["klasse"], []):
                    vorschlag_map[v["klasse"]].append(text)

    approval_sigs = approvals.get("signatures")
    if not isinstance(approval_sigs, dict):
        raise EingabeFehler("approvals.signatures fehlt oder ist kein Objekt")

    plan: dict[str, Any] = {"eintraege": [], "kandidaten": [], "uebersprungen": []}
    for s in sig_objekte:
        sig = s["sig"]
        klasse = str(s.get("klasse") or "unclassified")
        roh_anzahl = s.get("anzahl")
        anzahl = roh_anzahl if isinstance(roh_anzahl, int) and not isinstance(roh_anzahl, bool) else 0
        beispiel = s.get("beispiel") if isinstance(s.get("beispiel"), dict) else {}
        quellen_roh = beispiel.get("quellen")
        if isinstance(quellen_roh, list) and quellen_roh:
            quellen = [str(q) for q in quellen_roh]
        elif isinstance(beispiel.get("quelle"), str) and beispiel["quelle"]:
            quellen = [beispiel["quelle"]]
        else:
            quellen = []
        event_ids_roh = s.get("event_ids") or beispiel.get("event_ids") or []
        event_ids = [str(x) for x in event_ids_roh] if isinstance(event_ids_roh, list) else []

        if sig not in approval_sigs:
            plan["kandidaten"].append({"sig": sig, "anzahl": anzahl})
            continue
        eintrag = approval_sigs[sig]
        if not isinstance(eintrag, dict):
            plan["uebersprungen"].append((sig, "approval-Eintrag ist kein Objekt"))
            continue
        roh_datum = _einzeilig(eintrag.get("approved_at"))
        try:
            approved_ts = date.fromisoformat(roh_datum)
        except ValueError:
            plan["uebersprungen"].append((sig, f"approved_at ungueltig: {roh_datum!r}"))
            continue
        approved_at = approved_ts.isoformat()
        scope = _einzeilig(eintrag.get("scope")) or "global"
        if not _scope_ok(scope):
            plan["uebersprungen"].append((sig, f"scope ungueltig: {scope!r}"))
            continue
        statement = _einzeilig(eintrag.get("statement")) or sig
        shelf_life, ttl, quelle = shelf_life_regel(sig, klasse, statement, eintrag)
        if shelf_life is None:
            plan["uebersprungen"].append((sig, f"keine Shelf-Life-Regel fuer Klasse {klasse} ohne Override"))
            continue
        if shelf_life == "dated":
            expires_at: str | None = (approved_ts + timedelta(days=int(ttl or 0))).isoformat()
            review = int(ttl or 0)
        else:
            expires_at = None
            review = REVIEW_DURABLE

        slug = slugs[sig]
        note = _einzeilig(eintrag.get("note"))
        neu_historie = f"- **{approved_at}**: freigegeben" + (f" ({note})" if note else "")
        pfad = wiki / f"fail-guard-{slug}.md"
        historie = _historie_lesen(_lese_text(pfad))
        if neu_historie not in historie:
            historie.append(neu_historie)

        eintrag_out = {
            "sig": sig,
            "slug": slug,
            "klasse": klasse,
            "anzahl": anzahl,
            "quellen": quellen,
            "event_ids": event_ids,
            "statement": statement,
            "titel": titel_text(statement),
            "vorschlag": " ".join(vorschlag_map.get(klasse, [])),
            "shelf_life": shelf_life,
            "ttl_days": ttl,
            "review": review,
            "expires_at": expires_at,
            "approved_at": approved_at,
            "detail": ", ".join((
                f"dated {ttl}d, expires {expires_at}" if shelf_life == "dated" else "durable",
                f"regel {quelle}")),
            "scope": scope,
            "note": note,
            "report_stem": report_stem,
            "historie": historie,
            "pfad": pfad,
        }
        eintrag_out["inhalt"] = seite_bauen(eintrag_out)
        eintrag_out["action"] = "neu" if _lese_text(pfad) != eintrag_out["inhalt"] else "unveraendert"
        plan["eintraege"].append(eintrag_out)
    return plan


def _decisions_zeilen(plan: dict[str, Any], bestehende: list[dict[str, Any]],
                      approval_sigs: set[str], report_sigs: set[str]) -> list[dict[str, Any]]:
    """Abgeleitete Decision-Eintraege: aktuelle Freigaben + uebernommene Altfreigaben."""
    nach_id: dict[str, dict[str, Any]] = {}
    for alt in bestehende:
        sig = alt.get("signature")
        if not isinstance(sig, str) or sig in report_sigs or sig not in approval_sigs:
            continue
        if isinstance(alt.get("id"), str):
            nach_id[alt["id"]] = alt
    for e in plan["eintraege"]:
        sig = e["sig"]
        kennung = "fg-" + hashlib.sha256(sig.encode("utf-8")).hexdigest()[:12]
        nach_id[kennung] = {
            "id": kennung,
            "signature": sig,
            "statement": e["statement"],
            "class": e["klasse"],
            "scope": e["scope"],
            "expires_at": e["expires_at"],
            "ttl_days": e["ttl_days"],
            "approved_at": e["approved_at"],
            "wiki": f"{WIKI_PRAEFIX}/fail-guard-{e['slug']}.md",
            "occurrences": e["anzahl"],
            "event_ids": e["event_ids"],
        }
    return [nach_id[k] for k in sorted(nach_id)]


def _decisions_lesen(pfad: Path) -> tuple[list[dict[str, Any]], int]:
    roh = _lese_text(pfad)
    eintraege: list[dict[str, Any]] = []
    ungueltig = 0
    for zeile in roh.splitlines():
        if not zeile.strip():
            continue
        try:
            obj = json.loads(zeile)
        except json.JSONDecodeError:
            ungueltig += 1
            continue
        if isinstance(obj, dict):
            eintraege.append(obj)
        else:
            ungueltig += 1
    return eintraege, ungueltig


# ---------------------------------------------------------------------------
# --active
# ---------------------------------------------------------------------------
def _woerter(text: str) -> set[str]:
    return {w for w in re.findall(r"[^\W_]+", text.lower()) if len(w) >= 4}


def aktiv(pfad: Path, scope: str, text: str, limit: int, heute: date) -> list[str]:
    if not _scope_ok(scope):
        raise EingabeFehler(f"--scope muss global oder project:<name> sein: {scope!r}")
    if limit < 0:
        raise EingabeFehler("--limit muss >= 0 sein")
    eintraege, ungueltig = _decisions_lesen(pfad)
    if not pfad.is_file():
        print(f"fail_guard_wiki: {pfad} fehlt - keine decisions vorhanden", file=sys.stderr)
    elif ungueltig:
        print(f"fail_guard_wiki: {ungueltig} ungueltige Zeile(n) in {pfad} uebersprungen",
              file=sys.stderr)
    fragetokens = _woerter(text) if text.strip() else set()
    treffer: list[tuple[int, dict[str, Any]]] = []
    for d in eintraege:
        ablauf = d.get("expires_at")
        if ablauf is not None:
            try:
                if date.fromisoformat(str(ablauf)) <= heute:
                    continue
            except ValueError:
                continue
        d_scope = str(d.get("scope") or "global")
        if d_scope != "global" and d_scope != scope:
            continue
        punkte = 0
        if fragetokens:
            tokens = _woerter(f"{d.get('signature', '')} {d.get('statement', '')}")
            gemeinsame = fragetokens & tokens
            if not gemeinsame:
                continue
            punkte = len(gemeinsame)
        treffer.append((punkte, d))
    treffer.sort(key=lambda x: (-x[0], str(x[1].get("id", ""))))
    zeilen: list[str] = []
    for _, d in treffer[:limit]:
        ablauf = d.get("expires_at")
        zeilen.append("{} | {} | {} | {} | {}".format(
            d.get("id", ""), d.get("signature", ""), d.get("statement", ""),
            d.get("scope", "global"), ablauf if ablauf else "null"))
    return zeilen


# ---------------------------------------------------------------------------
# Hauptprogramm
# ---------------------------------------------------------------------------
def _parse_datum(wert: str | None, flag: str) -> date:
    if not wert:
        return date.today()
    try:
        return date.fromisoformat(wert)
    except ValueError as exc:
        raise EingabeFehler(f"{flag} ist kein Datum YYYY-MM-DD: {wert!r}") from exc


def _decisions_pfad(a: argparse.Namespace) -> Path:
    if a.decisions:
        return Path(a.decisions)
    if a.approvals:
        return Path(a.approvals).with_name("decisions.jsonl")
    return Path("decisions.jsonl")


def main(argv: list[str] | None = None) -> int:
    ap = _Parser(
        prog="fail_guard_wiki",
        description="Fail-Guard Stufe C: freigegebene Erkenntnisse ins Wiki, decisions.jsonl, --active",
    )
    ap.add_argument("--report", default=None, help="Report-JSON (fail-guard-report/1)")
    ap.add_argument("--wiki", default=None, help="Zielordner fuer die Seiten (z.B. memory/default)")
    ap.add_argument("--approvals", default=None, help="approvals.json")
    ap.add_argument("--decisions", default=None,
                    help="decisions.jsonl (Standard: decisions.jsonl neben --approvals)")
    ap.add_argument("--apply", action="store_true", help="schreiben; ohne dieses Flag nur Vorschau")
    ap.add_argument("--active", action="store_true", help="aktive Regeln aus decisions.jsonl abfragen")
    ap.add_argument("--scope", default="global", help="Scope fuer --active: global|project:<name>")
    ap.add_argument("--text", default="", help="Fehlertext fuer --active (Stichwort-Ueberlappung)")
    ap.add_argument("--limit", type=int, default=3, help="max. Zeilen fuer --active (Standard: 3)")
    ap.add_argument("--today", default=None, help="Bezugstag YYYY-MM-DD (nur fuer Tests; Standard heute)")
    a = ap.parse_args(argv)

    try:
        heute = _parse_datum(a.today, "--today")

        if a.active:
            for zeile in aktiv(_decisions_pfad(a), a.scope, a.text, a.limit, heute):
                print(zeile)
            return 0

        if not a.report:
            raise EingabeFehler("--report fehlt")
        if not a.wiki:
            raise EingabeFehler("--wiki fehlt")
        if not a.approvals:
            raise EingabeFehler("--approvals fehlt")

        report_pfad = Path(a.report)
        report = _lade_json(report_pfad, "report")
        approvals = _lade_json(Path(a.approvals), "approvals")
        wiki = Path(a.wiki)
        decisions_pfad = _decisions_pfad(a)

        plan = plan_bauen(report, approvals, report_pfad.stem, wiki)
        bestehende, _ = _decisions_lesen(decisions_pfad)
        decisions = _decisions_zeilen(plan, bestehende, set(approvals["signatures"]),
                                      {s["sig"] for s in report.get("signaturen", [])
                                       if isinstance(s, dict) and isinstance(s.get("sig"), str)})
        decisions_text = "".join(json.dumps(d, ensure_ascii=False) + "\n" for d in decisions)
        index_text = index_bauen(plan["eintraege"], heute.isoformat())

        neu = [e for e in plan["eintraege"] if e["action"] == "neu"]
        unveraendert = [e for e in plan["eintraege"] if e["action"] != "neu"]
        if a.apply:
            for e in neu:
                e["geschrieben"] = _schreibe(e["pfad"], e["inhalt"])
            index_pfad = wiki / f"{INDEX_STAMM}.md"
            index_geschrieben = _schreibe(index_pfad, index_text)
            decisions_geschrieben = _schreibe(decisions_pfad, decisions_text)
        else:
            index_pfad = wiki / f"{INDEX_STAMM}.md"
            index_geschrieben = _lese_text(index_pfad) != index_text
            decisions_geschrieben = _lese_text(decisions_pfad) != decisions_text
    except EingabeFehler as exc:
        print(f"fail_guard_wiki: {exc}", file=sys.stderr)
        return 1
    except WerkzeugFehler as exc:
        print(f"fail_guard_wiki: {exc}", file=sys.stderr)
        return 2

    modus = "--apply" if a.apply else "Vorschau, nichts geschrieben"
    print(f"Fail-Guard Wiki ({modus})")
    for e in plan["eintraege"]:
        print(f"  {e['action']:<12} fail-guard-{e['slug']}.md ({e['detail']})")
    for e in neu:
        if e.get("geschrieben") is False:
            print(f"  hinweis      fail-guard-{e['slug']}.md war identisch")

    def zustand(geaendert: bool) -> str:
        if not a.apply:
            return "wuerde schreiben" if geaendert else "unveraendert"
        return "geschrieben" if geaendert else "unveraendert"

    print(f"  index        {INDEX_STAMM}.md ({zustand(index_geschrieben)})")
    print(f"  decisions    {decisions_pfad} ({zustand(decisions_geschrieben)}, {len(decisions)} Zeile(n))")
    for sig, grund in plan["uebersprungen"]:
        print(f"  uebersprungen {sig[:80]}: {grund}")
    for k in plan["kandidaten"]:
        print(f"  kandidat     {k['sig'][:80]} (nicht freigegeben, {k['anzahl']}x)")
    print("fail_guard_wiki: neu={} unveraendert={} uebersprungen={} Kandidaten={} decisions={}".format(
        len(neu), len(unveraendert), len(plan["uebersprungen"]), len(plan["kandidaten"]),
        len(decisions)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
