import os
import sys
import sqlite3
import csv
import io
import re
import math
import json
import hashlib
import unicodedata
import requests
import xml.etree.ElementTree as ET
import markdown_it
from datetime import datetime, timedelta, UTC
from itertools import combinations
from flask import Flask, render_template, request, redirect, url_for, jsonify, make_response, g, flash, session, abort
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import CSRFProtect
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-insecure-key-change-in-production")
app.config["WTF_CSRF_SECRET_KEY"] = os.environ.get("WTF_CSRF_SECRET_KEY", app.secret_key)
DATABASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stats.db")

csrf = CSRFProtect(app)
login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message = "Please log in to access this page."

@app.template_filter("from_json")
def from_json_filter(value):
    if not value:
        return []
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return []

@app.template_filter("weekday_nl")
def weekday_nl_filter(value):
    """Two-letter Dutch weekday abbreviation for a dd/mm/YYYY date string ('' if unparsable)."""
    try:
        return ("MA", "DI", "WO", "DO", "VR", "ZA", "ZO")[datetime.strptime(value, "%d/%m/%Y").weekday()]
    except (TypeError, ValueError):
        return ''

@app.template_filter("fmt_date")
def fmt_date_filter(value):
    if not value:
        return ''
    parts = str(value)[:10].split('-')
    if len(parts) == 3:
        return f"{parts[2]}/{parts[1]}/{parts[0]}"
    return str(value)[:10]

@app.template_filter("fmt_datetime")
def fmt_datetime_filter(value):
    if not value:
        return ''
    s = str(value)
    date_part = s[:10]
    time_part = s[11:16] if len(s) > 10 else ''
    parts = date_part.split('-')
    if len(parts) == 3:
        result = f"{parts[2]}/{parts[1]}/{parts[0]}"
        return f"{result} {time_part}" if time_part else result
    return s[:16] if time_part else date_part

@app.context_processor
def inject_helpers():
    return dict(can_view_all=can_view_all, is_admin=is_admin,
                is_kit_manager=is_kit_manager, can_manage_kit=can_manage_kit)

limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=[],
    storage_uri="memory://",
)


class User(UserMixin):
    def __init__(self, id, email, role='trainer', profile_id=None):
        self.id = id
        self.email = email
        self.role = role
        self.profile_id = profile_id


@login_manager.user_loader
def load_user(user_id):
    db_conn = sqlite3.connect(DATABASE)
    db_conn.row_factory = sqlite3.Row
    row = db_conn.execute("SELECT id, email, role, profile_id FROM users WHERE id=?", (int(user_id),)).fetchone()
    db_conn.close()
    return User(row["id"], row["email"], row["role"], row["profile_id"]) if row else None


def can_view_all():
    """True for coordinator and admin — they see every user's data."""
    return current_user.is_authenticated and current_user.role in ('coordinator', 'admin')


def is_admin():
    return current_user.is_authenticated and current_user.role == 'admin'


def is_kit_manager():
    return current_user.is_authenticated and current_user.role == 'kit_manager'


def can_manage_kit():
    return current_user.is_authenticated and current_user.role in ('kit_manager', 'coordinator', 'admin')


def _current_team_id_for_profile(db, profile_id):
    """Return the club team a player profile currently belongs to, season-aware.
    Prefers the row with the highest season_id (most recent season); falls back
    to legacy season_id-less rows only if no dated rows exist."""
    row = db.execute(
        "SELECT team_id FROM club_team_players WHERE profile_id=? "
        "ORDER BY (season_id IS NULL) ASC, season_id DESC LIMIT 1",
        (profile_id,)
    ).fetchone()
    return row["team_id"] if row else None


def _uid_cond():
    """Return (sql AND fragment, params) scoping queries to the current user.
    Returns ('', []) for coordinator/admin roles who see all data."""
    if can_view_all():
        return "", []
    return " AND user_id=?", [current_user.id]

def _team_cond(alias=""):
    """Return (sql AND fragment, params) scoping club_teams queries to trainer's assigned teams.
    A trainer has access to a team if they appear in club_team_trainers OR their linked
    player_profile has a non-player role in club_team_players for that team.
    Pass the club_teams table alias (e.g. "ct") when the query joins other tables with an
    `id` column, otherwise the unqualified `id` is ambiguous.
    Returns ('', []) for coordinator/admin roles who see all teams."""
    if can_view_all():
        return "", []
    uid = current_user.id
    col = f"{alias}.id" if alias else "id"
    profile_id = getattr(current_user, "profile_id", None)
    if profile_id:
        return (
            f" AND {col} IN ("
            "SELECT team_id FROM club_team_trainers WHERE user_id=?"
            " UNION "
            "SELECT team_id FROM club_team_players "
            "WHERE profile_id=? AND roles IS NOT NULL AND roles!='' AND roles NOT LIKE '%player%'"
            ")",
            [uid, profile_id],
        )
    return f" AND {col} IN (SELECT team_id FROM club_team_trainers WHERE user_id=?)", [uid]

def _collect_profile_ids(form_values):
    """Deduplicate a list of player_profile_id form values.
    Returns a list of unique integer IDs, preserving first-occurrence order."""
    seen = set()
    result = []
    for pid_str in form_values:
        pid_str = pid_str.strip()
        if not pid_str:
            continue
        pid = int(pid_str)
        if pid in seen:
            continue
        seen.add(pid)
        result.append(pid)
    return result

def _resolve_profile_id(first, last):
    """Return profile_id matching normalized full name (first+" "+last), or None."""
    norm = (first + " " + last).strip().lower()
    if not norm:
        return None
    db = get_db()
    row = db.execute(
        "SELECT id FROM player_profiles "
        "WHERE lower(first_name) || ' ' || lower(last_name) = ?",
        (norm,)
    ).fetchone()
    return row["id"] if row else None

def _save_profile(form, profile_id=None):
    """Parse roster form data and INSERT (profile_id=None) or UPDATE player_profiles.
    Returns the saved profile's id, or None if the row was not found on UPDATE."""
    first         = form.get("first_name", "").strip()
    last          = form.get("last_name", "").strip()
    dob           = form.get("date_of_birth", "").strip() or None
    number        = form.get("number", "").strip() or None
    status        = form.get("status", "active").strip()
    if status not in ("active", "prospect", "trial", "unknown", "inactive"):
        status = "active"
    positions     = form.get("positions", "").strip() or None
    tags_raw      = form.get("tags", "").strip()
    tags          = json.dumps([t.strip() for t in tags_raw.split(",") if t.strip()]) if tags_raw else None
    notes         = form.get("notes", "").strip() or None
    federation_id = form.get("federation_id", "").strip() or None
    is_staff      = 1 if form.get("is_staff") else 0
    now = datetime.now(UTC).isoformat()
    db  = get_db()
    if profile_id is None:
        cur = db.execute(
            "INSERT INTO player_profiles "
            "(first_name, last_name, date_of_birth, number, status, positions, tags, notes, "
            " federation_id, is_staff, created_by, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (first, last, dob, number, status, positions, tags, notes,
             federation_id, is_staff, current_user.id, now, now)
        )
        db.commit()
        return cur.lastrowid
    cur = db.execute(
        "UPDATE player_profiles "
        "SET first_name=?, last_name=?, date_of_birth=?, number=?, "
        "    status=?, positions=?, tags=?, notes=?, federation_id=?, is_staff=?, updated_at=? "
        "WHERE id=?",
        (first, last, dob, number, status, positions, tags, notes,
         federation_id, is_staff, now, profile_id)
    )
    db.commit()
    return profile_id if cur.rowcount else None

# ── DB helpers ───────────────────────────────────────────────────────────────

def get_db():
    db = getattr(g, "_database", None)
    if db is None:
        db = g._database = sqlite3.connect(DATABASE)
        db.row_factory = sqlite3.Row
    return db

@app.teardown_appcontext
def close_connection(exception):
    db = getattr(g, "_database", None)
    if db is not None:
        db.close()

