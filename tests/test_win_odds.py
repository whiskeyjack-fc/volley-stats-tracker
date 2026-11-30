"""Tests for tools/win_odds.py: points rules, forfeits, tie-breakers, odds."""
import math
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import win_odds as wo  # noqa: E402

SENIOR_XML = b"""<kalender><wedstrijd>
<nr>OHP3A-0001</nr><datum>12/09/2026</datum><aanvangsuur>20:30</aanvangsuur><reeks>OHP3A</reeks>
<thuisploeg>KVC Panda's LOKEREN B</thuisploeg><bezoekersploeg>JTV Dero ZELE - BERLARE B</bezoekersploeg>
<ForfaitHoofd/><uitslag>3 - 0</uitslag>
<uitslag_set_1>25/16</uitslag_set_1><uitslag_set_2>25/17</uitslag_set_2><uitslag_set_3>25/23</uitslag_set_3>
<uitslag_set_4/><uitslag_set_5/>
<uitslagReserven>1 - 2</uitslagReserven><UitslagRes_set_1>20/25</UitslagRes_set_1>
<postponed>0</postponed></wedstrijd>
<wedstrijd><nr>OHP3A-0002</nr><datum>13/09/2026</datum><aanvangsuur>20:30</aanvangsuur><reeks>OHP3A</reeks>
<thuisploeg>A</thuisploeg><bezoekersploeg>B</bezoekersploeg>
<uitslag/><uitslag_set_1/><postponed>0</postponed></wedstrijd></kalender>"""

YOUTH_FORFEIT_XML = b"""<kalender><wedstrijd>
<nr>OJU17U19N3R1a-0003</nr><datum>13/09/2026</datum><aanvangsuur>18:00</aanvangsuur>
<reeks>OJU17U19N3R1a</reeks><thuisploeg>VC Belvoc BELSELE B</thuisploeg>
<bezoekersploeg>BMV BEVEREN MELSELE VOLLEYBAL</bezoekersploeg>
<ForfaitHoofd>Forfait bezoekers</ForfaitHoofd><uitslag>4 - 0</uitslag>
<uitslag_set_1>25/0</uitslag_set_1><uitslag_set_2>25/0</uitslag_set_2>
<uitslag_set_3>25/0</uitslag_set_3><uitslag_set_4>25/0</uitslag_set_4><uitslag_set_5/>
<postponed>0</postponed></wedstrijd></kalender>"""


def finished(home, away, hs, as_, forfeiter=None, sets=None):
    return wo.Match("x", "R", None, home, away, True, hs, as_, sets or [], forfeiter)


class ParseTests(unittest.TestCase):
    def test_senior_result_and_reserves_ignored(self):
        matches, warnings = wo.parse_matches(SENIOR_XML)
        m = matches[0]
        self.assertTrue(m.finished)
        self.assertEqual((m.hs, m.as_), (3, 0))
        self.assertEqual(m.set_scores, [(25, 16), (25, 17), (25, 23)])
        self.assertEqual(warnings, [])

    def test_empty_result_is_unplayed(self):
        matches, _ = wo.parse_matches(SENIOR_XML)
        self.assertFalse(matches[1].finished)

    def test_youth_forfeit_sample(self):
        matches, _ = wo.parse_matches(YOUTH_FORFEIT_XML)
        m = matches[0]
        self.assertEqual(m.forfeiter, "away")
        self.assertEqual((m.hs, m.as_), (4, 0))
        self.assertEqual(wo.match_points("youth", m.hs, m.as_, m.forfeiter), (3, -1))

    def test_five_sets_mismatch_warns(self):
        xml = SENIOR_XML.replace(b"<uitslag>3 - 0</uitslag>", b"<uitslag>3 - 2</uitslag>")
        _, warnings = wo.parse_matches(xml)
        self.assertTrue(any("set score" in w for w in warnings))


