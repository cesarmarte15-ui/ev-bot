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
os.environ.update(ODDS_API_KEY=KEY, HISTORY_ENABLED="0", ONLY_TODAY="0", DATABASE_URL="",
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


class ReliablePicks(unittest.TestCase):
    OK = dict(prob=62, val=70, ev=2.0, edge=1.2, odds=-150, books=6)

    def color(self, **kw):
        return e.classify_efficiency(**{**self.OK, **kw})[0]

    def test_probable_llega_a_menos_2_y_solido_nunca_es_negativo(self):
        self.assertEqual(self.color(pick_id="p"), "green")
        self.assertEqual(self.color(ev=-0.1, edge=-0.1, pick_id="p"), "blue")
        for prob, val, odds in ((62, 70, -150), (51, 53, -108)):
            self.assertEqual(self.color(prob=prob, val=val, odds=odds, ev=-2.0, edge=-1.2), "blue")
            self.assertEqual(self.color(prob=prob, val=val, odds=odds, ev=-2.1, edge=-1.2), "red")

    def test_cuota_alta_sigue_exigiendo_ev_positivo(self):
        self.assertEqual(self.color(prob=30, val=35, odds=230, ev=-0.5, edge=-0.2), "red")

    def test_exige_pinnacle(self):
        self.assertEqual(self.color(anchored=False), "red")
        self.assertEqual(self.color(prob=30, val=35, odds=260, anchored=False), "red")

    def test_cuota_pareja_es_probable_y_la_alta_no(self):
        self.assertEqual(self.color(prob=51, val=53, odds=100), "blue")
        self.assertEqual(self.color(prob=30, val=35, odds=260), "gold")

    def test_devig_conservador(self):
        q = [100 / 500, 500 / 600]
        fair = e.conservative_devig(q)
        self.assertLess(fair[0], q[0] / sum(q))
        self.assertAlmostEqual(fair[1], q[1] / sum(q))
        for a, b in zip(e.conservative_devig([0.52, 0.52]), (0.5, 0.5)):
            self.assertAlmostEqual(a, b)

    def test_cuota_minima_deja_ev_no_negativo(self):
        self.assertEqual(e.min_playable_odds(50), 100)
        self.assertEqual(e.min_playable_odds(60), -150)
        for p in (12.3, 38.9, 49.9, 55.1, 63.7, 84.9):
            self.assertGreaterEqual(e.calculate_ev(p / 100, e.american_to_decimal(e.min_playable_odds(p))), -1e-9)

    def test_sin_valor_no_se_rellena(self):
        red = {"color": "red", "odds": -110, "edge": -1, "book_count": 5}
        blue = {**red, "color": "blue", "edge": 1}
        self.assertEqual([p["color"] for p in e.top_plays([red, blue])], ["blue"])


class SpreadAnchor(unittest.TestCase):
    def test_spread_usa_pinnacle(self):
        soft = [("A", -110, -3.5), ("B", -110, 3.5)]
        g = game("1", 2, "spreads", {"Pinnacle": [("A", -130, -3.5), ("B", 110, 3.5)],
                                      "FanDuel": soft, "BetMGM": soft, "DraftKings": soft})
        sigs = {s["outcome"]: s for s in e.spread_signals(g, "NFL")}
        pa, pb = 130 / 230, 100 / 210
        self.assertEqual(sigs["A"]["fair_source"], "sharp:Pinnacle")
        self.assertEqual(sigs["B"]["fair_source"], "sharp:Pinnacle")
        want = e.conservative_devig([pa, pb])
        self.assertAlmostEqual(sigs["A"]["probability"], round(want[0] * 100, 1))
        self.assertAlmostEqual(sigs["B"]["probability"], round(want[1] * 100, 1))

    def test_no_mezcla_lineas_espejo(self):
        rows = [{"bookmaker": "Pinnacle", "market": "spreads", "name": n, "price": p, "point": pt}
                for n, p, pt in (("A", -110, -3.5), ("B", -110, 3.5), ("A", -400, 3.5), ("B", 300, -3.5))]
        fair, _, _ = e.sharp_or_consensus_fair(rows)
        self.assertAlmostEqual(fair[("A", -3.5)], 0.5)
        self.assertAlmostEqual(fair[("A", 3.5)], e.conservative_devig([0.8, 0.25])[0])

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
