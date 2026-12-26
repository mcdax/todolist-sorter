"""OpenTodo (https://github.com/OpenTodoApp/opentodo) as a task backend."""
import hashlib
import hmac
import time
from collections.abc import Callable
from typing import ClassVar

import httpx

from app.backends.base import ProviderProject, Task, get_header
from app.models import SortingProject

# The route drops Todoist's "item:updated" for a while after a sort, because
# Todoist reports our own reordering. OpenTodo says what changed, so no edit has
# to be dropped here: moves are ignored below, and a title we wrote ourselves is
# in the cache already and leads to a sort that finds nothing to do.
_EVENTS = {
    "task.created": "item:added",
    "task.reopened": "item:added",
    "task.updated": "item:renamed",
}
# "deleted_at" changes in an update when a task comes back from the trash.
_RELEVANT = {"title", "project_id", "parent_id", "deleted_at"}
# Older deliveries are refused, so a captured request cannot be replayed.
_TOLERANCE_SECONDS = 300


class OpenTodoBackend:
    name: ClassVar[str] = "opentodo"

    def __init__(
        self,
        base_url: str,
        api_token: str,
        webhook_secret: str,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._api = f"{base_url.rstrip('/')}/api/v1"
        self._api_token = api_token
        self._webhook_secret = webhook_secret
        self._clock = clock

    # ------------------------------------------------------------------
    # Webhook
    # ------------------------------------------------------------------

    def verify_webhook(self, headers: dict[str, str], body: bytes) -> bool:
        signature = get_header(headers, "X-OpenTodo-Signature")
        timestamp = get_header(headers, "X-OpenTodo-Timestamp")
        # Without a secret anybody could compute a valid signature.
        if not (self._webhook_secret and signature and timestamp):
            return False
        try:
            age = abs(self._clock() - int(timestamp))
        except ValueError:
            return False
        if age > _TOLERANCE_SECONDS:
            return False
        expected = "v1=" + hmac.new(
            self._webhook_secret.encode(),
            timestamp.encode() + b"." + body,
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected.encode(), signature.encode())

    def _task(self, payload: dict) -> dict:
        """The task of an event that can change the order, else {}."""
        event = payload.get("event")
        if event not in _EVENTS:
            return {}
        # Our own reordering, a new label or a due date need no sorting.
        if event == "task.updated" and not _RELEVANT & (payload.get("changes") or {}).keys():
            return {}
        return (payload.get("data") or {}).get("task") or {}

    def extract_project_id(self, payload: dict) -> str | None:
        return self._task(payload).get("project_id") or None

    def extract_event_name(self, payload: dict) -> str | None:
        return _EVENTS.get(payload.get("event") or "")

    def extract_item_id(self, payload: dict) -> str | None:
        return self._task(payload).get("id") or None

    def extract_trigger_content(self, payload: dict) -> str | None:
        return self._task(payload).get("title") or None

    # ------------------------------------------------------------------
    # REST
    # ------------------------------------------------------------------

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            headers={"Authorization": f"Bearer {self._api_token}"},
            timeout=httpx.Timeout(15.0),
        )

    async def _open_tasks(self, c: httpx.AsyncClient, project_id: str) -> list[dict]:
        """Open top-level tasks as the app shows them; subtasks follow their parent."""
        r = await c.get(f"{self._api}/tasks", params={"project_id": project_id})
        r.raise_for_status()
        rows = [
            t for t in r.json()["tasks"]
            if not (t.get("completed_at") or t.get("deleted_at") or t.get("parent_id"))
        ]
        return sorted(rows, key=lambda t: (t["position"], t["id"]))

    async def get_tasks(self, project: SortingProject) -> list[Task]:
        async with self._client() as c:
            rows = await self._open_tasks(c, project.external_project_id)
        return [Task(id=t["id"], content=t["title"]) for t in rows]

    async def list_projects(self) -> list[ProviderProject]:
        async with self._client() as c:
            r = await c.get(f"{self._api}/projects")
            r.raise_for_status()
        return [
            ProviderProject(id=p["id"], name=p["name"])
            for p in r.json()["projects"]
            if not (p.get("archived") or p.get("deleted_at"))
        ]

    async def update_task_content(
        self, project: SortingProject, task_id: str, new_content: str
    ) -> None:
        async with self._client() as c:
            r = await c.patch(f"{self._api}/tasks/{task_id}", json={"title": new_content})
            r.raise_for_status()

    async def reorder(
        self, project: SortingProject, ordered_ids: list[str]
    ) -> None:
        """Hand the tasks' own positions out again in the new order.

        Only tasks that really move are written, and the list keeps its place
        among tasks that arrive meanwhile (a new one gets the current time).
        """
        async with self._client() as c:
            rows = await self._open_tasks(c, project.external_project_id)
            current = {t["id"]: t["position"] for t in rows}
            ids = [tid for tid in ordered_ids if tid in current]
            slots = sorted(current[tid] for tid in ids)
            if len(set(slots)) < len(slots):  # ties would be ordered by id
                slots = [slots[0] + i for i in range(len(slots))]
            for tid, position in zip(ids, slots):
                if current[tid] == position:
                    continue
                r = await c.patch(f"{self._api}/tasks/{tid}", json={"position": position})
                if r.status_code == 404:  # deleted in the meantime
                    continue
                r.raise_for_status()
