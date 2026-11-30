#!/usr/bin/env python3
"""Win-odds estimator for a Volleyadmin2 series (senior best-of-5 and youth 4-set formats).

Fetches the club's series list and the match calendar of one series, applies the
federation points / ranking rules, fits a Bradley-Terry rating on set results and
prints win odds for the team's next match plus a Monte Carlo season simulation.

Usage:
    python tools/win_odds.py --list
    python tools/win_odds.py --reeks OHP3A
    python tools/win_odds.py --reeks OHP3A --opponent kruibeke --sims 20000
    python tools/win_odds.py --xml-file matches.xml
"""

import argparse
import csv
import math
import random
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional
from urllib.parse import quote

BASE_URL = "http://www.volleyadmin2.be/services"
PROVINCE_ID = 5
STAMNUMMER = "O-2186"
DEFAULT_TEAM = "belvoc"
GENERAL_FORFEIT_LIMIT = 3
HOME_PRIOR_MEAN = 0.15
HOME_PRIOR_SD = 0.3

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Referer": "http://www.volleyadmin2.be/",
    "Accept": "text/xml,application/xml,application/xhtml+xml,*/*;q=0.9",
    "Accept-Language": "nl-BE,nl;q=0.9,en;q=0.8",
}

RESULT_RE = re.compile(r"^\s*(\d+)\s*-\s*(\d+)\s*$")
SET_RE = re.compile(r"^\s*(\d+)\s*/\s*(\d+)\s*$")

# Index into the per-team stat lists.
PTS, WON, PLAYED, SW, SL, PF, PA, TBW, TBL = range(9)


# ── Data model ────────────────────────────────────────────────────────────────

@dataclass
class Match:
    nr: str
    reeks: str
    when: Optional[datetime]
    home: str
    away: str
    finished: bool = False
    hs: int = 0
    as_: int = 0
    set_scores: list = field(default_factory=list)
    forfeiter: Optional[str] = None  # 'home' | 'away'
    synthetic: bool = False  # forfeit without a recorded result

    def forfeiter_team(self):
        if self.forfeiter == "home":
            return self.home
        if self.forfeiter == "away":
            return self.away
        return None


# ── Fetching ──────────────────────────────────────────────────────────────────

def fetch_xml(url):
    import requests
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
    except Exception as exc:
        sys.exit(f"Could not fetch {url}: {exc}")
    return resp.content


def parse_series(xml_bytes):
    root = ET.fromstring(xml_bytes)
    out = []
    for s in root.findall(".//serie"):
        abbr = (s.findtext("abbreviation") or "").strip()
        if abbr:
            out.append((abbr, (s.findtext("name") or "").strip()))
    return out


def parse_matches(xml_bytes):
    """Return (matches, warnings). Reserve tags are deliberately ignored."""
    warnings = []
    root = ET.fromstring(xml_bytes)
    matches = []
    for w in root.findall(".//wedstrijd"):
        def g(tag):
            return (w.findtext(tag) or "").strip()

        nr = g("nr")
        try:
            when = datetime.strptime(f"{g('datum')} {g('aanvangsuur')}", "%d/%m/%Y %H:%M")
        except ValueError:
            when = None
        home, away = g("thuisploeg"), g("bezoekersploeg")
        postponed = g("postponed") == "1"

        res = RESULT_RE.match(g("uitslag"))
        hs, as_ = (int(res.group(1)), int(res.group(2))) if res else (0, 0)
        sets = []
        for i in range(1, 6):
            sm = SET_RE.match(g(f"uitslag_set_{i}"))
            if sm:
                sets.append((int(sm.group(1)), int(sm.group(2))))

        finished = bool(res) and not postponed
        if finished and hs == as_:
            warnings.append(f"{nr}: result {hs}-{as_} has no winner; treated as not played")
            finished = False

        forfeit_text = g("ForfaitHoofd")
        forfeiter = None
        synthetic = False
        if forfeit_text:
            low = forfeit_text.lower()
            is_away, is_home = "bezoek" in low, "thuis" in low
            if is_away != is_home:
                forfeiter = "away" if is_away else "home"
            elif finished:
                forfeiter = "home" if hs < as_ else "away"
                warnings.append(f"{nr}: unrecognised forfeit text '{forfeit_text}'; assumed the loser forfeited")
            else:
                warnings.append(f"{nr}: unrecognised forfeit text '{forfeit_text}' and no result; ignored")
            if forfeiter and not finished and not postponed:
                finished, synthetic = True, True

        if finished and not synthetic and not forfeiter and len(sets) != hs + as_:
            warnings.append(f"{nr}: result {hs}-{as_} but {len(sets)} set score(s) recorded")

        matches.append(Match(nr, g("reeks"), when, home, away, finished, hs, as_, sets, forfeiter, synthetic))
    return matches, warnings