def init_db():
    db = sqlite3.connect(DATABASE)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            email         TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            created_at    TEXT NOT NULL,
            role          TEXT NOT NULL DEFAULT 'trainer',
            profile_id    INTEGER REFERENCES player_profiles(id)
        );

        CREATE TABLE IF NOT EXISTS games (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER REFERENCES users(id),
            season      TEXT NOT NULL DEFAULT '',
            team_name   TEXT NOT NULL,
            opponent    TEXT NOT NULL,
            played_at   TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS players (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id    INTEGER NOT NULL REFERENCES games(id),
            name       TEXT NOT NULL,
            number     TEXT,
            profile_id INTEGER REFERENCES player_profiles(id)
        );

        CREATE TABLE IF NOT EXISTS sets (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id    INTEGER NOT NULL REFERENCES games(id),
            set_number INTEGER NOT NULL,
            set_type   TEXT NOT NULL DEFAULT 'main',
            finished   INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS events (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id    INTEGER NOT NULL REFERENCES games(id),
            set_id     INTEGER REFERENCES sets(id),
            player_id  INTEGER REFERENCES players(id),
            stat       TEXT NOT NULL,
            result     TEXT NOT NULL,
            ts         TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS seasons (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER REFERENCES users(id),
            name    TEXT NOT NULL,
            UNIQUE(user_id, name)
        );

        CREATE TABLE IF NOT EXISTS club_teams (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER REFERENCES users(id),
            name    TEXT NOT NULL,
            UNIQUE(name)
        );

        CREATE TABLE IF NOT EXISTS club_team_players (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            team_id    INTEGER NOT NULL REFERENCES club_teams(id),
            name       TEXT NOT NULL,
            number     TEXT,
            profile_id INTEGER REFERENCES player_profiles(id)
        );

        CREATE TABLE IF NOT EXISTS player_profiles (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            first_name    TEXT NOT NULL,
            last_name     TEXT NOT NULL,
            date_of_birth TEXT,
            number        TEXT,
            status        TEXT NOT NULL DEFAULT 'active',
            positions     TEXT,
            tags          TEXT,
            notes         TEXT,
            created_by    INTEGER REFERENCES users(id),
            created_at    TEXT NOT NULL,
            updated_at    TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS player_remarks (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            player_id   INTEGER NOT NULL REFERENCES player_profiles(id),
            remark_type TEXT NOT NULL,
            content     TEXT NOT NULL,
            due_date    TEXT,
            is_private  INTEGER NOT NULL DEFAULT 0,
            created_by  INTEGER REFERENCES users(id),
            created_at  TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS training_groups (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT NOT NULL UNIQUE,
            description TEXT,
            created_by  INTEGER REFERENCES users(id),
            created_at  TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS training_group_players (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id  INTEGER NOT NULL REFERENCES training_groups(id),
            player_id INTEGER NOT NULL REFERENCES player_profiles(id),
            UNIQUE(group_id, player_id)
        );

        CREATE TABLE IF NOT EXISTS club_team_trainers (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            team_id INTEGER NOT NULL REFERENCES club_teams(id),
            user_id INTEGER NOT NULL REFERENCES users(id),
            UNIQUE(team_id, user_id)
        );

        CREATE TABLE IF NOT EXISTS kit_items (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            model         TEXT NOT NULL,
            type          TEXT NOT NULL,
            size          TEXT NOT NULL,
            number        TEXT,
            name_printed  TEXT,
            status        TEXT NOT NULL DEFAULT 'in stock',
            state         TEXT NOT NULL DEFAULT 'new',
            store         TEXT,
            profile_id    INTEGER REFERENCES player_profiles(id),
            team_id       INTEGER REFERENCES club_teams(id),
            date_added    TEXT,
            date_removed  TEXT,
            is_deleted    INTEGER NOT NULL DEFAULT 0,
            created_by    INTEGER REFERENCES users(id),
            created_at    TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS kit_log (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id    INTEGER NOT NULL REFERENCES kit_items(id),
            action     TEXT NOT NULL,
            profile_id INTEGER REFERENCES player_profiles(id),
            team_id    INTEGER REFERENCES club_teams(id),
            note       TEXT,
            created_by INTEGER REFERENCES users(id),
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS player_capability_scores (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            player_id  INTEGER NOT NULL REFERENCES player_profiles(id),
            capability TEXT NOT NULL,
            score      INTEGER NOT NULL CHECK(score BETWEEN 20 AND 80 AND score % 5 = 0),
            created_by INTEGER REFERENCES users(id),
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS position_capability_weights (
            position   TEXT NOT NULL,
            capability TEXT NOT NULL,
            weight     REAL NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            updated_by INTEGER REFERENCES users(id),
            PRIMARY KEY (position, capability)
        );

        CREATE TABLE IF NOT EXISTS club_team_captain_order (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            team_id    INTEGER NOT NULL REFERENCES club_teams(id),
            profile_id INTEGER NOT NULL REFERENCES player_profiles(id),
            sort_order INTEGER NOT NULL,
            updated_at TEXT NOT NULL,
            updated_by INTEGER REFERENCES users(id),
            UNIQUE(team_id, profile_id)
        );

        CREATE TABLE IF NOT EXISTS club_team_captain_configured (
            team_id INTEGER PRIMARY KEY REFERENCES club_teams(id)
        );

        CREATE TABLE IF NOT EXISTS capabilities (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            key        TEXT NOT NULL UNIQUE,
            label_nl   TEXT NOT NULL,
            category   TEXT NOT NULL CHECK(category IN ('technical','personality')),
            sort_order INTEGER NOT NULL DEFAULT 0,
            is_active  INTEGER NOT NULL DEFAULT 1,
            created_by INTEGER REFERENCES users(id),
            created_at TEXT NOT NULL,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS team_capability_reports (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            team_id     INTEGER NOT NULL REFERENCES club_teams(id),
            title       TEXT NOT NULL,
            report_date TEXT NOT NULL,
            content_md  TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            created_by  INTEGER REFERENCES users(id),
            updated_at  TEXT
        );
    """)
    db.commit()
    db.close()

def migrate_db():
    """Non-destructive migrations for existing databases."""
    db = sqlite3.connect(DATABASE)
    for sql in [
        "ALTER TABLE games ADD COLUMN season TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE events ADD COLUMN set_id INTEGER REFERENCES sets(id)",
        """
        CREATE TABLE IF NOT EXISTS sets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id INTEGER NOT NULL REFERENCES games(id),
            set_number INTEGER NOT NULL,
            set_type TEXT NOT NULL DEFAULT 'main',
            finished INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )""",
        "CREATE TABLE IF NOT EXISTS seasons (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE)",
        "CREATE TABLE IF NOT EXISTS club_teams (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE)",
        """CREATE TABLE IF NOT EXISTS club_team_players (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            team_id INTEGER NOT NULL REFERENCES club_teams(id),
            name TEXT NOT NULL,
            number TEXT
        )""",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_seasons_null_user ON seasons(name) WHERE user_id IS NULL",
        "INSERT OR IGNORE INTO seasons (name) SELECT DISTINCT season FROM games WHERE season != '' AND season NOT IN (SELECT name FROM seasons)",
        # user accounts
        "CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, created_at TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'trainer')",
        "ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'trainer'",
        "ALTER TABLE games ADD COLUMN user_id INTEGER REFERENCES users(id)",
        # player profiles and scouting tables
        """CREATE TABLE IF NOT EXISTS player_profiles (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            first_name    TEXT NOT NULL,
            last_name     TEXT NOT NULL,
            date_of_birth TEXT,
            number        TEXT,
            status        TEXT NOT NULL DEFAULT 'active',
            positions     TEXT,
            tags          TEXT,
            notes         TEXT,
            created_by    INTEGER REFERENCES users(id),
            created_at    TEXT NOT NULL,
            updated_at    TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS player_remarks (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            player_id   INTEGER NOT NULL REFERENCES player_profiles(id),
            remark_type TEXT NOT NULL,
            content     TEXT NOT NULL,
            due_date    TEXT,
            is_private  INTEGER NOT NULL DEFAULT 0,
            created_by  INTEGER REFERENCES users(id),
            created_at  TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS training_groups (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT NOT NULL UNIQUE,
            description TEXT,
            created_by  INTEGER REFERENCES users(id),
            created_at  TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS training_group_players (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id  INTEGER NOT NULL REFERENCES training_groups(id),
            player_id INTEGER NOT NULL REFERENCES player_profiles(id),
            UNIQUE(group_id, player_id)
        )""",
        """CREATE TABLE IF NOT EXISTS club_team_trainers (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            team_id INTEGER NOT NULL REFERENCES club_teams(id),
            user_id INTEGER NOT NULL REFERENCES users(id),
            UNIQUE(team_id, user_id)
        )""",
        "ALTER TABLE players ADD COLUMN profile_id INTEGER REFERENCES player_profiles(id)",
        "ALTER TABLE club_team_players ADD COLUMN profile_id INTEGER REFERENCES player_profiles(id)",
        "ALTER TABLE users ADD COLUMN profile_id INTEGER REFERENCES player_profiles(id)",
        "ALTER TABLE player_profiles ADD COLUMN federation_id TEXT",
        "ALTER TABLE club_teams ADD COLUMN division TEXT",
        "ALTER TABLE club_teams ADD COLUMN short_name TEXT",
        "ALTER TABLE club_team_players ADD COLUMN season_id INTEGER REFERENCES seasons(id)",
        "DROP INDEX IF EXISTS uq_club_team_players_profile",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_ctp_season ON club_team_players(team_id, season_id, profile_id) WHERE profile_id IS NOT NULL AND season_id IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_ctp_legacy ON club_team_players(team_id, profile_id) WHERE profile_id IS NOT NULL AND season_id IS NULL",
        "ALTER TABLE club_team_players ADD COLUMN roles TEXT",
        "ALTER TABLE player_profiles ADD COLUMN is_staff INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE games ADD COLUMN club_team_id INTEGER REFERENCES club_teams(id)",
        """CREATE TABLE IF NOT EXISTS club_team_season_info (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            team_id   INTEGER NOT NULL REFERENCES club_teams(id),
            season_id INTEGER NOT NULL REFERENCES seasons(id),
            short_name TEXT,
            division   TEXT,
            UNIQUE(team_id, season_id)
        )""",
        """CREATE TABLE IF NOT EXISTS kit_items (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            model         TEXT NOT NULL DEFAULT '',
            type          TEXT NOT NULL DEFAULT '',
            size          TEXT NOT NULL DEFAULT '',
            number        TEXT,
            name_printed  TEXT,
            status        TEXT NOT NULL DEFAULT 'in stock',
            state         TEXT NOT NULL DEFAULT 'new',
            store         TEXT,
            profile_id    INTEGER REFERENCES player_profiles(id),
            team_id       INTEGER REFERENCES club_teams(id),
            date_added    TEXT,
            date_removed  TEXT,
            is_deleted    INTEGER NOT NULL DEFAULT 0,
            created_by    INTEGER REFERENCES users(id),
            created_at    TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS kit_log (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id    INTEGER NOT NULL REFERENCES kit_items(id),
            action     TEXT NOT NULL,
            profile_id INTEGER REFERENCES player_profiles(id),
            team_id    INTEGER REFERENCES club_teams(id),
            note       TEXT,
            created_by INTEGER REFERENCES users(id),
            created_at TEXT NOT NULL
        )""",
        "ALTER TABLE club_teams ADD COLUMN federation_reeks TEXT",
        """CREATE TABLE IF NOT EXISTS federation_match_cache (
            id           INTEGER PRIMARY KEY CHECK(id=1),
            fetched_at   TEXT NOT NULL,
            matches_json TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS venue_travel_times (
            venue_key TEXT PRIMARY KEY,
            venue_name TEXT NOT NULL,
            minutes INTEGER NOT NULL CHECK(minutes BETWEEN 0 AND 1440)
        )""",
        """CREATE TABLE IF NOT EXISTS conflict_resolutions (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            conflict_key  TEXT NOT NULL UNIQUE,
            conflict_type TEXT NOT NULL,
            status        TEXT NOT NULL DEFAULT 'open',
            comment       TEXT NOT NULL DEFAULT '',
            fingerprint   TEXT NOT NULL,
            snapshot_json TEXT NOT NULL,
            updated_by    TEXT NOT NULL,
            updated_at    TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS conflict_resolution_log (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            conflict_key TEXT NOT NULL,
            old_status   TEXT,
            new_status   TEXT,
            comment      TEXT NOT NULL DEFAULT '',
            changed_by   TEXT NOT NULL,
            changed_at   TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_conflict_log_key ON conflict_resolution_log(conflict_key)",
        "ALTER TABLE conflict_resolutions ADD COLUMN season_id INTEGER",
        "CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        # Backfill kit_items.team_id with the season-aware current team for the
        # assigned profile (fixes stale team_id from the old non-season-aware lookup)
        """UPDATE kit_items SET team_id = (
            SELECT ctp.team_id FROM club_team_players ctp
            WHERE ctp.profile_id = kit_items.profile_id
            ORDER BY (ctp.season_id IS NULL) ASC, ctp.season_id DESC LIMIT 1
        ) WHERE profile_id IS NOT NULL""",
        # player capability scoring + position ranking
        """CREATE TABLE IF NOT EXISTS player_capability_scores (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            player_id  INTEGER NOT NULL REFERENCES player_profiles(id),
            capability TEXT NOT NULL,
            score      INTEGER NOT NULL CHECK(score BETWEEN 20 AND 80 AND score % 5 = 0),
            created_by INTEGER REFERENCES users(id),
            created_at TEXT NOT NULL
        )""",
        # 'coach' = rater-averaged staff assessment; 'self' = player's own perception (single latest value)
        "ALTER TABLE player_capability_scores ADD COLUMN source TEXT NOT NULL DEFAULT 'coach'",
        """CREATE TABLE IF NOT EXISTS position_capability_weights (
            position   TEXT NOT NULL,
            capability TEXT NOT NULL,
            weight     REAL NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            updated_by INTEGER REFERENCES users(id),
            PRIMARY KEY (position, capability)
        )""",
        """CREATE TABLE IF NOT EXISTS club_team_captain_order (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            team_id    INTEGER NOT NULL REFERENCES club_teams(id),
            profile_id INTEGER NOT NULL REFERENCES player_profiles(id),
            sort_order INTEGER NOT NULL,
            updated_at TEXT NOT NULL,
            updated_by INTEGER REFERENCES users(id),
            UNIQUE(team_id, profile_id)
        )""",
        """CREATE TABLE IF NOT EXISTS club_team_captain_configured (
            team_id INTEGER PRIMARY KEY REFERENCES club_teams(id)
        )""",
        """CREATE TABLE IF NOT EXISTS capabilities (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            key        TEXT NOT NULL UNIQUE,
            label_nl   TEXT NOT NULL,
            category   TEXT NOT NULL CHECK(category IN ('technical','personality')),
            sort_order INTEGER NOT NULL DEFAULT 0,
            is_active  INTEGER NOT NULL DEFAULT 1,
            created_by INTEGER REFERENCES users(id),
            created_at TEXT NOT NULL,
            updated_at TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS team_capability_reports (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            team_id     INTEGER NOT NULL REFERENCES club_teams(id),
            title       TEXT NOT NULL,
            report_date TEXT NOT NULL,
            content_md  TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            created_by  INTEGER REFERENCES users(id),
            updated_at  TEXT
        )""",
    ]:
        try:
            db.execute(sql)
            db.commit()
        except Exception as exc:
            msg = str(exc).lower()
            if "duplicate column" not in msg and "already exists" not in msg:
                print(f"migrate_db warning: {exc}", file=sys.stderr)

    # 20-80 scouting scale migration: old 0-5 CHECK detected -> table (and its
    # history) is wiped intentionally, this scale is not backwards-compatible
    pcs_sql_row = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='player_capability_scores'"
    ).fetchone()
    if pcs_sql_row and "BETWEEN 0 AND 5" in (pcs_sql_row[0] or ""):
        try:
            db.execute("DROP TABLE player_capability_scores")
            db.execute("""CREATE TABLE player_capability_scores (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                player_id  INTEGER NOT NULL REFERENCES player_profiles(id),
                capability TEXT NOT NULL,
                score      INTEGER NOT NULL CHECK(score BETWEEN 20 AND 80 AND score % 5 = 0),
                created_by INTEGER REFERENCES users(id),
                created_at TEXT NOT NULL,
                source     TEXT NOT NULL DEFAULT 'coach'
            )""")
            db.commit()
        except Exception as exc:
            print(f"migrate_db player_capability_scores 20-80 scale migration: {exc}", file=sys.stderr)

    # Ensure whiskeyjack.fc@gmail.com is admin
    try:
        db.execute("UPDATE users SET role='admin' WHERE email='whiskeyjack.fc@gmail.com'")
        db.commit()
    except Exception:
        pass

    # Rename legacy 'alumni' status to 'unknown'
    try:
        db.execute("UPDATE player_profiles SET status='unknown' WHERE status='alumni'")
        db.commit()
    except Exception:
        pass

    # Recreate club_teams with UNIQUE(user_id, name) if not already migrated
    cols = {row[1] for row in db.execute("PRAGMA table_info(club_teams)").fetchall()}
    if "user_id" not in cols:
        try:
            db.execute("ALTER TABLE club_teams RENAME TO _club_teams_bak")
            db.execute("""CREATE TABLE club_teams (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id),
                name    TEXT NOT NULL,
                UNIQUE(user_id, name)
            )""")
            db.execute("INSERT INTO club_teams (id, name) SELECT id, name FROM _club_teams_bak")
            db.execute("DROP TABLE _club_teams_bak")
            db.commit()
        except Exception:
            pass

    # Recreate seasons with UNIQUE(user_id, name) if not already migrated
    cols = {row[1] for row in db.execute("PRAGMA table_info(seasons)").fetchall()}
    if "user_id" not in cols:
        try:
            db.execute("ALTER TABLE seasons RENAME TO _seasons_bak")
            db.execute("""CREATE TABLE seasons (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id),
                name    TEXT NOT NULL,
                UNIQUE(user_id, name)
            )""")
            db.execute("INSERT INTO seasons (id, name) SELECT id, name FROM _seasons_bak")
            db.execute("DROP TABLE _seasons_bak")
            db.commit()
        except Exception:
            pass

    # Migrate club_teams: UNIQUE(user_id, name) → UNIQUE(name) for global team ownership
    ct_sql_row = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='club_teams'"
    ).fetchone()
    if ct_sql_row and "UNIQUE(user_id, name)" in (ct_sql_row[0] or ""):
        try:
            db.execute("""
                INSERT OR IGNORE INTO club_team_trainers (team_id, user_id)
                SELECT id, user_id FROM club_teams WHERE user_id IS NOT NULL
            """)
            db.commit()
            db.execute("ALTER TABLE club_teams RENAME TO _club_teams_v2_bak")
            db.execute("""CREATE TABLE club_teams (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id),
                name    TEXT NOT NULL,
                UNIQUE(name)
            )""")
            db.execute(
                "INSERT OR IGNORE INTO club_teams (id, user_id, name) "
                "SELECT id, user_id, name FROM _club_teams_v2_bak"
            )
            db.execute("DROP TABLE _club_teams_v2_bak")
            db.commit()
        except Exception as exc:
            print(f"migrate_db club_teams UNIQUE migration: {exc}", file=sys.stderr)

    # Migrate club_teams: remove UNIQUE(name), enforce uniqueness on short_name instead
    ct_sql_row3 = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='club_teams'"
    ).fetchone()
    if ct_sql_row3 and "UNIQUE(name)" in (ct_sql_row3[0] or ""):
        try:
            db.execute("ALTER TABLE club_teams RENAME TO _club_teams_v3_bak")
            db.execute("""CREATE TABLE club_teams (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    INTEGER REFERENCES users(id),
                name       TEXT NOT NULL,
                division   TEXT,
                short_name TEXT
            )""")
            db.execute(
                "INSERT OR IGNORE INTO club_teams (id, user_id, name, division, short_name) "
                "SELECT id, user_id, name, division, short_name FROM _club_teams_v3_bak"
            )
            db.execute("DROP TABLE _club_teams_v3_bak")
            db.commit()
        except Exception as exc:
            print(f"migrate_db club_teams short_name unique migration: {exc}", file=sys.stderr)
    try:
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_club_teams_short_name "
            "ON club_teams(short_name) WHERE short_name IS NOT NULL"
        )
        db.commit()
    except Exception as exc:
        print(f"migrate_db uq_club_teams_short_name: {exc}", file=sys.stderr)

    # Backfill club_team_id on games from the matching club_teams.name
    try:
        db.execute("""
            UPDATE games SET club_team_id = (
                SELECT id FROM club_teams WHERE name = games.team_name LIMIT 1
            ) WHERE club_team_id IS NULL AND team_name != ''
        """)
        db.commit()
    except Exception as exc:
        print(f"migrate_db club_team_id backfill: {exc}", file=sys.stderr)

    # Seed the position/capability weight grid so the settings form always has every cell
    try:
        now = datetime.now(UTC).isoformat()
        for position, weights in POSITION_CAPABILITY_WEIGHTS_SEED.items():
            for capability, weight in weights.items():
                db.execute(
                    "INSERT OR IGNORE INTO position_capability_weights "
                    "(position, capability, weight, updated_at) VALUES (?,?,?,?)",
                    (position, capability, weight, now)
                )
        db.commit()
    except Exception as exc:
        print(f"migrate_db position_capability_weights seed: {exc}", file=sys.stderr)

    # Seed the capabilities table with the original hardcoded technical capabilities (idempotent, keys unchanged)
    try:
        now = datetime.now(UTC).isoformat()
        seed_capabilities = [
            ('serve',            'Opslag'),
            ('reception',        'Receptie'),
            ('pass',             'Pas'),
            ('attack',           'Aanval'),
            ('block',            'Blok'),
            ('defense',          'Verdediging'),
            ('freeball_receive', 'Free ball ontvangen'),
            ('freeball_serve',   'Free ball geven'),
        ]
        for i, (key, label_nl) in enumerate(seed_capabilities):
            db.execute(
                "INSERT OR IGNORE INTO capabilities (key, label_nl, category, sort_order, is_active, created_at) "
                "VALUES (?,?,'technical',?,1,?)",
                (key, label_nl, i * 10, now)
            )
        db.commit()
    except Exception as exc:
        print(f"migrate_db capabilities seed: {exc}", file=sys.stderr)


KIT_MODELS   = ['dames', 'heren', 'kinder']
KIT_TYPES    = ['wedstrijd', 'opwarm', 'training', 'short', 'libero', 'polo', 'vest', 'hoodie', 'overig']
KIT_SIZES    = ['XS', 'S', 'M', 'L', 'XL', 'XXL', '2XL', '3XL', '4XL',
                '4', '5', '6', '7', '8', '10/12', '12/14', '16',
                '34', '36', '38', '40', '42', '44', '46', '48']
KIT_STATUSES = ['in stock', 'assigned', 'lost', 'retired']
KIT_STATES   = ['nieuw', 'misdruk', 'gebruikt', 'beschadigd']

TEAM_MEMBER_ROLES = [
    ('player',          'Speler'),
    ('head_coach',      'Hoofdcoach'),
    ('assistant_coach', 'Assistent-coach'),
    ('team_manager',    'Teammanager'),
    ('medical',         'Medisch'),
    ('marker',          'Markeerder'),
    ('video_analyst',   'Video-analist'),
]

# ── Player capability scoring & position weighting ──────────────────────────
# MLB-style 20-80 scouting scale: 50 = average, ±10 ≈ one standard deviation
CAPABILITY_GRADES = list(range(20, 81, 5))
CAPABILITY_SCORE_NL = {
    20: 'Zeer zwak',
    25: 'Zwak',
    30: 'Vrij zwak',
    35: 'Onder gemiddeld',
    40: 'Licht onder gemiddeld',
    45: 'Net onder gemiddeld',
    50: 'Gemiddeld',
    55: 'Net boven gemiddeld',
    60: 'Licht boven gemiddeld',
    65: 'Boven gemiddeld',
    70: 'Sterk',
    75: 'Zeer sterk',
    80: 'Uitzonderlijk',
}
# Kapitein is intentionally excluded — it's a manual drag-ordered list, not a weighted position
POSITIONS = ['pas', 'libero', 'mid', 'receptie_hoek', 'opposite']
POSITION_NL = {
    'pas':            'Pas',
    'libero':         'Libero',
    'mid':            'Mid',
    'receptie_hoek':  'Receptie hoek',
    'opposite':       'Opposite',
}
# Maps a ranking position (POSITIONS, above) to the matching key in player_profiles.positions
# (the vocabulary used by the roster/profile position picker: setter/libero/outside/opposite/middle)
POSITION_TO_PROFILE_POS = {
    'pas':           'setter',
    'libero':        'libero',
    'mid':           'middle',
    'receptie_hoek': 'outside',
    'opposite':      'opposite',
}
# Reverse of POSITION_TO_PROFILE_POS: a profile position key can map to more than one ranking position
PROFILE_POS_TO_POSITIONS = {}
for _pos, _profile_pos in POSITION_TO_PROFILE_POS.items():
    PROFILE_POS_TO_POSITIONS.setdefault(_profile_pos, []).append(_pos)
# First-draft seed weights for position_capability_weights; freely editable afterwards
# via the /settings/position-weights page. Not required to sum to anything in particular.
POSITION_CAPABILITY_WEIGHTS_SEED = {
    'pas':           {'serve': 10, 'reception': 0,  'pass': 40, 'attack': 5,  'block': 10, 'defense': 15, 'freeball_receive': 0,  'freeball_serve': 15},
    'libero':        {'serve': 0,  'reception': 30, 'pass': 0,  'attack': 0,  'block': 0,  'defense': 30, 'freeball_receive': 20, 'freeball_serve': 10},
    'mid':           {'serve': 15, 'reception': 0,  'pass': 0,  'attack': 30, 'block': 35, 'defense': 5,  'freeball_receive': 0,  'freeball_serve': 5},
    'receptie_hoek': {'serve': 10, 'reception': 30, 'pass': 5,  'attack': 25, 'block': 10, 'defense': 15, 'freeball_receive': 10, 'freeball_serve': 5},
    'opposite':      {'serve': 20, 'reception': 0,  'pass': 0,  'attack': 40, 'block': 20, 'defense': 5,  'freeball_receive': 0,  'freeball_serve': 10},
}

def _get_capabilities(db, include_inactive=False):
    """Admin-managed capability list (technical + personality), technical first, then by sort_order/label."""
    q = "SELECT id, key, label_nl, category, sort_order, is_active FROM capabilities"
    if not include_inactive:
        q += " WHERE is_active=1"
    q += " ORDER BY CASE category WHEN 'technical' THEN 0 ELSE 1 END, sort_order, label_nl COLLATE NOCASE"
    return db.execute(q).fetchall()

def _slugify_capability_key(label, db):
    normalized = unicodedata.normalize('NFKD', label).encode('ascii', 'ignore').decode('ascii')
    key = re.sub(r'[^a-z0-9]+', '_', normalized.lower()).strip('_') or 'capability'
    existing = {row["key"] for row in db.execute("SELECT key FROM capabilities").fetchall()}
    if key not in existing:
        return key
    n = 2
    while f"{key}_{n}" in existing:
        n += 1
    return f"{key}_{n}"

def _capability_averages(db, player_ids):
    """Per (player, capability): mean of each distinct coach rater's latest submission, plus the per-rater breakdown.

    Only 'coach' scores are considered here — this is the single choke point that keeps
    rankings/training-focus/team_positions coach-only even when self-assessment rows exist.
    """
    if not player_ids:
        return {}
    placeholders = ",".join("?" * len(player_ids))
    rows = db.execute(
        f"SELECT pcs.player_id, pcs.capability, pcs.score, pcs.created_at, pcs.created_by, "
        f"COALESCE(pp.first_name || ' ' || pp.last_name, u.email) AS author_name "
        f"FROM player_capability_scores pcs "
        f"LEFT JOIN users u ON u.id = pcs.created_by "
        f"LEFT JOIN player_profiles pp ON pp.id = u.profile_id "
        f"WHERE pcs.player_id IN ({placeholders}) AND pcs.source='coach' AND pcs.id IN ("
        f"  SELECT MAX(id) FROM player_capability_scores "
        f"  WHERE player_id IN ({placeholders}) AND source='coach' GROUP BY player_id, capability, created_by"
        f")",
        player_ids + player_ids
    ).fetchall()
    result = {}
    for r in rows:
        cap_bucket = result.setdefault(r["player_id"], {}).setdefault(r["capability"], {"raters": []})
        cap_bucket["raters"].append({
            "created_by":  r["created_by"],
            "author_name": r["author_name"],
            "score":       r["score"],
            "created_at":  r["created_at"],
        })
    for player_bucket in result.values():
        for cap_bucket in player_bucket.values():
            scores = [r["score"] for r in cap_bucket["raters"]]
            cap_bucket["raw"] = sum(scores) / len(scores)
            cap_bucket["rounded"] = int(round(cap_bucket["raw"] / 5) * 5)
    return result

def _self_capability_latest(db, player_id):
    """Per capability: the single latest player self-assessment entry (any author), newest-first history included.

    author_name falls back to the subject player's own name when created_by is NULL
    (e.g. a CSV-imported self-assessment with no linked user account) — a self-assessment
    row with no rater is inherently authored by the player being assessed.
    """
    rows = db.execute(
        "SELECT pcs.*, COALESCE(pp.first_name || ' ' || pp.last_name, u.email, "
        "subj.first_name || ' ' || subj.last_name) AS author_name "
        "FROM player_capability_scores pcs "
        "LEFT JOIN users u ON u.id = pcs.created_by "
        "LEFT JOIN player_profiles pp ON pp.id = u.profile_id "
        "LEFT JOIN player_profiles subj ON subj.id = pcs.player_id "
        "WHERE pcs.player_id=? AND pcs.source='self' ORDER BY pcs.created_at DESC",
        (player_id,)
    ).fetchall()
    history = {}
    for row in rows:
        history.setdefault(row["capability"], []).append(row)
    latest = {capability: entries[0]["score"] for capability, entries in history.items()}
    return latest, history

def _get_position_weights(db):
    """{position: {capability: weight}} for currently-active capabilities."""
    weights = {}
    for row in db.execute(
        "SELECT pcw.position, pcw.capability, pcw.weight FROM position_capability_weights pcw "
        "JOIN capabilities c ON c.key = pcw.capability WHERE c.is_active=1"
    ).fetchall():
        weights.setdefault(row["position"], {})[row["capability"]] = row["weight"]
    return weights

def _weighted_gaps(scores, ranking_positions, weights, cap_labels, target=50, top_n=3):
    """Top weighted below-target capabilities for a player, e.g. `{capability: raw_score}` in `scores`.

    `gap = weight * max(0, target - score)`; capabilities with no score yet are skipped (no
    baseline to judge), as are capabilities already at/above target. Deduplicated by capability,
    keeping the position/weight pairing with the largest gap.
    """
    best = {}
    for position in ranking_positions:
        for capability, weight in weights.get(position, {}).items():
            score = scores.get(capability)
            if weight <= 0 or score is None or score >= target:
                continue
            gap = weight * (target - score)
            if capability not in best or gap > best[capability]["gap"]:
                best[capability] = {
                    "capability": capability,
                    "label":      cap_labels.get(capability, capability),
                    "position":   position,
                    "weight":     weight,
                    "score":      score,
                    "target":     target,
                    "gap":        gap,
                }
    ranked = sorted(best.values(), key=lambda b: -b["gap"])
    return ranked[:top_n]

def _can_view_team_capabilities(db, user, team_id, season_id):
    """Capability scores are visible to coordinator/admin and to the team's own head/assistant coaches.

    Coaching staff = assigned trainer accounts, or a linked profile with head_coach/assistant_coach
    on that team's roster for the listed season. Other staff roles (manager, medical, ...) are excluded.
    """
    if user.role in ('coordinator', 'admin'):
        return True
    if db.execute(
        "SELECT 1 FROM club_team_trainers WHERE team_id=? AND user_id=?", (team_id, user.id)
    ).fetchone():
        return True
    profile_id = getattr(user, "profile_id", None)
    if not profile_id:
        return False
    return bool(db.execute(
        "SELECT 1 FROM club_team_players WHERE team_id=? AND season_id IS ? AND profile_id=? "
        "AND ((',' || roles || ',') LIKE '%,head_coach,%' OR (',' || roles || ',') LIKE '%,assistant_coach,%')",
        (team_id, season_id, profile_id)
    ).fetchone())

def _overall_capability_scores(db, profile_ids):
    """{profile_id: {"coach": score|None, "self": score|None}}, each {"raw", "rounded", "breakdown"}: mean over active technical capabilities.

    "breakdown" lists every active technical capability in display order as {"label", "score"} (score None if unrated).
    """
    if not profile_ids:
        return {}
    technical_caps = [cap for cap in _get_capabilities(db) if cap["category"] == "technical"]
    technical = {cap["key"] for cap in technical_caps}

    def summarise(by_cap):
        values = list(by_cap.values())
        if not values:
            return None
        raw = sum(values) / len(values)
        return {
            "raw": raw,
            "rounded": int(round(raw / 5) * 5),
            "breakdown": [{"label": cap["label_nl"], "score": by_cap.get(cap["key"])} for cap in technical_caps],
        }

    coach_scores = {}
    for pid, caps in _capability_averages(db, profile_ids).items():
        coach_scores[pid] = {cap: bucket["raw"] for cap, bucket in caps.items() if cap in technical}

    placeholders = ",".join("?" * len(profile_ids))
    self_latest = {}
    for row in db.execute(
        f"SELECT player_id, capability, score FROM player_capability_scores "
        f"WHERE player_id IN ({placeholders}) AND source='self' ORDER BY created_at ASC, id ASC",
        profile_ids
    ).fetchall():
        if row["capability"] in technical:
            self_latest.setdefault(row["player_id"], {})[row["capability"]] = row["score"]

    return {
        pid: {
            "coach": summarise(coach_scores.get(pid, {})),
            "self":  summarise(self_latest.get(pid, {})),
        }
        for pid in profile_ids
    }

def _heat_class(avg):
    """CSS bucket class for a roster-average score, used by the team_positions heatmap."""
    if avg is None:
        return ""
    if avg < 35:
        return "heat-very-low"
    if avg < 45:
        return "heat-low"
    if avg < 55:
        return "heat-mid"
    if avg < 65:
        return "heat-high"
    return "heat-very-high"

CAPABILITY_VIEWS = ('self', 'coach', 'gap')

# (center, step, max_level) per view and column kind: one colour level per `step` points away from
# `center`, up to `max_level` levels each side. Totals are means over several capabilities so they
# cluster in a narrower band than single 5-step capability scores and need a finer scale. The gap
# scale has more levels because differences between self and coach can be large.
MATRIX_SCALES = {
    ("heat", "cap"):   (50, 7, 4),
    ("heat", "total"): (50, 3, 4),
    ("gap",  "cap"):   (0, 5, 7),
    ("gap",  "total"): (0, 3, 7),
}

def _scale_class(kind, column, value):
    """CSS class `{kind}-s{N}` with N from 0 to 2*max_level (the middle index is neutral); kind is 'heat' or 'gap'."""
    if value is None:
        return ""
    center, step, max_level = MATRIX_SCALES[(kind, column)]
    level = max(-max_level, min(max_level, math.floor((value - center) / step + 0.5)))
    return f"{kind}-s{level + max_level}"

def _matrix_cell(view, value, decimals, column="cap"):
    if value is None:
        return {"value": None, "text": "—", "css": ""}
    if view == "gap":
        text = f"{value:+.{decimals}f}"
        return {"value": value, "text": "0" if float(text) == 0 else text, "css": _scale_class("gap", column, value)}
    return {"value": value, "text": f"{value:.{decimals}f}", "css": _scale_class("heat", column, value)}

def _team_capability_matrix(db, roster):
    """Player × technical-capability comparison of latest self and coach scores, plus their gap (self − coach).

    `roster` is a list of dicts with profile_id/name/number. Per-capability cells use the 5-step
    rounded score; the trailing "overall" column uses the unrounded mean for finer comparison.
    Returns {"caps": [labels], "rows": [...], "averages": {view: [cells]}, "counts": {...}}.
    """
    technical_caps = [cap for cap in _get_capabilities(db) if cap["category"] == "technical"]
    n = len(technical_caps)
    overall = _overall_capability_scores(db, [r["profile_id"] for r in roster])

    def column_values(summary):
        if not summary:
            return [None] * (n + 1)
        capped = [None if b["score"] is None else int(round(b["score"] / 5) * 5) for b in summary["breakdown"]]
        return capped + [summary["raw"]]

    def cells(view, values, cap_decimals=0):
        return [_matrix_cell(view, v, 1 if i == n else cap_decimals, "total" if i == n else "cap")
                for i, v in enumerate(values)]

    def add_detail(by_view):
        """Attach a "self / coach" caption to each gap cell so the gap view shows the underlying scores."""
        for gap_cell, self_cell, coach_cell in zip(by_view["gap"], by_view["self"], by_view["coach"]):
            if self_cell["value"] is not None or coach_cell["value"] is not None:
                gap_cell["detail"] = f"{self_cell['text']} / {coach_cell['text']}"
        return by_view

    per_view = {view: [] for view in CAPABILITY_VIEWS}
    rows = []
    counts = {"self": 0, "coach": 0}
    for r in roster:
        scores = overall.get(r["profile_id"], {})
        self_v = column_values(scores.get("self"))
        coach_v = column_values(scores.get("coach"))
        counts["self"] += scores.get("self") is not None
        counts["coach"] += scores.get("coach") is not None
        values = {
            "self": self_v,
            "coach": coach_v,
            "gap": [None if s is None or c is None else s - c for s, c in zip(self_v, coach_v)],
        }
        for view in CAPABILITY_VIEWS:
            per_view[view].append(values[view])
        rows.append({
            "profile_id": r["profile_id"],
            "name":       r["name"],
            "number":     r["number"],
            "views":      add_detail({view: cells(view, values[view]) for view in CAPABILITY_VIEWS}),
        })

    averages = {}
    for view in CAPABILITY_VIEWS:
        column_means = []
        for i in range(n + 1):
            col = [v[i] for v in per_view[view] if v[i] is not None]
            column_means.append(sum(col) / len(col) if col else None)
        averages[view] = cells(view, column_means, cap_decimals=1)
    add_detail(averages)

    return {
        "caps":     [cap["label_nl"] for cap in technical_caps],
        "rows":     rows,
        "averages": averages,
        "counts":   counts,
    }

STAT_RESULTS = {
    "serve":    ["error", "1-serve", "2-serve", "3-serve", "ace"],
    "receive":  ["error", "1-receive", "2-receive", "3-receive", "overpass"],
    "attack":   ["kill", "error"],
    "block":    ["kill", "error"],
    "freeball": ["error", "1-freeball", "2-freeball", "3-freeball"],
    "fault":      ["fault"],
    "ball_error": ["ball_error"],
}

# Quality weighting: result → score (only for stats with graded levels)
STAT_QUALITY_WEIGHTS = {
    "serve":    {"error": 0, "1-serve": 1, "2-serve": 2, "3-serve": 3, "ace": 4},
    "receive":  {"error": 0, "1-receive": 1, "2-receive": 2, "3-receive": 3, "overpass": 0},
    "freeball": {"error": 0, "1-freeball": 1, "2-freeball": 2, "3-freeball": 3},
}

# Per-stat-group positive/negative subsets
STAT_POSITIVE = {
    "serve":    {"ace"},
    "attack":   {"kill"},
    "receive":  set(),
    "block":    {"kill"},
    "freeball": set(),
}
STAT_NEGATIVE = {
    "serve":    {"error"},
    "attack":   {"error"},
    "receive":  {"error"},
    "block":    set(),
    "freeball": {"error"},
    "fault":      {"fault"},
    "ball_error": {"ball_error"},
}

def _calc_stat_counts(events, stat, results):
    """Return a counts dict for one stat category over a list of event dicts."""
    cnt = {r: sum(1 for e in events if e["stat"] == stat and e["result"] == r)
           for r in results}
    cnt["total"] = sum(cnt[r] for r in results)
    pos = sum(cnt[r] for r in results if r in STAT_POSITIVE.get(stat, set()))
    neg = sum(cnt[r] for r in results if r in STAT_NEGATIVE.get(stat, set()))
    cnt["raw"]       = pos - neg
    cnt["fault_pct"] = round(neg / cnt["total"] * 100, 1) if cnt["total"] else 0.0
    if stat in STAT_QUALITY_WEIGHTS:
        w = STAT_QUALITY_WEIGHTS[stat]
        weighted = sum(cnt[r] * w.get(r, 0) for r in results)
        cnt["quality"] = round(weighted / cnt["total"], 2) if cnt["total"] else 0.0
    return cnt


_NAME_PARTICLES = {"van", "de", "den", "der", "ter", "ten", "op"}

def _make_display_names(player_stats):
    """Return display labels for a player_stats list.

    Each label is the first name only when that first name is unique among all
    players in the list.  If two or more players share a first name the label
    becomes  FirstName + abbreviated last name, where every particle word is
    shortened to its initial letter and the core surname word is shortened to
    its capitalised initial (e.g. "Jan v. d. B.").
    Names in player_stats are stored lowercase; this function returns
    properly-cased labels.
    """
    def _parse(name_lower):
        parts = name_lower.strip().split()
        if not parts:
            return "", [], None
        first = parts[0]
        rest = parts[1:]
        i = 0
        while i < len(rest) - 1 and rest[i] in _NAME_PARTICLES:
            i += 1
        return first, rest[:i], rest[i] if i < len(rest) else None

    parsed = [_parse(ps["name"].strip().lower()) for ps in player_stats]
    first_counts = {}
    for first, _, _ in parsed:
        first_counts[first] = first_counts.get(first, 0) + 1

    result = []
    for first, particles, core in parsed:
        if first_counts[first] > 1 and (particles or core):
            abbr = [p[0] + "." for p in particles]
            if core:
                abbr.append(core[0].upper() + ".")
            result.append(first.title() + " " + " ".join(abbr))
        else:
            result.append(first.title())
    return result


def build_player_stats(events, players):
    """Return per-player stat summary list given event dicts and player rows."""
    result = []
    for p in players:
        pid   = p["id"]
        pevts = [e for e in events if e["player_id"] == pid]
        by_stat = {
            stat: _calc_stat_counts(pevts, stat, results)
            for stat, results in STAT_RESULTS.items()
        }
        result.append({
            "id": pid, "name": p["name"], "number": p["number"],
            "stats": by_stat,
            "total_events": len(pevts),
        })
    return result

def build_chart_data(player_stats):
    """Build Chart.js data dict from a build_player_stats()-compatible list."""
    return {
        "players": [ps["name"] for ps in player_stats],
        "stat_totals": {
            stat: {r: [ps["stats"][stat][r] for ps in player_stats] for r in results}
            for stat, results in STAT_RESULTS.items()
        },
        "fault_pct": {
            stat: [ps["stats"][stat]["fault_pct"] for ps in player_stats]
            for stat in STAT_RESULTS
        },
        "quality": {
            stat: [ps["stats"][stat].get("quality", 0) for ps in player_stats]
            for stat in STAT_QUALITY_WEIGHTS
        },
        "points_pos": {
            "Ace":         [ps["stats"]["serve"]["ace"]   for ps in player_stats],
            "Attack Kill": [ps["stats"]["attack"]["kill"] for ps in player_stats],
            "Block Kill":  [ps["stats"]["block"]["kill"]  for ps in player_stats],
        },
        "points_neg": {
            "Serve Err":   [-ps["stats"]["serve"]["error"]   for ps in player_stats],
            "Attack Err":  [-ps["stats"]["attack"]["error"]  for ps in player_stats],
            "Receive Err": [-ps["stats"]["receive"]["error"] for ps in player_stats],
            "Fault":       [-ps["stats"]["fault"]["fault"]       for ps in player_stats],
            "Ball Error":  [-ps["stats"]["ball_error"]["ball_error"] for ps in player_stats],
        },
    }


def build_comparison_data(players_data, games):
    """Build per-player aligned arrays for comparison charts (X-axis = games)."""
    labels   = [f"vs {g['opponent']}" for g in games]
    game_ids = [g["id"] for g in games]
    players_out = []
    for p in players_data:
        gsm = {gr["game_id"]: gr["stats"] for gr in p["game_rows"]}
        def _v(gid, stat, result):
            s = gsm.get(gid)
            return s[stat][result] if s else None
        players_out.append({
            "slug":         p["slug"],
            "name":         p["name"].title(),
            "number":       p["number"],
            "points_pos":   [
                ((_v(g, "serve", "ace") or 0) + (_v(g, "attack", "kill") or 0) + (_v(g, "block", "kill") or 0))
                if gsm.get(g) else None for g in game_ids
            ],
            "points_neg":   [
                ((_v(g, "serve", "error") or 0) + (_v(g, "attack", "error") or 0) +
                 (_v(g, "receive", "error") or 0) + (_v(g, "fault", "fault") or 0) +
                 (_v(g, "ball_error", "ball_error") or 0))
                if gsm.get(g) else None for g in game_ids
            ],
            "serve_results":   {r: [_v(g, "serve", r) for g in game_ids] for r in ["error", "1-serve", "2-serve", "3-serve", "ace"]},
            "serve_qual":      [gsm[g]["serve"].get("quality", 0) if gsm.get(g) else None for g in game_ids],
            "serve_fault_pct": [gsm[g]["serve"]["fault_pct"]      if gsm.get(g) else None for g in game_ids],
            "attack_kill":  [_v(g, "attack",   "kill")                              for g in game_ids],
            "attack_err":   [_v(g, "attack",   "error")                             for g in game_ids],
            "receive_results":   {r: [_v(g, "receive", r) for g in game_ids] for r in ["error", "1-receive", "2-receive", "3-receive", "overpass"]},
            "receive_qual":      [gsm[g]["receive"].get("quality", 0) if gsm.get(g) else None for g in game_ids],
            "receive_fault_pct": [gsm[g]["receive"]["fault_pct"]      if gsm.get(g) else None for g in game_ids],
            "block_kill":   [_v(g, "block", "kill")  for g in game_ids],
            "block_err":    [_v(g, "block", "error") for g in game_ids],
        })
    return {"labels": labels, "players": players_out}


def agg_team_stats(events):
    """Aggregate player events into per-stat totals with all derived fields."""
    return {
        stat: _calc_stat_counts(events, stat, results)
        for stat, results in STAT_RESULTS.items()
    }


# ── auth ──────────────────────────────────────────────────────────────────────

@app.route("/register", methods=["GET", "POST"])
def register():
    if current_user.is_authenticated:
        return redirect(url_for("index"))
    if request.method == "POST":
        email    = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm  = request.form.get("confirm", "")
        if not email or not password:
            return render_template("register.html", error="Email and password are required.")
        if password != confirm:
            return render_template("register.html", error="Passwords do not match.", email=email)
        if len(password) < 8:
            return render_template("register.html", error="Password must be at least 8 characters.", email=email)
        db = get_db()
        if db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone():
            return render_template("register.html", error="An account with that email already exists.")
        db.execute(
            "INSERT INTO users (email, password_hash, created_at) VALUES (?,?,?)",
            (email, generate_password_hash(password), datetime.now(UTC).isoformat())
        )
        db.commit()
        row = db.execute("SELECT id, email, role FROM users WHERE email=?", (email,)).fetchone()
        if not row:
            return render_template("register.html", error="Registration failed. Please try again.", email=email)
        login_user(User(row["id"], row["email"], row["role"]))
        return redirect(url_for("index"))
    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("5 per minute", error_message="Too many login attempts. Please wait a minute and try again.")
def login():
    if current_user.is_authenticated:
        return redirect(url_for("index"))
    if request.method == "POST":
        email    = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        db = get_db()
        row = db.execute(
            "SELECT id, email, password_hash, role, profile_id FROM users WHERE email=?", (email,)
        ).fetchone()
        if not row or not check_password_hash(row["password_hash"], password):
            return render_template("login.html", error="Invalid email or password.")
        login_user(User(row["id"], row["email"], row["role"], row["profile_id"]))
        next_url = request.args.get("next") or ""
        if not next_url.startswith("/"):
            next_url = url_for("index")
        if row["role"] == 'kit_manager':
            next_url = url_for("kit_list")
        return redirect(next_url)
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    logout_user()
    return redirect(url_for("login"))


# ── access control ────────────────────────────────────────────────────────────

_KIT_MANAGER_ALLOWED = frozenset({
    'kit_list', 'kit_new', 'kit_edit', 'kit_detail', 'kit_add_log', 'kit_log_page',
    'kit_bulk_delete', 'kit_export', 'kit_import_form', 'kit_import_confirm',
    'roster_list', 'roster_detail',
    'login', 'logout', 'static',
})


@app.before_request
def restrict_kit_manager():
    if current_user.is_authenticated and current_user.role == 'kit_manager':
        endpoint = request.endpoint or ''
        if endpoint not in _KIT_MANAGER_ALLOWED:
            from flask import abort
            abort(403)


def require_kit_access():
    """Return a 403 abort if the current user has no access to kit routes."""
    from flask import abort
    if not (can_manage_kit() or is_kit_manager()):
        abort(403)


# ── routes ────────────────────────────────────────────────────────────────────

@app.route("/")
@login_required
def index():
    return redirect(url_for("roster_list"))


@app.route("/games")
@login_required
def games_list():
    db = get_db()
    ucond, uparams = _uid_cond()
    gcond = " AND g.user_id=?" if ucond else ""
    gcond_sub = " AND user_id=?" if ucond else ""
    teams_rows = db.execute(
        f"SELECT ct.id, ct.name, ct.short_name FROM club_teams ct "
        f"WHERE ct.id IN (SELECT DISTINCT club_team_id FROM games "
        f"WHERE club_team_id IS NOT NULL{gcond_sub}) "
        f"ORDER BY ct.name COLLATE NOCASE",
        uparams
    ).fetchall()
    teams = [dict(r) for r in teams_rows]
    seasons = [s["season"] for s in db.execute(
        f"SELECT DISTINCT season FROM games WHERE season != ''{ucond} ORDER BY season DESC",
        uparams
    ).fetchall()]
    active_team   = request.args.get("team", type=int)
    active_season = request.args.get("season", "")
    if active_team and active_team not in [t["id"] for t in teams]:
        active_team = None
    if active_season and active_season not in seasons:
        active_season = ""
    where = "WHERE 1=1"
    params = list(uparams)
    if active_team:
        where += " AND g.club_team_id=?"
        params.append(active_team)
    if active_season:
        where += " AND g.season=?"
        params.append(active_season)
    games = db.execute(
        f"SELECT g.*, ct.short_name AS team_short_name FROM games g "
        f"LEFT JOIN club_teams ct ON ct.id = g.club_team_id "
        f"{where}{gcond} ORDER BY g.played_at DESC, g.id DESC",
        params
    ).fetchall()
    return render_template("index.html", games=games, seasons=seasons, teams=teams,
                           active_team=active_team, active_season=active_season)


@app.route("/games/new", methods=["GET", "POST"])
@login_required
def new_game():
    db = get_db()
    ucond, uparams = _uid_cond()
    tcond, tparams = _team_cond()
    season_objs = [dict(s) for s in db.execute(
        f"SELECT id, name FROM seasons WHERE 1=1{ucond} ORDER BY name DESC", uparams
    ).fetchall()]
    seasons = [s["name"] for s in season_objs]
    season_id_map = {s["name"]: s["id"] for s in season_objs}
    club_teams = [dict(t) for t in db.execute(
        f"SELECT id, name, short_name FROM club_teams WHERE 1=1{tcond} ORDER BY name COLLATE NOCASE", tparams
    ).fetchall()]
    all_profiles = [dict(r) for r in db.execute(
        "SELECT id, first_name, last_name, number FROM player_profiles "
        "WHERE status='active' ORDER BY last_name COLLATE NOCASE, first_name COLLATE NOCASE"
    ).fetchall()]
    if request.method == "POST":
        team         = request.form["team_name"].strip()
        club_team_id = request.form.get("club_team_id", type=int)
        opp    = request.form["opponent"].strip()
        played = request.form.get("played_at") or datetime.now().strftime("%Y-%m-%d")
        season = request.form.get("season", "").strip()
        cur = db.execute(
            "INSERT INTO games (user_id, season, team_name, club_team_id, opponent, played_at) VALUES (?,?,?,?,?,?)",
            (current_user.id, season, team, club_team_id, opp, played)
        )
        game_id = cur.lastrowid
        try:
            for pid in _collect_profile_ids(request.form.getlist("player_profile_id")):
                profile = db.execute(
                    "SELECT first_name, last_name, number FROM player_profiles WHERE id=?",
                    (pid,)
                ).fetchone()
                if profile:
                    pname = (profile["first_name"] + " " + profile["last_name"]).strip().lower()
                    db.execute(
                        "INSERT INTO players (game_id, name, number, profile_id) VALUES (?,?,?,?)",
                        (game_id, pname, profile["number"] or "", pid)
                    )
            db.commit()
        except Exception:
            db.rollback()
            return render_template("game_setup.html", error="Failed to save players. Please try again.",
                                   seasons=seasons, club_teams=club_teams, all_profiles=all_profiles,
                                   season_id_map=season_id_map)
        return redirect(url_for("track", game_id=game_id))
    return render_template("game_setup.html", seasons=seasons, club_teams=club_teams, all_profiles=all_profiles,
                           season_id_map=season_id_map)


@app.route("/games/<int:game_id>/track")
@login_required
def track(game_id):
    db = get_db()
    ucond, uparams = _uid_cond()
    game = db.execute(f"SELECT * FROM games WHERE id=?{ucond}", [game_id] + uparams).fetchone()
    if not game:
        return "Game not found", 404
    players = db.execute("SELECT * FROM players WHERE game_id=? ORDER BY name COLLATE NOCASE", (game_id,)).fetchall()
    players_json = [{"id": p["id"], "name": p["name"], "number": p["number"]} for p in players]
    return render_template("track.html", game=game, players=players, players_json=players_json, stat_results=STAT_RESULTS)


@app.route("/api/health")
def api_health():
    return jsonify({"ok": True})


# ── API ───────────────────────────────────────────────────────────────────────

@app.route("/api/games/<int:game_id>/events", methods=["GET"])
@login_required
def get_events_list(game_id):
    db = get_db()
    ucond, uparams = _uid_cond()
    if not db.execute(f"SELECT id FROM games WHERE id=?{ucond}", [game_id] + uparams).fetchone():
        return jsonify({"error": "forbidden"}), 403
    set_id_filter = request.args.get("set_id", type=int)
    if set_id_filter:
        rows = db.execute(
            "SELECT player_id, stat, result FROM events WHERE game_id=? AND set_id=? ORDER BY id",
            (game_id, set_id_filter)
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT player_id, stat, result FROM events WHERE game_id=? ORDER BY id",
            (game_id,)
        ).fetchall()
    return jsonify([dict(r) for r in rows])

@app.route("/api/games/<int:game_id>/events", methods=["POST"])
@csrf.exempt
@login_required
def record_event(game_id):
    db = get_db()
    ucond, uparams = _uid_cond()
    if not db.execute(f"SELECT id FROM games WHERE id=?{ucond}", [game_id] + uparams).fetchone():
        return jsonify({"error": "forbidden"}), 403
    data      = request.get_json()
    player_id = data.get("player_id")   # None / null = opponent
    set_id    = data.get("set_id")      # None = no set assigned
    stat      = data["stat"]
    result    = data["result"]
    if stat not in STAT_RESULTS or result not in STAT_RESULTS[stat]:
        return jsonify({"error": "invalid stat/result"}), 400
    if set_id is not None:
        if not db.execute("SELECT id FROM sets WHERE id=? AND game_id=?", (set_id, game_id)).fetchone():
            return jsonify({"error": "set_id does not belong to this game"}), 400
    db.execute(
        "INSERT INTO events (game_id, set_id, player_id, stat, result, ts) VALUES (?,?,?,?,?,?)",
        (game_id, set_id, player_id, stat, result, datetime.now(UTC).isoformat())
    )
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/games/<int:game_id>/events", methods=["DELETE"])
@csrf.exempt
@login_required
def undo_event(game_id):
    """Undo the single most recent event for this game."""
    db = get_db()
    ucond, uparams = _uid_cond()
    if not db.execute(f"SELECT id FROM games WHERE id=?{ucond}", [game_id] + uparams).fetchone():
        return jsonify({"error": "forbidden"}), 403
    last = db.execute(
        "SELECT id FROM events WHERE game_id=? ORDER BY id DESC LIMIT 1", (game_id,)
    ).fetchone()
    if last:
        db.execute("DELETE FROM events WHERE id=?", (last["id"],))
        db.commit()
    return jsonify({"ok": True})


@app.route("/api/games/<int:game_id>/events/decrement", methods=["POST"])
@csrf.exempt
@login_required
def decrement_event(game_id):
    """Remove the most recent event matching a specific player+stat+result."""
    db = get_db()
    ucond, uparams = _uid_cond()
    if not db.execute(f"SELECT id FROM games WHERE id=?{ucond}", [game_id] + uparams).fetchone():
        return jsonify({"error": "forbidden"}), 403
    data      = request.get_json()
    player_id = data.get("player_id")   # None / null = opponent
    stat      = data["stat"]
    result    = data["result"]
    db = get_db()
    if player_id is None:
        row = db.execute(
            "SELECT id FROM events WHERE game_id=? AND player_id IS NULL AND stat=? AND result=? ORDER BY id DESC LIMIT 1",
            (game_id, stat, result)
        ).fetchone()
    else:
        row = db.execute(
            "SELECT id FROM events WHERE game_id=? AND player_id=? AND stat=? AND result=? ORDER BY id DESC LIMIT 1",
            (game_id, player_id, stat, result)
        ).fetchone()
    if row:
        db.execute("DELETE FROM events WHERE id=?", (row["id"],))
        db.commit()
        return jsonify({"ok": True, "removed": True})
    return jsonify({"ok": True, "removed": False})


@app.route("/api/games/<int:game_id>/stats")
@login_required
def live_stats(game_id):
    db = get_db()
    ucond, uparams = _uid_cond()
    if not db.execute(f"SELECT id FROM games WHERE id=?{ucond}", [game_id] + uparams).fetchone():
        return jsonify({"error": "forbidden"}), 403
    set_id_filter = request.args.get("set_id", type=int)

    if set_id_filter:
        events = db.execute(
            "SELECT * FROM events WHERE game_id=? AND set_id=?", (game_id, set_id_filter)
        ).fetchall()
    else:
        events = db.execute("SELECT * FROM events WHERE game_id=?", (game_id,)).fetchall()

    players = db.execute("SELECT * FROM players WHERE game_id=?", (game_id,)).fetchall()
    events  = [dict(e) for e in events]

    result = {}
    for p in players:
        pid   = p["id"]
        pevts = [e for e in events if e["player_id"] == pid]
        result[str(pid)] = {
            "name": p["name"], "number": p["number"],
            "stats": agg_team_stats(pevts),
            "total_events": len(pevts)
        }

    opp_evts = [e for e in events if e["player_id"] is None]
    result["opponent"] = {
        "stats": agg_team_stats(opp_evts),
        "total_events": len(opp_evts)
    }
    return jsonify(result)


# ── Sets API ──────────────────────────────────────────────────────────────────

@app.route("/api/games/<int:game_id>/sets", methods=["GET"])
@login_required
def get_sets(game_id):
    db = get_db()
    ucond, uparams = _uid_cond()
    if not db.execute(f"SELECT id FROM games WHERE id=?{ucond}", [game_id] + uparams).fetchone():
        return jsonify({"error": "forbidden"}), 403
    sets = db.execute(
        "SELECT * FROM sets WHERE game_id=? ORDER BY created_at", (game_id,)
    ).fetchall()
    return jsonify([dict(s) for s in sets])


@app.route("/api/games/<int:game_id>/sets", methods=["POST"])
@csrf.exempt
@login_required
def create_set(game_id):
    db = get_db()
    ucond, uparams = _uid_cond()
    if not db.execute(f"SELECT id FROM games WHERE id=?{ucond}", [game_id] + uparams).fetchone():
        return jsonify({"error": "forbidden"}), 403
    data       = request.get_json()
    set_number = int(data["set_number"])
    set_type   = data.get("set_type", "main")
    # Check if a set with same number+type already exists for this game
    existing = db.execute(
        "SELECT * FROM sets WHERE game_id=? AND set_number=? AND set_type=?",
        (game_id, set_number, set_type)
    ).fetchone()
    if existing:
        return jsonify({"error": "Set already exists"}), 409
    cur = db.execute(
        "INSERT INTO sets (game_id, set_number, set_type, finished, created_at) VALUES (?,?,?,0,?)",
        (game_id, set_number, set_type, datetime.now(UTC).isoformat())
    )
    db.commit()
    new_set = db.execute("SELECT * FROM sets WHERE id=?", (cur.lastrowid,)).fetchone()
    if not new_set:
        return jsonify({"error": "failed to retrieve set"}), 500
    return jsonify(dict(new_set)), 201


@app.route("/api/games/<int:game_id>/sets/<int:set_id>", methods=["DELETE"])
@csrf.exempt
@login_required
def delete_set(game_id, set_id):
    db = get_db()
    ucond, uparams = _uid_cond()
    if not db.execute(f"SELECT id FROM games WHERE id=?{ucond}", [game_id] + uparams).fetchone():
        return jsonify({"error": "forbidden"}), 403
    existing = db.execute(
        "SELECT id FROM sets WHERE id=? AND game_id=?", (set_id, game_id)
    ).fetchone()
    if not existing:
        return jsonify({"error": "Set not found"}), 404
    db.execute("DELETE FROM events WHERE set_id=? AND game_id=?", (set_id, game_id))
    db.execute("DELETE FROM sets WHERE id=? AND game_id=?", (set_id, game_id))
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/games/<int:game_id>/sets/<int:set_id>/finish", methods=["POST"])
@csrf.exempt
@login_required
def finish_set(game_id, set_id):
    db = get_db()
    ucond, uparams = _uid_cond()
    if not db.execute(f"SELECT id FROM games WHERE id=?{ucond}", [game_id] + uparams).fetchone():
        return jsonify({"error": "forbidden"}), 403
    cur = db.execute("UPDATE sets SET finished=1 WHERE id=? AND game_id=?", (set_id, game_id))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "set not found"}), 404
    return jsonify({"ok": True})


@app.route("/api/games/<int:game_id>/sets/<int:set_id>/reopen", methods=["POST"])
@csrf.exempt
@login_required
def reopen_set(game_id, set_id):
    db = get_db()
    ucond, uparams = _uid_cond()
    if not db.execute(f"SELECT id FROM games WHERE id=?{ucond}", [game_id] + uparams).fetchone():
        return jsonify({"error": "forbidden"}), 403
    cur = db.execute("UPDATE sets SET finished=0 WHERE id=? AND game_id=?", (set_id, game_id))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "set not found"}), 404
    return jsonify({"ok": True})



@app.route("/games/<int:game_id>/report")
@login_required
def report(game_id):
    db = get_db()
    ucond, uparams = _uid_cond()
    game    = db.execute(f"SELECT * FROM games WHERE id=?{ucond}", [game_id] + uparams).fetchone()
    if not game:
        return "Game not found", 404
    players = db.execute(
        "SELECT p.* FROM players p"
        " LEFT JOIN player_profiles pp ON pp.id = p.profile_id"
        " WHERE p.game_id=? AND (p.profile_id IS NULL OR pp.is_staff=0)"
        " ORDER BY p.name COLLATE NOCASE",
        (game_id,)
    ).fetchall()
    all_events = [dict(e) for e in db.execute("SELECT * FROM events WHERE game_id=?", (game_id,)).fetchall()]
    sets    = db.execute("SELECT * FROM sets WHERE game_id=? ORDER BY created_at", (game_id,)).fetchall()

    set_id_filter   = request.args.get("set_id",  type=int)
    set_type_filter = request.args.get("type")        # "main" | "reserve" | None

    # Build set-id lookup for type filter
    if set_type_filter in ("main", "reserve"):
        allowed_set_ids = {s["id"] for s in sets if s["set_type"] == set_type_filter}
        events = [e for e in all_events if e["set_id"] in allowed_set_ids]
    elif set_id_filter:
        events = [e for e in all_events if e["set_id"] == set_id_filter]
    else:
        events = all_events

    player_stats = build_player_stats(events, players)
    _display_names = _make_display_names(player_stats)
    for ps, dn in zip(player_stats, _display_names):
        ps["display_name"] = dn

    opp_evts  = [e for e in events if e["player_id"] is None]
    opp_stats = agg_team_stats(opp_evts)

    # Chart.js data
    chart_data = {
        "players": [ps["display_name"] for ps in player_stats],
        "stat_totals": {
            stat: {
                r: [ps["stats"][stat][r] for ps in player_stats]
                for r in results
            }
            for stat, results in STAT_RESULTS.items()
        },
        "fault_pct": {
            stat: [ps["stats"][stat]["fault_pct"] for ps in player_stats]
            for stat in STAT_RESULTS
        },
        "quality": {
            stat: [ps["stats"][stat].get("quality", 0) for ps in player_stats]
            for stat in STAT_QUALITY_WEIGHTS
        },
        "points_pos": {
            "Ace":         [ps["stats"]["serve"]["ace"]   for ps in player_stats],
            "Attack Kill": [ps["stats"]["attack"]["kill"] for ps in player_stats],
            "Block Kill":  [ps["stats"]["block"]["kill"]  for ps in player_stats],
        },
        "points_neg": {
            "Serve Err":   [-ps["stats"]["serve"]["error"]    for ps in player_stats],
            "Attack Err":  [-ps["stats"]["attack"]["error"]   for ps in player_stats],
            "Receive Err": [-ps["stats"]["receive"]["error"]  for ps in player_stats],
            "Fault":       [-ps["stats"]["fault"]["fault"]    for ps in player_stats],
        },
    }

    # Team totals row
    team_totals = {}
    for stat, results in STAT_RESULTS.items():
        team_totals[stat] = {
            r: sum(ps["stats"][stat][r] for ps in player_stats)
            for r in results
        }
        team_totals[stat]["total"] = sum(team_totals[stat][r] for r in results)
        pos = sum(team_totals[stat][r] for r in results if r in STAT_POSITIVE.get(stat, set()))
        neg = sum(team_totals[stat][r] for r in results if r in STAT_NEGATIVE.get(stat, set()))
        team_totals[stat]["raw"]       = pos - neg
        team_totals[stat]["fault_pct"] = round(neg / team_totals[stat]["total"] * 100, 1) if team_totals[stat]["total"] else 0.0
        if stat in STAT_QUALITY_WEIGHTS:
            w = STAT_QUALITY_WEIGHTS[stat]
            weighted = sum(team_totals[stat][r] * w.get(r, 0) for r in results)
            team_totals[stat]["quality"] = round(weighted / team_totals[stat]["total"], 2) if team_totals[stat]["total"] else 0.0

    # Per-set chart data for split-by-set toggle (Main / Reserve filters only)
    per_set_data = []
    if set_type_filter in ("main", "reserve"):
        type_sets = sorted(
            [s for s in sets if s["set_type"] == set_type_filter],
            key=lambda s: s["set_number"]
        )
        for s in type_sets:
            s_events = [e for e in all_events if e["set_id"] == s["id"]]
            s_player_stats = build_player_stats(s_events, players)
            s_chart_data = {
                "players": _display_names,
                "stat_totals": {
                    stat: {
                        r: [ps["stats"][stat][r] for ps in s_player_stats]
                        for r in results
                    }
                    for stat, results in STAT_RESULTS.items()
                },
                "fault_pct": {
                    stat: [ps["stats"][stat]["fault_pct"] for ps in s_player_stats]
                    for stat in STAT_RESULTS
                },
                "quality": {
                    stat: [ps["stats"][stat].get("quality", 0) for ps in s_player_stats]
                    for stat in STAT_QUALITY_WEIGHTS
                },
                "points_pos": {
                    "Ace":         [ps["stats"]["serve"]["ace"]   for ps in s_player_stats],
                    "Attack Kill": [ps["stats"]["attack"]["kill"] for ps in s_player_stats],
                    "Block Kill":  [ps["stats"]["block"]["kill"]  for ps in s_player_stats],
                },
                "points_neg": {
                    "Serve Err":   [-ps["stats"]["serve"]["error"]   for ps in s_player_stats],
                    "Attack Err":  [-ps["stats"]["attack"]["error"]  for ps in s_player_stats],
                    "Receive Err": [-ps["stats"]["receive"]["error"] for ps in s_player_stats],
                    "Fault":       [-ps["stats"]["fault"]["fault"]   for ps in s_player_stats],
                },
            }
            per_set_data.append({
                "id": s["id"],
                "label": f"S{s['set_number']}",
                "chart_data": s_chart_data,
            })

    return render_template(
        "report.html",
        game=game,
        player_stats=player_stats,
        opp_stats=opp_stats,
        stat_results=STAT_RESULTS,
        chart_data=chart_data,
        team_totals=team_totals,
        sets=[dict(s) for s in sets],
        active_set_id=set_id_filter,
        active_set_type=set_type_filter,
        quality_stats=set(STAT_QUALITY_WEIGHTS),
        per_set_data=per_set_data,
    )


@app.route("/seasons")
@login_required
def season_list():
    db = get_db()
    ucond, uparams = _uid_cond()
    seasons = db.execute(
        f"SELECT DISTINCT season FROM games WHERE season != ''{ucond} ORDER BY season DESC",
        uparams
    ).fetchall()
    if seasons:
        return redirect(url_for("season_report", season=seasons[0]["season"]))
    return redirect(url_for("index"))


@app.route("/seasons/<path:season>")
@login_required
def season_report(season):
    db = get_db()
    ucond, uparams = _uid_cond()
    all_seasons = [s["season"] for s in db.execute(
        f"SELECT DISTINCT season FROM games WHERE season != ''{ucond} ORDER BY season DESC",
        uparams
    ).fetchall()]

    active_team = request.args.get("team", type=int)

    # All games in the season (for team list and set-type detection)
    all_season_games = db.execute(
        f"SELECT * FROM games WHERE season=?{ucond} ORDER BY played_at ASC, id ASC",
        [season] + uparams
    ).fetchall()
    if not all_season_games:
        return "Season not found", 404

    team_ids = sorted({g["club_team_id"] for g in all_season_games if g["club_team_id"]})
    teams_rows = db.execute(
        "SELECT id, name, short_name FROM club_teams WHERE id IN (%s)" % ",".join("?" * len(team_ids)),
        team_ids,
    ).fetchall() if team_ids else []
    teams = [dict(r) for r in teams_rows]

    if active_team and active_team in {t["id"] for t in teams}:
        games = [g for g in all_season_games if g["club_team_id"] == active_team]
    else:
        active_team = None
        games = list(all_season_games)

    game_ids = [g["id"] for g in games]
    placeholders = ",".join("?" * len(game_ids))

    all_sets = [dict(s) for s in db.execute(
        f"SELECT * FROM sets WHERE game_id IN ({placeholders}) ORDER BY game_id, created_at",
        game_ids,
    ).fetchall()]

    all_events = [
        dict(e) for e in db.execute(
            f"SELECT * FROM events WHERE game_id IN ({placeholders})", game_ids
        ).fetchall()
    ]

    has_main    = any(s["set_type"] == "main"    for s in all_sets)
    has_reserve = any(s["set_type"] == "reserve" for s in all_sets)

    active_set_type = request.args.get("type")  # "main" | "reserve" | None

    if active_set_type in ("main", "reserve"):
        allowed_set_ids = {s["id"] for s in all_sets if s["set_type"] == active_set_type}
        team_events = [e for e in all_events
                       if e["player_id"] is not None and e["set_id"] in allowed_set_ids]
        # Limit games list to those that actually have sets of the requested type
        games_with_type = {s["game_id"] for s in all_sets if s["set_type"] == active_set_type}
        games = [g for g in games if g["id"] in games_with_type]
    else:
        team_events = [e for e in all_events if e["player_id"] is not None]

    team_kwarg = {"team": active_team} if active_team else {}
    filter_urls = {
        "all":     url_for("season_report", season=season, **team_kwarg),
        "main":    url_for("season_report", season=season, type="main", **team_kwarg),
        "reserve": url_for("season_report", season=season, type="reserve", **team_kwarg),
    }

    if active_set_type:
        # Main / Reserve: one bar per game, skip games with no recorded events
        rows = []
        for g in games:
            g_events = [e for e in team_events if e["game_id"] == g["id"]]
            if not g_events:
                continue
            rows.append({
                "name":      f"vs {g['opponent']}",
                "game_id":   g["id"],
                "played_at": g["played_at"],
                "opponent":  g["opponent"],
                "stats":     agg_team_stats(g_events),
            })
    else:
        # All: aggregate games on the same date into one bar, skip days with no events
        games_by_date = {}
        for g in games:
            games_by_date.setdefault(g["played_at"], []).append(g)
        game_id_to_date = {g["id"]: g["played_at"] for g in games}
        events_by_date = {}
        for e in team_events:
            date = game_id_to_date.get(e["game_id"])
            if date:
                events_by_date.setdefault(date, []).append(e)
        rows = []
        for date in sorted(games_by_date):
            day_games = games_by_date[date]
            day_events = events_by_date.get(date, [])
            if not day_events:
                continue
            opponent = day_games[0]["opponent"]
            rows.append({
                "name":      f"vs {opponent}",
                "game_id":   day_games[0]["id"],
                "played_at": date,
                "opponent":  opponent,
                "stats":     agg_team_stats(day_events),
            })

    season_totals  = agg_team_stats(team_events)
    chart_data_all = build_chart_data(rows)

    # Per-game, per-set chart data for client-side split toggle
    game_set_data = []
    for g in games:
        g_sets = [s for s in all_sets if s["game_id"] == g["id"]]
        if active_set_type in ("main", "reserve"):
            g_sets = [s for s in g_sets if s["set_type"] == active_set_type]
        g_sets.sort(key=lambda s: s["set_number"])
        sets_data = []
        for s in g_sets:
            s_events = [e for e in team_events if e["set_id"] == s["id"]]
            set_label = f"S{s['set_number']}"
            sets_data.append({
                "label":      set_label,
                "chart_data": build_chart_data([{"name": set_label, "stats": agg_team_stats(s_events)}]),
            })
        game_set_data.append({
            "label":     f"vs {g['opponent']}",
            "game_id":   g["id"],
            "played_at": g["played_at"],
            "sets":      sets_data,
        })

    return render_template(
        "season_report.html",
        season=season,
        all_seasons=all_seasons,
        games=[dict(g) for g in games],
        rows=rows,
        season_totals=season_totals,
        stat_results=STAT_RESULTS,
        chart_data_all=chart_data_all,
        quality_stats=set(STAT_QUALITY_WEIGHTS),
        active_set_type=active_set_type,
        has_main=has_main,
        has_reserve=has_reserve,
        filter_urls=filter_urls,
        game_set_data=game_set_data,
        stat_positive={k: list(v) for k, v in STAT_POSITIVE.items()},
        stat_negative={k: list(v) for k, v in STAT_NEGATIVE.items()},
        teams=teams,
        active_team=active_team,
    )


@app.route("/players")
@login_required
def player_report():
    db = get_db()
    active_season    = request.args.get("season", "")
    active_team      = request.args.get("team", type=int)
    active_set_type  = request.args.get("type")
    active_players   = request.args.getlist("player")
    selected_game_ids = set(int(x) for x in request.args.getlist("game") if x.isdigit())

    ucond, uparams = _uid_cond()
    gcond_sub = " AND user_id=?" if ucond else ""
    all_seasons = [s["season"] for s in db.execute(
        f"SELECT DISTINCT season FROM games WHERE season != ''{ucond} ORDER BY season DESC",
        uparams
    ).fetchall()]
    all_game_teams = [dict(r) for r in db.execute(
        f"SELECT ct.id, ct.name, ct.short_name FROM club_teams ct "
        f"WHERE ct.id IN (SELECT DISTINCT club_team_id FROM games "
        f"WHERE club_team_id IS NOT NULL{gcond_sub}) "
        f"ORDER BY ct.name COLLATE NOCASE",
        uparams
    ).fetchall()]

    # Build base params dict (excludes game selection; used for chip URLs)
    def _base_params(**overrides):
        p = {}
        if active_season:    p["season"]    = active_season
        if active_team:      p["team"]      = active_team
        if active_set_type:  p["type"]      = active_set_type
        if active_players:   p["player"]    = list(active_players)
        p.update({k: v for k, v in overrides.items() if v is not None})
        # drop keys explicitly set to "" or empty list
        return {k: v for k, v in p.items() if v != "" and v != []}

    filter_urls = {
        "all":     url_for("player_report", **_base_params(type="")),
        "main":    url_for("player_report", **_base_params(type="main")),
        "reserve": url_for("player_report", **_base_params(type="reserve")),
    }

    # Fetch candidate games (season + game-team filters)
    conditions = list(uparams)
    cond_parts = []
    if ucond:
        cond_parts.append(ucond.lstrip(" AND "))
    if active_season:
        cond_parts.append("season=?")
        conditions.append(active_season)
    if active_team:
        cond_parts.append("club_team_id=?")
        conditions.append(active_team)
    where = ("WHERE " + " AND ".join(cond_parts)) if cond_parts else ""
    params = conditions
    all_candidate_games = db.execute(
        f"SELECT * FROM games {where} ORDER BY played_at ASC, id ASC", params
    ).fetchall()

    candidate_games = [
        {"id": g["id"], "played_at": g["played_at"], "opponent": g["opponent"]}
        for g in all_candidate_games
    ]

    # Determine which games are actually used
    if selected_game_ids:
        games = [g for g in all_candidate_games if g["id"] in selected_game_ids]
    else:
        games = list(all_candidate_games)

    def _render_empty(**extra):
        return render_template(
            "player_report.html",
            players_data=[], players_data_js=[],
            player_chips=[], player_urls={},
            active_players=active_players, is_comparison=False,
            comparison_data_js=None, clear_comparison_url=None,
            all_seasons=all_seasons, all_game_teams=all_game_teams,
            active_season=active_season, active_team=active_team,
            active_set_type=active_set_type,
            has_main=False, has_reserve=False,
            filter_urls=filter_urls,
            candidate_games=candidate_games, selected_game_ids=list(selected_game_ids),
            stat_results=STAT_RESULTS, quality_stats=set(STAT_QUALITY_WEIGHTS),
            stat_positive={k: list(v) for k, v in STAT_POSITIVE.items()},
            stat_negative={k: list(v) for k, v in STAT_NEGATIVE.items()},
            games_count=len(games),
            **extra,
        )

    if not games:
        return _render_empty()

    game_ids = [g["id"] for g in games]
    placeholders = ",".join("?" * len(game_ids))
    all_sets = [dict(s) for s in db.execute(
        f"SELECT * FROM sets WHERE game_id IN ({placeholders})", game_ids
    ).fetchall()]
    all_events = [dict(e) for e in db.execute(
        f"SELECT * FROM events WHERE game_id IN ({placeholders})", game_ids
    ).fetchall()]
    all_players = db.execute(
        "SELECT p.* FROM players p"
        " LEFT JOIN player_profiles pp ON pp.id = p.profile_id"
        f" WHERE p.game_id IN ({placeholders}) AND (p.profile_id IS NULL OR pp.is_staff=0)"
        " ORDER BY p.name COLLATE NOCASE",
        game_ids
    ).fetchall()

    has_main    = any(s["set_type"] == "main"    for s in all_sets)
    has_reserve = any(s["set_type"] == "reserve" for s in all_sets)

    if active_set_type in ("main", "reserve"):
        allowed_set_ids = {s["id"] for s in all_sets if s["set_type"] == active_set_type}
        team_events = [e for e in all_events if e["player_id"] is not None and e["set_id"] in allowed_set_ids]
    else:
        team_events = [e for e in all_events if e["player_id"] is not None]

    # Group player rows by normalized name, optionally filtered to club roster
    name_to_records = {}
    for p in all_players:
        key = p["name"].strip().lower()
        if key not in name_to_records:
            name_to_records[key] = []
        name_to_records[key].append({
            "game_id":   p["game_id"],
            "player_id": p["id"],
            "name":      p["name"],
            "number":    p["number"],
        })

    players_data = []
    for norm_name, records in name_to_records.items():
        pid_set = {r["player_id"] for r in records}
        player_events = [e for e in team_events if e["player_id"] in pid_set]
        if not player_events:
            continue

        display_name   = records[0]["name"].title()
        display_number = records[0]["number"]
        slug = re.sub(r'\W+', '_', norm_name).strip('_') or "player"

        # Build per-game rows in chronological order
        game_rows = []
        for g in games:
            g_pid_set = {r["player_id"] for r in records if r["game_id"] == g["id"]}
            if not g_pid_set:
                continue
            g_events = [e for e in player_events if e["game_id"] == g["id"] and e["player_id"] in g_pid_set]
            if not g_events:
                continue
            game_rows.append({
                "name":      f"vs {g['opponent']}",
                "game_id":   g["id"],
                "played_at": g["played_at"],
                "opponent":  g["opponent"],
                "stats":     agg_team_stats(g_events),
            })

        if not game_rows:
            continue

        # Per-game per-set data for client-side split toggle (main/reserve only)
        player_game_set_data = []
        if active_set_type in ("main", "reserve"):
            for g in games:
                g_pid_set = {r["player_id"] for r in records if r["game_id"] == g["id"]}
                if not g_pid_set:
                    continue
                g_sets = sorted(
                    [s for s in all_sets if s["game_id"] == g["id"] and s["set_type"] == active_set_type],
                    key=lambda s: s["set_number"]
                )
                sets_data = []
                for s in g_sets:
                    s_events = [e for e in player_events
                                if e["game_id"] == g["id"] and e["player_id"] in g_pid_set
                                and e["set_id"] == s["id"]]
                    set_label = f"S{s['set_number']}"
                    sets_data.append({
                        "label":      set_label,
                        "chart_data": build_chart_data([{"name": set_label, "stats": agg_team_stats(s_events)}]),
                    })
                if sets_data:
                    player_game_set_data.append({
                        "label":     f"vs {g['opponent']}",
                        "game_id":   g["id"],
                        "played_at": g["played_at"],
                        "sets":      sets_data,
                    })

        players_data.append({
            "name":               display_name,
            "number":             display_number,
            "slug":               slug,
            "game_rows":          game_rows,
            "totals":             agg_team_stats(player_events),
            "chart_data":         build_chart_data(game_rows),
            "game_set_data":      player_game_set_data,
        })

    players_data.sort(key=lambda p: p["name"].lower())

    # Build player filter chips and toggle URLs
    player_chips = [{"name": p["name"], "number": p["number"], "slug": p["slug"]} for p in players_data]
    _chip_display_names = _make_display_names(player_chips)
    for chip, dn in zip(player_chips, _chip_display_names):
        chip["display_name"] = dn
    valid_slugs = {c["slug"] for c in player_chips}
    active_players = [s for s in active_players if s in valid_slugs]
    if not active_players:
        active_players = [player_chips[0]["slug"]] if player_chips else []

    # Toggle-URL per chip: add slug if absent, remove if already selected
    def _player_toggle_url(slug):
        new_list = sorted(set(active_players).symmetric_difference({slug}))
        return url_for("player_report", **_base_params(player=new_list or []))

    player_urls = {p["slug"]: _player_toggle_url(p["slug"]) for p in player_chips}

    is_comparison = len(active_players) > 1
    active_slugs  = set(active_players)
    players_data_cmp = [p for p in players_data if p["slug"] in active_slugs]

    if is_comparison:
        players_data = players_data_cmp
        comparison_data_js = build_comparison_data(players_data, games)
    else:
        players_data = [p for p in players_data_cmp if p["slug"] == active_players[0]] if active_players else []
        comparison_data_js = None

    clear_comparison_url = (
        url_for("player_report", **_base_params(player=[active_players[0]]))
        if is_comparison and active_players else None
    )

    # Split-by-set only available in single-player mode
    split_available = active_set_type in ("main", "reserve")
    players_data_js = [
        {
            "slug":          p["slug"],
            "name":          p["name"],
            "number":        p["number"],
            "chart_data":    p["chart_data"],
            "game_set_data": p["game_set_data"],
        }
        for p in players_data
    ]

    return render_template(
        "player_report.html",
        players_data=players_data,
        players_data_js=players_data_js,
        player_chips=player_chips,
        player_urls=player_urls,
        active_players=active_players,
        is_comparison=is_comparison,
        comparison_data_js=comparison_data_js,
        clear_comparison_url=clear_comparison_url,
        all_seasons=all_seasons,
        all_game_teams=all_game_teams,
        active_season=active_season,
        active_team=active_team,
        active_set_type=active_set_type,
        has_main=has_main,
        has_reserve=has_reserve,
        filter_urls=filter_urls,
        candidate_games=candidate_games,
        selected_game_ids=list(selected_game_ids),
        stat_results=STAT_RESULTS,
        quality_stats=set(STAT_QUALITY_WEIGHTS),
        stat_positive={k: list(v) for k, v in STAT_POSITIVE.items()},
        stat_negative={k: list(v) for k, v in STAT_NEGATIVE.items()},
        games_count=len(games),
        split_available=split_available,
    )


@app.route("/games/<int:game_id>/export")
@login_required
def export_csv(game_id):
    db = get_db()
    ucond, uparams = _uid_cond()
    game    = db.execute(f"SELECT * FROM games WHERE id=?{ucond}", [game_id] + uparams).fetchone()
    if not game:
        return "Game not found", 404
    players = {p["id"]: p for p in db.execute("SELECT * FROM players WHERE game_id=?", (game_id,)).fetchall()}
    events  = db.execute("SELECT * FROM events WHERE game_id=? ORDER BY id", (game_id,)).fetchall()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["game_id", "team", "opponent", "played_at", "player", "number", "stat", "result", "ts"])
    for e in events:
        if e["player_id"]:
            p = players.get(e["player_id"])
            pname  = p["name"]   if p else "?"
            pnum   = p["number"] if p else "?"
        else:
            pname, pnum = game["opponent"] + " (team)", ""
        writer.writerow([game_id, game["team_name"], game["opponent"], game["played_at"],
                         pname, pnum, e["stat"], e["result"], e["ts"]])

    resp = make_response(output.getvalue())
    resp.headers["Content-Disposition"] = f'attachment; filename="game_{game_id}_stats.csv"'
    resp.headers["Content-Type"] = "text/csv"
    return resp


@app.route("/games/<int:game_id>/edit", methods=["GET", "POST"])
@login_required
def edit_game(game_id):
    db = get_db()
    ucond, uparams = _uid_cond()
    game = db.execute(f"SELECT * FROM games WHERE id=?{ucond}", [game_id] + uparams).fetchone()
    if not game:
        return "Game not found", 404

    all_profiles = [dict(r) for r in db.execute(
        "SELECT id, first_name, last_name, number FROM player_profiles "
        "WHERE status='active' ORDER BY last_name COLLATE NOCASE, first_name COLLATE NOCASE"
    ).fetchall()]

    if request.method == "POST":
        team         = request.form["team_name"].strip()
        club_team_id = request.form.get("club_team_id", type=int)
        opp    = request.form["opponent"].strip()
        played = request.form.get("played_at") or game["played_at"]
        season = request.form.get("season", "").strip()
        cur = db.execute(
            "UPDATE games SET team_name=?, club_team_id=?, opponent=?, played_at=?, season=? WHERE id=?",
            (team, club_team_id, opp, played, season, game_id)
        )
        if cur.rowcount == 0:
            return "Game not found", 404

        db.execute("DELETE FROM players WHERE game_id=?", (game_id,))
        for pid in _collect_profile_ids(request.form.getlist("player_profile_id")):
            profile = db.execute(
                "SELECT first_name, last_name, number FROM player_profiles WHERE id=?",
                (pid,)
            ).fetchone()
            if profile:
                pname = (profile["first_name"] + " " + profile["last_name"]).strip().lower()
                db.execute(
                    "INSERT INTO players (game_id, name, number, profile_id) VALUES (?,?,?,?)",
                    (game_id, pname, profile["number"] or "", pid)
                )
        db.commit()
        return redirect(url_for("index"))

    players = db.execute(
        "SELECT * FROM players WHERE game_id=? ORDER BY name COLLATE NOCASE", (game_id,)
    ).fetchall()
    existing_seasons = [s["season"] for s in db.execute(
        f"SELECT DISTINCT season FROM games WHERE season != ''{ucond} ORDER BY season DESC",
        uparams
    ).fetchall()]
    tcond, tparams = _team_cond()
    club_teams = [dict(r) for r in db.execute(
        f"SELECT id, name, short_name FROM club_teams WHERE 1=1{tcond} ORDER BY name COLLATE NOCASE",
        tparams
    ).fetchall()]
    return render_template("edit_game.html", game=game, players=players,
                           existing_seasons=existing_seasons, all_profiles=all_profiles,
                           club_teams=club_teams)


@app.route("/games/<int:game_id>/delete", methods=["POST"])
@login_required
def delete_game(game_id):
    db = get_db()
    ucond, uparams = _uid_cond()
    if not db.execute(f"SELECT id FROM games WHERE id=?{ucond}", [game_id] + uparams).fetchone():
        return "Game not found", 404
    try:
        db.execute("DELETE FROM events  WHERE game_id=?", (game_id,))
        db.execute("DELETE FROM players WHERE game_id=?", (game_id,))
        db.execute("DELETE FROM games   WHERE id=?",      (game_id,))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return redirect(url_for("index"))


# ── Club Teams ───────────────────────────────────────────────────────────────

@app.route("/teams")
@login_required
def team_list():
    db = get_db()
    tcond, tparams = _team_cond("ct")
    ucond, uparams = _uid_cond()
    q                = request.args.get('q', '').strip()
    active_season_id = request.args.get('season', type=int)
    seasons = db.execute(
        f"SELECT id, name FROM seasons WHERE 1=1{ucond} ORDER BY name DESC", uparams
    ).fetchall()
    valid_season_ids = {s['id'] for s in seasons}
    if active_season_id and active_season_id not in valid_season_ids:
        active_season_id = None
    if active_season_id:
        season_join        = "?"
        season_join_params = [active_season_id]
    else:
        season_join        = "(SELECT season_id FROM club_team_season_info WHERE team_id = ct.id ORDER BY season_id DESC LIMIT 1)"
        season_join_params = []
    extra_conds  = ""
    extra_params = []
    team_id_filter = request.args.get('team_id', type=int)
    if team_id_filter:
        extra_conds += " AND ct.id = ?"
        extra_params += [team_id_filter]
    if q:
        extra_conds += " AND (ct.name LIKE ? OR ct.short_name LIKE ? OR ctsi.short_name LIKE ?)"
        like = '%' + q + '%'
        extra_params += [like, like, like]
    if active_season_id:
        extra_conds += " AND ctsi.season_id IS NOT NULL"
    teams = db.execute(
        f"""SELECT ct.*,
               ctsi.short_name AS season_short_name,
               ctsi.division   AS season_division,
               s.name          AS season_name
            FROM club_teams ct
            LEFT JOIN club_team_season_info ctsi
                   ON ctsi.team_id = ct.id
                  AND ctsi.season_id = {season_join}
            LEFT JOIN seasons s ON s.id = ctsi.season_id
            WHERE 1=1{tcond}{extra_conds}
            ORDER BY COALESCE(NULLIF(ctsi.short_name,''), NULLIF(ct.short_name,''), ct.name) COLLATE NOCASE""",
        season_join_params + tparams + extra_params
    ).fetchall()
    team_player_counts = {}
    team_trainers = {}
    team_non_players = {}
    team_players = {}
    team_can_see_capabilities = {}
    for t in teams:
        if active_season_id:
            season_id_for_team = active_season_id
        else:
            row = db.execute(
                "SELECT season_id FROM club_team_season_info WHERE team_id=? ORDER BY season_id DESC LIMIT 1",
                (t["id"],)
            ).fetchone()
            season_id_for_team = row["season_id"] if row else None
        cnt = db.execute(
            "SELECT COUNT(*) AS c FROM club_team_players WHERE team_id=? AND season_id=?",
            (t["id"], season_id_for_team)
        ).fetchone()["c"]
        team_player_counts[t["id"]] = cnt
        trainers = db.execute(
            "SELECT u.id, u.email FROM users u "
            "JOIN club_team_trainers ctt ON ctt.user_id = u.id "
            "WHERE ctt.team_id=?",
            (t["id"],)
        ).fetchall()
        team_trainers[t["id"]] = [dict(tr) for tr in trainers]
        non_players = db.execute(
            "SELECT ctp.name, ctp.roles FROM club_team_players ctp "
            "WHERE ctp.team_id=? AND ctp.season_id=? "
            "AND ctp.roles IS NOT NULL AND ctp.roles != '' "
            "AND ctp.roles NOT LIKE '%player%' "
            "ORDER BY ctp.name COLLATE NOCASE",
            (t["id"], season_id_for_team)
        ).fetchall()
        team_non_players[t["id"]] = [dict(r) for r in non_players]
        players = db.execute(
            "SELECT ctp.profile_id, ctp.name, COALESCE(pp.number, ctp.number) AS number, ctp.roles, pp.positions FROM club_team_players ctp "
            "LEFT JOIN player_profiles pp ON pp.id = ctp.profile_id "
            "WHERE ctp.team_id=? AND ctp.season_id=? "
            "AND (ctp.roles IS NULL OR ctp.roles = '' OR ctp.roles LIKE '%player%') "
            "ORDER BY ctp.name COLLATE NOCASE",
            (t["id"], season_id_for_team)
        ).fetchall()
        team_players[t["id"]] = [dict(r) for r in players]
        team_can_see_capabilities[t["id"]] = _can_view_team_capabilities(
            db, current_user, t["id"], season_id_for_team
        )
    # Scores are only attached for permitted teams so they never reach the page otherwise
    permitted_ids = [
        p["profile_id"]
        for tid, plist in team_players.items() if team_can_see_capabilities[tid]
        for p in plist if p["profile_id"]
    ]
    overall_scores = _overall_capability_scores(db, list(dict.fromkeys(permitted_ids)))
    for tid, plist in team_players.items():
        if not team_can_see_capabilities[tid]:
            continue
        for p in plist:
            scores = overall_scores.get(p["profile_id"], {})
            p["coach_overall"] = scores.get("coach")
            p["self_overall"] = scores.get("self")
    all_trainers = db.execute(
        "SELECT id, email FROM users WHERE role='trainer' ORDER BY email COLLATE NOCASE"
    ).fetchall()
    return render_template("team_list.html", teams=teams,
                           team_player_counts=team_player_counts,
                           team_trainers=team_trainers,
                           team_non_players=team_non_players,
                           team_players=team_players,
                           team_can_see_capabilities=team_can_see_capabilities,
                           all_trainers=all_trainers,
                           seasons=seasons,
                           active_season_id=active_season_id,
                           team_id_filter=team_id_filter,
                           q=q)


@app.route("/teams/new", methods=["GET", "POST"])
@login_required
def new_team():
    if not can_view_all():
        return "Forbidden", 403
    db = get_db()
    ucond, uparams = _uid_cond()
    seasons = [dict(s) for s in db.execute(
        f"SELECT id, name FROM seasons WHERE 1=1{ucond} ORDER BY name DESC", uparams
    ).fetchall()]
    known_reeks = _known_reeks_from_cache(db)
    if request.method == "POST":
        name             = request.form.get("team_name", "").strip()
        division         = request.form.get("division", "").strip() or None
        short_name       = request.form.get("short_name", "").strip() or None
        federation_reeks = request.form.get("federation_reeks", "").strip() or None
        if not name:
            return render_template("team_form.html", team=None, players=[], all_profiles=[],
                                   seasons=seasons, selected_season_id=None, error="Team name is required.",
                                   known_reeks=known_reeks, team_member_roles=TEAM_MEMBER_ROLES)
        if short_name:
            existing = db.execute(
                "SELECT id FROM club_teams WHERE short_name=?", (short_name,)
            ).fetchone()
            if existing:
                return render_template("team_form.html", team=None, players=[], all_profiles=[],
                                       seasons=seasons, selected_season_id=None,
                                       error="A team with this short name already exists.",
                                       known_reeks=known_reeks, team_member_roles=TEAM_MEMBER_ROLES)
        try:
            cur = db.execute("INSERT INTO club_teams (user_id, name, division, short_name, federation_reeks) VALUES (?,?,?,?,?)", (current_user.id, name, division, short_name, federation_reeks))
            db.commit()
        except sqlite3.IntegrityError:
            db.rollback()
            return render_template("team_form.html", team=None, players=[], all_profiles=[],
                                   seasons=seasons, selected_season_id=None, error="A team with this short name already exists.",
                                   known_reeks=known_reeks, team_member_roles=TEAM_MEMBER_ROLES)
        except Exception:
            db.rollback()
            raise
        if federation_reeks and known_reeks and federation_reeks not in known_reeks:
            flash(f"Reeks code '{federation_reeks}' werd niet gevonden in de gecachte wedstrijdkalender. Conflictdetectie voor dit team kan onvolledig zijn.", "warning")
        return redirect(url_for("edit_team", team_id=cur.lastrowid))
    return render_template("team_form.html", team=None, players=[], all_profiles=[],
                           seasons=seasons, selected_season_id=None, known_reeks=known_reeks, team_member_roles=TEAM_MEMBER_ROLES)


@app.route("/teams/<int:team_id>/edit", methods=["GET", "POST"])
@login_required
def edit_team(team_id):
    db = get_db()
    ucond, uparams = _uid_cond()
    tcond, tparams = _team_cond()
    team = db.execute(f"SELECT * FROM club_teams WHERE id=?{tcond}", [team_id] + tparams).fetchone()
    if not team:
        return "Team not found", 404
    all_profiles = [dict(r) for r in db.execute(
        "SELECT id, first_name, last_name, number FROM player_profiles "
        "WHERE status='active' ORDER BY last_name COLLATE NOCASE, first_name COLLATE NOCASE"
    ).fetchall()]
    seasons = [dict(s) for s in db.execute(
        f"SELECT id, name FROM seasons WHERE 1=1{ucond} ORDER BY name DESC", uparams
    ).fetchall()]
    known_reeks = _known_reeks_from_cache(db)
    if request.method == "POST":
        name             = request.form.get("team_name", "").strip()
        division         = request.form.get("division", "").strip() or None
        short_name       = request.form.get("short_name", "").strip() or None
        federation_reeks = request.form.get("federation_reeks", "").strip() or None
        season_id_str    = request.form.get("season_id", "").strip()
        season_id     = int(season_id_str) if season_id_str.isdigit() else None
        if season_id:
            players = db.execute(
                "SELECT * FROM club_team_players WHERE team_id=? AND season_id=? ORDER BY name COLLATE NOCASE",
                (team_id, season_id)
            ).fetchall()
        else:
            players = db.execute(
                "SELECT * FROM club_team_players WHERE team_id=? AND season_id IS NULL ORDER BY name COLLATE NOCASE",
                (team_id,)
            ).fetchall()
        selected_season_id = season_id
        season_info = {"short_name": short_name, "division": division} if season_id else None
        if not name:
            return render_template("team_form.html", team=team, players=players, all_profiles=all_profiles,
                                   seasons=seasons, selected_season_id=selected_season_id, error="Team name is required.",
                                   known_reeks=known_reeks, season_info=season_info, team_member_roles=TEAM_MEMBER_ROLES)
        if short_name and not season_id:
            existing = db.execute(
                "SELECT id FROM club_teams WHERE short_name=? AND id!=?", (short_name, team_id)
            ).fetchone()
            if existing:
                return render_template("team_form.html", team=team, players=players, all_profiles=all_profiles,
                                       seasons=seasons, selected_season_id=selected_season_id,
                                       error="A team with this short name already exists.",
                                       known_reeks=known_reeks, season_info=season_info, team_member_roles=TEAM_MEMBER_ROLES)
        try:
            if season_id:
                # Only update global team fields; short_name/division are season-specific
                cur = db.execute("UPDATE club_teams SET name=?, federation_reeks=? WHERE id=?", (name, federation_reeks, team_id))
                if cur.rowcount == 0:
                    return "Team not found", 404
                db.execute(
                    "INSERT INTO club_team_season_info (team_id, season_id, short_name, division) VALUES (?,?,?,?) "
                    "ON CONFLICT(team_id, season_id) DO UPDATE SET short_name=excluded.short_name, division=excluded.division",
                    (team_id, season_id, short_name, division)
                )
            else:
                cur = db.execute("UPDATE club_teams SET name=?, division=?, short_name=?, federation_reeks=? WHERE id=?", (name, division, short_name, federation_reeks, team_id))
                if cur.rowcount == 0:
                    return "Team not found", 404
            if season_id:
                db.execute("DELETE FROM club_team_players WHERE team_id=? AND season_id=?", (team_id, season_id))
            else:
                db.execute("DELETE FROM club_team_players WHERE team_id=? AND season_id IS NULL", (team_id,))
            pid_list   = request.form.getlist("player_profile_id")
            roles_list = request.form.getlist("player_roles")
            pid_roles  = {}
            for i, pid_str in enumerate(pid_list):
                pid_str = pid_str.strip()
                if pid_str and int(pid_str) not in pid_roles:
                    r = roles_list[i].strip() if i < len(roles_list) else ""
                    pid_roles[int(pid_str)] = r or "player"
            for pid in _collect_profile_ids(pid_list):
                roles   = pid_roles[pid]
                profile = db.execute(
                    "SELECT first_name, last_name, number FROM player_profiles WHERE id=?",
                    (pid,)
                ).fetchone()
                if profile:
                    pname = (profile["first_name"] + " " + profile["last_name"]).strip().lower()
                    db.execute(
                        "INSERT OR IGNORE INTO club_team_players (team_id, name, number, profile_id, season_id, roles) VALUES (?,?,?,?,?,?)",
                        (team_id, pname, profile["number"] or "", pid, season_id, roles)
                    )
            db.commit()
        except sqlite3.IntegrityError:
            db.rollback()
            return render_template("team_form.html", team=team, players=players, all_profiles=all_profiles,
                                   seasons=seasons, selected_season_id=selected_season_id, error="A team with this short name already exists.",
                                   known_reeks=known_reeks, season_info=season_info, team_member_roles=TEAM_MEMBER_ROLES)
        except Exception:
            db.rollback()
            raise
        if federation_reeks and known_reeks and federation_reeks not in known_reeks:
            flash(f"Reeks code '{federation_reeks}' werd niet gevonden in de gecachte wedstrijdkalender. Conflictdetectie voor dit team kan onvolledig zijn.", "warning")
        return redirect(url_for("team_list"))
    selected_season_id = request.args.get("season_id", type=int)
    season_info = None
    if selected_season_id:
        season_info = db.execute(
            "SELECT short_name, division FROM club_team_season_info WHERE team_id=? AND season_id=?",
            (team_id, selected_season_id)
        ).fetchone()
    if selected_season_id:
        players = db.execute(
            "SELECT * FROM club_team_players WHERE team_id=? AND season_id=? ORDER BY name COLLATE NOCASE",
            (team_id, selected_season_id)
        ).fetchall()
    else:
        players = db.execute(
            "SELECT * FROM club_team_players WHERE team_id=? AND season_id IS NULL ORDER BY name COLLATE NOCASE",
            (team_id,)
        ).fetchall()
    return render_template("team_form.html", team=team, players=players, all_profiles=all_profiles,
                           seasons=seasons, selected_season_id=selected_season_id,
                           known_reeks=known_reeks, season_info=season_info, team_member_roles=TEAM_MEMBER_ROLES)


@app.route("/teams/<int:team_id>/delete", methods=["POST"])
@login_required
def delete_team(team_id):
    if not can_view_all():
        return "Forbidden", 403
    db = get_db()
    if not db.execute("SELECT id FROM club_teams WHERE id=?", (team_id,)).fetchone():
        return "Team not found", 404
    try:
        db.execute("DELETE FROM club_team_players WHERE team_id=?", (team_id,))
        db.execute("DELETE FROM club_team_trainers WHERE team_id=?", (team_id,))
        db.execute("DELETE FROM club_teams WHERE id=?", (team_id,))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return redirect(url_for("team_list"))


@app.route("/teams/<int:team_id>/positions")
@login_required
def team_positions(team_id):
    db = get_db()
    tcond, tparams = _team_cond()
    team = db.execute(f"SELECT * FROM club_teams WHERE id=?{tcond}", [team_id] + tparams).fetchone()
    if not team:
        return "Team not found", 404

    season_row = db.execute(
        "SELECT season_id FROM club_team_season_info WHERE team_id=? ORDER BY season_id DESC LIMIT 1",
        (team_id,)
    ).fetchone()
    season_id = season_row["season_id"] if season_row else None

    roster = db.execute(
        "SELECT ctp.profile_id, ctp.name, pp.number, pp.positions FROM club_team_players ctp "
        "LEFT JOIN player_profiles pp ON pp.id = ctp.profile_id "
        "WHERE ctp.team_id=? AND ctp.season_id IS ? AND ctp.profile_id IS NOT NULL "
        "AND (ctp.roles IS NULL OR ctp.roles = '' OR ctp.roles LIKE '%player%') "
        "ORDER BY ctp.name COLLATE NOCASE",
        (team_id, season_id)
    ).fetchall()
    profile_ids = [r["profile_id"] for r in roster]
    positions_by_player = {
        r["profile_id"]: {p.strip() for p in (r["positions"] or "").split(",") if p.strip()}
        for r in roster
    }

    # Per-capability score = mean of each rater's latest submission (see _capability_averages)
    averages = _capability_averages(db, profile_ids)
    scores_by_player = {
        pid: {cap: bucket["raw"] for cap, bucket in averages.get(pid, {}).items()}
        for pid in profile_ids
    }

    weights = _get_position_weights(db)

    capabilities = _get_capabilities(db)
    cap_labels = {cap["key"]: cap["label_nl"] for cap in capabilities}
    technical_caps = [cap for cap in capabilities if cap["category"] == "technical"]
    technical_cap_labels = [cap["label_nl"] for cap in technical_caps]
    # Compare-players radar: technical scores only, in a stable order matching technical_cap_labels
    compare_scores = {
        pid: [scores_by_player.get(pid, {}).get(cap["key"]) for cap in technical_caps]
        for pid in profile_ids
    }

    rankings = {}
    heatmap = {}
    heatmap_caps_seen = set()
    for position in POSITIONS:
        pos_weights = weights.get(position, {})
        ranked = []
        eligible_scores = {}
        profile_pos = POSITION_TO_PROFILE_POS.get(position, position)
        for r in roster:
            if profile_pos not in positions_by_player.get(r["profile_id"], set()):
                continue
            player_scores = scores_by_player.get(r["profile_id"], {})
            num = 0.0
            den = 0.0
            breakdown = []
            for cap, w in pos_weights.items():
                score = player_scores.get(cap)
                if w > 0 and score is not None:
                    contribution = w * score
                    num += contribution
                    den += w
                    breakdown.append({
                        "weight": w, "label": cap_labels.get(cap, cap), "score": score,
                        "contribution": contribution,
                    })
                    eligible_scores.setdefault(cap, []).append(score)
            raw = (num / den) if den > 0 else None
            # fixed order (by weight) so the same capability lines up when comparing two players' popovers
            breakdown.sort(key=lambda b: -b["weight"])
            for b in breakdown:
                b["contribution_pct"] = round(b["contribution"] / num * 100) if num else 0
                b["heat_class"] = _heat_class(b["score"])
                b["is_top"] = False
            if num > 0:
                for b in sorted(breakdown, key=lambda b: -b["contribution"])[:3]:
                    b["is_top"] = True
            tooltip_lines = [f"{b['label']}: gewicht {b['weight']}, score {b['score']}" for b in breakdown]
            if raw is not None:
                tooltip_lines.append(f"Gewogen gemiddelde: {raw:.1f}")
            ranked.append({
                "profile_id":   r["profile_id"],
                "name":         r["name"],
                "number":       r["number"],
                "score":        int(round(raw / 5) * 5) if raw is not None else None,
                "raw_score":    raw,
                "breakdown":    breakdown,
                "tooltip_text": "\n".join(tooltip_lines),
            })
        ranked.sort(key=lambda p: (p["raw_score"] is None, -(p["raw_score"] or 0)))
        rankings[position] = ranked

        # Weak-spot heatmap: roster-average score per capability, among players who play this position
        pos_heat = {}
        for cap, w in pos_weights.items():
            if w <= 0:
                continue
            heatmap_caps_seen.add(cap)
            scores_list = eligible_scores.get(cap, [])
            avg = sum(scores_list) / len(scores_list) if scores_list else None
            pos_heat[cap] = {
                "avg":     avg,
                "rounded": int(round(avg / 5) * 5) if avg is not None else None,
                "weight":  w,
                "heat_class": _heat_class(avg),
            }
        heatmap[position] = pos_heat
    heatmap_caps = [cap["key"] for cap in capabilities if cap["key"] in heatmap_caps_seen]

    # Kapitein: manual drag order shortlist; the rest are offered in an
    # "add" dropdown so the coach can swap someone in/out
    captain_order_ids = [r["profile_id"] for r in db.execute(
        "SELECT profile_id FROM club_team_captain_order WHERE team_id=? ORDER BY sort_order",
        (team_id,)
    ).fetchall()]
    roster_by_id = {r["profile_id"]: r for r in roster}
    captain_ordered = [roster_by_id[pid] for pid in captain_order_ids if pid in roster_by_id]
    captain_configured = db.execute(
        "SELECT 1 FROM club_team_captain_configured WHERE team_id=?", (team_id,)
    ).fetchone()
    if captain_configured:
        # an explicit order was saved before (even an emptied-out one) — never
        # auto-fill missing slots with other roster players, or removing
        # everyone would just bring players back in
        captain_shortlist = captain_ordered
    else:
        # nothing saved yet — default the shortlist to the full roster
        captain_shortlist = list(roster)
    shortlist_ids = {p["profile_id"] for p in captain_shortlist}
    captain_available = sorted(
        (r for r in roster if r["profile_id"] not in shortlist_ids),
        key=lambda r: r["name"]
    )

    return render_template("team_positions.html",
        team=team,
        rankings=rankings,
        heatmap=heatmap,
        heatmap_caps=heatmap_caps,
        cap_labels=cap_labels,
        technical_cap_labels=technical_cap_labels,
        compare_scores=compare_scores,
        captain_shortlist=captain_shortlist,
        captain_available=captain_available,
        POSITIONS=POSITIONS,
        POSITION_NL=POSITION_NL,
    )


@app.route("/teams/<int:team_id>/capabilities")
@login_required
def team_capabilities(team_id):
    db = get_db()
    tcond, tparams = _team_cond()
    team = db.execute(f"SELECT * FROM club_teams WHERE id=?{tcond}", [team_id] + tparams).fetchone()
    if not team:
        return "Team not found", 404

    season_row = db.execute(
        "SELECT season_id FROM club_team_season_info WHERE team_id=? ORDER BY season_id DESC LIMIT 1",
        (team_id,)
    ).fetchone()
    season_id = season_row["season_id"] if season_row else None
    if not _can_view_team_capabilities(db, current_user, team_id, season_id):
        abort(403)

    view = request.args.get("view", "self")
    if view not in CAPABILITY_VIEWS:
        view = "self"

    roster = db.execute(
        "SELECT ctp.profile_id, ctp.name, COALESCE(pp.number, ctp.number) AS number FROM club_team_players ctp "
        "LEFT JOIN player_profiles pp ON pp.id = ctp.profile_id "
        "WHERE ctp.team_id=? AND ctp.season_id IS ? AND ctp.profile_id IS NOT NULL "
        "AND (ctp.roles IS NULL OR ctp.roles = '' OR ctp.roles LIKE '%player%') "
        "ORDER BY ctp.name COLLATE NOCASE",
        (team_id, season_id)
    ).fetchall()
    matrix = _team_capability_matrix(db, [dict(r) for r in roster])

    reports = []
    for r in db.execute(
        "SELECT id, title, report_date, content_md FROM team_capability_reports "
        "WHERE team_id=? ORDER BY report_date DESC, id DESC", (team_id,)
    ).fetchall():
        reports.append({
            "id": r["id"], "title": r["title"], "report_date": r["report_date"],
            "html": _render_markdown(r["content_md"]),
        })

    return render_template(
        "team_capabilities.html", team=team, view=view, matrix=matrix, reports=reports,
        today=datetime.now(UTC).strftime("%Y-%m-%d"),
    )


MAX_CAPABILITY_REPORT_BYTES = 1024 * 1024

# CommonMark + GFM tables/strikethrough. Raw HTML is escaped (html=False) and unsafe link schemes are
# rejected by the parser, so the rendered output is safe to mark as such in templates.
_report_md = markdown_it.MarkdownIt("commonmark", {"html": False, "breaks": False}).enable(["table", "strikethrough"])

def _render_markdown(text):
    # The report title is already shown in the row header, so a leading "# Title" would repeat it
    text = re.sub(r"\A\s*#[ \t]+[^\n]*\n?", "", text, count=1)
    html = _report_md.render(text)
    return html.replace("<table>", '<div class="table-scroll-wrap"><table>').replace("</table>", "</table></div>")

def _capability_report_access(db, team_id):
    """Returns the team row if the current user may manage its capability reports, else None (404) / aborts (403)."""
    tcond, tparams = _team_cond()
    team = db.execute(f"SELECT * FROM club_teams WHERE id=?{tcond}", [team_id] + tparams).fetchone()
    if not team:
        return None
    season_row = db.execute(
        "SELECT season_id FROM club_team_season_info WHERE team_id=? ORDER BY season_id DESC LIMIT 1",
        (team_id,)
    ).fetchone()
    if not _can_view_team_capabilities(db, current_user, team_id, season_row["season_id"] if season_row else None):
        abort(403)
    return team

def _read_report_upload(file_storage):
    """Returns (text, error); text is None when no file was supplied."""
    if not file_storage or not file_storage.filename:
        return None, None
    if not file_storage.filename.lower().endswith((".md", ".markdown", ".txt")):
        return None, "Alleen .md-bestanden zijn toegestaan."
    raw = file_storage.read(MAX_CAPABILITY_REPORT_BYTES + 1)
    if len(raw) > MAX_CAPABILITY_REPORT_BYTES:
        return None, "Bestand is te groot (max 1 MB)."
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, "Bestand moet UTF-8 gecodeerd zijn."
    if not text.strip():
        return None, "Bestand is leeg."
    return text, None

def _parse_report_date(value):
    try:
        return datetime.strptime((value or "").strip(), "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return None

def _default_report_title(text, filename):
    m = re.search(r"^#\s+(.+?)\s*#*\s*$", text or "", re.MULTILINE)
    if m:
        return m.group(1)[:200]
    return os.path.splitext(os.path.basename(filename or ""))[0][:200] or "Analyse"

@app.route("/teams/<int:team_id>/capabilities/reports", methods=["POST"])
@login_required
def team_capability_report_add(team_id):
    db = get_db()
    if not _capability_report_access(db, team_id):
        return "Team not found", 404
    back = url_for("team_capabilities", team_id=team_id, view=request.form.get("view") or "self")
    text, err = _read_report_upload(request.files.get("md_file"))
    if err or text is None:
        flash(err or "Kies een .md-bestand om te uploaden.", "error")
        return redirect(back)
    report_date = _parse_report_date(request.form.get("report_date"))
    if not report_date:
        flash("Ongeldige datum.", "error")
        return redirect(back)
    title = (request.form.get("title") or "").strip()[:200] or _default_report_title(text, request.files["md_file"].filename)
    db.execute(
        "INSERT INTO team_capability_reports (team_id, title, report_date, content_md, created_at, created_by) "
        "VALUES (?,?,?,?,?,?)",
        (team_id, title, report_date, text, datetime.now(UTC).isoformat(), current_user.id)
    )
    db.commit()
    flash("Analyse toegevoegd.", "success")
    return redirect(back)

@app.route("/teams/<int:team_id>/capabilities/reports/<int:report_id>/update", methods=["POST"])
@login_required
def team_capability_report_update(team_id, report_id):
    db = get_db()
    if not _capability_report_access(db, team_id):
        return "Team not found", 404
    back = url_for("team_capabilities", team_id=team_id, view=request.form.get("view") or "self")
    row = db.execute(
        "SELECT id, title FROM team_capability_reports WHERE id=? AND team_id=?", (report_id, team_id)
    ).fetchone()
    if not row:
        return "Report not found", 404
    report_date = _parse_report_date(request.form.get("report_date"))
    if not report_date:
        flash("Ongeldige datum.", "error")
        return redirect(back)
    title = (request.form.get("title") or "").strip()[:200] or row["title"]
    text, err = _read_report_upload(request.files.get("md_file"))
    if err:
        flash(err, "error")
        return redirect(back)
    now = datetime.now(UTC).isoformat()
    if text is not None:
        cur = db.execute(
            "UPDATE team_capability_reports SET title=?, report_date=?, content_md=?, updated_at=? "
            "WHERE id=? AND team_id=?", (title, report_date, text, now, report_id, team_id)
        )
    else:
        cur = db.execute(
            "UPDATE team_capability_reports SET title=?, report_date=?, updated_at=? "
            "WHERE id=? AND team_id=?", (title, report_date, now, report_id, team_id)
        )
    if cur.rowcount == 0:
        return "Report not found", 404
    db.commit()
    flash("Analyse bijgewerkt.", "success")
    return redirect(back)

@app.route("/teams/<int:team_id>/capabilities/reports/<int:report_id>/delete", methods=["POST"])
@login_required
def team_capability_report_delete(team_id, report_id):
    db = get_db()
    if not _capability_report_access(db, team_id):
        return "Team not found", 404
    cur = db.execute(
        "DELETE FROM team_capability_reports WHERE id=? AND team_id=?", (report_id, team_id)
    )
    if cur.rowcount == 0:
        return "Report not found", 404
    db.commit()
    flash("Analyse verwijderd.", "success")
    return redirect(url_for("team_capabilities", team_id=team_id, view=request.form.get("view") or "self"))

def _report_download_filename(team, report, ext):
    raw = f"analyse {team['short_name'] or team['name']} {report['report_date']} {report['title']}"
    ascii_text = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")[:80] or "analyse"
    return f"{slug}.{ext}"

@app.route("/teams/<int:team_id>/capabilities/reports/<int:report_id>/download")
@login_required
def team_capability_report_download(team_id, report_id):
    db = get_db()
    team = _capability_report_access(db, team_id)
    if not team:
        return "Team not found", 404
    report = db.execute(
        "SELECT id, title, report_date, content_md FROM team_capability_reports WHERE id=? AND team_id=?",
        (report_id, team_id)
    ).fetchone()
    if not report:
        return "Report not found", 404

    fmt = request.args.get("format", "html")
    if fmt == "md":
        resp = make_response(report["content_md"])
        resp.headers["Content-Type"] = "text/markdown; charset=utf-8"
    else:
        fmt = "html"
        resp = make_response(render_template(
            "team_capability_report_export.html", team=team, report=report,
            body=_render_markdown(report["content_md"]),
        ))
        resp.headers["Content-Type"] = "text/html; charset=utf-8"
    resp.headers["Content-Disposition"] = f'attachment; filename="{_report_download_filename(team, report, fmt)}"'
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@app.route("/teams/<int:team_id>/captain-order", methods=["POST"])
@login_required
def team_captain_order(team_id):
    db = get_db()
    tcond, tparams = _team_cond()
    if not db.execute(f"SELECT id FROM club_teams WHERE id=?{tcond}", [team_id] + tparams).fetchone():
        return "Team not found", 404
    profile_ids = request.form.getlist("profile_id", type=int)
    now = datetime.now(UTC).isoformat()
    try:
        db.execute("DELETE FROM club_team_captain_order WHERE team_id=?", (team_id,))
        for sort_order, profile_id in enumerate(profile_ids):
            db.execute(
                "INSERT INTO club_team_captain_order (team_id, profile_id, sort_order, updated_at, updated_by) "
                "VALUES (?,?,?,?,?)",
                (team_id, profile_id, sort_order, now, current_user.id)
            )
        db.execute(
            "INSERT OR IGNORE INTO club_team_captain_configured (team_id) VALUES (?)", (team_id,)
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return redirect(url_for("team_positions", team_id=team_id))


@app.route("/api/teams/<int:team_id>/players")
@login_required
def api_team_players(team_id):
    db = get_db()
    tcond, tparams = _team_cond()
    if not db.execute(f"SELECT id FROM club_teams WHERE id=?{tcond}", [team_id] + tparams).fetchone():
        return jsonify({"error": "forbidden"}), 403
    season_id = request.args.get("season_id", type=int)
    role_filter = "AND (ctp.roles IS NULL OR ctp.roles = '' OR (',' || ctp.roles || ',') LIKE '%,player,%')"
    if season_id is not None:
        players = db.execute(
            "SELECT ctp.name, COALESCE(pp.number, ctp.number) AS number, ctp.profile_id FROM club_team_players ctp "
            "LEFT JOIN player_profiles pp ON pp.id = ctp.profile_id "
            f"WHERE ctp.team_id=? AND ctp.season_id=? {role_filter} ORDER BY ctp.name COLLATE NOCASE",
            (team_id, season_id)
        ).fetchall()
    else:
        players = db.execute(
            "SELECT ctp.name, COALESCE(pp.number, ctp.number) AS number, ctp.profile_id FROM club_team_players ctp "
            "LEFT JOIN player_profiles pp ON pp.id = ctp.profile_id "
            f"WHERE ctp.team_id=? AND ctp.season_id IS NULL {role_filter} ORDER BY ctp.name COLLATE NOCASE",
            (team_id,)
        ).fetchall()
    return jsonify([dict(p) for p in players])


@app.route("/api/seasons", methods=["POST"])
@csrf.exempt
@login_required
def api_create_season():
    data = request.get_json()
    name = (data.get("name") or "").strip()
    if not re.match(r'^S\d{2}-\d{2}$', name):
        return jsonify({"error": "Season name must match format Sxx-yy (e.g. S25-26)"}), 400
    db = get_db()
    try:
        cur = db.execute("INSERT INTO seasons (user_id, name) VALUES (?,?)", (current_user.id, name))
        db.commit()
        return jsonify({"id": cur.lastrowid, "name": name}), 201
    except sqlite3.IntegrityError:
        existing = db.execute(
            "SELECT id FROM seasons WHERE user_id=? AND name=?", (current_user.id, name)
        ).fetchone()
        return jsonify({"id": existing["id"] if existing else None, "name": name}), 409


@app.route("/api/profiles/<int:profile_id>", methods=["PATCH"])
@csrf.exempt
@login_required
def api_patch_profile(profile_id):
    if not can_view_all():
        return jsonify({"error": "Forbidden"}), 403
    db = get_db()
    if not db.execute("SELECT id FROM player_profiles WHERE id=?", (profile_id,)).fetchone():
        return jsonify({"error": "Not found"}), 404
    data = request.get_json(silent=True) or {}
    field = data.get("field", "")
    value = data.get("value")
    ALLOWED = {"number", "status", "date_of_birth"}
    if field not in ALLOWED:
        return jsonify({"error": "Field not editable"}), 400
    if field == "status":
        VALID_STATUSES = ("active", "inactive", "injured", "prospect", "trial", "unknown")
        if value not in VALID_STATUSES:
            return jsonify({"error": "Invalid status"}), 400
    elif field == "date_of_birth":
        if value:
            if not re.match(r'^\d{4}-\d{2}-\d{2}$', str(value)):
                return jsonify({"error": "Invalid date format"}), 400
        else:
            value = None
    elif field == "number":
        value = str(value).strip() if value is not None else None
        if value == "":
            value = None
    now = datetime.now(UTC).isoformat()
    cur = db.execute(
        f"UPDATE player_profiles SET {field}=?, updated_at=? WHERE id=?",
        (value, now, profile_id)
    )
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "Not found"}), 404
    return jsonify({"ok": True, "field": field, "value": value})


# ── admin ─────────────────────────────────────────────────────────────────────

@app.route("/admin/users")
@login_required
def admin_users():
    if not can_view_all():
        return "Forbidden", 403
    db = get_db()
    users = db.execute(
        "SELECT id, email, role, created_at, profile_id FROM users ORDER BY email"
    ).fetchall()
    profiles = db.execute(
        "SELECT id, first_name, last_name FROM player_profiles ORDER BY last_name, first_name"
    ).fetchall()
    return render_template("admin_users.html", users=users, profiles=profiles)


@app.route("/admin/users/<int:user_id>/role", methods=["POST"])
@login_required
def admin_set_role(user_id):
    if not is_admin():
        return "Forbidden", 403
    new_role = request.form.get("role")
    if new_role not in ("trainer", "coordinator", "admin"):
        return "Invalid role", 400
    db = get_db()
    cur = db.execute("UPDATE users SET role=? WHERE id=?", (new_role, user_id))
    db.commit()
    if cur.rowcount == 0:
        return "User not found", 404
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<int:user_id>/delete", methods=["POST"])
@login_required
def admin_delete_user(user_id):
    if not is_admin():
        return "Forbidden", 403
    if user_id == current_user.id:
        flash("U kunt uw eigen account niet verwijderen.", "error")
        return redirect(url_for("admin_users"))
    db = get_db()
    if not db.execute("SELECT id FROM users WHERE id=?", (user_id,)).fetchone():
        return "User not found", 404
    db.execute("DELETE FROM club_team_trainers WHERE user_id=?", (user_id,))
    db.execute("DELETE FROM users WHERE id=?", (user_id,))
    db.commit()
    flash("Gebruiker verwijderd.", "success")
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<int:user_id>/profile", methods=["POST"])
@login_required
def admin_link_profile(user_id):
    if not can_view_all():
        return "Forbidden", 403
    db = get_db()
    if not db.execute("SELECT id FROM users WHERE id=?", (user_id,)).fetchone():
        return "User not found", 404
    profile_id_raw = request.form.get("profile_id", "").strip()
    profile_id = int(profile_id_raw) if profile_id_raw else None
    if profile_id is not None:
        if not db.execute("SELECT id FROM player_profiles WHERE id=?", (profile_id,)).fetchone():
            return "Profile not found", 404
    db.execute("UPDATE users SET profile_id=? WHERE id=?", (profile_id, user_id))
    db.commit()
    return redirect(url_for("admin_users"))


@app.route("/admin/backup/download")
@login_required
def admin_backup_download():
    if not is_admin():
        return "Forbidden", 403
    import tempfile
    today = datetime.now().strftime("%Y-%m-%d")
    tmp_path = tempfile.mktemp(suffix=".db")
    try:
        src = sqlite3.connect(DATABASE)
        dst = sqlite3.connect(tmp_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        with open(tmp_path, "rb") as f:
            data = f.read()
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
    resp = make_response(data)
    resp.headers["Content-Disposition"] = f'attachment; filename="stats_{today}.db"'
    resp.headers["Content-Type"] = "application/octet-stream"
    return resp


# ── Roster / Player Profiles ──────────────────────────────────────────────────

@app.route("/roster")
@login_required
def roster_list():
    db = get_db()

    if request.args.get("reset"):
        resp = redirect(url_for("roster_list"))
        resp.delete_cookie("roster_filters")
        return resp
    if not request.query_string and request.cookies.get("roster_filters"):
        return redirect(request.path + "?" + request.cookies.get("roster_filters"))

    q         = request.args.get("q", "").strip()
    status    = request.args.get("status", "")
    position  = request.args.get("position", "")
    tag       = request.args.get("tag", "").strip()
    team_raw  = request.args.get("team", "").strip()
    team      = "none" if team_raw == "none" else (int(team_raw) if team_raw.isdigit() else None)
    group     = request.args.get("group", type=int)
    season_id = request.args.get("season_id", type=int)
    role      = request.args.get("role", "").strip()

    sql    = "SELECT * FROM player_profiles WHERE 1=1"
    params = []
    if q:
        sql    += " AND (first_name || ' ' || last_name LIKE ?)"
        params += [f"%{q}%"]
    if status:
        sql    += " AND status=?"
        params += [status]
    if position:
        sql    += " AND (',' || positions || ',') LIKE ?"
        params += [f"%,{position},%"]
    if tag:
        sql    += ' AND tags LIKE ?'
        params += [f'%"{tag}"%']
    if team == "none":
        sql    += " AND id NOT IN (SELECT profile_id FROM club_team_players WHERE profile_id IS NOT NULL)"
    elif team and season_id:
        sql    += " AND id IN (SELECT profile_id FROM club_team_players WHERE team_id=? AND season_id=? AND profile_id IS NOT NULL)"
        params += [team, season_id]
    elif team:
        sql    += " AND id IN (SELECT profile_id FROM club_team_players WHERE team_id=? AND profile_id IS NOT NULL)"
        params += [team]
    elif season_id:
        sql    += " AND id IN (SELECT profile_id FROM club_team_players WHERE season_id=? AND profile_id IS NOT NULL)"
        params += [season_id]
    if group:
        sql    += " AND id IN (SELECT player_id FROM training_group_players WHERE group_id=?)"
        params += [group]
    if role:
        sql    += " AND id IN (SELECT profile_id FROM club_team_players WHERE profile_id IS NOT NULL AND (',' || COALESCE(roles,'') || ',') LIKE ?)"
        params += [f"%,{role},%"]
    sql += " ORDER BY last_name, first_name"
    profiles = db.execute(sql, params).fetchall()

    # Attach teams to each profile (season-filtered when a season is active)
    teams_by_pid = {}
    if season_id:
        teams_rows = db.execute(
            "SELECT ctp.profile_id, ct.id, ct.name, "
            "COALESCE(ctsi.short_name, ct.short_name) AS short_name, ctp.roles, ctp.season_id "
            "FROM club_team_players ctp "
            "JOIN club_teams ct ON ct.id = ctp.team_id "
            "LEFT JOIN club_team_season_info ctsi ON ctsi.team_id = ctp.team_id AND ctsi.season_id = ctp.season_id "
            "WHERE ctp.profile_id IS NOT NULL AND ctp.season_id=?",
            (season_id,)
        ).fetchall()
    else:
        # Show each team once — latest season per (team, player)
        teams_rows = db.execute(
            "SELECT ctp.profile_id, ct.id, ct.name, "
            "COALESCE(ctsi.short_name, ct.short_name) AS short_name, ctp.roles, ctp.season_id "
            "FROM club_team_players ctp "
            "JOIN club_teams ct ON ct.id = ctp.team_id "
            "LEFT JOIN club_team_season_info ctsi ON ctsi.team_id = ctp.team_id AND ctsi.season_id = ctp.season_id "
            "WHERE ctp.profile_id IS NOT NULL "
            "AND (ctp.season_id IS NULL OR ctp.season_id = ("
            "  SELECT MAX(ctp2.season_id) FROM club_team_players ctp2 "
            "  WHERE ctp2.team_id = ctp.team_id AND ctp2.profile_id = ctp.profile_id"
            "))"
        ).fetchall()
    for row in teams_rows:
        teams_by_pid.setdefault(row["profile_id"], []).append({"id": row["id"], "name": row["name"], "short_name": row["short_name"], "roles": row["roles"], "season_id": row["season_id"]})

    ucond, uparams = _uid_cond()
    all_seasons = [dict(s) for s in db.execute(
        f"SELECT id, name FROM seasons WHERE 1=1{ucond} ORDER BY name DESC", uparams
    ).fetchall()]
    all_teams  = db.execute("SELECT id, name, short_name FROM club_teams ORDER BY COALESCE(NULLIF(short_name,''), name) COLLATE NOCASE").fetchall()
    all_groups = db.execute("SELECT id, name FROM training_groups ORDER BY name").fetchall()

    # Collect all distinct tags for the filter dropdown
    all_tags_set = set()
    for row in db.execute("SELECT tags FROM player_profiles WHERE tags IS NOT NULL").fetchall():
        try:
            for t in (json.loads(row["tags"]) or []):
                if t:
                    all_tags_set.add(t.strip())
        except Exception:
            pass
    all_tags = sorted(all_tags_set)

    resp = make_response(render_template("roster_list.html",
        profiles=profiles,
        teams_by_pid=teams_by_pid,
        teams=all_teams,
        groups=all_groups,
        seasons=all_seasons,
        all_tags=all_tags,
        q_filter=q,
        status_filter=status,
        position_filter=position,
        tag_filter=tag,
        team_filter=team,
        group_filter=group,
        season_filter=season_id,
        role_filter=role,
    ))
    if request.query_string:
        resp.set_cookie(
            "roster_filters", request.query_string.decode("utf-8"),
            max_age=60 * 60 * 24 * 180, samesite="Lax",
        )
    return resp


@app.route("/roster/new", methods=["GET", "POST"])
@login_required
def roster_new():
    if not can_view_all():
        return "Forbidden", 403
    if request.method == "POST":
        first = request.form.get("first_name", "").strip()
        last  = request.form.get("last_name", "").strip()
        if not first or not last:
            return render_template("roster_form.html", profile=None, error="First and last name are required.")
        new_id = _save_profile(request.form)
        return redirect(url_for("roster_detail", profile_id=new_id))
    return render_template("roster_form.html", profile=None, error=None)


@app.route("/roster/import", methods=["GET", "POST"])
@login_required
def roster_import():
    if not can_view_all():
        return "Forbidden", 403
    if request.method == "POST":
        if "csv_file" in request.files and request.files["csv_file"].filename:
            # Step 1: parse CSV and store preview in session
            f = request.files["csv_file"]
            try:
                content = f.read().decode("utf-8-sig")
                reader  = csv.DictReader(io.StringIO(content))
                rows = []
                for row_dict in reader:
                    first = row_dict.get("first_name", "").strip()
                    last  = row_dict.get("last_name", "").strip()
                    if not first and not last:
                        continue
                    status = (row_dict.get("status", "") or "active").strip()
                    if status not in ("active", "prospect", "trial", "unknown", "inactive"):
                        status = "active"
                    tags_raw = (row_dict.get("tags", "") or "").strip()
                    tags = json.dumps([t.strip() for t in tags_raw.split(",") if t.strip()]) if tags_raw else None
                    rows.append({
                        "first_name":    first,
                        "last_name":     last,
                        "date_of_birth": (row_dict.get("date_of_birth", "") or "").strip() or None,
                        "number":        (row_dict.get("number", "") or "").strip() or None,
                        "status":        status,
                        "positions":     (row_dict.get("positions", "") or "").strip() or None,
                        "tags":          tags,
                        "federation_id": (row_dict.get("federation_id", "") or "").strip() or None,
                    })
            except Exception:
                return "CSV parse error — ensure file is UTF-8 encoded.", 400
            # Flag duplicates: existing DB names + within-file duplicates
            db = get_db()
            existing_norms = {
                r[0] for r in db.execute(
                    "SELECT lower(first_name) || ' ' || lower(last_name) FROM player_profiles"
                ).fetchall()
            }
            seen_in_file = set()
            for row in rows:
                norm = (row["first_name"] + " " + row["last_name"]).strip().lower()
                row["_norm"]      = norm
                row["_duplicate"] = norm in existing_norms or norm in seen_in_file
                seen_in_file.add(norm)
            session["import_preview"] = rows
            return redirect(url_for("roster_import"))
        if request.form.get("confirm_import") == "1":
            # Step 2: insert non-duplicate rows
            rows     = session.pop("import_preview", [])
            inserted = 0
            skipped  = 0
            if not rows:
                return redirect(url_for("roster_list"))
            db  = get_db()
            now = datetime.now(UTC).isoformat()
            try:
                for row in rows:
                    if row.get("_duplicate"):
                        skipped += 1
                        continue
                    db.execute(
                        "INSERT INTO player_profiles "
                        "(first_name, last_name, date_of_birth, number, status, positions, tags, "
                        " federation_id, created_by, created_at, updated_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (row["first_name"], row["last_name"],
                         row.get("date_of_birth"), row.get("number"),
                         row.get("status", "active"),
                         row.get("positions"), row.get("tags"),
                         row.get("federation_id"),
                         current_user.id, now, now)
                    )
                    inserted += 1
                db.commit()
            except Exception:
                db.rollback()
                raise
            flash(f"Import voltooid: {inserted} ingevoegd, {skipped} overgeslagen (duplicaat).", "success")
            return redirect(url_for("roster_list"))
        return "Bad request", 400
    # GET: show preview if available, else upload form
    preview = session.get("import_preview")
    return render_template("roster_import.html", preview=preview)


@app.route("/roster/import-federation", methods=["GET", "POST"])
@login_required
def roster_import_federation():
    if not can_view_all():
        return "Forbidden", 403

    # Regex: optional K-prefix, jersey number, federation card #, last_name, first_name,
    # nationality (discarded), DOB DD/MM/YYYY
    # Last name may consist of multiple words (e.g. "Van Damme"); greedy .+ captures
    # everything up to the first name, then nationality ([A-Z]{2,3}) anchors the boundary.
    _LINE_RE = re.compile(
        r"^(K\s+)?(\d+)\s+(\d+)\s+(.+)\s+(\S+)\s+[A-Z]{2,3}\s+(\d{2}/\d{2}/\d{4})\s*$"
    )

    if request.method == "POST":
        if request.form.get("paste_text") is not None and not request.form.get("confirm_import"):
            # Step 1: parse pasted text → build preview
            raw = request.form.get("paste_text", "")
            rows = []
            for line in raw.splitlines():
                line = line.strip()
                m = _LINE_RE.match(line)
                if not m:
                    continue
                kern_flag, number, fed_id, last_name, first_name, dob_raw = m.groups()
                try:
                    dob = datetime.strptime(dob_raw, "%d/%m/%Y").strftime("%Y-%m-%d")
                except ValueError:
                    dob = None
                tag_list = ["kern"] if kern_flag else []
                tags = json.dumps(tag_list) if tag_list else None
                rows.append({
                    "first_name":    first_name,
                    "last_name":     last_name,
                    "date_of_birth": dob,
                    "number":        number,
                    "status":        "active",
                    "federation_id": fed_id,
                    "tags":          tags,
                })
            if not rows:
                return render_template("roster_import_federation.html", preview=None,
                                       error="No valid player lines found. Check the format.")
            db = get_db()
            existing_norms = {
                r[0] for r in db.execute(
                    "SELECT lower(first_name) || ' ' || lower(last_name) FROM player_profiles"
                ).fetchall()
            }
            seen_in_file = set()
            for row in rows:
                norm = (row["first_name"] + " " + row["last_name"]).strip().lower()
                row["_norm"]      = norm
                row["_duplicate"] = norm in existing_norms or norm in seen_in_file
                seen_in_file.add(norm)
            session["federation_preview"] = rows
            return redirect(url_for("roster_import_federation"))

        if request.form.get("confirm_import") == "1":
            # Step 2: insert non-duplicate rows
            rows     = session.pop("federation_preview", [])
            inserted = 0
            skipped  = 0
            if not rows:
                return redirect(url_for("roster_list"))
            db  = get_db()
            now = datetime.now(UTC).isoformat()
            try:
                for row in rows:
                    if row.get("_duplicate"):
                        skipped += 1
                        continue
                    db.execute(
                        "INSERT INTO player_profiles "
                        "(first_name, last_name, date_of_birth, number, status, tags, "
                        " federation_id, created_by, created_at, updated_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (row["first_name"], row["last_name"],
                         row.get("date_of_birth"), row.get("number"),
                         row.get("status", "active"),
                         row.get("tags"), row.get("federation_id"),
                         current_user.id, now, now)
                    )
                    inserted += 1
                db.commit()
            except Exception:
                db.rollback()
                raise
            flash(f"Import voltooid: {inserted} ingevoegd, {skipped} overgeslagen (duplicaat).", "success")
            return redirect(url_for("roster_list"))
        return "Bad request", 400

    if request.args.get("reset"):
        session.pop("federation_preview", None)
    preview = session.get("federation_preview")
    return render_template("roster_import_federation.html", preview=preview, error=None)


@app.route("/roster/import-feedback", methods=["GET", "POST"])
@login_required
def roster_import_feedback():
    """Import the 'Zelfevaluatie speler' Google Forms CSV export as source='self' capability scores."""
    if not can_view_all():
        return "Forbidden", 403
    if request.method == "GET":
        return render_template("roster_import_feedback.html", preview=None)

    f = request.files.get("csv_file")
    if not f or not f.filename:
        flash("Selecteer een CSV-bestand om te uploaden.", "error")
        return render_template("roster_import_feedback.html", preview=None)

    try:
        content = f.read().decode("utf-8-sig")
    except Exception:
        flash("Bestand kon niet worden gelezen. Zorg dat het UTF-8 gecodeerd is.", "error")
        return render_template("roster_import_feedback.html", preview=None)

    reader = csv.DictReader(io.StringIO(content))
    fieldnames = reader.fieldnames or []
    if "Voor- en achternaam" not in fieldnames:
        flash("CSV mist de vereiste kolom 'Voor- en achternaam'.", "error")
        return render_template("roster_import_feedback.html", preview=None)

    db = get_db()
    # Map CSV header text -> capability key via the admin-managed label, not a hardcoded list,
    # so renamed/added capabilities in the position-weights settings keep matching.
    cap_by_label = {cap["label_nl"].strip().lower(): cap["key"] for cap in _get_capabilities(db)}
    cap_columns = [col for col in fieldnames if col.strip().lower() in cap_by_label]
    all_profiles = db.execute(
        "SELECT id, first_name, last_name FROM player_profiles ORDER BY first_name, last_name"
    ).fetchall()

    preview = []
    for line_num, row in enumerate(reader, start=2):
        full_name = (row.get("Voor- en achternaam") or "").strip()
        if not full_name:
            continue
        parts = full_name.split(None, 1)
        first, last = (parts[0], parts[1]) if len(parts) == 2 else (parts[0], "")
        profile_id = _resolve_profile_id(first, last)

        scores = {}
        warnings = []
        for col in cap_columns:
            raw = (row.get(col) or "").strip()
            if not raw:
                continue
            m = re.match(r"^\s*(\d+)", raw)
            score = int(m.group(1)) if m else None
            if score not in CAPABILITY_GRADES:
                warnings.append(f"'{col}': onherkende score '{raw}' overgeslagen")
                continue
            scores[cap_by_label[col.strip().lower()]] = score

        preview.append({
            "line":          line_num,
            "full_name_raw": full_name,
            "team_raw":      (row.get("Team") or "").strip(),
            "positie_raw":   (row.get("Positie") or "").strip(),
            "profile_id":    profile_id,
            "scores":        scores,
            "warnings":      warnings,
        })

    if not preview:
        flash("CSV-bestand heeft geen datarijen.", "error")
        return render_template("roster_import_feedback.html", preview=None)

    cap_keys = [cap_by_label[col.strip().lower()] for col in cap_columns]
    cap_labels = {cap["key"]: cap["label_nl"] for cap in _get_capabilities(db)}
    return render_template(
        "roster_import_feedback.html", preview=preview,
        all_profiles=all_profiles, cap_labels=cap_labels, cap_keys=cap_keys
    )


@app.route("/roster/import-feedback/confirm", methods=["POST"])
@login_required
def roster_import_feedback_confirm():
    if not can_view_all():
        return "Forbidden", 403
    raw = request.form.get("preview_data", "")
    if not raw:
        flash("Importsessie verlopen. Upload het bestand opnieuw.", "error")
        return redirect(url_for("roster_import_feedback"))
    try:
        rows = json.loads(raw)
    except (ValueError, TypeError):
        flash("Importsessie ongeldig. Upload het bestand opnieuw.", "error")
        return redirect(url_for("roster_import_feedback"))

    db = get_db()
    now = datetime.now(UTC).isoformat()
    inserted_scores  = 0
    matched_players  = set()
    skipped          = 0
    try:
        for row in rows:
            profile_raw = request.form.get(f"profile_id_{row['line']}", "").strip()
            if not profile_raw:
                skipped += 1
                continue
            try:
                profile_id = int(profile_raw)
            except ValueError:
                skipped += 1
                continue
            if not db.execute("SELECT id FROM player_profiles WHERE id=?", (profile_id,)).fetchone():
                skipped += 1
                continue
            for capability, score in row.get("scores", {}).items():
                # created_by is NULL — this is the player's own submission, not an admin's;
                # _self_capability_latest() falls back to the subject player's own name for display.
                db.execute(
                    "INSERT INTO player_capability_scores (player_id, capability, score, created_by, created_at, source) "
                    "VALUES (?,?,?,NULL,?,'self')",
                    (profile_id, capability, score, now)
                )
                inserted_scores += 1
            matched_players.add(profile_id)
        db.commit()
    except Exception:
        db.rollback()
        raise
    flash(
        f"Import voltooid: {inserted_scores} score(s) toegevoegd voor {len(matched_players)} speler(s), "
        f"{skipped} rij(en) overgeslagen.",
        "success"
    )
    return redirect(url_for("roster_list"))


@app.route("/roster/<int:profile_id>")
@login_required
def roster_detail(profile_id):
    db = get_db()
    profile = db.execute("SELECT * FROM player_profiles WHERE id=?", (profile_id,)).fetchone()
    if not profile:
        return "Profile not found", 404

    # Private remarks: trainers cannot see them
    if can_view_all():
        remarks_rows = db.execute(
            "SELECT pr.*, COALESCE(pp.first_name || ' ' || pp.last_name, u.email) AS author_name "
            "FROM player_remarks pr "
            "LEFT JOIN users u ON u.id = pr.created_by "
            "LEFT JOIN player_profiles pp ON pp.id = u.profile_id "
            "WHERE pr.player_id=? ORDER BY pr.created_at DESC",
            (profile_id,)
        ).fetchall()
    else:
        remarks_rows = db.execute(
            "SELECT pr.*, COALESCE(pp.first_name || ' ' || pp.last_name, u.email) AS author_name "
            "FROM player_remarks pr "
            "LEFT JOIN users u ON u.id = pr.created_by "
            "LEFT JOIN player_profiles pp ON pp.id = u.profile_id "
            "WHERE pr.player_id=? AND pr.is_private=0 "
            "  AND pr.remark_type IN ('general','training') "
            "ORDER BY pr.created_at DESC",
            (profile_id,)
        ).fetchall()

    # Can this user add a remark?
    if can_view_all():
        can_add = True
    else:
        assigned = db.execute(
            "SELECT 1 FROM club_team_trainers ctt "
            "JOIN club_team_players ctp ON ctp.team_id = ctt.team_id "
            "WHERE ctt.user_id=? AND ctp.profile_id=? LIMIT 1",
            (current_user.id, profile_id)
        ).fetchone()
        can_add = bool(assigned)

    # Current teams for this player — one row per team (latest season)
    current_teams = db.execute(
        "SELECT ct.id, ct.name, COALESCE(ctsi.short_name, ct.short_name) AS short_name, "
        "s.name AS season_name, ctp.roles "
        "FROM club_team_players ctp "
        "JOIN club_teams ct ON ct.id = ctp.team_id "
        "LEFT JOIN seasons s ON s.id = ctp.season_id "
        "LEFT JOIN club_team_season_info ctsi ON ctsi.team_id = ctp.team_id AND ctsi.season_id = ctp.season_id "
        "WHERE ctp.profile_id=? "
        "AND (ctp.season_id IS NULL OR ctp.season_id = ("
        "  SELECT MAX(ctp2.season_id) FROM club_team_players ctp2 "
        "  WHERE ctp2.team_id = ctp.team_id AND ctp2.profile_id = ctp.profile_id"
        ")) "
        "ORDER BY ct.name COLLATE NOCASE",
        (profile_id,)
    ).fetchall()

    # Capability scores: full history (newest first) + current = mean of each rater's latest submission
    # Deactivated capabilities are hidden here entirely (mirrors the position-weights grid); their
    # historical rows stay in the DB untouched, just not surfaced on this page.
    # Coach history only here — self-assessment is a separate stream (see _self_capability_latest below).
    capabilities = _get_capabilities(db)
    capability_history_rows = db.execute(
        "SELECT pcs.*, COALESCE(pp.first_name || ' ' || pp.last_name, u.email) AS author_name "
        "FROM player_capability_scores pcs "
        "LEFT JOIN users u ON u.id = pcs.created_by "
        "LEFT JOIN player_profiles pp ON pp.id = u.profile_id "
        "WHERE pcs.player_id=? AND pcs.source='coach' ORDER BY pcs.created_at DESC",
        (profile_id,)
    ).fetchall()
    capability_history = {cap["key"]: [] for cap in capabilities}
    for row in capability_history_rows:
        capability_history.setdefault(row["capability"], []).append(row)
    capability_averages = _capability_averages(db, [profile_id]).get(profile_id, {})
    own_capability_scores = {
        row["capability"]: row["score"]
        for row in db.execute(
            "SELECT capability, score FROM player_capability_scores WHERE player_id=? AND created_by=? AND source='coach' "
            "AND id IN (SELECT MAX(id) FROM player_capability_scores WHERE player_id=? AND created_by=? AND source='coach' GROUP BY capability)",
            (profile_id, current_user.id, profile_id, current_user.id)
        ).fetchall()
    }
    self_capability_scores, self_capability_history = _self_capability_latest(db, profile_id)
    cap_labels = {cap["key"]: cap["label_nl"] for cap in capabilities}

    # Radar snapshot: technical capabilities only, kept to a legible number of axes
    technical_caps = [cap for cap in capabilities if cap["category"] == "technical"]
    capability_radar_labels = [cap["label_nl"] for cap in technical_caps]
    capability_radar_scores = [capability_averages.get(cap["key"], {}).get("raw") for cap in technical_caps]
    capability_radar_self_scores = [self_capability_scores.get(cap["key"]) for cap in technical_caps]
    _rated_radar_scores = [s for s in capability_radar_scores if s is not None]
    capability_radar_avg = sum(_rated_radar_scores) / len(_rated_radar_scores) if _rated_radar_scores else None
    capability_radar_avg_rounded = (
        int(round(capability_radar_avg / 5) * 5) if capability_radar_avg is not None else None
    )
    _rated_radar_self_scores = [s for s in capability_radar_self_scores if s is not None]
    capability_radar_self_avg = sum(_rated_radar_self_scores) / len(_rated_radar_self_scores) if _rated_radar_self_scores else None
    capability_radar_self_avg_rounded = (
        int(round(capability_radar_self_avg / 5) * 5) if capability_radar_self_avg is not None else None
    )

    # Overall trend: per calendar day, mean of every coach rater's score across all capabilities that day
    daily_scores = {}
    for row in capability_history_rows:
        daily_scores.setdefault(row["created_at"][:10], []).append(row["score"])
    overall_trend = [
        {"date": day, "avg": sum(scores) / len(scores)}
        for day, scores in sorted(daily_scores.items())
    ]

    # Self-assessment trend: per calendar day, mean of the player's own scores across all capabilities that day
    self_daily_scores = {}
    for entries in self_capability_history.values():
        for row in entries:
            self_daily_scores.setdefault(row["created_at"][:10], []).append(row["score"])
    self_trend = [
        {"date": day, "avg": sum(scores) / len(scores)}
        for day, scores in sorted(self_daily_scores.items())
    ]


    # Training focus: weighted below-target capabilities for the position(s) this player plays
    profile_positions = set()
    for p in (profile["positions"] or "").split(","):
        p = p.strip()
        if p in PROFILE_POS_TO_POSITIONS:
            profile_positions.update(PROFILE_POS_TO_POSITIONS[p])
    training_priorities = _weighted_gaps(
        {cap: bucket["raw"] for cap, bucket in capability_averages.items()},
        profile_positions, _get_position_weights(db), cap_labels
    )

    # Coaching badge: users whose profile_id = this player, with their teams
    coaching_users = db.execute(
        "SELECT id FROM users WHERE profile_id=?", (profile_id,)
    ).fetchall()
    coaching_teams = []
    for cu in coaching_users:
        for team_row in db.execute(
            "SELECT ct.name FROM club_team_trainers ctt "
            "JOIN club_teams ct ON ct.id = ctt.team_id "
            "WHERE ctt.user_id=?", (cu["id"],)
        ).fetchall():
            coaching_teams.append(team_row)

    # Kit items and log for this profile (only loaded when kit access is available)
    kit_items_profile = []
    kit_log_profile = []
    if can_manage_kit() or is_kit_manager():
        kit_items_profile = db.execute(
            "SELECT ki.*, ct.name AS team_name FROM kit_items ki "
            "LEFT JOIN club_teams ct ON ct.id = ki.team_id "
            "WHERE ki.profile_id=? AND ki.is_deleted=0 ORDER BY ki.created_at DESC",
            (profile_id,)
        ).fetchall()
        kit_log_profile = db.execute(
            "SELECT kl.*, "
            "ki.model || ' ' || ki.type || ' #' || COALESCE(ki.number, CAST(ki.id AS TEXT)) AS item_label, "
            "u.email AS created_by_email "
            "FROM kit_log kl "
            "JOIN kit_items ki ON ki.id = kl.item_id "
            "LEFT JOIN users u ON u.id = kl.created_by "
            "WHERE kl.profile_id=? ORDER BY kl.created_at DESC",
            (profile_id,)
        ).fetchall()

    return render_template("roster_detail.html",
        profile=profile,
        remarks=remarks_rows,
        can_add_remark=can_add,
        current_teams=current_teams,
        coaching_teams=coaching_teams,
        kit_items_profile=kit_items_profile,
        kit_log_profile=kit_log_profile,
        capabilities=capabilities,
        capability_averages=capability_averages,
        own_capability_scores=own_capability_scores,
        capability_history=capability_history,
        capability_radar_labels=capability_radar_labels,
        capability_radar_scores=capability_radar_scores,
        capability_radar_avg=capability_radar_avg,
        capability_radar_avg_rounded=capability_radar_avg_rounded,
        capability_radar_self_avg=capability_radar_self_avg,
        capability_radar_self_avg_rounded=capability_radar_self_avg_rounded,
        overall_trend=overall_trend,
        self_capability_scores=self_capability_scores,
        self_capability_history=self_capability_history,
        capability_radar_self_scores=capability_radar_self_scores,
        self_trend=self_trend,
        training_priorities=training_priorities,
        POSITION_NL=POSITION_NL,
        can_edit_capabilities=can_add,
        CAPABILITY_SCORE_NL=CAPABILITY_SCORE_NL,
        CAPABILITY_GRADES=CAPABILITY_GRADES,
    )


@app.route("/roster/<int:profile_id>/edit", methods=["GET", "POST"])
@login_required
def roster_edit(profile_id):
    if not can_view_all():
        return "Forbidden", 403
    db = get_db()
    profile = db.execute("SELECT * FROM player_profiles WHERE id=?", (profile_id,)).fetchone()
    if not profile:
        return "Profile not found", 404
    if request.method == "POST":
        first = request.form.get("first_name", "").strip()
        last  = request.form.get("last_name", "").strip()
        if not first or not last:
            return render_template("roster_form.html", profile=profile, error="First and last name are required.")
        saved_id = _save_profile(request.form, profile_id=profile_id)
        if saved_id is None:
            return "Profile not found", 404
        return redirect(url_for("roster_detail", profile_id=profile_id))
    return render_template("roster_form.html", profile=profile, error=None)


@app.route("/roster/<int:profile_id>/delete", methods=["POST"])
@login_required
def roster_delete(profile_id):
    if not can_view_all():
        return "Forbidden", 403
    db = get_db()
    if not db.execute("SELECT id FROM player_profiles WHERE id=?", (profile_id,)).fetchone():
        return "Profile not found", 404
    try:
        db.execute("DELETE FROM player_remarks WHERE player_id=?", (profile_id,))
        db.execute("DELETE FROM training_group_players WHERE player_id=?", (profile_id,))
        db.execute("UPDATE players SET profile_id=NULL WHERE profile_id=?", (profile_id,))
        db.execute("UPDATE club_team_players SET profile_id=NULL WHERE profile_id=?", (profile_id,))
        db.execute("UPDATE users SET profile_id=NULL WHERE profile_id=?", (profile_id,))
        db.execute("DELETE FROM player_profiles WHERE id=?", (profile_id,))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return redirect(url_for("roster_list"))


@app.route("/roster/<int:profile_id>/remarks", methods=["POST"])
@login_required
def roster_add_remark(profile_id):
    db = get_db()
    if not db.execute("SELECT id FROM player_profiles WHERE id=?", (profile_id,)).fetchone():
        return "Profile not found", 404
    remark_type = request.form.get("remark_type", "")
    content     = request.form.get("content", "").strip()
    due_date    = request.form.get("due_date", "").strip() or None
    is_private  = 1 if request.form.get("is_private") else 0
    ALLOWED_TYPES = ("general", "scouting", "injury", "training", "followup")
    if remark_type not in ALLOWED_TYPES:
        return "Invalid remark type", 400
    if not content:
        return redirect(url_for("roster_detail", profile_id=profile_id))
    if not can_view_all():
        # Trainers: general/training only, and only for players on their assigned team(s)
        if remark_type not in ("general", "training"):
            return "Forbidden", 403
        assigned = db.execute(
            "SELECT 1 FROM club_team_trainers ctt "
            "JOIN club_team_players ctp ON ctp.team_id = ctt.team_id "
            "WHERE ctt.user_id=? AND ctp.profile_id=? LIMIT 1",
            (current_user.id, profile_id)
        ).fetchone()
        if not assigned:
            return "Forbidden", 403
        is_private = 0
    db.execute(
        "INSERT INTO player_remarks "
        "(player_id, remark_type, content, due_date, is_private, created_by, created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (profile_id, remark_type, content, due_date, is_private,
         current_user.id, datetime.now(UTC).isoformat())
    )
    db.commit()
    return redirect(url_for("roster_detail", profile_id=profile_id))


@app.route("/roster/<int:profile_id>/capabilities", methods=["POST"])
@login_required
def roster_add_capabilities(profile_id):
    db = get_db()
    if not db.execute("SELECT id FROM player_profiles WHERE id=?", (profile_id,)).fetchone():
        return "Profile not found", 404
    if not can_view_all():
        # Trainers: only for players on their assigned team(s)
        assigned = db.execute(
            "SELECT 1 FROM club_team_trainers ctt "
            "JOIN club_team_players ctp ON ctp.team_id = ctt.team_id "
            "WHERE ctt.user_id=? AND ctp.profile_id=? LIMIT 1",
            (current_user.id, profile_id)
        ).fetchone()
        if not assigned:
            return "Forbidden", 403
    # Compare against this rater's own last submission — other raters keep their own independent scores
    own_latest = {
        row["capability"]: row["score"]
        for row in db.execute(
            "SELECT capability, score FROM player_capability_scores WHERE player_id=? AND created_by=? AND source='coach' "
            "AND id IN (SELECT MAX(id) FROM player_capability_scores WHERE player_id=? AND created_by=? AND source='coach' GROUP BY capability)",
            (profile_id, current_user.id, profile_id, current_user.id)
        ).fetchall()
    }
    # Self-assessment has no per-rater averaging — compare against the latest entry regardless of author
    self_latest, _ = _self_capability_latest(db, profile_id)
    now = datetime.now(UTC).isoformat()
    for cap in _get_capabilities(db):
        capability = cap["key"]
        raw = request.form.get(f"cap_{capability}", "").strip()
        if raw != "":
            try:
                score = int(raw)
            except ValueError:
                score = None
            if score in CAPABILITY_GRADES and own_latest.get(capability) != score:
                db.execute(
                    "INSERT INTO player_capability_scores (player_id, capability, score, created_by, created_at, source) "
                    "VALUES (?,?,?,?,?,'coach')",
                    (profile_id, capability, score, current_user.id, now)
                )
        self_raw = request.form.get(f"self_cap_{capability}", "").strip()
        if self_raw != "":
            try:
                self_score = int(self_raw)
            except ValueError:
                self_score = None
            if self_score in CAPABILITY_GRADES and self_latest.get(capability) != self_score:
                db.execute(
                    "INSERT INTO player_capability_scores (player_id, capability, score, created_by, created_at, source) "
                    "VALUES (?,?,?,?,?,'self')",
                    (profile_id, capability, self_score, current_user.id, now)
                )
    db.commit()
    return redirect(url_for("roster_detail", profile_id=profile_id))


@app.route("/roster/<int:profile_id>/remarks/<int:remark_id>/delete", methods=["POST"])
@login_required
def roster_delete_remark(profile_id, remark_id):
    if not can_view_all():
        return "Forbidden", 403
    db = get_db()
    cur = db.execute(
        "DELETE FROM player_remarks WHERE id=? AND player_id=?", (remark_id, profile_id)
    )
    db.commit()
    if cur.rowcount == 0:
        return "Remark not found", 404
    return redirect(url_for("roster_detail", profile_id=profile_id))


@app.route("/api/roster/search")
@login_required
def api_roster_search():
    q  = request.args.get("q", "").strip()
    db = get_db()
    if q:
        norm_q = f"%{q.lower()}%"
        rows = db.execute(
            "SELECT id, first_name, last_name, number FROM player_profiles "
            "WHERE lower(first_name || ' ' || last_name) LIKE ? "
            "   OR lower(last_name  || ' ' || first_name) LIKE ? "
            "ORDER BY last_name COLLATE NOCASE, first_name COLLATE NOCASE LIMIT 20",
            (norm_q, norm_q)
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT id, first_name, last_name, number FROM player_profiles "
            "ORDER BY last_name COLLATE NOCASE, first_name COLLATE NOCASE LIMIT 20"
        ).fetchall()
    result = []
    for r in rows:
        teams = db.execute(
            "SELECT ct.name FROM club_teams ct "
            "JOIN club_team_players ctp ON ctp.team_id = ct.id "
            "WHERE ctp.profile_id=?",
            (r["id"],)
        ).fetchall()
        result.append({
            "id":           r["id"],
            "display_name": r["first_name"] + " " + r["last_name"],
            "number":       r["number"],
            "teams":        [t["name"] for t in teams],
        })
    return jsonify(result)


# ── Capability admin (add / edit / deactivate / reactivate) ──────────────────

@app.route("/settings/capabilities/new", methods=["POST"])
@login_required
def capability_new():
    if not can_view_all():
        return "Forbidden", 403
    label = request.form.get("label_nl", "").strip()
    category = request.form.get("category", "").strip()
    if not label or category not in ("technical", "personality"):
        flash("Vul een naam en categorie in.", "error")
        return redirect(url_for("position_weights_settings"))
    db = get_db()
    key = _slugify_capability_key(label, db)
    now = datetime.now(UTC).isoformat()
    max_sort = db.execute(
        "SELECT COALESCE(MAX(sort_order), 0) FROM capabilities WHERE category=?", (category,)
    ).fetchone()[0]
    db.execute(
        "INSERT INTO capabilities (key, label_nl, category, sort_order, is_active, created_by, created_at) "
        "VALUES (?,?,?,?,1,?,?)",
        (key, label, category, max_sort + 10, current_user.id, now)
    )
    for position in POSITIONS:
        db.execute(
            "INSERT OR IGNORE INTO position_capability_weights (position, capability, weight, updated_at) "
            "VALUES (?,?,0,?)",
            (position, key, now)
        )
    db.commit()
    flash(f"Vaardigheid '{label}' toegevoegd.", "success")
    return redirect(url_for("position_weights_settings"))


@app.route("/settings/capabilities/<int:cap_id>/edit", methods=["POST"])
@login_required
def capability_edit(cap_id):
    if not can_view_all():
        return "Forbidden", 403
    label = request.form.get("label_nl", "").strip()
    category = request.form.get("category", "").strip()
    if not label or category not in ("technical", "personality"):
        flash("Vul een naam en categorie in.", "error")
        return redirect(url_for("position_weights_settings"))
    db = get_db()
    cur = db.execute(
        "UPDATE capabilities SET label_nl=?, category=?, updated_at=? WHERE id=?",
        (label, category, datetime.now(UTC).isoformat(), cap_id)
    )
    db.commit()
    if cur.rowcount == 0:
        return "Capability not found", 404
    flash("Vaardigheid bijgewerkt.", "success")
    return redirect(url_for("position_weights_settings"))


@app.route("/settings/capabilities/<int:cap_id>/deactivate", methods=["POST"])
@login_required
def capability_deactivate(cap_id):
    if not can_view_all():
        return "Forbidden", 403
    db = get_db()
    cur = db.execute(
        "UPDATE capabilities SET is_active=0, updated_at=? WHERE id=?",
        (datetime.now(UTC).isoformat(), cap_id)
    )
    db.commit()
    if cur.rowcount == 0:
        return "Capability not found", 404
    return redirect(url_for("position_weights_settings"))


@app.route("/settings/capabilities/<int:cap_id>/activate", methods=["POST"])
@login_required
def capability_activate(cap_id):
    if not can_view_all():
        return "Forbidden", 403
    db = get_db()
    cur = db.execute(
        "UPDATE capabilities SET is_active=1, updated_at=? WHERE id=?",
        (datetime.now(UTC).isoformat(), cap_id)
    )
    db.commit()
    if cur.rowcount == 0:
        return "Capability not found", 404
    return redirect(url_for("position_weights_settings"))


# ── Position capability weight settings ──────────────────────────────────────

@app.route("/settings/position-weights", methods=["GET", "POST"])
@login_required
def position_weights_settings():
    if not can_view_all():
        return "Forbidden", 403
    db = get_db()
    if request.method == "POST":
        try:
            now = datetime.now(UTC).isoformat()
            for position in POSITIONS:
                for cap in _get_capabilities(db):
                    capability = cap["key"]
                    raw = request.form.get(f"w_{position}_{capability}", "").strip()
                    try:
                        weight = float(raw) if raw != "" else 0
                    except ValueError:
                        weight = 0
                    if weight <= 0:
                        weight = 0
                    elif weight > 80:
                        weight = 80
                    elif weight < 20:
                        weight = 20
                    db.execute(
                        "INSERT INTO position_capability_weights (position, capability, weight, updated_at, updated_by) "
                        "VALUES (?,?,?,?,?) "
                        "ON CONFLICT(position, capability) DO UPDATE SET weight=excluded.weight, "
                        "updated_at=excluded.updated_at, updated_by=excluded.updated_by",
                        (position, capability, weight, now, current_user.id)
                    )
            db.commit()
        except Exception:
            db.rollback()
            raise
        flash("Positiewegingen opgeslagen.", "success")
        return redirect(url_for("position_weights_settings"))

    weights = {(row["position"], row["capability"]): row["weight"] for row in db.execute(
        "SELECT position, capability, weight FROM position_capability_weights"
    ).fetchall()}
    capabilities = _get_capabilities(db)
    # Gewicht per vaardigheid pie charts: % share of nonzero weights per position
    position_weight_breakdown = {}
    for position in POSITIONS:
        position_weight_breakdown[position] = [
            {"key": cap["key"], "label": cap["label_nl"], "weight": weights[(position, cap["key"])]}
            for cap in capabilities
            if weights.get((position, cap["key"]), 0) > 0
        ]
    return render_template("position_weights_form.html",
        weights=weights,
        POSITIONS=POSITIONS,
        POSITION_NL=POSITION_NL,
        capabilities=capabilities,
        all_capabilities=_get_capabilities(db, include_inactive=True),
        position_weight_breakdown=position_weight_breakdown,
    )


# ── Training Groups ───────────────────────────────────────────────────────────

@app.route("/training-groups")
@login_required
def training_group_list():
    if not can_view_all():
        return "Forbidden", 403
    db = get_db()
    groups = db.execute(
        "SELECT tg.*, COUNT(tgp.player_id) AS player_count "
        "FROM training_groups tg "
        "LEFT JOIN training_group_players tgp ON tgp.group_id = tg.id "
        "GROUP BY tg.id ORDER BY tg.name"
    ).fetchall()
    return render_template("training_groups.html", groups=groups)


@app.route("/training-groups/new", methods=["GET", "POST"])
@login_required
def training_group_new():
    if not can_view_all():
        return "Forbidden", 403
    if request.method == "POST":
        name        = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip() or None
        if not name:
            return render_template("training_group_form.html", error="Name is required.")
        db = get_db()
        try:
            db.execute(
                "INSERT INTO training_groups (name, description, created_by, created_at) "
                "VALUES (?,?,?,?)",
                (name, description, current_user.id, datetime.now(UTC).isoformat())
            )
            db.commit()
        except sqlite3.IntegrityError:
            db.rollback()
            return render_template("training_group_form.html", error="A group with that name already exists.")
        return redirect(url_for("training_group_list"))
    return render_template("training_group_form.html", error=None)


@app.route("/training-groups/<int:group_id>", methods=["GET", "POST"])
@login_required
def training_group_detail(group_id):
    if not can_view_all():
        return "Forbidden", 403
    db = get_db()
    group = db.execute("SELECT * FROM training_groups WHERE id=?", (group_id,)).fetchone()
    if not group:
        return "Group not found", 404
    all_profiles = [dict(r) for r in db.execute(
        "SELECT id, first_name, last_name, number FROM player_profiles "
        "WHERE status='active' ORDER BY last_name COLLATE NOCASE, first_name COLLATE NOCASE"
    ).fetchall()]
    if request.method == "POST":
        group_name = request.form.get("group_name", "").strip()
        description = request.form.get("description", "").strip()
        if not group_name:
            players = db.execute(
                "SELECT pp.* FROM training_group_players tgp "
                "JOIN player_profiles pp ON pp.id = tgp.player_id "
                "WHERE tgp.group_id=? ORDER BY pp.last_name, pp.first_name",
                (group_id,)
            ).fetchall()
            player_rows = [dict(p) | {"profile_id": p["id"]} for p in players]
            return render_template("training_group_detail.html", group=group, players=player_rows,
                                   all_profiles=all_profiles, error="Group name is required.")
        seen = set()
        new_ids = []
        for pid_str in request.form.getlist("player_profile_id"):
            pid_str = pid_str.strip()
            if not pid_str:
                continue
            pid = int(pid_str)
            if pid not in seen:
                seen.add(pid)
                new_ids.append(pid)
        try:
            db.execute(
                "UPDATE training_groups SET name=?, description=? WHERE id=?",
                (group_name, description or None, group_id)
            )
            db.execute("DELETE FROM training_group_players WHERE group_id=?", (group_id,))
            for pid in new_ids:
                db.execute(
                    "INSERT OR IGNORE INTO training_group_players (group_id, player_id) VALUES (?,?)",
                    (group_id, pid)
                )
            db.commit()
        except sqlite3.IntegrityError:
            db.rollback()
            players = db.execute(
                "SELECT pp.* FROM training_group_players tgp "
                "JOIN player_profiles pp ON pp.id = tgp.player_id "
                "WHERE tgp.group_id=? ORDER BY pp.last_name, pp.first_name",
                (group_id,)
            ).fetchall()
            player_rows = [dict(p) | {"profile_id": p["id"]} for p in players]
            return render_template("training_group_detail.html", group=group, players=player_rows,
                                   all_profiles=all_profiles, error="A group with this name already exists.")
        except Exception:
            db.rollback()
            raise
        return redirect(url_for("training_group_detail", group_id=group_id))
    players = db.execute(
        "SELECT pp.* FROM training_group_players tgp "
        "JOIN player_profiles pp ON pp.id = tgp.player_id "
        "WHERE tgp.group_id=? ORDER BY pp.last_name, pp.first_name",
        (group_id,)
    ).fetchall()
    # give each row a profile_id field so the player_roster_section macro can pre-select it
    player_rows = [dict(p) | {"profile_id": p["id"]} for p in players]
    return render_template("training_group_detail.html", group=group, players=player_rows,
                           all_profiles=all_profiles)


@app.route("/training-groups/<int:group_id>/delete", methods=["POST"])
@login_required
def training_group_delete(group_id):
    if not can_view_all():
        return "Forbidden", 403
    db = get_db()
    if not db.execute("SELECT id FROM training_groups WHERE id=?", (group_id,)).fetchone():
        return "Group not found", 404
    try:
        db.execute("DELETE FROM training_group_players WHERE group_id=?", (group_id,))
        db.execute("DELETE FROM training_groups WHERE id=?", (group_id,))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return redirect(url_for("training_group_list"))


# ── Team Trainer Management ───────────────────────────────────────────────────

@app.route("/teams/<int:team_id>/trainers/add", methods=["POST"])
@login_required
def team_add_trainer(team_id):
    if not can_view_all():
        return "Forbidden", 403
    db = get_db()
    if not db.execute("SELECT id FROM club_teams WHERE id=?", (team_id,)).fetchone():
        return "Team not found", 404
    trainer_email = request.form.get("trainer_email", "").strip().lower()
    if not trainer_email:
        return "trainer_email required", 400
    row = db.execute("SELECT id FROM users WHERE LOWER(email)=?", (trainer_email,)).fetchone()
    if not row:
        return "User not found", 404
    user_id = row["id"]
    try:
        db.execute(
            "INSERT INTO club_team_trainers (team_id, user_id) VALUES (?,?)",
            (team_id, user_id)
        )
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()  # already assigned — idempotent
    return redirect(url_for("team_list"))


@app.route("/teams/<int:team_id>/trainers/<int:user_id>/remove", methods=["POST"])
@login_required
def team_remove_trainer(team_id, user_id):
    if not can_view_all():
        return "Forbidden", 403
    db = get_db()
    cur = db.execute(
        "DELETE FROM club_team_trainers WHERE team_id=? AND user_id=?",
        (team_id, user_id)
    )
    db.commit()
    if cur.rowcount == 0:
        return "Not found", 404
    return redirect(url_for("team_list"))


# ── Kit / Uniform Inventory ───────────────────────────────────────────────────

@app.route("/kit")
@login_required
def kit_list():
    require_kit_access()
    db  = get_db()

    if request.args.get("reset"):
        resp = redirect(url_for("kit_list"))
        resp.delete_cookie("kit_filters")
        return resp
    if not request.query_string and request.cookies.get("kit_filters"):
        return redirect(request.path + "?" + request.cookies.get("kit_filters"))

    q          = request.args.get("q", "").strip()
    f_status   = request.args.getlist("status")
    f_model    = request.args.getlist("model")
    f_type     = request.args.getlist("type")
    f_team_id  = request.args.getlist("team_id")
    f_profile  = request.args.getlist("profile_id")
    f_store    = request.args.getlist("store")
    f_number   = request.args.getlist("number")
    f_size     = request.args.getlist("size")
    f_state    = request.args.getlist("state")
    f_remark   = request.args.get("remark", "").strip()

    where  = "WHERE ki.is_deleted = 0"
    params = []
    if q:
        where += (
            " AND (ki.name_printed LIKE ? OR ki.model LIKE ? OR ki.type LIKE ? OR ki.number = ?"
            " OR (pp.first_name || ' ' || pp.last_name) LIKE ?)"
        )
        like = "%" + q + "%"
        params += [like, like, like, q, like]
    if f_status:
        where += " AND ki.status IN (%s)" % ",".join("?" * len(f_status))
        params += f_status
    if f_model:
        where += " AND ki.model IN (%s)" % ",".join("?" * len(f_model))
        params += f_model
    if f_type:
        where += " AND ki.type IN (%s)" % ",".join("?" * len(f_type))
        params += f_type
    if f_team_id:
        placeholders = ",".join("?" * len(f_team_id))
        where += (
            f" AND (ki.team_id IN ({placeholders})"
            " OR (ki.team_id IS NULL AND ki.profile_id IN"
            f"  (SELECT profile_id FROM club_team_players"
            f"   WHERE team_id IN ({placeholders}) AND profile_id IS NOT NULL)))"
        )
        params += f_team_id + f_team_id
    if f_profile:
        where += " AND ki.profile_id IN (%s)" % ",".join("?" * len(f_profile))
        params += f_profile
    if f_store:
        where += " AND ki.store IN (%s)" % ",".join("?" * len(f_store))
        params += f_store
    if f_number:
        where += " AND ki.number IN (%s)" % ",".join("?" * len(f_number))
        params += f_number
    if f_size:
        where += " AND ki.size IN (%s)" % ",".join("?" * len(f_size))
        params += f_size
    if f_state:
        where += " AND ki.state IN (%s)" % ",".join("?" * len(f_state))
        params += f_state
    if f_remark:
        where += (
            " AND EXISTS (SELECT 1 FROM kit_log kl WHERE kl.item_id = ki.id"
            " AND kl.action = 'remark' AND kl.note LIKE ?)"
        )
        params.append("%" + f_remark + "%")

    items = db.execute(
        "SELECT ki.*, "
        "pp.first_name || ' ' || pp.last_name AS member_name, "
        "COALESCE(ct.short_name, ct.name, dct.short_name, dct.name) AS team_name, "
        "lr.note AS last_remark "
        "FROM kit_items ki "
        "LEFT JOIN player_profiles pp ON pp.id = ki.profile_id "
        "LEFT JOIN club_teams ct ON ct.id = ki.team_id "
        "LEFT JOIN ("
        "  SELECT ctp.profile_id, c2.name, c2.short_name "
        "  FROM club_team_players ctp "
        "  JOIN club_teams c2 ON c2.id = ctp.team_id "
        "  WHERE ctp.profile_id IS NOT NULL "
        "  AND ctp.id = (SELECT MAX(ctp2.id) FROM club_team_players ctp2 "
        "               WHERE ctp2.profile_id = ctp.profile_id) "
        ") dct ON dct.profile_id = ki.profile_id "
        "LEFT JOIN ("
        "  SELECT item_id, note FROM kit_log"
        "  WHERE action = 'remark' AND note IS NOT NULL"
        "  AND id = (SELECT MAX(kl2.id) FROM kit_log kl2"
        "            WHERE kl2.item_id = kit_log.item_id"
        "            AND kl2.action = 'remark' AND kl2.note IS NOT NULL)"
        ") lr ON lr.item_id = ki.id "
        f"{where} ORDER BY ki.created_at DESC",
        params
    ).fetchall()

    all_teams    = db.execute("SELECT id, name, short_name FROM club_teams ORDER BY COALESCE(NULLIF(short_name,''), name) COLLATE NOCASE").fetchall()
    all_profiles = db.execute(
        "SELECT id, first_name, last_name FROM player_profiles "
        "WHERE status != 'inactive' ORDER BY last_name, first_name"
    ).fetchall()
    all_stores = [r[0] for r in db.execute(
        "SELECT DISTINCT store FROM kit_items WHERE is_deleted=0 AND store IS NOT NULL ORDER BY store"
    ).fetchall()]
    all_numbers = [r[0] for r in db.execute(
        "SELECT DISTINCT number FROM kit_items WHERE is_deleted=0 AND number IS NOT NULL ORDER BY number"
    ).fetchall()]

    resp = make_response(render_template(
        "kit_list.html",
        items=items,
        all_teams=all_teams,
        all_profiles=all_profiles,
        all_stores=all_stores,
        all_numbers=all_numbers,
        q=q,
        f_status=f_status,
        f_model=f_model,
        f_type=f_type,
        f_team_id=f_team_id,
        f_profile=f_profile,
        f_store=f_store,
        f_number=f_number,
        f_size=f_size,
        f_state=f_state,
        f_remark=f_remark,
        KIT_MODELS=KIT_MODELS,
        KIT_TYPES=KIT_TYPES,
        KIT_STATUSES=KIT_STATUSES,
        KIT_SIZES=KIT_SIZES,
        KIT_STATES=KIT_STATES,
    ))
    if request.query_string:
        resp.set_cookie(
            "kit_filters", request.query_string.decode("utf-8"),
            max_age=60 * 60 * 24 * 180, samesite="Lax",
        )
    return resp


@app.route("/kit/new", methods=["GET", "POST"])
@login_required
def kit_new():
    require_kit_access()
    db = get_db()
    if request.method == "POST":
        model        = request.form.get("model", "").strip()
        kit_type     = request.form.get("type", "").strip()
        size         = request.form.get("size", "").strip()
        number       = request.form.get("number", "").strip() or None
        name_printed = request.form.get("name_printed", "").strip() or None
        status       = request.form.get("status", "in stock").strip()
        state        = request.form.get("state", "new").strip()
        store        = request.form.get("store", "").strip() or None
        profile_id   = request.form.get("profile_id", "").strip() or None
        date_added_raw = request.form.get("date_added", "").strip() or None
        date_added = None
        if date_added_raw:
            try:
                date_added = datetime.strptime(date_added_raw, "%d/%m/%Y").strftime("%Y-%m-%d")
            except ValueError:
                date_added = None
        now          = datetime.now(UTC).isoformat()

        if model not in KIT_MODELS:
            model = KIT_MODELS[0]
        if kit_type not in KIT_TYPES:
            kit_type = KIT_TYPES[0]
        if size not in KIT_SIZES:
            size = KIT_SIZES[0]
        if status not in KIT_STATUSES:
            status = KIT_STATUSES[0]
        if state not in KIT_STATES:
            state = KIT_STATES[0]

        team_id = _current_team_id_for_profile(db, profile_id) if profile_id else None

        cur = db.execute(
            "INSERT INTO kit_items "
            "(model, type, size, number, name_printed, status, state, store, "
            " profile_id, team_id, date_added, is_deleted, created_by, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,0,?,?)",
            (model, kit_type, size, number, name_printed, status, state, store,
             profile_id, team_id, date_added, current_user.id, now)
        )
        item_id = cur.lastrowid
        db.execute(
            "INSERT INTO kit_log (item_id, action, profile_id, team_id, note, created_by, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (item_id, 'created', profile_id, team_id, None, current_user.id, now)
        )
        db.commit()
        flash("Materiaalitem aangemaakt.", "success")
        return redirect(url_for("kit_list"))

    all_profiles = db.execute(
        "SELECT id, first_name, last_name FROM player_profiles "
        "WHERE status != 'inactive' ORDER BY last_name, first_name"
    ).fetchall()
    return render_template(
        "kit_form.html",
        item=None,
        all_profiles=all_profiles,
        KIT_MODELS=KIT_MODELS,
        KIT_TYPES=KIT_TYPES,
        KIT_SIZES=KIT_SIZES,
        KIT_STATUSES=KIT_STATUSES,
        KIT_STATES=KIT_STATES,
    )


@app.route("/kit/<int:item_id>")
@login_required
def kit_detail(item_id):
    require_kit_access()
    db = get_db()
    item = db.execute(
        "SELECT ki.*, "
        "pp.first_name || ' ' || pp.last_name AS member_name, "
        "ct.name AS team_name "
        "FROM kit_items ki "
        "LEFT JOIN player_profiles pp ON pp.id = ki.profile_id "
        "LEFT JOIN club_teams ct ON ct.id = ki.team_id "
        "WHERE ki.id = ?",
        (item_id,)
    ).fetchone()
    if not item:
        return "Item not found", 404
    log_entries = db.execute(
        "SELECT kl.*, "
        "pp.first_name || ' ' || pp.last_name AS member_name, "
        "u.email AS created_by_email "
        "FROM kit_log kl "
        "LEFT JOIN player_profiles pp ON pp.id = kl.profile_id "
        "LEFT JOIN users u ON u.id = kl.created_by "
        "WHERE kl.item_id = ? ORDER BY kl.created_at DESC",
        (item_id,)
    ).fetchall()
    return render_template("kit_detail.html", item=item, log_entries=log_entries)


@app.route("/kit/<int:item_id>/edit", methods=["GET", "POST"])
@login_required
def kit_edit(item_id):
    require_kit_access()
    db = get_db()
    item = db.execute("SELECT * FROM kit_items WHERE id = ?", (item_id,)).fetchone()
    if not item:
        return "Item not found", 404

    if request.method == "POST":
        model        = request.form.get("model", "").strip()
        kit_type     = request.form.get("type", "").strip()
        size         = request.form.get("size", "").strip()
        number       = request.form.get("number", "").strip() or None
        name_printed = request.form.get("name_printed", "").strip() or None
        status       = request.form.get("status", "in stock").strip()
        state        = request.form.get("state", "new").strip()
        store        = request.form.get("store", "").strip() or None
        profile_id   = request.form.get("profile_id", "").strip() or None
        date_added_raw = request.form.get("date_added", "").strip() or None
        date_added = None
        if date_added_raw:
            try:
                date_added = datetime.strptime(date_added_raw, "%d/%m/%Y").strftime("%Y-%m-%d")
            except ValueError:
                date_added = None
        now          = datetime.now(UTC).isoformat()

        if model not in KIT_MODELS:
            model = item["model"]
        if kit_type not in KIT_TYPES:
            kit_type = item["type"]
        if size not in KIT_SIZES:
            size = item["size"]
        if status not in KIT_STATUSES:
            status = item["status"]
        if state not in KIT_STATES:
            state = item["state"]

        team_id = _current_team_id_for_profile(db, profile_id) if profile_id else None

        old_profile = str(item["profile_id"]) if item["profile_id"] else None
        old_status  = item["status"]
        new_profile = str(profile_id) if profile_id else None

        db.execute(
            "UPDATE kit_items SET model=?, type=?, size=?, number=?, name_printed=?, "
            "status=?, state=?, store=?, profile_id=?, team_id=?, date_added=? "
            "WHERE id=?",
            (model, kit_type, size, number, name_printed, status, state, store,
             profile_id, team_id, date_added, item_id)
        )

        # Log assignment change
        if new_profile != old_profile:
            if new_profile:
                db.execute(
                    "INSERT INTO kit_log (item_id, action, profile_id, team_id, note, created_by, created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (item_id, 'assigned', profile_id, team_id, None, current_user.id, now)
                )
            else:
                db.execute(
                    "INSERT INTO kit_log (item_id, action, profile_id, team_id, note, created_by, created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (item_id, 'unassigned', old_profile, team_id, None, current_user.id, now)
                )
        # Log status change
        if status != old_status:
            db.execute(
                "INSERT INTO kit_log (item_id, action, profile_id, team_id, note, created_by, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (item_id, 'remark', profile_id, team_id,
                 f"Status changed from '{old_status}' to '{status}'", current_user.id, now)
            )

        db.commit()
        flash("Materiaalitem bijgewerkt.", "success")
        return redirect(url_for("kit_detail", item_id=item_id))

    all_profiles = db.execute(
        "SELECT id, first_name, last_name FROM player_profiles "
        "WHERE status != 'inactive' ORDER BY last_name, first_name"
    ).fetchall()
    return render_template(
        "kit_form.html",
        item=item,
        all_profiles=all_profiles,
        KIT_MODELS=KIT_MODELS,
        KIT_TYPES=KIT_TYPES,
        KIT_SIZES=KIT_SIZES,
        KIT_STATUSES=KIT_STATUSES,
        KIT_STATES=KIT_STATES,
    )


@app.route("/kit/<int:item_id>/log", methods=["POST"])
@login_required
def kit_add_log(item_id):
    require_kit_access()
    db = get_db()
    if not db.execute("SELECT id FROM kit_items WHERE id=? AND is_deleted=0", (item_id,)).fetchone():
        return "Item not found", 404
    note = request.form.get("note", "").strip()
    if not note:
        flash("Opmerking mag niet leeg zijn.", "error")
        return redirect(url_for("kit_detail", item_id=item_id))
    now = datetime.now(UTC).isoformat()
    db.execute(
        "INSERT INTO kit_log (item_id, action, profile_id, team_id, note, created_by, created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (item_id, 'remark', None, None, note, current_user.id, now)
    )
    db.commit()
    return redirect(url_for("kit_detail", item_id=item_id))


_KIT_STATUS_CHANGE_RE = re.compile(r"Status changed from '(.+?)' to '(.+?)'")


def _kit_status_history_chart_data():
    """Daily/weekly/monthly item counts per status, reconstructed from kit_log."""
    db = get_db()
    items = db.execute(
        "SELECT id, status, created_at FROM kit_items"
    ).fetchall()
    if not items:
        return {"labels": [], "datasets": {}}

    logs = db.execute(
        "SELECT item_id, action, note, created_at FROM kit_log "
        "WHERE action IN ('remark', 'deleted') ORDER BY item_id, created_at"
    ).fetchall()

    changes_by_item = {}
    removed_at = {}
    for row in logs:
        if row["action"] == "deleted":
            removed_at[row["item_id"]] = row["created_at"][:10]
            continue
        m = row["note"] and _KIT_STATUS_CHANGE_RE.match(row["note"])
        if m:
            changes_by_item.setdefault(row["item_id"], []).append(
                (row["created_at"][:10], m.group(1), m.group(2))
            )

    timelines = []  # (created_date, [(change_date, to_status), ...], initial_status, removed_date)
    for item in items:
        changes = sorted(changes_by_item.get(item["id"], []), key=lambda c: c[0])
        initial_status = changes[0][1] if changes else item["status"]
        transitions = [(c[0], c[2]) for c in changes]
        timelines.append((
            item["created_at"][:10], transitions, initial_status,
            removed_at.get(item["id"])
        ))

    start_date = min(t[0] for t in timelines)
    today = datetime.now(UTC).date().isoformat()
    start = datetime.strptime(start_date, "%Y-%m-%d").date()
    end = datetime.strptime(today, "%Y-%m-%d").date()
    span_days = (end - start).days

    if span_days <= 90:
        step, fmt = timedelta(days=1), "%d/%m/%Y"
    elif span_days <= 400:
        step, fmt = timedelta(days=7), "%d/%m/%Y"
    else:
        step, fmt = timedelta(days=30), "%m/%Y"

    buckets = []
    d = start
    while d <= end:
        buckets.append(d)
        d += step
    if buckets[-1] != end:
        buckets.append(end)

    labels = [b.strftime(fmt) for b in buckets]
    counts = {status: [0] * len(buckets) for status in KIT_STATUSES}

    for created_date, transitions, initial_status, removed_date in timelines:
        for bi, b in enumerate(buckets):
            b_iso = b.isoformat()
            if b_iso < created_date:
                continue
            if removed_date and b_iso >= removed_date:
                continue
            status = initial_status
            for change_date, to_status in transitions:
                if change_date <= b_iso:
                    status = to_status
                else:
                    break
            if status in counts:
                counts[status][bi] += 1

    return {"labels": labels, "datasets": counts}


@app.route("/kit/log")
@login_required
def kit_log_page():
    require_kit_access()
    db = get_db()
    f_kit_type  = request.args.get("kit_type", "").strip()
    f_team      = request.args.get("team_id", "").strip()
    f_profile   = request.args.get("profile_id", "").strip()
    f_action    = request.args.get("action", "").strip()
    f_date_from = request.args.get("date_from", "").strip()
    f_date_to   = request.args.get("date_to", "").strip()

    where  = "WHERE 1=1"
    params = []
    if f_kit_type:
        where += " AND ki.type = ?"
        params.append(f_kit_type)
    if f_team:
        where += " AND kl.team_id = ?"
        params.append(f_team)
    if f_profile:
        where += " AND kl.profile_id = ?"
        params.append(f_profile)
    if f_action:
        where += " AND kl.action = ?"
        params.append(f_action)
    if f_date_from:
        where += " AND kl.created_at >= ?"
        params.append(f_date_from)
    if f_date_to:
        where += " AND kl.created_at < ?"
        params.append(f_date_to + "T23:59:59")

    entries = db.execute(
        "SELECT kl.*, "
        "ki.model || ' ' || ki.type || COALESCE(' #' || ki.number, '') AS item_label, "
        "pp.first_name || ' ' || pp.last_name AS member_name, "
        "ct.name AS team_name, "
        "u.email AS created_by_email "
        "FROM kit_log kl "
        "JOIN kit_items ki ON ki.id = kl.item_id "
        "LEFT JOIN player_profiles pp ON pp.id = kl.profile_id "
        "LEFT JOIN club_teams ct ON ct.id = kl.team_id "
        "LEFT JOIN users u ON u.id = kl.created_by "
        f"{where} ORDER BY kl.created_at DESC",
        params
    ).fetchall()

    all_profiles = db.execute(
        "SELECT id, first_name, last_name FROM player_profiles ORDER BY last_name, first_name"
    ).fetchall()
    all_teams = db.execute(
        "SELECT id, name FROM club_teams ORDER BY name COLLATE NOCASE"
    ).fetchall()
    KIT_ACTIONS = ['created', 'assigned', 'unassigned', 'remark', 'deleted']
    status_history = _kit_status_history_chart_data()

    return render_template(
        "kit_log.html",
        entries=entries,
        all_profiles=all_profiles,
        all_teams=all_teams,
        KIT_ACTIONS=KIT_ACTIONS,
        KIT_TYPES=KIT_TYPES,
        status_history=status_history,
        f_kit_type=f_kit_type,
        f_team=f_team,
        f_profile=f_profile,
        f_action=f_action,
        f_date_from=f_date_from,
        f_date_to=f_date_to,
    )


@app.route("/api/kit/<int:item_id>", methods=["PATCH"])
@csrf.exempt
@login_required
def api_patch_kit_item(item_id):
    if not can_manage_kit():
        return jsonify({"error": "Forbidden"}), 403
    db = get_db()
    item = db.execute("SELECT * FROM kit_items WHERE id=? AND is_deleted=0", (item_id,)).fetchone()
    if not item:
        return jsonify({"error": "Not found"}), 404
    data = request.get_json(silent=True) or {}
    field = data.get("field", "")
    value = data.get("value")
    ALLOWED = {"number", "status", "state", "store"}
    if field not in ALLOWED:
        return jsonify({"error": "Field not editable"}), 400
    if field == "status":
        if value not in KIT_STATUSES:
            return jsonify({"error": "Invalid status"}), 400
    elif field == "state":
        if value not in KIT_STATES:
            return jsonify({"error": "Invalid state"}), 400
    else:
        value = str(value).strip() if value is not None else None
        if value == "":
            value = None

    old_value = item[field]
    now = datetime.now(UTC).isoformat()
    cur = db.execute(f"UPDATE kit_items SET {field}=? WHERE id=?", (value, item_id))
    if cur.rowcount == 0:
        return jsonify({"error": "Not found"}), 404

    if field == "status" and value != old_value:
        db.execute(
            "INSERT INTO kit_log (item_id, action, profile_id, team_id, note, created_by, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (item_id, 'remark', item["profile_id"], item["team_id"],
             f"Status changed from '{old_value}' to '{value}'", current_user.id, now)
        )
    db.commit()
    return jsonify({"ok": True, "field": field, "value": value})


@app.route("/kit/bulk-delete", methods=["POST"])
@login_required
def kit_bulk_delete():
    require_kit_access()
    db = get_db()
    item_ids = request.form.getlist("item_ids")
    if not item_ids:
        flash("Geen items geselecteerd.", "error")
        return redirect(url_for("kit_list"))
    now = datetime.now(UTC).isoformat()
    count = 0
    try:
        for raw_id in item_ids:
            try:
                iid = int(raw_id)
            except ValueError:
                continue
            cur = db.execute(
                "UPDATE kit_items SET is_deleted=1, date_removed=? WHERE id=? AND is_deleted=0",
                (now[:10], iid)
            )
            if cur.rowcount:
                db.execute(
                    "INSERT INTO kit_log (item_id, action, profile_id, team_id, note, created_by, created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (iid, 'deleted', None, None, None, current_user.id, now)
                )
                count += 1
        db.commit()
    except Exception as exc:
        db.rollback()
        flash(f"Bulkverwijdering mislukt: {exc}", "error")
        return redirect(url_for("kit_list"))
    flash(f"{count} item(s) verwijderd.", "success")
    return redirect(url_for("kit_list"))


@app.route("/kit/export")
@login_required
def kit_export():
    require_kit_access()
    db = get_db()
    rows = db.execute(
        "SELECT ki.id, ki.model, ki.type, ki.size, ki.number, ki.name_printed, "
        "ki.status, ki.state, ki.store, "
        "pp.first_name AS member_first_name, pp.last_name AS member_last_name, "
        "ct.name AS team_name, ki.date_added, ki.date_removed "
        "FROM kit_items ki "
        "LEFT JOIN player_profiles pp ON pp.id = ki.profile_id "
        "LEFT JOIN club_teams ct ON ct.id = ki.team_id "
        "WHERE ki.is_deleted = 0 ORDER BY ki.id"
    ).fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['id', 'model', 'type', 'size', 'number', 'name_printed',
                     'status', 'state', 'store', 'member_first_name', 'member_last_name',
                     'team_name', 'date_added', 'date_removed', 'remark'])
    for r in rows:
        writer.writerow([
            r['id'], r['model'], r['type'], r['size'],
            r['number'] or '', r['name_printed'] or '',
            r['status'], r['state'], r['store'] or '',
            r['member_first_name'] or '', r['member_last_name'] or '',
            r['team_name'] or '', r['date_added'] or '', r['date_removed'] or '', ''
        ])
    output.seek(0)
    response = make_response(output.getvalue())
    response.headers['Content-Type'] = 'text/csv; charset=utf-8'
    response.headers['Content-Disposition'] = 'attachment; filename="kit_export.csv"'
    return response


# ── Reports ──────────────────────────────────────────────────────────────────

DUPLICATE_NUMBER_STATUSES = ('in stock', 'assigned')


def _duplicate_number_rows(db):
    """Rows for the duplicate-shirt-number report: 'wedstrijd' kit items where the
    same team+number is assigned to 2+ distinct players. Ordered by team, numeric
    shirt number, player full name (identity), then federation_id."""
    status_placeholders = ",".join("?" * len(DUPLICATE_NUMBER_STATUSES))
    return db.execute(
        f"""
        SELECT ki.id AS item_id, ki.number, ki.model, ki.size, ki.status,
               ki.name_printed, ki.date_added, ki.profile_id,
               pp.first_name AS player_first_name, pp.last_name AS player_last_name,
               pp.federation_id,
               COALESCE(ct.short_name, ct.name) AS team_name
        FROM kit_items ki
        JOIN player_profiles pp ON pp.id = ki.profile_id
        JOIN club_teams ct ON ct.id = ki.team_id
        WHERE ki.is_deleted = 0 AND ki.type = 'wedstrijd'
          AND ki.status IN ({status_placeholders})
          AND (ki.team_id || '|' || ki.number) IN (
            SELECT team_id || '|' || number FROM kit_items
            WHERE is_deleted = 0 AND type = 'wedstrijd'
              AND status IN ({status_placeholders})
              AND profile_id IS NOT NULL AND number IS NOT NULL AND number <> ''
              AND team_id IS NOT NULL
            GROUP BY team_id, number
            HAVING COUNT(DISTINCT profile_id) > 1
          )
        ORDER BY team_name COLLATE NOCASE, CAST(ki.number AS INTEGER),
                 (pp.last_name || ' ' || pp.first_name) COLLATE NOCASE, pp.federation_id
        """,
        list(DUPLICATE_NUMBER_STATUSES) * 2
    ).fetchall()


@app.route("/reports/duplicate-numbers")
@login_required
def report_duplicate_numbers():
    require_kit_access()
    db = get_db()
    rows = _duplicate_number_rows(db)
    groups = []
    current_key = None
    for r in rows:
        key = (r["team_name"], r["number"])
        if key != current_key:
            groups.append({"team_name": r["team_name"], "number": r["number"], "rows": []})
            current_key = key
        groups[-1]["rows"].append(r)
    for g in groups:
        g["player_count"] = len({(it["player_first_name"], it["player_last_name"]) for it in g["rows"]})
    return render_template("report_duplicate_numbers.html", groups=groups)


@app.route("/reports/duplicate-numbers/export")
@login_required
def report_duplicate_numbers_export():
    require_kit_access()
    db = get_db()
    rows = _duplicate_number_rows(db)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['team', 'number', 'player_first_name', 'player_last_name', 'federation_id',
                     'model', 'size', 'status', 'name_printed', 'item_id'])
    for r in rows:
        writer.writerow([
            r['team_name'], r['number'], r['player_first_name'], r['player_last_name'],
            r['federation_id'] or '', r['model'], r['size'], r['status'],
            r['name_printed'] or '', r['item_id']
        ])
    output.seek(0)
    response = make_response(output.getvalue())
    response.headers['Content-Type'] = 'text/csv; charset=utf-8'
    response.headers['Content-Disposition'] = 'attachment; filename="dubbele_wedstrijdnummers.csv"'
    return response


