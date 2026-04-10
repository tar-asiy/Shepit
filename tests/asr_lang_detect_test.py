#!/usr/bin/env python3
"""
Test: does ElevenLabs Scribe v2 Realtime correctly detect the spoken language
PER UTTERANCE in a single session with auto-detect, or does it lock to the
first detected language for the whole session?

This is a falsification experiment for "Variant A" of the language-detection
problem in Shepit.

Setup:
  - ONE WebSocket session
  - NO language_code pinning (auto-detect mode)
  - include_language_detection=true
  - include_timestamps=true (to get per-word logprobs and the language_code field)

For each committed transcript, prints:
  - timestamp
  - detected language_code (the field we care about)
  - avg per-word logprob
  - the text

If the detected language_code correctly switches between UK and DE as you
alternate languages while speaking → Variant A works → simplify Shepit to one
session. If it stays stuck on one language → Variant A fails → fall back to
Variant B (dual sessions + logprob dedup).

Usage:
  source ~/.env.podcasting
  .venv/bin/python tests/asr_lang_detect_test.py
  .venv/bin/python tests/asr_lang_detect_test.py --device "alsa_input.usb-..."
  .venv/bin/python tests/asr_lang_detect_test.py --vad-silence 0.8

Then speak short UK/DE replies alternately for ~30 seconds, Ctrl+C to stop.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import subprocess
import sys
from datetime import datetime

import websockets

ELEVENLABS_WS_URL = "wss://api.elevenlabs.io/v1/speech-to-text/realtime"
SAMPLE_RATE = 16000
CHUNK_BYTES = 8000  # 250 ms of 16 kHz mono s16le

DIM = "\033[2m"
BOLD = "\033[1m"
CYAN = "\033[36m"
YELLOW = "\033[33m"
GREEN = "\033[32m"
RESET = "\033[0m"


def start_ffmpeg(device: str) -> subprocess.Popen:
    cmd = [
        "ffmpeg", "-loglevel", "error",
        "-f", "pulse", "-i", device,
        "-ac", "1", "-ar", str(SAMPLE_RATE),
        "-c:a", "pcm_s16le", "-f", "s16le",
        "pipe:1",
    ]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)


async def reader(proc: subprocess.Popen, queue: asyncio.Queue, stop: asyncio.Event):
    loop = asyncio.get_running_loop()
    try:
        while not stop.is_set():
            data = await loop.run_in_executor(None, proc.stdout.read, CHUNK_BYTES)
            if not data:
                break
            await queue.put(data)
    finally:
        await queue.put(None)


async def sender(ws, queue: asyncio.Queue, stop: asyncio.Event):
    while not stop.is_set():
        chunk = await queue.get()
        if chunk is None:
            return
        msg = {
            "message_type": "input_audio_chunk",
            "audio_base_64": base64.b64encode(chunk).decode("ascii"),
            "sample_rate": SAMPLE_RATE,
        }
        try:
            await ws.send(json.dumps(msg))
        except websockets.exceptions.ConnectionClosed:
            return


def avg_logprob(words):
    if not words:
        return None
    lps = [w.get("logprob") for w in words if isinstance(w.get("logprob"), (int, float))]
    if not lps:
        return None
    return sum(lps) / len(lps)


async def receiver(ws, results: list):
    n_partial = 0
    async for raw in ws:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            continue
        kind = msg.get("message_type")
        if kind == "session_started":
            cfg = msg.get("config", {})
            print(f"{DIM}[session started]   "
                  f"language_code={cfg.get('language_code')!r}  "
                  f"detection={cfg.get('include_language_detection')}  "
                  f"timestamps={cfg.get('include_timestamps')}{RESET}")
        elif kind == "partial_transcript":
            n_partial += 1
            if n_partial % 8 == 0:
                text = (msg.get("text") or "").strip()
                if text:
                    print(f"{DIM}  ↳ {text[:80]}{RESET}")
        elif kind == "committed_transcript":
            # Plain commit (no timestamps); we don't expect to use this in this test
            text = (msg.get("text") or "").strip()
            lang = msg.get("language_code")
            ts = datetime.now().strftime("%H:%M:%S")
            line = f"{BOLD}[{ts}] COMMIT-plain{RESET}  lang={lang!r}  text={text!r}"
            print(line)
            results.append({"ts": ts, "kind": "plain", "lang": lang, "text": text})
        elif kind == "committed_transcript_with_timestamps":
            text = (msg.get("text") or "").strip()
            lang = msg.get("language_code")
            words = msg.get("words", [])
            lp = avg_logprob(words)
            ts = datetime.now().strftime("%H:%M:%S")
            lp_str = f"{lp:.3f}" if lp is not None else "n/a"
            color = GREEN if lang and lang.lower().startswith(("uk", "de")) else YELLOW
            print(
                f"{BOLD}[{ts}] COMMIT{RESET}  "
                f"{color}lang={lang!r}{RESET}  "
                f"avg_logprob={lp_str}  "
                f"text={text!r}"
            )
            results.append({
                "ts": ts, "kind": "with_ts", "lang": lang,
                "logprob": lp, "text": text,
            })
        elif kind in (
            "error", "auth_error", "rate_limited", "quota_exceeded",
            "queue_overflow", "transcriber_error", "input_error",
            "chunk_size_exceeded", "session_time_limit_exceeded",
        ):
            print(f"\n{YELLOW}[server: {kind}] {raw[:300]}{RESET}\n")


def summarize(results: list) -> None:
    if not results:
        print(f"\n{YELLOW}No committed transcripts received.{RESET}")
        return
    print()
    print("=" * 78)
    print(f"{BOLD}SUMMARY — {len(results)} committed transcripts{RESET}")
    print("=" * 78)

    by_lang: dict = {}
    for r in results:
        lang = (r.get("lang") or "?").lower()
        by_lang.setdefault(lang, []).append(r)

    print(f"\nDetected languages observed: {', '.join(sorted(by_lang.keys()))}")
    for lang, rs in sorted(by_lang.items()):
        print(f"  {lang!r}: {len(rs)} commits")

    distinct_langs = {l for l in by_lang.keys() if l and l != "?" and l != "none"}
    print()
    if len(distinct_langs) >= 2:
        print(f"{GREEN}{BOLD}✓ VARIANT A WORKS{RESET}")
        print(f"  {GREEN}Scribe v2 detected {len(distinct_langs)} different languages "
              f"across the session — per-utterance auto-detection is real.{RESET}")
        print(f"  {GREEN}Recommendation: rewrite Shepit to use a SINGLE session "
              f"with include_language_detection=true. Discard dual-session architecture.{RESET}")
    elif len(distinct_langs) == 1:
        only = next(iter(distinct_langs))
        print(f"{YELLOW}{BOLD}✗ VARIANT A FAILED{RESET}")
        print(f"  {YELLOW}Scribe v2 locked to language {only!r} for the entire session.{RESET}")
        print(f"  {YELLOW}Recommendation: keep dual-session architecture, "
              f"but switch dedup to logprob-based (Variant B).{RESET}")
    else:
        print(f"{YELLOW}{BOLD}? INCONCLUSIVE — no usable language_code field returned{RESET}")
        print(f"  {YELLOW}Scribe v2 may not actually expose detected language with this flag combo.{RESET}")


async def run(device: str, vad_silence: float):
    eleven_key = os.environ.get("ELEVENLABS_API_KEY")
    if not eleven_key:
        sys.exit("ERROR: ELEVENLABS_API_KEY not set; run: source ~/.env.podcasting")

    qs = (
        "?audio_format=pcm_16000"
        "&commit_strategy=vad"
        f"&vad_silence_threshold_secs={vad_silence}"
        "&include_language_detection=true"
        "&include_timestamps=true"
    )
    url = ELEVENLABS_WS_URL + qs

    print(f"{BOLD}Shepit language-detection probe — single Scribe v2 session{RESET}")
    print(f"Audio source : {device}")
    print(f"WebSocket    : {ELEVENLABS_WS_URL}")
    print(f"Pinned lang  : {DIM}(none — auto-detect){RESET}")
    print(f"Detection    : include_language_detection=true")
    print(f"Timestamps   : include_timestamps=true (for logprob)")
    print(f"VAD silence  : {vad_silence}s")
    print(f"{DIM}Press Ctrl+C to stop. Speak short UK and DE replies alternately.{RESET}\n")

    proc = start_ffmpeg(device)
    queue: asyncio.Queue = asyncio.Queue(maxsize=64)
    stop = asyncio.Event()
    results: list = []

    try:
        async with websockets.connect(
            url, additional_headers={"xi-api-key": eleven_key}, max_size=2**24,
        ) as ws:
            r_task = asyncio.create_task(reader(proc, queue, stop))
            s_task = asyncio.create_task(sender(ws, queue, stop))
            x_task = asyncio.create_task(receiver(ws, results))
            done, pending = await asyncio.wait(
                [r_task, s_task, x_task],
                return_when=asyncio.FIRST_EXCEPTION,
            )
            for t in pending:
                t.cancel()
            for t in done:
                exc = t.exception()
                if exc:
                    print(f"\n{YELLOW}[task error] {type(exc).__name__}: {exc}{RESET}")
    finally:
        stop.set()
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        summarize(results)


def main() -> int:
    p = argparse.ArgumentParser(
        description="ElevenLabs Scribe v2 per-utterance language detection probe",
    )
    p.add_argument(
        "--device",
        default="alsa_input.usb-Antlion_Audio_Antlion_Wireless_Microphone-00.mono-fallback",
        help="PulseAudio source name (default: Antlion USB mic)",
    )
    p.add_argument("--vad-silence", type=float, default=1.0,
                   help="Scribe VAD silence threshold in seconds (default 1.0)")
    args = p.parse_args()

    try:
        asyncio.run(run(args.device, args.vad_silence))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
