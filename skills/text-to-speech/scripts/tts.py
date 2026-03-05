#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10,<3.13"
# dependencies = [
#     "kokoro-onnx==0.3.9",
#     "soundfile",
# ]
# ///
"""Generate speech from text using Kokoro TTS locally on CPU.

Usage:
    # Text from argument
    uv run scripts/tts.py "Hello, world!" -o output.ogg

    # Text from stdin
    echo "Hello world" | uv run scripts/tts.py - -o output.ogg

    # Text from file
    uv run scripts/tts.py --file input.txt -o output.ogg

    # Different voice
    uv run scripts/tts.py "Hello!" -o output.ogg --voice am_adam

    # WAV output
    uv run scripts/tts.py "Hello!" -o output.wav

    # Adjust speed
    uv run scripts/tts.py "Hello!" -o output.ogg --speed 1.2

    # List available voices
    uv run scripts/tts.py --list-voices
"""

import argparse
import os
import sys
import urllib.request

from kokoro_onnx import Kokoro
import soundfile as sf

MODEL_DIR = os.path.expanduser("~/.cache/kokoro-tts")
MODEL_URL = "https://github.com/nazdridoy/kokoro-tts/releases/download/v1.0.0/kokoro-v1.0.onnx"
VOICES_URL = "https://github.com/nazdridoy/kokoro-tts/releases/download/v1.0.0/voices-v1.0.bin"

VOICES = {
    "en-us-female": [
        "af_alloy", "af_aoede", "af_bella", "af_heart", "af_jessica",
        "af_kore", "af_nicole", "af_nova", "af_river", "af_sarah", "af_sky",
    ],
    "en-us-male": [
        "am_adam", "am_echo", "am_eric", "am_fenrir",
        "am_liam", "am_michael", "am_onyx", "am_puck",
    ],
    "en-gb": [
        "bf_alice", "bf_emma", "bf_isabella", "bf_lily",
        "bm_daniel", "bm_fable", "bm_george", "bm_lewis",
    ],
    "fr-fr": ["ff_siwis"],
    "it": ["if_sara", "im_nicola"],
    "ja": ["jf_alpha", "jf_gongitsune", "jf_nezumi", "jf_tebukuro", "jm_kumo"],
    "cmn": [
        "zf_xiaobei", "zf_xiaoni", "zf_xiaoxiao", "zf_xiaoyi",
        "zm_yunjian", "zm_yunxi", "zm_yunxia", "zm_yunyang",
    ],
}

# Map voice prefix to language code for auto-detection
VOICE_LANG = {
    "af_": "en-us", "am_": "en-us",
    "bf_": "en-gb", "bm_": "en-gb",
    "ff_": "fr-fr",
    "if_": "it", "im_": "it",
    "jf_": "ja", "jm_": "ja",
    "zf_": "cmn", "zm_": "cmn",
}

DEFAULT_VOICE = "af_heart"


def download_file(url, dest):
    """Download a file, printing status before and after."""
    filename = os.path.basename(dest)
    tmp_dest = dest + ".part"
    print(f"Downloading {filename}...", file=sys.stderr)
    try:
        urllib.request.urlretrieve(url, tmp_dest)
        os.rename(tmp_dest, dest)
    except BaseException:
        if os.path.exists(tmp_dest):
            os.remove(tmp_dest)
        raise
    size_mb = os.path.getsize(dest) / (1024 * 1024)
    print(f"  {filename}: {size_mb:.1f} MB", file=sys.stderr)


def ensure_models():
    """Download model files if not cached."""
    os.makedirs(MODEL_DIR, exist_ok=True)
    model_path = os.path.join(MODEL_DIR, "kokoro-v1.0.onnx")
    voices_path = os.path.join(MODEL_DIR, "voices-v1.0.bin")

    if not os.path.exists(model_path):
        download_file(MODEL_URL, model_path)
    if not os.path.exists(voices_path):
        download_file(VOICES_URL, voices_path)

    return model_path, voices_path


def detect_lang(voice):
    """Auto-detect language from voice name prefix."""
    for prefix, lang in VOICE_LANG.items():
        if voice.startswith(prefix):
            return lang
    return "en-us"


def list_voices():
    """Print available voices grouped by language."""
    print("Available voices:\n")
    for group, voices in VOICES.items():
        print(f"  {group}:")
        for v in voices:
            default = " (default)" if v == DEFAULT_VOICE else ""
            print(f"    {v}{default}")
        print()


def generate(text, output_path, voice=DEFAULT_VOICE, speed=1.0, fmt="ogg", lang=None):
    """Generate speech and write to file."""
    all_voices = [v for group in VOICES.values() for v in group]
    if voice not in all_voices:
        print(f"Error: unknown voice '{voice}'. Use --list-voices to see options.", file=sys.stderr)
        sys.exit(1)

    model_path, voices_path = ensure_models()

    if lang is None:
        lang = detect_lang(voice)

    print(f"Generating speech ({voice}, {lang}, speed={speed})...", file=sys.stderr)
    kokoro = Kokoro(model_path, voices_path)
    samples, sample_rate = kokoro.create(text, voice=voice, speed=speed, lang=lang)

    if fmt == "ogg":
        sf.write(output_path, samples, sample_rate, format="OGG", subtype="VORBIS")
    elif fmt == "wav":
        sf.write(output_path, samples, sample_rate)
    else:
        print(f"Error: unsupported format '{fmt}'", file=sys.stderr)
        sys.exit(1)

    size_kb = os.path.getsize(output_path) / 1024
    print(f"Wrote {output_path} ({size_kb:.1f} KB)", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(
        description="Generate speech from text using Kokoro TTS (CPU, local)"
    )
    parser.add_argument(
        "text", nargs="?", default=None,
        help='Text to speak, or "-" to read from stdin',
    )
    parser.add_argument(
        "--file", "-f", help="Read text from a file instead",
    )
    parser.add_argument(
        "--output", "-o", default=None, help="Output file path (required unless --list-voices)",
    )
    parser.add_argument(
        "--voice", "-v", default=DEFAULT_VOICE,
        help=f"Voice to use (default: {DEFAULT_VOICE})",
    )
    parser.add_argument(
        "--speed", "-s", type=float, default=1.0,
        help="Speech speed multiplier (default: 1.0)",
    )
    parser.add_argument(
        "--format", dest="fmt", choices=["ogg", "wav"], default=None,
        help="Output format (default: auto-detect from extension, or ogg)",
    )
    parser.add_argument(
        "--lang", "-l", default=None,
        help="Language code (default: auto-detect from voice)",
    )
    parser.add_argument(
        "--list-voices", action="store_true", help="List available voices and exit",
    )
    args = parser.parse_args()

    if args.list_voices:
        list_voices()
        return

    if not args.output:
        parser.error("--output/-o is required")

    # Determine text input
    if args.file:
        with open(args.file, encoding="utf-8") as f:
            text = f.read().strip()
    elif args.text == "-" or (args.text is None and not sys.stdin.isatty()):
        text = sys.stdin.read().strip()
    elif args.text:
        text = args.text
    else:
        parser.print_help()
        sys.exit(1)

    if not text:
        print("Error: no text provided", file=sys.stderr)
        sys.exit(1)

    # Determine output format
    fmt = args.fmt
    if fmt is None:
        ext = os.path.splitext(args.output)[1].lower().lstrip(".")
        fmt = ext if ext in ("ogg", "wav") else "ogg"

    generate(text, args.output, voice=args.voice, speed=args.speed, fmt=fmt, lang=args.lang)


if __name__ == "__main__":
    main()