@app.route("/kit/import", methods=["GET", "POST"])
@login_required
def kit_import_form():
    require_kit_access()
    if request.method == "GET":
        return render_template("kit_import.html", preview=None)

    f = request.files.get("csv_file")
    if not f or not f.filename:
        flash("Selecteer een CSV-bestand om te uploaden.", "error")
        return render_template("kit_import.html", preview=None)

    try:
        content = f.read().decode('utf-8-sig')
    except Exception:
        flash("Bestand kon niet worden gelezen. Zorg dat het UTF-8 gecodeerd is.", "error")
        return render_template("kit_import.html", preview=None)

    reader = csv.DictReader(io.StringIO(content))
    required_cols = {'model', 'type', 'size', 'status', 'state'}
    fieldnames = set(reader.fieldnames or [])
    if not required_cols.issubset(fieldnames):
        missing = required_cols - fieldnames
        flash(f"CSV mist vereiste kolommen: {', '.join(sorted(missing))}.", "error")
        return render_template("kit_import.html", preview=None)

    db = get_db()
    all_teams = {
        r['name'].lower(): r['id']
        for r in db.execute("SELECT id, name FROM club_teams").fetchall()
    }
    all_profiles = {
        (r['first_name'].strip().lower(), r['last_name'].strip().lower()): r['id']
        for r in db.execute("SELECT id, first_name, last_name FROM player_profiles").fetchall()
    }

    preview = []
    for line_num, row in enumerate(reader, start=2):
        raw_id       = (row.get('id') or '').strip()
        model        = (row.get('model') or '').strip()
        kit_type     = (row.get('type') or '').strip()
        size         = (row.get('size') or '').strip()
        number       = (row.get('number') or '').strip() or None
        name_printed = (row.get('name_printed') or '').strip() or None
        status       = (row.get('status') or '').strip()
        state        = (row.get('state') or '').strip()
        store        = (row.get('store') or '').strip() or None
        mem_first    = (row.get('member_first_name') or '').strip()
        mem_last     = (row.get('member_last_name') or '').strip()
        team_name    = (row.get('team_name') or '').strip()
        date_added   = (row.get('date_added') or '').strip() or None
        remark       = (row.get('remark') or '').strip() or None

        row_errors = []

        if model not in KIT_MODELS:
            row_errors.append(f"unknown model '{model}'")
            model = KIT_MODELS[0]
        if kit_type not in KIT_TYPES:
            row_errors.append(f"unknown type '{kit_type}'")
            kit_type = KIT_TYPES[0]
        if size not in KIT_SIZES:
            row_errors.append(f"unknown size '{size}'")
            size = KIT_SIZES[0]
        if status not in KIT_STATUSES:
            row_errors.append(f"unknown status '{status}'")
            status = KIT_STATUSES[0]
        if state not in KIT_STATES:
            row_errors.append(f"unknown state '{state}'")
            state = KIT_STATES[0]

        profile_id = None
        if mem_first and mem_last:
            profile_id = all_profiles.get((mem_first.lower(), mem_last.lower()))
            if profile_id is None:
                row_errors.append(f"member '{mem_first} {mem_last}' not found")

        team_id = None
        if team_name:
            team_id = all_teams.get(team_name.lower())
            if team_id is None:
                row_errors.append(f"team '{team_name}' not found")

        op = 'insert'
        existing_id = None
        if raw_id:
            try:
                existing_id = int(raw_id)
            except ValueError:
                row_errors.append(f"invalid id '{raw_id}'")
            else:
                exists = db.execute(
                    "SELECT id FROM kit_items WHERE id=? AND is_deleted=0", (existing_id,)
                ).fetchone()
                if not exists:
                    row_errors.append(f"id {existing_id} not found or deleted")
                    existing_id = None
                else:
                    op = 'update'

        preview.append({
            'line': line_num, 'op': op, 'id': existing_id,
            'model': model, 'type': kit_type, 'size': size,
            'number': number, 'name_printed': name_printed,
            'status': status, 'state': state, 'store': store,
            'profile_id': profile_id, 'team_id': team_id,
            'date_added': date_added, 'remark': remark,
            'errors': row_errors,
            'mem_display': ((mem_first + ' ' + mem_last).strip() or None),
            'team_display': team_name or None,
        })

    if not preview:
        flash("CSV-bestand heeft geen datarijen.", "error")
        return render_template("kit_import.html", preview=None)

    return render_template("kit_import.html", preview=preview)


