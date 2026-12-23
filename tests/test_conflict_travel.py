import json
import re
import sqlite3
from datetime import datetime, timedelta

import pytest

import app as tracker


def match(kickoff, reeks, away=False, venue="Beveren, Sportpark Beveren"):
    start = datetime.strptime(kickoff, "%d/%m/%Y %H:%M")
    return {
        "datum": start.strftime("%d/%m/%Y"),
        "aanvangsuur": start.strftime("%H:%M"),
        "start": (start - timedelta(hours=1)).strftime("%d/%m/%Y %H:%M"),
        "einde": (start + timedelta(hours=2)).strftime("%d/%m/%Y %H:%M"),
        "reeks": reeks,
        "thuisploeg": "Other" if away else "VC Belvoc BELSELE A",
        "bezoekersploeg": "VC Belvoc BELSELE A" if away else "Other",
        "ploeg": "VC Belvoc BELSELE A",
        "sporthal": venue if away else tracker.BELVOC_SPORTHAL,
    }


def test_classification_existing_cache_and_estimates():
    home = match("01/01/2030 10:00", "A")
    away = match("01/01/2030 10:00", "A", True)
    estimates = {tracker._venue_key(away["sporthal"]): 45}
    assert tracker._with_travel(home, estimates)["travel_minutes"] == 0
    result = tracker._with_travel(away, estimates)
    assert (result["travel_status"], result["travel_minutes"]) == ("estimated", 45)
    assert tracker._with_travel(away, {})["travel_status"] == "fallback"
    assert tracker._with_travel({**away, "sporthal": ""}, estimates)["travel_status"] == "fallback"
    unknown = {**away, "bezoekersploeg": "Another team"}
    assert (tracker._with_travel(unknown, estimates)["travel_status"],
            tracker._with_travel(unknown, estimates)["travel_minutes"]) == ("uncertain", 30)
    both = {**away, "thuisploeg": "VC Belvoc BELSELE B"}
    assert tracker._with_travel(both, estimates)["travel_status"] == "uncertain"
    internal = {**home, "bezoekersploeg": "VC Belvoc BELSELE B"}
    result = tracker._with_travel(internal, estimates)
    assert (result["travel_status"], result["travel_minutes"]) == ("home", 0)
    assert "travel_minutes" not in away


@pytest.mark.parametrize("second_time, expected", [
    ("13:15", True),
    ("13:30", False),
])
def test_travel_only_overlap_and_boundary(second_time, expected):
    a = match("01/01/2030 10:00", "A", True)
    b = match("01/01/2030 " + second_time, "B")
    without_travel = [tracker._with_travel(m, {tracker._venue_key(a["sporthal"]): 0})
                      for m in (a, b)]
    with_travel = [tracker._with_travel(m, {}) for m in (a, b)]
    assert tracker._detect_team_overlaps(without_travel) == []
    groups = tracker._detect_team_overlaps(with_travel)
    assert bool(groups) is expected
    people = [{**m, "profile_id": 1, "person_name": "Coach"} for m in with_travel]
    assert bool(tracker._detect_person_conflicts(people)) is expected
    if expected:
        assert all(m["overlap_duration"].startswith("15 min") for m in groups[0])
        assert tracker._detect_team_overlaps(with_travel) == groups
        assert "overlap_duration" not in with_travel[0]


def test_cross_midnight_travel_overlap_and_sporthal_unchanged():
    away = tracker._with_travel(match("01/01/2030 22:00", "A", True), {})
    home = tracker._with_travel(match("02/01/2030 01:15", "B"), {})
    assert tracker._detect_team_overlaps([away, home])[0][0]["overlap_duration"].startswith("15 min")
    people = [{**m, "profile_id": 1, "person_name": "Coach"} for m in (away, home)]
    assert len(tracker._detect_person_conflicts(people)["Coach"]) == 1
    assert tracker._detect_sporthal_conflicts([away, home]) == []
    hall = [match("01/01/2030 10:00", str(i)) for i in range(3)]
    before = tracker._detect_sporthal_conflicts([dict(m) for m in hall])
    after = tracker._detect_sporthal_conflicts([tracker._with_travel(m, {}) for m in hall])
    assert [g["severity"] for g in before] == [g["severity"] for g in after] == ["conflict"]


def test_unknown_team_still_participates_in_team_overlap():
    unknown = match("01/01/2030 10:00", "A", True)
    unknown.update(thuisploeg="Other", bezoekersploeg="", ploeg="")
    home = match("01/01/2030 13:15", "B")
    group = tracker._detect_team_overlaps([tracker._with_travel(m, {}) for m in (unknown, home)])
    assert group[0][0]["travel_status"] == "uncertain"
    assert group[0][0]["overlap_duration"].startswith("15 min")


def test_weekday_abbreviations():
    assert [tracker.weekday_nl_filter(f"{d:02d}/01/2030") for d in range(7, 14)] == [
        "MA", "DI", "WO", "DO", "VR", "ZA", "ZO"]
    assert tracker.weekday_nl_filter("") == tracker.weekday_nl_filter(None) == ""


def test_team_schedule_lists_only_the_selected_teams_matches_per_day():
    later = match("01/01/2030 18:00", "A")
    earlier = match("01/01/2030 10:00", "A", True)
    next_day = match("02/01/2030 10:00", "A")
    other_team = match("01/01/2030 13:15", "B")
    rows = [tracker._with_travel(m, {}) for m in (later, earlier, next_day, other_team)]
    days = tracker._team_schedule_days(rows, "A")
    assert [d["datum"] for d in days] == ["01/01/2030", "02/01/2030"]
    assert [(r["reeks"], r["aanvangsuur"]) for r in days[0]["rows"]] == [("A", "10:00"), ("A", "18:00")]
    assert len(days[1]["rows"]) == 1
    assert tracker._team_schedule_days(rows, "Z") == []


