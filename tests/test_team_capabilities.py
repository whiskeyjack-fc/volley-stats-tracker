import sqlite3
from types import SimpleNamespace

import pytest

from app import _render_markdown, _can_view_team_capabilities, _overall_capability_scores, _scale_class, _team_capability_matrix


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE club_team_trainers (team_id INTEGER, user_id INTEGER);
        CREATE TABLE club_team_players (team_id INTEGER, season_id INTEGER, profile_id INTEGER, roles TEXT);
        CREATE TABLE capabilities (id INTEGER PRIMARY KEY, key TEXT, label_nl TEXT, category TEXT,
                                   sort_order INTEGER DEFAULT 0, is_active INTEGER DEFAULT 1);
        CREATE TABLE player_capability_scores (id INTEGER PRIMARY KEY AUTOINCREMENT, player_id INTEGER,
                                               capability TEXT, score INTEGER, created_by INTEGER,
                                               created_at TEXT, source TEXT);
        CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, profile_id INTEGER);
        CREATE TABLE player_profiles (id INTEGER PRIMARY KEY, first_name TEXT, last_name TEXT);
        INSERT INTO capabilities (key, label_nl, category) VALUES
            ('serve', 'Serve', 'technical'), ('attack', 'Aanval', 'technical'), ('drive', 'Drive', 'personality');
        INSERT INTO club_team_trainers VALUES (1, 10);
        INSERT INTO club_team_players VALUES (1, 5, 100, 'head_coach'), (1, 5, 101, 'assistant_coach,player'),
                                             (1, 5, 102, 'team_manager'), (1, 5, 103, 'player');
    """)
    return conn


def _user(role="trainer", uid=99, profile_id=None):
    return SimpleNamespace(role=role, id=uid, profile_id=profile_id)


@pytest.mark.parametrize("role", ["coordinator", "admin"])
def test_coordinator_and_admin_see_every_team(db, role):
    assert _can_view_team_capabilities(db, _user(role), 2, 5)


def test_assigned_trainer_sees_own_team_only(db):
    assert _can_view_team_capabilities(db, _user(uid=10), 1, 5)
    assert not _can_view_team_capabilities(db, _user(uid=10), 2, 5)


@pytest.mark.parametrize("profile_id,expected", [(100, True), (101, True), (102, False), (103, False)])
def test_profile_roles(db, profile_id, expected):
    assert _can_view_team_capabilities(db, _user(profile_id=profile_id), 1, 5) is expected


def test_coach_role_in_other_season_not_counted(db):
    assert not _can_view_team_capabilities(db, _user(profile_id=100), 1, 6)


def test_overall_scores_technical_only_and_separate_sources(db):
    db.executescript("""
        INSERT INTO player_capability_scores (player_id, capability, score, created_by, created_at, source) VALUES
            (1, 'serve', 60, 10, '2026-01-01', 'coach'),
            (1, 'attack', 50, 10, '2026-01-01', 'coach'),
            (1, 'drive', 80, 10, '2026-01-01', 'coach'),
            (1, 'serve', 40, NULL, '2026-01-01', 'self'),
            (1, 'serve', 30, NULL, '2026-02-01', 'self');
    """)
    scores = _overall_capability_scores(db, [1, 2])
    assert scores[1]["coach"] == {
        "raw": 55.0, "rounded": 55,
        "breakdown": [{"label": "Aanval", "score": 50}, {"label": "Serve", "score": 60}],
    }
    assert scores[1]["self"] == {
        "raw": 30.0, "rounded": 30,
        "breakdown": [{"label": "Aanval", "score": None}, {"label": "Serve", "score": 30}],
    }
    assert scores[2] == {"coach": None, "self": None}


def test_team_matrix_self_coach_and_gap(db):
    db.executescript("""
        INSERT INTO player_capability_scores (player_id, capability, score, created_by, created_at, source) VALUES
            (1, 'serve', 60, 10, '2026-01-01', 'coach'),
            (1, 'attack', 50, 10, '2026-01-01', 'coach'),
            (1, 'serve', 70, NULL, '2026-01-01', 'self'),
            (1, 'serve', 75, NULL, '2026-02-01', 'self'),
            (2, 'serve', 40, NULL, '2026-01-01', 'self');
    """)
    roster = [{"profile_id": 1, "name": "a", "number": "1"}, {"profile_id": 2, "name": "b", "number": "2"}]
    matrix = _team_capability_matrix(db, roster)

    assert matrix["caps"] == ["Aanval", "Serve"]
    assert matrix["counts"] == {"self": 2, "coach": 1}
    p1 = matrix["rows"][0]["views"]
    assert [c["text"] for c in p1["self"]] == ["—", "75", "75.0"]
    assert [c["text"] for c in p1["coach"]] == ["50", "60", "55.0"]
    # no gap where either side is unrated; latest self score (75) is used, not the first
    assert [c["text"] for c in p1["gap"]] == ["—", "+15", "+20.0"]
    assert p1["gap"][1]["css"] == "gap-s10"
    assert p1["gap"][2]["css"] == "gap-s14"
    # gap cells carry "self / coach" so the gap view still shows the underlying scores
    assert [c.get("detail") for c in p1["gap"]] == ["— / 50", "75 / 60", "75.0 / 55.0"]
    assert matrix["rows"][1]["views"]["gap"][1]["detail"] == "40 / —"
    # player 2 has no coach score at all
    assert [c["text"] for c in matrix["rows"][1]["views"]["gap"]] == ["—", "—", "—"]
    assert [c["text"] for c in matrix["averages"]["self"]] == ["—", "57.5", "57.5"]
    assert [c["text"] for c in matrix["averages"]["gap"]] == ["—", "+15.0", "+20.0"]


@pytest.mark.parametrize("kind,column,value,css", [
    ("heat", "cap", None, ""),
    ("heat", "cap", 50, "heat-s4"),
    ("heat", "cap", 20, "heat-s0"),
    ("heat", "cap", 80, "heat-s8"),
    ("heat", "cap", 55, "heat-s5"),
    # totals use a finer scale: 56 is already two steps above neutral, but only one for a capability
    ("heat", "total", 56.2, "heat-s6"),
    ("heat", "cap", 56, "heat-s5"),
    ("gap", "cap", -5, "gap-s6"),
    ("gap", "cap", 2, "gap-s7"),
    ("gap", "cap", 20, "gap-s11"),
    ("gap", "cap", 25, "gap-s12"),
    ("gap", "cap", 30, "gap-s13"),
    ("gap", "cap", 35, "gap-s14"),
    ("gap", "cap", -20, "gap-s3"),
    ("gap", "cap", -25, "gap-s2"),
    ("gap", "cap", -30, "gap-s1"),
    ("gap", "total", 9.4, "gap-s10"),
    ("gap", "total", -30, "gap-s0"),
])
def test_scale_class(kind, column, value, css):
    assert _scale_class(kind, column, value) == css


def test_render_markdown_nests_tables_in_lists_and_escapes_html():
    md = "# Titel\n\n1. **Een**\n2. **Twee**\n\n   | a | b |\n   |---|---|\n   | 1 | 2 |\n\n3. Drie <script>alert(1)</script>\n"
    html = _render_markdown(md)
    assert "<h1>" not in html
    assert html.count("<li>") == 3
    assert '<div class="table-scroll-wrap"><table>' in html
    assert "<script>" not in html