@app.route("/kit/import/confirm", methods=["POST"])
@login_required
def kit_import_confirm():
    require_kit_access()
    raw = request.form.get('preview_data', '')
    if not raw:
        flash("Importsessie verlopen. Upload het bestand opnieuw.", "error")
        return redirect(url_for("kit_import_form"))
    try:
        staged = json.loads(raw)
    except (ValueError, TypeError):
        flash("Importsessie ongeldig. Upload het bestand opnieuw.", "error")
        return redirect(url_for("kit_import_form"))
    if not staged:
        flash("Importsessie verlopen. Upload het bestand opnieuw.", "error")
        return redirect(url_for("kit_import_form"))
    db = get_db()
    now = datetime.now(UTC).isoformat()
    inserted = updated = 0
    try:
        for row in staged:
            if row['op'] == 'insert':
                cur = db.execute(
                    "INSERT INTO kit_items "
                    "(model, type, size, number, name_printed, status, state, store, "
                    " profile_id, team_id, date_added, is_deleted, created_by, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,0,?,?)",
                    (row['model'], row['type'], row['size'],
                     row['number'], row['name_printed'],
                     row['status'], row['state'], row['store'],
                     row['profile_id'], row['team_id'], row['date_added'],
                     current_user.id, now)
                )
                iid = cur.lastrowid
                db.execute(
                    "INSERT INTO kit_log (item_id, action, profile_id, team_id, note, created_by, created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (iid, 'created', row['profile_id'], row['team_id'], None, current_user.id, now)
                )
                if row['remark']:
                    db.execute(
                        "INSERT INTO kit_log (item_id, action, profile_id, team_id, note, created_by, created_at) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (iid, 'remark', row['profile_id'], row['team_id'], row['remark'], current_user.id, now)
                    )
                inserted += 1
            else:
                existing = db.execute("SELECT * FROM kit_items WHERE id=?", (row['id'],)).fetchone()
                if not existing:
                    continue
                old_profile = str(existing['profile_id']) if existing['profile_id'] else None
                new_profile = str(row['profile_id']) if row['profile_id'] else None
                db.execute(
                    "UPDATE kit_items SET model=?, type=?, size=?, number=?, name_printed=?, "
                    "status=?, state=?, store=?, profile_id=?, team_id=?, date_added=? WHERE id=?",
                    (row['model'], row['type'], row['size'],
                     row['number'], row['name_printed'],
                     row['status'], row['state'], row['store'],
                     row['profile_id'], row['team_id'], row['date_added'], row['id'])
                )
                db.execute(
                    "INSERT INTO kit_log (item_id, action, profile_id, team_id, note, created_by, created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (row['id'], 'remark', row['profile_id'], row['team_id'],
                     'bulk import update', current_user.id, now)
                )
                if new_profile != old_profile:
                    log_action = 'assigned' if new_profile else 'unassigned'
                    log_profile = row['profile_id'] if new_profile else existing['profile_id']
                    db.execute(
                        "INSERT INTO kit_log (item_id, action, profile_id, team_id, note, created_by, created_at) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (row['id'], log_action, log_profile, row['team_id'], None, current_user.id, now)
                    )
                if row['remark']:
                    db.execute(
                        "INSERT INTO kit_log (item_id, action, profile_id, team_id, note, created_by, created_at) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (row['id'], 'remark', row['profile_id'], row['team_id'], row['remark'], current_user.id, now)
                    )
                updated += 1
        db.commit()
    except Exception as exc:
        db.rollback()
        flash(f"Import mislukt: {exc}", "error")
        return redirect(url_for("kit_list"))
    flash(f"Import voltooid: {inserted} ingevoegd, {updated} bijgewerkt.", "success")
    return redirect(url_for("kit_list"))


