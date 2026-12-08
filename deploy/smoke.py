"""Check that the seeded dashboard can start and serve the original review."""
import json
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
import sys
import tempfile
from wsgiref.util import setup_testing_defaults


root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(root))

with tempfile.TemporaryDirectory() as temp:
    database = Path(temp) / "review.sqlite3"
    shutil.copyfile(root / database.name, database)
    os.environ["REVIEW_DB"] = str(database)

    server = runpy.run_path(str(root / "server.py"))
    store = server["store"]
    store.initialize()

    with sqlite3.connect(database) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT COUNT(*) FROM articles").fetchone()[0] > 0

    def request(path, cookie=""):
        environ = {}
        setup_testing_defaults(environ)
        environ.update(PATH_INFO=path, HTTP_COOKIE=cookie)
        status = []

        def start_response(code, headers):
            status.append(int(code.split()[0]))

        body = b"".join(server["application"](environ, start_response))
        return status[0], body

    assert request("/")[0] == 200
    assert request("/api/account")[0] == 401
    with store.connect() as db:
        credentials = dict(name="CI Reviewer", email="ci@example.org", password="ci-test-password")
        store.create_user(db, credentials, admin=True, pending=False)
    _, token, code = store.login(credentials, "127.0.0.1")
    assert code == 200 and token
    status, body = request("/api/account", f"review_session={token}")
    assert status == 200
    assert any(project["id"] == "original" for project in json.loads(body)["projects"])
