---
title: Shepit — Live UK↔DE subtitle pipeline for ULI panels
tags: [shepit, aktivismus, uli, ukrainisch, deutsch, tech]
---

# Shepit (шепіт)

Live Ukrainian↔German speech-to-subtitle pipeline for political panel discussions of the **Ukrainische Linke Initiative** (Berlin). Captures live speech, transcribes it, translates it, and broadcasts subtitles to a projector and to audience phones via a local WebSocket.

> *Шепіт* — Ukrainian for *whisper*.

## Architecture

```
              microphone (USB or built-in)
                       │
                       ▼
            ffmpeg (PulseAudio capture, 16 kHz mono PCM)
                       │
              ┌────────┴────────┐
              ▼                 ▼
         queue UK            queue DE
              │                 │
              ▼                 ▼
      Scribe v2 WS          Scribe v2 WS
   (language_code=uk)   (language_code=de)
              │                 │
              └────────┬────────┘
                       │  partials + commits
                       ▼
       ┌──────── filter / dedup ────────┐
       │  • Cyrillic / Latin script     │
       │  • common-word counting        │
       │  • debounce window (mirror)    │
       └────────────┬───────────────────┘
                    ▼
           DeepL /v2/translate
       ┌────────────┴────────────────────┐
       │                                 │
   committed                         partials
   (full text,                  (throttled ~1.5 s,
    no context)                  with prior 2 sentences
       │                          as DeepL `context`)
       │                                 │
       └────────────┬────────────────────┘
                    ▼
       ┌────────── broadcast ──────────┐
       │                               │
       ▼                               ▼
    terminal                  WebSocket server
                              ws://localhost:9000
                                       │
                                       ▼
                          browser viewer (single page,
                          dark UI, persistent scrollable
                          history + live partials zone)
```

## Architecture decisions

1. **Why dual Scribe v2 sessions in parallel?** Scribe v2 locks the recognition language at session start. Without per-utterance auto-detection, calling it without a `language_code` results in the language being fixed by whatever the first utterance happens to be — German speech later in the same session gets phonetically transcribed in Cyrillic, and vice versa. Running two sessions in parallel, each pinned to one language, gives us a "right" session for either speaker. *(This decision is being revisited — see Status / In Progress.)*

2. **Why translate live partials, not just final commits?** Real panel speakers don't pause every 1–2 seconds. Waiting for VAD-driven commits means the audience sits in silence for long stretches and then gets a wall of text after each natural pause. Translating partials at a throttled rate (~1.5 s per session) gives a continuous reading flow.

3. **Why use prior committed sentences as DeepL context?** Translating fragments in isolation produces low-quality output (no topic, no grammatical anchor). DeepL's `context` parameter takes additional source-language text that influences the translation but is not itself translated — perfect for "this fragment is part of a longer thought, here's what came before". The previous 2 committed source sentences are passed as context, lifting fragment quality without retranslating prior text.

4. **Why mirror-commit dedup?** With dual sessions, both produce committed transcripts for the same audio — one is the real transcription, the other is the wrong-language session's phonetic guess. The Cyrillic/Latin script filter catches the obvious cases (Cyrillic letters can only be Ukrainian here), but when the wrong session emits Latin-script gibberish that looks plausibly like German, the filter passes both. We then count language-specific common function words (е.g. "що", "і", "не" for UK; "ich", "und", "der" for DE) and keep the version with the higher count. Length is a tie-breaker only.

5. **Why ElevenLabs Scribe v2 + DeepL?**
   - **Scribe v2** is the only commercial ASR API as of April 2026 with published Ukrainian quality at parity with the best local open-source models, and supports proper streaming with built-in VAD. EU residency endpoint requires Enterprise; the default endpoint is routed via Frankfurt for European users.
   - **DeepL** is a German company (EU jurisdiction), supports both UK↔DE directions in its v3 Multilingual Glossary API, produces fluent translations at ~150–400 ms latency, and has a 500 k-character monthly free tier sufficient for development.

6. **Why a browser viewer rather than terminal-only?** A browser viewer scales to a projector (fullscreen), is easy to style for legibility from across a room, and lays the groundwork for future multi-device broadcast (audience phones over local Wi-Fi). The current iteration is single-client only; the architecture supports more.

## Implementation status

### Done

- Microphone capture via ffmpeg / PulseAudio (configurable source)
- Dual ElevenLabs Scribe v2 Realtime sessions in parallel
- Bidirectional UK ↔ DE on a single mic
- Server-side VAD via Scribe v2 (no separate silero-vad needed for now)
- Mirror-commit dedup via language-specific common-word counting + length tie-break
- DeepL `/v2/translate` integration (Free `:fx` and Pro endpoints both supported)
- Live partial translation, throttled with `--partial-interval`
- DeepL `context` parameter populated from the last N committed source sentences
- Per-direction state tracking (latest partial, last translated partial, confirmed history)
- Cost telemetry: total DeepL chars used printed at exit
- Browser viewer (single-page HTML/CSS/JS, no build step)
  - Dark theme, large readable text
  - "Confirmed" persistent scrollable history at the top
  - "Live" zone at the bottom showing the current speaker's partial source + (lagged) translation
  - Stick-to-bottom auto-scroll with "↓ jump to latest" pill if user scrolled up
  - Auto-reconnect on WebSocket disconnect