@pytest.fixture
def client_db(monkeypatch):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE venue_travel_times (venue_key TEXT PRIMARY KEY, venue_name TEXT NOT NULL,
                                         minutes INTEGER NOT NULL CHECK(minutes BETWEEN 0 AND 1440));
        CREATE TABLE federation_match_cache (id INTEGER PRIMARY KEY, fetched_at TEXT, matches_json TEXT);
        CREATE TABLE seasons (id INTEGER PRIMARY KEY, name TEXT, user_id INTEGER);
        CREATE TABLE club_teams (id INTEGER PRIMARY KEY, name TEXT, short_name TEXT, federation_reeks TEXT);
        CREATE TABLE club_team_players (team_id INTEGER, profile_id INTEGER, season_id INTEGER, roles TEXT);
        CREATE TABLE player_profiles (id INTEGER, first_name TEXT, last_name TEXT);
        INSERT INTO seasons VALUES (1, '2030', 1);
        INSERT INTO club_teams VALUES (1, 'VC Belvoc BELSELE A', 'A', 'A'),
                                      (2, 'VC Belvoc BELSELE B', 'B', 'B');
        INSERT INTO player_profiles VALUES (1, 'Test', 'Coach');
        INSERT INTO club_team_players VALUES (1, 1, 1, 'coach'), (2, 1, 1, 'coach');
    """)
    matches = [match("01/01/2030 10:00", "A", True),
               match("01/01/2030 13:15", "B")]
    matches[1]["thuisploeg"] = matches[1]["ploeg"] = "VC Belvoc BELSELE B"
    db.execute("INSERT INTO federation_match_cache VALUES (1, ?, ?)",
               ("2030-01-01", json.dumps(matches)))
    monkeypatch.setattr(tracker, "get_db", lambda: db)
    monkeypatch.setattr(tracker, "_filter_future_matches", lambda rows: rows)
    user = tracker.User(1, "coordinator@example.test", "coordinator")
    monkeypatch.setattr(tracker.login_manager, "_user_callback", lambda _: user)
    monkeypatch.setitem(tracker.app.config, "TESTING", True)
    monkeypatch.setitem(tracker.app.config, "WTF_CSRF_ENABLED", True)
    with tracker.app.test_client() as client:
        with client.session_transaction() as session:
            session["_user_id"] = "1"
            session["_fresh"] = True
        yield client, db, user
    db.close()


def test_settings_validation_permissions_and_csrf(client_db):
    client, db, user = client_db
    path = "/settings/travel-times"
    assert client.post(path, data={"venue": "Beveren", "minutes": "20", "action": "save"}).status_code == 400
    page = client.get(path)
    assert page.status_code == 200
    assert "Beveren, Sportpark Beveren" in page.get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)).group(1)
    data = {"csrf_token": token, "venue": "Beveren, Sportpark Beveren",
            "minutes": "not-a-number", "action": "save"}
    for invalid in ("not-a-number", "-1", "1441", "1.5", ""):
        data["minutes"] = invalid
        client.post(path, data=data)
        assert db.execute("SELECT COUNT(*) FROM venue_travel_times").fetchone()[0] == 0
    data["minutes"] = "45"
    assert client.post(path, data=data).status_code == 302
    assert db.execute("SELECT minutes FROM venue_travel_times").fetchone()[0] == 45
    page = client.get("/conflicts/teamoverlap?season_id=1&compare_teams=A&compare_teams=B").get_data(as_text=True)
    assert "45 min" in page
    assert "reistijd onbekend" not in page
    user.role = "trainer"
    assert client.get(path).status_code == 403
    assert client.post(path, data=data).status_code == 403
    user.role = "admin"
    data["action"] = "delete"
    assert client.post(path, data=data).status_code == 302
    assert db.execute("SELECT COUNT(*) FROM venue_travel_times").fetchone()[0] == 0
    assert client.post(path, data=data).status_code == 404


def test_team_route_shows_travel_and_missing_estimate_without_conflicts(client_db):
    client, _, _ = client_db
    response = client.get("/conflicts/teamoverlap?season_id=1&compare_teams=A&compare_teams=B")
    page = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "reistijd onbekend" in page
    assert "30 min (standaard)" in page
    assert "15 min" in page
    assert '"travel_minutes": 30' in page
    assert '"bezoekersploeg": "VC Belvoc BELSELE A"' in page and '"thuisploeg": "Other"' in page
    page = client.get("/conflicts/teamoverlap?season_id=1").get_data(as_text=True)
    assert "reistijd onbekend" in page
    assert "Selecteer 1 team" in page
    single = client.get("/conflicts/teamoverlap?season_id=1&compare_teams=A").get_data(as_text=True)
    assert "Alle toekomstige wedstrijden van A" in single
    assert "DI 01/01/2030" in single
    assert "1 wedstrijd" in single
    assert "Overlap</th>" not in single
    assert "VC Belvoc BELSELE B" not in single
    person = client.get("/conflicts/persons?season_id=1").get_data(as_text=True)
    assert "Test Coach" in person
    assert "30 min (standaard)" in person
    assert "15 min" in person
    assert '"thuisploeg": "Other"' in person
