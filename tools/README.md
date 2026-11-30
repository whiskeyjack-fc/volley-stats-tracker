# win_odds.py

Standalone tool that estimates a team's win odds for its next match, and simulates the rest of the season, from Volleyadmin2 data. It works for senior (best of 5) and youth (4 fixed sets) series. It does not touch the VolleyStats site or database.

## Requirements

- Python 3.8+
- `requests` (already in the project's `requirements.txt`; not needed with `--xml-file`)

## Quick start

```
python tools/win_odds.py --list                 # list the club's series
python tools/win_odds.py --reeks OHP3A          # run for HEREN PROMO 3A
python tools/win_odds.py                        # pick the series from a numbered list
```

By default the team is the first one whose name contains `belvoc`. If several teams match, you are asked to choose.

## Options

| Option | Description |
|---|---|
| `--reeks CODE` | Series code, e.g. `OHP3A`. Without it the series list is shown and you choose. |
| `--list` | Print the club's series codes and names, then exit. |
| `--team TEXT` | Team name substring (default `belvoc`). |
| `--opponent TEXT` | Opponent name substring. Uses the next unplayed match against them, or a hypothetical home match if none is left. |
| `--format auto\|senior\|youth` | Match format. `auto` treats codes starting with `OJ` as youth, everything else as senior. |
| `--xml-file PATH` | Read the matches XML from a file instead of fetching it. |
| `--sims N` | Season simulations (default 10000, `0` to skip). |
| `--seed N` | Random seed for reproducible output. |
| `--prior-sd X` | Spread of the rating prior in logits (default 1.0). Lower values shrink teams harder towards average. |
| `--today YYYY-MM-DD` | Override today's date when choosing the next match. |
| `--csv PATH` | Write the simulation table (expected points and rank probabilities) to a CSV file. |

## Data source

- Series list: `series_xml.php?province_id=5&stamnummer=O-2186`
- Matches: `wedstrijden_xml.php?province_id=5&reeks=<CODE>`

The province and club number are constants at the top of the script. Reserve results are ignored.

## Rules applied

| | Senior (best of 5) | Youth (4 fixed sets) |
|---|---|---|
| Possible results | 3-0, 3-1, 3-2, 2-3, 1-3, 0-3 | 4-0, 3-1, 3-2, 2-3, 1-3, 0-4 |
| Winner's points | 3 for 3-0 or 3-1, 2 for 3-2 | always 3 |
| Loser's points | 0, or 1 after 3-2 | 1, or 2 after 3-2 |
| Forfeit | winner 3, forfeiting team -1 | same |

- A **tie-break game** is any match that ends 3-2 or 2-3 (5 sets played). In youth, this happens when the first 4 sets split 2-2. Forfeits are not counted as tie-break games.
- **General forfeit:** a team with 3 main-match forfeits is out of the competition and ranked last. Its played results are annulled and everything is recalculated without them. The tool warns when a team is at 2 forfeits. Reserve forfeits cannot be tracked because the XML has no tag for them.
- **Ranking:** points, then matches won, then set quotient (sets won divided by sets lost). If still level, head-to-head between the tied teams: mutual match points, then mutual set quotient, then points made minus points lost. If still level, the tool flags that a test match is needed. Head-to-head is applied to all positions, although formally it only applies to title, promotion and relegation places.

## How the odds are calculated

1. Team strengths are fitted with a Bradley-Terry model on individual sets, with a prior that shrinks teams towards average and a home-advantage term. Forfeits are left out of the fit.
2. The chance of winning a set, `p`, is turned into a result distribution:
   - Senior: 3-0 is `p^3`, 3-1 is `3 p^3 q`, 3-2 is `6 p^3 q^2` (and the mirror for the away team), with `q = 1 - p`.
   - Youth: sets won in the 4 fixed sets follow a binomial distribution; at 2-2 a deciding set is won with chance `p`.
3. Win chance and expected league points follow from the points table above. The next-match card shows two numbers: a point estimate, and an average over the uncertainty in the ratings (the more honest one with few matches played).
4. The season simulation plays all unplayed matches many times, resampling the ratings each run, and applies the full ranking rules. It reports expected points and the probability of each final position per team.

## Reading the output

- **Standings:** `P W L Pts`, sets won-lost, set quotient, `TB W-L` (tie-break games won-lost) and `FF` (forfeits).
- **Ratings:** set strength on a logit scale, 0 = average team, with the uncertainty after `+/-`.
- **Next match:** win chance, expected points, score distribution and each team's last three results.
- **Season simulation:** `ExpPts`, `ExpTB` (expected tie-break games) and the percentage chance of finishing in each position.
- **Warnings** go to stderr, e.g. unrecognised forfeit text, result and set-score mismatches, or a format that does not fit the series.

## Limitations

- With only a few matches per team the ratings are uncertain. Treat the output as a guide, not a prediction.
- The 5th set (played to 15) is fitted as a normal set.
- The simulation does not model future forfeits.
- Point totals for simulated matches are not tracked, so a point-difference tie-break in the simulation is resolved by chance.

## Tests

```
python -m pytest tests/test_win_odds.py
```
