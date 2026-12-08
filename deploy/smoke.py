"""Check that the seeded dashboard can start and serve the original review."""
import io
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

    def request(path, cookie="", *, data=None, etag=""):
        environ = {}
        setup_testing_defaults(environ)
        route, _, query = path.partition("?")
        environ.update(PATH_INFO=route, QUERY_STRING=query, HTTP_COOKIE=cookie, HTTP_IF_NONE_MATCH=etag)
        if data is not None:
            raw = json.dumps(data).encode()
            environ.update(REQUEST_METHOD="POST", CONTENT_TYPE="application/json",
                           CONTENT_LENGTH=str(len(raw)), HTTP_X_REVIEW_REQUEST="1")
            environ["wsgi.input"] = io.BytesIO(raw)
        result = []

        def start_response(code, headers):
            result.extend((int(code.split()[0]), dict(headers)))

        body = b"".join(server["application"](environ, start_response))
        return result[0], body, result[1]

    assert request("/")[0] == 200
    assert request("/api/account")[0] == 401
    status, _, headers = request("/app.js")
    assert status == 200 and headers["Cache-Control"] == "public, no-cache"
    status, body, _ = request("/app.js", etag=headers["ETag"])
    assert status == 304 and body == b""

    with store.connect() as db:
        credentials = dict(name="CI Reviewer", email="ci@example.org", password="ci-test-password")
        store.create_user(db, credentials, admin=True, pending=False)
    _, token, code = store.login(credentials, "127.0.0.1")
    assert code == 200 and token
    cookie = f"review_session={token}"
    status, body, _ = request("/api/account", cookie)
    assert status == 200
    assert any(project["id"] == "original" for project in json.loads(body)["projects"])

    project_api = "/p/original/api"
    for route in ("/overview", "/history", "/state?include_history=0"):
        assert request(project_api + route)[0] == 401
    with store.connect() as db:
        fixture = db.execute("SELECT id, payload FROM articles ORDER BY id LIMIT 1").fetchone()
        payload = json.loads(fixture["payload"])
        payload.update(screeningStage="Primary screening", secondaryReviewStatus="Reviewed",
                       retrievalStatus="Not applicable", exclusionStage="Not recorded")
        payload["data"]["Eligibility decision"] = "Awaiting evidence"
        db.execute("UPDATE articles SET payload=? WHERE id=?", (json.dumps(payload), fixture["id"]))
    status, body, headers = request(project_api + "/overview", cookie)
    overview = json.loads(body)
    assert status == 200 and headers["Cache-Control"] == "no-store"
    assert "articles" not in overview and "history" not in overview
    status, body, _ = request(project_api + "/state?include_history=0", cookie)
    state = json.loads(body)
    assert status == 200 and not state["history"]
    assert len(state["articles"]) == overview["articleCount"]
    assert state["reviewFlow"] == overview["reviewFlow"]
    article = next(a for a in state["articles"] if a["id"] == fixture["id"])
    status, _, _ = request(project_api + "/article", cookie, data={
        "id": article["id"], "revision": article["revision"],
        "data": {"Eligibility decision": "Exclude", "Decision rationale": "Smoke test"},
    })
    assert status == 200
    assert json.loads(request(project_api + "/overview", cookie)[1])["reviewFlow"]["primaryPending"] == (
        overview["reviewFlow"]["primaryPending"] - 1
    )
    status, body, _ = request(project_api + "/history", cookie)
    latest = json.loads(body)[0]
    assert status == 200 and latest["article_id"] == article["id"]
    assert latest["previous_decision"] == "Awaiting evidence" and latest["decision"] == "Exclude"
    assert latest["rationale"] == "Smoke test"
    assert json.loads(request(project_api + "/state", cookie)[1])["history"][-1]["article_id"] == article["id"]
