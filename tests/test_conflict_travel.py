import json
import re
import sqlite3
from datetime import datetime, timedelta
from urllib.parse import urlencode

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
        CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE conflict_resolutions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, conflict_key TEXT NOT NULL UNIQUE,
            conflict_type TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
            comment TEXT NOT NULL DEFAULT '', fingerprint TEXT NOT NULL, snapshot_json TEXT NOT NULL,
            updated_by TEXT NOT NULL, updated_at TEXT NOT NULL, season_id INTEGER);
        CREATE TABLE conflict_resolution_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, conflict_key TEXT NOT NULL, old_status TEXT,
            new_status TEXT, comment TEXT NOT NULL DEFAULT '', changed_by TEXT NOT NULL,
            changed_at TEXT NOT NULL);
        INSERT INTO seasons VALUES (1, '2030', 1);
        INSERT INTO club_teams VALUES (1, 'VC Belvoc BELSELE A', 'A', 'A'),
                                      (2, 'VC Belvoc BELSELE B', 'B', 'B');
        INSERT INTO player_profiles VALUES (1, 'Test', 'Coach');
        INSERT INTO club_team_players VALUES (1, 1, 1, 'coach'), (2, 1, 1, 'coach');
    """)
    matches = [match("01/01/2030 10:00", "A", True),
               match("01/01/2030 13:15", "B")]
    matches[1]["thuisploeg"] = matches[1]["ploeg"] = "VC Belvoc BELSELE B"
    matches[0]["nr"], matches[1]["nr"] = "A-0001", "B-0001"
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


def hall_matches(*times):
    return [{**match(f"01/01/2030 {t}", "R" + str(i)), "nr": f"R{i}-0001"} for i, t in enumerate(times)]


def test_match_refs_and_conflict_keys_are_stable():
    assert tracker._match_ref({"nr": "OHP1-0007"}) == "OHP1-0007"
    no_nr = match("01/01/2030 10:00", "A")
    assert tracker._match_ref(no_nr) == tracker._match_ref({**no_nr, "aanvangsuur": "11:00"})
    assert tracker._match_ref(no_nr) != tracker._match_ref({**no_nr, "reeks": "B"})

    rows = hall_matches("10:00", "10:00", "10:00")
    group = tracker._detect_sporthal_conflicts([dict(m) for m in rows])[0]
    conflict = tracker._sporthal_conflict(group)
    assert conflict["key"] == "sporthal|2030-01-01"
    assert tracker._CONFLICT_KEY_RE.match(conflict["key"])
    shuffled = tracker._sporthal_conflict({**group, "matches": list(reversed(group["matches"]))})
    assert shuffled["fingerprint"] == conflict["fingerprint"]
    moved = [dict(m) for m in rows]
    moved[0]["aanvangsuur"] = "10:30"
    assert tracker._conflict_fingerprint(moved) != conflict["fingerprint"]


def test_resolution_workflow(client_db):
    client, db, user = client_db
    path = "/conflicts/persons?season_id=1"
    page = client.get(path).get_data(as_text=True)
    key = re.search(r'name="conflict_key" value="([^"]+)"', page).group(1)
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    assert key.startswith("person|1|")
    form = {"csrf_token": token, "conflict_key": key, "season_id": "1", "view": "persons",
            "status": "ok", "comment": "  Coach rijdt zelf  "}
    post = "/conflicts/resolution"

    user.role = "trainer"
    assert client.post(post, data=form).status_code == 403
    user.role = "coordinator"
    for bad in ({"status": "nope"}, {"conflict_key": "persons;drop"}, {"comment": "x" * 2001}):
        assert client.post(post, data={**form, **bad}).status_code == 400
    assert client.post(post, data={**form, "conflict_key": "person|99|zzz"}).status_code == 302
    assert db.execute("SELECT COUNT(*) FROM conflict_resolutions").fetchone()[0] == 0

    assert client.post(post, data=form).status_code == 302
    row = db.execute("SELECT status, comment, updated_by FROM conflict_resolutions").fetchone()
    assert tuple(row) == ("ok", "Coach rijdt zelf", "coordinator@example.test")
    log = db.execute("SELECT old_status, new_status FROM conflict_resolution_log").fetchall()
    assert [tuple(r) for r in log] == [(None, "ok")]
    client.post(post, data=form)
    assert db.execute("SELECT COUNT(*) FROM conflict_resolution_log").fetchone()[0] == 1

    hidden = client.get(path).get_data(as_text=True)
    assert "Geen conflicten gevonden" in hidden and "(1 verborgen)" in hidden
    assert "Coach rijdt zelf" not in hidden
    shown = client.get(path + "&show_resolved=1").get_data(as_text=True)
    assert "Coach rijdt zelf" in shown and "Gewijzigd sinds beoordeling" not in shown
    user.role = "trainer"
    trainer_view = client.get(path + "&show_resolved=1").get_data(as_text=True)
    assert "Coach rijdt zelf" in trainer_view and 'name="conflict_key"' not in trainer_view
    user.role = "coordinator"

    cache = json.loads(db.execute("SELECT matches_json FROM federation_match_cache").fetchone()[0])
    cache[1]["aanvangsuur"] = "13:20"
    cache[1]["start"] = "01/01/2030 12:20"
    cache[1]["einde"] = "01/01/2030 15:20"
    db.execute("UPDATE federation_match_cache SET matches_json=?", (json.dumps(cache),))
    changed = client.get(path).get_data(as_text=True)
    assert "Gewijzigd sinds beoordeling" in changed and "Coach rijdt zelf" in changed

    cache[1]["aanvangsuur"] = "18:00"
    cache[1]["start"] = "01/01/2030 17:00"
    cache[1]["einde"] = "01/01/2030 20:00"
    db.execute("UPDATE federation_match_cache SET matches_json=?", (json.dumps(cache),))
    gone = client.get(path).get_data(as_text=True)
    assert "Geen conflicten gevonden" in gone and "Verdwenen / opgelost" in gone
    delete = {**form, "action": "delete"}
    assert client.post(post, data=delete).status_code == 302
    assert db.execute("SELECT COUNT(*) FROM conflict_resolutions").fetchone()[0] == 0
    assert db.execute("SELECT new_status FROM conflict_resolution_log ORDER BY id DESC").fetchone()[0] is None
    assert client.post(post, data=delete).status_code == 404


def test_roster_team_overlap_and_optional_player_persons(client_db):
    client, db, _ = client_db
    db.executescript("""
        INSERT INTO player_profiles VALUES (2, 'Shared', 'Player');
        INSERT INTO club_team_players VALUES (1, 2, 1, 'player'), (2, 2, 1, 'player');
    """)
    teams = client.get("/conflicts/teamoverlap?season_id=1").get_data(as_text=True)
    assert "1 gedeelde speler" in teams and "Shared Player" in teams
    assert '<select name="team"' not in teams and 'class="ms-select"' in teams
    assert '<option value="1" selected>2030</option>' in teams
    by_team = client.get("/conflicts/teamoverlap?season_id=1&team=B").get_data(as_text=True)
    assert "1 gedeelde speler" in by_team and "Alle teams tonen" in by_team
    assert re.search(r'name="team" value="B"\s+checked', by_team)
    assert not re.search(r'name="team" value="A"\s+checked', by_team)
    both = client.get("/conflicts/teamoverlap?season_id=1&team=A&team=B").get_data(as_text=True)
    assert "Alle teams tonen" not in both and "1 gedeelde speler" in both
    unknown = client.get("/conflicts/teamoverlap?season_id=1&team=ZZZ").get_data(as_text=True)
    assert "1 gedeelde speler" in unknown and "Alle teams tonen" not in unknown
    team_key = re.search(r'name="conflict_key" value="(team\|[^"]+)"', teams).group(1)

    persons = client.get("/conflicts/persons?season_id=1").get_data(as_text=True)
    assert "Test Coach" in persons and "Shared Player" not in persons
    assert "Toon ook spelers" in persons
    expanded = client.get("/conflicts/persons?season_id=1&include_players=1").get_data(as_text=True)
    assert "Shared Player" in expanded and "Alleen trainers tonen" in expanded
    player_key = re.search(r'name="conflict_key" value="(player\|2\|[^"]+)"', expanded).group(1)

    token = re.search(r'name="csrf_token" value="([^"]+)"', teams).group(1)
    base = {"csrf_token": token, "season_id": "1", "status": "no_action", "comment": "JU19 speelt niet mee"}
    post = "/conflicts/resolution"
    assert client.post(post, data={**base, "conflict_key": team_key, "view": "teamoverlap"}).status_code == 302
    assert client.post(post, data={**base, "conflict_key": player_key, "view": "persons",
                                   "include_players": "1"}).status_code == 302
    types = {r[0]: r[1] for r in db.execute("SELECT conflict_key, conflict_type FROM conflict_resolutions")}
    assert types == {team_key: "teamoverlap", player_key: "player_persons"}
    # A saved player conflict stays updatable without the toggle and is not listed as vanished there
    assert client.post(post, data={**base, "conflict_key": player_key, "view": "persons"}).status_code == 302

    assert "Geen overlap gevonden tussen teams" in client.get("/conflicts/teamoverlap?season_id=1").get_data(as_text=True)
    assert "Verdwenen / opgelost" not in client.get("/conflicts/persons?season_id=1").get_data(as_text=True)
    db.execute("INSERT INTO seasons VALUES (2, '2031', 1)")
    other_season = client.get("/conflicts/teamoverlap?season_id=2").get_data(as_text=True)
    assert "Verdwenen / opgelost" not in other_season


def move_settings(**overrides):
    return {**tracker.MOVE_SETTINGS_DEFAULTS, "weekdays": [], "max_days": 0, **overrides}


def test_candidate_kickoffs_respect_weekdays_notice_and_blocked_dates():
    original = match("06/03/2030 10:00", "A")
    settings = move_settings(max_days=3, weekdays=[5, 6], min_lead_days=0,
                             earliest="10:00", latest="11:00", blocked_dates=["2030-03-09"])
    today = datetime(2030, 3, 1).date()
    found = {k.strftime("%d/%m %H:%M") for k in tracker._candidate_kickoffs(original, settings, today)}
    assert found == {"06/03 10:30", "06/03 11:00", "03/03 10:00", "03/03 10:30", "03/03 11:00"}
    notice = {**settings, "min_lead_days": 30, "weekdays": [5]}
    assert {k.day for k in tracker._candidate_kickoffs(original, notice, today)} == {6}
    assert {k.day for k in tracker._candidate_kickoffs(
        original, {**settings, "latest_date": "2030-03-02"}, today)} == {6}


def test_move_suggestions_only_move_home_matches_and_flag_side_effects():
    away = match("01/01/2030 10:00", "A", True)
    home = match("01/01/2030 13:15", "B")
    late_home = match("01/01/2030 16:30", "C")
    future = [tracker._with_travel(m, {}) for m in (away, home, late_home)]
    schedule_ctx = {
        "estimates": {}, "season_reeks": {"A", "B", "C"},
        "players_by_reeks": {"A": {1}, "B": {1}, "C": {1}},
        "names": {1: "Shared Player"}, "people": ({}, {}),
    }
    detected = tracker._detect_schedule([dict(m) for m in future], schedule_ctx)
    target = next(c for c in tracker._conflicts_from_detected(detected)
                  if {m["reeks"] for m in c["matches"]} == {"A", "B"})

    results = tracker._move_suggestions(future, schedule_ctx, target, move_settings(),
                                        datetime(2030, 1, 1).date())
    by_reeks = {r["match"]["reeks"]: r for r in results}
    assert by_reeks["A"]["movable"] is False and by_reeks["A"]["clean"] == []
    options = by_reeks["B"]["other"]
    assert (options[0]["status"], options[0]["datum"], options[0]["aanvangsuur"]) == ("fixed", "01/01/2030", "13:30")
    assert options[0]["shift_minutes"] == 15 and options[0]["shift_days"] == 0
    assert options[0]["paired_with"] == []
    assert "13:30" in options[0]["message"] and "01/01/2030" in options[0]["message"]
    assert all(not o["introduced"] and o["aanvangsuur"] != "13:15" for o in options)
    risky = by_reeks["B"]["with_side_effects"]
    assert risky and all(o["introduced"] for o in risky)
    assert not any(match_ref == "13:15" for match_ref in (o["aanvangsuur"] for o in options + risky))


def hall_schedule_ctx():
    return {"estimates": {}, "season_reeks": set(), "players_by_reeks": {}, "names": {}, "people": ({}, {})}


def test_move_suggestions_prefer_slots_alongside_another_home_match():
    future = [tracker._with_travel(m, {}) for m in hall_matches("10:00", "10:00", "10:00", "14:15")]
    ctx = hall_schedule_ctx()
    detected = tracker._detect_schedule([dict(m) for m in future], ctx)
    target = tracker._conflicts_from_detected(detected)[0]
    assert target["type"] == "sporthal" and {m["reeks"] for m in target["matches"]} == {"R0", "R1", "R2"}

    results = tracker._move_suggestions(future, ctx, target, move_settings(), datetime(2030, 1, 1).date())
    r0 = next(r for r in results if r["match"]["reeks"] == "R0")
    paired = {o["aanvangsuur"]: o for o in r0["clean"]}
    # Off-grid kickoff of the other home match is tried; 3 concurrent matches are never proposed
    assert "14:15" in paired and "13:00" in paired
    assert all(o["aanvangsuur"] >= "13:00" for o in r0["clean"])
    assert paired["14:15"]["paired_with"][0]["reeks"] == "R3"
    assert all(o["paired_with"] for o in r0["clean"])
    # An otherwise empty hall slot is only offered as an 'other' option
    assert r0["other"][0]["aanvangsuur"] == "17:30" and r0["other"][0]["paired_with"] == []
    preview = paired["14:15"]["preview"]
    assert len(preview) == 4 and sum(1 for x in preview if x["ghost"]) == 1


def test_weekend_schedules_cover_saturday_and_sunday_of_home_hall_only():
    sat = [{**match("05/01/2030 10:00", f"R{i}"), "nr": f"R{i}-1"} for i in range(3)]
    sun = {**match("06/01/2030 11:00", "R3"), "nr": "R3-1"}
    next_week = {**match("12/01/2030 11:00", "R4"), "nr": "R4-1"}
    away = {**match("05/01/2030 14:00", "R5", True), "nr": "R5-1"}
    weekday = [{**match("01/01/2030 10:00", f"W{i}"), "nr": f"W{i}-1"} for i in range(3)]
    future = sat + [sun, next_week, away] + weekday
    groups = tracker._detect_sporthal_conflicts([dict(m) for m in future])
    by_day = {g["matches"][0]["datum"]: tracker._sporthal_conflict(g) for g in groups}

    weekend, = tracker._weekend_schedules(future, by_day["05/01/2030"])
    assert [d["datum"] for d in weekend["days"]] == ["05/01/2030", "06/01/2030"]
    saturday, sunday = weekend["days"]
    assert [x["reeks"] for x in saturday["matches"]] == ["R0", "R1", "R2"]
    assert all(x["highlight"] for x in saturday["matches"])
    assert [(x["reeks"], x["highlight"]) for x in sunday["matches"]] == [("R3", False)]

    weekday_schedule, = tracker._weekend_schedules(future, by_day["01/01/2030"])
    assert [d["datum"] for d in weekday_schedule["days"]] == ["01/01/2030"]


def test_player_conflict_targets_are_evaluated_with_players():
    away = match("01/01/2030 10:00", "A", True)
    home = match("01/01/2030 13:15", "B")
    home["thuisploeg"] = home["ploeg"] = "VC Belvoc BELSELE B"
    future = [tracker._with_travel(m, {}) for m in (away, home)]
    people = ({("vc belvoc belsele a", "A"): 1, ("vc belvoc belsele b", "B"): 2},
              {7: {"name": "Pool Player", "teams": {1: "speler", 2: "speler"}, "is_coach": False}})
    schedule_ctx = {"estimates": {}, "season_reeks": {"A", "B"}, "players_by_reeks": {},
                    "names": {}, "people": people}
    detected = tracker._detect_schedule([dict(m) for m in future], schedule_ctx, include_players=True)
    target = tracker._person_conflict("Pool Player", detected["person_conflicts"]["Pool Player"][0])
    assert target["type"] == "player_persons"
    results = tracker._move_suggestions(future, schedule_ctx, target, move_settings(), datetime(2030, 1, 1).date())
    times = [o["aanvangsuur"] for r in results for o in r["clean"] + r["other"]]
    assert "13:30" in times and "13:00" not in times


def test_move_settings_validation_and_suggestions_route(client_db):
    client, db, user = client_db
    page = client.get("/settings/move-suggestions")
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)).group(1)
    form = {"csrf_token": token, "earliest": "10:00", "latest": "19:00", "max_days": "7",
            "min_lead_days": "10", "latest_date": "2030-06-30", "weekdays": ["5", "6"],
            "blocked_dates": "2030-01-05 Nieuwjaarsreceptie\n\n2030-01-06"}
    for bad in ({"earliest": "20:00"}, {"max_days": "-1"}, {"latest_date": "30/06/2030"},
                {"blocked_dates": "morgen"}, {"earliest": "xx"}):
        client.post("/settings/move-suggestions", data={**form, **bad})
        assert db.execute("SELECT COUNT(*) FROM app_settings").fetchone()[0] == 0
    assert client.post("/settings/move-suggestions", data=form).status_code == 302
    saved = tracker._load_move_settings(db)
    assert (saved["earliest"], saved["max_days"], saved["weekdays"]) == ("10:00", 7, [5, 6])
    assert saved["blocked_dates"] == ["2030-01-05", "2030-01-06"]

    persons = client.get("/conflicts/persons?season_id=1").get_data(as_text=True)
    assert "Verplaatsingsopties" in persons
    key = re.search(r'name="conflict_key" value="([^"]+)"', persons).group(1)
    result = client.get("/conflicts/suggestions", query_string={"key": key, "season_id": 1, "view": "persons"})
    url = "/conflicts/suggestions?" + urlencode({"key": key, "season_id": 1, "view": "persons"})
    body = result.get_data(as_text=True)
    assert result.status_code == 200
    assert "Uitwedstrijd of wedstrijd buiten de eigen sporthal" in body and "Concept bericht" in body
    assert "Weekendprogramma thuishal" in body and "Naast een andere thuiswedstrijd" in body
    assert client.get("/conflicts/suggestions?key=bad").status_code == 400
    assert client.get("/conflicts/suggestions?key=person|99|zzz&season_id=1").status_code == 404
    user.role = "trainer"
    assert client.get(url).status_code == 403
    assert client.get("/settings/move-suggestions").status_code == 403
    assert "Verplaatsingsopties" not in client.get("/conflicts/persons?season_id=1").get_data(as_text=True)
