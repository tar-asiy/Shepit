#!/usr/bin/env python3
"""
asr_compare.py — Compare ASR engines on a single audio sample.

Compares (side-by-side, raw transcripts):
  1. faster-whisper large-v3-turbo (local CPU, INT8)
  2. ElevenLabs Scribe v2 (cloud REST API)

Reads ELEVENLABS_API_KEY from the environment. Source the key file first:
    source ~/.env.podcasting

USAGE
-----

Direct file:
    python tests/asr_compare.py path/to/sample.wav

Download from YouTube and trim:
    python tests/asr_compare.py --download "https://www.youtube.com/watch?v=..." \\
        --start 60 --duration 30 -l uk

Force language hint (improves accuracy and speed):
    python tests/asr_compare.py sample.wav -l uk

Try a different ElevenLabs model if scribe_v2 fails:
    python tests/asr_compare.py sample.wav --scribe-model scribe_v1
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

ELEVENLABS_STT_URL = "https://api.elevenlabs.io/v1/speech-to-text"
DEFAULT_SCRIBE_MODEL = "scribe_v2"
DEFAULT_WHISPER_MODEL = "large-v3-turbo"
DEFAULT_THREADS = 8


# ─────────────────────────────────────────────────────────────────────────────
# Audio preparation
# ─────────────────────────────────────────────────────────────────────────────


def run(cmd: list[str], *, capture: bool = True) -> subprocess.CompletedProcess:
    """Run a subprocess and raise with a helpful message on failure."""
    result = subprocess.run(cmd, capture_output=capture, text=True)
    if result.returncode != 0:
        sys.stderr.write(f"Command failed: {' '.join(cmd)}\n")
        if result.stderr:
            sys.stderr.write(result.stderr)
        raise subprocess.CalledProcessError(result.returncode, cmd)
    return result


def download_youtube_audio(url: str, dest: Path) -> Path:
    """Download bestaudio from YouTube to a wav file using yt-dlp + ffmpeg."""
    print(f"  Downloading audio from {url}")
    out_template = str(dest.with_suffix(".%(ext)s"))
    run([
        "yt-dlp",
        "--quiet",
        "--no-warnings",
        "--format", "bestaudio/best",
        "--extract-audio",
        "--audio-format", "wav",
        "--audio-quality", "0",
        "-o", out_template,
        url,
    ], capture=False)
    # yt-dlp writes to dest.wav
    wav_path = dest.with_suffix(".wav")
    if not wav_path.exists():
        # Fallback: yt-dlp may have written to dest.with_suffix(".wav.wav") etc.
        candidates = list(dest.parent.glob(f"{dest.stem}.*"))
        if not candidates:
            raise RuntimeError(f"yt-dlp did not produce a file at {wav_path}")
        wav_path = candidates[0]
    return wav_path


def normalize_audio(src: Path, dst: Path, *, start: float | None, duration: float | None) -> Path:
    """Normalize to 16kHz mono PCM WAV, optionally trimming."""
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    if start is not None:
        cmd += ["-ss", str(start)]
    cmd += ["-i", str(src)]
    if duration is not None:
        cmd += ["-t", str(duration)]
    cmd += ["-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(dst)]
    run(cmd)
    return dst


def audio_info(path: Path) -> tuple[float, int, int]:
    """Return (duration_seconds, sample_rate, channels) via ffprobe."""
    out = run([
        "ffprobe", "-v", "error",
        "-select_streams", "a:0",
        "-show_entries", "stream=sample_rate,channels:format=duration",
        "-of", "default=nokey=1:noprint_wrappers=1",
        str(path),
    ]).stdout.strip().split("\n")
    sr = int(out[0])
    ch = int(out[1])
    dur = float(out[2])
    return dur, sr, ch


# ─────────────────────────────────────────────────────────────────────────────
# Engine 1: faster-whisper local
# ─────────────────────────────────────────────────────────────────────────────


def transcribe_faster_whisper(audio: Path, *, model_size: str, language: str | None, threads: int):
    print(f"\n[1/2] faster-whisper {model_size}  (local, CPU, INT8, {threads} threads)")
    print("─" * 78)

    from faster_whisper import WhisperModel

    print("  Loading model... (first run downloads ~1.6 GB)")
    t0 = time.perf_counter()
    model = WhisperModel(model_size, device="cpu", compute_type="int8", cpu_threads=threads)
    t_load = time.perf_counter() - t0
    print(f"  Loaded in {t_load:.1f}s")

    print("  Transcribing...")
    t0 = time.perf_counter()
    segments, info = model.transcribe(
        str(audio),
        language=language,
        beam_size=5,
        vad_filter=False,
        condition_on_previous_text=False,
    )
    text_parts = [seg.text for seg in segments]
    t_xc = time.perf_counter() - t0
    text = "".join(text_parts).strip()

    audio_dur, _, _ = audio_info(audio)
    rtfx = audio_dur / t_xc if t_xc > 0 else 0.0
    print(f"  Transcribed in {t_xc:.2f}s   (RTFx ≈ {rtfx:.2f}× — values >1 mean faster than real-time)")
    print(f"  Detected language: {info.language} (probability {info.language_probability:.2f})")
    print("\n  Transcript:")
    print(f"  > {text}")

    return {
        "engine": "faster-whisper " + model_size,
        "text": text,
        "language": info.language,
        "load_seconds": t_load,
        "transcribe_seconds": t_xc,
        "rtfx": rtfx,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Engine 2: ElevenLabs Scribe (REST)
# ─────────────────────────────────────────────────────────────────────────────


def transcribe_elevenlabs(audio: Path, *, model_id: str, language: str | None, api_key: str):
    print(f"\n[2/2] ElevenLabs {model_id}  (cloud REST API)")
    print("─" * 78)

    size_kb = audio.stat().st_size / 1024
    print(f"  Uploading {size_kb:.0f} KB to {ELEVENLABS_STT_URL} ...")

    data: dict[str, str] = {"model_id": model_id}
    if language:
        data["language_code"] = language

    t0 = time.perf_counter()
    with audio.open("rb") as f:
        files = {"file": (audio.name, f, "audio/wav")}
        try:
            resp = requests.post(
                ELEVENLABS_STT_URL,
                headers={"xi-api-key": api_key},
                data=data,
                files=files,
                timeout=120,
            )
        except requests.RequestException as e:
            print(f"  NETWORK ERROR: {e}")
            return None
    elapsed = time.perf_counter() - t0

    if resp.status_code != 200:
        print(f"  HTTP {resp.status_code}")
        print(f"  Response body: {resp.text[:1000]}")
        if "model" in resp.text.lower() and model_id == DEFAULT_SCRIBE_MODEL:
            print(f"\n  HINT: model_id '{DEFAULT_SCRIBE_MODEL}' may not exist on your account.")
            print(f"        Try: --scribe-model scribe_v1")
        return None

    payload = resp.json()
    text = (payload.get("text") or "").strip()
    detected_lang = payload.get("language_code") or payload.get("detected_language") or "?"

    print(f"  Response in {elapsed:.2f}s")
    print(f"  Detected language: {detected_lang}")
    print("\n  Transcript:")
    print(f"  > {text}")

    return {
        "engine": f"ElevenLabs {model_id}",
        "text": text,
        "language": detected_lang,
        "elapsed_seconds": elapsed,
    }


# ─────────────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────────────


def main() -> int:
    p = argparse.ArgumentParser(
        description="Compare faster-whisper local vs ElevenLabs Scribe v2 on a single audio sample.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("audio", nargs="?", help="Path to audio file (wav/mp3/m4a/flac/...)")
    p.add_argument("--download", help="YouTube (or yt-dlp-supported) URL to download audio from")
    p.add_argument("--start", type=float, default=None, help="Start offset in seconds for trimming")
    p.add_argument("--duration", type=float, default=None, help="Duration in seconds (default: full)")
    p.add_argument("-l", "--language", default=None,
                   help="Language hint, e.g. uk, de, ru, en (default: auto-detect)")
    p.add_argument("--scribe-model", default=DEFAULT_SCRIBE_MODEL,
                   help=f"ElevenLabs model_id (default: {DEFAULT_SCRIBE_MODEL}; fallback: scribe_v1)")
    p.add_argument("--whisper-model", default=DEFAULT_WHISPER_MODEL,
                   help=f"faster-whisper model size (default: {DEFAULT_WHISPER_MODEL})")
    p.add_argument("--threads", type=int, default=DEFAULT_THREADS,
                   help=f"CPU threads for faster-whisper (default: {DEFAULT_THREADS})")
    p.add_argument("--keep-audio", action="store_true",
                   help="Don't delete temporary normalized audio file")
    p.add_argument("--skip-whisper", action="store_true", help="Skip the local Whisper run")
    p.add_argument("--skip-elevenlabs", action="store_true", help="Skip the ElevenLabs run")
    args = p.parse_args()

    if not args.audio and not args.download:
        p.error("Provide either an audio file path or --download URL")

    api_key = os.environ.get("ELEVENLABS_API_KEY")
    if not args.skip_elevenlabs and not api_key:
        sys.stderr.write(
            "ERROR: ELEVENLABS_API_KEY is not set in the environment.\n"
            "       Run:  source ~/.env.podcasting\n"
            "       Or:   --skip-elevenlabs to test only the local Whisper engine.\n"
        )
        return 2

    tmpdir = Path(tempfile.mkdtemp(prefix="shepit_asr_"))
    try:
        # Step 1: get source audio (download or local file)
        print("=" * 78)
        print("ASR COMPARISON  —  Shepit / tests/asr_compare.py")
        print("=" * 78)

        if args.download:
            raw_path = download_youtube_audio(args.download, tmpdir / "raw")
        else:
            raw_path = Path(args.audio).expanduser().resolve()
            if not raw_path.exists():
                sys.stderr.write(f"ERROR: audio file not found: {raw_path}\n")
                return 2

        # Step 2: normalize (and trim if requested) → 16kHz mono WAV
        normalized = tmpdir / "normalized.wav"
        normalize_audio(raw_path, normalized, start=args.start, duration=args.duration)

        dur, sr, ch = audio_info(normalized)
        print(f"\nAudio:    {normalized.name}  ({dur:.2f}s, {sr} Hz, {ch} channel)")
        print(f"Source:   {raw_path}")
        if args.start is not None or args.duration is not None:
            print(f"Trim:     start={args.start}s, duration={args.duration}s")
        print(f"Language: {args.language or 'auto-detect'}")

        # Step 3: run engines
        results = []
        if not args.skip_whisper:
            try:
                results.append(transcribe_faster_whisper(
                    normalized,
                    model_size=args.whisper_model,
                    language=args.language,
                    threads=args.threads,
                ))
            except Exception as e:
                print(f"  ERROR: faster-whisper failed: {e}")

        if not args.skip_elevenlabs:
            results.append(transcribe_elevenlabs(
                normalized,
                model_id=args.scribe_model,
                language=args.language,
                api_key=api_key,
            ))

        # Step 4: side-by-side
        print()
        print("=" * 78)
        print("SIDE-BY-SIDE")
        print("=" * 78)
        for r in results:
            if r is None:
                continue
            print(f"\n{r['engine']}:")
            print(f"  {r['text']}")
        print()

        if args.keep_audio:
            print(f"\nNormalized audio kept at: {normalized}")
            return 0
    finally:
        if not args.keep_audio:
            for p_ in tmpdir.glob("*"):
                try:
                    p_.unlink()
                except OSError:
                    pass
            try:
                tmpdir.rmdir()
            except OSError:
                pass

    return 0


if __name__ == "__main__":
    sys.exit(main())