class FormatTests(unittest.TestCase):
    def test_detection(self):
        self.assertEqual(wo.detect_format("OJU15N3R1a", [], "auto")[0], "youth")
        self.assertEqual(wo.detect_format("OHP3A", [], "auto")[0], "senior")
        self.assertEqual(wo.detect_format("OHP3A", [finished("a", "b", 4, 0)], "auto")[0], "youth")

    def test_mismatch_warning(self):
        _, warnings = wo.detect_format("OHP3A", [finished("a", "b", 4, 1)], "senior")
        self.assertTrue(warnings)
        _, warnings = wo.detect_format("OJU15", [finished("a", "b", 3, 0)], "auto")
        self.assertTrue(warnings)


class PointsTests(unittest.TestCase):
    def test_senior(self):
        for hs, as_, exp in [(3, 0, (3, 0)), (3, 1, (3, 0)), (3, 2, (2, 1)),
                             (2, 3, (1, 2)), (1, 3, (0, 3)), (0, 3, (0, 3))]:
            self.assertEqual(wo.match_points("senior", hs, as_), exp)

    def test_youth(self):
        for hs, as_, exp in [(4, 0, (3, 1)), (3, 1, (3, 1)), (3, 2, (3, 2)),
                             (2, 3, (2, 3)), (1, 3, (1, 3)), (0, 4, (1, 3))]:
            self.assertEqual(wo.match_points("youth", hs, as_), exp)

    def test_forfeit(self):
        for fmt in ("senior", "youth"):
            self.assertEqual(wo.match_points(fmt, 0, 3, "home"), (-1, 3))
            self.assertEqual(wo.match_points(fmt, 3, 0, "away"), (3, -1))

    def test_tiebreak_both_orientations(self):
        self.assertTrue(wo.is_tiebreak(3, 2))
        self.assertTrue(wo.is_tiebreak(2, 3))
        self.assertFalse(wo.is_tiebreak(3, 1))
        recs = wo.make_records([finished("A", "B", 3, 2), finished("B", "A", 2, 3)], "senior", set())
        stats = wo.build_stats(["A", "B"], recs)
        self.assertEqual((stats["A"][wo.TBW], stats["A"][wo.TBL]), (2, 0))
        self.assertEqual((stats["B"][wo.TBW], stats["B"][wo.TBL]), (0, 2))
        self.assertEqual(stats["A"][wo.PTS], 4)
        self.assertEqual(stats["B"][wo.PTS], 2)

    def test_forfeit_is_not_a_tiebreak_game(self):
        recs = wo.make_records([finished("A", "B", 3, 2, forfeiter="away")], "senior", set())
        stats = wo.build_stats(["A", "B"], recs)
        self.assertEqual(stats["A"][wo.TBW], 0)


class GeneralForfeitTests(unittest.TestCase):
    def setUp(self):
        self.matches = [finished("X", "A", 0, 3, "home"), finished("B", "X", 3, 0, "away"),
                        finished("X", "C", 0, 3, "home"), finished("A", "B", 3, 0)]

    def test_third_forfeit_excludes_team(self):
        excluded, _ = wo.find_general_forfeits(self.matches)
        self.assertEqual(excluded, {"X"})

    def test_results_are_annulled_and_team_ranked_last(self):
        excluded, _ = wo.find_general_forfeits(self.matches)
        recs = wo.make_records(self.matches, "senior", excluded)
        self.assertEqual(len(recs), 1)
        active = ["A", "B", "C"]
        stats = wo.build_stats(active, recs)
        self.assertEqual(stats["A"][wo.PTS], 3)
        self.assertEqual(stats["C"][wo.PTS], 0)

    def test_two_forfeits_not_enough(self):
        excluded, _ = wo.find_general_forfeits(self.matches[:2])
        self.assertEqual(excluded, set())