# ── Format and points rules ───────────────────────────────────────────────────

def detect_format(reeks, matches, requested):
    """Return (format, warnings). Youth: always 4 sets (+ decider at 2-2); senior: best of 5."""
    warnings = []
    finished = [m for m in matches if m.finished]
    if requested != "auto":
        fmt = requested
    elif reeks.upper().startswith("OJ"):
        fmt = "youth"
    elif any(max(m.hs, m.as_) == 4 for m in finished):
        fmt = "youth"
        warnings.append("Series code does not start with OJ but a 4-set result was found; treated as youth")
    else:
        fmt = "senior"

    for m in finished:
        if m.synthetic:
            continue
        if fmt == "senior" and max(m.hs, m.as_) > 3:
            warnings.append(f"{m.nr}: result {m.hs}-{m.as_} looks like a youth match in a senior series")
        if fmt == "youth" and not m.forfeiter and max(m.hs, m.as_) == 3 and min(m.hs, m.as_) == 0:
            warnings.append(f"{m.nr}: result {m.hs}-{m.as_} looks like a senior match in a youth series")
    return fmt, warnings


def fill_synthetic_forfeits(matches, fmt):
    wins = 4 if fmt == "youth" else 3
    for m in matches:
        if m.synthetic:
            m.hs, m.as_ = (0, wins) if m.forfeiter == "home" else (wins, 0)


def is_tiebreak(hs, as_):
    return max(hs, as_) == 3 and min(hs, as_) == 2


def match_points(fmt, hs, as_, forfeiter=None):
    """Return (home_points, away_points)."""
    if forfeiter == "home":
        return -1, 3
    if forfeiter == "away":
        return 3, -1
    tb = is_tiebreak(hs, as_)
    if fmt == "youth":
        win, lose = 3, (2 if tb else 1)
    else:
        win, lose = (2, 1) if tb else (3, 0)
    return (win, lose) if hs > as_ else (lose, win)


# ── General forfeit, records, stats, ranking ──────────────────────────────────

def find_general_forfeits(matches, limit=GENERAL_FORFEIT_LIMIT):
    """Return (excluded_teams, forfeit_counts). Matches of excluded teams are annulled."""
    excluded = set()
    while True:
        counts = Counter()
        for m in matches:
            if m.finished and m.forfeiter and m.home not in excluded and m.away not in excluded:
                counts[m.forfeiter_team()] += 1
        new = {t for t, c in counts.items() if c >= limit and t not in excluded}
        if not new:
            return excluded, counts
        excluded |= new


def make_records(matches, fmt, excluded):
    """Record: (home, away, hs, as, home_set_pts, away_set_pts, home_pts, away_pts, forfeiter_team)."""
    records = []
    for m in matches:
        if not m.finished or m.home in excluded or m.away in excluded:
            continue
        hp, ap = match_points(fmt, m.hs, m.as_, m.forfeiter)
        ph = sum(a for a, _ in m.set_scores)
        pa = sum(b for _, b in m.set_scores)
        records.append((m.home, m.away, m.hs, m.as_, ph, pa, hp, ap, m.forfeiter_team()))
    return records


def apply_record(stats, rec):
    h, a, hs, as_, ph, pa, hp, ap, _ = rec
    for team, pts, sf, sa, pf, pag in ((h, hp, hs, as_, ph, pa), (a, ap, as_, hs, pa, ph)):
        s = stats[team]
        s[PTS] += pts
        s[PLAYED] += 1
        s[SW] += sf
        s[SL] += sa
        s[PF] += pf
        s[PA] += pag
    winner, loser = (h, a) if hs > as_ else (a, h)
    stats[winner][WON] += 1
    if rec[8] is None and is_tiebreak(hs, as_):
        stats[winner][TBW] += 1
        stats[loser][TBL] += 1