# ── /conflicts routes ─────────────────────────────────────────────────────────

_CONFLICT_VIEWS = ("sporthal", "teamoverlap", "persons")


@app.route("/settings/travel-times", methods=["GET", "POST"])
@login_required
def travel_times_settings():
    if not can_view_all():
        return "Forbidden", 403
    db = get_db()
    if request.method == "POST":
        venue = ' '.join(request.form.get("venue", "").split())
        key = _venue_key(venue)
        action = request.form.get("action", "")
        if not key or len(venue) > 200 or action not in ("save", "delete"):
            flash("Geef een geldige locatie en actie op.", "error")
            return redirect(url_for("travel_times_settings"))
        if action == "delete":
            cur = db.execute("DELETE FROM venue_travel_times WHERE venue_key=?", (key,))
            if cur.rowcount == 0:
                abort(404)
            message = "Reistijd verwijderd; de standaardwaarde wordt opnieuw gebruikt."
        else:
            raw_minutes = request.form.get("minutes", "").strip()
            if (not raw_minutes.isascii() or not raw_minutes.isdigit()
                    or len(raw_minutes) > 4 or int(raw_minutes) > 1440):
                flash("Geef een reistijd tussen 0 en 1440 minuten op.", "error")
                return redirect(url_for("travel_times_settings"))
            db.execute(
                "INSERT INTO venue_travel_times (venue_key, venue_name, minutes) VALUES (?, ?, ?) "
                "ON CONFLICT(venue_key) DO UPDATE SET venue_name=excluded.venue_name, minutes=excluded.minutes",
                (key, venue, int(raw_minutes))
            )
            message = "Reistijd opgeslagen."
        db.commit()
        flash(message, "success")
        return redirect(url_for("travel_times_settings"))

    saved = {r['venue_key']: dict(r) for r in db.execute(
        "SELECT venue_key, venue_name, minutes FROM venue_travel_times"
    ).fetchall()}
    _, matches = _get_match_cache(db)
    venues = {key: row['venue_name'] for key, row in saved.items()}
    for m in matches or []:
        venue = ' '.join((m.get('sporthal') or '').split())
        if venue and _venue_key(venue) != _venue_key(BELVOC_SPORTHAL):
            venues.setdefault(_venue_key(venue), venue)
    rows = [{'venue': venue, 'minutes': saved[key]['minutes'] if key in saved else None}
            for key, venue in sorted(venues.items(), key=lambda item: item[1].casefold())]
    return render_template("travel_times_settings.html", venues=rows,
                           fallback_minutes=TRAVEL_FALLBACK_MINUTES)


