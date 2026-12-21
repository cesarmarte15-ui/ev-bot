"""python -m unittest discover tests — sin red ni créditos."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

KEY = "FAKEKEY1234567890"
_tmp = tempfile.mkdtemp()
os.environ.update(ODDS_API_KEY=KEY, HISTORY_ENABLED="0", INJURIES_ENABLED="0", ONLY_TODAY="0", DATABASE_URL="",
                  USAGE_FILE=os.path.join(_tmp, "usage.json"), HISTORY_DB=os.path.join(_tmp, "h.db"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests  # noqa: E402
import app as web  # noqa: E402
import ev_engine as e  # noqa: E402

BOOKS = (("pinnacle", "Pinnacle"), ("fanduel", "FanDuel"), ("betmgm", "BetMGM"), ("draftkings", "DraftKings"))


def game(gid, hours, market, prices):
    """prices: {title: [(name, price, point), ...]}"""
    start = datetime.now(timezone.utc) + timedelta(hours=hours)
    return {
        "id": gid, "home_team": "A", "away_team": "B",
        "commence_time": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bookmakers": [{"key": k, "title": t, "markets": [{"key": market, "outcomes": [
            {"name": n, "price": p, "point": pt} for n, p, pt in prices[t]]}]}
            for k, t in BOOKS if t in prices],
    }


class ApiKeyLeak(unittest.TestCase):
    def setUp(self):
        e._cache.clear()

    def test_error_de_conexion_no_expone_la_clave(self):
        def boom(url, params=None, **_):
            raise requests.ConnectionError(f"Max retries exceeded with url: {url}?apiKey={params['apiKey']}")
        with mock.patch.object(e.requests, "get", boom), self.assertLogs("ev_engine") as logs:
            dash = e.get_dashboard(["NFL"])
        self.assertTrue(dash["warnings"])
        self.assertNotIn(KEY, json.dumps(dash))
        fmt = __import__("logging").Formatter()
        self.assertNotIn(KEY, "\n".join(fmt.format(r) for r in logs.records))

    def test_error_http_no_expone_la_clave(self):
        r = mock.Mock(status_code=401, headers={})
        r.json.return_value = {"message": f"bad key {KEY}"}
        with mock.patch.object(e.requests, "get", return_value=r), self.assertRaises(RuntimeError) as cm:
            e._api_get("/sports", {})
        self.assertNotIn(KEY, str(cm.exception))


class CreditSpend(unittest.TestCase):
    def test_limpiar_cache_no_permite_volver_a_pagar_cuotas(self):
        e._cache.clear()
        e._cache_set("__sports__", ["x"])
        client = web.app.test_client()
        with mock.patch.object(e, "_api_get", return_value=[]) as api:
            e.fetch_odds("x")
            for _ in range(3):
                self.assertEqual(client.post("/api/clear-cache").status_code, 200)
                e.fetch_odds("x", force_refresh=True)
            self.assertEqual(api.call_count, 1)
            self.assertNotIn("__sports__", e._cache)
            # Pasado el mínimo, "Actualizar" sí renueva.
            ts, data = e._cache["x:odds"]
            e._cache["x:odds"] = (ts - e.MIN_FORCE_REFRESH_MIN * 60 - 1, data)
            e.fetch_odds("x", force_refresh=True)
            self.assertEqual(api.call_count, 2)

    def test_get_no_limpia(self):
        self.assertEqual(web.app.test_client().get("/api/clear-cache").status_code, 405)


class PersistentOdds(unittest.TestCase):
    def setUp(self):
        e._cache.clear()
        p = mock.patch.object(e.history, "HISTORY_ENABLED", True)
        p.start()
        self.addCleanup(p.stop)
        with e.history._db() as db:
            db.exec("DELETE FROM meta")

    def test_un_reinicio_no_vuelve_a_cobrar(self):
        with mock.patch.object(e, "_api_get", return_value=[{"id": "ñ"}]) as api:
            e.fetch_odds("x")
            e._cache.clear()  # reinicio
            data, from_cache, _, _ = e.fetch_odds("x")
            self.assertEqual((data, from_cache), ([{"id": "ñ"}], True))
            e._cache.clear()
            e.fetch_odds("x", force_refresh=True)  # recién pedidas: tampoco
            self.assertEqual(api.call_count, 1)

    def test_la_copia_conserva_su_hora_y_vence(self):
        e.history.save_odds("x", e.time.time() - e.CACHE_TTL - 1, ["vieja"])
        with mock.patch.object(e, "_api_get", return_value=["nueva"]) as api:
            self.assertEqual(e.fetch_odds("x")[0], ["nueva"])
            self.assertEqual(api.call_count, 1)

    def test_cuotas_de_ayer_no_tapan_las_de_hoy(self):
        e._cache_set("x:odds", ["ayer"])
        manana = e._local_today() + timedelta(days=1)
        with mock.patch.object(e, "ONLY_TODAY", True), mock.patch.object(e, "_local_today", return_value=manana), \
                mock.patch.object(e, "_api_get", return_value=["hoy"]):
            self.assertEqual(e.fetch_odds("x")[0], ["hoy"])

    def test_base_caida_no_rompe(self):
        with mock.patch.object(e.history, "_db", side_effect=RuntimeError("caida")), \
                mock.patch.object(e, "_api_get", return_value=["ok"]), self.assertLogs("history"):
            self.assertEqual(e.fetch_odds("x")[0], ["ok"])


class Favorites(unittest.TestCase):
    def test_todos_los_favoritos_del_rango_por_hora(self):
        def s(p, t, m="ML", b=5):
            return {"probability": p, "start_time": t, "short_market": m, "book_count": b, "color": "red"}
        sigs = [s(69.9, "3"), s(55, "1"), s(70, "0"), s(54.9, "0"), s(60, "2"), s(60, "0", "SPR"), s(60, "0", b=2)]
        self.assertEqual([x["probability"] for x in e.favorite_picks(sigs)], [55, 60, 69.9])

    def test_historial_migra_y_no_mezcla_favoritos(self):
        h = e.history
        path = os.path.join(_tmp, "vieja.db")
        old = [q.replace("        is_fav            INTEGER NOT NULL DEFAULT 0,\n", "") for q in h._SCHEMA]
        self.assertNotIn("is_fav", "".join(old))
        con = h.sqlite3.connect(path)
        for q in old:
            con.execute(q)
        con.execute("INSERT INTO picks (id, created_at, pick_date, sport, sport_key, start_time, market, outcome, is_top)"
                    " VALUES ('v', '', '2026-12-01', 'NHL', 'x', '2026-12-01', 'ML', 'A', 1)")
        con.commit()
        con.close()
        sig = {"sport": "NHL", "event_id": "1", "start_time": "2030-01-01T00:00:00Z", "short_market": "ML",
               "outcome": "B", "odds": -150, "color": "red"}
        with mock.patch.object(h, "HISTORY_DB", path), mock.patch.object(h, "_schema_ready", False), \
                mock.patch.object(h, "_seen_flags", {}):
            self.assertEqual(h.record({"favorites": [sig]}, True, {"NHL": "x"}), 1)
            self.assertEqual(h.record({"favorites": [sig]}, True, {"NHL": "x"}), 0)
            todo, fav = h.query(), h.query(tier="fav")
        self.assertEqual([r["id"] for r in todo["rows"]], ["v"])
        self.assertEqual({t["tier"]: t["total"] for t in todo["by_tier"]}, {"top": 1, "fav": 1})
        self.assertEqual([r["outcome"] for r in fav["rows"]], ["B"])


class HighOddsOrder(unittest.TestCase):
    def test_sospechosas_al_final_y_no_se_pierde_ninguna(self):
        def s(odds, ev):
            return {"odds": odds, "ev": ev, "decimal_odds": 1 + odds / 100, "edge": 1.5, "book_count": 5,
                    "fair_source": "sharp:Pinnacle", "probability": 30}
        out = e.high_odds_picks([s(160, 9.0), s(300, 3.9), s(170, 2.9), s(450, 4.0)])
        self.assertEqual([(x["odds"], x["ev_suspicious"]) for x in out],
                         [(170, False), (300, False), (160, True), (450, True)])


class OnePickPerGame(unittest.TestCase):
    def sig(self, market, outcome):
        return {"sport": "NHL", "event_id": "g1", "start_time": "2099-01-01T00:00:00Z",
                "short_market": market, "outcome": outcome, "odds": -150, "color": "blue"}

    def test_no_guarda_picks_opuestos_y_limpia_los_viejos(self):
        h = e.history
        path = os.path.join(_tmp, "dup.db")
        with mock.patch.object(h, "HISTORY_DB", path), mock.patch.object(h, "_schema_ready", False), \
                mock.patch.object(h, "_seen_flags", {}):
            keys = {"NHL": "x"}
            ml, spr = self.sig("ML", "Minnesota Wild"), self.sig("SPR", "Montreal")
            self.assertEqual(h.record({"top_plays": [ml], "efficiency_blue": [ml]}, True, keys), 1)
            # Otra actualización elige el otro lado: no entra en Top ni PROBABLE...
            self.assertEqual(h.record({"top_plays": [spr], "efficiency_blue": [spr]}, True, keys), 0)
            # ...pero sí en otro nivel que todavía no tiene pick de ese partido.
            self.assertEqual(h.record({"high_odds": [spr]}, True, keys), 1)
            rows = {r["id"].split("|")[2]: r for r in h.query(limit=10)["rows"]}
            self.assertEqual((rows["ML"]["is_top"], rows["ML"]["is_eff"], rows["ML"]["is_high"]), (1, 1, 0))
            self.assertEqual((rows["SPR"]["is_top"], rows["SPR"]["is_eff"], rows["SPR"]["is_high"]), (0, 0, 1))
            # Duplicados guardados antes del arreglo: queda el primero.
            with h._db() as db:
                db.exec("UPDATE picks SET is_top = 1, created_at = 'z' WHERE id LIKE '%|SPR|%'")
                self.assertEqual(h._dedupe_flags(db), 1)
                self.assertEqual(h._dedupe_flags(db), 0)
                self.assertEqual(db.all("SELECT is_top FROM picks WHERE id LIKE '%|SPR|%'")[0]["is_top"], 0)


class Injuries(unittest.TestCase):
    def payload(self):
        now = datetime.now(timezone.utc)
        iso = lambda h: (now - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%MZ")
        return {"injuries": [
            {"displayName": "LA Clippers", "injuries": [
                {"status": "Out", "date": iso(200), "athlete": {"shortName": "K. Leonard"}, "shortComment": "rodilla"},
                {"status": "Day-To-Day", "date": iso(5), "athlete": {"shortName": "J. Harden"}},
                {"status": "Active", "date": iso(1), "athlete": {"shortName": "X. Activo"}}]},
            {"displayName": "Montreal Canadiens", "injuries": [
                {"status": "Out", "date": iso(300), "athlete": {"shortName": "P. Lejos"}}]},
        ]}

    def test_parse_traduce_ordena_y_quita_activos(self):
        teams = e.injuries.parse(self.payload(), datetime.now(timezone.utc))
        cl = teams["LA Clippers"]
        self.assertEqual([(x["player"], x["status"], x["recent"]) for x in cl],
                         [("J. Harden", "Día a día", True), ("K. Leonard", "Fuera", False)])

    def test_une_nombres_de_odds_api_con_espn(self):
        teams = e.injuries.parse(self.payload(), datetime.now(timezone.utc))
        self.assertEqual(e.injuries.match_team("Los Angeles Clippers", teams), "LA Clippers")
        self.assertEqual(e.injuries.match_team("Montréal Canadiens", teams), "Montreal Canadiens")
        self.assertIsNone(e.injuries.match_team("Boston Bruins", teams))

    def test_for_games_y_ligas_sin_datos(self):
        inj = e.injuries
        teams = inj.parse(self.payload(), datetime.now(timezone.utc))
        games = [{"sport": "NBA", "home_team": "Los Angeles Clippers", "away_team": "Miami Heat"},
                 {"sport": "NCAAB", "home_team": "Duke", "away_team": "UNC"}]
        with mock.patch.object(inj, "INJURIES_ENABLED", True), mock.patch.object(inj, "_cache", {}), \
                mock.patch.object(inj, "_fetch", return_value=teams) as f:
            res = inj.for_games(games)
            inj.for_games(games)
        self.assertEqual(f.call_count, 1)  # caché: ESPN una sola vez
        self.assertEqual(res["coverage"], {"NBA": True, "NCAAB": False})
        self.assertEqual(res["teams"]["NBA"]["Los Angeles Clippers"]["total"], 2)
        self.assertNotIn("Miami Heat", res["teams"]["NBA"])

    def test_si_espn_falla_no_rompe(self):
        inj = e.injuries
        with mock.patch.object(inj, "INJURIES_ENABLED", True), mock.patch.object(inj, "_cache", {}), \
                mock.patch.object(inj, "_fetch", side_effect=requests.ConnectionError("x")):
            res = inj.for_games([{"sport": "NBA", "home_team": "A", "away_team": "B"}])
        self.assertEqual(res["coverage"], {"NBA": False})


class ClosingAndPerformance(unittest.TestCase):
    def test_cierre_gratis_y_clv(self):
        h = e.history
        path = os.path.join(_tmp, "clv.db")
        start = (datetime.now(timezone.utc) + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        sig = {"sport": "NHL", "event_id": "g9", "start_time": start, "short_market": "ML",
               "outcome": "A", "odds": 150, "decimal_odds": 2.5, "probability": 40.0, "color": "blue"}
        with mock.patch.object(h, "HISTORY_DB", path), mock.patch.object(h, "_schema_ready", False), \
                mock.patch.object(h, "_seen_flags", {}), mock.patch.object(h, "_seen_close", {}):
            h.record({"high_odds": [sig]}, True, {"NHL": "x"})
            # Más tarde el precio justo de ese lado sube a 44%: el pick (2.5) le ganó al cierre.
            self.assertEqual(h.update_closing([{**sig, "probability": 44.0, "odds": 125}], {"NHL": "x"}), 1)
            self.assertEqual(h.update_closing([{**sig, "probability": 44.0, "odds": 125}], {"NHL": "x"}), 0)
            r = h.query(limit=5)["rows"][0]
            self.assertEqual((r["closing_fair_prob"], r["clv"], r["closing_odds"]), (44.0, 10.0, 125))

    def test_veredictos(self):
        v = e.history.verdict
        self.assertEqual(v(0, None, None)["code"], "wait")
        self.assertEqual(v(45, -18.0, 25.0)["code"], "wait")
        self.assertIn("45 de 200", v(45, -18.0, 25.0)["title"])
        self.assertEqual(v(60, -30.0, 20.0)["code"], "bad")       # pierde aun con suerte
        self.assertEqual(v(250, 4.9, 5.7)["code"], "maybe")
        self.assertEqual(v(400, 6.0, 4.0)["code"], "good")
        self.assertEqual(v(400, -2.0, 4.0)["code"], "bad")
        self.assertIn("buena señal", v(400, 1, 1, clv=2.0, clv_ci=1.0, clv_n=50)["clv_text"])

    def test_performance_por_nivel(self):
        h = e.history
        path = os.path.join(_tmp, "perf.db")
        with mock.patch.object(h, "HISTORY_DB", path), mock.patch.object(h, "_schema_ready", False), \
                mock.patch.object(h, "_seen_flags", {}):
            sigs = [{"sport": "NHL", "event_id": f"p{i}", "start_time": "2020-01-01T00:00:00Z", "short_market": "ML",
                     "outcome": "A", "odds": -150, "decimal_odds": 1.6667, "probability": 60.0} for i in range(3)]
            h.record({"favorites": sigs}, True, {"NHL": "x"})
            with h._db() as db:
                db.exec("UPDATE picks SET status = 'won', profit = 0.6667 WHERE event_id IN ('p0', 'p1')")
                db.exec("UPDATE picks SET status = 'lost', profit = -1 WHERE event_id = 'p2'")
            t = h.performance()["tiers"][0]
        self.assertEqual((t["tier"], t["won"], t["lost"], t["expected_wins"], t["profit_per_10"]), ("fav", 2, 1, 1.8, 3.33))
        self.assertEqual(t["verdict"]["code"], "wait")


class SpreadAnchor(unittest.TestCase):
    def test_spread_usa_pinnacle(self):
        soft = [("A", -110, -3.5), ("B", -110, 3.5)]
        g = game("1", 2, "spreads", {"Pinnacle": [("A", -130, -3.5), ("B", 110, 3.5)],
                                      "FanDuel": soft, "BetMGM": soft, "DraftKings": soft})
        sigs = {s["outcome"]: s for s in e.spread_signals(g, "NFL")}
        pa, pb = 130 / 230, 100 / 210
        self.assertEqual(sigs["A"]["fair_source"], "sharp:Pinnacle")
        self.assertEqual(sigs["B"]["fair_source"], "sharp:Pinnacle")
        self.assertAlmostEqual(sigs["A"]["probability"], round(pa / (pa + pb) * 100, 1))
        self.assertAlmostEqual(sigs["B"]["probability"], round(pb / (pa + pb) * 100, 1))

    def test_no_mezcla_lineas_espejo(self):
        rows = [{"bookmaker": "Pinnacle", "market": "spreads", "name": n, "price": p, "point": pt}
                for n, p, pt in (("A", -110, -3.5), ("B", -110, 3.5), ("A", -400, 3.5), ("B", 300, -3.5))]
        fair, _, _ = e.sharp_or_consensus_fair(rows)
        self.assertAlmostEqual(fair[("A", -3.5)], 0.5)
        self.assertAlmostEqual(fair[("A", 3.5)], 0.8 / 1.05)

    def test_total_y_moneyline_siguen_anclados(self):
        for market, outs in (("totals", [("Over", -110, 44.5), ("Under", -110, 44.5)]),
                             ("h2h", [("A", -110, None), ("B", -110, None)])):
            rows = e.get_market_outcomes(game("1", 2, market, {"Pinnacle": outs}), market)
            _, _, source = e.sharp_or_consensus_fair(rows)
            self.assertEqual(set(source.values()), {"sharp:Pinnacle"})


class Doubleheader(unittest.TestCase):
    def dash(self, games):
        e._cache.clear()
        with mock.patch.object(e, "fetch_active_sport_keys", return_value=None), \
                mock.patch.object(e, "fetch_upcoming_events", return_value=None), \
                mock.patch.object(e, "fetch_odds", return_value=(games, False, 1, False)):
            return e.get_dashboard(["MLB"])

    def ml(self, gid, hours, a, b):
        return game(gid, hours, "h2h", {t: [("A", a, None), ("B", b, None)] for _, t in BOOKS})

    def test_los_dos_partidos_se_conservan(self):
        d = self.dash([self.ml("1", 1, -150, 130), self.ml("2", 5, 120, -140)])
        picks = d["efficiency_green"] + d["efficiency_blue"] + d["avoid"]
        self.assertEqual({p["event_id"] for p in picks}, {"1", "2"})
        self.assertEqual(sum(d["edge_source_stats"].values()), 4)
        self.assertEqual(len({g["game"] for g in d["all_games"]}), 2)

    def test_partido_unico_conserva_su_nombre(self):
        d = self.dash([self.ml("1", 1, -150, 130)])
        self.assertEqual(d["all_games"][0]["game"], "B vs A")


if __name__ == "__main__":
    unittest.main()
