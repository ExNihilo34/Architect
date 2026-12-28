#!/usr/bin/env python3
"""mockllama: a fake llama.cpp ``llama-server`` in router mode, for Architect's tests and UI work.

Usage::

    python tools/mockllama.py --models-preset presets.ini --port 18080 --api-key-file key.txt [...]

Unknown flags are accepted and ignored, like a newer llama-server would accept flags this mock
does not know. ``--version``, ``--list-devices`` and ``--help`` print what Architect's engine module
parses. The behaviour mirrors llama-server b12939 started without a model (router mode):

* Auth: ``Authorization: Bearer <key>`` (or ``X-Api-Key``) on every route except ``/health``,
  ``/v1/health`` and ``/``; a wrong key gets llama.cpp's 401 JSON error.
* Models: every section of the preset INI (parsed with llama.cpp's grammar: values end at ``;`` or
  ``#``) is a model with ``source: "preset"``, plus the cache model
  ``ggml-org/tiny-mock-GGUF:Q4_K_M``. ``GET /models`` and ``GET /v1/models`` use the router format;
  ``?reload=1`` re-reads the preset file. Like b12939, a model's source is fixed when it is first
  listed: a section named like a downloaded model merges into it and makes it a "preset" model
  only at startup; a reload applies the section's options but keeps the source, and removing the
  section drops only models that aren't downloaded. ``[*]`` options apply to every model.
* ``POST /models/load`` (400 "model is already running" for a model that is loading, loaded,
  sleeping or still on its way out): the model is "loading" for ~1.2 s (SSE progress 0 -> 1) and
  then "loaded". At ``--models-max`` the router first makes room like llama.cpp's scheduler: it
  stops the least recently used model that is ready (loaded or sleeping), not answering a request
  and not already stopping, and waits until that model's process is gone. When there is no such
  model (every running one is loading, busy or already stopping), the load is refused with
  500 "model limit reached, try again later".
* ``POST /models/unload`` answers at once, but the model keeps its status (and its place under
  ``--models-max``) until its process has exited: ~0.3 s for a loaded model, ~0.05 s for one that
  is still loading, which is force-killed (status "unloaded" with ``exit_code`` 99 and
  ``failed: true`` until it is loaded again). Only then does the "unloaded" event go out.
  ``GET /models?reload=1`` stops running models whose preset options changed and answers once they
  are gone. ``POST /models`` (fake ~2 s download with ``download_progress`` events; the model then
  shows up as a cache model), ``DELETE /models?model=`` (500 for a name the router doesn't list or
  a model that isn't from the cache; a running model is stopped first), ``GET /props``.
* ``--sleep-idle-seconds N``: a loaded model unused for N seconds goes to "sleeping" and wakes on
  the next request.
* ``GET /models/sse``: ``data: {"model":..,"event":..,"data":{..}}`` lines. Status changes use the
  event name ``status_change`` (current llama.cpp; older builds said ``model_status``).
* ``POST /v1/chat/completions`` (stream and non-stream) routes by ``"model"`` and autoloads like
  the router (400 for unknown models). The reply is streamed word by word (~40 words/s) and is
  markdown-rich depending on the prompt; ``reasoning_content`` is streamed first when the request
  text contains "think". The final chunk carries ``timings`` (and a ``usage`` chunk is added when
  ``stream_options.include_usage`` is true). Client disconnects stop the generation.
  ``POST /v1/completions`` is minimal.
* ``GET /props?model=<id>``: ``chat_template_caps``, ``default_generation_settings.n_ctx`` and a
  ``chat_template`` text. Five template texts exist: a Gemma-like one (model ids that contain
  "gemma"), a newer Qwen-like one that writes the tool list before the system text (ids that
  contain "qwen3.5" or "qwen3.6"; with the trained thinking levels for "qwen3.8"), an older
  Qwen-like one (every other id) and that one without its thinking block ("nothink" ids). With
  ``autoload=false`` a model that is not loaded answers 400 "model is not loaded", as llama.cpp
  does; so does one on its way out (an ``autoload=false`` question never loads a model). A
  sleeping model answers without waking up. A model id that contains "notools" reports no
  tool support and ignores ``tools``.
* ``POST /tokenize`` (about one token per four characters; with ``parse_special`` true each control
  string of the model's template is one token, with false it is ordinary text) and
  ``POST /v1/chat/completions/input_tokens`` (the same arithmetic over a chat request, every
  picture at PICTURE_TOKENS). Both wake a sleeping model, like every request that needs the model.
* Tool calls: a chat request with ``tools`` whose ``tool_choice`` is not "none" is scripted by the
  newest text the user typed (see "Tool scripts" below), and a call is streamed exactly like
  llama-server does: the role delta, a delta with ``index``, ``id``, ``type``, ``function.name``
  and the first piece of the arguments, more pieces, a last chunk with
  ``finish_reason: "tool_calls"``, usage, ``[DONE]``. ``max_tokens`` is honoured (a call that
  doesn't fit ends in ``length`` with cut-off arguments).
* Thinking, decided per request in llama.cpp's order: ``chat_template_kwargs.enable_thinking``
  (a value that is not a boolean gets llama.cpp's 400), then ``reasoning_effort`` ("none" or "off"
  switch it off; a level the template rejects gets llama.cpp's 400 text), then the preset option
  ``reasoning`` (on/off), then the word "think" in the prompt as before. Each model has a thinking
  profile (``MockModel.thinking``, else from the id): "none" for ids that contain "nothink" (a
  template without a thinking block; the model never thinks, whatever is asked), "levels" for
  Qwen 3.8 ids (``reasoning_effort_levels`` ``["low", "medium", "xhigh"]`` in ``/props``, rejected
  ``["minimal", "high", "max"]``), "budget" for every other id. A budget
  (``reasoning_budget_tokens``, else ``thinking_budget_tokens``, N >= 0) cuts the thinking after N
  words and adds ``reasoning_budget_message`` to it, as llama.cpp's sampler does
  (``budget_cuts`` in ``/mock/stats``). ``mock:ponder`` in the prompt thinks for PONDER_TOKENS words.
* The request checks of llama-server: 400 for a message that is not from the assistant and has no
  ``content``, for an assistant message without ``content`` and ``tool_calls``, for ``tools``
  together with ``response_format``, ``json_schema`` or ``grammar`` (unless ``tool_choice`` is
  "none"), for a tool that is not a function, for a ``tool_choice`` that names no supplied tool and
  for a last assistant message with tool calls; 500 for assistant ``arguments`` that are a string
  but not JSON and, with the newer Qwen-like template, for a system message that is not the
  first message; ``image_url`` in any role needs a vision model. A last assistant message without
  tool calls is continued like llama-server does (and counted as ``prefills``).

Tool scripts (in the newest user message that does not directly follow a tool result; the mock
counts the tool results after it):

* ``mock:tool <name> <json>``: one call, then (after its result) a text answer that starts with
  "The tool said:" and repeats the beginning of the result.
* ``mock:tool2 ...``: two calls in one turn. ``mock:toolthink ...``: thinking, then the call.
  ``mock:tooltext ...``: a sentence of text, then the call.
* ``mock:toolloop <name> <json>``: a call after every result, forever; ``{n}`` in the JSON is the
  number of the call, so the calls differ.
* ``mock:toolbad <shape> [<name>]``: ``unknown`` (a tool that doesn't exist), ``json`` (arguments
  that are not JSON), ``length`` (arguments cut off, ``finish_reason: "length"``), ``missing``
  (empty arguments), ``growing`` (the name sent twice, the second time longer),
  ``parse-error`` (an error event with llama.cpp's "does not match the expected" text).
* ``mock:toolempty ...``: the call, and after its result one completion with no text and no call
  (once per script text; the next try answers).
* ``mock:toolthinkforever``: only thinking, until ``max_tokens`` (``finish_reason: "length"``).
* ``mock:toolraw ...``: the call written as plain text in ``content``.
* A ``tool_choice`` that names a function (or "required") always gets that call: with the
  script's arguments when the script names the same tool, else with the user's text in every
  required text field.

Test hooks (mock only):

* ``MOCKLLAMA_FAIL_LOAD=<id>[,<id>...]``: loading that model fails (status "unloaded",
  ``failed: true``, ``exit_code: 1``).
* ``MOCKLLAMA_FAIL_DOWNLOAD=<id>[,<id>...]``: downloading that model fails (``download_failed``).
* ``MOCKLLAMA_SPEED=<factor>``: divide every delay by this factor (e.g. 20 for fast tests).
* ``MOCKLLAMA_UNLOAD_SECONDS=<seconds>``: how long a loaded model's process takes to exit after an
  unload (default 0.3, before the speed factor), like a big model freeing its memory.
* ``MOCKLLAMA_EXIT_AFTER=<seconds>``: exit abruptly (code 3) that long after starting, like a crash.
* ``MOCKLLAMA_STATUS_EVENT=<name>``: SSE event name used for status changes.
* ``MOCKLLAMA_CACHE_DIR=<folder>``: remember downloaded and unfinished downloads in
  ``mockllama-cache.json`` there, so a restarted mock lists them again (unfinished ones as
  "incomplete", like llama.cpp after a restart).
* ``MOCKLLAMA_STRICT=1``: refuse command-line flags and preset keys this mock doesn't know (llama.cpp
  b12939 knows them all, but this catches typos and flags Architect should not rely on): the process
  exits with code 1 like llama-server given a bad argument or a bad preset file.
* Prompt keywords: ``mock:long`` (long reply), ``mock:error`` (error event mid-stream),
  ``mock:drop`` (the stream ends without ``[DONE]``).
* ``GET /mock/stats`` (needs the key): counters such as ``chat_cancelled``, ``tool_calls_emitted``,
  ``tool_results_seen``, ``requests_with_tools``, ``tokenize_calls``, ``count_calls``, ``wakes`` and
  ``prefills``, and ``last_request``: the body of the newest chat request (picture data shortened).
* ``POST /mock/sleep`` ``{"model": id}``: put a loaded model to sleep now.
* ``POST /mock/no-count`` (``{"on": false}`` to undo): ``/v1/chat/completions/input_tokens`` answers
  404, like an llama.cpp that is too old to have it.
* ``MOCKLLAMA_ENFORCE_CONTEXT=1``: a chat request whose prompt is larger than the model's context
  size is refused with llama.cpp's ``exceed_context_size_error``.
* ``MockModel.template`` ("gemma", "qwen", "qwen-new", "plain", "qwen-levels" or a whole template
  text), ``MockModel.thinking`` ("none", "budget", "levels") and
  ``MockModel.special_tokens`` (more control strings for ``/tokenize``) can be set by a test.

Importable: ``create_app(preset_path, api_key, models_max) -> aiohttp.web.Application``.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import math
import os
import re
import secrets
import signal
import sys
import time
from dataclasses import dataclass, field
from typing import Any

from aiohttp import web

BUILD_NUMBER = 12939
# What `llama-server --version` prints: llama.cpp's own version, then the build number (the release tag).
VERSION_LINE = f"version: 1.1.1-dev (build {BUILD_NUMBER}, commit mock)"
BUILD_INFO = "b12939-mock"
CACHE_MODEL_ID = "ggml-org/tiny-mock-GGUF:Q4_K_M"
DEFAULT_PORT = 9931
PUBLIC_PATHS = frozenset({"/health", "/v1/health", "/"})
RUNNING = ("loaded", "loading", "sleeping")
EXIT_FORCE_KILLED = 99  # what b12939 reports for a model instance it killed while it was loading
UNLOAD_SECONDS = 0.3  # a loaded model's process exiting after an unload (see MOCKLLAMA_UNLOAD_SECONDS)
KILL_SECONDS = 0.05  # a force-killed (still loading) model's process being noticed as gone
MSG_MODEL_LIMIT = "model limit reached, try again later"
CACHE_FILE = "mockllama-cache.json"
INT_MAX = 2 ** 31 - 1  # llama.cpp reads integer options with std::stoi
PICTURE_TOKENS = 900  # what one picture counts as in a prompt
MESSAGE_TOKENS = 4  # what the template adds around one message
THINK_FOREVER_TOKENS = 400  # "mock:toolthinkforever" without max_tokens
MSG_OUTPUT_MISMATCH = "The model produced output that does not match the expected peg-native format"
MSG_NOT_LOADED = "model is not loaded"

# Chat template texts, as GET /props reports them. They are short imitations that keep what
# Architect reads from a template: the control tags, and where the tool list stands.
TEMPLATE_GEMMA = """{{- bos_token -}}
{%- if tools or messages[0]['role'] in ['system', 'developer'] -%}
    {{- '<|turn>system\n' -}}
    {%- if enable_thinking -%}{{- '<|think|>' -}}{%- endif -%}
    {%- if messages[0]['role'] in ['system', 'developer'] -%}
        {{- messages[0]['content'] | trim -}}
    {%- endif -%}
    {%- if tools -%}
        {%- for tool in tools %}{{- '<|tool>' + (tool | tojson) + '<tool|>' -}}{%- endfor %}
    {%- endif -%}
    {{- '<turn|>\n' -}}
{%- endif -%}
{%- for message in messages -%}
    {{- '<|turn>' + ('model' if message['role'] == 'assistant' else message['role']) + '\n' -}}
    {%- if message['reasoning_content'] -%}{{- '<|channel>thought\n' + message['reasoning_content'] + '<channel|>' -}}{%- endif -%}
    {%- for call in message['tool_calls'] or [] -%}{{- '<|tool_call>call:' + call['function']['name'] + '<tool_call|>' -}}{%- endfor -%}
    {%- if message['role'] == 'tool' -%}{{- '<|tool_response>' + message['content'] + '<tool_response|>' -}}
    {%- else -%}{{- message['content'] | replace('<image>', '<|image|>') -}}{%- endif -%}
    {{- '<turn|>\n' -}}
{%- endfor -%}
{%- if add_generation_prompt -%}{{- '<|turn>model\n' -}}{%- endif -%}
"""
TEMPLATE_QWEN = """{%- if tools %}
    {{- '<|im_start|>system\n' }}
    {%- if messages[0].role == 'system' %}
        {{- messages[0].content + '\n\n' }}
    {%- endif %}
    {{- "# Tools\n\nYou may call one or more functions to assist with the user query.\n\n<tools>" }}
    {%- for tool in tools %}{{- "\n" }}{{- tool | tojson }}{%- endfor %}
    {{- "\n</tools>\n\nFor each function call, return a json object within <tool_call></tool_call> XML tags:\n<tool_call>\n{\"name\": <function-name>, \"arguments\": <args-json-object>}\n</tool_call><|im_end|>\n" }}
{%- else %}
    {%- if messages[0].role == 'system' %}{{- '<|im_start|>system\n' + messages[0].content + '<|im_end|>\n' }}{%- endif %}
{%- endif %}
{%- for message in messages %}
    {%- if message.role == 'tool' %}{{- '<|im_start|>user\n<tool_response>\n' + message.content + '\n</tool_response><|im_end|>\n' }}
    {%- else %}{{- '<|im_start|>' + message.role + '\n' }}
        {%- if message.reasoning_content %}{{- '<think>\n' + message.reasoning_content + '\n</think>\n\n' }}{%- endif %}
        {{- message.content }}{{- '<|im_end|>\n' }}
    {%- endif %}
{%- endfor %}
{%- if add_generation_prompt %}{{- '<|im_start|>assistant\n' }}{%- endif %}
"""
TEMPLATE_QWEN_NEW = """{%- macro render_content(content) %}
    {%- if content is string %}{{- content }}
    {%- else %}{%- for item in content %}
        {%- if 'image' in item %}{{- '<|vision_start|><|image_pad|><|vision_end|>' }}
        {%- elif 'text' in item %}{{- item.text }}{%- endif %}
    {%- endfor %}{%- endif %}
{%- endmacro %}
{%- if tools and tools is iterable and tools is not mapping %}
    {{- '<|im_start|>system\n' }}
    {{- "# Tools\n\nYou have access to the following functions:\n\n<tools>" }}
    {%- for tool in tools %}{{- "\n" }}{{- tool | tojson }}{%- endfor %}
    {{- "\n</tools>\n\nTo call a function, reply with:\n\n<tool_call>\n<function=example_function_name>\n<parameter=example_parameter_1>\nvalue_1\n</parameter>\n</function>\n</tool_call>" }}
    {%- if messages[0].role == 'system' %}{{- '\n\n' + render_content(messages[0].content) | trim }}{%- endif %}
    {{- '<|im_end|>\n' }}
{%- else %}
    {%- if messages[0].role == 'system' %}{{- '<|im_start|>system\n' + render_content(messages[0].content) | trim + '<|im_end|>\n' }}{%- endif %}
{%- endif %}
{%- for message in messages %}
    {%- if message.role == 'system' %}
        {%- if not loop.first %}{{- raise_exception('System message must be at the beginning.') }}{%- endif %}
    {%- elif message.role == 'tool' %}{{- '<|im_start|>user\n<tool_response>\n' + render_content(message.content) + '\n</tool_response><|im_end|>\n' }}
    {%- else %}{{- '<|im_start|>' + message.role + '\n' }}
        {%- if message.reasoning_content %}{{- '<think>\n' + message.reasoning_content + '\n</think>\n\n' }}{%- endif %}
        {{- render_content(message.content) }}{{- '<|im_end|>\n' }}
    {%- endif %}
{%- endfor %}
{%- if add_generation_prompt %}{{- '<|im_start|>assistant\n<think>\n' }}{%- endif %}
"""
# A model that can't think: the older Qwen-like template without its thinking block.
TEMPLATE_PLAIN = TEMPLATE_QWEN.replace(
    "        {%- if message.reasoning_content %}{{- '<think>\n' + message.reasoning_content + '\n</think>\n\n' }}"
    "{%- endif %}\n", "")
# Qwen 3.8: trained thinking levels, which the template writes into the system block.
TEMPLATE_QWEN_LEVELS = TEMPLATE_QWEN_NEW.replace(
    "{%- for message in messages %}",
    "{%- if reasoning_effort is defined and reasoning_effort not in ['low', 'medium', 'xhigh'] %}"
    "{{- raise_exception('Unsupported reasoning effort') }}{%- endif %}\n{%- for message in messages %}", 1)
TEMPLATES = {"gemma": TEMPLATE_GEMMA, "qwen": TEMPLATE_QWEN, "qwen-new": TEMPLATE_QWEN_NEW, "plain": TEMPLATE_PLAIN,
             "qwen-levels": TEMPLATE_QWEN_LEVELS}
# How a model thinks (MockModel.thinking): "none" (can't), "budget" (on/off and a token budget,
# like Gemma 4 and Qwen 3.5/3.6) or "levels" (trained levels too, like Qwen 3.8).
EFFORT_LEVELS = ["low", "medium", "xhigh"]  # what llama.cpp reports for Qwen 3.8's template
EFFORT_REJECTED = ["minimal", "high", "max"]
PONDER_TOKENS = 700  # "mock:ponder": that many words of thinking (more than the Low budget)
_CONTROL_TAG_RE = re.compile(r"<[|/]?[A-Za-z_][A-Za-z0-9_:=-]{0,40}[|]?>")

# MOCKLLAMA_STRICT=1: the command-line flags and preset keys this mock accepts.
STRICT_FLAGS = frozenset({"--models-preset", "--models-max", "--host", "--port", "--api-key", "--api-key-file",
                          "--sleep-idle-seconds", "--version", "--list-devices", "--help", "-h"})
STRICT_KEYS: dict[str, str] = {  # key -> value kind
    "model": "text", "m": "text", "mmproj": "text", "mm": "text", "hf-repo": "text", "hf": "text",
    "alias": "text", "mmproj-auto": "bool", "no-mmproj": "bool", "jinja": "bool", "load-on-startup": "bool",
    "flash-attn": "onoffauto", "fa": "onoffauto", "reasoning": "onoffauto", "fit": "onoffauto",
    "c": "int", "ctx-size": "int", "fit-ctx": "int", "stop-timeout": "int", "top-k": "int",
    "n-gpu-layers": "layers", "ngl": "layers", "gpu-layers": "layers",
    "temp": "float", "top-p": "float", "min-p": "float", "presence-penalty": "float",
}

# ---------------------------------------------------------------------------
# Preset INI, parsed with the grammar of llama.cpp common/preset.cpp
# ---------------------------------------------------------------------------

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]*")
_WS = " \t"


class PresetError(ValueError):
    """The preset file could not be parsed (llama-server refuses to start)."""


def _is_eol(rest: str) -> bool:
    """eol ::= ws comment? (newline / EOF), for the remainder of one line."""
    rest = rest.lstrip(_WS)
    return rest == "" or rest[0] in ";#"


def _ini_value(rest: str) -> str:
    """value ::= (!eol-start .)* where eol-start ::= ws ([;#] / newline / EOF)."""
    i = 0
    while i < len(rest):
        j = i
        while j < len(rest) and rest[j] in _WS:
            j += 1
        if j == len(rest) or rest[j] in ";#":
            break
        i += 1
    return rest[:i]


def parse_ini(text: str) -> dict[str, dict[str, str]]:
    """Parse preset INI text the way llama-server does.

    Keys before the first section belong to section "default". Raises PresetError when a line
    matches none of: header, key = value, comment, blank.
    """
    parsed: dict[str, dict[str, str]] = {}
    section = "default"
    for lineno, line in enumerate(re.split(r"\r\n|\n|\r", text), start=1):
        if line.strip(_WS) == "" or line.lstrip(_WS)[:1] in (";", "#"):
            continue
        if line.startswith("["):
            close = line.find("]")
            if close < 0:
                raise PresetError(f"line {lineno}: missing ']'")
            name = line[1:close].lstrip(_WS)
            if not name or not _is_eol(line[close + 1:]):
                raise PresetError(f"line {lineno}: bad section header")
            section = name
            parsed[section] = {}
            continue
        m = _IDENT.match(line)
        if not m:
            raise PresetError(f"line {lineno}: expected 'key = value'")
        rest = line[m.end():].lstrip(_WS)
        if not rest.startswith("="):
            raise PresetError(f"line {lineno}: expected '=' after '{m.group(0)}'")
        rest = rest[1:].lstrip(_WS)
        value = _ini_value(rest)
        if not _is_eol(rest[len(value):]):
            raise PresetError(f"line {lineno}: unexpected text after the value")
        parsed.setdefault(section, {})[m.group(0)] = value
    return parsed


def canonical_tag(tag: str) -> str:
    """llama.cpp normalises the ':TAG' part of a section name ("ud-q4_k_xl" -> "Q4_K_XL")."""
    m = re.search(r"[-.]([A-Z0-9_]+)$", tag, re.IGNORECASE)
    return (m.group(1) if m else tag).upper()


def canonical_section(name: str) -> str:
    if name in ("*", "default") or ":" not in name:
        return name
    head, _, tag = name.rpartition(":")
    return f"{head}:{canonical_tag(tag)}"


def _strict() -> bool:
    return os.environ.get("MOCKLLAMA_STRICT", "").strip().lower() in ("1", "true", "yes", "on")


def check_strict_options(section: str, opts: dict[str, str]) -> None:
    """MOCKLLAMA_STRICT: raise PresetError for a key or value llama-server would refuse."""
    for key, value in opts.items():
        if key == "version" or key.upper().startswith("LLAMA_ARG_"):
            continue
        kind = STRICT_KEYS.get(key)
        if kind is None:
            raise PresetError(f"[{section}]: unknown option '{key}'")
        v = value.strip().lower()
        ok = True
        if kind == "int" or (kind == "layers" and v not in ("all", "auto")):
            ok = bool(re.fullmatch(r"-?\d{1,10}", v)) and abs(int(v)) <= INT_MAX
        elif kind == "float":
            try:
                float(v)
            except ValueError:
                ok = False
        elif kind == "bool":
            ok = v in ("true", "false", "1", "0", "on", "off", "yes", "no", "enabled", "disabled")
        elif kind == "onoffauto":
            ok = v in ("on", "off", "auto", "1", "0", "true", "false", "enabled", "disabled")
        if not ok:
            raise PresetError(f"[{section}]: invalid value for '{key}': '{value}'")


def _truthy(value: str) -> bool:
    return value.strip().lower() in ("on", "enabled", "true", "1")


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


class ApiError(Exception):
    """Turned into llama.cpp's error JSON by the error middleware."""

    def __init__(self, status: int, message: str, kind: str = ""):
        super().__init__(message)
        self.status = status
        self.message = message
        self.kind = kind or {400: "invalid_request_error", 401: "authentication_error",
                             404: "not_found_error", 503: "unavailable_error"}.get(status, "server_error")


def error_response(status: int, message: str, kind: str = "") -> web.Response:
    err = ApiError(status, message, kind)
    return web.json_response({"error": {"code": err.status, "message": err.message, "type": err.kind}},
                             status=err.status, dumps=_dumps)


def _dumps(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


@dataclass
class MockModel:
    id: str
    source: str  # preset | cache
    path: str = ""
    mmproj: str = ""
    options: dict[str, str] = field(default_factory=dict)
    status: str = "unloaded"  # downloading | incomplete | unloaded | loading | loaded | sleeping
    failed: bool = False
    exit_code: int = 0
    last_used: float = 0.0
    context_length: int = 32768
    vision: bool = False
    load_task: asyncio.Task | None = None
    download_task: asyncio.Task | None = None
    sidecars: list[str] = field(default_factory=list)
    cached: bool = False  # its files are in the download cache (survives losing its preset section)
    stopping: bool = False  # asked to unload; still "running" until its process has exited
    gone: asyncio.Event | None = None  # set when the process of a stopping model has exited
    busy: int = 0  # requests it is answering right now (a busy model is never unloaded to make room)
    template: str = ""  # "gemma" | "qwen" | "qwen-new" | "plain" | "qwen-levels" | a template text; "": by the id
    special_tokens: list[str] = field(default_factory=list)  # control strings besides the template's
    thinking: str = ""  # "none" | "budget" | "levels"; "": chosen by the model id (see thinking_profile)

    @property
    def thinking_profile(self) -> str:
        """How the model thinks: "none" for an id that contains "nothink" (or a template that is
        "plain"), "levels" for Qwen 3.8, else "budget"."""
        if self.thinking in ("none", "budget", "levels"):
            return self.thinking
        low = self.id.lower()
        if "nothink" in low or self.template == "plain":
            return "none"
        return "levels" if re.search(r"qwen-?3\.8", low) else "budget"

    @property
    def tools(self) -> bool:
        """The model's template supports tool calls (not for an id that contains "notools")."""
        return "notools" not in self.id.lower()

    def template_name(self) -> str:
        if self.template in TEMPLATES:
            return self.template
        if self.template:
            return "custom"
        low = self.id.lower()
        if self.thinking_profile == "none":
            return "plain"
        if "gemma" in low:
            return "gemma"
        if self.thinking_profile == "levels":
            return "qwen-levels"
        return "qwen-new" if re.search(r"qwen-?3\.[568]", low) else "qwen"

    def template_text(self) -> str:
        name = self.template_name()
        return self.template if name == "custom" else TEMPLATES[name]

    def control_strings(self) -> list[str]:
        """What this model's tokenizer reads as one control token."""
        found = set(_CONTROL_TAG_RE.findall(self.template_text())) | {s for s in self.special_tokens if s}
        return sorted(found, key=lambda s: (-len(s), s))


def _env_list(name: str) -> set[str]:
    return {x.strip() for x in os.environ.get(name, "").split(",") if x.strip()}


def _env_float(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return v if v > 0 else default


def log_line(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


class MockRouter:
    """In-memory router state plus the aiohttp handlers."""

    def __init__(self, preset_path: str | None, api_keys: list[str], models_max: int, *,
                 speed: float = 1.0, fail_load: set[str] | None = None,
                 fail_download: set[str] | None = None, status_event: str = "status_change",
                 cache_dir: str | None = None, sleep_idle_seconds: float = 0.0, strict: bool = False,
                 unload_seconds: float = UNLOAD_SECONDS):
        self.preset_path = preset_path
        self.unload_seconds = max(0.0, float(unload_seconds))
        self.api_keys = [k for k in api_keys if k]
        self.models_max = max(0, int(models_max))
        self.speed = speed if speed > 0 else 1.0
        self.fail_load = set(fail_load or ())
        self.fail_download = set(fail_download or ())
        self.status_event = status_event
        self.models: dict[str, MockModel] = {}
        self.global_options: dict[str, str] = {}
        self.subscribers: set[asyncio.Queue] = set()
        self.stats: dict[str, int] = {k: 0 for k in (
            "chat_started", "chat_completed", "chat_cancelled", "chat_errors", "loads", "unloads",
            "downloads", "tool_calls_emitted", "tool_results_seen", "requests_with_tools", "tokenize_calls",
            "count_calls", "wakes", "prefills", "budget_cuts")}
        self.last_request: dict[str, Any] | None = None  # the body of the newest chat request
        self.no_count = False  # POST /mock/no-count: the input_tokens route answers 404
        self.enforce_context = os.environ.get("MOCKLLAMA_ENFORCE_CONTEXT", "").strip().lower() in ("1", "true", "yes")
        self._empty_done: set[str] = set()  # "mock:toolempty" scripts that had their empty completion
        self.tasks: set[asyncio.Task] = set()
        self.cache_dir = cache_dir or ""
        self.sleep_idle_seconds = max(0.0, float(sleep_idle_seconds or 0))
        self.strict = strict
        self._apply_presets(self._read_presets(), startup=self._cache_models())

    # -- helpers ------------------------------------------------------------

    def d(self, seconds: float) -> float:
        """A delay scaled by the speed factor."""
        return seconds / self.speed

    def spawn(self, coro: Any) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def notify(self, event: str, model: str, data: dict | None = None) -> None:
        msg: dict[str, Any] = {"model": model, "event": event}
        if data:
            msg["data"] = data
        for q in list(self.subscribers):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                pass

    def notify_status(self, m: MockModel, status: str, **extra: Any) -> None:
        data: dict[str, Any] = {"status": status}
        if status == "unloaded":
            data["exit_code"] = m.exit_code
        data.update(extra)
        self.notify(self.status_event, m.id, data)

    def _read_presets(self) -> dict[str, dict[str, str]]:
        if not self.preset_path:
            return {}
        if not os.path.exists(self.preset_path):
            raise PresetError(f"preset file does not exist: {self.preset_path}")
        try:
            with open(self.preset_path, encoding="utf-8") as f:
                text = f.read()
        except (OSError, UnicodeDecodeError) as e:
            raise PresetError(f"failed to open server preset file: {self.preset_path}") from e
        try:
            return parse_ini(text)
        except PresetError as e:
            raise PresetError(f"failed to parse server config file: {self.preset_path} ({e})") from e

    def _cache_models(self) -> dict[str, MockModel]:
        """The models in the download cache at startup: the built-in one plus those remembered in
        MOCKLLAMA_CACHE_DIR (an unfinished download is listed as "incomplete")."""
        out = {CACHE_MODEL_ID: MockModel(id=CACHE_MODEL_ID, source="cache", context_length=4096, cached=True)}
        saved = self._read_cache_file()
        for mid in saved.get("downloaded", []):
            out[mid] = MockModel(id=mid, source="cache", context_length=8192, cached=True)
        for mid in saved.get("incomplete", []):
            if mid not in out:
                out[mid] = MockModel(id=mid, source="cache", status="incomplete")
        return out

    def _cache_path(self) -> str:
        return os.path.join(self.cache_dir, CACHE_FILE) if self.cache_dir else ""

    def _read_cache_file(self) -> dict[str, list[str]]:
        path = self._cache_path()
        if not path:
            return {}
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {k: [x for x in v if isinstance(x, str)] for k, v in data.items() if isinstance(v, list)}

    def _save_cache_file(self) -> None:
        path = self._cache_path()
        if not path:
            return
        data = {
            "downloaded": [m.id for m in self.models.values() if m.cached and m.id != CACHE_MODEL_ID],
            "incomplete": [m.id for m in self.models.values() if not m.cached and m.source == "cache"
                           and m.status in ("downloading", "incomplete")],
        }
        os.makedirs(self.cache_dir, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)

    def _apply_presets(self, sections: dict[str, dict[str, str]],
                       startup: dict[str, MockModel] | None = None) -> None:
        """Apply the preset file. ``startup`` (the cache models) is given only for the first read:
        sources are decided then and kept by later reloads, like llama.cpp b12939."""
        if self.strict:
            for name, opts in sections.items():
                check_strict_options(name, opts)
        self.global_options = {k: v for k, v in sections.get("*", {}).items() if k != "version"}
        wanted: dict[str, dict[str, str]] = {}
        for raw_name, opts in sections.items():
            opts = {k: v for k, v in opts.items() if k != "version"}
            if raw_name == "*" or (raw_name == "default" and not opts):
                continue
            wanted[canonical_section(raw_name)] = opts
        for mid in [mid for mid, m in self.models.items()
                    if mid not in wanted and (m.source == "preset" or m.options)]:
            m = self.models[mid]
            if m.cached or m.source == "cache":
                # Still downloaded: stays listed (a "preset" one until a restart), without options.
                m.options, m.path, m.mmproj = {}, "", ""
                continue
            self.models.pop(mid)
            if m.load_task:
                m.load_task.cancel()
        cache = dict(startup or {})
        for mid, opts in wanted.items():
            m = self.models.get(mid)
            if m is None:
                m = cache.pop(mid, None)
                if m is not None:
                    m.source = "preset"  # first read: the section merges into the downloaded model
                else:
                    m = MockModel(id=mid, source="preset")
                self.models[mid] = m
            m.options = opts
            m.path = opts.get("model") or opts.get("m") or ""
            m.mmproj = opts.get("mmproj") or opts.get("mm") or ""
            no_mmproj = _truthy(opts.get("no-mmproj", "")) or opts.get("mmproj-auto", "").lower() in ("off", "false", "0")
            if m.source == "preset" and not m.cached:
                m.vision = bool(m.mmproj) and not no_mmproj
            elif no_mmproj:
                m.vision = False
        for mid, m in cache.items():
            self.models.setdefault(mid, m)

    def get_model(self, name: Any) -> MockModel:
        if not isinstance(name, str) or not name:
            raise ApiError(400, "model name is missing from the request")
        m = self.models.get(name) or self.models.get(canonical_section(name))
        if m is None:
            raise ApiError(400, f"model '{name}' not found")
        return m

    def model_json(self, m: MockModel, now: int) -> dict[str, Any]:
        args = ["llama-server"]
        if m.source == "cache":
            args += ["--hf-repo", m.id]
        for k, v in {**self.global_options, **m.options}.items():
            args += [f"-{k}" if len(k) == 1 else f"--{k}", v]
        status: dict[str, Any] = {"value": m.status, "args": args}
        if m.source == "preset":
            lines = [f"[{m.id}]"] + [f"{k} = {v}" for k, v in m.options.items()]
            status["preset"] = "\n".join(lines) + "\n\n"
        if m.failed:
            status["failed"] = True
            status["exit_code"] = m.exit_code
        out: dict[str, Any] = {
            "id": m.id, "aliases": [], "tags": [], "object": "model", "owned_by": "llamacpp",
            "created": now, "status": status,
            "architecture": {"input_modalities": ["text", "image"] if m.vision else ["text"],
                             "output_modalities": ["text"]},
            "source": m.source, "can_remove": m.source == "cache",
        }
        if m.status != "incomplete" and m.context_length > 0:
            out["context_length"] = m.context_length
        if m.sidecars:
            out["sidecars"] = list(m.sidecars)
        return out

    # -- load / unload ------------------------------------------------------

    def start_load(self, m: MockModel) -> asyncio.Task:
        """Start loading ``m`` now, whatever else is running (see load_model for the router's
        own rules)."""
        if m.load_task is not None and not m.load_task.done():
            return m.load_task
        m.status = "loading"
        m.failed = False
        m.exit_code = 0
        self._stopped(m)
        self.stats["loads"] += 1
        log_line(f"srv  load: loading model '{m.id}'")
        m.load_task = self.spawn(self._load(m))
        return m.load_task

    def _at_limit(self, m: MockModel) -> bool:
        if self.models_max <= 0:
            return False
        return sum(1 for x in self.models.values() if x is not m and x.status in RUNNING) >= self.models_max

    async def _make_room(self, m: MockModel) -> None:
        """llama.cpp's make_room(): while the limit is reached, stop the least recently used
        model that is ready, idle and not already stopping, and wait until it is gone."""
        while self._at_limit(m):
            victims = [x for x in self.models.values() if x is not m and x.status in ("loaded", "sleeping")
                       and not x.stopping and x.busy == 0]
            if not victims:
                return  # every running model is busy: load_model() reports the limit
            victim = min(victims, key=lambda x: x.last_used)
            log_line(f"srv  load: limits reached, removing LRU name={victim.id}")
            self.request_stop(victim)
            await self.wait_stopped(victim)

    async def load_model(self, m: MockModel) -> None:
        """llama.cpp's load(): make room, then start the load, or refuse it with
        "model limit reached" when there is still no room."""
        await self._make_room(m)
        if m.status != "unloaded":
            log_line(f"srv  load: model {m.id} is not ready")
            return
        if self._at_limit(m):
            log_line(f"srv  load: {MSG_MODEL_LIMIT}")
            raise ApiError(500, MSG_MODEL_LIMIT)
        self.start_load(m)

    async def _load(self, m: MockModel) -> None:
        stages = ["text_model"] + (["mmproj_model"] if m.vision else [])
        steps = 4
        step_delay = self.d(1.2) / (steps * len(stages))
        try:
            if m.id in self.fail_load:
                for v in (0.0, 0.3):
                    self.notify_status(m, "loading", progress={"stages": stages, "current": stages[0], "value": v})
                    await asyncio.sleep(step_delay)
                log_line(f"srv  load: model '{m.id}' failed to load (mock)")
                m.status, m.failed, m.exit_code = "unloaded", True, 1
                self._stopped(m)
                self.notify_status(m, "unloaded")
                return
            for stage in stages:
                for i in range(steps + 1):
                    self.notify_status(m, "loading", progress={"stages": stages, "current": stage, "value": i / steps})
                    if i < steps:
                        await asyncio.sleep(step_delay)
            m.status = "loaded"
            m.last_used = time.monotonic()
            log_line(f"srv  load: model '{m.id}' loaded")
            self.notify_status(m, "loaded", info={"architecture": {
                "input_modalities": ["text", "image"] if m.vision else ["text"], "output_modalities": ["text"]}})
        except asyncio.CancelledError:
            if m.status == "loading" and not m.stopping:
                m.status, m.exit_code = "unloaded", 0
                self.notify_status(m, "unloaded")
            raise

    def unload_now(self, m: MockModel) -> None:
        """The model's process is gone: report it as unloaded."""
        killed = m.status == "loading"
        if m.load_task is not None and not m.load_task.done():
            m.load_task.cancel()
        log_line(f"srv  unload: unloading model '{m.id}'")
        self.stats["unloads"] += 1
        self._stopped(m)
        if killed:
            # b12939 force-kills an instance that is still loading: it reports a failure until the
            # model is loaded again.
            m.status, m.exit_code, m.failed = "unloaded", EXIT_FORCE_KILLED, True
        else:
            m.status, m.exit_code = "unloaded", 0
        self.notify_status(m, "unloaded")

    def request_stop(self, m: MockModel) -> None:
        """llama.cpp's unload(): ask the model's process to exit. Its status (and its place under
        --models-max) stays as it is until the process is gone; a second request changes nothing."""
        if m.stopping or m.status not in RUNNING:
            return
        m.stopping = True
        m.gone = asyncio.Event()
        log_line(f"srv  unload: stopping model instance name={m.id}")
        self.spawn(self._exit_later(m, m.load_task))

    async def _exit_later(self, m: MockModel, load_task: asyncio.Task | None) -> None:
        if m.status == "loading":
            # Still loading: the process is killed at once (no more progress), and noticed a moment later.
            if load_task is not None and not load_task.done():
                load_task.cancel()
            await asyncio.sleep(self.d(KILL_SECONDS))
        else:
            await asyncio.sleep(self.d(self.unload_seconds))
        if m.stopping and m.status in RUNNING:
            self.unload_now(m)

    async def wait_stopped(self, m: MockModel) -> None:
        """Wait until a model that was asked to stop is gone (returns at once for any other)."""
        gone = m.gone
        if m.stopping and gone is not None:
            await gone.wait()

    @staticmethod
    def _stopped(m: MockModel) -> None:
        m.stopping = False
        gone, m.gone = m.gone, None
        if gone is not None:
            gone.set()

    async def sleep_loop(self) -> None:
        """--sleep-idle-seconds: put models nobody used for that long to sleep."""
        idle = self.sleep_idle_seconds
        while True:
            await asyncio.sleep(min(1.0, idle / 4))
            now = time.monotonic()
            for m in list(self.models.values()):
                if m.status == "loaded" and not m.stopping and m.busy == 0 and now - m.last_used >= idle:
                    log_line(f"srv  sleep: model '{m.id}' is going to sleep")
                    m.status = "sleeping"
                    self.notify_status(m, "sleeping")

    async def ensure_loaded(self, m: MockModel) -> None:
        """What a request for ``m`` waits for: the model being loaded. A model on its way out is
        started again once it is gone; a load that finds no room is tried again for a while (like
        llama.cpp's request queue); a load that fails or is stopped fails the request."""
        if m.status in ("downloading", "incomplete"):
            raise ApiError(400, "model is not loaded")
        deadline = time.monotonic() + self.d(30.0)
        tried = False
        while True:
            await self.wait_stopped(m)
            if m.status == "sleeping":
                m.status = "loaded"
                m.last_used = time.monotonic()
                self.stats["wakes"] += 1
                log_line(f"srv  wake: model '{m.id}' is waking up")
                self.notify_status(m, "loaded")
            if m.status == "loaded":
                break
            if m.status == "unloaded":
                if tried:
                    break  # the load this request waited for failed or was stopped
                try:
                    await self.load_model(m)
                except ApiError:
                    if time.monotonic() >= deadline:
                        raise
                    await asyncio.sleep(0.01)
                continue
            tried = True
            task = m.load_task
            if task is None or task.done():
                await asyncio.sleep(0.005)
                continue
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise
        if m.status != "loaded":
            raise ApiError(500, f"model name={m.id} failed to load")
        m.last_used = time.monotonic()

    # -- downloads ----------------------------------------------------------

    async def _download(self, m: MockModel) -> None:
        repo, _, tag = m.id.partition(":")
        base = repo.split("/")[-1].removesuffix("-GGUF")
        files = {f"https://huggingface.co/{repo}/resolve/main/{base}-{tag or 'Q4_K_M'}.gguf": 48 * 1024 * 1024}
        with_mmproj = "mmproj" in m.sidecars and re.search(r"vision|-vl|gemma", repo, re.IGNORECASE)
        if with_mmproj:
            files[f"https://huggingface.co/{repo}/resolve/main/mmproj-F16.gguf"] = 8 * 1024 * 1024
        progress: dict[str, dict[str, int]] = {}
        steps = 10
        fail = m.id in self.fail_download
        for url, total in files.items():
            for i in range(steps + 1):
                progress[url] = {"done": total * i // steps, "total": total}
                self.notify("download_progress", m.id, {"progress": json.loads(json.dumps(progress))})
                if fail and i == steps // 2:
                    m.status = "incomplete"
                    log_line(f"srv  download: download of '{m.id}' failed (mock)")
                    self.notify("download_failed", m.id)
                    self._save_cache_file()
                    return
                if i < steps:
                    await asyncio.sleep(self.d(2.0) / (steps * len(files)))
        m.status = "unloaded"
        m.vision = bool(with_mmproj)
        m.context_length = 8192
        m.cached = True
        self._save_cache_file()
        log_line(f"srv  download: finished '{m.id}'")
        self.notify("download_finished", m.id)

    # -- HTTP: middleware -----------------------------------------------------

    @web.middleware
    async def middleware(self, request: web.Request, handler: Any) -> web.StreamResponse:
        if self.api_keys and request.path not in PUBLIC_PATHS:
            auth = request.headers.get("Authorization", "")
            token = auth[7:].strip() if auth.startswith("Bearer ") else request.headers.get("X-Api-Key", "")
            if token not in self.api_keys:
                return error_response(401, "Invalid API Key", "authentication_error")
        try:
            return await handler(request)
        except ApiError as e:
            return error_response(e.status, e.message, e.kind)
        except web.HTTPNotFound:
            return error_response(404, "File Not Found", "not_found_error")
        except web.HTTPMethodNotAllowed:
            return error_response(405, "Method Not Allowed", "invalid_request_error")

    async def json_body(self, request: web.Request) -> dict[str, Any]:
        try:
            body = json.loads(await request.text() or "{}")
        except ValueError as e:
            raise ApiError(400, f"invalid JSON body: {e}") from None
        if not isinstance(body, dict):
            raise ApiError(400, "request body must be a JSON object")
        return body

    # -- HTTP: router endpoints ---------------------------------------------------

    async def root(self, request: web.Request) -> web.Response:
        return web.Response(text="<!doctype html><title>Llama Chat (mock)</title><h1>Llama Chat (mock)</h1>",
                            content_type="text/html")

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    async def list_models(self, request: web.Request) -> web.Response:
        if request.query.get("reload"):
            try:
                sections = await asyncio.to_thread(self._read_presets)
            except PresetError as e:
                raise ApiError(500, str(e)) from None
            before = {mid: {**self.global_options, **m.options} for mid, m in self.models.items()
                      if m.status in RUNNING}
            self._apply_presets(sections)
            # Like llama.cpp: a running model whose preset changed is stopped, and the answer waits
            # until it is gone.
            changed = [m for mid, m in self.models.items()
                       if mid in before and m.status in RUNNING and {**self.global_options, **m.options} != before[mid]]
            for m in changed:
                log_line(f"srv  load_models: (reload) unloading model name={m.id} (source updated or removed)")
                self.request_stop(m)
            for m in changed:
                await self.wait_stopped(m)
            self.notify("models_reload", "*")
        now = int(time.time())
        return web.json_response({"data": [self.model_json(m, now) for m in self.models.values()],
                                  "object": "list"}, dumps=_dumps)

    async def load(self, request: web.Request) -> web.Response:
        body = await self.json_body(request)
        m = self.models.get(body.get("model") or "")
        if m is None:
            raise ApiError(404, "model is not found")
        if m.status in RUNNING:
            raise ApiError(400, "model is already running")
        if m.status in ("downloading", "incomplete"):
            raise ApiError(400, "model is not downloaded yet")
        await self.load_model(m)
        return web.json_response({"success": True})

    async def unload(self, request: web.Request) -> web.Response:
        body = await self.json_body(request)
        m = self.models.get(body.get("model") or "")
        if m is None:
            raise ApiError(400, "model is not found")
        if m.status not in RUNNING and m.status != "downloading":
            raise ApiError(400, "model is not running")
        if m.status == "downloading" and m.download_task:
            m.download_task.cancel()
            m.status = "incomplete"
            self.notify("download_failed", m.id, {"stopped": True})
            self._save_cache_file()
        else:
            self.request_stop(m)
        return web.json_response({"success": True})

    async def models_sse(self, request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await resp.prepare(request)
        q: asyncio.Queue = asyncio.Queue(maxsize=10000)
        self.subscribers.add(q)
        try:
            while True:
                msg = await q.get()
                if msg is None:
                    break
                await resp.write(f"data: {_dumps(msg)}\n\n".encode())
        except ConnectionResetError:
            pass
        finally:
            self.subscribers.discard(q)
        return resp

    async def download(self, request: web.Request) -> web.Response:
        body = await self.json_body(request)
        name = body.get("model")
        if not isinstance(name, str) or not name:
            raise ApiError(400, "model must be a non-empty string")
        if not re.fullmatch(r"[\w.\-]+/[\w.\-]+(:[\w.\-]+)?", name):
            raise ApiError(400, f"invalid Hugging Face repo name: '{name}'")
        sidecars = body.get("sidecars") or []
        if not isinstance(sidecars, list) or not all(isinstance(s, str) for s in sidecars):
            raise ApiError(400, "sidecars must be an array of strings")
        m = self.models.get(name)
        if m is not None and m.status not in ("incomplete",):
            if m.status == "downloading":
                raise ApiError(400, "model is already downloading")
            self.notify("download_finished", m.id)
            return web.json_response({"success": True})
        if m is None:
            m = MockModel(id=name, source="cache")
            self.models[name] = m
        m.status = "downloading"
        m.sidecars = list(sidecars)
        self.stats["downloads"] += 1
        log_line(f"srv  download: starting download for model '{name}'")
        self._save_cache_file()  # a download cut short by a restart is "incomplete" afterwards
        m.download_task = self.spawn(self._download(m))
        return web.json_response({"success": True})

    async def delete(self, request: web.Request) -> web.Response:
        name = request.query.get("model", "")
        if not name:
            raise ApiError(400, "model must be a non-empty string")
        m = self.models.get(name)
        if m is None:
            raise ApiError(500, f"model name={name} not found")
        if m.source != "cache":
            raise ApiError(500, f"model name={name} is not removable (not from cache)")
        if m.status == "downloading" and m.download_task:
            m.download_task.cancel()
            self.notify("download_failed", m.id, {"stopped": True})
        elif m.status in RUNNING:
            self.request_stop(m)
            await self.wait_stopped(m)  # like llama.cpp: the files go once the process is gone
        self.models.pop(name, None)
        self._save_cache_file()
        self.notify("model_remove", name)
        return web.json_response({"success": True})

    async def props(self, request: web.Request) -> web.Response:
        name = request.query.get("model")
        if not name:
            return web.json_response({
                "role": "router", "max_instances": self.models_max, "models_autoload": True,
                "model_path": "none", "default_generation_settings": {"params": {}, "n_ctx": 0},
                "build_info": BUILD_INFO})
        m = self.get_model(name)
        if m.status != "sleeping":  # (a sleeping model answers from what it knows, without waking up)
            await self._need_model(request, m)
        tools = m.tools
        levels = m.thinking_profile == "levels"
        return web.json_response({
            "default_generation_settings": {"n_ctx": m.context_length, "params": {"temperature": 0.8}},
            "total_slots": 1, "model_alias": m.id, "model_path": m.path or m.id,
            "modalities": {"vision": m.vision, "video": False, "audio": False},
            "chat_template": m.template_text(),
            "chat_template_caps": {
                "supports_tools": tools, "supports_tool_calls": tools, "supports_tool_responses": tools,
                "supports_parallel_tool_calls": tools, "supports_system_role": True,
                "supports_preserve_reasoning": True, "supports_string_content": True,
                "supports_typed_content": m.template_name() not in ("qwen", "plain"),
                "supports_object_arguments": tools, "supports_reasoning_effort": levels,
                "reasoning_effort_levels": EFFORT_LEVELS if levels else [],
                "reasoning_effort_rejected": EFFORT_REJECTED if levels else []},
            "build_info": BUILD_INFO, "is_sleeping": m.status == "sleeping"}, dumps=_dumps)

    async def _need_model(self, request: web.Request, m: MockModel) -> None:
        """A request that needs ``m``: load it or wake it up, unless the request says
        ``autoload=false``. Then nothing is ever loaded: a model that is not running answers 400
        (as llama.cpp answers), and so does one on its way out, which isn't started again once it
        is gone (ensure_loaded would)."""
        autoload = request.query.get("autoload", "").strip().lower() not in ("false", "0", "no", "off")
        if not autoload and (m.status not in ("loaded", "sleeping") or m.stopping):
            raise ApiError(400, MSG_NOT_LOADED)
        await self.ensure_loaded(m)

    async def tokenize(self, request: web.Request) -> web.Response:
        body = await self.json_body(request)
        m = self.get_model(body.get("model"))
        content = body.get("content")
        if not isinstance(content, str):
            raise ApiError(400, "\"content\" must be a string")
        await self._need_model(request, m)
        self.stats["tokenize_calls"] += 1
        tokens = mock_tokens(content, m.control_strings() if body.get("parse_special", True) else ())
        if body.get("add_special"):
            tokens.insert(0, 1)
        if body.get("with_pieces"):
            return web.json_response({"tokens": [{"id": t, "piece": ""} for t in tokens]})
        return web.json_response({"tokens": tokens})

    async def input_tokens(self, request: web.Request) -> web.Response:
        if self.no_count:
            raise web.HTTPNotFound()
        body = await self.json_body(request)
        m = self.get_model(body.get("model"))
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            raise ApiError(400, "'messages' is required and must be a non-empty array")
        _, _, has_image = _messages_text(messages)
        check_chat_request(body, m, has_image)
        await self._need_model(request, m)
        self.stats["count_calls"] += 1
        return web.json_response({"object": "response.input_tokens", "input_tokens": prompt_tokens(body, m)})

    async def mock_sleep(self, request: web.Request) -> web.Response:
        body = await self.json_body(request)
        m = self.get_model(body.get("model"))
        if m.status != "loaded":
            raise ApiError(400, MSG_NOT_LOADED)
        m.status = "sleeping"
        log_line(f"srv  sleep: model '{m.id}' is going to sleep")
        self.notify_status(m, "sleeping")
        return web.json_response({"success": True})

    async def mock_no_count(self, request: web.Request) -> web.Response:
        body = await self.json_body(request)
        self.no_count = body.get("on") is not False
        return web.json_response({"success": True, "on": self.no_count})

    async def mock_stats(self, request: web.Request) -> web.Response:
        return web.json_response({**self.stats, "last_request": _short_pictures(self.last_request)}, dumps=_dumps)

    # -- HTTP: completions ----------------------------------------------------

    async def chat_completions(self, request: web.Request) -> web.StreamResponse:
        body = await self.json_body(request)
        m = self.get_model(body.get("model"))
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            raise ApiError(400, "'messages' is required and must be a non-empty array")
        all_text, last_user, has_image = _messages_text(messages)
        self.last_request = copy.deepcopy(body)
        check_chat_request(body, m, has_image)
        prompt_n = prompt_tokens(body, m)
        if self.enforce_context and prompt_n > m.context_length > 0:
            raise ApiError(400, f"request ({prompt_n} tokens) exceeds the available context size "
                                f"({m.context_length} tokens), try increasing it", "exceed_context_size_error")
        await self.ensure_loaded(m)
        m.busy += 1  # (a model that is answering is never unloaded to make room for another)
        try:
            return await self._chat(request, m, body, all_text, last_user, prompt_n)
        finally:
            m.busy -= 1

    def _reply(self, m: MockModel, body: dict[str, Any], all_text: str, last_user: str) -> Reply:
        """What the model "writes" for this request."""
        messages = body["messages"]
        tools = body.get("tools") if isinstance(body.get("tools"), list) else []
        decided = thinking_decision(m, body)  # True / False, or None: the prompt decides
        thinking = decided is not False
        if tools:
            self.stats["requests_with_tools"] += 1
        if messages[-1].get("role") == "assistant":
            self.stats["prefills"] += 1
        script, results = _script(messages)
        if results and (messages[-1].get("role") == "tool" or (
                len(messages) > 1 and messages[-2].get("role") == "tool" and messages[-1].get("role") == "user")):
            self.stats["tool_results_seen"] += 1
        reply: Reply | None = None
        if "mock:toolthinkforever" in script.lower() and thinking:
            reply = Reply(reasoning="I need to think about this a little more. " * (THINK_FOREVER_TOKENS // 8),
                          finish="length", endless=True)
        elif tools and m.tools:
            reply = tool_reply(script, results, tools, body.get("tool_choice", "auto"), self._empty_done)
        if reply is None:
            if results:  # after a tool result: say what it said
                reply = Reply(content="The tool said: " + " ".join(results[-1].split())[:200])
            else:
                think = decided if decided is not None else "think" in all_text.lower()
                reasoning, content = compose_reply(last_user, m.id, think=think)
                reply = Reply(reasoning=reasoning, content=content)
            if thinking and "mock:ponder" in script.lower():
                reply.reasoning = PONDER_TEXT
        if not thinking:
            reply.reasoning = ""
        budget = thinking_budget(body)
        if reply.reasoning and budget is not None and m.thinking_profile != "none":
            words = _tokens(reply.reasoning)
            if len(words) > budget:  # llama.cpp's sampler ends the thinking here
                message = body.get("reasoning_budget_message")
                reply.reasoning = "".join(words[:budget]) + (message if isinstance(message, str) else "")
                self.stats["budget_cuts"] += 1
        return reply

    async def _chat(self, request: web.Request, m: MockModel, body: dict[str, Any], all_text: str,
                    last_user: str, prompt_n: int) -> web.StreamResponse:
        reply = self._reply(m, body, all_text, last_user)
        events = reply.events()
        limit = _max_tokens(body)
        if reply.endless and limit is None:
            limit = len(events)
        if body.get("stream"):
            opts = body.get("stream_options")
            include_usage = isinstance(opts, dict) and bool(opts.get("include_usage"))
            return await self._stream_chat(request, m, reply, events, prompt_n, limit, include_usage, last_user)
        await asyncio.sleep(self.d(0.1))
        if reply.error:
            self.stats["chat_errors"] += 1
            raise ApiError(500, reply.error)
        finish = reply.finish or ("tool_calls" if reply.calls else "stop")
        if limit is not None and (limit < len(events) or reply.endless):
            events, finish = events[:limit], "length"
        msg: dict[str, Any] = {"role": "assistant", "content": "".join(t for k, t in events if k == "content")}
        r = "".join(t for k, t in events if k == "reasoning_content")
        if r:
            msg["reasoning_content"] = r
        calls = _assemble_calls([t for k, t in events if k == "tool_calls"])
        if calls:
            msg["tool_calls"] = calls
            self.stats["tool_calls_emitted"] += len(calls)
        self.stats["chat_completed"] += 1
        return web.json_response({
            "choices": [{"finish_reason": finish, "index": 0, "message": msg}],
            "created": int(time.time()), "model": m.id, "system_fingerprint": BUILD_INFO,
            "object": "chat.completion", "usage": _usage(prompt_n, len(events)),
            "id": "chatcmpl-" + secrets.token_hex(8), "timings": _timings(prompt_n, len(events), 100.0),
        }, dumps=_dumps)

    async def _stream_chat(self, request: web.Request, m: MockModel, reply: Reply, events: list[tuple[str, Any]],
                           prompt_n: int, limit: int | None, include_usage: bool, prompt: str) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream",
                                                       "Cache-Control": "no-cache"})
        await resp.prepare(request)
        cid = "chatcmpl-" + secrets.token_hex(12)
        created = int(time.time())

        def chunk(delta: dict[str, Any] | None, finish: str | None = None) -> dict[str, Any]:
            choices = [] if delta is None else [{"finish_reason": finish, "index": 0, "delta": delta}]
            return {"choices": choices, "created": created, "id": cid, "model": m.id,
                    "system_fingerprint": BUILD_INFO, "object": "chat.completion.chunk"}

        async def send(obj: dict[str, Any]) -> None:
            await resp.write(f"data: {_dumps(obj)}\n\n".encode())

        lower = prompt.lower()
        error_at = 3 if "mock:error" in lower else None
        drop_at = 3 if "mock:drop" in lower else None
        self.stats["chat_started"] += 1
        loop = asyncio.get_running_loop()
        try:
            await send(chunk({"role": "assistant", "content": None}))
            await resp.write(b":\n\n")  # keep-alive ping, as llama-server sends while it is busy
            t0 = loop.time()
            n = 0
            finish = reply.finish or ("tool_calls" if reply.calls else "stop")
            for kind, text in events:
                if limit is not None and n >= limit:
                    finish = "length"
                    break
                if error_at is not None and n == error_at:
                    self.stats["chat_errors"] += 1
                    await send({"error": {"code": 500, "type": "server_error",
                                          "message": "Mock failure: the model stopped while writing."}})
                    return resp
                if drop_at is not None and n == drop_at:
                    return resp
                if m.status not in ("loaded", "sleeping"):
                    return resp  # the model was unloaded: its process is gone, the stream just ends
                await asyncio.sleep(self.d(0.025))
                await send(chunk({"tool_calls": [text]} if kind == "tool_calls" else {kind: text}))
                n += 1
            else:
                if reply.endless:
                    finish = "length"
            if reply.error:  # llama.cpp could not read what the model wrote: an error instead of the end
                self.stats["chat_errors"] += 1
                await send({"error": {"code": 500, "type": "server_error", "message": reply.error}})
                return resp
            self.stats["tool_calls_emitted"] += len({t.get("index") for k, t in events[:n] if k == "tool_calls"})
            gen_ms = max(1.0, (loop.time() - t0) * 1000.0)
            m.last_used = time.monotonic()
            last = chunk({}, finish)
            if include_usage:
                await send(last)
                last = chunk(None)
                last["usage"] = _usage(prompt_n, n)
            last["timings"] = _timings(prompt_n, n, gen_ms)
            await send(last)
            await resp.write(b"data: [DONE]\n\n")
            self.stats["chat_completed"] += 1
        except (ConnectionResetError, asyncio.CancelledError):
            self.stats["chat_cancelled"] += 1
            log_line(f"srv  cancel: client disconnected, generation for '{m.id}' stopped")
            raise
        return resp

    async def completions(self, request: web.Request) -> web.StreamResponse:
        body = await self.json_body(request)
        m = self.get_model(body.get("model"))
        prompt = body.get("prompt")
        if not isinstance(prompt, str):
            raise ApiError(400, "'prompt' must be a string")
        await self.ensure_loaded(m)
        _, content = compose_reply(prompt, m.id, think=False)
        tokens = _tokens(content)
        limit = _max_tokens(body)
        if limit is not None:
            tokens = tokens[:limit]
        base = {"created": int(time.time()), "model": m.id, "system_fingerprint": BUILD_INFO,
                "id": "cmpl-" + secrets.token_hex(8)}
        if not body.get("stream"):
            return web.json_response({**base, "object": "text_completion",
                                      "choices": [{"text": "".join(tokens), "index": 0, "logprobs": None,
                                                   "finish_reason": "stop"}],
                                      "usage": _usage(len(prompt.split()), len(tokens))}, dumps=_dumps)
        def event(text: str, finish: str | None) -> bytes:
            obj = {**base, "object": "text_completion",
                   "choices": [{"text": text, "index": 0, "logprobs": None, "finish_reason": finish}]}
            return f"data: {_dumps(obj)}\n\n".encode()

        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        for t in tokens:
            await asyncio.sleep(self.d(0.025))
            await resp.write(event(t, None))
        await resp.write(event("", "stop"))
        await resp.write(b"data: [DONE]\n\n")
        return resp

    async def on_shutdown(self, app: web.Application) -> None:
        for q in list(self.subscribers):
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass
        for task in list(self.tasks):
            task.cancel()


# ---------------------------------------------------------------------------
# Reply text
# ---------------------------------------------------------------------------


def _messages_text(messages: list[Any]) -> tuple[str, str, bool]:
    """(all text, last user text, has image) of OpenAI-style messages."""
    texts: list[str] = []
    last_user = ""
    has_image = False
    for msg in messages:
        if not isinstance(msg, dict):
            raise ApiError(400, "each message must be an object")
        content = msg.get("content")
        parts: list[str] = []
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for p in content:
                if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str):
                    parts.append(p["text"])
                elif isinstance(p, dict) and p.get("type") in ("image_url", "input_image"):
                    has_image = True
        text = "\n".join(parts)
        texts.append(text)
        if msg.get("role") == "user":
            last_user = text
    return "\n".join(texts), last_user, has_image


def _max_tokens(body: dict[str, Any]) -> int | None:
    for key in ("max_tokens", "max_completion_tokens", "n_predict"):
        v = body.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            return v
    return None


def _tokens(text: str) -> list[str]:
    return re.findall(r"\S+\s*|\s+", text)


def _usage(prompt_n: int, completion_n: int) -> dict[str, Any]:
    return {"completion_tokens": completion_n, "prompt_tokens": prompt_n, "total_tokens": prompt_n + completion_n,
            "prompt_tokens_details": {"cached_tokens": 0}}


def _timings(prompt_n: int, predicted_n: int, predicted_ms: float) -> dict[str, Any]:
    prompt_ms = max(1.0, prompt_n * 0.4)
    return {
        "cache_n": 0, "prompt_n": prompt_n, "prompt_ms": prompt_ms,
        "prompt_per_token_ms": prompt_ms / max(1, prompt_n), "prompt_per_second": prompt_n * 1000.0 / prompt_ms,
        "predicted_n": predicted_n, "predicted_ms": predicted_ms,
        "predicted_per_token_ms": predicted_ms / max(1, predicted_n),
        "predicted_per_second": predicted_n * 1000.0 / predicted_ms if predicted_ms > 0 else 0.0,
    }


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------


def mock_tokens(text: str, specials: Any = ()) -> list[int]:
    """Token ids for ``text``: one for every four characters, and one for each of ``specials``
    (control strings; the longest match wins) wherever it stands in the text. With no specials
    a control string is ordinary text, so the two answers differ exactly when the text holds
    one."""
    out: list[int] = []
    specials = [s for s in specials if s]
    pattern = re.compile("|".join(re.escape(s) for s in specials)) if specials else None

    def plain(piece: str) -> None:
        for i in range(0, len(piece), 4):
            out.append(1000 + sum((k + 1) * ord(ch) for k, ch in enumerate(piece[i:i + 4])) % 30000)

    pos = 0
    for found in (pattern.finditer(text) if pattern is not None else ()):
        plain(text[pos:found.start()])
        out.append(100 + specials.index(found.group()))
        pos = found.end()
    plain(text[pos:])
    return out


def prompt_tokens(body: dict[str, Any], m: MockModel) -> int:
    """How many tokens the prompt of a chat request is: MESSAGE_TOKENS per message, the texts
    at four characters a token, PICTURE_TOKENS per picture, and the tool list as JSON."""
    total = 0
    specials = m.control_strings()
    for msg in body.get("messages") or ():
        if not isinstance(msg, dict):
            continue
        total += MESSAGE_TOKENS
        content = msg.get("content")
        if isinstance(content, str):
            total += len(mock_tokens(content, specials))
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                    total += len(mock_tokens(part["text"], specials))
                elif isinstance(part, dict) and part.get("type") in ("image_url", "input_image"):
                    total += PICTURE_TOKENS
        if isinstance(msg.get("reasoning_content"), str):
            total += math.ceil(len(msg["reasoning_content"]) / 4)
        for call in msg.get("tool_calls") or ():
            total += math.ceil(len(_dumps(call)) / 4)
    tools = body.get("tools")
    if isinstance(tools, list) and tools and m.tools:
        total += math.ceil(len(_dumps(tools)) / 4) + 60
    return total


def _short_pictures(value: Any) -> Any:
    """A copy of a request body in which long picture data is shortened (for /mock/stats)."""
    if isinstance(value, dict):
        return {k: _short_pictures(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_short_pictures(v) for v in value]
    if isinstance(value, str) and value.startswith("data:") and len(value) > 80:
        return value[:60] + f"...({len(value)} characters)"
    return value


# ---------------------------------------------------------------------------
# Request checks (what llama-server refuses)
# ---------------------------------------------------------------------------


def check_chat_request(body: dict[str, Any], m: MockModel, has_image: bool) -> None:
    """Raise ApiError for a chat request llama-server would refuse."""
    messages = body["messages"]
    tools = body.get("tools")
    names: list[str] = []
    if tools is not None:
        if not isinstance(tools, list):
            raise ApiError(400, "Expected 'tools' to be an array")
        for tool in tools:
            fn = tool.get("function") if isinstance(tool, dict) else None
            if not isinstance(tool, dict) or tool.get("type") != "function" or not isinstance(fn, dict) \
                    or not isinstance(fn.get("name"), str) or not fn["name"]:
                raise ApiError(400, "Unsupported tool type")
            names.append(fn["name"])
    choice = body.get("tool_choice", "auto")
    if isinstance(choice, dict):
        fn = choice.get("function")
        wanted = fn.get("name") if isinstance(fn, dict) else None
        if choice.get("type") != "function" or names.count(wanted) != 1:
            raise ApiError(400, "Invalid tool_choice: it must name exactly one of the supplied tools")
    elif choice not in ("auto", "none", "required"):
        raise ApiError(400, f"Invalid tool_choice: {choice}")
    if names and choice != "none":
        if body.get("response_format") is not None or body.get("json_schema") is not None:
            raise ApiError(400, "Cannot use response_format or json_schema with tools.")
        if body.get("grammar"):
            raise ApiError(400, "Cannot use custom grammar constraints with tools.")
    strict_system = m.template_name() == "qwen-new"
    for i, msg in enumerate(messages):
        role = msg.get("role")
        if not isinstance(role, str) or not role:
            raise ApiError(400, "Missing 'role' in message")
        calls = msg.get("tool_calls")
        if role != "assistant":
            if msg.get("content") is None:
                raise ApiError(400, "All non-assistant messages must contain 'content'")
        elif msg.get("content") is None and not calls:
            raise ApiError(400, "Expected 'content' or 'tool_calls' in the assistant message")
        if role == "system" and i > 0 and strict_system:
            raise ApiError(500, "System message must be at the beginning.")
        for call in calls if isinstance(calls, list) else ():
            fn = call.get("function") if isinstance(call, dict) else None
            if not isinstance(fn, dict) or not isinstance(fn.get("name"), str) or "arguments" not in fn:
                raise ApiError(400, "Missing tool call name or arguments")
            if isinstance(fn["arguments"], str):
                try:
                    json.loads(fn["arguments"])
                except ValueError:
                    raise ApiError(500, "Failed to parse tool call arguments as JSON") from None
    last = messages[-1]
    if last.get("role") == "assistant":
        if last.get("tool_calls"):
            raise ApiError(400, "Cannot continue an assistant message that contains tool calls.")
        if len(messages) > 1 and messages[-2].get("role") == "assistant":
            raise ApiError(400, "Cannot have 2 or more assistant messages at the end of the list.")
    if has_image and not m.vision:
        raise ApiError(400, "image input is not supported - hint: if this is unexpected, "
                            "you may need to provide the mmproj")


# ---------------------------------------------------------------------------
# Tool calls
# ---------------------------------------------------------------------------


@dataclass
class Reply:
    """What the model "writes" for one request."""

    reasoning: str = ""
    content: str = ""
    calls: list[dict[str, Any]] = field(default_factory=list)  # {"name", "arguments" (text), "growing"}
    finish: str = ""  # "": "tool_calls" with calls, else "stop"
    cut: int = 0  # end with "length" this many pieces before the end of the last call's arguments
    error: str = ""  # an error event takes the place of the end
    endless: bool = False  # ends only at max_tokens

    def events(self) -> list[tuple[str, Any]]:
        """The pieces of the stream: ("reasoning_content" | "content", text) and
        ("tool_calls", one entry of ``delta.tool_calls``)."""
        out: list[tuple[str, Any]] = [("reasoning_content", t) for t in _tokens(self.reasoning)]
        out += [("content", t) for t in _tokens(self.content)]
        for index, call in enumerate(self.calls):
            call_id = "call_" + secrets.token_hex(6)
            pieces = re.findall(r".{1,12}", call["arguments"], re.DOTALL) or [""]
            name = call["name"]
            if call.get("growing") and len(name) > 1:
                # llama.cpp sends the name again, in full, whenever its parser has read more of it.
                out.append(("tool_calls", {"index": index, "id": call_id, "type": "function",
                                           "function": {"name": name[:len(name) // 2], "arguments": ""}}))
                out.append(("tool_calls", {"index": index, "id": call_id, "type": "function",
                                           "function": {"name": name, "arguments": pieces[0]}}))
            else:
                out.append(("tool_calls", {"index": index, "id": call_id, "type": "function",
                                           "function": {"name": name, "arguments": pieces[0]}}))
            out += [("tool_calls", {"index": index, "function": {"arguments": piece}}) for piece in pieces[1:]]
        if self.cut:
            out = out[:max(1, len(out) - self.cut)]
        return out


def _assemble_calls(deltas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``message.tool_calls`` of a reply that is not streamed, from the stream's pieces."""
    calls: dict[int, dict[str, Any]] = {}
    for delta in deltas:
        call = calls.setdefault(delta["index"], {"id": "", "type": "function",
                                                 "function": {"name": "", "arguments": ""}})
        if delta.get("id"):
            call["id"] = delta["id"]
        fn = delta.get("function") or {}
        if fn.get("name"):
            call["function"]["name"] = fn["name"]
        call["function"]["arguments"] += fn.get("arguments") or ""
    return [calls[i] for i in sorted(calls)]


def _script(messages: list[Any]) -> tuple[str, list[str]]:
    """(the newest text the user typed, the texts of the tool results after it). A user
    message that directly follows a tool result is not the user's: it carries a screenshot."""
    at = -1
    for i, msg in enumerate(messages):
        if msg.get("role") == "user" and not (i > 0 and messages[i - 1].get("role") == "tool"):
            at = i
    script = _content_text(messages[at].get("content")) if at >= 0 else ""
    results = [_content_text(msg.get("content")) for msg in messages[at + 1:] if msg.get("role") == "tool"]
    return script, results


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p["text"] for p in content if isinstance(p, dict) and p.get("type") == "text"
                         and isinstance(p.get("text"), str))
    return ""


_DIRECTIVE_RE = re.compile(r"mock:(toolbad|toolloop|toolthink|tooltext|toolempty|toolraw|tool2|tool)\b(?!forever)[ \t]*([^\n]*)")


def _directive(script: str) -> tuple[str, str, str, str]:
    """(kind, tool name, arguments as JSON text, shape) of the script's ``mock:tool...`` line;
    kind "" when it has none."""
    found = _DIRECTIVE_RE.search(script)
    if found is None:
        return "", "", "{}", ""
    kind, rest = found.group(1), found.group(2).strip()
    shape = ""
    if kind == "toolbad":
        shape, _, rest = rest.partition(" ")
        rest = rest.strip()
    name_match = re.match(r"[A-Za-z0-9_]+", rest)
    name = name_match.group() if name_match else ""
    rest = rest[len(name):].strip()
    arguments = "{}"
    if rest.startswith("{"):
        try:
            _, end = json.JSONDecoder().raw_decode(rest)
            arguments = rest[:end]
        except ValueError:
            arguments = rest
    return kind, name, arguments, shape


def _filled_arguments(tool: dict[str, Any], text: str) -> str:
    """Arguments for a call nobody scripted: the user's text in every required text field."""
    params = tool["function"].get("parameters")
    params = params if isinstance(params, dict) else {}
    props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
    plain = " ".join(re.sub(r"mock:\S+", "", text).split())[:200] or "test"
    args: dict[str, Any] = {}
    for key in params.get("required") or ():
        prop = props.get(key) if isinstance(props.get(key), dict) else {}
        if isinstance(prop.get("enum"), list) and prop["enum"]:
            args[key] = prop["enum"][0]
        elif prop.get("type") in ("integer", "number"):
            args[key] = 1
        elif prop.get("type") == "boolean":
            args[key] = True
        else:
            args[key] = plain
    return _dumps(args)


def tool_reply(script: str, results: list[str], tools: list[dict[str, Any]], choice: Any,
               empty_done: set[str]) -> Reply | None:
    """The reply to a request that offers tools, or None for an ordinary text reply."""
    kind, name, arguments, shape = _directive(script)
    by_name = {t["function"]["name"]: t for t in tools}
    first = tools[0]["function"]["name"]
    forced = ""
    if isinstance(choice, dict):
        forced = choice["function"]["name"]
    elif choice == "required":
        forced = name if name in by_name else first
    if choice == "none":
        return None
    if forced:  # a forced call is always made
        if name != forced or kind in ("", "toolbad"):
            arguments = _filled_arguments(by_name[forced], script)
        return Reply(calls=[{"name": forced, "arguments": arguments}])
    if not kind:
        return None
    name = name or first
    call = {"name": name, "arguments": arguments}
    if kind == "toolloop":
        return Reply(calls=[{"name": name, "arguments": arguments.replace("{n}", str(len(results) + 1))}])
    if results:  # the call was made and answered
        if kind == "toolempty" and script not in empty_done:
            empty_done.add(script)
            return Reply()
        return None
    if kind == "tool2":
        return Reply(calls=[call, dict(call)])
    if kind == "toolthink":
        return Reply(reasoning="The user wants something I should look up. I will use a tool for it.", calls=[call])
    if kind == "tooltext":
        return Reply(content="Let me look that up.", calls=[call])
    if kind == "toolraw":
        return Reply(content="<tool_call>\n" + _dumps({"name": name, "arguments": json.loads(arguments)
                                                        if _is_json(arguments) else {}}) + "\n</tool_call>")
    if kind == "toolbad":
        if shape == "unknown":
            return Reply(calls=[{"name": "no_such_tool", "arguments": "{}"}])
        if shape == "json":
            return Reply(calls=[{"name": name, "arguments": '{"query": "half an answer'}])
        if shape == "length":
            return Reply(calls=[{"name": name, "arguments": '{"query": "this call is cut off before it ends"}'}],
                         finish="length", cut=2)
        if shape == "missing":
            return Reply(calls=[{"name": name, "arguments": "{}"}])
        if shape == "growing":
            return Reply(calls=[{"name": name, "arguments": arguments, "growing": True}])
        if shape == "parse-error":
            return Reply(content="", calls=[], error=MSG_OUTPUT_MISMATCH)
        return None
    return Reply(calls=[call])


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


PONDER_TEXT = " ".join(f"Step {n}: let me look at this from another side." for n in range(1, PONDER_TOKENS // 9 + 1))


def thinking_decision(m: MockModel, body: dict[str, Any]) -> bool | None:
    """Whether the model thinks for this request, in llama.cpp's order: the request's
    ``chat_template_kwargs.enable_thinking`` (anything but a boolean is a 400), then
    ``reasoning_effort`` ("none"/"off": no; a level the template rejects: 400 with llama.cpp's
    text), then the preset option ``reasoning``; None when nothing decides (then the word
    "think" in the prompt does). A model that can't think never does."""
    kwargs = body.get("chat_template_kwargs")
    flag = kwargs.get("enable_thinking") if isinstance(kwargs, dict) else None
    if flag is not None and not isinstance(flag, bool):
        raise ApiError(400, f'invalid type for "enable_thinking" (expected boolean, got {_json_type(flag)})')
    effort = body.get("reasoning_effort")
    if m.thinking_profile == "levels" and isinstance(effort, str) and effort not in ("none", "off") \
            and effort not in EFFORT_LEVELS:
        raise ApiError(400, f'reasoning_effort "{effort}" is not supported by the chat template, '
                            f'supported levels: {", ".join(EFFORT_LEVELS)}')
    if m.thinking_profile == "none":
        return False
    if isinstance(flag, bool):
        return flag
    if effort in ("none", "off"):
        return False
    preset = str(m.options.get("reasoning", "")).strip().lower()
    if preset in ("on", "off"):
        return preset == "on"
    return None


def thinking_budget(body: dict[str, Any]) -> int | None:
    """The request's thinking budget in tokens (``reasoning_budget_tokens``, else the older name
    ``thinking_budget_tokens``); None for none or -1 (unrestricted)."""
    for key in ("reasoning_budget_tokens", "thinking_budget_tokens"):
        value = body.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return None


def _json_type(value: Any) -> str:
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "null"


def compose_reply(prompt: str, model_id: str, *, think: bool) -> tuple[str, str]:
    """(reasoning, content) for a prompt; markdown blocks depend on keywords in the prompt."""
    words = re.sub(r"[#*`|>\[\]_]", "", prompt).split()
    topic = " ".join(words[:8]) or "Hello"
    if len(words) > 8:
        topic += "..."
    p = prompt.lower()
    parts = [f"## {topic}", "",
             f"This reply comes from **{model_id}** on a mock llama.cpp server. It is streamed word by word "
             "so you can watch the chat render it.", ""]
    if "list" in p or not ("code" in p or "table" in p):
        parts += ["Things worth knowing:", "", "- Replies arrive as a stream of small pieces.",
                  "- *Markdown* is rendered while it arrives.", "- `Inline code` works too.", ""]
    if "code" in p:
        parts += ["```python", "def greet(name: str) -> str:", '    return f"Hello, {name}!"', "",
                  'print(greet("Neo"))', "```", ""]
    if "table" in p:
        parts += ["| Model | Speed | Notes |", "| --- | ---: | --- |", "| tiny-mock | 40 words/s | always there |",
                  f"| {model_id} | fast | this one |", ""]
    if "mock:long" in p:
        para = ("The quick brown fox jumps over the lazy dog while the mock server keeps writing, one word at a "
                "time, so that long replies, scrolling and the stop button can all be tested properly.")
        parts += [para, ""] * 15
    parts.append("Is there anything else you would like to know?")
    reasoning = ""
    if think:
        reasoning = (f'The user wrote about "{topic}". I should answer clearly and keep it short. '
                     "A heading first, then a short paragraph, then the details in markdown.")
    return reasoning, "\n".join(parts)


# ---------------------------------------------------------------------------
# App + command line
# ---------------------------------------------------------------------------

ROUTER_KEY = web.AppKey("router", MockRouter)  # app[ROUTER_KEY] is the MockRouter (state + counters)


def create_app(preset_path: str | None, api_key: str | list[str] | None, models_max: int = 4, *,
               speed: float | None = None, fail_load: set[str] | None = None,
               fail_download: set[str] | None = None, status_event: str | None = None,
               cache_dir: str | None = None, sleep_idle_seconds: float = 0.0,
               strict: bool | None = None, unload_seconds: float | None = None) -> web.Application:
    """Build the mock router app. Options default to the MOCKLLAMA_* environment variables.

    Raises PresetError if the preset file is missing or unreadable (llama-server would exit).
    """
    keys = [api_key] if isinstance(api_key, str) else list(api_key or [])
    router = MockRouter(
        preset_path, keys, models_max,
        speed=speed if speed is not None else _env_float("MOCKLLAMA_SPEED", 1.0),
        fail_load=fail_load if fail_load is not None else _env_list("MOCKLLAMA_FAIL_LOAD"),
        fail_download=fail_download if fail_download is not None else _env_list("MOCKLLAMA_FAIL_DOWNLOAD"),
        status_event=status_event or os.environ.get("MOCKLLAMA_STATUS_EVENT") or "status_change",
        cache_dir=cache_dir if cache_dir is not None else os.environ.get("MOCKLLAMA_CACHE_DIR", ""),
        sleep_idle_seconds=sleep_idle_seconds, strict=_strict() if strict is None else strict,
        unload_seconds=(unload_seconds if unload_seconds is not None
                        else _env_float("MOCKLLAMA_UNLOAD_SECONDS", UNLOAD_SECONDS)))
    app = web.Application(middlewares=[router.middleware])
    app[ROUTER_KEY] = router
    app.on_shutdown.append(router.on_shutdown)
    if router.sleep_idle_seconds > 0:
        async def start_sleeping(_app: web.Application) -> None:
            router.spawn(router.sleep_loop())
        app.on_startup.append(start_sleeping)
    r = app.router
    r.add_get("/", router.root)
    r.add_get("/health", router.health)
    r.add_get("/v1/health", router.health)
    r.add_get("/models", router.list_models)
    r.add_get("/v1/models", router.list_models)
    r.add_post("/models/load", router.load)
    r.add_post("/models/unload", router.unload)
    r.add_get("/models/sse", router.models_sse)
    r.add_post("/models", router.download)
    r.add_delete("/models", router.delete)
    r.add_get("/props", router.props)
    r.add_post("/tokenize", router.tokenize)
    r.add_post("/v1/chat/completions/input_tokens", router.input_tokens)
    r.add_post("/v1/chat/completions", router.chat_completions)
    r.add_post("/chat/completions", router.chat_completions)
    r.add_post("/v1/completions", router.completions)
    r.add_get("/mock/stats", router.mock_stats)
    r.add_post("/mock/sleep", router.mock_sleep)
    r.add_post("/mock/no-count", router.mock_no_count)
    return app


def _read_key_file(path: str) -> list[str]:
    """One key per line; empty lines and lines starting with '#' are skipped (like llama-server)."""
    with open(path, encoding="utf-8") as f:
        return [line.rstrip("\r\n") for line in f if line.rstrip("\r\n") and not line.startswith("#")]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="llama-server", description="Mock llama.cpp server (router mode).")
    p.add_argument("--models-preset", metavar="PATH", help="path to the INI file with model presets")
    p.add_argument("--models-max", type=int, default=4, metavar="N",
                   help="maximum number of models loaded at once (0 = unlimited)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--api-key", default="", help="comma-separated API keys")
    p.add_argument("--api-key-file", metavar="FNAME", help="file with API keys, one per line")
    p.add_argument("--sleep-idle-seconds", type=int, default=-1, metavar="N",
                   help="put a model to sleep after N seconds without requests (-1 = never)")
    p.add_argument("--version", action="store_true", help="show version and build info")
    p.add_argument("--list-devices", action="store_true", help="print a list of available devices")
    return p


async def _serve(app: web.Application, host: str, port: int) -> int:
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    try:
        await site.start()
    except OSError as e:
        log_line(f"srv    start: couldn't bind HTTP server socket, hostname: {host}, port: {port} ({e})")
        await runner.cleanup()
        return 1
    log_line(f"main: server is listening on http://{host}:{port} - starting the main loop")
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError, ValueError):
            pass
    exit_after = _env_float("MOCKLLAMA_EXIT_AFTER", 0.0)
    if exit_after > 0:
        def crash() -> None:
            log_line("mock: simulated crash")
            os._exit(3)
        loop.call_later(exit_after, crash)
    try:
        await stop.wait()
    finally:
        log_line("srv  operator(): shutting down")
        await runner.cleanup()
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    strict = _strict()
    if strict:
        for a in argv:
            flag = a.split("=", 1)[0]
            if flag.startswith("-") and not re.fullmatch(r"-\d+", flag) and flag not in STRICT_FLAGS:
                log_line(f"error: invalid argument: {flag}")
                return 1
    try:
        args, _unknown = build_parser().parse_known_args(argv)
    except SystemExit as e:  # --help, or a bad value such as a number too big for llama.cpp
        return e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    if strict and not (-1 <= args.sleep_idle_seconds <= INT_MAX):
        log_line(f"error: invalid argument: --sleep-idle-seconds {args.sleep_idle_seconds}")
        return 1
    if args.version:
        print(VERSION_LINE)
        print("built with mock for Python")
        return 0
    if args.list_devices:
        print("Available devices:\n  CPU: Mock CPU (16384 MiB, 8192 MiB free)")
        return 0
    log_line(f"build_info: b{BUILD_NUMBER}-mock, with Python {sys.version.split()[0]}")
    keys = [k for k in args.api_key.split(",") if k]
    if args.api_key_file:
        try:
            keys += _read_key_file(args.api_key_file)
        except OSError:
            log_line(f"error: failed to open file '{args.api_key_file}'")
            return 1
    try:
        app = create_app(args.models_preset, keys, args.models_max,
                         sleep_idle_seconds=max(0, args.sleep_idle_seconds), strict=strict)
    except PresetError as e:
        log_line(f"error: {e}")
        return 1
    n = sum(1 for m in app[ROUTER_KEY].models.values() if m.source == "preset")
    log_line(f"srv  load_models: loaded {n} presets, models_max = {args.models_max}")
    host = args.host.split(",")[0].strip() or "127.0.0.1"
    try:
        return asyncio.run(_serve(app, host, args.port))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