def _compute_conflicts(db, requested_season_id, raw_compare, include_players=False):
    ucond, uparams = _uid_cond()
    seasons = [dict(s) for s in db.execute(
        f"SELECT id, name FROM seasons WHERE 1=1{ucond} ORDER BY name DESC", uparams
    ).fetchall()]

    valid_season_ids = {s['id'] for s in seasons}
    selected_season_id = requested_season_id
    if selected_season_id not in valid_season_ids:
        selected_season_id = seasons[0]['id'] if seasons else None

    fetched_at, all_matches = _get_match_cache(db)
    no_cache = all_matches is None
    cache_outdated = bool(all_matches) and not any(m.get('nr') for m in all_matches)
    sporthal_conflicts = []
    sporthal_warnings  = []
    team_overlaps      = []
    adhoc_overlaps     = []
    roster_overlaps    = []
    person_conflicts   = {}
    available_teams    = []
    team_labels        = {}
    compare_teams      = []
    travel_warnings    = []
    team_schedule      = []
    schedule           = None
    if not no_cache and selected_season_id:
        future = _filter_future_matches(all_matches)

        # All club teams that have a federation reeks code configured.
        # Season-scoping is implicit: only reeks codes that appear in the current XML
        # cache will produce ploeg values, so teams from old seasons (with stale reeks)
        # drop off naturally once the XML is refreshed for the new season.
        season_reeks_rows = db.execute(
            "SELECT short_name, name, federation_reeks FROM club_teams "
            "WHERE federation_reeks IS NOT NULL"
        ).fetchall()
        season_reeks = {r['federation_reeks'] for r in season_reeks_rows}

        schedule_ctx = _load_schedule_context(db, selected_season_id, season_reeks)
        detected = _detect_schedule(future, schedule_ctx, include_players)
        sporthal_groups    = detected['sporthal_groups']
        sporthal_conflicts = [g for g in sporthal_groups if g['severity'] == 'conflict']
        sporthal_warnings  = [g for g in sporthal_groups if g['severity'] == 'warning']
        travel_matches     = detected['travel_matches']
        roster_overlaps    = detected['roster_overlaps']
        person_conflicts   = detected['person_conflicts']
        schedule = {'future': future, 'ctx': schedule_ctx}

        # All XML matches for the season's teams (past + future) so the picker stays
        # populated even when all scheduled matches have already been played.
        if season_reeks:
            season_all    = [m for m in all_matches if m.get('reeks') in season_reeks]
        else:
            # Fallback: no players configured for this season → show all future teams
            season_all    = list(future)

        travel_warnings = sorted({
            (m.get('sporthal') or 'Onbekende locatie', m['travel_status'])
            for m in travel_matches if m['travel_status'] in ('fallback', 'uncertain')
        })

        # Team identity for the picker/overlap check must be the federation_reeks code,
        # not the XML 'ploeg' string: several club teams (e.g. a shared "B" squad) can
        # play under the exact same 'ploeg' name across different age-category reeks,
        # so filtering by 'ploeg' would pull in matches from teams that weren't picked.
        season_reeks_present = {m['reeks'] for m in season_all if m.get('reeks')}
        available_teams = sorted(season_reeks & season_reeks_present)
        raw_compare = raw_compare or []
        compare_teams = [t for t in raw_compare if t in available_teams]
        if len(compare_teams) >= 2:
            overlap_matches = [m for m in travel_matches if m.get('reeks') in compare_teams]
            adhoc_overlaps = _detect_team_overlaps(overlap_matches)
        if len(compare_teams) == 1:
            team_schedule = _team_schedule_days(travel_matches, compare_teams[0])

        # federation_reeks uniquely identifies a set of matches, but a combined-age
        # competition can have 2+ club_teams rows sharing the same reeks (e.g. JU17A
        # and JU19 fielding the exact same team/matches) — join their short_names so
        # the picker shows one checkbox labelled "JU17A / JU19" instead of silently
        # dropping one of them.
        reeks_short_names = {}
        for r in season_reeks_rows:
            if r['federation_reeks']:
                reeks_short_names.setdefault(r['federation_reeks'], []).append(r['short_name'])
        team_labels = {
            reeks: " / ".join(dict.fromkeys(names))
            for reeks, names in reeks_short_names.items()
        }

    sporthal_conflicts = [_sporthal_conflict(g) for g in sporthal_conflicts]
    sporthal_warnings  = [_sporthal_conflict(g) for g in sporthal_warnings]
    team_overlaps      = [_team_overlap_conflict(g, team_labels, shared) for g, shared in roster_overlaps]
    person_conflicts   = {
        name: [_person_conflict(name, g) for g in groups]
        for name, groups in person_conflicts.items()
    }

    return {
        "sporthal_conflicts": sporthal_conflicts,
        "sporthal_warnings": sporthal_warnings,
        "team_overlaps": team_overlaps,
        "adhoc_overlaps": adhoc_overlaps,
        "team_schedule": team_schedule,
        "available_teams": available_teams,
        "team_labels": team_labels,
        "compare_teams": compare_teams,
        "include_players": include_players,
        "person_conflicts": person_conflicts,
        "travel_warnings": travel_warnings,
        "fetched_at": fetched_at,
        "no_cache": no_cache,
        "cache_outdated": cache_outdated,
        "seasons": seasons,
        "selected_season_id": selected_season_id,
        "schedule": schedule,
    }


