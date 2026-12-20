"""Next Down standings bot.

Reads the result reports the launcher posts in #results-log and keeps two messages
up to date in #standings: the league table (from league.json) and the ranked ladder.
Standard library only. Settings come from GitHub secrets (see the workflow file).
"""
import json, os, re, sys, time, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone

API = "https://discord.com/api/v10"
TOKEN = os.environ.get("BOT_TOKEN", "")
RESULTS = os.environ.get("RESULTS_CHANNEL", "")
STANDINGS = os.environ.get("STANDINGS_CHANNEL", "")
SAME_GAME = timedelta(minutes=45)      # reports this close together with the same teams and score are one game
ELO_START, ELO_K = 1000, 32
COLOR = 15895594


def api(method, path, body=None):
    for _ in range(5):
        req = urllib.request.Request(API + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": "Bot " + TOKEN, "Content-Type": "application/json",
                                              "User-Agent": "DiscordBot (https://github.com/OnlyPinky/madden05-next-down, 1.0)"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                data = r.read()
                return json.loads(data) if data else None
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(float(json.loads(e.read() or b"{}").get("retry_after", 2)) + 0.5)
                continue
            sys.exit(f"Discord said {e.code} for {method} {path}: {e.read()[:300]!r}")
    sys.exit("Discord kept rate limiting")


def read_reports():
    reports, before = [], None
    while True:
        q = f"/channels/{RESULTS}/messages?limit=100" + (f"&before={before}" if before else "")
        batch = api("GET", q)
        if not batch:
            break
        for m in batch:
            match = re.search(r"```json\s*(\{.*?\})\s*```", m.get("content", ""), re.S)
            if not match:
                continue
            try:
                r = json.loads(match.group(1))
                r["_t"] = datetime.fromisoformat(r["t"].replace("Z", "+00:00"))
                r["by"] = str(r.get("by", "")).strip()
                reports.append(r)
            except (ValueError, KeyError):
                pass
        before = batch[-1]["id"]
        if len(batch) < 100:
            break
    reports.sort(key=lambda r: r["_t"])
    return reports


def group_games(reports):
    """Reports of the same game (same teams, same final score, close in time) become one game."""
    games = []
    for r in reports:
        key = (r.get("away"), r.get("home"), r.get("as"), r.get("hs"))
        for g in games:
            if g["key"] == key and r["_t"] - g["t"] <= SAME_GAME and r["by"] not in g["by"]:
                g["reports"].append(r); g["by"][r["by"]] = r.get("me", "")
                break
        else:
            games.append({"key": key, "t": r["_t"], "reports": [r], "by": {r["by"]: r.get("me", "")}})
    return games


def league_table(league, reports):
    owners = {t: (o or "").strip() for t, o in league.get("teams", {}).items()}
    start = datetime.fromisoformat(league.get("start", "2000-01-01")).replace(tzinfo=timezone.utc)
    rows = {t: {"w": 0, "l": 0, "t": 0, "pf": 0, "pa": 0} for t in owners}
    games = group_games([r for r in reports if r.get("mode") == "league" and r["_t"] >= start])
    counted = 0
    for g in games:
        away, home, a_s, h_s = g["key"]
        # count it only if a reporter really owns the team they say they played as
        if not any(owners.get(me, "").lower() == by.lower() and me in (away, home) for by, me in g["by"].items() if by):
            continue
        counted += 1
        for team, pf, pa in ((away, a_s, h_s), (home, h_s, a_s)):
            row = rows.setdefault(team, {"w": 0, "l": 0, "t": 0, "pf": 0, "pa": 0})
            row["pf"] += pf; row["pa"] += pa
            row["w" if pf > pa else "l" if pf < pa else "t"] += 1
    played = [t for t, r in rows.items() if owners.get(t) or r["w"] + r["l"] + r["t"]]
    def pct(r):
        n = r["w"] + r["l"] + r["t"]
        return (r["w"] + 0.5 * r["t"]) / n if n else 0
    played.sort(key=lambda t: (-pct(rows[t]), -(rows[t]["pf"] - rows[t]["pa"]), -rows[t]["pf"], t))
    lines = [f"{'#':>2} {'Team':<11} {'Owner':<12} {'W-L-T':>7} {'PF':>4} {'PA':>4}"]
    for i, t in enumerate(played, 1):
        r = rows[t]
        wlt = f"{r['w']}-{r['l']}-{r['t']}"
        lines.append(f"{i:>2} {t[:11]:<11} {(owners.get(t) or 'CPU')[:12]:<12} {wlt:>7} {r['pf']:>4} {r['pa']:>4}")
    body = "```\n" + "\n".join(lines) + "\n```" if played else "No teams have owners yet. Fill them in league.json on GitHub."
    return {"title": f"League standings: {league.get('season', 'Season')}", "description": body[:4000],
            "color": COLOR, "footer": {"text": f"{counted} league games counted. Updated"},
            "timestamp": datetime.now(timezone.utc).isoformat()}


def ranked_ladder(reports):
    rating, rec, counted, waiting = {}, {}, 0, 0
    now = datetime.now(timezone.utc)
    for g in group_games([r for r in reports if r.get("mode") == "ranked"]):
        away, home, a_s, h_s = g["key"]
        players = [(by, me) for by, me in g["by"].items() if by and me in (away, home)]
        if len(players) < 2 or players[0][1] == players[1][1]:
            if now - g["t"] < timedelta(hours=2):
                waiting += 1   # the other player's report may still be coming
            continue
        (p1, t1), (p2, t2) = players[:2]
        s1 = a_s if t1 == away else h_s
        s2 = a_s if t2 == away else h_s
        r1, r2 = rating.get(p1, ELO_START), rating.get(p2, ELO_START)
        exp1 = 1 / (1 + 10 ** ((r2 - r1) / 400))
        res1 = 1 if s1 > s2 else 0 if s1 < s2 else 0.5
        rating[p1] = r1 + ELO_K * (res1 - exp1)
        rating[p2] = r2 + ELO_K * ((1 - res1) - (1 - exp1))
        for p, res in ((p1, res1), (p2, 1 - res1)):
            w, l, t = rec.get(p, (0, 0, 0))
            rec[p] = (w + (res == 1), l + (res == 0), t + (res == 0.5))
        counted += 1
    order = sorted(rating, key=lambda p: -rating[p])
    lines = [f"{'#':>2} {'Player':<16} {'Rating':>6} {'W-L-T':>9}"]
    for i, p in enumerate(order, 1):
        w, l, t = rec[p]
        lines.append(f"{i:>2} {p[:16]:<16} {round(rating[p]):>6} {f'{w}-{l}-{t}':>9}")
    body = "```\n" + "\n".join(lines) + "\n```" if order else "No ranked games yet. Pick Ranked as the game type in the launcher, then play a private match."
    foot = f"{counted} ranked games counted" + (f", {waiting} waiting for the other player's launcher" if waiting else "") + ". Updated"
    return {"title": "Ranked ladder", "description": body[:4000], "color": COLOR, "footer": {"text": foot},
            "timestamp": datetime.now(timezone.utc).isoformat()}


def publish(embeds):
    me = api("GET", "/users/@me")["id"]
    mine = {}
    for m in api("GET", f"/channels/{STANDINGS}/messages?limit=50") or []:
        if m["author"]["id"] == me and m.get("embeds"):
            title = m["embeds"][0].get("title", "")
            kind = "league" if title.startswith("League standings") else "ranked" if title == "Ranked ladder" else None
            if kind and kind not in mine:
                mine[kind] = m["id"]
    for kind, embed in embeds:
        if kind in mine:
            api("PATCH", f"/channels/{STANDINGS}/messages/{mine[kind]}", {"embeds": [embed]})
        else:
            api("POST", f"/channels/{STANDINGS}/messages", {"embeds": [embed]})


def main():
    if not (TOKEN and RESULTS and STANDINGS):
        sys.exit("Missing secrets: DISCORD_BOT_TOKEN, RESULTS_CHANNEL_ID and STANDINGS_CHANNEL_ID")
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "..", "league.json"), encoding="utf-8") as f:
        league = json.load(f)
    reports = read_reports()
    print(f"{len(reports)} reports read")
    publish([("league", league_table(league, reports)), ("ranked", ranked_ladder(reports))])
    print("standings updated")


if __name__ == "__main__":
    main()
