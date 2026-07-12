"""GitHub Copilot CLI backend.

Drives the `copilot` CLI as a subprocess in non-interactive mode so a single Copilot
seat fuels the whole company. Best-effort — for v1 most users will run with `openai`.
"""
from __future__ import annotations

import asyncio
import os
import shutil

from .gateway import LLMRequest, LLMResponse


class CopilotBackend:
    name = "copilot"

    def __init__(self) -> None:
        self.binary = os.environ.get("AI_ORGANISM_COPILOT_BIN", "copilot")
        if shutil.which(self.binary) is None:
            raise RuntimeError(
                f"Copilot CLI binary {self.binary!r} not found on PATH. "
                "Install GitHub Copilot CLI or set AI_ORGANISM_COPILOT_BIN."
            )

    async def complete(self, req: LLMRequest) -> LLMResponse:
        prompt = req.system + "\n\n"
        for m in req.messages:
            prompt += f"[{m['role'].upper()}]\n{m['content']}\n\n"
        prompt += "[ASSISTANT]\n"
        proc = await asyncio.create_subprocess_exec(
            self.binary, "-p", prompt, "--no-color",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"copilot CLI failed: {stderr.decode(errors='replace')[:500]}")
        text = stdout.decode(errors="replace").strip()
        return LLMResponse(
            text=text,
            prompt_tokens=len(prompt) // 4,
            output_tokens=len(text) // 4,
        )
