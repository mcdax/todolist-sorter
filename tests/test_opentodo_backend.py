import hashlib
import hmac
import json

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.backends.base import TaskBackend
from app.backends.opentodo import OpenTodoBackend
from app.backends.registry import BackendRegistry
from app.db import get_session
from app.models import SortingProject
from app.routes.webhook import build_webhook_router
from app.suppression import SuppressionTracker

NOW = 1760060001
SECRET = "whsec_test"


def _signed(body: bytes, secret: str = SECRET, at: int = NOW) -> dict[str, str]:
    mac = hmac.new(secret.encode(), f"{at}.".encode() + body, hashlib.sha256)
    return {"X-OpenTodo-Timestamp": str(at), "X-OpenTodo-Signature": "v1=" + mac.hexdigest()}


def _backend(secret: str = SECRET) -> OpenTodoBackend:
    return OpenTodoBackend("https://todo.test/", "tok", secret, clock=lambda: NOW)


def _task(tid: str, position: float, **more) -> dict:
    return {"id": tid, "title": tid, "position": position, "project_id": "p1", **more}


@pytest.fixture()
def project():
    return SortingProject(name="x", provider="opentodo", external_project_id="p1")


@pytest.fixture()
def server(monkeypatch):
    """A tiny OpenTodo: holds tasks, applies PATCH and records the writes."""
    class Server:
        tasks: list[dict] = []
        patches: list[tuple[str, dict]] = []
        gone: set[str] = set()

        def handle(self, request: httpx.Request) -> httpx.Response:
            assert request.headers["Authorization"] == "Bearer tok"
            if request.method == "GET" and request.url.path == "/api/v1/tasks":
                assert request.url.params["project_id"] == "p1"
                return httpx.Response(200, json={"tasks": self.tasks})
            if request.method == "GET" and request.url.path == "/api/v1/projects":
                return httpx.Response(200, json={"projects": [
                    {"id": "p1", "name": "A"}, {"id": "p2", "name": "B", "archived": True}]})
            tid = request.url.path.rsplit("/", 1)[1]
            if tid in self.gone:
                return httpx.Response(404, json={"error": "not_found"})
            change = json.loads(request.content)
            self.patches.append((tid, change))
            next(t for t in self.tasks if t["id"] == tid).update(change)
            return httpx.Response(200, json={})

    server = Server()
    server.tasks, server.patches, server.gone = [], [], set()
    monkeypatch.setattr(OpenTodoBackend, "_client", lambda self: httpx.AsyncClient(
        transport=httpx.MockTransport(server.handle),
        headers={"Authorization": f"Bearer {self._api_token}"}))
    return server


def test_implements_the_protocol():
    assert isinstance(_backend(), TaskBackend)


def test_official_signature_vector():
    body = (b'{"version":1,"id":"7d3c1f0e-0000-4000-8000-000000000001","event":"ping","time":1760060001000,'
            b'"webhook_id":"0b9a2e4c-0000-4000-8000-000000000002","source":"server","data":{},"changes":{}}')
    headers = {
        "x-opentodo-timestamp": "1760060001",
        "x-opentodo-signature": "v1=a049099332920d6f2b44a294b46fc5260f87dfc36294f77069b5ab0058589b98",
    }
    assert _backend("whsec_opentodo-test-vector-secret-do-not-use").verify_webhook(headers, body)


def test_bad_signatures_are_refused():
    body = b"{}"
    assert _backend().verify_webhook(_signed(body), body)
    assert not _backend().verify_webhook(_signed(body), b"{ }")
    assert not _backend().verify_webhook(_signed(body, secret="other"), body)
    assert not _backend().verify_webhook(_signed(body, at=NOW - 301), body)
    assert not _backend().verify_webhook({**_signed(body), "X-OpenTodo-Timestamp": "soon"}, body)
    assert not _backend().verify_webhook({**_signed(body), "X-OpenTodo-Signature": "v1=ä"}, body)
    assert not _backend().verify_webhook({}, body)
    assert not _backend("").verify_webhook(_signed(body, secret=""), body)


async def test_only_open_top_level_tasks_in_app_order(server, project):
    server.tasks = [
        _task("b", 2), _task("a", 1), _task("done", 0, completed_at=5),
        _task("trash", 0, deleted_at=5), _task("child", 0, parent_id="a"),
    ]
    assert [t.id for t in await _backend().get_tasks(project)] == ["a", "b"]


async def test_reorder_reuses_positions_and_writes_only_moves(server, project):
    server.tasks = [_task("a", 10), _task("b", 20), _task("c", 30), _task("d", 40)]
    await _backend().reorder(project, ["a", "c", "b", "d"])
    assert server.patches == [("c", {"position": 20}), ("b", {"position": 30})]
    assert [t.id for t in await _backend().get_tasks(project)] == ["a", "c", "b", "d"]


async def test_reorder_with_equal_positions(server, project):
    server.tasks = [_task("a", 10), _task("b", 10), _task("c", 10)]
    await _backend().reorder(project, ["c", "a", "b"])
    assert [t.id for t in await _backend().get_tasks(project)] == ["c", "a", "b"]


async def test_reorder_survives_tasks_that_vanish(server, project):
    server.tasks = [_task("a", 1), _task("b", 2), _task("c", 3)]
    server.gone = {"c"}
    await _backend().reorder(project, ["c", "b", "a", "unknown"])
    assert server.patches == [("a", {"position": 3})]


async def test_rename_and_project_list(server, project):
    server.tasks = [_task("a", 1)]
    await _backend().update_task_content(project, "a", "🍎 Apfel")
    assert server.patches == [("a", {"title": "🍎 Apfel"})]
    assert [p.id for p in await _backend().list_projects()] == ["p1"]


def _event(name: str, *changed: str, tid: str = "t1", project_id: str | None = "p1") -> bytes:
    changes = {field: {"from": None, "to": None} for field in changed}
    return json.dumps({"event": name, "data": {"task": _task(tid, 1, project_id=project_id)}, "changes": changes}).encode()


@pytest.mark.parametrize("body, status, touched", [
    (_event("task.created"), "queued", True),
    (_event("task.reopened"), "queued", True),
    (_event("task.updated", "title"), "queued", True),
    (_event("task.updated", "title", tid="just-sorted"), "queued", True),
    (_event("task.updated", "project_id"), "queued", True),
    (_event("task.updated", "deleted_at"), "queued", True),  # back from the trash
    (_event("task.updated", "position"), "ignored", False),
    (_event("task.updated", "labels", "due"), "ignored", False),
    (_event("task.completed"), "ignored", False),
    (_event("task.created", project_id=None), "ignored", False),
    (_event("task.created", project_id="p9"), "ignored", False),
    (b'{"event":"ping","data":{}}', "ignored", False),
])
def test_webhook_route(engine, session, project, body, status, touched):
    touches = []

    class Debouncer:
        async def touch(self, pid, delay=5.0):
            touches.append(pid)
        fire_now = touch

    session.add(project)
    session.commit()
    registry, suppression = BackendRegistry(), SuppressionTracker()
    registry.register(_backend())
    suppression.mark(project.id, ["just-sorted"], 30)
    app = FastAPI()
    app.include_router(build_webhook_router(
        registry=registry, debouncer=Debouncer(), suppression=suppression,
        session_dep=lambda: get_session(engine)))
    reply = TestClient(app).post("/webhook/opentodo", content=body, headers=_signed(body))
    assert reply.json() == {"status": status}
    assert bool(touches) is touched
