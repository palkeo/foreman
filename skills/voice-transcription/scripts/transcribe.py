#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "faster-whisper",
# ]
# ///
"""Transcribe an audio file using faster-whisper (turbo model, CPU).

Usage:
    # Basic transcription
    uv run scripts/transcribe.py /path/to/voice.ogg

    # Specify language
    uv run scripts/transcribe.py /path/to/audio.mp3 --language en

    # JSON output with timestamps
    uv run scripts/transcribe.py /path/to/audio.wav --json
"""

import argparse
import json
import sys

from faster_whisper import WhisperModel


def transcribe(audio_path, language=None, as_json=False):
    model = WhisperModel("turbo", device="cpu", compute_type="int8")

    transcribe_kwargs = {"beam_size": 5}
    if language:
        transcribe_kwargs["language"] = language

    segments, info = model.transcribe(audio_path, **transcribe_kwargs)
    segments = list(segments)

    if as_json:
        result = {
            "language": info.language,
            "language_probability": round(info.language_probability, 4),
            "segments": [
                {
                    "start": round(s.start, 2),
                    "end": round(s.end, 2),
                    "text": s.text.strip(),
                }
                for s in segments
            ],
            "full_text": " ".join(s.text.strip() for s in segments),
        }
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(f"Language: {info.language} (probability: {info.language_probability:.2f})")
        for seg in segments:
            print(f"[{seg.start:.2f}s -> {seg.end:.2f}s] {seg.text.strip()}")
        print()
        print("Full text:", " ".join(s.text.strip() for s in segments))


def main():
    parser = argparse.ArgumentParser(description="Transcribe audio using faster-whisper (turbo, CPU)")
    parser.add_argument("audio_file", help="Path to the audio file to transcribe")
    parser.add_argument("--language", "-l", help="Language code (e.g. en, fr, de). Auto-detected if omitted.")
    parser.add_argument("--json", "-j", action="store_true", help="Output as JSON")
    args = parser.parse_args()

    transcribe(args.audio_file, language=args.language, as_json=args.json)


if __name__ == "__main__":
    main()
