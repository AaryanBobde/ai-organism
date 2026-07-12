"""Deterministic offline backend the test suite runs against.

This used to ship inside the package as a user-selectable "mock" provider;
that confused real users, so the product now knows nothing about it. The
suite registers it via the public extension hooks (see conftest.py):

    register_provider(Provider(id="mock", kind="mock", ...))
    register_backend_kind("mock", lambda resolved: MockBackend())

The backend is context-aware: it inspects the rendered prompt and selects a
response that keeps the organism's delegation and reporting flows moving. It
chooses one of:

- "delegate":  a manager with reports and an unread directive forwards to a report
- "report_up": an agent with a directive from its manager replies upward
- "noop_mem":  default — append the directive to core memory

This drives multi-agent cascades end-to-end, offline and deterministically.
"""
from __future__ import annotations

import hashlib
import re

from ai_organism.llm.gateway import LLMRequest, LLMResponse


def _first_report_id(system: str) -> str | None:
    # The runtime appends report agent ids in a `<reports_ids>` marker so the
    # backend can address a specific report deterministically (the human-readable
    # prompt lists report names, not ids).
    m = re.search(r"<reports_ids>([^<]*)</reports_ids>", system)
    if not m:
        return None
    ids = [s.strip() for s in m.group(1).split(",") if s.strip()]
    return ids[0] if ids else None


def _manager_id(system: str) -> str | None:
    m = re.search(r"<manager_id>([^<]*)</manager_id>", system)
    if not m:
        return None
    mid = m.group(1).strip()
    return mid or None


def _last_directive_sender(user: str) -> str | None:
    # Inbox lines look like: "- #N from <id> [directive] ..."
    m = re.search(r"from\s+(\S+)\s+\[directive\]", user)
    if not m:
        return None
    sender = m.group(1)
    return None if sender.lower() == "founder" else sender


def _has_unread_directive(user: str) -> bool:
    return "[directive]" in user


class MockBackend:
    name = "mock"

    async def complete(self, req: LLMRequest) -> LLMResponse:
        last_user = next(
            (m["content"] for m in reversed(req.messages) if m["role"] == "user"),
            "",
        )
        h = hashlib.sha1((req.system + "\n" + last_user).encode("utf-8")).hexdigest()[:8]

        # Daily-briefing prompts get a deterministic report so the offline
        # suite exercises the full briefing → chat → reply loop.
        if "Compose the Founder's daily briefing" in req.system:
            text = (
                f"## Headline\nSteady progress; the org is healthy ({h}).\n\n"
                "## Shipped\n- (see the fact sheet for specifics)\n\n"
                "## Org & health\n- No structural changes this window.\n\n"
                "## Needs your decision\nNothing blocked on you.\n\n"
                "## Next\nWe keep executing. Reply to this message with "
                "decisions or new priorities and I will act on them."
            )
            return LLMResponse(
                text=text,
                prompt_tokens=len(req.system) // 4 + len(last_user) // 4,
                output_tokens=len(text) // 4,
            )

        # Sleep consolidation ("dream") prompts get deterministic lessons so
        # the offline suite exercises the full sleep → core-memory loop.
        if "memory-consolidation phase" in req.system:
            text = (
                f"LESSON: Confirm the recipient before delegating work ({h}).\n"
                "LESSON: Close a task with evidence attached, or it will not count."
            )
            return LLMResponse(
                text=text,
                prompt_tokens=len(req.system) // 4 + len(last_user) // 4,
                output_tokens=len(text) // 4,
            )

        report_id = _first_report_id(req.system)
        manager_id = _manager_id(req.system)
        directive_sender = _last_directive_sender(last_user)

        if _has_unread_directive(last_user) and report_id:
            text = (
                f"[mock {h}] Delegating downstream.\n"
                f'<tool_call>task.create title="cascaded work" owner="{report_id}"</tool_call>\n'
                f'<tool_call>message.send to="{report_id}" kind="directive" '
                f'subject="cascaded directive" body="please handle this"</tool_call>\n'
                f'<tool_call>memory.core_append text="delegated to {report_id}"</tool_call>'
            )
        elif directive_sender:
            text = (
                f"[mock {h}] Reporting back to my manager.\n"
                f'<tool_call>message.send to="{directive_sender}" kind="report" '
                f'subject="status" body="working on it"</tool_call>'
            )
        elif _has_unread_directive(last_user) and manager_id is None:
            # We're top-of-org with a Founder directive but no reports — record it.
            text = (
                f"[mock {h}] Acknowledging Founder directive.\n"
                f'<tool_call>memory.core_append text="founder directive received: {last_user[:80]}"</tool_call>'
            )
        else:
            text = (
                f"[mock {h}] No-op turn; logging.\n"
                f'<tool_call>memory.core_append text="quiet turn {h}"</tool_call>'
            )

        return LLMResponse(
            text=text,
            prompt_tokens=len(req.system) // 4 + sum(len(m["content"]) for m in req.messages) // 4,
            output_tokens=len(text) // 4,
        )