def _conflict_view_args(ctx):
    """URL args that carry the current view state across links, forms and redirects."""
    args = {"season_id": ctx["selected_season_id"]}
    if request.values.get("show_resolved") == "1":
        args["show_resolved"] = "1"
    if ctx["include_players"]:
        args["include_players"] = "1"
    if ctx["compare_teams"]:
        args["compare_teams"] = ctx["compare_teams"]
    if ctx.get("team_filter"):
        args["team"] = ctx["team_filter"]
    return args


def _render_conflicts(conflict_view):
    db = get_db()
    ctx = _compute_conflicts(db, request.args.get("season_id", type=int),
                             request.args.getlist("compare_teams"),
                             request.args.get("include_players") == "1")
    show_resolved = request.args.get("show_resolved") == "1"

    resolutions = _load_resolutions(db)
    history = _load_resolution_history(db)
    all_conflicts = _all_conflicts(ctx)
    _attach_resolutions(all_conflicts, resolutions, history)
    vanished_types = {
        "sporthal": ("sporthal",),
        "teamoverlap": ("teamoverlap",),
        "persons": ("persons", "player_persons") if ctx["include_players"] else ("persons",),
    }[conflict_view]
    vanished = []
    if not ctx["no_cache"] and not ctx["cache_outdated"]:
        vanished = _vanished_resolutions(resolutions, history, {c["key"] for c in all_conflicts},
                                         vanished_types, ctx["selected_season_id"])

    open_counts = {
        "sporthal": sum(1 for c in ctx["sporthal_conflicts"] if c["is_open"]),
        "teamoverlap": sum(1 for c in ctx["team_overlaps"] if c["is_open"]),
        "persons": sum(1 for groups in ctx["person_conflicts"].values()
                       if any(c["is_open"] for c in groups)),
    }
    # Teams that take part in at least one shared-player overlap. ?team= values outside that
    # list are ignored; selecting every team is the same as no filter.
    team_options = sorted({m['reeks'] for c in ctx["team_overlaps"] for m in c["matches"] if m.get('reeks')})
    team_filter = [t for t in dict.fromkeys(request.args.getlist("team")) if t in team_options]
    if len(team_filter) == len(team_options):
        team_filter = []
    ctx["team_filter"] = team_filter
    if team_filter:
        ctx["team_overlaps"] = [c for c in ctx["team_overlaps"]
                                if any(m.get('reeks') in team_filter for m in c["matches"])]

    hidden_resolved = 0
    if not show_resolved:
        def only_open(conflicts):
            nonlocal hidden_resolved
            kept = [c for c in conflicts if c["is_open"]]
            hidden_resolved += len(conflicts) - len(kept)
            return kept
        ctx["sporthal_conflicts"] = only_open(ctx["sporthal_conflicts"])
        ctx["sporthal_warnings"] = only_open(ctx["sporthal_warnings"])
        ctx["team_overlaps"] = only_open(ctx["team_overlaps"])
        ctx["person_conflicts"] = {
            name: kept for name, groups in ctx["person_conflicts"].items()
            if (kept := only_open(groups))
        }

    return render_template(
        "conflicts.html",
        conflict_view=conflict_view,
        travel_fallback_minutes=TRAVEL_FALLBACK_MINUTES,
        conflict_statuses=CONFLICT_STATUSES,
        status_labels=CONFLICT_STATUS_LABELS,
        open_counts=open_counts,
        team_options=team_options,
        hidden_resolved=hidden_resolved,
        show_resolved=show_resolved,
        vanished=vanished,
        view_args=_conflict_view_args(ctx),
        **ctx,
    )


@app.route("/conflicts")
@login_required
def conflicts_page():
    return redirect(url_for("conflicts_sporthal", **request.args))


@app.route("/conflicts/sporthal")
@login_required
def conflicts_sporthal():
    return _render_conflicts("sporthal")


@app.route("/conflicts/teamoverlap")
@login_required
def conflicts_teamoverlap():
    return _render_conflicts("teamoverlap")


@app.route("/conflicts/persons")
@login_required
def conflicts_persons():
    return _render_conflicts("persons")


def _conflicts_redirect_after_action(season_id, anchor=None):
    view = request.form.get("view", "sporthal")
    if view not in _CONFLICT_VIEWS:
        view = "sporthal"
    endpoint = "conflicts_" + view
    args = {"season_id": season_id}
    if request.form.get("show_resolved") == "1":
        args["show_resolved"] = "1"
    if request.form.get("include_players") == "1":
        args["include_players"] = "1"
    compare = [t for t in request.form.getlist("compare_teams") if t]
    if compare:
        args["compare_teams"] = compare
    teams = [t for t in dict.fromkeys(request.form.getlist("team")) if t and len(t) <= 100][:50]
    if teams:
        args["team"] = teams
    if anchor:
        args["_anchor"] = anchor
    return redirect(url_for(endpoint, **args))


@app.route("/conflicts/refresh", methods=["POST"])
@login_required
def conflicts_refresh():
    season_id_str = request.form.get("season_id", "").strip()
    season_id = int(season_id_str) if season_id_str.isdigit() else None
    xml_bytes, fetch_err = _fetch_federation_xml()
    if xml_bytes is None:
        flash(f"Fout bij ophalen wedstrijddata: {fetch_err}", "error")
        return _conflicts_redirect_after_action(season_id)
    matches = _parse_federation_xml(xml_bytes)
    db = get_db()
    _store_match_cache(db, matches)
    db.commit()
    return _conflicts_redirect_after_action(season_id)


@app.route("/conflicts/upload-xml", methods=["POST"])
@login_required
def conflicts_upload_xml():
    """Accept a manually uploaded Volleyadmin2 XML file and store it as the match cache."""
    season_id_str = request.form.get("season_id", "").strip()
    season_id = int(season_id_str) if season_id_str.isdigit() else None
    f = request.files.get("xml_file")
    if not f or not f.filename:
        flash("Selecteer een XML-bestand om te uploaden.", "error")
        return _conflicts_redirect_after_action(season_id)
    try:
        xml_bytes = f.read()
    except Exception as exc:
        flash(f"Bestand kon niet worden gelezen: {exc}", "error")
        return _conflicts_redirect_after_action(season_id)
    matches = _parse_federation_xml(xml_bytes)
    if not matches:
        flash("Het XML-bestand bevat geen wedstrijdgegevens of is ongeldig.", "error")
        return _conflicts_redirect_after_action(season_id)
    db = get_db()
    _store_match_cache(db, matches)
    db.commit()
    flash(f"Wedstrijddata geladen: {len(matches)} wedstrijden.", "success")
    return _conflicts_redirect_after_action(season_id)


@app.route("/conflicts/resolution", methods=["POST"])
@login_required
def conflicts_resolution():
    if not can_view_all():
        return "Forbidden", 403
    key = request.form.get("conflict_key", "").strip()
    action = request.form.get("action", "save")
    if len(key) > 500 or not _CONFLICT_KEY_RE.match(key) or action not in ("save", "delete"):
        abort(400)
    season_id = request.form.get("season_id", type=int)
    anchor = _conflict_anchor(key)
    db = get_db()
    existing = db.execute("SELECT * FROM conflict_resolutions WHERE conflict_key=?", (key,)).fetchone()
    now = datetime.now(UTC).isoformat()

    if action == "delete":
        if existing is None:
            abort(404)
        db.execute("DELETE FROM conflict_resolutions WHERE conflict_key=?", (key,))
        db.execute(
            "INSERT INTO conflict_resolution_log (conflict_key, old_status, new_status, comment, changed_by, changed_at) "
            "VALUES (?,?,?,?,?,?)",
            (key, existing["status"], None, "Beoordeling verwijderd", current_user.email, now)
        )
        db.commit()
        flash("Beoordeling verwijderd.", "success")
        return _conflicts_redirect_after_action(season_id)

    status = request.form.get("status", "")
    comment = request.form.get("comment", "").strip()
    if status not in CONFLICT_STATUS_LABELS or len(comment) > CONFLICT_COMMENT_MAX:
        abort(400)

    ctx = _compute_conflicts(db, season_id, request.form.getlist("compare_teams"),
                             request.form.get("include_players") == "1")
    conflict = next((c for c in _all_conflicts(ctx) if c["key"] == key), None)
    if conflict is None and existing is None:
        flash("Dit conflict bestaat niet meer; de pagina is mogelijk verouderd.", "error")
        return _conflicts_redirect_after_action(season_id)
    if conflict is not None:
        fingerprint, snapshot_json = conflict["fingerprint"], json.dumps(conflict["snapshot"])
        resolution_season = None if conflict["type"] == "sporthal" else ctx["selected_season_id"]
    else:
        fingerprint, snapshot_json = existing["fingerprint"], existing["snapshot_json"]
        resolution_season = existing["season_id"]

    if (existing is not None and existing["status"] == status
            and existing["comment"] == comment and existing["fingerprint"] == fingerprint):
        flash("Geen wijzigingen om op te slaan.", "warning")
        return _conflicts_redirect_after_action(season_id, anchor)

    try:
        db.execute(
            "INSERT INTO conflict_resolutions "
            "(conflict_key, conflict_type, status, comment, fingerprint, snapshot_json, updated_by, updated_at, season_id) "
            "VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(conflict_key) DO UPDATE SET status=excluded.status, comment=excluded.comment, "
            "fingerprint=excluded.fingerprint, snapshot_json=excluded.snapshot_json, "
            "updated_by=excluded.updated_by, updated_at=excluded.updated_at, season_id=excluded.season_id",
            (key, _conflict_type_from_key(key), status, comment, fingerprint, snapshot_json,
             current_user.email, now, resolution_season)
        )
        db.execute(
            "INSERT INTO conflict_resolution_log (conflict_key, old_status, new_status, comment, changed_by, changed_at) "
            "VALUES (?,?,?,?,?,?)",
            (key, existing["status"] if existing else None, status, comment, current_user.email, now)
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        print(f"conflicts_resolution error: {exc}", file=sys.stderr)
        flash("Opslaan van de beoordeling is mislukt.", "error")
        return _conflicts_redirect_after_action(season_id, anchor)
    flash("Beoordeling opgeslagen.", "success")
    return _conflicts_redirect_after_action(season_id, anchor)


# ── Conflict resolutions (status + comment per computed conflict) ─────────────
# Conflicts are never stored; a resolution is attached to a deterministic key built
# from the federation match numbers, plus a fingerprint of the members' date/time/venue
# so a later schedule change can be flagged as "changed since reviewed".

CONFLICT_STATUSES = [
    ("open", "Open"),
    ("ok", "OK"),
    ("no_action", "Geen actie nodig"),
    ("consider_moving", "Overweeg verplaatsing"),
    ("waiting_opponent", "Wacht op tegenpartij"),
    ("moved", "Verplaatst"),
]
CONFLICT_STATUS_LABELS = dict(CONFLICT_STATUSES)
_RESOLVED_STATUSES = frozenset({"ok", "no_action", "moved"})
CONFLICT_COMMENT_MAX = 2000
_CONFLICT_KEY_RE = re.compile(r'^(sporthal\|\d{4}-\d{2}-\d{2}|team\|[\w.+-]+|(person|player)\|\d+\|[\w.+-]+)$')
_CONFLICT_KEY_TYPES = {"sporthal": "sporthal", "team": "teamoverlap", "person": "persons",
                       "player": "player_persons"}


def _conflict_type_from_key(key):
    return _CONFLICT_KEY_TYPES[key.split("|", 1)[0]]


def _conflict_anchor(key):
    return "c-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]


def _match_ref(m):
    """Stable identifier of a federation match: its `nr`, or a hash of reeks + teams for
    cache entries stored before `nr` was parsed."""
    nr = (m.get('nr') or '').strip()
    if nr:
        return re.sub(r'[^\w.-]', '_', nr)
    raw = '|'.join((m.get('reeks') or '', m.get('thuisploeg') or '', m.get('bezoekersploeg') or ''))
    return 'x' + hashlib.sha1(raw.encode('utf-8')).hexdigest()[:10]


def _refs_key(matches):
    refs = '+'.join(sorted({_match_ref(m) for m in matches}))
    return refs if len(refs) <= 200 else 'h' + hashlib.sha1(refs.encode('utf-8')).hexdigest()[:24]


def _conflict_fingerprint(matches):
    parts = sorted('|'.join((_match_ref(m), m.get('datum') or '', m.get('aanvangsuur') or '',
                             m.get('sporthal') or '')) for m in matches)
    return hashlib.sha1('\n'.join(parts).encode('utf-8')).hexdigest()


def _parse_datum(value):
    try:
        return datetime.strptime(value, "%d/%m/%Y").date()
    except (TypeError, ValueError):
        return None


def _make_conflict(ctype, key, title, matches, **extra):
    fields = ('reeks', 'datum', 'aanvangsuur', 'thuisploeg', 'bezoekersploeg', 'sporthal')
    return {
        'type': ctype,
        'key': key,
        'anchor': _conflict_anchor(key),
        'title': title,
        'matches': matches,
        'fingerprint': _conflict_fingerprint(matches),
        'snapshot': {'title': title, 'matches': [{f: m.get(f) or '' for f in fields} for m in matches]},
        **extra,
    }


def _sporthal_conflict(group):
    matches = group['matches']
    day = _parse_datum(matches[0]['datum'])
    return _make_conflict('sporthal', f"sporthal|{day.isoformat()}",
                          f"{matches[0]['datum']} · {BELVOC_SPORTHAL}", matches,
                          severity=group['severity'])


def _team_overlap_conflict(group, team_labels, shared_players=()):
    reeks = sorted({m.get('reeks') or '' for m in group})
    title = f"{group[0]['datum']} · " + " / ".join(team_labels.get(r, r) for r in reeks)
    return _make_conflict('teamoverlap', f"team|{_refs_key(group)}", title, group,
                          shared_players=list(shared_players))


def _person_conflict(name, group):
    is_player = group[0].get('person_kind') == 'player'
    prefix, ctype = ('player', 'player_persons') if is_player else ('person', 'persons')
    return _make_conflict(ctype, f"{prefix}|{group[0].get('profile_id')}|{_refs_key(group)}",
                          f"{name} · {group[0]['datum']}", group)


def _all_conflicts(ctx):
    return (ctx["sporthal_conflicts"] + ctx["sporthal_warnings"] + ctx["team_overlaps"]
            + [c for groups in ctx["person_conflicts"].values() for c in groups])


def _load_resolutions(db):
    return {r['conflict_key']: dict(r) for r in db.execute(
        "SELECT conflict_key, conflict_type, status, comment, fingerprint, snapshot_json, "
        "updated_by, updated_at, season_id FROM conflict_resolutions"
    ).fetchall()}


def _load_resolution_history(db):
    history = {}
    for r in db.execute(
        "SELECT conflict_key, old_status, new_status, comment, changed_by, changed_at "
        "FROM conflict_resolution_log ORDER BY id DESC"
    ).fetchall():
        history.setdefault(r['conflict_key'], []).append(dict(r))
    return history


def _attach_resolutions(conflicts, resolutions, history):
    """Add 'resolution', 'history' and 'is_open' to each conflict. A conflict needs
    attention (is_open) when it has no resolved status or its matches changed since the
    resolution was saved."""
    for c in conflicts:
        stored = resolutions.get(c['key'])
        c['history'] = history.get(c['key'], [])
        if stored is None:
            c['resolution'] = None
            c['is_open'] = True
            continue
        changed = stored['fingerprint'] != c['fingerprint']
        c['resolution'] = {**stored, 'changed': changed}
        c['is_open'] = changed or stored['status'] not in _RESOLVED_STATUSES


def _vanished_resolutions(resolutions, history, current_keys, types, season_id):
    """Saved resolutions whose conflict is no longer detected (e.g. a match was moved)
    but that still concern upcoming matches. Roster-derived conflicts are only
    comparable within the season they were saved for."""
    today = datetime.now().date()
    result = []
    for key, stored in resolutions.items():
        if key in current_keys or stored['conflict_type'] not in types:
            continue
        if stored['conflict_type'] != 'sporthal' and stored['season_id'] != season_id:
            continue
        try:
            snapshot = json.loads(stored['snapshot_json'])
        except (TypeError, ValueError):
            continue
        dates = [d for d in (_parse_datum(m.get('datum')) for m in snapshot.get('matches', [])) if d]
        if not dates or max(dates) < today:
            continue
        result.append({**stored, 'anchor': _conflict_anchor(key), 'snapshot': snapshot,
                       'history': history.get(key, []), 'first_date': min(dates)})
    result.sort(key=lambda r: (r['first_date'], r['conflict_key']))
    return result


# ── Federation conflict-checker helpers ───────────────────────────────────────

BELVOC_STAMNUMMER = "O-2186"
BELVOC_SPORTHAL   = "Belsele, Sporthal De Klavers"
TRAVEL_FALLBACK_MINUTES = 30


def _venue_key(name):
    return ' '.join((name or '').split()).casefold()


def _venue_travel_estimates(db):
    return {row['venue_key']: row['minutes'] for row in db.execute(
        "SELECT venue_key, minutes FROM venue_travel_times"
    ).fetchall()}


def _with_travel(match, estimates):
    result = {key: value for key, value in match.items()
              if key not in ('overlap_duration', '_s', '_e', '_segs')}
    home = 'vc belvoc belsele' in _normalize_ploeg(match.get('thuisploeg') or '')
    away = 'vc belvoc belsele' in _normalize_ploeg(match.get('bezoekersploeg') or '')
    key = _venue_key(match.get('sporthal'))
    # Matches in the home hall need no travel, including Belvoc-vs-Belvoc fixtures
    # where both team names match.
    if key == _venue_key(BELVOC_SPORTHAL) or (home and not away):
        status, minutes = 'home', 0
    elif away and not home:
        if key and key in estimates:
            status, minutes = 'estimated', estimates[key]
        else:
            status, minutes = 'fallback', TRAVEL_FALLBACK_MINUTES
    else:
        status, minutes = 'uncertain', TRAVEL_FALLBACK_MINUTES
    result['travel_status'] = status
    result['travel_minutes'] = minutes
    return result


def _normalize_ploeg(name):
    """Strip (+) suffix, collapse whitespace, lowercase — used for team-name matching."""
    return ' '.join(name.replace('(+)', '').split()).lower()


def _overlap_duration(s1, e1, s2, e2):
    """Return 'N min (P%)' overlap string, or None when the intervals do not overlap."""
    overlap_start = max(s1, s2)
    overlap_end   = min(e1, e2)
    if overlap_start < overlap_end:
        duration = (overlap_end - overlap_start).total_seconds() / 60
        pct      = duration / ((e2 - s2).total_seconds() / 60) * 100
        return f"{duration:.0f} min ({pct:.0f}%)"
    return None


_PROMO_REEKS_RE = re.compile(r'^(OHP|ODP|OBP)', re.IGNORECASE)


def _match_segments(m):
    """Return a list of (seg_type, start_dt, end_dt) tuples for a match dict.

    Mirrors the timing model in buildRow() (static/js/conflict-timeline.js):
      - Non-promo: warmup (kickoff-60 -> kickoff), game (kickoff -> kickoff+120)
      - Promo (OHP/ODP/OBP reeks): warmup (kickoff-150 -> kickoff-90),
        reserve (kickoff-90 -> kickoff-30), warmup (kickoff-30 -> kickoff),
        game (kickoff -> kickoff+120)
    Returns [] if the match's datum/aanvangsuur can't be parsed.
    """
    try:
        kickoff = datetime.strptime(f"{m['datum']} {m['aanvangsuur']}", "%d/%m/%Y %H:%M")
    except Exception:
        return []
    is_promo = bool(_PROMO_REEKS_RE.match(m.get('reeks', '') or ''))
    if is_promo:
        return [
            ('warmup',  kickoff - timedelta(minutes=150), kickoff - timedelta(minutes=90)),
            ('reserve', kickoff - timedelta(minutes=90),  kickoff - timedelta(minutes=30)),
            ('warmup',  kickoff - timedelta(minutes=30),  kickoff),
            ('game',    kickoff,                          kickoff + timedelta(minutes=120)),
        ]
    return [
        ('warmup', kickoff - timedelta(minutes=60), kickoff),
        ('game',   kickoff,                          kickoff + timedelta(minutes=120)),
    ]


_ACTUAL_PLAY_SEG_TYPES = ('game', 'reserve')


def _day_concurrency_groups(day_ms):
    """Time-sweep over a single day's matches (with '_segs' already attached) to find
    true concurrency at the sporthal — how many matches physically occupy the hall at
    the same instant. BELVOC_SPORTHAL has two courts, so what matters is how many
    matches are actually PLAYING ('game' or 'reserve' segment) at the same instant, not
    merely present (a team quietly warming up alongside an ongoing game/another warm-up
    doesn't contend for a court):
      - 'conflict' (red): some instant has 3+ matches with an actual-play segment
        active simultaneously — a genuine over-booked court (exceeds both courts).
      - 'warning' (yellow): some instant has exactly 2 matches actively playing AND a
        3rd (or more) match concurrently active there too (any segment type) — both
        courts are already in real use and another team needs the hall at the same
        time, cutting it close even though no court is technically double-booked.
      - Neither (dropped entirely): every instant has at most 1 match actually playing,
        however many others are merely warming up alongside it — with a free court
        available, this is normal and not flagged.

    Returns (involved_indices, severity) — involved_indices is the set of day_ms
    indices that participate in some instant meeting the 'conflict' or 'warning'
    condition above; severity is 'conflict', 'warning', or None if neither condition is
    ever met (in which case involved_indices is empty and the day is not shown at all).
    """
    boundaries = sorted({t for m in day_ms for _, s, e in m['_segs'] for t in (s, e)})

    involved = set()
    severity = None
    for i in range(len(boundaries) - 1):
        t0, t1 = boundaries[i], boundaries[i + 1]
        if t0 >= t1:
            continue
        mid = t0 + (t1 - t0) / 2
        active = []
        for idx, m in enumerate(day_ms):
            for seg_type, s, e in m['_segs']:
                if s <= mid < e:
                    active.append((idx, seg_type))
                    break
        actual_play = sum(1 for _, t in active if t in _ACTUAL_PLAY_SEG_TYPES)
        if actual_play >= 3:
            involved.update(idx for idx, _ in active)
            severity = 'conflict'
        elif actual_play >= 2 and len(active) >= 3:
            involved.update(idx for idx, _ in active)
            if severity != 'conflict':
                severity = 'warning'

    return involved, severity


def _fetch_federation_xml():
    """Fetch the Volleyadmin2 XML for BELVOC_STAMNUMMER; returns (bytes, None) or (None, str_error)."""
    url = f"http://www.volleyadmin2.be/services/wedstrijden_xml.php?stamnummer={BELVOC_STAMNUMMER}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Referer": "http://www.volleyadmin2.be/",
        "Accept": "text/xml,application/xml,application/xhtml+xml,*/*;q=0.9",
        "Accept-Language": "nl-BE,nl;q=0.9,en;q=0.8",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=20)
        resp.raise_for_status()
        return resp.content, None
    except Exception as exc:
        print(f"_fetch_federation_xml error: {exc}", file=sys.stderr)
        return None, str(exc)


