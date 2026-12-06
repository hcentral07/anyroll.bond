"""
Hade / Anyroll — TMDB frontend with multi-source iframe playback + full auth & owner admin.

Features:
  - TMDB metadata, provider embeds, fallback MP4
  - Signup / Login / Logout (session, PBKDF2 hashed passwords)
  - User profiles
  - People (cast & crew) via TMDB
  - Owner console at /adminpanel (owners only — everyone else gets a 404)
      * Users: list / search / create / block / unblock / promote / demote /
               reset password / delete
      * Providers: add / toggle live / delete
      * Fallbacks: add / delete
      * Site stats

Owners are seeded on startup (idempotent):
    hade13 / hade13
    hade67 / hade67
"""

import os
import re
import sqlite3
import secrets
import string
from functools import wraps
from datetime import datetime, timezone


import requests
from flask import (
    Flask, render_template, jsonify, request, session,
    redirect, url_for, flash, g, abort,
)
from werkzeug.security import generate_password_hash, check_password_hash

# ------------------------------------------------------------------ config
TMDB_API_KEY = os.environ.get(
    "TMDB_API_KEY", "eb5df315f679e79c45f7c4394fafb562"
)
TMDB_BASE_URL = "https://api.themoviedb.org/3"
TMDB_IMG_BASE = "https://image.tmdb.org/t/p/w500"
TMDB_BACKDROP_BASE = "https://image.tmdb.org/t/p/w1280"
TMDB_PROFILE_BASE = "https://image.tmdb.org/t/p/w185"

DB_PATH = os.environ.get("HADE_DB", "hade.db")
SECRET_KEY = os.environ.get("HADE_SECRET_KEY", secrets.token_hex(32))

from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__)
app.secret_key = SECRET_KEY

# Tell Flask to trust the headers Cloudflare sends
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

HTTP = requests.Session()
HTTP.headers.update({"Accept": "application/json"})

# Owners that always exist (idempotent — created on first run,
# enforced to stay owner/admin/unblocked on every run).
# Format: (username, password, email)
OWNER_ACCOUNTS = [
    ("hade13", "hade13", "hade13@hade.local"),
    ("hade67", "hade67", "hade67@hade.local"),
]

DEFAULT_PROVIDERS = [
    ("2embed", "2Embed", True,
     "https://www.2embed.cc/embed/{id}",
     "https://www.2embed.cc/embedtv/{id}&s={s}&e={e}"),
    ("vidlink", "VidLink", True,
     "https://vidlink.pro/movie/{id}",
     "https://vidlink.pro/tv/{id}/{s}/{e}"),
]

DEFAULT_FALLBACKS = [
    "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/BigBuckBunny.mp4",
    "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/ElephantsDream.mp4",
    "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/ForBiggerBlazes.mp4",
]


# ------------------------------------------------------------------ database
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH, timeout=10)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ensure_column(cur, table, column, ddl):
    """Add a column if it doesn't exist (simple migration)."""
    cur.execute(f"PRAGMA table_info({table})")
    names = [row[1] for row in cur.fetchall()]
    if column not in names:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")

