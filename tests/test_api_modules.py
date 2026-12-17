"""Regressions for the Web router split and per-library lifetime."""

from fastapi.testclient import TestClient

from app.api.routes import routers
from app.web_api import create_app


def test_openapi_covers_all_registered_operations(tmp_path):
    schema = create_app(tmp_path / "library.db").openapi()
    routes = [
        (route.path, method.lower())
        for router in routers for route in router.routes for method in route.methods
    ]
    assert len(set(routes)) == len(routes)
    assert set(routes) == {
        (path, method) for path, ops in schema["paths"].items() for method in ops
    }
    for path, method, model in (
        ("/api/notes/{note_id}", "put", "NoteUpdateIn"),
        ("/api/notes/{note_id}/retract", "post", "NoteRetractIn"),
    ):
        body = schema["paths"][path][method]["requestBody"]["content"]
        assert body["application/json"]["schema"]["$ref"] == f"#/components/schemas/{model}"


def test_note_revisions_and_library_isolation(tmp_path):
    left = create_app(tmp_path / "left" / "library.db")
    right = create_app(tmp_path / "right" / "library.db")
    with TestClient(left) as a, TestClient(right) as b:
        note = a.post("/api/notes", json={"author": "human", "kind": "pitfall", "body": "初稿"})
        assert note.status_code == 200
        path = f"/api/notes/{note.json()['id']}"
        assert a.put(path, json={"body": "修订"}).json()["body"] == "修订"
        assert b.get("/api/notes").json()["notes"] == []
        assert a.post(path + "/retract", json={"reason": "撤回"}).json()["retractedAt"]
        assert a.get("/api/notes").json()["notes"] == []
    assert left.state.search_engine is right.state.search_engine is None
    with TestClient(left) as client:
        notes = client.get("/api/notes?include_retracted=true").json()["notes"]
        assert notes[0]["body"] == "修订"