def build_stats(teams, records):
    stats = {t: [0] * 9 for t in teams}
    for rec in records:
        apply_record(stats, rec)
    return stats


def quotient(won, lost):
    if lost == 0:
        return math.inf if won > 0 else 0.0
    return won / lost


def _head_to_head(group, records, rng):
    """Order a level group by mutual match points, set quotient, point difference."""
    members = set(group)
    mini = {t: [0, 0, 0, 0, 0] for t in group}  # match pts, sets won, sets lost, pts for, pts against
    for h, a, hs, as_, ph, pa, hp, ap, _ in records:
        if h in members and a in members:
            for t, pts, sf, sa, pf, pag in ((h, hp, hs, as_, ph, pa), (a, ap, as_, hs, pa, ph)):
                m = mini[t]
                m[0] += pts
                m[1] += sf
                m[2] += sa
                m[3] += pf
                m[4] += pag

    def key(t):
        m = mini[t]
        return (-m[0], -quotient(m[1], m[2]), -(m[3] - m[4]))

    ordered = sorted(group, key=key)
    result, level = [], []
    i = 0
    while i < len(ordered):
        j = i + 1
        while j < len(ordered) and key(ordered[j]) == key(ordered[i]):
            j += 1
        run = ordered[i:j]
        if len(run) > 1:
            level.append(list(run))
            if rng is not None:
                rng.shuffle(run)
        result += run
        i = j
    return result, level


def rank_teams(active, stats, records, rng=None):
    """Order teams: points, wins, set quotient, then head-to-head. Returns (order, unresolved_groups)."""
    def key(t):
        s = stats[t]
        return (-s[PTS], -s[WON], -quotient(s[SW], s[SL]))

    ordered = sorted(active, key=key)
    result, unresolved = [], []
    i = 0
    while i < len(ordered):
        j = i + 1
        while j < len(ordered) and key(ordered[j]) == key(ordered[i]):
            j += 1
        group = ordered[i:j]
        if len(group) > 1:
            group, level = _head_to_head(group, records, rng)
            unresolved += level
        result += group
        i = j
    return result, unresolved


# ── Rating model (Bradley-Terry on sets) ──────────────────────────────────────

def sigmoid(x):
    return 1.0 / (1.0 + math.exp(-x))


def invert(matrix):
    n = len(matrix)
    a = [list(row) + [1.0 if i == j else 0.0 for j in range(n)] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(a[r][col]))
        if abs(a[pivot][col]) < 1e-12:
            raise ValueError("singular matrix")
        a[col], a[pivot] = a[pivot], a[col]
        div = a[col][col]
        a[col] = [v / div for v in a[col]]
        for r in range(n):
            if r != col and a[r][col] != 0.0:
                f = a[r][col]
                a[r] = [v - f * c for v, c in zip(a[r], a[col])]
    return [row[n:] for row in a]


def cholesky(matrix):
    n = len(matrix)
    low = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1):
            s = sum(low[i][k] * low[j][k] for k in range(j))
            if i == j:
                low[i][j] = math.sqrt(max(matrix[i][i] - s, 1e-12))
            else:
                low[i][j] = (matrix[i][j] - s) / low[j][j]
    return low


class Model:
    def __init__(self, names, mean, cov):
        self.names = names
        self.idx = {n: i for i, n in enumerate(names)}
        self.mean = mean
        self.cov = cov
        self.chol = cholesky(cov)

    @property
    def home_adv(self):
        return self.mean[-1]

    def se(self, name):
        i = self.idx[name]
        return math.sqrt(self.cov[i][i])

    def sample(self, rng):
        z = [rng.gauss(0, 1) for _ in self.mean]
        return [m + sum(l * zz for l, zz in zip(row, z)) for m, row in zip(self.mean, self.chol)]


