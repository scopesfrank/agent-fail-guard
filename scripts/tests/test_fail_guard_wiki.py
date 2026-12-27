#!/usr/bin/env python3
"""Tests fuer Stufe C (fail_guard_wiki.py): Shelf-Life, Approval-Gate, Seiten, decisions.jsonl, --active.

Alle Fixtures liegen in temporaeren Verzeichnissen; das echte Wiki und echte
Reports werden nie geoeffnet. stdlib-only, kein Netz.

Aufruf (aus dem Repo-Root agent-fail-guard/):
  python -m unittest scripts/tests/test_fail_guard_wiki.py -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKRIPTE = ROOT / "scripts"
sys.path.insert(0, str(SKRIPTE))

import fail_guard_wiki as fgw  # noqa: E402

HEUTE = "2026-12-28"
VERBOTEN = set('<>:"/\\|?*#')
DECISION_KEYS = {"id", "signature", "statement", "class", "scope", "expires_at", "ttl_days",
                 "approved_at", "wiki", "occurrences", "event_ids"}
INDEX = "fail-guard-erkenntnisse.md"


def schreibe_json(pfad: Path, obj: object) -> None:
    pfad.parent.mkdir(parents=True, exist_ok=True)
    pfad.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


def sig_eintrag(sig: str, klasse: str, anzahl: int = 1, **extra: object) -> dict:
    e = {
        "sig": sig,
        "klasse": klasse,
        "anzahl": anzahl,
        "trend_vorperiode": 0,
        "wiederholfall": False,
        "modellkandidat": False,
        "beispiel": {
            "ts": "2026-12-27T01:18:13+01:00",
            "quelle": "hook_tool",
            "quellen": ["hook"],
            "objekt": "local-abc",
            "klassen_hinweis": "error",
            "referenz": "ref-1",
            "text": sig,
        },
    }
    e.update(extra)
    return e


def report_bauen(signaturen: list[dict], vorschlaege: list[dict] | None = None) -> dict:
    if vorschlaege is None:
        vorschlaege = [
            {"nr": 1, "klasse": "contract_error", "vorschlag": "Preflight erweitern.", "beleg": []},
            {"nr": 2, "klasse": "quota_blocked", "vorschlag": "Kein Retry; Betreiber melden.", "beleg": []},
            {"nr": 3, "klasse": "unclassified", "vorschlag": "Kandidat fuer den Modell-Lauf.", "beleg": []},
        ]
    return {
        "schema": "fail-guard-report/1",
        "generated_at": "2026-12-27T01:20:50+01:00",
        "fenster": {"von": "2026-12-20T23:59:59+01:00", "bis": "2026-12-27T23:59:59+01:00"},
        "totals": {"events": len(signaturen), "invalid_lines": 0, "dropped_min": 0},
        "hinweise": [],
        "quellen": {"cron_exec": 0, "kanban_run": 0, "hook_tool": len(signaturen),
                    "hook_kanban": 0, "hook_dropped": 0},
        "klassen": [],
        "signaturen": signaturen,
        "vorschlaege": vorschlaege,
    }


def lauf_main(*args: str) -> tuple[int, str, str]:
    aus, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(aus), contextlib.redirect_stderr(err):
        rc = fgw.main(list(args))
    return rc, aus.getvalue(), err.getvalue()


def frontmatter(text: str) -> dict[str, str]:
    zeilen = text.splitlines()
    if not zeilen or zeilen[0].strip() != "---":
        return {}
    daten: dict[str, str] = {}
    for zeile in zeilen[1:]:
        if zeile.strip() == "---":
            break
        if ":" not in zeile:
            continue
        key, _, wert = zeile.partition(":")
        daten[key.strip()] = wert.strip()
    return daten


class Wurzel(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="fgwiki_")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.wiki = self.tmp / "wiki"
        self.report = self.tmp / "fail_guard_2026-12-27.json"
        self.approvals = self.tmp / "approvals.json"
        self.decisions = self.tmp / "decisions.jsonl"

    def baue(self, signaturen: list[dict], approvals: dict[str, dict],
             vorschlaege: list[dict] | None = None) -> None:
        schreibe_json(self.report, report_bauen(signaturen, vorschlaege))
        schreibe_json(self.approvals, {"signatures": approvals})

    def lauf(self, *extra: str) -> tuple[int, str, str]:
        return lauf_main("--report", str(self.report), "--wiki", str(self.wiki),
                         "--approvals", str(self.approvals), "--today", HEUTE, *extra)

    def seite(self, slug: str) -> str:
        return (self.wiki / f"fail-guard-{slug}.md").read_text(encoding="utf-8")

    def decision_zeilen(self) -> list[dict]:
        return [json.loads(z) for z in
                self.decisions.read_text(encoding="utf-8").splitlines() if z.strip()]

    def aktive(self, *extra: str) -> tuple[int, list[str], str]:
        rc, aus, err = lauf_main("--active", "--decisions", str(self.decisions),
                                 "--today", HEUTE, *extra)
        return rc, [z for z in aus.splitlines() if z.strip()], err


# ---------------------------------------------------------------------------
# Shelf-Life (jede Regel einzeln inkl. Override)
# ---------------------------------------------------------------------------
class ShelfLifeTest(unittest.TestCase):
    def test_override_durable_gewinnt_vor_klasse(self) -> None:
        sl, ttl, quelle = fgw.shelf_life_regel("exit 429", "quota_blocked", "quota aufgebraucht",
                                               {"shelf_life": "durable"})
        self.assertEqual((sl, ttl, quelle), ("durable", None, "override"))

    def test_override_dated_mit_ttl_gewinnt(self) -> None:
        sl, ttl, quelle = fgw.shelf_life_regel("preflight marker fehlt", "contract_error",
                                               "preflight erweitern", {"shelf_life": "dated", "ttl_days": 3})
        self.assertEqual((sl, ttl, quelle), ("dated", 3, "override"))

    def test_override_dated_ohne_ttl_nutzt_standard(self) -> None:
        sl, ttl, _ = fgw.shelf_life_regel("preflight marker fehlt", "contract_error",
                                          "preflight erweitern", {"shelf_life": "dated"})
        self.assertEqual((sl, ttl), ("dated", 14))

    def test_quota_blocked_7_tage(self) -> None:
        sl, ttl, quelle = fgw.shelf_life_regel("rate limit erreicht", "quota_blocked",
                                               "rate limit erreicht", {})
        self.assertEqual((sl, ttl, quelle), ("dated", 7, "quota_blocked"))

    def test_gate_failed_30_tage(self) -> None:
        sl, ttl, quelle = fgw.shelf_life_regel("abnahme gate offen", "gate_failed",
                                               "abnahme gate offen", {})
        self.assertEqual((sl, ttl, quelle), ("dated", 30, "gate_failed"))

    def test_textsignal_14_tage(self) -> None:
        faelle = {
            "ziffer": "exit 2",
            "datum": "stand 2026-12-27 falsch",
            "version": "tool 1.2 fehlt",
            "guthaben": "guthaben leer",
            "modell": "modell acme/vision nicht da",
            "port": "verbindung auf port 8080 abgelehnt",
            "pfad": "pfad C:\\Temp\\x fehlt",
        }
        for name, sig in faelle.items():
            with self.subTest(name=name):
                sl, ttl, quelle = fgw.shelf_life_regel(sig, "contract_error", "regel", {})
                self.assertEqual((sl, ttl), ("dated", 14))
                self.assertTrue(quelle.startswith("textsignal:"))

    def test_textsignal_in_statement_zaehlt(self) -> None:
        sl, ttl, _ = fgw.shelf_life_regel("preflight marker fehlt", "contract_error",
                                          "gilt nur fuer version 2.4", {})
        self.assertEqual((sl, ttl), ("dated", 14))

    def test_durable_klassen(self) -> None:
        for klasse in ("contract_error", "capability_blocked", "hypothesis_wrong", "technique_failed"):
            with self.subTest(klasse=klasse):
                sl, ttl, quelle = fgw.shelf_life_regel("marker fehlt", klasse, "regel ohne signal", {})
                self.assertEqual((sl, ttl, quelle), ("durable", None, klasse))

    def test_unclassified_und_turn_cap_ohne_override_ueberspringen(self) -> None:
        for klasse in ("unclassified", "turn_cap"):
            with self.subTest(klasse=klasse):
                sl, ttl, _ = fgw.shelf_life_regel("irgendwas schief", klasse, "regel", {})
                self.assertIsNone(sl)
                self.assertIsNone(ttl)


# ---------------------------------------------------------------------------
# Vorschau, Approval-Gate, Seiten
# ---------------------------------------------------------------------------
class SeitenTest(Wurzel):
    SIG_CONTRACT = "preflight marker fehlt"

    def test_vorschau_schreibt_nichts(self) -> None:
        self.baue([sig_eintrag(self.SIG_CONTRACT, "contract_error", anzahl=2)],
                  {self.SIG_CONTRACT: {"approved_at": "2026-12-27", "note": "geprueft"}})
        rc, aus, _ = self.lauf()
        self.assertEqual(rc, 0)
        self.assertIn("Vorschau, nichts geschrieben", aus)
        self.assertIn("neu=1", aus)
        self.assertFalse(self.wiki.exists())
        self.assertFalse(self.decisions.exists())

    def test_apply_legt_seite_mit_pflichtfeldern_an(self) -> None:
        self.baue([sig_eintrag(self.SIG_CONTRACT, "contract_error", anzahl=2)],
                  {self.SIG_CONTRACT: {"approved_at": "2026-12-27", "note": "geprueft"}})
        rc, aus, _ = self.lauf("--apply")
        self.assertEqual(rc, 0)
        self.assertIn("neu=1", aus)
        text = self.seite("preflight-marker-fehlt")
        fm = frontmatter(text)
        for key in ("title", "spine", "type", "status", "owner", "source", "last_verified",
                    "review_interval_days", "tags", "signature", "class", "shelf_life",
                    "expires_at", "approved_at", "report"):
            self.assertIn(key, fm, f"Frontmatter-Feld fehlt: {key}")
        self.assertEqual(fm["spine"], "memory")
        self.assertEqual(fm["type"], "memory")
        self.assertEqual(fm["status"], "verified")
        self.assertEqual(fm["owner"], "default")
        self.assertEqual(fm["source"], "fail-guard")
        self.assertEqual(fm["last_verified"], "2026-12-27")
        self.assertEqual(fm["review_interval_days"], "365")
        self.assertEqual(fm["tags"], "[fail-guard, contract_error]")
        self.assertEqual(json.loads(fm["signature"]), self.SIG_CONTRACT)
        self.assertEqual(fm["class"], "contract_error")
        self.assertEqual(fm["shelf_life"], "durable")
        self.assertEqual(fm["expires_at"], "null")
        self.assertEqual(fm["approved_at"], "2026-12-27")
        self.assertEqual(fm["report"], "fail_guard_2026-12-27")
        self.assertNotIn("event_ids", fm)
        self.assertIn("# Fail-Guard: ", text)
        for abschnitt in ("## Regel", "## Vorschlag", "## Belege", "## Historie"):
            self.assertIn(abschnitt, text)
        self.assertIn("Preflight erweitern.", text)
        self.assertIn("- Signatur: `preflight marker fehlt`", text)
        self.assertIn("- Klasse: contract_error", text)
        self.assertIn("- Anzahl: 2", text)
        self.assertIn("- Quellen: hook", text)
        self.assertIn("- **2026-12-27**: freigegeben (geprueft)", text)

    def test_dated_seite_hat_expires_und_review(self) -> None:
        sig = "rate limit erreicht"
        self.baue([sig_eintrag(sig, "quota_blocked", anzahl=1)],
                  {sig: {"approved_at": "2026-12-27", "note": "", "statement": "Kein Retry."}})
        rc, _, _ = self.lauf("--apply")
        self.assertEqual(rc, 0)
        fm = frontmatter(self.seite("rate-limit-erreicht"))
        self.assertEqual(fm["shelf_life"], "dated")
        self.assertEqual(fm["expires_at"], "2027-01-03")
        self.assertEqual(fm["review_interval_days"], "7")
        self.assertIn("- **2026-12-27**: freigegeben\n", self.seite("rate-limit-erreicht"))

    def test_event_ids_in_frontmatter_wenn_vorhanden(self) -> None:
        sig = "preflight marker fehlt"
        self.baue([sig_eintrag(sig, "contract_error", event_ids=["ev-1", "ev-2"])],
                  {sig: {"approved_at": "2026-12-27"}})
        self.lauf("--apply")
        fm = frontmatter(self.seite("preflight-marker-fehlt"))
        self.assertEqual(json.loads(fm["event_ids"]), ["ev-1", "ev-2"])

    def test_approval_gate_zaehlt_kandidaten(self) -> None:
        self.baue(
            [sig_eintrag("preflight marker fehlt", "contract_error"),
             sig_eintrag("irgendwas schief", "unclassified", anzahl=3)],
            {"preflight marker fehlt": {"approved_at": "2026-12-27"}},
        )
        rc, aus, _ = self.lauf("--apply")
        self.assertEqual(rc, 0)
        self.assertTrue((self.wiki / "fail-guard-preflight-marker-fehlt.md").is_file())
        self.assertFalse((self.wiki / "fail-guard-irgendwas-schief.md").exists())
        self.assertIn("Kandidaten=1", aus)
        self.assertIn("kandidat     irgendwas schief (nicht freigegeben, 3x)", aus)
        self.assertEqual([d["signature"] for d in self.decision_zeilen()], ["preflight marker fehlt"])

    def test_unclassified_ohne_override_uebersprungen(self) -> None:
        sig = "irgendwas schief"
        self.baue([sig_eintrag(sig, "unclassified", anzahl=3)],
                  {sig: {"approved_at": "2026-12-27", "note": "kandidat"}})
        rc, aus, _ = self.lauf("--apply")
        self.assertEqual(rc, 0)
        self.assertIn("uebersprungen=1", aus)
        self.assertIn("Kandidaten=0", aus)
        self.assertFalse((self.wiki / "fail-guard-irgendwas-schief.md").exists())
        self.assertEqual(self.decision_zeilen(), [])
        self.assertIn("Keine freigegebenen Erkenntnisse.", (self.wiki / INDEX).read_text(encoding="utf-8"))

    def test_unclassified_mit_override_wird_geschrieben(self) -> None:
        sig = "irgendwas schief"
        self.baue([sig_eintrag(sig, "unclassified", anzahl=3)],
                  {sig: {"approved_at": "2026-12-27", "shelf_life": "durable",
                         "statement": "Unbekannter Fehler bleibt offen."}})
        rc, aus, _ = self.lauf("--apply")
        self.assertEqual(rc, 0)
        self.assertIn("neu=1", aus)
        fm = frontmatter(self.seite("irgendwas-schief"))
        self.assertEqual(fm["shelf_life"], "durable")
        self.assertEqual(fm["expires_at"], "null")

    def test_titel_und_dateiname_ohne_verbotene_zeichen(self) -> None:
        sig = "gate <x> fehlt"
        statement = 'Regel: "<a>/b\\c|d?e*f#g" pruefen'
        self.baue([sig_eintrag(sig, "contract_error")],
                  {sig: {"approved_at": "2026-12-27", "statement": statement}})
        rc, _, _ = self.lauf("--apply")
        self.assertEqual(rc, 0)
        dateien = sorted(p.name for p in self.wiki.iterdir())
        self.assertTrue(dateien)
        for name in dateien:
            self.assertFalse(VERBOTEN & set(name), f"verbotenes Zeichen im Dateinamen: {name}")
        fm = frontmatter(self.seite("gate-x-fehlt"))
        titel = json.loads(fm["title"])
        self.assertFalse(VERBOTEN & set(titel), f"verbotenes Zeichen im Titel: {titel!r}")
        self.assertTrue(titel)

    def test_slug_kollision_haengt_acht_hex_an(self) -> None:
        self.baue([sig_eintrag("a/b", "contract_error"), sig_eintrag("a b", "contract_error")],
                  {"a/b": {"approved_at": "2026-12-27"}, "a b": {"approved_at": "2026-12-27"}})
        rc, _, _ = self.lauf("--apply")
        self.assertEqual(rc, 0)
        namen = sorted(p.stem for p in self.wiki.glob("fail-guard-*.md")
                       if p.name != INDEX)
        self.assertEqual(len(namen), 2)
        for n in namen:
            self.assertRegex(n, r"^fail-guard-a-b-[0-9a-f]{8}$")

    def test_slug_normalisierung(self) -> None:
        self.assertEqual(fgw.slug_basis("Exit <N>  /  Foo!!"), "exit-n-foo")
        lang = "a" * 100
        self.assertEqual(len(fgw.slug_basis(lang)), 48)

    def test_idempotenz_zweiter_apply_schreibt_nichts(self) -> None:
        sig = "preflight marker fehlt"
        self.baue([sig_eintrag(sig, "contract_error")],
                  {sig: {"approved_at": "2026-12-27", "note": "geprueft"}})
        self.lauf("--apply")
        pfad = self.wiki / "fail-guard-preflight-marker-fehlt.md"
        inhalt_1 = pfad.read_text(encoding="utf-8")
        mtime_1 = os.stat(pfad).st_mtime_ns
        index_1 = (self.wiki / INDEX).read_text(encoding="utf-8")
        decisions_1 = self.decisions.read_text(encoding="utf-8")
        rc, aus, _ = self.lauf("--apply")
        self.assertEqual(rc, 0)
        self.assertIn("neu=0", aus)
        self.assertIn("unveraendert=1", aus)
        self.assertEqual(pfad.read_text(encoding="utf-8"), inhalt_1)
        self.assertEqual(os.stat(pfad).st_mtime_ns, mtime_1)
        self.assertEqual((self.wiki / INDEX).read_text(encoding="utf-8"), index_1)
        self.assertEqual(self.decisions.read_text(encoding="utf-8"), decisions_1)

    def test_historie_wird_append_und_nicht_dupliziert(self) -> None:
        sig = "preflight marker fehlt"
        self.baue([sig_eintrag(sig, "contract_error")],
                  {sig: {"approved_at": "2026-12-27", "note": "erste pruefung"}})
        self.lauf("--apply")
        self.baue([sig_eintrag(sig, "contract_error")],
                  {sig: {"approved_at": "2026-12-28", "note": "nachgeprueft"}})
        rc, aus, _ = self.lauf("--apply", "--today", "2026-12-28")
        self.assertEqual(rc, 0)
        self.assertIn("neu=1", aus)
        text = self.seite("preflight-marker-fehlt")
        self.assertIn("- **2026-12-27**: freigegeben (erste pruefung)", text)
        self.assertIn("- **2026-12-28**: freigegeben (nachgeprueft)", text)
        self.assertEqual(text.count("## Historie"), 1)
        # dritter Lauf mit gleicher Eingabe aendert nichts mehr
        rc, aus, _ = self.lauf("--apply", "--today", "2026-12-28")
        self.assertIn("neu=0", aus)
        self.assertEqual(self.seite("preflight-marker-fehlt"), text)

    def test_indexseite_listet_alle_seiten_sortiert(self) -> None:
        self.baue([sig_eintrag("zeta marker fehlt", "contract_error"),
                   sig_eintrag("alpha marker fehlt", "contract_error")],
                  {"zeta marker fehlt": {"approved_at": "2026-12-26", "statement": "Zeta Regel."},
                   "alpha marker fehlt": {"approved_at": "2026-12-27", "statement": "Alpha Regel."}})
        rc, _, _ = self.lauf("--apply")
        self.assertEqual(rc, 0)
        text = (self.wiki / INDEX).read_text(encoding="utf-8")
        fm = frontmatter(text)
        self.assertEqual(fm["spine"], "memory")
        self.assertEqual(fm["type"], "memory")
        self.assertEqual(fm["status"], "verified")
        self.assertEqual(fm["owner"], "default")
        self.assertEqual(fm["source"], "fail-guard")
        self.assertEqual(fm["last_verified"], "2026-12-27")
        self.assertEqual(fm["tags"], "[fail-guard, index]")
        zeilen = [z for z in text.splitlines() if z.startswith("- ")]
        self.assertEqual(zeilen, [
            "- [[fail-guard-alpha-marker-fehlt]] - Alpha Regel.",
            "- [[fail-guard-zeta-marker-fehlt]] - Zeta Regel.",
        ])

    def test_schreibfehler_exitcode_2(self) -> None:
        sig = "preflight marker fehlt"
        self.baue([sig_eintrag(sig, "contract_error")], {sig: {"approved_at": "2026-12-27"}})
        self.wiki.write_text("kein ordner", encoding="utf-8")
        rc, _, err = self.lauf("--apply")
        self.assertEqual(rc, 2)
        self.assertIn("fail_guard_wiki:", err)


# ---------------------------------------------------------------------------
# decisions.jsonl
# ---------------------------------------------------------------------------
class DecisionsTest(Wurzel):
    def test_inhalt_keys_sortierung_und_wiki_pfad(self) -> None:
        self.baue([sig_eintrag("zeta marker fehlt", "contract_error", anzahl=4, event_ids=["e1"]),
                   sig_eintrag("rate limit erreicht", "quota_blocked", anzahl=2)],
                  {"zeta marker fehlt": {"approved_at": "2026-12-26", "statement": "Zeta Regel.",
                                         "scope": "project:alpha"},
                   "rate limit erreicht": {"approved_at": "2026-12-27"}})
        rc, _, _ = self.lauf("--apply")
        self.assertEqual(rc, 0)
        zeilen = self.decision_zeilen()
        self.assertEqual(len(zeilen), 2)
        ids = [z["id"] for z in zeilen]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(len(set(ids)), 2)
        for z in zeilen:
            self.assertEqual(set(z.keys()), DECISION_KEYS)
        nach_sig = {z["signature"]: z for z in zeilen}
        zeta = nach_sig["zeta marker fehlt"]
        self.assertEqual(zeta["statement"], "Zeta Regel.")
        self.assertEqual(zeta["class"], "contract_error")
        self.assertEqual(zeta["scope"], "project:alpha")
        self.assertIsNone(zeta["expires_at"])
        self.assertIsNone(zeta["ttl_days"])
        self.assertEqual(zeta["approved_at"], "2026-12-26")
        self.assertEqual(zeta["wiki"], "memory/default/fail-guard-zeta-marker-fehlt.md")
        self.assertEqual(zeta["occurrences"], 4)
        self.assertEqual(zeta["event_ids"], ["e1"])
        quota = nach_sig["rate limit erreicht"]
        self.assertEqual(quota["scope"], "global")
        self.assertEqual(quota["expires_at"], "2027-01-03")
        self.assertEqual(quota["ttl_days"], 7)
        self.assertEqual(quota["statement"], "rate limit erreicht")
        self.assertEqual(quota["event_ids"], [])
        # Idempotenz: zweiter Lauf erzeugt keine Duplikate
        self.lauf("--apply")
        self.assertEqual(len(self.decision_zeilen()), 2)

    def test_altfreigaben_bleiben_erhalten(self) -> None:
        a, b = "preflight marker fehlt", "rate limit erreicht"
        freigaben = {a: {"approved_at": "2026-12-26"}, b: {"approved_at": "2026-12-26"}}
        self.baue([sig_eintrag(a, "contract_error"), sig_eintrag(b, "quota_blocked")], freigaben)
        self.lauf("--apply")
        self.assertEqual(len(self.decision_zeilen()), 2)
        # neuer Report kennt nur noch a; b bleibt als Altfreigabe in decisions
        self.baue([sig_eintrag(a, "contract_error")], freigaben)
        rc, _, _ = self.lauf("--apply")
        self.assertEqual(rc, 0)
        sigs = sorted(z["signature"] for z in self.decision_zeilen())
        self.assertEqual(sigs, [a, b])
        # Freigabe entzogen -> Eintrag verschwindet
        freigaben.pop(b)
        self.baue([sig_eintrag(a, "contract_error")], freigaben)
        self.lauf("--apply")
        self.assertEqual([z["signature"] for z in self.decision_zeilen()], [a])


# ---------------------------------------------------------------------------
# --active
# ---------------------------------------------------------------------------
class AktivTest(Wurzel):
    def setUp(self) -> None:
        super().setUp()
        self.sig_a = "preflight marker fehlt"
        self.sig_b = "quota ueberschritten im lauf"
        self.sig_c = "messwert unter schwellwert"
        self.baue(
            [sig_eintrag(self.sig_a, "contract_error"),
             sig_eintrag(self.sig_b, "quota_blocked"),
             sig_eintrag(self.sig_c, "gate_failed")],
            {
                self.sig_a: {"approved_at": "2026-12-27", "statement": "preflight marker im auftrag pruefen"},
                self.sig_b: {"approved_at": "2026-12-27", "statement": "quota ueberschritten im lauf"},
                self.sig_c: {"approved_at": "2026-12-27", "statement": "messwert unter schwellwert",
                             "scope": "project:alpha"},
            },
        )
        rc, aus, err = self.lauf("--apply")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.decision_zeilen()), 3)

    def test_scope_global_ohne_text(self) -> None:
        rc, zeilen, _ = self.aktive("--scope", "global")
        self.assertEqual(rc, 0)
        self.assertEqual(len(zeilen), 2)
        sigs = [z.split(" | ")[1] for z in zeilen]
        self.assertEqual(sorted(sigs), sorted([self.sig_a, self.sig_b]))
        # Format: id | signature | statement | scope | expires_at
        for z in zeilen:
            teile = z.split(" | ")
            self.assertEqual(len(teile), 5)
            self.assertEqual(teile[3], "global")
            self.assertTrue(teile[0].startswith("fg-"))
        exp = {z.split(" | ")[1]: z.split(" | ")[4] for z in zeilen}
        self.assertEqual(exp[self.sig_a], "null")
        self.assertEqual(exp[self.sig_b], "2027-01-03")

    def test_scope_project_plus_global(self) -> None:
        rc, zeilen, _ = self.aktive("--scope", "project:alpha", "--limit", "10")
        self.assertEqual(rc, 0)
        self.assertEqual({z.split(" | ")[1] for z in zeilen},
                         {self.sig_a, self.sig_b, self.sig_c})
        rc, zeilen, _ = self.aktive("--scope", "project:beta", "--limit", "10")
        self.assertEqual({z.split(" | ")[1] for z in zeilen}, {self.sig_a, self.sig_b})

    def test_expired_zaehlt_nicht(self) -> None:
        # sig_b (quota, 7 Tage ab 2026-12-27) ist am 2027-01-03 abgelaufen
        rc, aus, _ = lauf_main("--active", "--decisions", str(self.decisions),
                               "--today", "2027-01-03")
        zeilen = [z for z in aus.splitlines() if z.strip()]
        self.assertEqual(rc, 0)
        self.assertEqual([z.split(" | ")[1] for z in zeilen], [self.sig_a])
        rc, aus, _ = lauf_main("--active", "--decisions", str(self.decisions),
                               "--today", "2027-01-02")
        zeilen = [z for z in aus.splitlines() if z.strip()]
        self.assertEqual(len(zeilen), 2)

    def test_texttreffer_stichwoerter(self) -> None:
        rc, zeilen, _ = self.aktive("--scope", "global", "--text", "preflight auftrag")
        self.assertEqual(rc, 0)
        self.assertEqual([z.split(" | ")[1] for z in zeilen], [self.sig_a])
        rc, zeilen, _ = self.aktive("--scope", "project:alpha", "--text", "messwert")
        self.assertEqual([z.split(" | ")[1] for z in zeilen], [self.sig_c])
        # Woerter unter 4 Zeichen zaehlen nicht
        rc, zeilen, _ = self.aktive("--scope", "global", "--text", "im lauf")
        self.assertEqual([z.split(" | ")[1] for z in zeilen], [self.sig_b])

    def test_limit_begrenzt(self) -> None:
        rc, zeilen, _ = self.aktive("--scope", "project:alpha", "--limit", "2")
        self.assertEqual(rc, 0)
        self.assertEqual(len(zeilen), 2)
        rc, zeilen, _ = self.aktive("--scope", "project:alpha", "--limit", "1")
        self.assertEqual(len(zeilen), 1)

    def test_ohne_treffer_exit_0(self) -> None:
        rc, zeilen, err = self.aktive("--text", "xyzzy quux")
        self.assertEqual(rc, 0)
        self.assertEqual(zeilen, [])
        self.assertEqual(err, "")

    def test_fehlende_decisions_datei_exit_0(self) -> None:
        rc, aus, err = lauf_main("--active", "--decisions", str(self.tmp / "fehlt.jsonl"),
                                 "--today", HEUTE)
        self.assertEqual(rc, 0)
        self.assertEqual(aus.strip(), "")
        self.assertIn("fehlt", err)

    def test_ungueltiger_scope_exit_1(self) -> None:
        rc, _, err = self.aktive("--scope", "irgendwas")
        self.assertEqual(rc, 1)
        self.assertIn("--scope", err)


# ---------------------------------------------------------------------------
# Exitcodes / Eingabefehler
# ---------------------------------------------------------------------------
class EingabeTest(Wurzel):
    def test_fehlender_report_exit_1(self) -> None:
        self.baue([], {})
        self.report.unlink()
        rc, _, err = self.lauf()
        self.assertEqual(rc, 1)
        self.assertIn("report fehlt", err)

    def test_kaputtes_approvals_json_exit_1(self) -> None:
        self.baue([sig_eintrag("preflight marker fehlt", "contract_error")], {})
        self.approvals.write_text("{kaputt", encoding="utf-8")
        rc, _, err = self.lauf()
        self.assertEqual(rc, 1)
        self.assertIn("JSON", err)

    def test_approvals_ohne_signatures_exit_1(self) -> None:
        schreibe_json(self.report, report_bauen([sig_eintrag("preflight marker fehlt", "contract_error")]))
        schreibe_json(self.approvals, {"andere": {}})
        rc, _, err = self.lauf()
        self.assertEqual(rc, 1)
        self.assertIn("signatures", err)

    def test_ungueltiges_today_exit_1(self) -> None:
        self.baue([], {})
        rc, _, err = self.lauf("--today", "27.12.2026")
        self.assertEqual(rc, 1)
        self.assertIn("--today", err)

    def test_fehlende_pflichtflags_exit_1(self) -> None:
        for weggelassen in ("--report", "--wiki", "--approvals"):
            with self.subTest(flag=weggelassen):
                werte = {"--report": self.report, "--wiki": self.wiki, "--approvals": self.approvals}
                werte.pop(weggelassen)
                args: list[str] = []
                for k, v in werte.items():
                    args += [k, str(v)]
                rc, _, err = lauf_main(*args)
                self.assertEqual(rc, 1)
                self.assertIn(weggelassen, err)


if __name__ == "__main__":
    unittest.main()