- ASR comparison test (`tests/asr_compare.py`): faster-whisper local vs Scribe v2 cloud on the same audio sample, optional YouTube download
- Language detection probe (`tests/asr_lang_detect_test.py`): single Scribe v2 session with auto-detect, used to validate the "Variant A" simplification

### In progress

- **Variant A simplification.** The probe test confirmed Scribe v2 actually does correctly auto-detect language per utterance when `include_language_detection=true` is set. This means the dual-session architecture can be replaced by a single auto-detect session, which would: eliminate the dedup logic entirely, halve DeepL costs (one translation per utterance instead of two), stop the "live zone jumping between languages" effect, and roughly halve the codebase. Pending integration into `live_demo.py`.

### Not yet started

- DeepL Multilingual Glossary integration — upload a custom CSV of activist political terminology (e.g. "Besatzungsregime", "ліва опозиція", "війна на виснаження") so DeepL honors preferred translations
- Recording / transcript archive — capture every committed pair to a JSONL file for later review and post-event editing
- Operator UI — start/stop button, language hint override, manual correction of the last sentence, session metadata (panel name, date, speakers)
- Multi-device viewer broadcast — currently the WebSocket server only listens on localhost; binding to the LAN would let audience phones connect via the laptop's IP
- Network failure resilience — the script currently crashes on a dropped Scribe v2 WebSocket; needs auto-reconnect with state preservation
- Speaker tagging — manual or audio-based diarization, so transcripts say "Олена: …" instead of just "…"
- Reusable for other language pairs — the architecture is not specific to UK↔DE, but the language-detection heuristics, common-word lists, and DeepL pair handling would need a small refactor to support DE↔EN, UK↔EN, etc.

## Open questions

- Does the DeepL multilingual glossary morphology cover Ukrainian declensions and German cases as well as advertised?
- Is `faster-whisper large-v3-turbo` real-time on a fanless / 15 W CPU under sustained load?
- Soniox `stt-rt-v4` as a third ASR candidate (worth a head-to-head against Scribe v2 on real Ukrainian content)?

## Layout

```
Shepit/
├── README.md                # this file
├── LICENSE                  # MIT
├── app/                     # main application
│   ├── live_demo.py         # mic → ASR → DeepL → terminal + browser viewer
│   └── viewer/index.html    # static subtitle viewer (single-page)
├── tests/                   # diagnostic scripts (ASR comparison, language detection probe)
├── .venv/                   # Python venv (not in git)
└── .gitignore
```

## Prerequisites

- Linux with PulseAudio or PipeWire (PulseAudio compat)
- Python 3.12+
- `ffmpeg` (audio capture + format conversion)
- `pactl` (for `--list-devices`)
- API keys:
  - **ElevenLabs** (Scribe v2 Realtime)
  - **DeepL** (Free API tier is enough for testing — use `:fx` suffixed key)

## Setup

```bash
git clone https://github.com/<your-user>/Shepit.git
cd Shepit
python3 -m venv .venv
.venv/bin/pip install --upgrade pip faster-whisper requests websockets yt-dlp
```

Create an env file with your API keys (kept outside the repo):

```bash
cat >> ~/.env.shepit <<'EOF'
ELEVENLABS_API_KEY=your-elevenlabs-key
DEEPL_API_KEY=your-deepl-key
EOF
chmod 600 ~/.env.shepit
```

## Usage

```bash
source ~/.env.shepit
.venv/bin/python app/live_demo.py --open-viewer
```

Optional flags:

```bash
.venv/bin/python app/live_demo.py --list-devices         # show audio input sources
.venv/bin/python app/live_demo.py --device "alsa_input.usb-..."  # pick a specific source
.venv/bin/python app/live_demo.py --no-translate         # ASR only, no translation
.venv/bin/python app/live_demo.py --no-translate-partials # don't translate live partials
.venv/bin/python app/live_demo.py --vad-silence 0.8      # tune VAD silence threshold
.venv/bin/python app/live_demo.py --partial-interval 1.5 # min seconds between partial translations
.venv/bin/python app/live_demo.py --context-utterances 2 # prior committed sentences passed as DeepL context
```

## License

CC0 1.0 Universal (Public Domain Dedication) — see [`LICENSE`](LICENSE). Use it however you want, no attribution required.

## About

Built and tested for the [Ukrainische Linke Initiative](https://uli.berlin) (Berlin) but designed to be reusable by any organization running bilingual UK↔DE events. Contributions welcome.
