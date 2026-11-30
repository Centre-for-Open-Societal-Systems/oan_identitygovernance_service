"""Sends each audit entry to the OpenG2P Audit Manager as a CloudEvent, fire-and-forget. Off unless enabled and a URL is set."""
import asyncio
import logging
from datetime import datetime, timezone
from uuid import uuid4

import httpx

from app.config import Settings

_config = Settings.get_config(strict=False)
_logger = logging.getLogger(__name__)
_client: httpx.AsyncClient | None = None
_tasks: set[asyncio.Task] = set()


def emit(actor: str, action: str, target: str, before: dict | None = None, after: dict | None = None) -> None:
    """Never raises and never delays the request; a failed emission is logged."""
    if not (_config.audit_enabled and _config.audit_manager_url):
        return
    event = {
        "specversion": "1.0",
        "id": str(uuid4()),
        "source": _config.audit_source,
        "type": f"org.openg2p.central_rbac.{action}",
        "time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
        "datacontenttype": "application/json",
        "data": {
            "actor": {"type": "user", "id": actor, "username": actor},
            "action": action,
            "outcome": "success",
            "context": {"module": _config.audit_module, "target": target, "before": before, "after": after},
        },
    }
    try:
        task = asyncio.get_running_loop().create_task(_post(event))
    except RuntimeError:
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _post(event: dict) -> None:
    global _client
    try:
        _client = _client or httpx.AsyncClient(timeout=_config.audit_timeout_seconds)
        r = await _client.post(f"{_config.audit_manager_url.rstrip('/')}/v1/auditmanager/events", json=event)
        if r.status_code != 202:
            _logger.warning("Audit Manager returned %s for event %s: %s", r.status_code, event["id"], r.text[:200])
    except Exception as e:
        _logger.warning("Audit emission failed for event %s: %s", event["id"], e)