def fit_ratings(names, records, prior_sd=1.0):
    """MAP fit of per-team set strengths plus a home-advantage term (Laplace posterior)."""
    idx = {n: i for i, n in enumerate(names)}
    n = len(names)
    dim = n + 1
    pairs = defaultdict(lambda: [0, 0])
    for rec in records:
        if rec[8] is not None:  # forfeits say nothing about team strength
            continue
        pairs[(idx[rec[0]], idx[rec[1]])][0] += rec[2]
        pairs[(idx[rec[0]], idx[rec[1]])][1] += rec[3]

    prec = [1.0 / prior_sd ** 2] * n + [1.0 / HOME_PRIOR_SD ** 2]
    prior_mean = [0.0] * n + [HOME_PRIOR_MEAN]
    theta = list(prior_mean)
    cov = None
    for _ in range(100):
        grad = [-prec[k] * (theta[k] - prior_mean[k]) for k in range(dim)]
        neg = [[prec[k] if k == c else 0.0 for c in range(dim)] for k in range(dim)]
        for (i, j), (wh, wa) in pairs.items():
            total = wh + wa
            p = sigmoid(theta[i] - theta[j] + theta[n])
            g = wh - total * p
            w = total * p * (1 - p)
            x = {i: 1.0, j: -1.0, n: 1.0}
            for k, xk in x.items():
                grad[k] += g * xk
                for c, xc in x.items():
                    neg[k][c] += w * xk * xc
        cov = invert(neg)
        step = [sum(cov[r][c] * grad[c] for c in range(dim)) for r in range(dim)]
        theta = [t + s for t, s in zip(theta, step)]
        if max(abs(s) for s in step) < 1e-10:
            break
    return Model(names, theta, cov)


# ── Match outcome probabilities ───────────────────────────────────────────────

def score_dist(fmt, p):
    """Probability of each (home_sets, away_sets) result given home set-win chance p."""
    q = 1.0 - p
    if fmt == "youth":
        decider = 6 * p ** 2 * q ** 2
        return {
            (4, 0): p ** 4,
            (3, 1): 4 * p ** 3 * q,
            (3, 2): decider * p,
            (2, 3): decider * q,
            (1, 3): 4 * p * q ** 3,
            (0, 4): q ** 4,
        }
    dist = {}
    for k in range(3):
        c = math.comb(2 + k, k)
        dist[(3, k)] = c * p ** 3 * q ** k
        dist[(k, 3)] = c * q ** 3 * p ** k
    return dist


def sample_score(fmt, p, rng):
    r = rng.random()
    acc = 0.0
    last = None
    for score, prob in score_dist(fmt, p).items():
        acc += prob
        last = score
        if r < acc:
            return score
    return last


def summarise_dist(fmt, dist):
    """Return (home_win_prob, expected_home_pts, expected_away_pts)."""
    win = ep_h = ep_a = 0.0
    for (hs, as_), prob in dist.items():
        hp, ap = match_points(fmt, hs, as_)
        ep_h += prob * hp
        ep_a += prob * ap
        if hs > as_:
            win += prob
    return win, ep_h, ep_a


def averaged_dist(model, fmt, home, away, rng, draws=2000):
    """Score distribution averaged over the rating posterior."""
    i, j = model.idx[home], model.idx[away]
    total = defaultdict(float)
    for _ in range(draws):
        th = model.sample(rng)
        for score, prob in score_dist(fmt, sigmoid(th[i] - th[j] + th[-1])).items():
            total[score] += prob / draws
    return dict(total)


# ── Season simulation ─────────────────────────────────────────────────────────

def simulate(model, fmt, active, base_stats, base_records, fixtures, sims, rng):
    n = len(active)
    rank_counts = {t: [0] * n for t in active}
    pts_sum = Counter()
    tb_sum = Counter()
    for _ in range(sims):
        th = model.sample(rng)
        stats = {t: list(v) for t, v in base_stats.items()}
        records = list(base_records)
        for home, away in fixtures:
            p = sigmoid(th[model.idx[home]] - th[model.idx[away]] + th[-1])
            hs, as_ = sample_score(fmt, p, rng)
            hp, ap = match_points(fmt, hs, as_)
            rec = (home, away, hs, as_, 0, 0, hp, ap, None)
            apply_record(stats, rec)
            records.append(rec)
        order, _ = rank_teams(active, stats, records, rng)
        for pos, t in enumerate(order):
            rank_counts[t][pos] += 1
        for t in active:
            pts_sum[t] += stats[t][PTS]
            tb_sum[t] += stats[t][TBW] + stats[t][TBL]
    return rank_counts, pts_sum, tb_sum


