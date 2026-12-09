#!/usr/bin/env python3
"""mockwhisper: a fake whisper.cpp ``whisper-server``, for Architect's tests and UI work.

Usage::

    python tools/mockwhisper.py -m model.bin --host 127.0.0.1 --port 18090 [-ng] [-t N] [--public DIR]

Unknown flags are accepted and ignored. Like whisper-server it answers ``GET /health`` (503
``{"status":"loading model"}`` for ``--load-seconds``, then ``{"status":"ok"}``) and
``POST /inference`` (multipart: ``file`` = a 16 kHz mono 16-bit WAV, plus ``language``,
``prompt``, ``response_format``...), one request at a time.

How it "hears": every loud stretch of audio (a burst of a sine tone, separated by quiet) is one
word, and the tone's pitch says which: 300 Hz + 25 Hz × n is the word ``wN`` (``tone_word``). So a
test can "say" ``w0 w1 w2 ...`` with ``tools/mockwhisper.py``'s ``speech()`` and check that Architect
wrote down every word exactly once, in order, however the audio was cut. Pure silence gives the
classic invented "Thank you." (so a test can see it is never sent or kept).

The answer is whisper-server's ``verbose_json``: ``text``, ``language``, ``detected_language``
("en") and ``segments`` (``start``/``end`` in seconds, ``text``, ``no_speech_prob``), one segment per
word, ``. `` after every fourth word.

``--fail-gpu``: without ``-ng`` print a CUDA out-of-memory line and exit 1 (tests the switch to the
processor). The environment variable ``MOCKWHISPER_LOG`` names a file that gets one JSON line per
request (the fields and the audio length).
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import math
import os
import struct
import sys
import time
import wave

RATE = 16_000
FRAME = 480
BASE_HZ = 300.0
STEP_HZ = 25.0


def tone_word(n: int) -> float:
    return BASE_HZ + STEP_HZ * n


def speech(words: list[int], *, word_s: float = 0.35, gap_s: float = 0.25, pauses: dict[int, float] | None = None,
           amplitude: int = 9000, lead_s: float = 0.3, tail_s: float = 0.4, noise: int = 40) -> bytes:
    """16 kHz mono 16-bit PCM in which every number of ``words`` is one tone burst ("wN").
    ``pauses``: after the word at this position, this many seconds of quiet instead of ``gap_s``."""
    pauses = pauses or {}
    out = bytearray()
    seed = 12345

    def quiet(seconds: float) -> None:
        nonlocal seed
        for _ in range(int(seconds * RATE)):
            seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
            out.extend(struct.pack("<h", (seed % (2 * noise + 1)) - noise if noise else 0))

    quiet(lead_s)
    for i, n in enumerate(words):
        f = tone_word(n)
        count = int(word_s * RATE)
        for k in range(count):
            ramp = min(1.0, k / 160, (count - k) / 160)
            out.extend(struct.pack("<h", int(amplitude * ramp * math.sin(2 * math.pi * f * k / RATE))))
        quiet(pauses.get(i, gap_s) if i < len(words) - 1 else tail_s)
    return bytes(out)


def _samples(pcm: bytes) -> list[int]:
    n = len(pcm) // 2
    return list(struct.unpack(f"<{n}h", pcm[: n * 2]))


def hear(pcm: bytes) -> list[tuple[float, float, int]]:
    """(start s, end s, word number) of every loud stretch."""
    s = _samples(pcm)
    loud = []
    for i in range(0, len(s) - FRAME + 1, FRAME):
        chunk = s[i:i + FRAME]
        loud.append(math.sqrt(sum(x * x for x in chunk) / FRAME) > 1500)
    words = []
    i = 0
    while i < len(loud):
        if not loud[i]:
            i += 1
            continue
        j = i
        while j < len(loud) and loud[j]:
            j += 1
        if j - i >= 3:  # at least 90 ms
            a, b = i * FRAME, j * FRAME
            seg = s[a:b]
            # Sign changes between clearly loud samples only (the quiet edges are noise).
            crossings, sign, first, last = 0, 0, -1, -1
            for k, x in enumerate(seg):
                if abs(x) < 600:
                    continue
                sg = 1 if x > 0 else -1
                if sign and sg != sign:
                    crossings += 1
                    first = k if first < 0 else first
                    last = k
                sign = sg
            span = (last - first) / RATE if last > first else len(seg) / RATE
            hz = (crossings - 1) / 2 / span if crossings > 1 else 0.0
            n = max(0, round((hz - BASE_HZ) / STEP_HZ))
            words.append((a / RATE, b / RATE, n))
        i = j
    return words


def answer(pcm: bytes, language: str) -> dict:
    words = hear(pcm)
    segments = []
    for k, (a, b, n) in enumerate(words):
        text = f" w{n}" + ("." if (k + 1) % 4 == 0 else "")
        segments.append({"id": k, "text": text, "start": round(a, 2), "end": round(b, 2), "tokens": [],
                         "words": [], "temperature": 0.0, "avg_logprob": -0.2, "no_speech_prob": 0.01})
    if not words:
        segments = [{"id": 0, "text": " Thank you.", "start": 0.0, "end": round(len(pcm) / 2 / RATE, 2),
                     "tokens": [], "words": [], "temperature": 0.0, "avg_logprob": -0.9, "no_speech_prob": 0.9}]
    lang = language if language and language != "auto" else "en"
    return {"task": "transcribe", "language": "english" if lang == "en" else lang, "duration": len(pcm) / 2 / RATE,
            "text": "".join(s["text"] for s in segments), "segments": segments, "detected_language": lang,
            "detected_language_probability": 0.99}


def read_wav(data: bytes) -> bytes:
    with wave.open(io.BytesIO(data), "rb") as w:
        if w.getframerate() != RATE or w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise ValueError("expected 16 kHz mono 16-bit")
        return w.readframes(w.getnframes())


async def main(argv: list[str]) -> int:
    from aiohttp import web

    p = argparse.ArgumentParser(prog="whisper-server")
    p.add_argument("-m", "--model", default="models/ggml-base.en.bin")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("-ng", "--no-gpu", action="store_true")
    p.add_argument("--fail-gpu", action="store_true")
    p.add_argument("--load-seconds", type=float, default=0.3)
    p.add_argument("--delay", type=float, default=0.0, help="seconds each inference takes")
    args, _unknown = p.parse_known_args(argv)

    print(f"whisper_init_from_file_with_params_no_state: loading model from '{args.model}'", flush=True)
    if not os.path.isfile(args.model):  # noqa: ASYNC240 - before the server starts
        print("error: failed to initialize whisper context", flush=True)
        return 3
    if args.fail_gpu and not args.no_gpu:
        print("ggml_backend_cuda_buffer_type_alloc_buffer: allocating 900 MiB on device 0: cudaMalloc failed: "
              "out of memory", flush=True)
        return 1
    started = time.monotonic()
    lock = asyncio.Lock()
    log_path = os.environ.get("MOCKWHISPER_LOG", "")

    async def health(_request):
        if time.monotonic() - started < args.load_seconds:
            return web.json_response({"status": "loading model"}, status=503)
        return web.json_response({"status": "ok"})

    async def inference(request):
        async with lock:
            form = await request.post()
            f = form.get("file")
            if f is None:
                return web.json_response({"error": "no 'file' field in the request"}, status=400)
            raw = f.file.read() if hasattr(f, "file") else bytes(f)
            try:
                pcm = read_wav(raw)
            except (ValueError, wave.Error, EOFError):
                return web.json_response({"error": "failed to read audio data"}, status=400)
            if args.delay:
                await asyncio.sleep(args.delay)
            fields = {k: str(v) for k, v in form.items() if k != "file"}
            if log_path:
                with open(log_path, "a", encoding="utf-8") as lf:  # noqa: ASYNC230 - a test log, tiny
                    lf.write(json.dumps({"seconds": len(pcm) / 2 / RATE, "fields": fields, "gpu": not args.no_gpu})
                             + "\n")
            return web.json_response(answer(pcm, fields.get("language", "")))

    app = web.Application(client_max_size=64 * 1024 * 1024)
    app.router.add_get("/health", health)
    app.router.add_post("/inference", inference)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, args.host, args.port)
    await site.start()
    print(f"whisper server listening at http://{args.host}:{args.port}", flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main(sys.argv[1:])))
    except KeyboardInterrupt:
        pass
