"""Run Architect's "Test this model" (the pointing test of screen control) against any
OpenAI-compatible server: Architect's own ``/v1``, or a llama-server started by hand.

    python tools/pointing_test.py --model gemma-3-4b [--url http://127.0.0.1:8686/v1] [--key KEY]
    python tools/pointing_test.py --picture pointing.png      (only write the test picture)

It asks the model nine times to click a numbered button on a drawn picture (nothing is clicked,
the screen is not captured) and scores the answers on the 0-1000 grid, as pixels and with x and
y swapped, exactly as the button in Settings → Tools does (it uses the same code,
``architect.screen.run_pointing_test``). Prints the result as JSON. Exits 0 when the model passes,
1 when it fails, 2 when the server could not be asked.

Only the standard library and Architect's own modules are used; run it from the source tree.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from architect import screen  # noqa: E402


def make_completer(url: str, key: str = "", timeout: float = 300.0) -> Any:
    """A completer in the shape of the chat engine's: ``(model_id, messages, on_delta, extra)``
    -> {"content", "toolCalls", "stats"}. One plain (not streamed) request per call."""
    endpoint = url.rstrip("/") + "/chat/completions"

    def post(body: dict) -> dict:
        data = json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        request = urllib.request.Request(endpoint, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - an address the user gave
            return json.loads(response.read().decode("utf-8"))

    async def complete(model_id: str, messages: list[dict], on_delta: Any, extra: dict | None = None) -> dict:
        body = {"model": model_id, "messages": messages, "stream": False, **(extra or {})}
        answer = await asyncio.to_thread(post, body)
        choice = (answer.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        calls = [{"id": c.get("id", ""), "name": (c.get("function") or {}).get("name", ""),
                  "arguments": (c.get("function") or {}).get("arguments", "")}
                 for c in message.get("tool_calls") or [] if isinstance(c, dict)]
        usage = answer.get("usage") or {}
        return {"content": message.get("content") or "", "toolCalls": calls,
                "finishReason": choice.get("finish_reason") or "",
                "stats": {"promptTokens": usage.get("prompt_tokens"),
                          "completionTokens": usage.get("completion_tokens")}}

    return complete


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Architect's pointing test against an OpenAI-compatible server.")
    parser.add_argument("--url", default="http://127.0.0.1:8686/v1", help="the server's /v1 address")
    parser.add_argument("--model", default="", help="the model id the server knows")
    parser.add_argument("--key", default="", help="an API key, if the server needs one")
    parser.add_argument("--picture", default="", help="write the test picture to this file and stop")
    args = parser.parse_args(argv)
    if args.picture:
        screen.pointing_picture().save(args.picture)
        print(f"Wrote the test picture to {args.picture}")
        return 0
    if not args.model:
        parser.error("--model is needed (the id the server knows the model by)")
    try:
        result = asyncio.run(screen.run_pointing_test(make_completer(args.url, args.key), args.model))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(json.dumps({"error": f"The server could not be asked: {exc}"}))
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result["verdict"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