# ── Reporting helpers ─────────────────────────────────────────────────────────

def fmt_q(q):
    return "inf" if math.isinf(q) else f"{q:.2f}"


def short_date(m):
    return m.when.strftime("%d/%m/%Y") if m.when else "?"


def print_standings(order, excluded, stats, ff_counts):
    print(f"{'#':>2}  {'Team':<38}{'P':>3}{'W':>3}{'L':>3}{'Pts':>5}{'Sets':>8}{'Quot':>6}{'TB W-L':>8}{'FF':>4}")
    for pos, t in enumerate(order, 1):
        s = stats[t]
        print(f"{pos:>2}  {t:<38}{s[PLAYED]:>3}{s[WON]:>3}{s[PLAYED] - s[WON]:>3}{s[PTS]:>5}"
              f"{str(s[SW]) + '-' + str(s[SL]):>8}{fmt_q(quotient(s[SW], s[SL])):>6}"
              f"{str(s[TBW]) + '-' + str(s[TBL]):>8}{ff_counts.get(t, 0):>4}")
    for t in sorted(excluded):
        print(f"{'-':>2}  {t:<38}  general forfeit ({ff_counts.get(t, 0)} forfeits): out of the competition, ranked last")


def pick_team(teams, needle, what):
    low = needle.lower()
    cands = [t for t in teams if low in t.lower()]
    exact = [t for t in cands if t.lower() == low]
    if len(exact) == 1:
        return exact[0]
    if not cands:
        sys.exit(f"No {what} matching '{needle}'. Teams: " + "; ".join(teams))
    if len(cands) == 1:
        return cands[0]
    return cands[choose_index(f"Several teams match '{needle}', choose {what}: ", cands)]


def choose_index(prompt, options):
    if not sys.stdin.isatty():
        sys.exit("Multiple choices and no terminal to ask: " + "; ".join(options))
    for i, o in enumerate(options, 1):
        print(f"  {i}) {o}")
    while True:
        raw = input(prompt).strip()
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return int(raw) - 1


def last_results(matches, team, count=3, excluded=()):
    done = [m for m in matches
            if m.finished and team in (m.home, m.away) and m.home not in excluded and m.away not in excluded]
    done.sort(key=lambda m: (m.when is None, m.when))
    lines = []
    for m in done[-count:]:
        won = (m.hs > m.as_) == (m.home == team)
        tag = "forfeit " if m.forfeiter else ""
        lines.append(f"    {short_date(m)}  {m.home} {m.hs}-{m.as_} {m.away}  ({tag}{'W' if won else 'L'})")
    return lines or ["    (no finished matches)"]


def find_next_fixture(matches, team, opponent, today, excluded):
    cands = [m for m in matches
             if not m.finished and team in (m.home, m.away)
             and m.home not in excluded and m.away not in excluded
             and (opponent is None or opponent in (m.home, m.away))]
    if not cands:
        return None
    upcoming = [m for m in cands if m.when and m.when.date() >= today.date()]
    pool = upcoming or cands
    return min(pool, key=lambda m: (m.when is None, m.when))


def team_view(dist, team_is_home):
    """Convert a home-perspective distribution into (team_sets, opp_sets, prob), best results first."""
    rows = [((hs, as_) if team_is_home else (as_, hs), prob) for (hs, as_), prob in dist.items()]
    rows = [(a, b, prob) for (a, b), prob in rows]
    rows.sort(key=lambda r: (-(r[0] - r[1]), -r[0]))
    return rows


