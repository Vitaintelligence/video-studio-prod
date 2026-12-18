"""Auto Director analysis in its own process (cwd = OpenMontage engine dir): local faster-whisper word timestamps +
a 10 ms loudness envelope per recording, then the pure director (server/services/director.py).

    python -m server.runtime.director_runner < spec.json
    spec: {"sources": [path, ...], "sentences": [str, ...], "model": "base", "language": null}

No network, no provider keys. Prints one JSON result line: {"event":"result","ok":true,"director":{...}}.
Never prints paths, and never logs the transcript (the user's speech) - it only travels in the result.
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path

from server.runtime.local_edit_runner import EditError, probe
from server.services.director import LEVEL_HOP, Source, direct

LEVEL_RATE = 16000


def loudness_envelope(path: Path) -> list[float] | None:
    """dBFS per 10 ms frame (mono, 16 kHz). None when the file has no decodable audio."""
    proc = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", str(LEVEL_RATE),
                           "-f", "s16le", "-"], capture_output=True, timeout=600)
    if proc.returncode != 0 or not proc.stdout:
        return None
    hop = int(LEVEL_RATE * LEVEL_HOP)
    try:
        import numpy as np

        pcm = np.frombuffer(proc.stdout[: len(proc.stdout) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768.0
        n = len(pcm) // hop
        if n == 0:
            return None
        frames = pcm[: n * hop].reshape(n, hop)
        rms = np.sqrt(np.mean(frames * frames, axis=1)) + 1e-9
        return [round(float(x), 1) for x in 20.0 * np.log10(rms)]
    except ImportError:  # pragma: no cover - numpy ships with faster-whisper; plain fallback just in case
        import array

        pcm = array.array("h")
        pcm.frombytes(proc.stdout[: len(proc.stdout) // 2 * 2])
        out = []
        for k in range(len(pcm) // hop):
            chunk = pcm[k * hop:(k + 1) * hop]
            rms = math.sqrt(sum(x * x for x in chunk) / hop) / 32768.0 + 1e-9
            out.append(round(20.0 * math.log10(rms), 1))
        return out or None


def run(spec: dict) -> dict:
    from tools.analysis.take_analyzer import transcribe_words

    sources: list[Source] = []
    no_audio = 0
    for p in spec["sources"]:
        path = Path(p)
        meta = probe(path)
        if not meta["has_audio"]:
            no_audio += 1
            sources.append(Source([], meta["duration"], None))
            continue
        transcript = transcribe_words(path, spec.get("model") or "base", spec.get("language"))
        sources.append(Source(transcript.get("word_timestamps", []), meta["duration"], loudness_envelope(path)))
    if no_audio == len(sources):
        raise EditError("no audio to direct")
    result = direct(list(spec["sentences"]), sources)
    return {"ok": True, "director": result}


def main() -> int:
    spec = json.loads(sys.stdin.read())
    try:
        out = run(spec)
    except EditError as exc:
        print(f"director error: {exc}", file=sys.stderr)
        print(json.dumps({"event": "result", "ok": False, "error": "director_failed"}), flush=True)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"director runner exception: {exc!r}", file=sys.stderr)
        print(json.dumps({"event": "result", "ok": False, "error": f"director_exception:{type(exc).__name__}"}),
              flush=True)
        return 3
    print(json.dumps({"event": "result", **out}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
