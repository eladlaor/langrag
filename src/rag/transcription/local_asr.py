"""
Local transcription on an Apple Silicon Mac: Whisper on the GPU plus speaker turns.

Writes the same two files LocalTranscriptsProvider reads, so ingestion cannot
tell a locally transcribed episode from any other:

    <episode_dir>/segments.json   # [{"start", "end", "text"}, ...]  (mlx-whisper)
    <episode_dir>/turns.json      # [{"start", "end", "speaker"}, ...] (pyannote)

Both tools run as pinned subprocesses in isolated environments (`uvx` and
`uv run --no-project`). Their macOS-only GPU dependencies therefore never enter
the project lock or CI, and syncing the project venv cannot remove them.
"""

import json
import logging
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

from constants import (
    LOCAL_ASR_MLX_WHISPER_COMMAND,
    LOCAL_ASR_MLX_WHISPER_REQUIREMENT,
    LOCAL_ASR_MODEL_BY_LANGUAGE,
    LOCAL_ASR_RAW_OUTPUT_FORMAT,
    LOCAL_ASR_RAW_OUTPUT_NAME,
    LOCAL_DIARIZATION_DEVICE,
    LOCAL_DIARIZATION_MODEL,
    LOCAL_DIARIZATION_PYTHON,
    LOCAL_DIARIZATION_REQUIREMENTS,
    LOCAL_TOOL_STDERR_TAIL_CHARS,
)
from rag.transcription.local_transcripts import SEGMENTS_FILENAME, TURNS_FILENAME

logger = logging.getLogger(__name__)

# Standalone script (its own deps: pyannote, torch, numpy), run in an isolated env.
DIARIZE_SCRIPT = Path(__file__).with_name("pyannote_diarize_cli.py")

_UV = "uv"
_UVX = "uvx"
_TIME_DECIMALS = 2
_SEGMENT_START = "start"
_SEGMENT_END = "end"
_SEGMENT_TEXT = "text"
_RAW_SEGMENTS_KEY = "segments"


class LocalAsrError(RuntimeError):
    """Local transcription or diarization failed; the episode must not be ingested."""


Runner = Callable[..., subprocess.CompletedProcess]


class LocalAsr:
    """Transcribe and diarize one episode on this machine."""

    def __init__(self, language: str, run: Runner = subprocess.run, which: Callable[[str], str | None] = shutil.which) -> None:
        model = LOCAL_ASR_MODEL_BY_LANGUAGE.get(language)
        if model is None:
            raise LocalAsrError(f"LocalAsr: no local ASR model for language {language!r}; known: {sorted(LOCAL_ASR_MODEL_BY_LANGUAGE)}")
        self._language = language
        self._model = model
        self._run = run
        self._uv = self._require_binary(which, _UV)
        self._uvx = self._require_binary(which, _UVX)

    @staticmethod
    def _require_binary(which: Callable[[str], str | None], name: str) -> str:
        path = which(name)
        if path is None:
            raise LocalAsrError(f"LocalAsr: {name!r} is not on PATH; the local route runs its tools through uv")
        return path

    def transcribe(self, audio: Path, episode_dir: Path) -> Path:
        """Run mlx-whisper on the audio and write segments.json. Returns its path."""
        episode_dir.mkdir(parents=True, exist_ok=True)
        raw = episode_dir / f"{LOCAL_ASR_RAW_OUTPUT_NAME}.{LOCAL_ASR_RAW_OUTPUT_FORMAT}"
        command = [
            self._uvx, "--from", LOCAL_ASR_MLX_WHISPER_REQUIREMENT, LOCAL_ASR_MLX_WHISPER_COMMAND, str(audio),
            "--model", self._model, "--language", self._language,
            "--output-format", LOCAL_ASR_RAW_OUTPUT_FORMAT, "--output-dir", str(episode_dir), "--output-name", LOCAL_ASR_RAW_OUTPUT_NAME,
            "--verbose", "False",
        ]  # fmt: skip
        self._execute(command, f"mlx-whisper on {audio.name}")
        try:
            raw_segments = json.loads(raw.read_text(encoding="utf-8"))[_RAW_SEGMENTS_KEY]
        except (OSError, json.JSONDecodeError, KeyError) as e:
            raise LocalAsrError(f"LocalAsr.transcribe: unreadable mlx-whisper output {raw}: {e}") from e
        segments = [
            {_SEGMENT_START: round(s[_SEGMENT_START], _TIME_DECIMALS), _SEGMENT_END: round(s[_SEGMENT_END], _TIME_DECIMALS), _SEGMENT_TEXT: s[_SEGMENT_TEXT].strip()}
            for s in raw_segments
            if s[_SEGMENT_TEXT].strip()
        ]
        if not segments:
            raise LocalAsrError(f"LocalAsr.transcribe: mlx-whisper returned no text for {audio.name}")
        path = episode_dir / SEGMENTS_FILENAME
        path.write_text(json.dumps(segments, ensure_ascii=False, indent=1), encoding="utf-8")
        raw.unlink()
        logger.info("Local transcript written", extra={"audio_file": audio.name, "segments": len(segments), "end_seconds": segments[-1][_SEGMENT_END]})
        return path

    def diarize(self, audio: Path, episode_dir: Path) -> Path:
        """Run pyannote on the audio and write turns.json. Returns its path."""
        path = episode_dir / TURNS_FILENAME
        command = [self._uv, "run", "--no-project", "--python", LOCAL_DIARIZATION_PYTHON]
        for requirement in LOCAL_DIARIZATION_REQUIREMENTS:
            command += ["--with", requirement]
        command += ["python", "-I", str(DIARIZE_SCRIPT), "--model", LOCAL_DIARIZATION_MODEL, "--device", LOCAL_DIARIZATION_DEVICE, str(audio), str(path)]
        self._execute(command, f"pyannote on {audio.name}")
        if not path.is_file():
            raise LocalAsrError(f"LocalAsr.diarize: pyannote wrote no {path}")
        logger.info("Speaker turns written", extra={"audio_file": audio.name, "turns_path": str(path)})
        return path

    def _execute(self, command: list[str], what: str) -> None:
        try:
            self._run(command, check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as e:
            raise LocalAsrError(f"LocalAsr: {what} failed (exit {e.returncode}): {(e.stderr or '')[-LOCAL_TOOL_STDERR_TAIL_CHARS:]}") from e
        except OSError as e:
            raise LocalAsrError(f"LocalAsr: could not start {what}: {e}") from e