def init_db():
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    cur = db.cursor()
    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            username      TEXT    UNIQUE NOT NULL,
            email         TEXT    UNIQUE NOT NULL,
            password_hash TEXT    NOT NULL,
            is_owner      INTEGER NOT NULL DEFAULT 0,
            is_admin      INTEGER NOT NULL DEFAULT 0,
            is_blocked    INTEGER NOT NULL DEFAULT 0,
            created_at    TEXT    NOT NULL
        );

        CREATE TABLE IF NOT EXISTS providers (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            slug        TEXT    UNIQUE NOT NULL,
            name        TEXT    NOT NULL,
            live        INTEGER NOT NULL DEFAULT 1,
            movie_url   TEXT    NOT NULL,
            tv_url      TEXT    NOT NULL,
            created_at  TEXT    NOT NULL
        );

        CREATE TABLE IF NOT EXISTS fallbacks (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            url        TEXT    UNIQUE NOT NULL,
            created_at TEXT    NOT NULL
        );
        """
    )

    # Migration: older DBs won't have is_owner
    _ensure_column(cur, "users", "is_owner",
                   "is_owner INTEGER NOT NULL DEFAULT 0")

    # Seed providers
    for slug, name, live, movie, tv in DEFAULT_PROVIDERS:
        cur.execute(
            "INSERT OR IGNORE INTO providers "
            "(slug,name,live,movie_url,tv_url,created_at) VALUES (?,?,?,?,?,?)",
            (slug, name, int(live), movie, tv, _now()),
        )

    # Seed fallbacks
    for url in DEFAULT_FALLBACKS:
        cur.execute(
            "INSERT OR IGNORE INTO fallbacks (url, created_at) VALUES (?,?)",
            (url, _now()),
        )

    # Seed owners (idempotent, always enforced)
    for username, password, email in OWNER_ACCOUNTS:
        row = cur.execute(
            "SELECT id FROM users WHERE username=?", (username,)
        ).fetchone()
        if not row:
            cur.execute(
                "INSERT INTO users "
                "(username,email,password_hash,is_owner,is_admin,created_at) "
                "VALUES (?,?,?,1,1,?)",
                (username, email, generate_password_hash(password), _now()),
            )
            print(f">> Seeded owner: {username}")
        else:
            # Always ensure owners stay owners/admins/unblocked
            cur.execute(
                "UPDATE users SET is_owner=1, is_admin=1, is_blocked=0 "
                "WHERE id=?",
                (row["id"],),
            )

    db.commit()
    db.close()


# ------------------------------------------------------------------ helpers
def tmdb_get(path, **params):
    if not TMDB_API_KEY:
        raise RuntimeError("TMDB_API_KEY is not set.")
    params["api_key"] = TMDB_API_KEY
    params.setdefault("language", "en-US")
    r = HTTP.get(f"{TMDB_BASE_URL}{path}", params=params, timeout=10)
    r.raise_for_status()
    return r.json()


def normalize(item, media_type):
    if not item.get("id") or not item.get("poster_path"):
        return None
    title = item.get("title") or item.get("name") or "Untitled"
    date = item.get("release_date") or item.get("first_air_date") or ""
    return {
        "id": item["id"],
        "title": title,
        "year": date[:4] if date else "—",
        "score": round(item.get("vote_average") or 0, 1),
        "poster": f"{TMDB_IMG_BASE}{item['poster_path']}",
        "backdrop": (f"{TMDB_BACKDROP_BASE}{item['backdrop_path']}"
                     if item.get("backdrop_path") else None),
        "overview": item.get("overview") or "No description available yet.",
        "type": "Series" if media_type == "tv" else "Movie",
        "media_type": media_type,
    }


def collect(items, default_type=None):
    out, seen = [], set()
    for raw in items:
        mt = raw.get("media_type") or default_type
        if mt not in ("movie", "tv"):
            continue
        rec = normalize(raw, mt)
        if rec is None or rec["id"] in seen:
            continue
        seen.add(rec["id"])
        out.append(rec)
    return out


def list_providers():
    rows = get_db().execute("SELECT * FROM providers ORDER BY id").fetchall()
    return [
        {"id": r["slug"], "name": r["name"], "live": bool(r["live"]),
         "movie": r["movie_url"], "tv": r["tv_url"]}
        for r in rows
    ]


def list_fallbacks():
    rows = get_db().execute("SELECT url FROM fallbacks ORDER BY id").fetchall()
    return [r["url"] for r in rows] or DEFAULT_FALLBACKS


def build_embed(provider, tmdb_id, media_type, season=None, episode=None):
    if media_type == "tv":
        if season is None or episode is None:
            return provider["movie"].format(id=tmdb_id)
        return provider["tv"].format(id=tmdb_id, s=season, e=episode)
    return provider["movie"].format(id=tmdb_id)


def current_user():
    if "uid" not in session:
        return None
    return get_db().execute(
        "SELECT * FROM users WHERE id=?", (session["uid"],)
    ).fetchone()


def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not current_user():
            flash("Please log in first.", "warning")
            return redirect(url_for("login", next=request.path))
        return f(*args, **kwargs)
    return wrapper


def owner_required(f):
    """Only owners reach this. Anyone else gets a 404 (as requested)."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        u = current_user()
        if not u or not (u["is_owner"] or u["is_admin"]):
            return render_template("404.html"), 404
        return f(*args, **kwargs)
    return wrapper