def print_next_match(fmt, model, fixture, home, away, team, rng, matches, excluded):
    team_is_home = team == home
    opp = away if team_is_home else home
    i, j = model.idx[home], model.idx[away]
    p_point = sigmoid(model.mean[i] - model.mean[j] + model.home_adv)
    dist_point = score_dist(fmt, p_point)
    dist_avg = averaged_dist(model, fmt, home, away, rng)

    when = fixture.when.strftime("%a %d/%m/%Y %H:%M") if fixture and fixture.when else "(hypothetical)"
    print(f"Next match: {when}  {home} - {away}")

    for label, dist in (("point estimate", dist_point), ("incl. rating uncertainty", dist_avg)):
        win_h, ep_h, ep_a = summarise_dist(fmt, dist)
        win_t = win_h if team_is_home else 1 - win_h
        ep_t, ep_o = (ep_h, ep_a) if team_is_home else (ep_a, ep_h)
        print(f"  [{label}] {team} win chance {win_t * 100:5.1f}%   expected points {ep_t:.2f} (opponent {ep_o:.2f})")

    set_p = p_point if team_is_home else 1 - p_point
    print(f"  Set win chance for {team}: {set_p * 100:.1f}%  (home advantage {model.home_adv:+.2f} logit)")
    print("  Score distribution (incl. rating uncertainty), " + team + " first:")
    for a, b, prob in team_view(dist_avg, team_is_home):
        hs, as_ = (a, b) if team_is_home else (b, a)
        tb = "  tie-break game" if is_tiebreak(hs, as_) else ""
        print(f"    {a}-{b}  {prob * 100:5.1f}%{tb}")
    print(f"  Last results {team}:")
    print("\n".join(last_results(matches, team, excluded=excluded)))
    print(f"  Last results {opp}:")
    print("\n".join(last_results(matches, opp, excluded=excluded)))


def print_simulation(active, rank_counts, pts_sum, tb_sum, sims):
    n = len(active)
    order = sorted(active, key=lambda t: -pts_sum[t])
    head = "".join(f"{('#' + str(k)):>6}" for k in range(1, n + 1))
    print(f"{'Team':<38}{'ExpPts':>8}{'ExpTB':>7}{head}")
    for t in order:
        cells = "".join(f"{rank_counts[t][k] * 100 / sims:>5.1f}%" for k in range(n))
        print(f"{t:<38}{pts_sum[t] / sims:>8.1f}{tb_sum[t] / sims:>7.1f}{cells}")


def write_csv(path, active, rank_counts, pts_sum, sims):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["team", "expected_points"] + [f"p_rank_{k}" for k in range(1, len(active) + 1)])
        for t in active:
            w.writerow([t, f"{pts_sum[t] / sims:.2f}"] + [f"{c / sims:.4f}" for c in rank_counts[t]])


# ── CLI ───────────────────────────────────────────────────────────────────────

def parse_args(argv):
    ap = argparse.ArgumentParser(description="Win odds from Volleyadmin2 series data.")
    ap.add_argument("--reeks", help="series code, e.g. OHP3A (default: choose from the club's series)")
    ap.add_argument("--list", action="store_true", help="list the club's series and exit")
    ap.add_argument("--team", default=DEFAULT_TEAM, help=f"team name substring (default '{DEFAULT_TEAM}')")
    ap.add_argument("--opponent", help="opponent name substring (default: next unplayed match)")
    ap.add_argument("--format", choices=["auto", "senior", "youth"], default="auto")
    ap.add_argument("--xml-file", help="read the matches XML from a file instead of fetching it")
    ap.add_argument("--sims", type=int, default=10000, help="season simulations (0 to skip)")
    ap.add_argument("--seed", type=int, help="random seed")
    ap.add_argument("--prior-sd", type=float, default=1.0, help="rating prior spread in logits (default 1.0)")
    ap.add_argument("--today", help="override today's date (YYYY-MM-DD)")
    ap.add_argument("--csv", help="write the simulation table to this CSV file")
    return ap.parse_args(argv)


def load_matches(args):
    if args.xml_file:
        with open(args.xml_file, "rb") as fh:
            return fh.read(), args.reeks or ""
    reeks = args.reeks
    if args.list or not reeks:
        series = parse_series(fetch_xml(f"{BASE_URL}/series_xml.php?province_id={PROVINCE_ID}&stamnummer={STAMNUMMER}"))
        if not series:
            sys.exit("No series found for this club.")
        if args.list:
            for abbr, name in series:
                print(f"{abbr:<20}{name}")
            sys.exit(0)
        reeks = series[choose_index("Series number: ", [f"{a}  {n}" for a, n in series])][0]
    return fetch_xml(f"{BASE_URL}/wedstrijden_xml.php?province_id={PROVINCE_ID}&reeks={quote(reeks)}"), reeks


