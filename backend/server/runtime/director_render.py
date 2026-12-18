"""Renders an Auto Director cut list into one body clip (video + crossfaded audio). Runs inside local_edit_runner.

Why not the generic per-segment path: a director cut has many short spans joined mid-breath, so
  * every span is frame-quantised (30 fps) and the audio is cut to exactly the same length, so A/V never drifts
    however many joins there are;
  * audio joins are short equal-power crossfades (each span's audio runs CROSSFADE seconds past its video, and the
    overlap is blended into the next span), instead of a fade-out/fade-in dip at every cut;
  * noise reduction runs once over the joined speech (steadier than per-span), loudness is normalised later by the
    runner on the finished timeline, exactly as for other edits.
"""

from __future__ import annotations

from pathlib import Path

from server.runtime.local_edit_runner import SPEECH_CLEANUP_FILTER, EditError, Seg, ff

FPS = 30
CROSSFADE = 0.03
AUDIO_RATE = 44100


def frames_for(seconds: float) -> int:
    return max(1, int(round(seconds * FPS)))


def _video_filter(w: int, h: int, crop_xy: tuple[int, int] | None) -> str:
    crop = f"crop={w}:{h}:{crop_xy[0]}:{crop_xy[1]}" if crop_xy else f"crop={w}:{h}"
    return f"scale={w}:{h}:force_original_aspect_ratio=increase,{crop},setsar=1,fps={FPS},format=yuv420p"


def audio_graph(n: int, total_seconds: float, crossfade: float = CROSSFADE) -> str:
    """filter_complex chaining n audio inputs with equal-power crossfades, then speech cleanup, then exact length."""
    tail = f"{SPEECH_CLEANUP_FILTER},apad,atrim=0:{total_seconds:.6f},asetpts=N/SR/TB[aout]"
    if n == 1:
        return f"[0:a]{tail}"
    parts, prev = [], "[0:a]"
    for k in range(1, n):
        out = f"[x{k}]"
        parts.append(f"{prev}[{k}:a]acrossfade=d={crossfade}:c1=qsin:c2=qsin{out}")
        prev = out
    parts.append(f"{prev}{tail}")
    return ";".join(parts)


def render_director_body(segs: list[Seg], work: Path, w: int, h: int, crop_offsets: dict, meta_for: dict,
                         crossfade: float = CROSSFADE) -> Path:
    if not segs:
        raise EditError("no segments to keep")
    vdir = work / "director"
    vdir.mkdir(parents=True, exist_ok=True)
    vlist, alist, total = [], [], 0.0
    for i, s in enumerate(segs):
        meta = meta_for[str(s.src)]
        n_frames = frames_for(s.end - s.start)
        dur = n_frames / FPS
        total += dur
        v = vdir / f"v{i:03d}.mp4"
        ff(["ffmpeg", "-y", "-v", "error", "-ss", f"{s.start:.3f}", "-i", str(s.src), "-an",
            "-vf", _video_filter(w, h, crop_offsets.get(str(s.src))), "-frames:v", str(n_frames),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-video_track_timescale", "15360", str(v)])
        vlist.append(v)
        a = vdir / f"a{i:03d}.wav"
        a_len = dur + (crossfade if i < len(segs) - 1 else 0.0)
        if meta["has_audio"]:
            ff(["ffmpeg", "-y", "-v", "error", "-ss", f"{s.start:.3f}", "-i", str(s.src), "-vn", "-t", f"{a_len:.4f}",
                "-af", "apad", "-t", f"{a_len:.4f}", "-ac", "2", "-ar", str(AUDIO_RATE), "-c:a", "pcm_s16le", str(a)])
        else:
            ff(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"anullsrc=r={AUDIO_RATE}:cl=stereo",
                "-t", f"{a_len:.4f}", "-c:a", "pcm_s16le", str(a)])
        alist.append(a)

    listing = vdir / "video.txt"
    listing.write_text("".join(f"file '{p.name}'\n" for p in vlist), encoding="utf-8")
    video = vdir / "video.mp4"
    ff(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", listing.name, "-c", "copy", video.name],
       cwd=vdir)

    audio = vdir / "audio.wav"
    cmd = ["ffmpeg", "-y", "-v", "error"]
    for a in alist:
        cmd += ["-i", a.name]
    cmd += ["-filter_complex", audio_graph(len(alist), total, crossfade), "-map", "[aout]", "-ac", "2", "-ar", str(AUDIO_RATE),
            "-c:a", "pcm_s16le", audio.name]
    ff(cmd, cwd=vdir)

    body = work / "director_body.mp4"
    ff(["ffmpeg", "-y", "-v", "error", "-i", str(video), "-i", str(audio), "-map", "0:v", "-map", "1:a",
        "-c:v", "copy", "-c:a", "aac", "-ar", str(AUDIO_RATE), "-ac", "2", "-t", f"{total:.4f}", str(body)])
    return body
