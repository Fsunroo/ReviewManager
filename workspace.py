"""SQLite storage and account/project operations for the review workspace."""
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
import zlib
from contextlib import contextmanager, closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from import_exports import CRITERIA, REVIEW_SCHEMA, Record, article_payload

ROOT = Path(__file__).resolve().parent
DB = Path(os.environ.get("REVIEW_DB", ROOT / "review.sqlite3")).resolve()
PROJECT_DIR = DB.parent / "projects"
LEGACY = "original"
SESSION_SECONDS = 12 * 60 * 60
MAX_PDF = 25 * 1024 * 1024
MAX_CSV = 5 * 1024 * 1024
PUBLIC_USER = "id,name,email,affiliation,admin,active,password_pending"
EMPTY_SUMMARY = dict(sources={}, identified=0, deduplicated=0, duplicatesRemoved=0,
                     matchMethods={}, candidatePairs=0)

CONTROL_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE,
    affiliation TEXT NOT NULL, password TEXT NOT NULL, admin INTEGER NOT NULL,
    active INTEGER NOT NULL DEFAULT 1, password_pending INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL, criteria TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memberships (
    user_id TEXT REFERENCES users(id), project_id TEXT REFERENCES projects(id),
    PRIMARY KEY (user_id, project_id)
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);
CREATE TABLE IF NOT EXISTS login_attempts (
    key TEXT PRIMARY KEY, count INTEGER NOT NULL, since INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY, timestamp TEXT NOT NULL, actor_id TEXT,
    actor_email TEXT, project_id TEXT, method TEXT NOT NULL, action TEXT NOT NULL,
    status INTEGER NOT NULL, target TEXT NOT NULL
);
"""

REVIEW_EXTENSION = """
CREATE TABLE IF NOT EXISTS uploaded_pdfs (
    id TEXT PRIMARY KEY REFERENCES fulltexts(id), content BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS citation_registry (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL);
"""


@contextmanager
def connect(path=DB):
    with closing(sqlite3.connect(path, timeout=20)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        yield db


def project_db(project_id):
    return DB if project_id == LEGACY else PROJECT_DIR / (project_id + ".sqlite3")


def initialize():
    DB.parent.mkdir(parents=True, exist_ok=True)
    PROJECT_DIR.mkdir(mode=0o700, exist_ok=True)
    with connect() as db:
        has_review = db.execute("SELECT 1 FROM sqlite_master WHERE name='articles'").fetchone()
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(CONTROL_SCHEMA)
        if has_review:
            initialize_review(db)
            if not db.execute("SELECT 1 FROM citation_registry").fetchone():
                seed = ROOT / "citations" / "registry.json"
                if seed.is_file():
                    db.execute("INSERT OR IGNORE INTO citation_registry VALUES (1,?)", (seed.read_text(),))
            db.execute("INSERT OR IGNORE INTO projects VALUES (?,?,?,?)",
                       (LEGACY, "Adolescents & AI chatbots", "Companionship and support", json.dumps(CRITERIA)))


def initialize_review(db):
    db.executescript(REVIEW_EXTENSION)
    columns = {row["name"] for row in db.execute("PRAGMA table_info(history)")}
    for name in ("actor_id", "actor_email"):
        if name not in columns:
            db.execute(f"ALTER TABLE history ADD COLUMN {name} TEXT")


def text_field(data, key, limit, required=True):
    value = data.get(key, "")
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError(f"Enter a valid {key} (up to {limit} characters).")
    return value.strip()


def email_field(data):
    email = text_field(data, "email", 254).lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise ValueError("Enter a valid email address.")
    return email


def password_hash(password):
    if not isinstance(password, str) or not 12 <= len(password) <= 256:
        raise ValueError("Use a password of 12 to 256 characters.")
    salt = secrets.token_hex(16)
    return salt + ":" + password_digest(password, salt)


def password_digest(password, salt):
    return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**17, r=8,
                          p=1, maxmem=256 * 1024 * 1024).hex()


def password_matches(password, stored):
    salt, digest = stored.split(":") if stored else ("0" * 32, "0" * 128)
    return hmac.compare_digest(digest, password_digest(password, salt))


def create_user(db, data, admin=False, pending=True):
    user_id = uuid.uuid4().hex
    db.execute("INSERT INTO users (id,name,email,affiliation,password,admin,password_pending) VALUES (?,?,?,?,?,?,?)",
               (user_id, text_field(data, "name", 150), email_field(data),
                text_field(data, "affiliation", 250, False), password_hash(data.get("password")),
                int(admin), int(pending)))
    return user_id


def login(data, remote):
    email = email_field(data)
    password = data.get("password")
    if not isinstance(password, str) or len(password) > 256:
        raise ValueError("Invalid email or password.")
    now = int(time.time())
    keys = ("email:" + email, "remote:" + remote)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM login_attempts WHERE since <= ?", (now - 900,))
        for key, limit in zip(keys, (8, 40)):
            count = db.execute("SELECT count FROM login_attempts WHERE key=?", (key,)).fetchone()
            if count and count[0] >= limit:
                return None, None, 429
        db.executemany("""INSERT INTO login_attempts VALUES (?,1,?)
                          ON CONFLICT(key) DO UPDATE SET count=count+1""", [(k, now) for k in keys])
        row = db.execute("SELECT * FROM users WHERE email=? AND active=1", (email,)).fetchone()

    if not password_matches(password, row["password"] if row else None) or row is None:
        return None, None, 401
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        user = db.execute(f"SELECT {PUBLIC_USER} FROM users WHERE id=? AND active=1 AND password=?",
                          (row["id"], row["password"])).fetchone()
        if user is None:
            return None, None, 401
        db.execute("DELETE FROM login_attempts WHERE key=?", (keys[0],))
        db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
        token = secrets.token_urlsafe(32)
        db.execute("INSERT INTO sessions VALUES (?,?,?)", (token_hash(token), user["id"], now + SESSION_SECONDS))
    return dict(user), token, 200


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def session_user(token):
    if not token:
        return None
    with connect() as db:
        row = db.execute(f"""SELECT {PUBLIC_USER} FROM users WHERE active=1 AND id=(
                             SELECT user_id FROM sessions WHERE token=? AND expires>?)""",
                         (token_hash(token), int(time.time()))).fetchone()
    return dict(row) if row else None


def audit(db, user, project, method, action, status, target=""):
    db.execute("""INSERT INTO audit(timestamp,actor_id,actor_email,project_id,method,action,status,target)
                  VALUES (?,?,?,?,?,?,?,?)""",
               (datetime.now(timezone.utc).isoformat(timespec="seconds"),
                user["id"] if user else None, user["email"] if user else None,
                project, method, action[:300], status, target[:300]))


def list_projects(db, user):
    if user["admin"]:
        return [dict(row) for row in db.execute("SELECT id,name,description FROM projects ORDER BY name,id")]
    return [dict(row) for row in db.execute("""SELECT p.id,p.name,p.description FROM projects p
                    JOIN memberships m ON p.id=m.project_id WHERE m.user_id=? ORDER BY p.name,p.id""", (user["id"],))]


def get_project(db, user, project_id):
    row = db.execute("""SELECT * FROM projects WHERE id=? AND (? OR EXISTS (
                        SELECT 1 FROM memberships WHERE project_id=? AND user_id=?))""",
                     (project_id, user["admin"], project_id, user["id"])).fetchone()
    if not row:
        return None
    return {**dict(row), "criteria": json.loads(row["criteria"])}


def project_fields(data):
    criteria = data.get("criteria", [])
    if (not isinstance(criteria, list) or len(criteria) > 20 or
            any(not isinstance(item, str) or not 0 < len(item.strip()) <= 160 for item in criteria)):
        raise ValueError("Use up to 20 criteria of 160 characters each.")
    criteria = [item.strip() for item in criteria]
    reserved = article_payload("sample", [Record("", 1, 1, "", "", "", "", "", "", "", "", "", "", {})])["data"]
    if len(set(criteria)) != len(criteria) or any(
        item in reserved or item in ("Evidence URL", "Provisional exclusion / recheck")
        for item in criteria if item not in CRITERIA
    ):
        raise ValueError("Use unique criteria that do not reuse article field names.")
    return (text_field(data, "name", 150), text_field(data, "description", 1000, False),
            json.dumps(criteria, ensure_ascii=False))


def create_project(fields):
    project_id = uuid.uuid4().hex
    path = project_db(project_id)
    try:
        with connect(path) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(REVIEW_SCHEMA)
            initialize_review(db)
            db.execute("INSERT INTO settings VALUES ('import_summary',?)", (json.dumps(EMPTY_SUMMARY),))
        with connect() as db:
            db.execute("INSERT INTO projects VALUES (?,?,?,?)", (project_id, *fields))
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return project_id


def import_csv(path, raw, filename, criteria):
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    headers = [header.strip().lower() for header in (reader.fieldnames or [])]
    if "title" not in headers or len(headers) != len(set(headers)):
        raise ValueError("Use a UTF-8 CSV with a single title column and unique headers.")
    reader.fieldnames = headers
    records = []
    for index, row in enumerate(reader, 1):
        if index > 10000 or None in row or not (row.get("title") or "").strip():
            raise ValueError(f"Invalid record on CSV row {index + 1}; check the title and columns (10,000 rows maximum).")
        values = {key: row.get(key) or "" for key in
                  ("title", "authors", "year", "venue", "doi", "pmid", "abstract", "url", "kind")}
        if urlparse(values["url"]).scheme not in ("https", "http"):
            values["url"] = ""
        records.append(Record("CSV import", 0, index, "", raw=row, **values))
    if not records:
        raise ValueError("The CSV is empty.")
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        digest = hashlib.sha256(raw).hexdigest()
        if db.execute("SELECT 1 FROM source_exports WHERE sha256=?", (digest,)).fetchone():
            raise ValueError("This CSV has already been imported into the project.")
        export_id = db.execute("""INSERT INTO source_exports(filename,interface,sha256,record_count,original_zlib)
                 VALUES (?,?,?,?,?)""", (filename, "CSV import", digest, len(records), zlib.compress(raw))).lastrowid
        for record in records:
            article_id = f"C{export_id}-{record.row}"
            article = article_payload(article_id, [record])
            for criterion in CRITERIA:
                article["data"].pop(criterion, None)
            article["data"].update(dict.fromkeys(criteria, "Unclear"))
            db.execute("INSERT INTO articles(id,payload) VALUES (?,?)",
                       (article_id, json.dumps(article, ensure_ascii=False)))
            db.execute("""INSERT INTO source_records(article_id,export_id,source,row_number,source_id,title,
                        authors,year,venue,doi,pmid,url,raw_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (article_id, export_id, record.source, record.row, "", record.title, record.authors,
                        record.year, record.venue, record.doi, record.pmid, record.url,
                        json.dumps(record.raw, ensure_ascii=False)))
        summary = json.loads(db.execute("SELECT value FROM settings WHERE key='import_summary'").fetchone()[0])
        for key in ("identified", "deduplicated"):
            summary[key] += len(records)
        summary["sources"]["CSV import"] = summary["sources"].get("CSV import", 0) + len(records)
        db.execute("UPDATE settings SET value=? WHERE key='import_summary'", (json.dumps(summary),))
    return len(records)
