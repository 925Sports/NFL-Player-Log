#!/usr/bin/env python3
"""Write data/current_injuries.csv.

Primary source: ESPN's public NFL injuries JSON (browser UA + retries).
Backup source: nflverse injuries_<season>.csv (latest week with designations),
used only when ESPN fails or returns fewer than MIN_ROWS rows.

Rules:
- Active / Probable are dropped so the builder only sees real designations.
- Statuses are normalized (Out, Doubtful, Questionable, Injured Reserve, PUP,
  Suspended, NFI).
- gsis_id is added when the ESPN id (or name + team) maps to data/players.csv.
- The file is only rewritten when the new pull is good. If both sources fail,
  or fewer than MIN_ROWS rows survive, the old file is kept and the script
  exits non-zero so the workflow run shows red.
"""
from __future__ import annotations

import csv
import io
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

OUT = Path("data/current_injuries.csv")
PLAYERS = Path("data/players.csv")
ESPN_URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/injuries"
NFLVERSE_URL = "https://github.com/nflverse/nflverse-data/releases/download/injuries/injuries_{year}.csv"
MIN_ROWS = int(os.environ.get("INJURY_MIN_ROWS", "50"))
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
FIELDS = ["player", "team", "team_abbr", "position", "status", "comment", "date",
          "gsis_id", "espn_id", "source", "updated_at"]

TEAM_ABBR = {
    "Arizona Cardinals": "ARI", "Atlanta Falcons": "ATL", "Baltimore Ravens": "BAL",
    "Buffalo Bills": "BUF", "Carolina Panthers": "CAR", "Chicago Bears": "CHI",
    "Cincinnati Bengals": "CIN", "Cleveland Browns": "CLE", "Dallas Cowboys": "DAL",
    "Denver Broncos": "DEN", "Detroit Lions": "DET", "Green Bay Packers": "GB",
    "Houston Texans": "HOU", "Indianapolis Colts": "IND", "Jacksonville Jaguars": "JAX",
    "Kansas City Chiefs": "KC", "Las Vegas Raiders": "LV", "Los Angeles Chargers": "LAC",
    "Los Angeles Rams": "LAR", "Miami Dolphins": "MIA", "Minnesota Vikings": "MIN",
    "New England Patriots": "NE", "New Orleans Saints": "NO", "New York Giants": "NYG",
    "New York Jets": "NYJ", "Philadelphia Eagles": "PHI", "Pittsburgh Steelers": "PIT",
    "San Francisco 49ers": "SF", "Seattle Seahawks": "SEA", "Tampa Bay Buccaneers": "TB",
    "Tennessee Titans": "TEN", "Washington Commanders": "WAS",
}
ABBR_TEAM = {v: k for k, v in TEAM_ABBR.items()}
ABBR_FIX = {"LA": "LAR", "JAC": "JAX", "WSH": "WAS", "OAK": "LV", "SD": "LAC", "STL": "LAR"}


def norm_name(name: str) -> str:
    n = re.sub(r"\s+(jr\.?|sr\.?|ii|iii|iv|v)\s*$", "", (name or "").strip(), flags=re.I)
    n = re.sub(r"[.'\u2019]", "", n)
    return re.sub(r"\s+", " ", n).strip().lower()


def norm_status(raw: str) -> str:
    s = (raw or "").strip().lower()
    if not s:
        return ""
    if s in {"active", "probable", "full", "healthy"}:
        return ""
    if "injured reserve" in s or s in {"ir", "ir-r", "ir-dfr"} or s.startswith("ir "):
        return "Injured Reserve"
    if "physically unable" in s or "pup" in s:
        return "PUP"
    if "non-football" in s or "nfi" in s:
        return "NFI"
    if "suspen" in s:
        return "Suspended"
    if s.startswith("out"):
        return "Out"
    if s.startswith("doubt"):
        return "Doubtful"
    if s.startswith("quest") or "day-to-day" in s or s == "gtd":
        return "Questionable"
    return raw.strip().title()


def http_get(url: str, retries: int = 4, timeout: int = 30, accept: str = "application/json"):
    last = None
    for i in range(retries):
        try:
            r = requests.get(url, headers={"User-Agent": UA, "Accept": accept}, timeout=timeout)
            if r.status_code == 200:
                return r
            last = f"HTTP {r.status_code}"
        except Exception as e:  # noqa: BLE001
            last = str(e)
        time.sleep(2 * (i + 1))
    print(f"FAIL {url}: {last}")
    return None


def load_player_ids():
    by_espn, by_name_team, by_name = {}, {}, {}
    if not PLAYERS.exists():
        return by_espn, by_name_team, by_name
    with PLAYERS.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            gsis = (row.get("gsis_id") or "").strip()
            if not gsis:
                continue
            pos = (row.get("position") or "").strip()
            if row.get("espn_id"):
                by_espn[str(row["espn_id"]).split(".")[0]] = (gsis, pos)
            key = norm_name(row.get("full_name", ""))
            tm = ABBR_FIX.get(row.get("team_abbr", ""), row.get("team_abbr", ""))
            by_name_team[(key, tm)] = (gsis, pos)
            by_name.setdefault(key, []).append((gsis, pos))
    return by_espn, by_name_team, by_name


