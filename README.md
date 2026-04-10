---
title: Shepit — Live UK↔DE subtitle pipeline for ULI panels
tags: [shepit, aktivismus, uli, ukrainisch, deutsch, tech]
---

# Shepit (шепіт)

Live Ukrainian↔German speech-to-subtitle pipeline for political panel discussions of the **Ukrainische Linke Initiative** (Berlin). Captures live speech, transcribes it, translates it, and broadcasts subtitles to a projector and to audience phones via a local WebSocket.

> *Шепіт* — Ukrainian for *whisper*.

## Current architecture

```
USB mic → silero-vad → ASR (TBD) → DeepL Glossary API → FastAPI WebSocket → browser viewers
                                                                                 ↓
                                                                       projector + phones
```

## Current decisions (April 2026)

| Layer | Decision | Status |
|---|---|---|
| **Hardware** | ThinkPad T14s, Ryzen 7 PRO 4750U, 32 GB RAM, integrated Vega 6, **no NVIDIA GPU** | Fixed |
| **ASR** | Local Parakeet-TDT-0.6B-v3 not feasible (no CUDA). Two candidates: faster-whisper large-v3-turbo (CPU) vs ElevenLabs Scribe v2 Realtime (cloud) | **Test pending** |
| **VAD** | silero-vad v5/v6 | Decided |
| **Streaming policy** | LocalAgreement-2 (model-agnostic) | Decided |
| **MT** | DeepL Pro + v3 Multilingual Glossary (UK↔DE political terms) | Decided |
| **Transport** | FastAPI + WebSocket on local network | Decided |
| **Display** | Browser, projector + audience phones | Decided |
| **Internet** | 5G hotspot as primary, venue Wi-Fi as backup | Decided |
| **Threat model** | Public events, speakers on the record — privacy not a primary constraint | Decided |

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

## Status

Work in progress. Built and tested for the [Ukrainische Linke Initiative](https://uli.berlin) (Berlin) but designed to be reusable by any organization running bilingual UK↔DE events.