def is_valid_email(s):
    return bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", s))


def user_public(u):
    return {
        "id": u["id"],
        "username": u["username"],
        "email": u["email"],
        "is_owner": bool(u["is_owner"]),
        "is_admin": bool(u["is_admin"]),
        "is_blocked": bool(u["is_blocked"]),
    }


# ------------------------------------------------------------------ auth
@app.route("/signup", methods=["GET", "POST"])
def signup():
    if current_user():
        return redirect(url_for("index"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if not (3 <= len(username) <= 24) or not re.match(r"^\w+$", username):
            flash("Username must be 3–24 chars (letters/numbers/_).", "error")
        elif not is_valid_email(email):
            flash("Invalid email address.", "error")
        elif len(password) < 6:
            flash("Password must be at least 6 characters.", "error")
        else:
            db = get_db()
            try:
                db.execute(
                    "INSERT INTO users (username,email,password_hash,created_at) "
                    "VALUES (?,?,?,?)",
                    (username, email, generate_password_hash(password), _now()),
                )
                db.commit()
                flash("Account created — please log in.", "success")
                return redirect(url_for("login"))
            except sqlite3.IntegrityError:
                flash("Username or email already taken.", "error")
    return render_template("signup.html", user=current_user())


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user():
        return redirect(url_for("index"))
    if request.method == "POST":
        ident = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        row = get_db().execute(
            "SELECT * FROM users WHERE username=? OR email=?",
            (ident, ident.lower()),
        ).fetchone()
        if not row:
            flash("Invalid credentials.", "error")
        elif row["is_blocked"]:
            flash("This account has been blocked.", "error")
        elif not check_password_hash(row["password_hash"], password):
            flash("Invalid credentials.", "error")
        else:
            session.clear()
            session["uid"] = row["id"]
            flash(f"Welcome back, {row['username']}!", "success")
            nxt = request.args.get("next") or url_for("index")
            return redirect(nxt)
    return render_template("login.html", user=current_user())


@app.route("/logout")
def logout():
    session.clear()
    flash("Logged out.", "success")
    return redirect(url_for("index"))


@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    u = current_user()
    if request.method == "POST":
        action = request.form.get("action")
        db = get_db()
        if action == "change_password":
            old = request.form.get("old_password", "")
            new = request.form.get("new_password", "")
            if not check_password_hash(u["password_hash"], old):
                flash("Current password incorrect.", "error")
            elif len(new) < 6:
                flash("New password must be at least 6 characters.", "error")
            else:
                db.execute(
                    "UPDATE users SET password_hash=? WHERE id=?",
                    (generate_password_hash(new), u["id"]),
                )
                db.commit()
                flash("Password updated.", "success")
        return redirect(url_for("profile"))
    return render_template("profile.html", user=u)


@app.route("/api/me")
def api_me():
    u = current_user()
    return jsonify(user_public(u) if u else None)


# ------------------------------------------------------------------ pages
@app.route("/")
def index():
    return render_template("index.html", user=current_user())


@app.route("/people")
def people():
    return render_template("people.html", user=current_user())


# ------------------------------------------------------------------ tmdb api
@app.route("/api/trending")
def api_trending():
    try:
        movies = tmdb_get("/trending/movie/week")["results"]
        tv = tmdb_get("/trending/tv/week")["results"]
        merged = collect(movies, "movie") + collect(tv, "tv")
        merged.sort(key=lambda x: x["score"], reverse=True)
        return jsonify(merged[:60])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/movies")
def api_movies():
    try:
        page = max(1, request.args.get("page", 1, type=int))
        out = []
        for path in ("/movie/popular", "/movie/top_rated", "/movie/now_playing"):
            out += tmdb_get(path, page=page).get("results", [])
        merged = collect(out, "movie")
        merged.sort(key=lambda x: x["score"], reverse=True)
        return jsonify(merged[:120])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/series")
def api_series():
    try:
        page = max(1, request.args.get("page", 1, type=int))
        out = []
        for path in ("/tv/popular", "/tv/top_rated", "/tv/on_the_air"):
            out += tmdb_get(path, page=page).get("results", [])
        merged = collect(out, "tv")
        merged.sort(key=lambda x: x["score"], reverse=True)
        return jsonify(merged[:120])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/search")
def api_search():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify([])
    try:
        data = tmdb_get("/search/multi", query=q, include_adult="false")["results"]
        return jsonify(collect(data)[:40])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/people")
def api_people():
    q = request.args.get("q", "").strip()
    try:
        if q:
            data = tmdb_get("/search/person", query=q,
                            include_adult="false")["results"]
        else:
            data = tmdb_get("/person/popular").get("results", [])
        out = []
        for p in data:
            if not p.get("id"):
                continue
            out.append({
                "id": p["id"],
                "name": p.get("name") or "Unknown",
                "profile": (f"{TMDB_PROFILE_BASE}{p['profile_path']}"
                            if p.get("profile_path") else None),
                "known_for": [k.get("title") or k.get("name")
                              for k in (p.get("known_for") or [])][:3],
                "popularity": round(p.get("popularity") or 0, 1),
            })
        return jsonify(out[:40])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/person/<int:person_id>")
def api_person(person_id):
    try:
        person = tmdb_get(f"/person/{person_id}")
        credits = tmdb_get(f"/person/{person_id}/combined_credits")
        cast = sorted(credits.get("cast", []),
                      key=lambda x: (x.get("popularity") or 0), reverse=True)[:24]
        filmography = []
        for c in cast:
            mt = c.get("media_type")
            if mt not in ("movie", "tv"):
                continue
            filmography.append({
                "id": c["id"],
                "title": c.get("title") or c.get("name") or "Untitled",
                "media_type": mt,
                "character": c.get("character") or "",
                "poster": (f"{TMDB_IMG_BASE}{c['poster_path']}"
                           if c.get("poster_path") else None),
                "year": ((c.get("release_date") or c.get("first_air_date") or "")[:4]
                         or "—"),
            })
        return jsonify({
            "id": person["id"],
            "name": person.get("name") or "Unknown",
            "biography": person.get("biography") or "No biography available.",
            "birthday": person.get("birthday"),
            "place_of_birth": person.get("place_of_birth"),
            "profile": (f"{TMDB_BACKDROP_BASE}{person['profile_path']}"
                        if person.get("profile_path") else None),
            "filmography": filmography,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/providers")
def api_providers():
    return jsonify([{"id": p["id"], "name": p["name"], "live": p["live"]}
                    for p in list_providers()])


@app.route("/api/resolve")
def api_resolve():
    raw_id = request.args.get("id", "").strip()
    if not raw_id.isdigit():
        return jsonify({"error": "id must be a numeric TMDB id"}), 400
    tmdb_id = int(raw_id)

    media_type = request.args.get("type", "movie")
    if media_type not in ("movie", "tv"):
        return jsonify({"error": "type must be movie or tv"}), 400

    season = request.args.get("season", type=int)
    episode = request.args.get("episode", type=int)

    providers = list_providers()
    pid = request.args.get("provider", "").strip()
    if pid:
        provider = next((p for p in providers if p["id"] == pid), None)
    else:
        provider = next((p for p in providers if p["live"]), None)
    if provider is None:
        return jsonify({"error": f"unknown provider: {pid}"}), 404

    fallbacks = list_fallbacks()
    return jsonify({
        "provider": provider["id"],
        "url": build_embed(provider, tmdb_id, media_type, season, episode),
        "fallback": fallbacks[tmdb_id % len(fallbacks)],
    })


@app.route("/api/episodes")
def api_episodes():
    raw_id = request.args.get("id", "").strip()
    if not raw_id.isdigit():
        return jsonify({"error": "id must be a numeric TMDB id"}), 400
    try:
        show = tmdb_get(f"/tv/{raw_id}")
        seasons = [
            {
                "season": s["season_number"],
                "season_number": s["season_number"],
                "name": s.get("name") or f"Season {s['season_number']}",
                "episodes": s.get("episode_count", 0),
                "episode_count": s.get("episode_count", 0),
            }
            for s in show.get("seasons", []) if s.get("season_number", 0) > 0
        ]
        season = request.args.get("season", type=int)
        if season is None and seasons:
            season = seasons[0]["season"]
        episodes = []
        if season is not None:
            data = tmdb_get(f"/tv/{raw_id}/season/{season}")
            episodes = [
                {
                    "episode": e["episode_number"],
                    "episode_number": e["episode_number"],
                    "name": e.get("name") or f"Episode {e['episode_number']}",
                    "overview": e.get("overview") or "",
                }
                for e in data.get("episodes", [])
            ]
        return jsonify({"seasons": seasons, "season": season, "episodes": episodes})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/video-url")
def api_video_url():
    try:
        tid = int(request.args.get("id", ""))
    except ValueError:
        tid = 0
    if tid <= 0:
        return jsonify({"error": "id must be a positive integer"}), 400
    fallbacks = list_fallbacks()
    return jsonify({"url": fallbacks[tid % len(fallbacks)], "type": "video/mp4"})


# ------------------------------------------------------------------ admin panel
# NOTE: primary route is /adminpanel. Old /admin* paths redirect for convenience.
@app.route("/adminpanel")
@owner_required
def adminpanel():
    db = get_db()
    stats = {
        "users": db.execute("SELECT COUNT(*) n FROM users").fetchone()["n"],
        "owners": db.execute("SELECT COUNT(*) n FROM users WHERE is_owner=1").fetchone()["n"],
        "admins": db.execute("SELECT COUNT(*) n FROM users WHERE is_admin=1").fetchone()["n"],
        "blocked": db.execute("SELECT COUNT(*) n FROM users WHERE is_blocked=1").fetchone()["n"],
        "providers": db.execute("SELECT COUNT(*) n FROM providers").fetchone()["n"],
        "fallbacks": db.execute("SELECT COUNT(*) n FROM fallbacks").fetchone()["n"],
    }
    users = db.execute("SELECT * FROM users ORDER BY id").fetchall()
    providers = db.execute("SELECT * FROM providers ORDER BY id").fetchall()
    fallbacks = db.execute("SELECT * FROM fallbacks ORDER BY id").fetchall()
    return render_template(
        "adminpanel.html",
        stats=stats, users=users, providers=providers, fallbacks=fallbacks,
        user=current_user(),
    )


# ----- backward-compat redirects -----
@app.route("/admin")
@owner_required
def admin_dashboard():
    return redirect(url_for("adminpanel"))


@app.route("/admin/users")
@owner_required
def admin_users():
    return redirect(url_for("adminpanel") + "#users")


@app.route("/admin/providers")
@owner_required
def admin_providers_view():
    return redirect(url_for("adminpanel") + "#providers")


@app.route("/admin/fallbacks")
@owner_required
def admin_fallbacks_view():
    return redirect(url_for("adminpanel") + "#fallbacks")


# ----- user actions -----
@app.route("/adminpanel/users/<int:uid>/block", methods=["POST"])
@owner_required
def admin_block_user(uid):
    db = get_db()
    row = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not row:
        abort(404)
    if row["is_owner"]:
        flash("Owners can't be blocked.", "error")
    else:
        new_state = 0 if row["is_blocked"] else 1
        db.execute("UPDATE users SET is_blocked=? WHERE id=?", (new_state, uid))
        db.commit()
        flash(
            f"User {row['username']} "
            f"{'blocked' if new_state else 'unblocked'}.",
            "success",
        )
    return redirect(url_for("adminpanel") + "#users")


@app.route("/adminpanel/users/<int:uid>/promote", methods=["POST"])
@owner_required
def admin_promote_user(uid):
    db = get_db()
    row = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not row:
        abort(404)
    if row["is_owner"]:
        flash("Owners are always admins.", "error")
    else:
        new_state = 0 if row["is_admin"] else 1
        db.execute("UPDATE users SET is_admin=? WHERE id=?", (new_state, uid))
        db.commit()
        flash(
            f"{row['username']} "
            f"{'promoted to admin' if new_state else 'demoted to user'}.",
            "success",
        )
    return redirect(url_for("adminpanel") + "#users")


@app.route("/adminpanel/users/<int:uid>/reset", methods=["POST"])
@owner_required
def admin_reset_password(uid):
    db = get_db()
    row = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not row:
        abort(404)
    alphabet = string.ascii_letters + string.digits
    temp = "".join(secrets.choice(alphabet) for _ in range(12))
    db.execute("UPDATE users SET password_hash=? WHERE id=?",
               (generate_password_hash(temp), uid))
    db.commit()
    flash(f"Password for {row['username']} reset. Temp password: {temp}",
          "success")
    return redirect(url_for("adminpanel") + "#users")


@app.route("/adminpanel/users/<int:uid>/delete", methods=["POST"])
@owner_required
def admin_delete_user(uid):
    db = get_db()
    row = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not row:
        abort(404)
    if row["is_owner"]:
        flash("Owners can't be deleted.", "error")
    else:
        db.execute("DELETE FROM users WHERE id=?", (uid,))
        db.commit()
        flash(f"User {row['username']} deleted.", "success")
    return redirect(url_for("adminpanel") + "#users")


@app.route("/adminpanel/users/create", methods=["POST"])
@owner_required
def admin_create_user():
    username = request.form.get("username", "").strip()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    is_admin = 1 if request.form.get("is_admin") else 0
    if not (3 <= len(username) <= 24) or not re.match(r"^\w+$", username):
        flash("Invalid username.", "error")
    elif not is_valid_email(email):
        flash("Invalid email.", "error")
    elif len(password) < 6:
        flash("Password too short.", "error")
    else:
        try:
            db = get_db()
            db.execute(
                "INSERT INTO users (username,email,password_hash,is_admin,created_at) "
                "VALUES (?,?,?,?,?)",
                (username, email, generate_password_hash(password), is_admin, _now()),
            )
            db.commit()
            flash(f"User {username} created.", "success")
        except sqlite3.IntegrityError:
            flash("Username or email already taken.", "error")
    return redirect(url_for("adminpanel") + "#users")


# ----- provider actions -----
@app.route("/adminpanel/providers", methods=["POST"])
@owner_required
def admin_providers_action():
    db = get_db()
    action = request.form.get("action")
    if action == "add":
        slug = request.form.get("slug", "").strip()
        name = request.form.get("name", "").strip()
        movie = request.form.get("movie_url", "").strip()
        tv = request.form.get("tv_url", "").strip()
        live = 1 if request.form.get("live") else 0
        if not (slug and name and movie and tv):
            flash("All fields are required.", "error")
        elif not re.match(r"^[a-z0-9_-]+$", slug):
            flash("Slug must be lowercase letters/numbers/_/-.", "error")
        else:
            try:
                db.execute(
                    "INSERT INTO providers "
                    "(slug,name,live,movie_url,tv_url,created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (slug, name, live, movie, tv, _now()),
                )
                db.commit()
                flash(f"Provider {name} added.", "success")
            except sqlite3.IntegrityError:
                flash("Slug already exists.", "error")
    elif action == "delete":
        slug = request.form.get("slug", "")
        db.execute("DELETE FROM providers WHERE slug=?", (slug,))
        db.commit()
        flash("Provider deleted.", "success")
    elif action == "toggle":
        slug = request.form.get("slug", "")
        row = db.execute("SELECT live FROM providers WHERE slug=?",
                         (slug,)).fetchone()
        if row:
            db.execute("UPDATE providers SET live=? WHERE slug=?",
                       (0 if row["live"] else 1, slug))
            db.commit()
            flash("Provider toggled.", "success")
    return redirect(url_for("adminpanel") + "#providers")


# ----- fallback actions -----
@app.route("/adminpanel/fallbacks", methods=["POST"])
@owner_required
def admin_fallbacks_action():
    db = get_db()
    action = request.form.get("action")
    if action == "add":
        url = request.form.get("url", "").strip()
        if not url.startswith("http"):
            flash("URL must start with http(s).", "error")
        else:
            try:
                db.execute(
                    "INSERT INTO fallbacks (url, created_at) VALUES (?,?)",
                    (url, _now()),
                )
                db.commit()
                flash("Fallback added.", "success")
            except sqlite3.IntegrityError:
                flash("That URL already exists.", "error")
    elif action == "delete":
        fid = request.form.get("id", type=int)
        db.execute("DELETE FROM fallbacks WHERE id=?", (fid,))
        db.commit()
        flash("Fallback deleted.", "success")
    return redirect(url_for("adminpanel") + "#fallbacks")


# ------------------------------------------------------------------ boot
init_db()

if __name__ == "__main__":
    if not TMDB_API_KEY:
        print("warning: TMDB_API_KEY is not set — set it before starting.")
    from waitress import serve
    serve(app, host="127.0.0.1", port=5000, threads=8)