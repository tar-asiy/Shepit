#!/usr/bin/env python3
"""
Shepit live demo — bidirectional UK↔DE subtitle pipeline (Phase 3).

Pipeline:
    Mic (PulseAudio source) → ffmpeg (16 kHz mono PCM s16le)
        → fan-out to TWO ElevenLabs Scribe v2 Realtime sessions in parallel:
            • UK session: pinned with language_code=uk
            • DE session: pinned with language_code=de
        → Cyrillic / Latin heuristic per partial AND committed transcript:
            keep only the transcript whose script matches the pinned language
        → DeepL /v2/translate
            • COMMITTED transcripts → full translation (no context needed)
            • PARTIAL transcripts → throttled translation, using last N committed
              source texts as `context` parameter (live captioning quality)
        → broadcast to terminal AND to all connected browser viewers via WS

Why two Scribe sessions: Scribe v2 locks language at session start. Running
two sessions in parallel — one per language — and routing by Cyrillic/Latin
gives reliable bidirectional support on a single mic.

Why partial translation with context: real panel speakers don't pause every
second; waiting for VAD commit means subtitles arrive in long bursts after
each natural pause. Translating partials live with prior-sentence context
gives audiences continuous, high-quality captions.

Requires environment variables:
    ELEVENLABS_API_KEY
    DEEPL_API_KEY              (with `:fx` suffix → Free tier endpoint)

Usage:
    source ~/.env.podcasting
    .venv/bin/python app/live_demo.py
    .venv/bin/python app/live_demo.py --open-viewer
    .venv/bin/python app/live_demo.py --list-devices
    .venv/bin/python app/live_demo.py --no-translate-partials   # commits only
    .venv/bin/python app/live_demo.py --partial-interval 2.0
    .venv/bin/python app/live_demo.py --context-utterances 0    # disable context
    .venv/bin/python app/live_demo.py --no-translate            # ASR only
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import subprocess
import sys
import time
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime

import requests
import websockets
import websockets.asyncio.server

# ─────────────────────────────────────────────────────────────────────────────
# Configuration
# ─────────────────────────────────────────────────────────────────────────────

ELEVENLABS_WS_URL = "wss://api.elevenlabs.io/v1/speech-to-text/realtime"
DEEPL_FREE_URL = "https://api-free.deepl.com/v2/translate"
DEEPL_PRO_URL = "https://api.deepl.com/v2/translate"

SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2  # 16-bit
CHANNELS = 1
CHUNK_MS = 250
CHUNK_BYTES = SAMPLE_RATE * SAMPLE_WIDTH * CHANNELS * CHUNK_MS // 1000  # 8000

# ANSI escape sequences for terminal formatting
DIM = "\033[2m"
BOLD = "\033[1m"
CYAN = "\033[36m"
YELLOW = "\033[33m"
RESET = "\033[0m"


# ─────────────────────────────────────────────────────────────────────────────
# Audio capture (ffmpeg → raw PCM s16le on stdout, fanned out to N queues)
# ─────────────────────────────────────────────────────────────────────────────


def start_ffmpeg(device: str) -> subprocess.Popen:
    cmd = [
        "ffmpeg", "-loglevel", "error",
        "-f", "pulse", "-i", device,
        "-ac", str(CHANNELS), "-ar", str(SAMPLE_RATE),
        "-c:a", "pcm_s16le", "-f", "s16le",
        "pipe:1",
    ]
    return subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0
    )


async def fan_out_audio(
    proc: subprocess.Popen, queues: list[asyncio.Queue], stop: asyncio.Event
) -> None:
    loop = asyncio.get_running_loop()
    try:
        while not stop.is_set():
            data = await loop.run_in_executor(None, proc.stdout.read, CHUNK_BYTES)
            if not data:
                break
            for q in queues:
                try:
                    q.put_nowait(data)
                except asyncio.QueueFull:
                    pass
    finally:
        for q in queues:
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass


# ─────────────────────────────────────────────────────────────────────────────
# WebSocket I/O — one pair of send/receive coroutines per Scribe session
# ─────────────────────────────────────────────────────────────────────────────


async def send_audio(ws, queue: asyncio.Queue, stop: asyncio.Event) -> None:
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


async def receive_session(
    ws, name: str, pinned_lang: str, on_partial, on_committed
) -> None:
    async for raw in ws:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            continue
        kind = msg.get("message_type")
        if kind == "session_started":
            sys.stdout.write(f"{DIM}[{name} session started]{RESET}\n")
            sys.stdout.flush()
        elif kind == "partial_transcript":
            text = (msg.get("text") or "").strip()
            if text:
                on_partial(text, pinned_lang)
        elif kind in ("committed_transcript", "committed_transcript_with_timestamps"):
            text = (msg.get("text") or "").strip()
            if text:
                on_committed(text, name, pinned_lang)
        elif kind in (
            "error", "auth_error", "rate_limited", "quota_exceeded",
            "queue_overflow", "transcriber_error", "input_error",
            "chunk_size_exceeded", "session_time_limit_exceeded",
        ):
            sys.stdout.write(f"\n{YELLOW}[{name} server: {kind}] {raw[:300]}{RESET}\n")
            sys.stdout.flush()


async def run_session(
    name: str, pinned_lang: str, queue: asyncio.Queue, stop: asyncio.Event,
    eleven_key: str, vad_silence: float, on_partial, on_committed,
) -> None:
    qs = (
        "?audio_format=pcm_16000"
        "&commit_strategy=vad"
        f"&vad_silence_threshold_secs={vad_silence}"
        f"&language_code={pinned_lang}"
    )
    url = ELEVENLABS_WS_URL + qs
    async with websockets.connect(
        url, additional_headers={"xi-api-key": eleven_key}, max_size=2**24,
    ) as ws:
        send_task = asyncio.create_task(send_audio(ws, queue, stop))
        recv_task = asyncio.create_task(
            receive_session(ws, name, pinned_lang, on_partial, on_committed)
        )
        try:
            await asyncio.gather(send_task, recv_task)
        finally:
            send_task.cancel()
            recv_task.cancel()


# ─────────────────────────────────────────────────────────────────────────────
# Language heuristic + DeepL translation
# ─────────────────────────────────────────────────────────────────────────────


def detect_script(text: str) -> str:
    """Cyrillic ⇒ uk, otherwise de."""
    cyrillic = sum(1 for c in text if 0x0400 <= ord(c) <= 0x04FF)
    latin = sum(1 for c in text if c.isalpha() and ord(c) < 0x0400)
    return "uk" if cyrillic > latin else "de"


# Common function words for the two languages we care about. Used as a
# semantic signal in mirror-commit dedup: a transcript that has many of its
# expected function words is "real"; a phonetic mis-recognition will not.
COMMON_UK_WORDS = {
    "і", "й", "а", "та", "але", "або", "що", "щоб", "як", "так", "ні", "не", "це",
    "то", "ще", "вже", "є", "був", "була", "було", "були", "буде", "будуть",
    "до", "від", "у", "в", "із", "з", "зі", "за", "на", "над", "під", "при",
    "по", "про", "після", "перед", "без", "для", "крім", "через", "між",
    "я", "ти", "він", "вона", "воно", "ми", "ви", "вони", "мене", "тебе",
    "його", "її", "нас", "вас", "їх", "мій", "твій", "наш", "ваш", "цей",
    "ця", "ці", "той", "та", "ті", "хто", "що", "коли", "де", "куди", "звідки",
    "тут", "там", "тепер", "потім", "тоді", "якщо", "тому", "тому що",
}

COMMON_DE_WORDS = {
    "ich", "du", "er", "sie", "es", "wir", "ihr", "mich", "dich", "uns", "euch",
    "mir", "dir", "ihm", "ihnen", "mein", "dein", "sein", "ihr", "unser",
    "der", "die", "das", "den", "dem", "des", "ein", "eine", "einen", "einer",
    "eines", "einem", "kein", "keine", "keinen",
    "ist", "sind", "war", "waren", "wäre", "sein", "habe", "hat", "hatte",
    "hatten", "wird", "werden", "wurde", "wurden", "würde", "können", "kann",
    "muss", "müssen", "soll", "sollte", "darf", "dürfen", "mag", "möchte",
    "und", "oder", "aber", "doch", "denn", "wenn", "weil", "dass", "ob",
    "als", "wie", "was", "wer", "wo", "warum", "wann", "wohin", "woher",
    "nicht", "auch", "noch", "schon", "nur", "sehr", "mehr", "wieder", "immer",
    "im", "in", "an", "auf", "zu", "mit", "bei", "von", "für", "gegen",
    "ohne", "über", "unter", "vor", "nach", "aus", "durch", "um", "bis",
    "hier", "dort", "da", "dann", "jetzt", "heute", "gestern", "morgen",
    "ja", "nein",
}


def lang_score(text: str, lang: str) -> int:
    """Count how many common function words of the given language appear in text."""
    if not text:
        return 0
    common = COMMON_UK_WORDS if lang == "uk" else COMMON_DE_WORDS
    # Lowercase, strip simple punctuation, split on whitespace
    cleaned = text.lower()
    for ch in '.,!?;:"()[]{}—–-':
        cleaned = cleaned.replace(ch, " ")
    words = cleaned.split()
    return sum(1 for w in words if w in common)


def commit_is_better(
    new_text: str, new_lang: str, old_text: str, old_lang: str,
) -> bool:
    """Return True if `new` is a better transcription than `old`.

    Primary signal: how many common function words of the *pinned* language each
    transcript contains. The session whose pinned language matches the actually
    spoken language will have a higher score because real recognition produces
    real function words; the wrong session produces phonetic gibberish.

    Tie-breaker: longer text wins.
    """
    new_score = lang_score(new_text, new_lang)
    old_score = lang_score(old_text, old_lang)
    if new_score != old_score:
        return new_score > old_score
    return len(new_text) > len(old_text)


def deepl_translate(
    text: str, src: str, tgt: str, api_key: str, url: str,
    context: str | None = None,
) -> str:
    data = {
        "text": text,
        "source_lang": src.upper(),
        "target_lang": tgt.upper(),
    }
    if context:
        data["context"] = context
    resp = requests.post(
        url,
        headers={"Authorization": f"DeepL-Auth-Key {api_key}"},
        data=data,
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["translations"][0]["text"]


async def translate_async(
    text: str, src: str, tgt: str, api_key: str, url: str,
    context: str | None = None,
) -> str:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None, deepl_translate, text, src, tgt, api_key, url, context
    )


# ─────────────────────────────────────────────────────────────────────────────
# Per-direction state
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class DirectionState:
    pinned_lang: str
    last_committed_text: str = ""           # for committed-message dedup
    confirmed_history: list[str] = field(default_factory=list)  # last N source texts
    latest_partial: str = ""                # current live partial source
    translated_partial: str = ""            # last partial we sent to DeepL
    last_translation_at: float = 0.0        # epoch seconds
    # Mirror-commit dedup: a commit is held briefly so the other session
    # can compete; the longer text wins.
    pending_commit_text: str = ""
    pending_commit_task: object = None      # asyncio.Task or None


# ─────────────────────────────────────────────────────────────────────────────
# Viewer broadcast server (WebSocket → browser)
# ─────────────────────────────────────────────────────────────────────────────


viewer_clients: set = set()


async def viewer_handler(ws) -> None:
    viewer_clients.add(ws)
    try:
        await ws.send(json.dumps({"type": "hello"}))
        async for _ in ws:
            pass
    except websockets.exceptions.ConnectionClosed:
        pass
    finally:
        viewer_clients.discard(ws)


async def broadcast_to_viewers(payload: dict) -> None:
    if not viewer_clients:
        return
    data = json.dumps(payload, ensure_ascii=False)
    dead = []
    for client in list(viewer_clients):
        try:
            await client.send(data)
        except Exception:
            dead.append(client)
    for d in dead:
        viewer_clients.discard(d)


# ─────────────────────────────────────────────────────────────────────────────
# Main run loop
# ─────────────────────────────────────────────────────────────────────────────


async def run(
    device: str,
    translate: bool,
    translate_partials: bool,
    vad_silence: float,
    partial_interval: float,
    partial_min_delta: int,
    context_utterances: int,
    commit_debounce: float,
    viewer_port: int,
    open_viewer: bool,
) -> None:
    eleven_key = os.environ.get("ELEVENLABS_API_KEY")
    deepl_key = os.environ.get("DEEPL_API_KEY") if translate else None
    if not eleven_key:
        sys.exit("ERROR: ELEVENLABS_API_KEY not set; run: source ~/.env.podcasting")
    if translate and not deepl_key:
        sys.exit("ERROR: DEEPL_API_KEY not set; run: source ~/.env.podcasting (or use --no-translate)")
    deepl_url = (
        DEEPL_FREE_URL if (deepl_key and deepl_key.endswith(":fx")) else DEEPL_PRO_URL
    )

    viewer_url = f"ws://localhost:{viewer_port}" if viewer_port > 0 else "DISABLED"
    viewer_html_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "viewer", "index.html")
    )

    print(f"{BOLD}Shepit live demo — bidirectional UK↔DE  (Phase 3: live partials){RESET}")
    print(f"Audio source       : {device}")
    print(f"Sessions           : UK + DE (parallel Scribe v2 Realtime)")
    print(f"VAD silence        : {vad_silence}s")
    print(f"DeepL              : {'enabled (' + ('Free' if deepl_url == DEEPL_FREE_URL else 'Pro') + ')' if translate else 'DISABLED'}")
    print(f"Partial translate  : {'ON' if (translate and translate_partials) else 'OFF'}")
    if translate and translate_partials:
        print(f"  • interval       : {partial_interval}s")
        print(f"  • min char delta : {partial_min_delta}")
        print(f"  • context utts   : {context_utterances}")
    print(f"Commit debounce    : {commit_debounce}s (mirror-dedup window; longer wins)")
    print(f"Viewer             : {viewer_url}")
    if viewer_port > 0:
        print(f"Viewer page        : file://{viewer_html_path}")
    print(f"{DIM}Press Ctrl+C to stop. … listening …{RESET}\n")

    proc = start_ffmpeg(device)
    queue_uk: asyncio.Queue = asyncio.Queue(maxsize=64)
    queue_de: asyncio.Queue = asyncio.Queue(maxsize=64)
    stop = asyncio.Event()

    state_uk = DirectionState(pinned_lang="uk")
    state_de = DirectionState(pinned_lang="de")
    states = {"uk": state_uk, "de": state_de}

    n_committed = 0
    n_discarded = 0
    n_partials_translated = 0
    deepl_chars_total = 0
    t_start = time.time()

    def build_context(direction: str) -> str | None:
        if context_utterances <= 0:
            return None
        history = states[direction].confirmed_history[-context_utterances:]
        if not history:
            return None
        joined = " ".join(history)
        return joined[-1000:] if len(joined) > 1000 else joined

    # ─── Partial dispatch (heuristic-filtered) ───
    def on_partial(text: str, pinned_lang: str) -> None:
        if detect_script(text) != pinned_lang:
            return  # wrong-language partial — discarded
        state = states[pinned_lang]
        if text == state.latest_partial:
            return  # no change
        state.latest_partial = text
        # Forward live source text to viewer immediately (no API cost)
        if viewer_port > 0:
            asyncio.create_task(broadcast_to_viewers({
                "type": "partial_source",
                "text": text,
                "src_lang": pinned_lang,
                "tgt_lang": "de" if pinned_lang == "uk" else "uk",
            }))

    # ─── Committed dispatch ───
    def on_committed(text: str, name: str, pinned_lang: str) -> None:
        nonlocal n_committed, n_discarded
        state = states[pinned_lang]
        if text == state.last_committed_text:
            return  # Scribe duplicate (with_timestamps + plain)
        state.last_committed_text = text

        if detect_script(text) != pinned_lang:
            n_discarded += 1
            return

        # Mirror-dedup: compete against the other direction's recently-pending commit
        # Use language-specific common-word counting to identify the "real" transcript;
        # length is only a tie-breaker. This fixes the bias where German phonetic
        # mis-recognitions of Ukrainian speech tend to be longer than the real Ukrainian
        # transcript and would otherwise win the longest-wins rule.
        other_lang = "de" if pinned_lang == "uk" else "uk"
        other_state = states[other_lang]
        if commit_debounce > 0 and other_state.pending_commit_text:
            if commit_is_better(text, pinned_lang,
                                other_state.pending_commit_text, other_lang):
                # We win — cancel the other side
                if other_state.pending_commit_task is not None:
                    try:
                        other_state.pending_commit_task.cancel()
                    except Exception:
                        pass
                other_state.pending_commit_text = ""
                other_state.pending_commit_task = None
            else:
                # Other side wins — drop us
                n_discarded += 1
                return

        n_committed += 1
        ts = datetime.now().strftime("%H:%M:%S")
        src = pinned_lang
        tgt = "de" if src == "uk" else "uk"

        if not translate:
            print(f"{BOLD}[{ts}] {src.upper()}{RESET}\n  {text}\n")
            state.confirmed_history.append(text)
            if len(state.confirmed_history) > max(context_utterances, 5):
                state.confirmed_history.pop(0)
            state.latest_partial = ""
            state.translated_partial = ""
            if viewer_port > 0:
                asyncio.create_task(broadcast_to_viewers({
                    "type": "utterance",
                    "src_text": text,
                    "src_lang": src,
                    "tgt_text": "",
                    "tgt_lang": tgt,
                    "timestamp": ts,
                }))
            return

        # Mark as pending (so the other side knows we're competing) and schedule the
        # delayed broadcast. The broadcast itself waits commit_debounce seconds before
        # actually processing — during that wait, a longer commit from the other side
        # can cancel this task via state.pending_commit_task.cancel().
        state.pending_commit_text = text
        state.pending_commit_task = asyncio.create_task(handle_committed_translation(
            text, src, tgt, ts, state
        ))

    async def handle_committed_translation(
        text: str, src: str, tgt: str, ts: str, state: DirectionState,
    ) -> None:
        nonlocal deepl_chars_total
        # Wait the debounce window — during this sleep, a competing commit from the
        # other direction can cancel this task.
        if commit_debounce > 0:
            try:
                await asyncio.sleep(commit_debounce)
            except asyncio.CancelledError:
                return
        # If we were superseded by a newer commit in the same direction during
        # the debounce, drop ours.
        if state.pending_commit_text != text:
            return
        state.pending_commit_text = ""
        state.pending_commit_task = None

        print(f"{BOLD}[{ts}] {src.upper()} → {tgt.upper()}{RESET}")
        print(f"  {text}")
        try:
            translation = await translate_async(text, src, tgt, deepl_key, deepl_url)
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else "?"
            body = e.response.text[:200] if e.response is not None else ""
            print(f"{YELLOW}  [DeepL HTTP {code}: {body}]{RESET}\n")
            return
        except Exception as e:
            print(f"{YELLOW}  [DeepL error: {e}]{RESET}\n")
            return
        deepl_chars_total += len(text)
        print(f"{CYAN}  {translation}{RESET}\n")

        # Update history (used as context for future partials)
        state.confirmed_history.append(text)
        if len(state.confirmed_history) > max(context_utterances, 5):
            state.confirmed_history.pop(0)

        # Clear live state for this direction now that the commit is in
        state.latest_partial = ""
        state.translated_partial = ""

        if viewer_port > 0:
            await broadcast_to_viewers({
                "type": "utterance",
                "src_text": text,
                "src_lang": src,
                "tgt_text": translation,
                "tgt_lang": tgt,
                "timestamp": ts,
            })

    # ─── Partial translation worker (one per direction) ───
    async def partial_translation_worker(direction: str) -> None:
        nonlocal n_partials_translated, deepl_chars_total
        state = states[direction]
        tgt = "de" if direction == "uk" else "uk"
        while not stop.is_set():
            await asyncio.sleep(0.25)
            if not (translate and translate_partials):
                continue
            text = state.latest_partial
            if not text:
                continue
            now = time.time()
            if now - state.last_translation_at < partial_interval:
                continue
            # Skip if not enough new content since last translated partial
            delta = abs(len(text) - len(state.translated_partial))
            if (
                state.translated_partial
                and text.startswith(state.translated_partial)
                and delta < partial_min_delta
            ):
                continue
            if text == state.translated_partial:
                continue

            ctx = build_context(direction)
            state.last_translation_at = now
            try:
                translation = await translate_async(
                    text, direction, tgt, deepl_key, deepl_url, context=ctx
                )
            except Exception as e:
                # Silent failure for partials — terminal already busy
                if isinstance(e, requests.HTTPError) and e.response is not None and e.response.status_code in (456, 429):
                    print(f"{YELLOW}[partial DeepL: quota/rate limit]{RESET}")
                continue
            n_partials_translated += 1
            deepl_chars_total += len(text) + (len(ctx) if ctx else 0)
            state.translated_partial = text

            if viewer_port > 0:
                await broadcast_to_viewers({
                    "type": "partial_translation",
                    "src_text": text,
                    "tgt_text": translation,
                    "src_lang": direction,
                    "tgt_lang": tgt,
                })

    audio_task = asyncio.create_task(fan_out_audio(proc, [queue_uk, queue_de], stop))
    session_uk_task = asyncio.create_task(
        run_session("UK", "uk", queue_uk, stop, eleven_key, vad_silence,
                    on_partial, on_committed)
    )
    session_de_task = asyncio.create_task(
        run_session("DE", "de", queue_de, stop, eleven_key, vad_silence,
                    on_partial, on_committed)
    )
    worker_uk_task = asyncio.create_task(partial_translation_worker("uk"))
    worker_de_task = asyncio.create_task(partial_translation_worker("de"))

    viewer_server = None
    if viewer_port > 0:
        viewer_server = await websockets.asyncio.server.serve(
            viewer_handler, "localhost", viewer_port
        )
        if open_viewer:
            webbrowser.open(f"file://{viewer_html_path}")

    tasks = [
        audio_task, session_uk_task, session_de_task,
        worker_uk_task, worker_de_task,
    ]

    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        for t in pending:
            t.cancel()
        for t in done:
            exc = t.exception()
            if exc:
                print(f"\n{YELLOW}[task error] {type(exc).__name__}: {exc}{RESET}")
    finally:
        stop.set()
        if viewer_server is not None:
            viewer_server.close()
            try:
                await viewer_server.wait_closed()
            except Exception:
                pass
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        elapsed = time.time() - t_start
        # DeepL Free monthly quota = 500 000 chars
        free_pct = (deepl_chars_total / 500_000) * 100
        print(
            f"\n{DIM}Stopping… {n_committed} committed kept, {n_discarded} discarded, "
            f"{n_partials_translated} partial translations. {elapsed:.0f}s.{RESET}"
        )
        print(
            f"{DIM}DeepL chars used this session: {deepl_chars_total:,} "
            f"(~{free_pct:.2f}% of Free monthly quota){RESET}"
        )


def list_devices() -> None:
    print(f"{BOLD}Available PulseAudio input sources:{RESET}")
    out = subprocess.check_output(["pactl", "list", "sources", "short"], text=True)
    default = subprocess.check_output(["pactl", "get-default-source"], text=True).strip()
    for line in out.splitlines():
        if ".monitor" in line:
            continue
        cols = line.split("\t")
        if len(cols) >= 2 and "input" in cols[1]:
            marker = "  ← default" if cols[1] == default else ""
            print(f"  {cols[1]}{marker}")
    print('\nUse:  --device "<name>"')


def main() -> int:
    p = argparse.ArgumentParser(
        description="Shepit live demo — bidirectional UK↔DE (Phase 3: live partials)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--device",
                   default="alsa_input.usb-Antlion_Audio_Antlion_Wireless_Microphone-00.mono-fallback",
                   help="PulseAudio source name (default: Antlion USB mic)")
    p.add_argument("--list-devices", action="store_true",
                   help="List input sources and exit")
    p.add_argument("--no-translate", action="store_true",
                   help="Skip DeepL entirely (ASR only)")
    p.add_argument("--no-translate-partials", action="store_true",
                   help="Forward live source text to viewer but don't translate partials")
    p.add_argument("--vad-silence", type=float, default=1.0,
                   help="Scribe VAD silence threshold in seconds (default 1.0)")
    p.add_argument("--partial-interval", type=float, default=1.5,
                   help="Min seconds between partial translations per direction (default 1.5)")
    p.add_argument("--partial-min-delta", type=int, default=5,
                   help="Min new chars before re-translating same growing partial (default 5)")
    p.add_argument("--context-utterances", type=int, default=2,
                   help="How many prior committed source texts to use as DeepL context (default 2, 0 disables)")
    p.add_argument("--commit-debounce", type=float, default=0.5,
                   help="Mirror-commit dedup window in seconds — when both sessions commit within this window, the longer text wins (default 0.5, 0 disables)")
    p.add_argument("--viewer-port", type=int, default=9000,
                   help="Browser viewer WebSocket port (0 to disable)")
    p.add_argument("--open-viewer", action="store_true",
                   help="Auto-open the HTML viewer in the default browser at startup")
    args = p.parse_args()

    if args.list_devices:
        list_devices()
        return 0

    try:
        asyncio.run(run(
            device=args.device,
            translate=not args.no_translate,
            translate_partials=not args.no_translate_partials,
            vad_silence=args.vad_silence,
            partial_interval=args.partial_interval,
            partial_min_delta=args.partial_min_delta,
            context_utterances=args.context_utterances,
            commit_debounce=args.commit_debounce,
            viewer_port=args.viewer_port,
            open_viewer=args.open_viewer,
        ))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