def fetch_espn(now_iso: str):
    r = http_get(ESPN_URL)
    if r is None:
        return None
    try:
        data = r.json()
    except ValueError:
        print("ESPN returned non-JSON")
        return None
    rows = []
    for team in data.get("injuries") or []:
        team_name = team.get("displayName") or ""
        for item in team.get("injuries") or []:
            ath = item.get("athlete") or {}
            name = (ath.get("displayName") or "").strip()
            raw = str(item.get("status") or (item.get("type") or {}).get("description") or "")
            status = norm_status(raw)
            if not name or not status:
                continue
            espn_id = ""
            for link in ath.get("links") or []:
                m = re.search(r"/id/(\d+)", link.get("href") or "")
                if m:
                    espn_id = m.group(1)
                    break
            pos = ((ath.get("position") or {}).get("abbreviation") or "") if isinstance(ath.get("position"), dict) else ""
            rows.append({
                "player": name,
                "team": team_name,
                "team_abbr": TEAM_ABBR.get(team_name, ""),
                "position": pos,
                "status": status,
                "comment": (item.get("shortComment") or item.get("longComment") or "").replace("\n", " ").strip(),
                "date": item.get("date") or "",
                "gsis_id": "",
                "espn_id": espn_id,
                "source": "espn",
                "updated_at": now_iso,
            })
    print(f"ESPN: {len(rows)} non-active rows")
    return rows


def fetch_nflverse(now_iso: str):
    now = datetime.now(timezone.utc)
    season = now.year if now.month >= 3 else now.year - 1
    r = http_get(NFLVERSE_URL.format(year=season), accept="text/csv")
    if r is None or len(r.content) < 100:
        return []
    reader = csv.DictReader(io.StringIO(r.content.decode("utf-8", "replace")))
    allrows = [row for row in reader]
    if not allrows:
        return []
    # Latest (game_type order, week) in the file = current report week.
    order = {"REG": 0, "WC": 1, "DIV": 2, "CON": 3, "SB": 4}
    def wk(row):
        try:
            return (order.get(row.get("game_type", "REG"), 0), int(row.get("week") or 0))
        except ValueError:
            return (0, 0)
    # Latest week that actually has game designations (a new week starts with
    # practice-only rows and blank report_status).
    flagged = [r_ for r_ in allrows if norm_status(r_.get("report_status") or "")]
    if not flagged:
        return []
    latest = max(wk(r_) for r_ in flagged)
    rows = []
    for row in allrows:
        if wk(row) != latest:
            continue
        status = norm_status(row.get("report_status") or "")
        if not status:
            continue
        tm = ABBR_FIX.get(row.get("team", ""), row.get("team", ""))
        detail = ", ".join(x for x in [row.get("report_primary_injury"), row.get("report_secondary_injury")] if x)
        rows.append({
            "player": row.get("full_name") or "",
            "team": ABBR_TEAM.get(tm, tm),
            "team_abbr": tm,
            "position": row.get("position") or "",
            "status": status,
            "comment": f"{status} ({detail})" if detail else status,
            "date": row.get("date_modified") or "",
            "gsis_id": row.get("gsis_id") or "",
            "espn_id": "",
            "source": f"nflverse_wk{latest[1]}",
            "updated_at": now_iso,
        })
    print(f"nflverse {season} week {latest[1]}: {len(rows)} non-active rows")
    return rows


def main() -> int:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    espn = fetch_espn(now_iso)
    # nflverse is a weekly report: once a week's games are played it goes stale,
    # so only use it when ESPN fails or comes back thin.
    nfl = fetch_nflverse(now_iso) if (espn is None or len(espn) < MIN_ROWS) else []
    if espn is None and not nfl:
        print("Both ESPN and nflverse failed; keeping the old file.")
        return 1

    by_espn, by_name_team, by_name = load_player_ids()
    out, seen = [], set()
    for row in (espn or []):
        key = (norm_name(row["player"]), row["team_abbr"])
        hit = by_espn.get(row["espn_id"]) or by_name_team.get(key)
        if not hit:
            cands = by_name.get(key[0]) or []
            hit = cands[0] if len(cands) == 1 else None
        if hit:
            row["gsis_id"], pos = hit
            row["position"] = row["position"] or pos
        out.append(row)
        seen.add(key[0])
    added = 0
    for row in nfl:
        k = norm_name(row["player"])
        if k in seen:
            continue
        out.append(row)
        seen.add(k)
        added += 1
    print(f"nflverse backup added {added} players ESPN did not list")

    if len(out) < MIN_ROWS:
        print(f"Only {len(out)} rows (< {MIN_ROWS}); keeping the old file.")
        return 1

    out.sort(key=lambda r_: (r_["team_abbr"], r_["status"], r_["player"]))
    # Only rewrite when content (ignoring updated_at) changed, so we don't commit every run.
    def body(rows):
        return [{k: v for k, v in r_.items() if k != "updated_at"} for r_ in rows]
    if OUT.exists():
        with OUT.open(newline="", encoding="utf-8") as f:
            old = list(csv.DictReader(f))
        if old and set(FIELDS) <= set(old[0].keys()) and body(old) == body(out):
            print(f"No injury changes ({len(out)} rows); file left as is.")
            return 0
    tmp = OUT.with_suffix(".csv.tmp")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(out)
    tmp.replace(OUT)
    counts = {}
    for r_ in out:
        counts[r_["status"]] = counts.get(r_["status"], 0) + 1
    print(f"Wrote {len(out)} rows to {OUT}: {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
