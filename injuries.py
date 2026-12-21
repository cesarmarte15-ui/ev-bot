"""
injuries.py — Lesiones y bajas de ESPN (gratis, sin clave, 0 créditos).

Fuente: site.api.espn.com/apis/site/v2/sports/<deporte>/<liga>/injuries.
No es una API oficial: si ESPN la cambia o la corta, el bot sigue
funcionando igual y las tarjetas dicen "Sin datos de lesiones".

ESPN publica lesiones de NBA, NHL, NFL y MLB. NCAAB y la Premier League no
tienen datos en esta fuente.
"""

import logging
import os
import re
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone

import requests

logger = logging.getLogger("injuries")

INJURIES_ENABLED: bool = os.getenv("INJURIES_ENABLED", "1") == "1"
INJURIES_TTL_S: int = int(os.getenv("INJURIES_TTL_MIN", "60")) * 60
# Tras un error no se reintenta esa liga durante este tiempo.
RETRY_S: int = 15 * 60
# Una baja con noticia de hace menos de esto se marca como reciente: es la que
# el mercado puede haber descontado ya y el bot todavía no. ESPN fecha la
# última noticia, no el día de la lesión. Los de larga duración (IR) no
# cuentan: ese precio ya está ajustado hace tiempo.
RECENT_H: int = int(os.getenv("INJURIES_RECENT_H", "48"))
MAX_PER_TEAM: int = 6

ESPN_PATHS = {
    "NBA": "basketball/nba",
    "NHL": "hockey/nhl",
    "NFL": "football/nfl",
    "MLB": "baseball/mlb",
}
URL = "https://site.api.espn.com/apis/site/v2/sports/{}/injuries"

STATUS_ES = {
    "out": "Fuera",
    "injured reserve": "Lesionado (IR)",
    "doubtful": "Dudoso",
    "questionable": "En duda",
    "day-to-day": "Día a día",
    "suspension": "Suspendido",
}
# Orden de gravedad para mostrar primero lo que más pesa.
_SEVERITY = {"out": 0, "suspension": 0, "doubtful": 1, "injured reserve": 2, "questionable": 3, "day-to-day": 3}

_cache: dict = {}          # liga -> {"at": t, "teams": {...}} o {"retry_at": t}
_lock = threading.Lock()


def _norm(name: str) -> str:
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9 ]", "", s.lower()).strip()


def _parse_date(s):
    try:
        return datetime.fromisoformat((s or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def parse(payload: dict, now: datetime) -> dict:
    """{nombre del equipo en ESPN: [bajas ordenadas]} sin los 'Active'."""
    teams = {}
    for t in payload.get("injuries") or []:
        out = []
        for i in t.get("injuries") or []:
            st = (i.get("status") or "").strip()
            key = st.lower()
            if key not in STATUS_ES:
                continue
            ath = i.get("athlete") or {}
            when = _parse_date(i.get("date"))
            out.append({
                "player": ath.get("shortName") or ath.get("displayName") or "?",
                "status": STATUS_ES[key],
                "severity": _SEVERITY.get(key, 3),
                "recent": bool(key != "injured reserve" and when and now - when <= timedelta(hours=RECENT_H)),
                "date": i.get("date"),
                "note": (i.get("shortComment") or "")[:220],
            })
        out.sort(key=lambda x: (not x["recent"], x["severity"], x["player"]))
        if out:
            teams[t.get("displayName") or ""] = out
    return teams


def _fetch(league: str) -> dict:
    r = requests.get(URL.format(ESPN_PATHS[league]), timeout=8)
    r.raise_for_status()
    return parse(r.json(), datetime.now(timezone.utc))


def league_injuries(league: str):
    """Bajas de la liga (caché INJURIES_TTL). None si no hay datos."""
    if not INJURIES_ENABLED or league not in ESPN_PATHS:
        return None
    now = time.time()
    with _lock:
        c = _cache.get(league) or {}
        if c.get("at") and now - c["at"] < INJURIES_TTL_S:
            return c["teams"]
        if c.get("retry_at") and now < c["retry_at"]:
            return c.get("teams")
    try:
        teams = _fetch(league)
        with _lock:
            _cache[league] = {"at": now, "teams": teams}
        return teams
    except Exception as e:  # noqa: BLE001 — nunca debe romper el dashboard
        logger.warning("Lesiones %s no disponibles: %s", league, type(e).__name__)
        with _lock:
            prev = (_cache.get(league) or {}).get("teams")
            _cache[league] = {"retry_at": now + RETRY_S, "teams": prev}
        return prev


def match_team(team: str, teams: dict):
    """Busca el equipo de The Odds API entre los nombres de ESPN: nombre
    completo y, si no, el apodo (última palabra) cuando es único en la liga.
    'Los Angeles Clippers' ~ 'LA Clippers', 'Montréal' ~ 'Montreal'."""
    if not team:
        return None
    by_full = {_norm(k): k for k in teams}
    n = _norm(team)
    if n in by_full:
        return by_full[n]
    last = n.split(" ")[-1] if n else ""
    hits = [k for k in teams if _norm(k).split(" ")[-1] == last]
    return hits[0] if len(hits) == 1 else None


def for_games(games: list) -> dict:
    """Para el dashboard: {"coverage": {liga: bool}, "teams": {liga: {equipo
    de The Odds API: [bajas]}}}, solo con los equipos que juegan hoy."""
    res = {"coverage": {}, "teams": {}, "recent_h": RECENT_H}
    leagues = {g.get("sport") for g in games if g.get("sport")}
    for lg in sorted(leagues):
        data = league_injuries(lg)
        res["coverage"][lg] = data is not None
        if data is None:
            continue
        out = res["teams"].setdefault(lg, {})
        for g in games:
            if g.get("sport") != lg:
                continue
            for team in (g.get("home_team"), g.get("away_team")):
                hit = match_team(team, data)
                if team and hit:
                    out[team] = {"total": len(data[hit]), "list": data[hit][:MAX_PER_TEAM]}
    return res
