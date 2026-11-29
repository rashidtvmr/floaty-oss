#!/usr/bin/env python3
"""Regenerate offline synthetic speech for the visible practice lab.

Requires FFmpeg with libflite and libopus. The prompts are original synthetic
QA material. The HTML embeds only compressed sound, not the spoken transcript.
No browser, recording device, network connection or model account is used.
"""
import base64
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/screen-reading-lab.html"
PROMPTS = {
    "audio-only": "Explain how binary search works.",
    "audio-and-text": "How many apples are in the table in total?",
}


def main():
    clips = {}
    for case, prompt in PROMPTS.items():
        audio = subprocess.run([
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
            "-i", f"flite=voice=slt:text={prompt}", "-af", "adelay=300,apad=pad_dur=1.2",
            "-ar", "16000", "-ac", "1", "-c:a", "libopus", "-b:a", "24k", "-f", "ogg", "pipe:1",
        ], check=True, capture_output=True, timeout=30).stdout
        if not audio.startswith(b"OggS") or len(audio) > 100_000:
            raise RuntimeError("Unexpected generated audio format or size")
        clips[case] = "data:audio/ogg;base64," + base64.b64encode(audio).decode("ascii")
    before = FIXTURE.read_text()
    start = "      // GENERATED AUDIO START (scripts/generate-lab-audio.py)\n"
    end = "      // GENERATED AUDIO END"
    prefix, marker, remainder = before.partition(start)
    _, closing, suffix = remainder.partition(end)
    if not marker or not closing:
        raise RuntimeError("Audio fixture markers missing")
    FIXTURE.write_text(prefix + marker + "      const audioClips = " + json.dumps(clips) + ";\n" + closing + suffix)
    print("Generated", len(clips), "offline audio prompts.")


if __name__ == "__main__":
    main()
