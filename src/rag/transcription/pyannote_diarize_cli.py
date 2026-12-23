"""
Speaker diarization with pyannote, run by LocalAsr in an isolated environment:

    uv run --no-project --with pyannote.audio==... python -I pyannote_diarize_cli.py \
        --model <hf-model> --device mps <audio> <out_turns.json>

Standalone on purpose: it imports nothing from the project, whose venv has no
pyannote. Writes [{"start", "end", "speaker"}, ...].

The audio is decoded with ffmpeg and handed to pyannote as an in-memory
waveform. pyannote 4 otherwise decodes through torchcodec, which fails to load
against the Mac's ffmpeg ("Could not load this library: libtorchcodec_core").

The Hugging Face token comes from HF_TOKEN or the token stored by `hf auth login`.
"""

import argparse
import json
import os
import subprocess
import sys
import time

import numpy as np
import torch
from pyannote.audio import Pipeline

SAMPLE_RATE_HZ = 16_000
TIME_DECIMALS = 2


def decode(audio: str) -> torch.Tensor:
    command = ["ffmpeg", "-nostdin", "-v", "error", "-i", audio, "-ac", "1", "-ar", str(SAMPLE_RATE_HZ), "-f", "f32le", "-"]
    raw = subprocess.run(command, check=True, capture_output=True).stdout
    if not raw:
        raise RuntimeError(f"decode: ffmpeg produced no samples for {audio}")
    return torch.from_numpy(np.frombuffer(raw, dtype=np.float32).copy()).unsqueeze(0)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--device", required=True)
    parser.add_argument("audio")
    parser.add_argument("out")
    args = parser.parse_args()

    started = time.time()
    waveform = decode(args.audio)
    pipeline = Pipeline.from_pretrained(args.model, token=os.environ.get("HF_TOKEN") or None)
    if pipeline is None:
        raise RuntimeError(f"main: {args.model} failed to load; check the Hugging Face token and the model's access gate")
    pipeline.to(torch.device(args.device))
    result = pipeline({"waveform": waveform, "sample_rate": SAMPLE_RATE_HZ})
    annotation = getattr(result, "speaker_diarization", result)
    turns = [{"start": round(s.start, TIME_DECIMALS), "end": round(s.end, TIME_DECIMALS), "speaker": speaker} for s, _, speaker in annotation.itertracks(yield_label=True)]
    if not turns:
        raise RuntimeError(f"main: no speaker turns for {args.audio}")
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(turns, handle, indent=1)
    print(f"{len(turns)} turns, {len({t['speaker'] for t in turns})} speakers, {time.time() - started:.0f}s on {args.device}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