class RankingTests(unittest.TestCase):
    def rank(self, matches, teams, fmt="senior"):
        recs = wo.make_records(matches, fmt, set())
        return wo.rank_teams(teams, wo.build_stats(teams, recs), recs)

    def test_points_then_wins(self):
        # A: 3-2 win (2) + 3-2 win (2) + loss 2-3 (1) = 5 pts, 2 wins; B: 3-0 win = 3 pts
        order, _ = self.rank([finished("A", "C", 3, 2), finished("A", "D", 3, 2), finished("E", "A", 3, 2),
                              finished("B", "F", 3, 0)], list("ABCDEF"))
        self.assertLess(order.index("A"), order.index("B"))

    def test_set_quotient_breaks_equal_points_and_wins(self):
        # P and Q both have 3 pts and 1 win; P's set quotient is infinite, Q's is 5/5.
        matches = [finished("P", "X", 3, 0), finished("Q", "Y", 3, 2), finished("Z", "Q", 3, 2)]
        order, _ = self.rank(matches, list("PQXYZ"))
        self.assertLess(order.index("P"), order.index("Q"))

    def test_head_to_head_resolves_level_teams(self):
        # A and B both beat a common team 3-0 and each other once; A won the mutual match.
        matches = [finished("A", "B", 3, 1), finished("B", "C", 3, 0), finished("C", "A", 1, 3),
                   finished("A", "D", 3, 0), finished("B", "D", 3, 0)]
        recs = wo.make_records(matches, "senior", set())
        stats = wo.build_stats(list("ABCD"), recs)
        stats["B"][wo.PTS], stats["B"][wo.WON] = stats["A"][wo.PTS], stats["A"][wo.WON]
        stats["B"][wo.SW], stats["B"][wo.SL] = stats["A"][wo.SW], stats["A"][wo.SL]
        order, unresolved = wo.rank_teams(list("ABCD"), stats, recs)
        self.assertLess(order.index("A"), order.index("B"))
        self.assertEqual(unresolved, [])

    def test_unresolved_tie_is_flagged(self):
        order, unresolved = self.rank([finished("A", "C", 3, 0), finished("B", "D", 3, 0)], list("ABCD"))
        self.assertEqual(len(unresolved), 2)

    def test_quotient(self):
        self.assertTrue(math.isinf(wo.quotient(3, 0)))
        self.assertEqual(wo.quotient(0, 0), 0.0)
        self.assertEqual(wo.quotient(6, 3), 2.0)


class ProbabilityTests(unittest.TestCase):
    def test_distributions_sum_to_one(self):
        for fmt in ("senior", "youth"):
            for p in (0.05, 0.3, 0.5, 0.8, 0.95):
                self.assertAlmostEqual(sum(wo.score_dist(fmt, p).values()), 1.0)

    def test_even_teams_are_symmetric(self):
        for fmt in ("senior", "youth"):
            win, ep_h, ep_a = wo.summarise_dist(fmt, wo.score_dist(fmt, 0.5))
            self.assertAlmostEqual(win, 0.5)
            self.assertAlmostEqual(ep_h, ep_a)

    def test_stronger_set_chance_wins_more(self):
        for fmt in ("senior", "youth"):
            self.assertGreater(wo.summarise_dist(fmt, wo.score_dist(fmt, 0.7))[0], 0.7)

    def test_sampled_scores_are_valid(self):
        rng = random.Random(1)
        for fmt, valid in (("senior", {(3, 0), (3, 1), (3, 2), (2, 3), (1, 3), (0, 3)}),
                           ("youth", {(4, 0), (3, 1), (3, 2), (2, 3), (1, 3), (0, 4)})):
            for _ in range(200):
                self.assertIn(wo.sample_score(fmt, 0.55, rng), valid)


class RatingTests(unittest.TestCase):
    def test_stronger_team_rates_higher(self):
        matches = [finished("A", "B", 3, 0), finished("B", "A", 1, 3), finished("A", "C", 3, 1),
                   finished("C", "B", 3, 2), finished("B", "C", 0, 3)]
        recs = wo.make_records(matches, "senior", set())
        model = wo.fit_ratings(["A", "B", "C"], recs)
        r = {n: model.mean[model.idx[n]] for n in "ABC"}
        self.assertGreater(r["A"], r["C"])
        self.assertGreater(r["C"], r["B"])

    def test_forfeits_do_not_move_ratings(self):
        recs = wo.make_records([finished("A", "B", 3, 0, forfeiter="away")], "senior", set())
        model = wo.fit_ratings(["A", "B"], recs)
        self.assertAlmostEqual(model.mean[0], model.mean[1])


if __name__ == "__main__":
    unittest.main()