def _parse_federation_xml(xml_bytes):
    """Parse Volleyadmin2 XML bytes; returns list of match dicts."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        print(f"_parse_federation_xml parse error: {exc}", file=sys.stderr)
        return []
    matches = []
    for w in root.findall('.//wedstrijd'):
        datum       = w.findtext('datum', default='')
        aanvangsuur = w.findtext('aanvangsuur', default='')
        reeks       = w.findtext('reeks', default='')
        promo       = reeks.startswith(('OHP', 'ODP', 'OBP'))
        try:
            base_dt  = datetime.strptime(f"{datum} {aanvangsuur}", "%d/%m/%Y %H:%M")
            offset   = timedelta(minutes=150) if promo else timedelta(minutes=60)
            start_dt = base_dt - offset
            einde_dt = base_dt + timedelta(hours=2)
            start_str = start_dt.strftime("%d/%m/%Y %H:%M")
            einde_str = einde_dt.strftime("%d/%m/%Y %H:%M")
        except ValueError:
            start_str = datum + ' ' + aanvangsuur
            einde_str = ''
        thuisploeg     = w.findtext('thuisploeg', default='')
        bezoekersploeg = w.findtext('bezoekersploeg', default='')
        ploeg = thuisploeg if 'vc belvoc belsele' in thuisploeg.lower() else bezoekersploeg
        matches.append({
            'nr':             (w.findtext('nr', default='') or '').strip(),
            'postponed':      (w.findtext('postponed', default='') or '').strip() == '1',
            'datum':          datum,
            'aanvangsuur':    aanvangsuur,
            'reeks':          reeks,
            'thuisploeg':     thuisploeg,
            'bezoekersploeg': bezoekersploeg,
            'ploeg':          ploeg,
            'sporthal':       w.findtext('sporthal', default=''),
            'start':          start_str,
            'einde':          einde_str,
        })
    return matches


def _filter_future_matches(matches):
    """Return only matches with start >= now()."""
    now = datetime.now()
    result = []
    for m in matches:
        try:
            start_dt = datetime.strptime(m['start'], "%d/%m/%Y %H:%M")
        except Exception:
            continue
        if start_dt >= now:
            result.append(m)
    return result


def _get_match_cache(db):
    """Return (fetched_at_str, matches_list) or (None, None) when cache is empty."""
    row = db.execute(
        "SELECT fetched_at, matches_json FROM federation_match_cache WHERE id=1"
    ).fetchone()
    if not row:
        return None, None
    try:
        return row['fetched_at'], json.loads(row['matches_json'])
    except Exception:
        return None, None


def _store_match_cache(db, matches):
    """Upsert the full match list into federation_match_cache."""
    fetched_at = datetime.now(UTC).isoformat()
    db.execute(
        "INSERT OR REPLACE INTO federation_match_cache (id, fetched_at, matches_json) VALUES (1,?,?)",
        (fetched_at, json.dumps(matches))
    )


def _known_reeks_from_cache(db):
    """Return a sorted list of unique reeks codes from the match cache, or [] if no cache."""
    _, matches = _get_match_cache(db)
    if not matches:
        return []
    return sorted({m['reeks'] for m in matches if m.get('reeks')})


def _detect_sporthal_conflicts(matches):
    """Return list of {'matches': [...], 'severity': 'conflict'|'warning'} dicts.

    BELVOC_SPORTHAL has two courts. See _day_concurrency_groups() for the exact
    severity rule: 'conflict' (red) when 3+ matches are actually playing at the same
    instant, 'warning' (yellow) when 2 matches are playing and a 3rd is concurrently
    active (any segment type), and no flag at all when at most 1 match is playing
    however many others are merely warming up alongside it. Each match dict gets an
    'overlap_duration' field (best pairwise whole-block overlap string among the other
    matches in its group)."""
    sporthal_matches = [m for m in matches if m.get('sporthal') == BELVOC_SPORTHAL]

    # Attach datetime objects + segment breakdown temporarily
    for m in sporthal_matches:
        try:
            m['_s'] = datetime.strptime(m['start'], "%d/%m/%Y %H:%M")
            m['_e'] = datetime.strptime(m['einde'], "%d/%m/%Y %H:%M")
        except Exception:
            m['_s'] = None
            m['_e'] = None
        m['_segs'] = _match_segments(m)

    sporthal_matches = [m for m in sporthal_matches if m['_s'] and m['_e'] and m['_segs']]

    per_day = {}
    for m in sporthal_matches:
        per_day.setdefault(m['_s'].date(), []).append(m)

    groups = []
    for _, day_ms in per_day.items():
        day_ms = sorted(day_ms, key=lambda x: (x['_s'], x.get('reeks', ''), x.get('bezoekersploeg', '')))
        if len(day_ms) < 3:
            continue

        involved, severity = _day_concurrency_groups(day_ms)
        if not involved:
            continue

        group = sorted([day_ms[idx] for idx in involved],
                       key=lambda x: (x['_s'], x.get('reeks', ''), x.get('bezoekersploeg', '')))
        for m in group:
            best, best_min = None, -1
            for other in group:
                if other is m:
                    continue
                od = _overlap_duration(other['_s'], other['_e'], m['_s'], m['_e'])
                if od:
                    mins = int(od.split(' ', 1)[0])
                    if mins > best_min:
                        best_min, best = mins, od
            m['overlap_duration'] = best
        groups.append({'matches': group, 'severity': severity})

    groups.sort(key=lambda g: g['matches'][0]['_s'])

    # Clean up temporary fields
    for m in sporthal_matches:
        m.pop('_s', None)
        m.pop('_e', None)
        m.pop('_segs', None)

    return groups


def _detect_team_overlaps(matches):
    return [group for group in _travel_overlap_groups(matches)
            if len({m.get('reeks') for m in group}) >= 2]


def _team_schedule_days(matches, reeks):
    """Return per-day cards listing every match of `reeks`, sorted by kickoff."""
    days = {}
    for m in matches:
        if m.get('reeks') != reeks:
            continue
        try:
            kickoff = datetime.strptime(f"{m['datum']} {m['aanvangsuur']}", "%d/%m/%Y %H:%M")
        except (KeyError, TypeError, ValueError):
            continue
        days.setdefault(kickoff.date(), []).append((kickoff, {**m, 'overlap_duration': None}))
    return [
        {'datum': day.strftime("%d/%m/%Y"), 'rows': [row for _, row in sorted(rows, key=lambda r: r[0])]}
        for day, rows in sorted(days.items())
    ]


def _travel_overlap_groups(matches):
    windows = []
    for match in matches:
        try:
            start = datetime.strptime(match['start'], "%d/%m/%Y %H:%M")
            end = datetime.strptime(match['einde'], "%d/%m/%Y %H:%M")
        except (KeyError, TypeError, ValueError) as exc:
            print(f"_travel_overlap_groups: ongeldige wedstrijdtijd: {exc}", file=sys.stderr)
            continue
        if end <= start:
            print("_travel_overlap_groups: eindtijd ligt niet na de starttijd", file=sys.stderr)
            continue
        travel = timedelta(minutes=match['travel_minutes'])
        windows.append(({**match}, start - travel, end + travel))
    windows.sort(key=lambda item: (item[1], item[0].get('reeks', ''),
                                   item[0].get('bezoekersploeg', '')))

    components = []
    current = []
    latest_end = None
    for window in windows:
        if current and window[1] >= latest_end:
            if len(current) > 1:
                components.append(current)
            current = []
        current.append(window)
        latest_end = max(latest_end, window[2]) if len(current) > 1 else window[2]
    if len(current) > 1:
        components.append(current)

    groups = []
    for component in components:
        group = []
        for row, start, end in component:
            overlaps = [(min(end, other_end) - max(start, other_start), other_start, other_end)
                        for other, other_start, other_end in component
                        if other is not row and start < other_end and end > other_start]
            _, other_start, other_end = max(overlaps, key=lambda item: item[0])
            row['overlap_duration'] = _overlap_duration(other_start, other_end, start, end)
            group.append(row)
        groups.append(group)
    return groups


def _load_people(db, season_id):
    """Return (team_lookup, people) from the season's rosters.

    team_lookup maps (_normalize_ploeg(ct.name), ct.federation_reeks) → club_team.id;
    people maps profile_id → {'name', 'teams': {team_id: 'coach' | 'speler'}, 'is_coach'}."""
    team_rows = db.execute(
        "SELECT id, name, federation_reeks FROM club_teams WHERE federation_reeks IS NOT NULL"
    ).fetchall()
    team_lookup = {(_normalize_ploeg(t['name']), t['federation_reeks']): t['id'] for t in team_rows}

    roster = db.execute(
        "SELECT ctp.team_id, ctp.profile_id, ctp.roles, pp.first_name, pp.last_name "
        "FROM club_team_players ctp "
        "JOIN player_profiles pp ON pp.id = ctp.profile_id "
        "WHERE ctp.season_id=? AND ctp.profile_id IS NOT NULL",
        (season_id,)
    ).fetchall()
    people = {}
    for r in roster:
        roles = r['roles'] or ''
        is_coach = 'coach' in roles
        is_player = not roles or 'player' in roles
        if not (is_coach or is_player):
            continue
        person = people.setdefault(r['profile_id'], {
            'name': (r['first_name'] + ' ' + r['last_name']).strip(),
            'teams': {},
            'is_coach': False,
        })
        person['is_coach'] = person['is_coach'] or is_coach
        if is_coach:
            person['teams'][r['team_id']] = 'coach'
        else:
            person['teams'].setdefault(r['team_id'], 'speler')
    return team_lookup, people


def _merge_matches_with_people(matches, people_ctx, include_players=False):
    """Enrich match list with coach/player assignments from the season rosters.

    Returns a flat list of dicts combining match fields with:
        profile_id, person_name, involvement ('coach' | 'speler'),
        person_kind ('coach' | 'player')

    Each match's team is resolved via team_lookup (see _load_people).
    Every coach of the season gets a row for the matches of the teams they coach plus
    'speler' rows for matches of teams where they are on the roster as player.
    With include_players=True, players who are on 2+ team rosters (and no coach) get
    'speler' rows too. Matches whose team cannot be resolved produce no rows.
    """
    team_lookup, people = people_ctx
    matches_by_team = {}
    for m in matches:
        team_id = team_lookup.get((_normalize_ploeg(m['ploeg']), m['reeks']))
        if team_id is not None:
            matches_by_team.setdefault(team_id, []).append(m)

    merged = []
    for pid, person in sorted(people.items(), key=lambda item: (item[1]['name'], item[0])):
        if not person['is_coach'] and not (include_players and len(person['teams']) >= 2):
            continue
        for team_id, involvement in person['teams'].items():
            for m in matches_by_team.get(team_id, []):
                merged.append({
                    **m,
                    'profile_id':  pid,
                    'person_name': person['name'],
                    'involvement': involvement,
                    'person_kind': 'coach' if person['is_coach'] else 'player',
                    '_team_id':    team_id,
                })
    return merged


def _roster_players_by_reeks(db, season_id):
    """Return ({reeks: {profile_id}}, {profile_id: name}) for the season's player rosters."""
    players_by_reeks, names = {}, {}
    for r in db.execute(
        "SELECT ct.federation_reeks, ctp.profile_id, ctp.roles, pp.first_name, pp.last_name "
        "FROM club_team_players ctp "
        "JOIN club_teams ct ON ct.id = ctp.team_id "
        "JOIN player_profiles pp ON pp.id = ctp.profile_id "
        "WHERE ctp.season_id=? AND ctp.profile_id IS NOT NULL AND ct.federation_reeks IS NOT NULL",
        (season_id,)
    ).fetchall():
        roles = r['roles'] or ''
        if roles and 'player' not in roles:
            continue
        players_by_reeks.setdefault(r['federation_reeks'], set()).add(r['profile_id'])
        names[r['profile_id']] = (r['first_name'] + ' ' + r['last_name']).strip()
    return players_by_reeks, names


def _detect_roster_team_overlaps(matches, players_by_reeks, names, only_reeks=None):
    """Find overlapping matches of team pairs that share at least one rostered player.

    Returns a chronologically sorted list of (group, shared_player_names), where group is
    a list of ≥2 time-overlapping (travel included) match dicts from exactly those two teams.
    only_reeks limits the pairs to those involving that reeks (used by what-if evaluation)."""
    result = []
    for reeks_a, reeks_b in combinations(sorted(players_by_reeks), 2):
        if only_reeks is not None and only_reeks not in (reeks_a, reeks_b):
            continue
        shared = players_by_reeks[reeks_a] & players_by_reeks[reeks_b]
        if not shared:
            continue
        pair_matches = [m for m in matches if m.get('reeks') in (reeks_a, reeks_b)]
        shared_names = sorted(names[p] for p in shared)
        result.extend((group, shared_names) for group in _detect_team_overlaps(pair_matches))
    result.sort(key=lambda item: (_parse_datum(item[0][0]['datum']) or datetime.max.date(),
                                  item[0][0].get('aanvangsuur') or '', item[0][0].get('reeks') or ''))
    return result


def _load_schedule_context(db, season_id, season_reeks):
    """Everything detection needs besides the matches themselves, loaded once so the
    schedule can be re-evaluated cheaply for what-if moves."""
    players_by_reeks, names = _roster_players_by_reeks(db, season_id)
    return {
        'estimates': _venue_travel_estimates(db),
        'season_reeks': season_reeks,
        'players_by_reeks': players_by_reeks,
        'names': names,
        'people': _load_people(db, season_id),
    }


def _detect_schedule(matches, schedule_ctx, include_players=False, only_reeks=None):
    """Run all detectors over `matches`; returns raw sporthal groups, roster team
    overlaps, person conflicts and the travel-annotated season matches."""
    sporthal_groups = _detect_sporthal_conflicts(matches)
    season_reeks = schedule_ctx['season_reeks']
    season_matches = [m for m in matches if m.get('reeks') in season_reeks] if season_reeks else list(matches)
    estimates = schedule_ctx['estimates']
    travel_matches = [_with_travel(m, estimates) for m in season_matches]
    roster_overlaps = _detect_roster_team_overlaps(
        travel_matches, schedule_ctx['players_by_reeks'], schedule_ctx['names'], only_reeks)
    merged = _merge_matches_with_people(matches, schedule_ctx['people'], include_players)
    person_conflicts = _detect_person_conflicts([_with_travel(m, estimates) for m in merged])
    return {
        'sporthal_groups': sporthal_groups,
        'roster_overlaps': roster_overlaps,
        'person_conflicts': person_conflicts,
        'travel_matches': travel_matches,
    }


def _detect_person_conflicts(merged_rows):
    """Detect overlapping matches per person across coach and speler rows.

    Returns dict: {person_name: [[group_row, ...], ...]}
    where each inner list is a group of ≥2 time-overlapping matches.
    """
    person_games = {}
    for row in merged_rows:
        if row.get('profile_id'):
            person_games.setdefault(row['profile_id'], []).append(row)

    result = {}
    for pid, games in person_games.items():
        groups = _travel_overlap_groups(games)
        if groups:
            for group in groups:
                for row in group:
                    row.pop('_team_id', None)
            name = games[0].get('person_name') or str(pid)
            result[name] = groups
    return result


# ── Move suggestions (advisory what-if resolver for home matches) ─────────────
# Only matches in the home hall can be proposed for a move; everything is advisory
# (hall use outside Belvoc matches, referees, federation rules and opponent consent are
# unknown to the system).

MOVE_SETTINGS_KEY = "move_suggestions"
MOVE_SETTINGS_DEFAULTS = {
    "earliest": "09:00",
    "latest": "20:30",
    "weekdays": [5, 6],
    "max_days": 14,
    "min_lead_days": 14,
    "latest_date": "",
    "blocked_dates": [],
}
MOVE_STEP_MINUTES = 30
# Slots next to no other home match: the hall is probably used by others in the morning
MOVE_UNPAIRED_EARLIEST = "12:00"
MOVE_MAX_CLEAN_OPTIONS = 8
MOVE_MAX_SIDE_EFFECT_OPTIONS = 3
_ISO_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def _load_move_settings(db):
    settings = {**MOVE_SETTINGS_DEFAULTS}
    row = db.execute("SELECT value FROM app_settings WHERE key=?", (MOVE_SETTINGS_KEY,)).fetchone()
    if row:
        try:
            stored = json.loads(row['value'])
        except (TypeError, ValueError):
            stored = {}
        if isinstance(stored, dict):
            settings.update({k: v for k, v in stored.items() if k in settings})
    return settings


def _parse_move_settings_form(form):
    """Validate the settings form; returns (settings, error_message)."""
    try:
        earliest = datetime.strptime(form.get("earliest", ""), "%H:%M")
        latest = datetime.strptime(form.get("latest", ""), "%H:%M")
    except ValueError:
        return None, "Geef geldige uren op (UU:MM)."
    if earliest >= latest:
        return None, "Het vroegste uur moet voor het laatste uur liggen."
    weekdays = sorted({int(w) for w in form.getlist("weekdays") if w in "0123456" and len(w) == 1})
    numbers = {}
    for field, limit in (("max_days", 60), ("min_lead_days", 365)):
        raw = form.get(field, "").strip()
        if not raw.isascii() or not raw.isdigit() or int(raw) > limit:
            return None, f"Geef een geheel getal tussen 0 en {limit} op."
        numbers[field] = int(raw)
    latest_date = form.get("latest_date", "").strip()
    if latest_date and not (_ISO_DATE_RE.match(latest_date) and _valid_iso_date(latest_date)):
        return None, "Geef een geldige laatste speeldatum op."
    blocked = set()
    for line in form.get("blocked_dates", "").splitlines():
        token = line.strip().split(None, 1)[0] if line.strip() else ""
        if not token:
            continue
        if not (_ISO_DATE_RE.match(token) and _valid_iso_date(token)):
            return None, f"Ongeldige geblokkeerde datum: {token[:20]} (gebruik JJJJ-MM-DD)."
        blocked.add(token)
    if len(blocked) > 500:
        return None, "Te veel geblokkeerde datums."
    return {
        "earliest": earliest.strftime("%H:%M"),
        "latest": latest.strftime("%H:%M"),
        "weekdays": weekdays,
        "max_days": numbers["max_days"],
        "min_lead_days": numbers["min_lead_days"],
        "latest_date": latest_date,
        "blocked_dates": sorted(blocked),
    }, None


def _valid_iso_date(value):
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _kickoff_of(m):
    return datetime.strptime(f"{m['datum']} {m['aanvangsuur']}", "%d/%m/%Y %H:%M")


def _shifted_match(m, kickoff):
    """Copy of match `m` moved to `kickoff`, with the same start/end offsets the
    federation parser applies (promo reeks warm up earlier)."""
    fmt = "%d/%m/%Y %H:%M"
    offset = timedelta(minutes=150 if _PROMO_REEKS_RE.match(m.get('reeks') or '') else 60)
    return {**m,
            'datum': kickoff.strftime("%d/%m/%Y"),
            'aanvangsuur': kickoff.strftime("%H:%M"),
            'start': (kickoff - offset).strftime(fmt),
            'einde': (kickoff + timedelta(hours=2)).strftime(fmt)}


def _candidate_kickoffs(m, settings, today, aligned=None):
    """Same-day time shifts plus other allowed days (weekday, notice period, blocked
    dates and last playing date respected), in MOVE_STEP_MINUTES steps. `aligned` maps a
    date to extra kickoff minutes (e.g. kickoffs of other home matches) that are tried
    even when they fall off the step grid."""
    original = _kickoff_of(m)
    earliest = datetime.strptime(settings['earliest'], "%H:%M")
    latest = datetime.strptime(settings['latest'], "%H:%M")
    first_minute = earliest.hour * 60 + earliest.minute
    last_minute = latest.hour * 60 + latest.minute
    grid = set(range(first_minute, last_minute + 1, MOVE_STEP_MINUTES))
    blocked = set(settings['blocked_dates'])
    latest_date = settings['latest_date']
    for day_offset in range(-settings['max_days'], settings['max_days'] + 1):
        day = original.date() + timedelta(days=day_offset)
        if day_offset != 0:
            if (day < today + timedelta(days=settings['min_lead_days'])
                    or day.weekday() not in settings['weekdays']
                    or day.isoformat() in blocked
                    or (latest_date and day.isoformat() > latest_date)):
                continue
        extra = {mn for mn in (aligned or {}).get(day, ()) if first_minute <= mn <= last_minute}
        for minute in sorted(grid | extra):
            kickoff = datetime(day.year, day.month, day.day, minute // 60, minute % 60)
            if kickoff != original:
                yield kickoff


def _conflicts_from_detected(detected):
    conflicts = [_sporthal_conflict(g) for g in detected['sporthal_groups']]
    conflicts += [_team_overlap_conflict(g, {}, shared) for g, shared in detected['roster_overlaps']]
    conflicts += [_person_conflict(name, g)
                  for name, groups in detected['person_conflicts'].items() for g in groups]
    return conflicts


def _conflict_refs(conflict):
    return {_match_ref(x) for x in conflict['matches']}


def _evaluate_window(matches, schedule_ctx, dates, moved_ref, only_reeks, include_players=False):
    """Detect conflicts among the matches on `dates`; returns [(conflict, involves_moved)]."""
    subset = [dict(m) for m in matches if m.get('datum') in dates]
    detected = _detect_schedule(subset, schedule_ctx, include_players, only_reeks)
    return [(c, moved_ref in _conflict_refs(c)) for c in _conflicts_from_detected(detected)]


_SEVERITY_RANK = {'warning': 1, 'conflict': 2}
_MOVE_STATUS_RANK = {'fixed': 0, 'downgraded': 1, 'partial': 2}


def _target_status(target, evaluated):
    """'fixed' when no overlap of the target conflict remains, 'downgraded' when a hall
    conflict becomes a mere warning, 'partial' when it remains only among other matches,
    'unchanged' when the moved match is still involved."""
    target_refs = _conflict_refs(target)
    if target['type'] == 'sporthal':
        remaining = [(c, moved) for c, moved in evaluated if c['key'] == target['key']]
        if not remaining:
            return 'fixed'
        c, moved = remaining[0]
        if _SEVERITY_RANK[c['severity']] < _SEVERITY_RANK[target['severity']]:
            return 'downgraded'
        return 'unchanged' if moved else 'partial'
    same_person = target['key'].split('|')[:2] if target['type'] != 'teamoverlap' else None
    remaining = [moved for c, moved in evaluated
                 if c['type'] == target['type']
                 and (same_person is None or c['key'].split('|')[:2] == same_person)
                 and len(_conflict_refs(c) & target_refs) >= 2]
    if not remaining:
        return 'fixed'
    return 'unchanged' if any(remaining) else 'partial'


def _move_message(m, new_match):
    label = " ".join(part for part in (m.get('nr'), f"({m['reeks']})" if m.get('reeks') else '') if part)
    return (
        "Beste,\n\n"
        f"Wij vragen u vriendelijk om de wedstrijd {label} "
        f"{m.get('thuisploeg') or ''} - {m.get('bezoekersploeg') or ''}, voorzien op "
        f"{weekday_nl_filter(m['datum'])} {m['datum']} om {m['aanvangsuur']}, te verplaatsen naar "
        f"{weekday_nl_filter(new_match['datum'])} {new_match['datum']} om {new_match['aanvangsuur']} "
        f"in {m.get('sporthal') or BELVOC_SPORTHAL}.\n\n"
        "Laat ons weten of dit voor u past. Bij akkoord dienen wij de verplaatsing nog formeel aan te vragen "
        "bij de federatie.\n\nMet sportieve groeten,\nVC Belvoc Belsele"
    )


_BLOCK_FMT = "%d/%m/%Y %H:%M"


def _hall_matches_by_day(matches, exclude=None):
    """Matches in the home hall grouped per date as sorted (block_start, block_end, match)."""
    by_day = {}
    for x in matches:
        if x is exclude or x.get('sporthal') != BELVOC_SPORTHAL:
            continue
        try:
            start = datetime.strptime(x['start'], _BLOCK_FMT)
            end = datetime.strptime(x['einde'], _BLOCK_FMT)
        except (KeyError, TypeError, ValueError):
            continue
        by_day.setdefault(start.date(), []).append((start, end, x))
    for entries in by_day.values():
        entries.sort(key=lambda e: (e[0], e[2].get('reeks') or '', e[2].get('bezoekersploeg') or ''))
    return by_day


def _timeline_match(m, highlight=False, ghost=False, reference=False):
    """Match fields the conflict timeline (static/js/conflict-timeline.js) needs.
    `reference` rows (e.g. an away match) are drawn but not counted as hall occupancy."""
    return {
        'datum': m.get('datum'), 'aanvangsuur': m.get('aanvangsuur'),
        'start': m.get('start'), 'einde': m.get('einde'), 'reeks': m.get('reeks'),
        'ploeg': m.get('ploeg') or m.get('thuisploeg'),
        'thuisploeg': m.get('thuisploeg'), 'bezoekersploeg': m.get('bezoekersploeg'),
        'travel_minutes': m.get('travel_minutes') or 0, 'travel_status': m.get('travel_status'),
        'highlight': highlight, 'ghost': ghost, 'reference': reference,
    }


def _weekend_schedules(future, conflict):
    """Home-hall programme (Saturday + Sunday, or just the day for a weekday match) for
    every weekend that holds a home-hall match of `conflict`; conflict matches are flagged."""
    in_conflict = {(_match_ref(m), m.get('datum'), m.get('aanvangsuur')) for m in conflict['matches']}
    by_day = _hall_matches_by_day(future)
    weekends = {}
    for m in conflict['matches']:
        day = _parse_datum(m.get('datum'))
        if day is None or m.get('sporthal') != BELVOC_SPORTHAL:
            continue
        weekday = day.weekday()
        days = (day - timedelta(days=weekday - 5), day - timedelta(days=weekday - 6)) if weekday >= 5 else (day,)
        weekends[days] = None
    schedules = []
    for days in sorted(weekends):
        schedules.append({
            'label': f"{days[0]:%d/%m/%Y} – {days[-1]:%d/%m/%Y}" if len(days) > 1 else f"{days[0]:%d/%m/%Y}",
            'days': [{
                'datum': d.strftime("%d/%m/%Y"),
                'matches': [_timeline_match(x, (_match_ref(x), x.get('datum'), x.get('aanvangsuur')) in in_conflict)
                            for _, _, x in by_day.get(d, [])],
            } for d in days],
        })
    return schedules


def _move_suggestions(future, schedule_ctx, conflict, settings, today):
    """For every match of `conflict` return move options (home matches) or an advisory
    note (other matches). Options are verified by re-running the detectors on the
    affected days with the match moved. Options whose block overlaps another home-hall
    match are 'paired' (the second court is assumed free while a Belvoc match is played);
    options in an otherwise unused hall slot are returned separately as 'other' because
    other users of the hall are unknown."""
    results = []
    include_players = conflict['type'] == 'player_persons'
    for m in conflict['matches']:
        info = {'match': m, 'movable': False, 'clean': [], 'other': [], 'with_side_effects': [], 'evaluated': 0}
        results.append(info)
        if _with_travel(m, schedule_ctx['estimates'])['travel_status'] != 'home':
            continue
        info['movable'] = True
        ref = _match_ref(m)
        original = next((x for x in future if _match_ref(x) == ref
                         and x.get('datum') == m.get('datum') and x.get('aanvangsuur') == m.get('aanvangsuur')), None)
        if original is None:
            continue
        original_day = _parse_datum(m['datum'])
        original_kickoff = _kickoff_of(original)
        in_hall = original.get('sporthal') == BELVOC_SPORTHAL
        hall_by_day = _hall_matches_by_day(future, exclude=original) if in_hall else {}
        aligned = {day: {_kickoff_of(x).hour * 60 + _kickoff_of(x).minute for _, _, x in entries}
                   for day, entries in hall_by_day.items()}
        base_cache = {}
        options = []
        for kickoff in _candidate_kickoffs(original, settings, today, aligned):
            moved = _shifted_match(original, kickoff)
            moved_start = datetime.strptime(moved['start'], _BLOCK_FMT)
            moved_end = datetime.strptime(moved['einde'], _BLOCK_FMT)
            paired_with = [x for start, end, x in hall_by_day.get(kickoff.date(), [])
                           if start < moved_end and end > moved_start]
            dates = set()
            for day in (original_day, kickoff.date()):
                dates.update((day + timedelta(days=d)).strftime("%d/%m/%Y") for d in (-1, 0, 1))
            dates_key = frozenset(dates)
            if dates_key not in base_cache:
                base_cache[dates_key] = _evaluate_window(future, schedule_ctx, dates, ref, m.get('reeks'),
                                                         include_players)
            base = base_cache[dates_key]
            rest = [x for x in future if x is not original]
            evaluated = _evaluate_window(rest + [moved], schedule_ctx, dates, ref, m.get('reeks'),
                                         include_players)
            info['evaluated'] += 1
            status = _target_status(conflict, evaluated)
            if status == 'unchanged':
                continue
            base_idents = {(c['key'], involved) for c, involved in base}
            cand_idents = {(c['key'], involved) for c, involved in evaluated}
            new_conflicts = [c for c, involved in evaluated
                             if involved and (c['key'], True) not in base_idents]
            introduced = [c['title'] for c in new_conflicts]
            also_fixed = [c['title'] for c, involved in base
                          if involved and c['key'] != conflict['key'] and (c['key'], True) not in cand_idents]
            options.append({
                'status': status,
                'datum': moved['datum'],
                'aanvangsuur': moved['aanvangsuur'],
                'shift_days': (kickoff.date() - original_day).days,
                'shift_minutes': (kickoff.hour * 60 + kickoff.minute) - (original_kickoff.hour * 60 + original_kickoff.minute),
                'introduced': introduced,
                'also_fixed': also_fixed,
                'paired_with': [{k: x.get(k) or '' for k in ('reeks', 'thuisploeg', 'bezoekersploeg', 'aanvangsuur')}
                                for x in paired_with],
                'message': _move_message(m, moved),
                '_moved': moved,
                '_new': new_conflicts,
                '_day': kickoff.date(),
            })
        options.sort(key=lambda o: (_MOVE_STATUS_RANK[o['status']], len(o['introduced']),
                                    abs(o['shift_days']), abs(o['shift_minutes'])))
        options = [o for o in options if o['paired_with'] or o['aanvangsuur'] >= MOVE_UNPAIRED_EARLIEST]
        clean = [o for o in options if not o['introduced']]
        info['clean'] = [o for o in clean if o['paired_with']][:MOVE_MAX_CLEAN_OPTIONS]
        info['other'] = [o for o in clean if not o['paired_with']][:MOVE_MAX_CLEAN_OPTIONS]
        info['with_side_effects'] = [o for o in options if o['introduced']][:MOVE_MAX_SIDE_EFFECT_OPTIONS]
        # The day overview draws the hall programme plus every match of the original conflict
        # that stays put and of any newly introduced conflict (away matches with their travel),
        # so the absence or presence of overlap is visible in one view.
        for o in info['clean'] + info['other'] + info['with_side_effects']:
            if in_hall:
                moved_key = (ref, o['datum'], o['aanvangsuur'])
                related = {(_match_ref(x), x.get('datum'), x.get('aanvangsuur')) for x in conflict['matches'] if x is not m}
                related.update((_match_ref(x), x.get('datum'), x.get('aanvangsuur'))
                               for c in o['_new'] for x in c['matches'])
                related.discard(moved_key)
                day_matches, shown = [], set()
                for _, _, x in hall_by_day.get(o['_day'], []):
                    key = (_match_ref(x), x.get('datum'), x.get('aanvangsuur'))
                    shown.add(key)
                    day_matches.append(_timeline_match(x, highlight=key in related))
                extra = [x for x in conflict['matches'] if x is not m] + [x for c in o['_new'] for x in c['matches']]
                for x in extra:
                    key = (_match_ref(x), x.get('datum'), x.get('aanvangsuur'))
                    if key in shown or key == moved_key or _parse_datum(x.get('datum')) != o['_day']:
                        continue
                    shown.add(key)
                    day_matches.append(_timeline_match(_with_travel(x, schedule_ctx['estimates']),
                                                       highlight=True, reference=True))
                day_matches.append(_timeline_match(o['_moved'], ghost=True))
                o['preview'] = sorted(day_matches, key=lambda x: datetime.strptime(x['start'], _BLOCK_FMT))
            else:
                o['preview'] = []
        for o in options:
            o.pop('_moved')
            o.pop('_new')
            o.pop('_day')
    return results


@app.route("/settings/move-suggestions", methods=["GET", "POST"])
@login_required
def move_suggestions_settings():
    if not can_view_all():
        return "Forbidden", 403
    db = get_db()
    if request.method == "POST":
        settings, error = _parse_move_settings_form(request.form)
        if error:
            flash(error, "error")
            return redirect(url_for("move_suggestions_settings"))
        db.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (MOVE_SETTINGS_KEY, json.dumps(settings))
        )
        db.commit()
        flash("Instellingen opgeslagen.", "success")
        return redirect(url_for("move_suggestions_settings"))
    settings = _load_move_settings(db)
    return render_template("move_suggestions_settings.html", settings=settings,
                           weekday_names=["Maandag", "Dinsdag", "Woensdag", "Donderdag",
                                          "Vrijdag", "Zaterdag", "Zondag"],
                           step=MOVE_STEP_MINUTES)


@app.route("/conflicts/suggestions")
@login_required
def conflicts_suggestions():
    if not can_view_all():
        return "Forbidden", 403
    key = request.args.get("key", "").strip()
    if len(key) > 500 or not _CONFLICT_KEY_RE.match(key):
        abort(400)
    db = get_db()
    ctx = _compute_conflicts(db, request.args.get("season_id", type=int),
                             request.args.getlist("compare_teams"),
                             request.args.get("include_players") == "1")
    conflict = next((c for c in _all_conflicts(ctx) if c["key"] == key), None)
    if conflict is None or ctx["schedule"] is None:
        abort(404)
    settings = _load_move_settings(db)
    suggestions = _move_suggestions(ctx["schedule"]["future"], ctx["schedule"]["ctx"], conflict,
                                    settings, datetime.now().date())
    view = request.args.get("view", "sporthal")
    if view not in _CONFLICT_VIEWS:
        view = "sporthal"
    back_args = {"season_id": ctx["selected_season_id"], "_anchor": conflict["anchor"]}
    for flag in ("show_resolved", "include_players"):
        if request.args.get(flag) == "1":
            back_args[flag] = "1"
    if ctx["compare_teams"]:
        back_args["compare_teams"] = ctx["compare_teams"]
    teams = [t for t in dict.fromkeys(request.args.getlist("team")) if t and len(t) <= 100][:50]
    if teams:
        back_args["team"] = teams
    return render_template("conflict_suggestions.html", conflict=conflict, suggestions=suggestions,
                           weekends=_weekend_schedules(ctx["schedule"]["future"], conflict),
                           settings=settings, step=MOVE_STEP_MINUTES, unpaired_earliest=MOVE_UNPAIRED_EARLIEST,
                           back_url=url_for("conflicts_" + view, **back_args))


# ── initialise db on startup (runs under both `python app.py` and WSGI) ───────
init_db()
migrate_db()

# ── run ───────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app.run(debug=True, port=5000)
