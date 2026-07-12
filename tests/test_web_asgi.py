"""Regression test for the module-level ASGI shim used by `ai-organism web`.

The dashboard is launched as `uvicorn ai_organism.web.app:app`, where `app` is a
`_LazyApp` instance. Uvicorn auto-detects the ASGI version by inspecting
whether the app's ``__call__`` is a coroutine function. If it is a plain
``def`` it is misdetected as ASGI2 and invoked with only ``scope`` — which
breaks every request with a 500. The TestClient-based dashboard tests use
``build_app`` directly and therefore never exercised this shim, so the bug
escaped. This test pins the contract.
"""
from __future__ import annotations

import inspect
from pathlib import Path

from ai_organism.bootstrap import write_defaults
from ai_organism.db import init_db
from ai_organism.storage.paths import Paths
from ai_organism.web.app import _LazyApp, app


def test_lazyapp_call_is_coroutine_function() -> None:
    # This is exactly what uvicorn's "auto" interface detection inspects.
    assert inspect.iscoroutinefunction(_LazyApp.__call__)


def test_lazyapp_serves_requests_via_asgi3(tmp_path: Path, monkeypatch) -> None:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    monkeypatch.setenv("AI_ORGANISM_ROOT", str(tmp_path))

    import anyio

    async def _drive() -> tuple[int, bytes]:
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/org",
            "raw_path": b"/org",
            "query_string": b"",
            "headers": [],
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("testclient", 50000),
            "http_version": "1.1",
        }
        body = b"GET / HTTP/1.1\r\n\r\n"
        sent_body = bytearray()
        status_holder: dict[str, int] = {}
        consumed = {"done": False}

        async def receive() -> dict:
            if not consumed["done"]:
                consumed["done"] = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
            elif message["type"] == "http.response.body":
                sent_body.extend(message.get("body", b""))

        fresh = _LazyApp()
        await fresh(scope, receive, send)
        return status_holder["status"], bytes(sent_body)

    status, payload = anyio.run(_drive)
    assert status == 200
    assert b"<" in payload  # rendered HTML
