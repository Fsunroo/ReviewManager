"""Authenticated workspace endpoints and project routing."""
import json
import re
from http.cookies import SimpleCookie, CookieError
from pathlib import Path
from urllib.parse import unquote

import workspace as store


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Accounts:
    def authenticate(self, path):
        if not path.startswith(("/api/", "/p/")):
            return
        self.audit_action = path
        cookies = SimpleCookie()
        try:
            cookies.load(self.environ.get("HTTP_COOKIE", ""))
        except CookieError:
            pass
        self.token = cookies["review_session"].value if "review_session" in cookies else ""
        self.user = store.session_user(self.token)
        if path == "/api/login" and self.method == "POST":
            return
        if not self.user:
            raise RequestError(401, "Sign in to continue.")
        if self.user["password_pending"] and path not in ("/api/account", "/api/password", "/api/logout"):
            raise RequestError(403, "Change your temporary password to continue.")
        if path.startswith("/api/admin/") and not self.user["admin"]:
            raise RequestError(403, "Administrator access is required.")
        if path.startswith("/p/"):
            match = re.fullmatch(r"/p/(original|[0-9a-f]{32})(/api/.*)", path)
            if not match:
                raise RequestError(404, "Project route not found.")
            project_id, self.path = match.groups()
            self.audit_project = project_id
            self.audit_action = self.path
            with store.connect() as db:
                self.project = store.get_project(db, self.user, project_id)
            if not self.project:
                raise RequestError(404, "Project not found or access has been removed.")

    def set_cookie(self, token):
        cookie = SimpleCookie()
        cookie["review_session"] = token
        item = cookie["review_session"]
        item["path"] = "/"
        item["httponly"] = True
        item["samesite"] = "Lax"
        item["max-age"] = store.SESSION_SECONDS if token else 0
        if self.secure:
            item["secure"] = True
        self.headers_out.append(("Set-Cookie", item.OutputString()))

    def read_body(self, limit, *content_types):
        content_type = self.environ.get("CONTENT_TYPE", "").split(";")[0].strip().lower()
        if content_type not in content_types:
            raise RequestError(415, "Unsupported content type.")
        try:
            length = int(self.environ.get("CONTENT_LENGTH") or "0")
        except ValueError:
            raise RequestError(400, "Invalid request size.") from None
        if length > limit:
            raise RequestError(413, "The file or request exceeds the size limit.")
        if length <= 0:
            raise RequestError(400, "The request is empty.")
        raw = self.environ["wsgi.input"].read(length)
        if len(raw) != length:
            raise RequestError(400, "Incomplete request body.")
        return raw

    def json_body(self, limit=100000):
        data = json.loads(self.read_body(limit, "application/json"))
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object.")
        return data

    def filename(self, default):
        name = Path(unquote(self.environ.get("HTTP_X_FILE_NAME", default))).name
        name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
        return name[:220] or default

    def account_get(self):
        if self.path == "/api/account":
            with store.connect() as db:
                projects = [] if self.user["password_pending"] else store.list_projects(db, self.user)
            return self.json(200, {"user": self.user, "projects": projects})
        if self.path == "/api/admin/config":
            with store.connect() as db:
                users = [dict(row) for row in db.execute(f"SELECT {store.PUBLIC_USER} FROM users ORDER BY name,id")]
                members = [dict(row) for row in db.execute("SELECT * FROM memberships")]
                projects = [dict(row) for row in db.execute("SELECT * FROM projects ORDER BY name,id")]
            for project in projects:
                project["criteria"] = json.loads(project["criteria"])
            return self.json(200, dict(users=users, memberships=members, projects=projects))
        if self.path == "/api/admin/audit":
            from urllib.parse import parse_qs
            before = int(parse_qs(self.query).get("before", [str(2**63-1)])[0])
            with store.connect() as db:
                rows = [dict(row) for row in db.execute(
                    "SELECT * FROM audit WHERE id < ? ORDER BY id DESC LIMIT 101", (before,))]
            return self.json(200, dict(events=rows[:100], next=rows[99]["id"] if len(rows) > 100 else None))
        raise RequestError(404, "Endpoint not found.")

    def account_post(self):
        data = self.json_body()
        path = self.path
        if path == "/api/login":
            self.user, token, status = store.login(data, self.environ.get("REMOTE_ADDR", "unknown"))
            if not token:
                return self.json(status, {"error": "Too many sign-in attempts. Try again in 15 minutes."
                                          if status == 429 else "Invalid email or password."})
            self.set_cookie(token)
            return self.json(200, {"signedIn": True})
        if path == "/api/logout":
            with store.connect() as db:
                db.execute("DELETE FROM sessions WHERE token=?", (store.token_hash(self.token),))
            self.set_cookie("")
            return self.json(200, {"signedOut": True})
        if path == "/api/account":
            name, email = store.text_field(data, "name", 150), store.email_field(data)
            affiliation = store.text_field(data, "affiliation", 250, False)
            with store.connect() as db:
                if email != self.user["email"]:
                    self.confirm_password(db, data)
                db.execute("UPDATE users SET name=?,email=?,affiliation=? WHERE id=?",
                           (name, email, affiliation, self.user["id"]))
            return self.json(200, {"saved": True})
        if path == "/api/password":
            hashed = store.password_hash(data.get("password"))
            if data.get("password") == data.get("current_password"):
                raise ValueError("Choose a different password.")
            with store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self.confirm_password(db, data)
                db.execute("UPDATE users SET password=?,password_pending=0 WHERE id=?", (hashed, self.user["id"]))
                db.execute("DELETE FROM sessions WHERE user_id=? AND token!=?",
                           (self.user["id"], store.token_hash(self.token)))
            return self.json(200, {"saved": True})
        if path == "/api/admin/projects":
            new_id = store.create_project(store.project_fields(data))
            self.audit_project = new_id
            return self.json(201, {"id": new_id})
        if path == "/api/admin/users":
            with store.connect() as db:
                user_id = store.create_user(db, data, admin=data.get("admin") is True)
            self.audit_target = user_id
            return self.json(201, {"id": user_id})
        project_route = re.fullmatch(r"/api/admin/projects/(original|[a-f0-9]{32})", path)
        if project_route:
            project_id = project_route[1]
            self.audit_project = project_id
            fields = store.project_fields(data)
            with store.connect() as db:
                if not db.execute("UPDATE projects SET name=?,description=?,criteria=? WHERE id=?",
                                  (*fields, project_id)).rowcount:
                    raise RequestError(404, "Project not found.")
            return self.json(200, {"saved": True})
        user_route = re.fullmatch(r"/api/admin/users/([a-f0-9]{32})", path)
        if user_route:
            user_id = user_route[1]
            self.audit_target = user_id
            self.update_user(user_id, data)
            return self.json(200, {"saved": True})
        raise RequestError(404, "Endpoint not found.")

    def confirm_password(self, db, data):
        candidate = data.get("current_password")
        row = db.execute("SELECT password FROM users WHERE id=?", (self.user["id"],)).fetchone()
        if not isinstance(candidate, str) or len(candidate) > 256 or not store.password_matches(candidate, row[0]):
            raise ValueError("Enter your current password.")

    def update_user(self, user_id, data):
        projects = data.get("projects")
        active = data.get("active")
        if (not isinstance(projects, list) or any(
                not isinstance(pid, str) or not re.fullmatch(r"original|[a-f0-9]{32}", pid) for pid in projects)
                or type(active) is not bool):
            raise ValueError("Choose valid projects and account status.")
        password = store.password_hash(data["password"]) if data.get("password") else None
        if self.user["id"] == user_id and (not active or password):
            raise ValueError("Use your profile to change your own password.")
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("UPDATE users SET active=? WHERE id=?", (active, user_id)).rowcount:
                raise RequestError(404, "User not found.")
            known = {row[0] for row in db.execute("SELECT id FROM projects")}
            if set(projects) - known:
                raise ValueError("A selected project no longer exists.")
            db.execute("DELETE FROM memberships WHERE user_id=?", (user_id,))
            db.executemany("INSERT INTO memberships VALUES (?,?)", [(user_id, pid) for pid in set(projects)])
            if password:
                db.execute("UPDATE users SET password=?,password_pending=1 WHERE id=?", (password, user_id))
            if password or not active:
                db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