def main(argv=None):
    args = parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    today = datetime.strptime(args.today, "%Y-%m-%d") if args.today else datetime.now()
    rng = random.Random(args.seed)

    xml_bytes, reeks = load_matches(args)
    try:
        matches, warnings = parse_matches(xml_bytes)
    except ET.ParseError as exc:
        sys.exit(f"Invalid XML: {exc}")
    if not matches:
        sys.exit("No matches found in the XML.")
    reeks = reeks or matches[0].reeks

    fmt, fmt_warnings = detect_format(reeks, matches, args.format)
    warnings += fmt_warnings
    fill_synthetic_forfeits(matches, fmt)

    teams = sorted({m.home for m in matches} | {m.away for m in matches})
    team = pick_team(teams, args.team, "team")
    opponent = pick_team([t for t in teams if t != team], args.opponent, "opponent") if args.opponent else None

    excluded, ff_counts = find_general_forfeits(matches)
    raw_forfeits = Counter(m.forfeiter_team() for m in matches if m.finished and m.forfeiter)
    for t in excluded:
        ff_counts[t] = raw_forfeits[t]
    active = [t for t in teams if t not in excluded]
    records = make_records(matches, fmt, excluded)
    stats = build_stats(teams, records)
    order, unresolved = rank_teams(active, stats, records)

    finished_n = sum(1 for m in matches if m.finished)
    print(f"Series {reeks} | format: {fmt} | {finished_n}/{len(matches)} matches finished | reserves ignored")
    print()
    print_standings(order, excluded, stats, ff_counts)
    for t, c in sorted(ff_counts.items()):
        if c == GENERAL_FORFEIT_LIMIT - 1 and t not in excluded:
            warnings.append(f"{t} has {c} forfeits; one more means general forfeit")
    if excluded:
        warnings.append("Matches of generally forfeited teams are annulled and left out of everything below")
    for level in unresolved:
        print(f"  Level on points, wins, set quotient and head-to-head: {', '.join(level)} -> test match")
    print("  Tie-breakers: points, wins, set quotient, then head-to-head (applied to all positions)")

    if team in excluded:
        print()
        sys.exit(f"{team} is out of the competition by general forfeit; nothing to predict.")

    model = fit_ratings(teams, records, args.prior_sd)
    print()
    print("Ratings (set strength, 0 = average team; home advantage {:+.2f}):".format(model.home_adv))
    for t in sorted(active, key=lambda t: -model.mean[model.idx[t]]):
        th = model.mean[model.idx[t]]
        print(f"  {t:<38}{th:+.2f} +/- {model.se(t):.2f}   set win chance vs average {sigmoid(th) * 100:.0f}%")

    print()
    fixture = find_next_fixture(matches, team, opponent, today, excluded)
    if fixture:
        home, away = fixture.home, fixture.away
    elif opponent:
        home, away = team, opponent
        print(f"No unplayed match between {team} and {opponent}; showing a hypothetical home match.")
    else:
        home = away = None
        print(f"{team} has no unplayed matches left.")
    if home:
        print_next_match(fmt, model, fixture, home, away, team, rng, matches, excluded)

    if args.sims > 0:
        fixtures = [(m.home, m.away) for m in matches
                    if not m.finished and m.home not in excluded and m.away not in excluded]
        print()
        print(f"Season simulation: {args.sims} runs, {len(fixtures)} matches left, rating uncertainty included")
        rank_counts, pts_sum, tb_sum = simulate(model, fmt, active, build_stats(active, records), records,
                                                fixtures, args.sims, rng)
        print_simulation(active, rank_counts, pts_sum, tb_sum, args.sims)
        if args.csv:
            write_csv(args.csv, active, rank_counts, pts_sum, args.sims)
            print(f"Simulation table written to {args.csv}")

    if warnings:
        print()
        for w in warnings:
            print(f"WARNING: {w}", file=sys.stderr)


if __name__ == "__main__":
    main()
