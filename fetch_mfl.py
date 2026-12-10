#!/usr/bin/env python3
"""Download league data from MyFantasyLeague and write data.json for the trade analyzer.

Settings come from environment variables:
  MFL_URL     your league home page, e.g. https://www47.myfantasyleague.com/2026/home/12345
  MFL_APIKEY  only needed for private leagues
Only the fields the analyzer uses are saved (no owner names or email addresses).
"""
import json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import date, datetime, timezone

POSITIONS = {"QB", "RB", "WR", "TE", "PK", "PN", "Def", "DT", "DE", "LB", "CB", "S"}


class MFLError(Exception):
    pass


class MFLRefused(MFLError):
    """MFL answered, but with an error message instead of data."""


def parse_url(url):
    host = re.search(r"(?:https?://)?([\w-]+\.myfantasyleague\.com)/(\d{4})/", url or "", re.I)
    league = re.search(r"/(?:home|options)/(\d+)|[?&]L=(\d+)", url or "", re.I)
    if not host or not league:
        raise MFLError("MFL_URL is missing or not a league home page address.")
    return host.group(1).lower(), int(host.group(2)), league.group(1) or league.group(2)


def export(host, year, league_id, apikey, **params):
    query = {**params, "L": league_id, "JSON": 1}
    if apikey:
        query["APIKEY"] = apikey
    url = f"https://{host}/{year}/export?{urllib.parse.urlencode(query)}"
    label = f"{year} {params['TYPE']} {params.get('W', '')}".strip()  # never print the URL: it can hold the key
    request = urllib.request.Request(url, headers={"User-Agent": "KeeperTradeAnalyzer/1.0"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                body = json.loads(response.read().decode("utf-8", "replace"))
            break
        except urllib.error.HTTPError as err:
            if err.code != 429 and err.code < 500:
                raise MFLError(f"{label}: MFL answered with HTTP {err.code}") from None
            problem = f"HTTP {err.code}"
        except (urllib.error.URLError, TimeoutError, ValueError) as err:
            problem = type(err).__name__
        if attempt == 3:
            raise MFLError(f"{label}: failed after 4 tries ({problem})")
        time.sleep(30 * (attempt + 1))
    time.sleep(2)  # be gentle with MFL
    if "error" in body:
        detail = body["error"].get("$t") if isinstance(body["error"], dict) else body["error"]
        raise MFLRefused(f"{label}: {detail}")
    return body


def many(value):
    return [] if value is None else value if isinstance(value, list) else [value]


def clean(value):
    return re.sub(r"<[^>]*>", "", str(value or "")).strip()


def scores(body):
    out = {}
    for row in many((body.get("playerScores") or {}).get("playerScore")):
        try:
            out[row["id"]] = float(row["score"])
        except (KeyError, ValueError):
            pass
    return out


def standings(body):
    """Wins, losses, ties and points for each franchise."""
    out = {}
    for f in many((body.get("leagueStandings") or {}).get("franchise")):
        if "h2hw" in f and "h2hl" in f:
            out[f["id"]] = [float(f.get(k) or 0) for k in ("h2hw", "h2hl", "h2ht", "pf")]
    if not out:
        raise MFLError("no win-loss records found")
    return out


def previous_season(league, year):
    """Where last season's league lives, if MFL's league history says. Leagues can change server or ID."""
    for entry in many((league.get("history") or {}).get("league")):
        if str(entry.get("year")) == str(year - 1):
            try:
                host, _, league_id = parse_url(entry.get("url"))
                return host, league_id
            except MFLError:
                break
    return None


def future_picks(body):
    """Who owns each future draft pick right now: {year: {owner: [[round, original owner], ...]}}."""
    owned = {}
    for franchise in many((body.get("futureDraftPicks") or {}).get("franchise")):
        for pick in many(franchise.get("futureDraftPick")):
            try:
                pick_year, pick_round = str(int(pick["year"])), int(pick["round"])
            except (KeyError, TypeError, ValueError):
                continue
            original = str(pick.get("originalPickFor") or franchise["id"])
            owned.setdefault(pick_year, {}).setdefault(franchise["id"], []).append([pick_round, original])
    return owned


def pending_trades(body):
    """Open trade offers: [{id, from, to, give, get, expires}] with MFL asset codes.
    give = what the offering team gives up, get = what it receives. Comments are not saved."""
    out = []
    for t in many((body.get("pendingTrades") or {}).get("pendingTrade")):
        def assets(value):
            return [x for x in str(value or "").split(",") if x.strip()]
        out.append({"id": str(t.get("trade_id") or ""), "from": str(t.get("offeringteam") or ""),
                    "to": str(t.get("offeredto") or t.get("offeredTo") or ""),
                    "give": assets(t.get("will_give_up")), "get": assets(t.get("will_receive")),
                    "expires": str(t.get("expires") or ""), "time": str(t.get("timestamp") or "")})
    return [t for t in out if t["from"] and t["to"]]


def build(get, year, today=None):
    today = today or datetime.now(timezone.utc).date()
    league = get(year, TYPE="league")["league"]
    starters = league.get("starters") or {}
    positions = []
    for p in many(starters.get("position")):
        limits = [int(n) for n in str(p["limit"]).split("-")]
        positions.append({"names": re.split(r"[+|]", p["name"]), "min": limits[0], "max": limits[-1]})
    data = {"league": {
        "name": clean(league.get("name")),
        "teams": [{"id": f["id"], "name": clean(f.get("name")) or f["id"]}
                  for f in many(league["franchises"]["franchise"])],
        "count": int(starters.get("count") or 9),
        "lastWeek": int(league.get("lastRegularSeasonWeek") or 0),
        "pos": positions}}
    data["rosters"] = {f["id"]: [p["id"] for p in many(f.get("player"))]
                       for f in many(get(year, TYPE="rosters")["rosters"].get("franchise"))}
    where = previous_season(league, year)
    try:
        current = scores(get(year, TYPE="playerScores", W="AVG"))
    except MFLRefused:
        if today >= date(year, 9, 15):  # in season, an error is a real problem
            raise
        current = {}
    if any(score > 0 for score in current.values()):
        data["avg"] = current
        data["ytd"] = scores(get(year, TYPE="playerScores", W="YTD"))
        try:
            data["prior"] = scores(get(year - 1, where=where, TYPE="playerScores", W="AVG"))
        except (MFLError, KeyError) as err:
            print(f"Warning: last season's scores skipped ({err})")
    elif today < date(year, 9, 15):
        # no games yet: last season stands in for this one (not also as "prior", which would count it twice)
        print(f"No {year} scores yet, so using {year - 1} scores until Week 1.")
        data["avg"] = scores(get(year - 1, where=where, TYPE="playerScores", W="AVG"))
        data["ytd"] = scores(get(year - 1, where=where, TYPE="playerScores", W="YTD"))
        data["scoresFrom"] = year - 1
    else:
        raise MFLError(f"MFL returned no {year} scores after the season should have started.")
    if not data.get("scoresFrom"):  # no standings to show before the season starts
        try:
            data["standings"] = standings(get(year, TYPE="leagueStandings"))
        except (MFLError, KeyError, ValueError) as err:
            print(f"Warning: standings skipped ({err})")
    try:  # optional: who owns each future draft pick
        data["picks"] = future_picks(get(year, TYPE="futureDraftPicks"))
        print(f"Saved future draft picks for {', '.join(sorted(data['picks'])) or 'no years'}.")
    except (MFLError, KeyError, ValueError, AttributeError) as err:
        print(f"Warning: future draft picks skipped ({err})")
    try:  # optional: open trade offers (MFL only returns them with a valid API key)
        data["trades"] = pending_trades(get(year, TYPE="pendingTrades"))
        print(f"Saved {len(data['trades'])} open trade offers.")
    except (MFLError, KeyError, ValueError, AttributeError) as err:
        print(f"Warning: open trade offers skipped ({err})")
    wanted = {i for ids in data["rosters"].values() for i in ids} | set(data["avg"]) | set(data.get("prior", {}))
    players = {}
    for p in many(get(year, TYPE="players", DETAILS=1)["players"].get("player")):
        if p["id"] in wanted and p.get("position") in POSITIONS:
            name = " ".join(reversed(clean(p.get("name")).split(", ", 1)))
            players[p["id"]] = [name, p["position"], p.get("team") or "FA", int(p.get("birthdate") or 0)]
    data["players"] = players
    # refuse to publish an obviously broken update; the previous site then stays online
    if len(data["league"]["teams"]) < 2 or not any(data["rosters"].values()) or not data["avg"] or not players:
        raise MFLError("MFL returned incomplete data (teams, rosters, scores or players are empty).")
    return data


KALSHI = "https://api.elections.kalshi.com/trade-api/v2/markets"
KALSHI_ALIAS = {"JAC": "JAX", "LA": "LAR", "WSH": "WAS"}


def kalshi_price(market):
    """Percent chance for one market: midpoint of the best bid and ask, else the last trade."""
    def num(*names):
        for name in names:
            try:
                value = float(market.get(name))
            except (TypeError, ValueError):
                continue
            # dollar fields are 0-1, older cent fields are 0-100
            return value * 100 if name.endswith("_dollars") else value
        return None
    bid = num("yes_bid_dollars", "yes_bid")
    ask = num("yes_ask_dollars", "yes_ask")
    if bid and ask and ask >= bid:
        return (bid + ask) / 2
    return num("last_price_dollars", "last_price")


def kalshi_series(series, fetch=None):
    """Percent chance per team for one Kalshi series (public market data, no key needed)."""
    def default_fetch(params):
        url = KALSHI + "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "thundercon-trade-analyzer"})
        with urllib.request.urlopen(request, timeout=30) as reply:
            return json.load(reply)
    fetch = fetch or default_fetch
    odds, cursor = {}, ""
    for _ in range(10):
        params = {"series_ticker": series, "status": "open", "limit": 200}
        if cursor:
            params["cursor"] = cursor
        body = fetch(params)
        for market in body.get("markets", []):
            team = str(market.get("ticker", "")).rsplit("-", 1)[-1].upper()
            team = KALSHI_ALIAS.get(team, team)
            price = kalshi_price(market)
            if price is not None and 0 <= price <= 100:
                odds[team] = round(price, 1)
        cursor = body.get("cursor") or ""
        if not cursor:
            break
    return odds


def kalshi_odds(fetch=None):
    """Chance each team makes the playoffs."""
    odds = kalshi_series("KXNFLPLAYOFF", fetch)
    if len(odds) < 28:
        raise MFLError(f"Kalshi returned {len(odds)} playoff teams, expected 32.")
    return odds


def kalshi_superbowl(fetch=None):
    """Chance each team wins its conference (so reaches the Super Bowl): AFC and NFC markets combined."""
    odds = {}
    for series in ("KXNFLAFCCHAMP", "KXNFLNFCCHAMP"):
        part = kalshi_series(series, fetch)
        if len(part) < 12:
            raise MFLError(f"Kalshi returned {len(part)} teams for {series}, expected 16.")
        odds.update(part)
    return odds

FANTCALC = "https://api.fantasycalc.com/values/current?isDynasty=true&numQbs=1&numTeams=12&ppr=0.5"


def fantcalc_values(fetch=None):
    """Dynasty trade values from FantasyCalc (public, no key): {"ids": {mfl id: value}, "names": {lowercase name: value}}."""
    if fetch is None:
        def fetch(url):
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 thundercon-trade-analyzer"})
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
    rows = fetch(FANTCALC)
    ids, names = {}, {}
    for row in rows if isinstance(rows, list) else []:
        player, value = row.get("player") or {}, row.get("value")
        if not isinstance(value, (int, float)):
            continue
        if player.get("mflId"):
            ids[str(player["mflId"])] = round(value)
        if player.get("name"):
            names.setdefault(player["name"].lower(), round(value))
    if len(ids) < 100:
        raise MFLError("FantasyCalc returned too few players.")
    return {"ids": ids, "names": names}


def main(output):
    host, year, league_id = parse_url(os.environ.get("MFL_URL"))
    apikey = os.environ.get("MFL_APIKEY", "").strip()
    def get(season, where=None, **params):
        server, number = where or (host, league_id)
        return export(server, season, number, apikey, **params)

    data = build(get, year)
    # rebuilt from its parts, so nothing else pasted into the secret (such as a key) is published
    data["url"] = f"https://{host}/{year}/home/{league_id}"
    saved = {"updated": datetime.now(timezone.utc).isoformat(), "data": data}
    try:  # optional: if Kalshi is down the rest of the update still goes out
        saved["kalshi"] = {"updated": saved["updated"], "odds": kalshi_odds()}
        print(f"Saved Kalshi playoff odds for {len(saved['kalshi']['odds'])} teams.")
    except Exception as error:
        print(f"Kalshi odds skipped: {error}")
    try:
        saved.setdefault("kalshi", {"updated": saved["updated"]})["sb"] = kalshi_superbowl()
        print(f"Saved Kalshi conference odds for {len(saved['kalshi']['sb'])} teams.")
    except Exception as error:
        print(f"Kalshi Super Bowl odds skipped: {error}")
    try:  # optional: if FantasyCalc is down the rest of the update still goes out
        saved["fantcalc"] = {"updated": saved["updated"], **fantcalc_values()}
        print(f"Saved FantasyCalc values for {len(saved['fantcalc']['ids'])} players.")
    except Exception as error:
        print(f"FantasyCalc values skipped: {error}")
    with open(output, "w", encoding="utf-8") as handle:
        json.dump(saved, handle, separators=(",", ":"))
    print(f"Saved {len(data['rosters'])} rosters and {len(data['players'])} players.")


def trades_main(output):
    """Light update: only the open trade offers, written to a small file that the site refreshes often."""
    host, year, league_id = parse_url(os.environ.get("MFL_URL"))
    apikey = os.environ.get("MFL_APIKEY", "").strip()
    trades = pending_trades(export(host, year, league_id, apikey, TYPE="pendingTrades"))
    with open(output, "w", encoding="utf-8") as handle:
        json.dump({"updated": datetime.now(timezone.utc).isoformat(), "trades": trades}, handle, separators=(",", ":"))
    print(f"Saved {len(trades)} open trade offers.")


if __name__ == "__main__":
    try:
        if len(sys.argv) > 2 and sys.argv[1] == "--trades":
            trades_main(sys.argv[2])
        else:
            main(sys.argv[1] if len(sys.argv) > 1 else "data.json")
    except (MFLError, KeyError) as error:
        sys.exit(f"Update failed: {error}")
