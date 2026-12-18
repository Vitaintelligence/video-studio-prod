"""Custom captions: CaptionStyle contract, presets, saved style, local screenshot analyzer, edit plumbing and the
ASS renderer. Nothing here calls a paid service; only the final burn-in test needs ffmpeg with libass."""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont
from pydantic import ValidationError

from server.runtime import caption_ass
from server.runtime.preflight_probe import _ffmpeg_has_libass
from server.schemas.caption import PRESET_IDS, CaptionStyle
from server.services import caption_style_analyzer as analyzer
from server.services.caption_styles import list_presets, preset_style
from tests.test_edits import INSTRUCTION, _create

STYLE = {
    "preset": "custom", "font": "sans", "weight": "bold", "uppercase": False, "text_color": "#FFFFFF",
    "outline_color": "#000000", "outline_width": 3.0, "box_color": None, "box_opacity": 0.0,
    "highlight_color": "#FFD60A", "position": "bottom", "size": "m", "max_words": 3,
    "align": "center", "reveal": "line", "scrim": "none", "max_lines": 1,
}
HYPERFRAMES_PRESETS = Path(__file__).resolve().parents[1] / "openmontage" / ".agents" / "skills" / \
    "hyperframes-creative" / "frame-presets"


# =========================================================================== schema + presets
def test_caption_style_validates_strictly():
    assert CaptionStyle.model_validate(STYLE).text_color == "#FFFFFF"
    assert CaptionStyle.model_validate({**STYLE, "text_color": "#ffd60a"}).text_color == "#FFD60A"
    for bad in ["FFFFFF", "#FFF", "#GGGGGG", "#FFFFFF00", "white", " #FFFFFF", "#FFFFF\n"]:
        with pytest.raises(ValidationError):
            CaptionStyle.model_validate({**STYLE, "text_color": bad})
        with pytest.raises(ValidationError):
            CaptionStyle.model_validate({**STYLE, "highlight_color": bad})
    for field, bad in [("outline_width", 8.5), ("outline_width", -1), ("box_opacity", 1.1), ("max_words", 0),
                       ("max_words", 13), ("align", "right"), ("reveal", "char"), ("scrim", "blur"), ("max_lines", 4), ("font", "comic"), ("weight", "thin"), ("position", "left"), ("size", "xl"),
                       ("preset", "tiktok"), ("text_color", None)]:
        with pytest.raises(ValidationError):
            CaptionStyle.model_validate({**STYLE, field: bad})
    with pytest.raises(ValidationError):
        CaptionStyle.model_validate({**STYLE, "shadow": True})  # extra="forbid"
    minimal = {k: v for k, v in STYLE.items() if k not in ("outline_color", "box_color", "highlight_color")}
    assert CaptionStyle.model_validate(minimal).box_color is None  # nullable colours may be omitted


def test_presets_are_valid_distinct_and_map_to_real_hyperframes_skins():
    presets = list_presets()
    assert [p["id"] for p in presets] == list(PRESET_IDS) == ["ink", "sky", "ink_center", "night", "night_sky", "ink_line"]
    looks = set()
    for p in presets:
        style = CaptionStyle.model_validate(p["style"])
        assert style.preset == p["id"] and p["name"]
        assert (HYPERFRAMES_PRESETS / p["hyperframes_skin"] / "caption-skin.html").is_file()
        looks.add(json.dumps({k: v for k, v in p["style"].items() if k != "preset"}, sort_keys=True))
        # one family: geometric bold, no outline, no box, word reveal over a fade, at most two lines
        assert style.font == "geometric" and style.weight == "bold" and style.reveal == "word"
        assert style.outline_color is None and style.outline_width == 0 and style.box_color is None
        assert style.scrim in ("fade_light", "fade_dark") and style.max_lines <= 2 and style.highlight_color
    assert len(looks) == 6
    by_id = {p["id"]: p["style"] for p in presets}
    ink = by_id["ink"]
    assert (ink["text_color"], ink["highlight_color"], ink["align"], ink["scrim"], ink["max_lines"]) == \
        ("#0F172A", "#94A3B8", "left", "fade_light", 2)
    assert by_id["night"]["text_color"] == "#FFFFFF" and by_id["night"]["scrim"] == "fade_dark"
    assert by_id["sky"]["highlight_color"] == "#0EA5E9" and by_id["ink_center"]["align"] == "center"
    assert by_id["ink_line"]["max_lines"] == 1
    assert preset_style("nope").preset == "ink"  # unknown id -> the default look


def test_legacy_preset_ids_still_validate_and_old_styles_keep_their_defaults():
    old = CaptionStyle.model_validate({**STYLE, "preset": "karaoke"})
    assert (old.align, old.reveal, old.scrim, old.max_lines) == ("center", "line", "none", 1)


def test_presets_endpoint_requires_auth_and_matches_contract(client):
    r = client.get("/v1/caption-styles/presets")
    assert r.status_code == 200
    body = r.json()
    assert list(body) == ["presets"] and [p["id"] for p in body["presets"]] == list(PRESET_IDS)
    for p in body["presets"]:
        assert set(p) == {"id", "name", "style"}  # hyperframes_skin is internal
        CaptionStyle.model_validate(p["style"])
    assert client.get("/v1/caption-styles/presets", headers={"Authorization": ""}).status_code == 401


# =========================================================================== saved style
def test_saved_caption_style_roundtrip_validation_and_isolation(client):
    assert client.get("/v1/me/caption-style").json() == {"style": None}
    r = client.put("/v1/me/caption-style", json={"style": {**STYLE, "text_color": "#abcdef"}})
    assert r.status_code == 200 and r.json()["style"]["text_color"] == "#ABCDEF"
    assert client.get("/v1/me/caption-style").json()["style"] == {**STYLE, "text_color": "#ABCDEF"}
    r = client.put("/v1/me/caption-style", json={"style": preset_style("night").model_dump()})
    assert r.json()["style"]["preset"] == "night"
    assert client.get("/v1/me/caption-style").json()["style"]["preset"] == "night"
    assert client.put("/v1/me/caption-style", json={"style": {**STYLE, "text_color": "red"}}).status_code == 422
    assert client.put("/v1/me/caption-style", json={"style": STYLE, "extra": 1}).status_code == 422
    assert client.put("/v1/me/caption-style", json=STYLE).status_code == 422  # must be wrapped in {"style": ...}
    assert client.get("/v1/me/caption-style", headers={"Authorization": ""}).status_code == 401

    from server.db.session import get_sessionmaker
    from server.services.caption_styles import get_user_style

    with get_sessionmaker()() as s:
        assert get_user_style(s, "someone-else") is None
        assert get_user_style(s, "dev").preset == "night"


# =========================================================================== synthetic screenshots
FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
]


def _font(size: int):
    for cand in FONT_CANDIDATES:
        if Path(cand).is_file():
            return ImageFont.truetype(cand, size)
    return ImageFont.load_default(size)  # Pillow's bundled scalable font


def _scene(w: int = 1080, h: int = 1920, noise: float = 4.0) -> Image.Image:
    """A stand-in video frame: soft gradient, mild sensor noise and a skin-tone blob where a face would be."""
    y = np.linspace(0, 1, h)[:, None, None]
    x = np.linspace(0, 1, w)[None, :, None]
    base = np.concatenate([60 + 60 * y + 0 * x, 90 + 40 * x + 0 * y, 120 + 30 * y * x], axis=2)
    base = base + np.random.default_rng(0).normal(0, noise, base.shape)
    img = Image.fromarray(np.clip(base, 0, 255).astype(np.uint8))
    ImageDraw.Draw(img).ellipse((300, 300, 800, 900), fill=(180, 140, 110))
    return img


def _words(img: Image.Image, parts: list[tuple[str, str]], cy: int, size: int, stroke: int = 0, stroke_fill=None):
    d, f = ImageDraw.Draw(img), _font(size)
    space = d.textlength(" ", font=f)
    x = (img.width - sum(d.textlength(t, font=f) for t, _ in parts) - space * (len(parts) - 1)) / 2
    for text, color in parts:
        d.text((x, cy), text, font=f, fill=color, anchor="lm", stroke_width=stroke, stroke_fill=stroke_fill)
        x += d.textlength(text, font=f) + space


def _encode(img: Image.Image, fmt: str = "PNG") -> bytes:
    buf = io.BytesIO()
    img.save(buf, fmt)
    return buf.getvalue()


def _rgb(hex_color: str) -> np.ndarray:
    return np.array([int(hex_color[i:i + 2], 16) for i in (1, 3, 5)], dtype=float)


def _close(hex_color: str | None, expected: str, tol: float = 40.0) -> bool:
    return hex_color is not None and float(np.linalg.norm(_rgb(hex_color) - _rgb(expected))) <= tol


@pytest.fixture(autouse=True)
def _no_tesseract(monkeypatch):
    """Analyzer tests are deterministic: OCR is off unless a test opts in by faking the binary."""
    monkeypatch.setattr(analyzer, "_tesseract", lambda: None)


def test_analyzer_white_text_black_outline_bottom():
    img = _scene()
    _words(img, [("This", "white"), ("serum", "white"), ("changed", "white"), ("everything", "white")], 1560, 72,
           stroke=6, stroke_fill="black")
    out = analyzer.analyze_caption_image(_encode(img))
    s = out["style"]
    assert s.position == "bottom"
    assert _close(s.text_color, "#FFFFFF") and _close(s.outline_color, "#000000")
    assert 2.0 <= s.outline_width <= 8.0
    assert s.box_color is None and s.highlight_color is None
    assert s.preset == "custom" and s.font == "sans" and not s.uppercase
    assert s.size == "m" and 3 <= s.max_words <= 4
    assert out["method"] == "local" and 0.5 <= out["confidence"] <= 1.0 and out["notes"]


def test_analyzer_dark_text_on_white_box_middle():
    img = _scene()
    ImageDraw.Draw(img).rounded_rectangle((180, 900, 900, 1020), radius=16, fill="white")
    _words(img, [("Dark", "#111111"), ("on", "#111111"), ("white", "#111111")], 960, 64)
    s = analyzer.analyze_caption_image(_encode(img))["style"]
    assert s.position == "middle"
    assert _close(s.box_color, "#FFFFFF", 20) and s.box_opacity >= 0.9
    assert _close(s.text_color, "#111111")
    assert s.outline_color is None and s.highlight_color is None


def test_analyzer_semi_transparent_box_over_busy_frame():
    base = _scene(noise=18).convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    ImageDraw.Draw(overlay).rectangle((160, 1380, 920, 1500), fill=(0, 0, 0, 153))  # 60 % black
    img = Image.alpha_composite(base, overlay).convert("RGB")
    _words(img, [("semi", "white"), ("clear", "white"), ("box", "white")], 1440, 64)
    s = analyzer.analyze_caption_image(_encode(img))["style"]
    assert s.position == "bottom" and _close(s.text_color, "#FFFFFF")
    assert _close(s.box_color, "#000000", 60) and 0.4 <= s.box_opacity <= 0.85


def test_analyzer_yellow_highlighted_word_and_uppercase_jpeg():
    img = _scene()
    _words(img, [("WAIT", "white"), ("FOR", "#FFD60A"), ("IT", "white")], 1500, 80, stroke=6, stroke_fill="black")
    s = analyzer.analyze_caption_image(_encode(img, "JPEG"))["style"]
    assert _close(s.highlight_color, "#FFD60A", 50)
    assert _close(s.text_color, "#FFFFFF") and _close(s.outline_color, "#000000")
    assert s.position == "bottom" and s.uppercase is True and s.max_words == 3


def test_analyzer_equal_luminance_red_highlight_on_two_lines_webp():
    img = _scene()
    _words(img, [("two", "white"), ("lines", "white")], 1400, 72)
    _words(img, [("of", "white"), ("RED", "#FF3B30"), ("text", "white")], 1490, 72)
    s = analyzer.analyze_caption_image(_encode(img, "WEBP"))["style"]
    assert _close(s.highlight_color, "#FF3B30", 50) and _close(s.text_color, "#FFFFFF")
    assert s.outline_color is None and s.box_color is None and s.position == "bottom"


def test_analyzer_top_position_and_no_text():
    img = _scene()
    _words(img, [("up", "white"), ("here", "white")], 200, 72, stroke=6, stroke_fill="black")
    assert analyzer.analyze_caption_image(_encode(img))["style"].position == "top"

    blank = analyzer.analyze_caption_image(_encode(Image.new("RGB", (540, 960), (40, 40, 40))))
    assert blank["confidence"] <= 0.1 and blank["notes"] and blank["style"].preset == "custom"


def test_analyzer_uses_tesseract_when_present_for_case_and_word_count(monkeypatch):
    img = _scene()
    _words(img, [("big", "white"), ("caps", "white")], 1500, 72, stroke=6, stroke_fill="black")
    calls = []

    def fake_run(cmd, input, capture_output, timeout, check):  # noqa: A002 - mirrors subprocess.run's keyword
        calls.append((cmd, timeout))
        assert cmd[1:3] == ["stdin", "stdout"] and input.startswith(b"\x89PNG")  # image only ever goes via stdin
        return SimpleNamespace(returncode=0, stdout=b"BIG BOLD CAPS HERE NOW\n")

    monkeypatch.setattr(analyzer, "_tesseract", lambda: "/usr/bin/tesseract")
    monkeypatch.setattr(analyzer.subprocess, "run", fake_run)
    out = analyzer.analyze_caption_image(_encode(img))
    assert calls and calls[0][1] == analyzer.OCR_TIMEOUT_SECONDS
    assert out["style"].uppercase is True and out["style"].max_words == 5
    assert any("read on-device" in n for n in out["notes"])


def test_analyzer_rejects_non_images_and_bombs():
    with pytest.raises(analyzer.CaptionImageError):
        analyzer.analyze_caption_image(b"not an image at all")
    with pytest.raises(analyzer.CaptionImageError):
        analyzer.analyze_caption_image(_encode(Image.new("RGB", (100, 100)), "GIF"))
    with pytest.raises(analyzer.CaptionImageError):
        analyzer.analyze_caption_image(_encode(Image.new("RGB", (20, 20))))
    huge = _encode(Image.new("1", (8000, 6000)))  # small file, huge canvas
    with pytest.raises(analyzer.CaptionImageError):
        analyzer.analyze_caption_image(huge)


# =========================================================================== analyze endpoint
def _post_image(client, data: bytes, content_type: str = "image/png", field: str = "image", filename: str = "s.png"):
    return client.post("/v1/caption-styles/analyze", files={field: (filename, data, content_type)})


def test_analyze_endpoint_happy_path_and_never_touches_storage(client, env):
    img = _scene()
    _words(img, [("Hello", "white"), ("there", "white")], 1560, 72, stroke=6, stroke_fill="black")
    r = _post_image(client, _encode(img))
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"style", "confidence", "method", "notes"} and body["method"] == "local"
    assert body["style"]["position"] == "bottom" and 0 <= body["confidence"] <= 1
    CaptionStyle.model_validate(body["style"])
    # generic octet-stream (what some mobile HTTP clients send) is accepted when the bytes really are an image
    assert _post_image(client, _encode(img, "WEBP"), "application/octet-stream", filename="x").status_code == 200
    storage = env["tmp"] / "storage"
    assert not storage.exists() or not any(p.is_file() for p in storage.rglob("*"))


def test_analyze_endpoint_rejections(client):
    png = _encode(Image.new("RGB", (200, 200), (10, 10, 10)))
    gif = _encode(Image.new("RGB", (200, 200)), "GIF")
    r = _post_image(client, gif, "image/gif", filename="a.gif")
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_REQUEST"
    assert _post_image(client, gif, "image/png").status_code == 422  # lying content type: bytes are sniffed
    assert _post_image(client, png, "text/plain").status_code == 422
    assert _post_image(client, png, field="file").status_code == 422
    assert _post_image(client, b"", "image/png").status_code == 422
    assert client.post("/v1/caption-styles/analyze", json={"image": "x"}).status_code == 422
    big = b"\x89PNG\r\n\x1a\n" + b"\0" * (8 * 1024 * 1024 + 10)
    r = _post_image(client, big)
    assert r.status_code == 413 and r.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"
    assert client.post("/v1/caption-styles/analyze", files={"image": ("a.png", png, "image/png")},
                       headers={"Authorization": ""}).status_code == 401


def test_analyze_endpoint_is_rate_limited(client):
    png = _encode(Image.new("RGB", (200, 200), (10, 10, 10)))
    codes = [_post_image(client, png).status_code for _ in range(21)]
    assert codes[:20] == [200] * 20 and codes[20] == 429


# =========================================================================== edits plumbing
def _gen(edit_id: str):
    from server.db.models import Generation
    from server.db.session import get_sessionmaker

    with get_sessionmaker()() as s:
        return s.get(Generation, uuid.UUID(edit_id))


def test_edit_stores_explicit_style_or_falls_back_to_saved_style(client, upload_asset):
    a = upload_asset()
    plain = _create(client, [a["id"]])
    assert plain.status_code == 202
    meta = _gen(plain.json()["id"]).meta
    assert "caption_style" not in meta and "captions" not in meta  # old shape when nothing is set

    explicit = _create(client, [a["id"]], caption_style=STYLE, captions=True)
    assert explicit.status_code == 202, explicit.text
    meta = _gen(explicit.json()["id"]).meta
    assert meta["caption_style"] == STYLE and meta["captions"] is True

    client.put("/v1/me/caption-style", json={"style": preset_style("sky").model_dump()})
    saved = _create(client, [a["id"]])
    assert _gen(saved.json()["id"]).meta["caption_style"]["preset"] == "sky"
    override = _create(client, [a["id"]], caption_style=preset_style("night").model_dump(), captions=False)
    meta = _gen(override.json()["id"]).meta
    assert meta["caption_style"]["preset"] == "night" and meta["captions"] is False

    assert _create(client, [a["id"]], caption_style={**STYLE, "text_color": "#12"}).status_code == 422
    assert _create(client, [a["id"]], captions="sometimes").status_code == 422


def test_old_request_fingerprints_are_unchanged_and_new_fields_are_fingerprinted(client, upload_asset):
    from server.schemas.edit import EditCreate
    from server.services.generation_service import fingerprint_obj

    a = upload_asset()
    first = _create(client, [a["id"]], key="legacy")
    req = EditCreate(asset_ids=[a["id"]], instruction=INSTRUCTION)
    old_body = req.model_dump(mode="json", exclude={"project_name", "caption_style", "captions", "script", "director"})
    assert _gen(first.json()["id"]).meta["request_fingerprint"] == fingerprint_obj(old_body)
    replay = _create(client, [a["id"]], key="legacy", caption_style=None, captions=None)
    assert replay.status_code == 202 and replay.json() == first.json()
    assert _create(client, [a["id"]], key="legacy", captions=True).status_code == 409
    assert _create(client, [a["id"]], key="legacy", caption_style=STYLE).status_code == 409


def test_revisions_and_variants_inherit_the_root_caption_style(client, upload_asset):
    from server.db.models import Generation
    from server.db.session import get_sessionmaker

    a = upload_asset()
    root_id = _create(client, [a["id"]], caption_style=STYLE, captions=True).json()["id"]
    with get_sessionmaker()() as s:
        s.get(Generation, uuid.UUID(root_id)).status = "completed"
        s.commit()
    client.put("/v1/me/caption-style", json={"style": preset_style("ink_line").model_dump()})  # must NOT leak in
    rev = client.post(f"/v1/edits/{root_id}/instructions", json={"instruction": "Make it shorter please"})
    restore = client.post(f"/v1/edits/{root_id}/restore", json={"source": 0, "start": 0.0, "end": 1.0})
    variants = client.post(f"/v1/edits/{root_id}/variants", json={"count": 2})
    assert rev.status_code == restore.status_code == variants.status_code == 202
    ids = [rev.json()["id"], restore.json()["id"], *[v["id"] for v in variants.json()["items"]]]
    for gid in ids:
        meta = _gen(gid).meta
        assert meta["caption_style"] == STYLE and meta["captions"] is True


def test_worker_carries_style_into_job_context_and_runner_spec(client, upload_asset, env, tmp_path, monkeypatch):
    from server.runtime.base import RuntimeResult
    from server.runtime.local_edit_runtime import LocalEditRuntime, _Proc
    from server.worker.tasks import execute_generation

    a = upload_asset()
    eid = _create(client, [a["id"]], instruction="Remove awkward pauses please.", caption_style=STYLE,
                  captions=True).json()["id"]
    seen = {}

    class Capture:
        name = "capture"

        def plan_stages(self, ctx):
            return None

        def run_generation(self, ctx):
            seen["ctx"] = ctx
            return RuntimeResult("failed", error_code="GENERATION_FAILED", detail="test stop")

    execute_generation(eid, settings=env["settings"], runtime=Capture(), shutdown_requested=lambda: False)
    ctx = seen["ctx"]
    assert ctx.caption_style == STYLE and ctx.captions is True

    runtime = LocalEditRuntime(env["settings"])
    plan = runtime.build_plan(ctx)
    assert plan.captions is True and "captions" in plan.recognized  # forced on: the instruction never asked
    ctx.captions = False
    ctx.prompt = "Add captions and remove pauses."
    assert runtime.build_plan(ctx).captions is False  # explicit off wins over the instruction
    ctx.captions = True

    specs = []
    proc = _Proc()
    proc.event = {"ok": True}
    monkeypatch.setattr(runtime, "_spawn", lambda c, module, spec, **k: specs.append(spec) or proc)
    for p in ctx.source_files:
        assert Path(p).is_file()
    runtime.run_generation(ctx)
    assert specs[-1]["caption_style"] == STYLE and specs[-1]["plan"]["captions"] is True

    ctx.caption_style = None
    runtime.run_generation(ctx)
    assert "caption_style" not in specs[-1]  # default captions: runner spec shape unchanged


def test_runner_passes_style_and_frame_size_to_add_captions(tmp_path, monkeypatch):
    from server.runtime import local_edit_runner as runner
    from server.services.edit_planner import plan_edit

    trimmer = SimpleNamespace(execute=lambda op: SimpleNamespace(success=True))
    monkeypatch.setitem(sys.modules, "tools.video.video_trimmer", SimpleNamespace(VideoTrimmer=lambda: trimmer))
    for name in ("ff", "normalize", "detect_face_crop_offset"):
        monkeypatch.setattr(runner, name, lambda *a, **k: None)
    monkeypatch.setattr(runner, "find_font", lambda *a: None)
    monkeypatch.setattr(runner, "probe", lambda p: {"duration": 5.0, "has_audio": True})
    captions = Mock(return_value=True)
    monkeypatch.setattr(runner, "add_captions", captions)
    spec = {"project_dir": str(tmp_path), "project_id": "p", "pipeline": "app-cinematic", "aspect_ratio": "9:16",
            "sources": ["one.mp4"], "plan": plan_edit("Keep all footage.", captions=True).to_dict(),
            "caption_style": STYLE}
    assert runner.run(spec)["insights"] == {"captions_added": True}
    args = captions.call_args.args
    assert args[2] == STYLE and args[3] == runner.DIMS["9:16"]
    spec.pop("caption_style")
    runner.run(spec)
    assert len(captions.call_args.args) == 2  # unstyled: the original SRT call, unchanged


# =========================================================================== ASS generation (no ffmpeg needed)
WORDS = [
    {"text": "so", "start": 1.00, "end": 1.20}, {"text": "this", "start": 1.25, "end": 1.50},
    {"text": "{bad}\\N", "start": 1.55, "end": 1.90}, {"text": "works", "start": 1.95, "end": 2.43},
    {"text": "great", "start": 2.50, "end": 3.00},
]


def test_hex_to_ass_colour_and_alpha():
    assert caption_ass.hex_to_ass("#FFD60A") == "&H000AD6FF"
    assert caption_ass.hex_to_ass("#112233", 0.0) == "&HFF332211"
    assert caption_ass.hex_to_ass("#000000", 0.5) == "&H80000000"
    assert caption_ass.ass_timestamp(3661.239) == "1:01:01.24" and caption_ass.ass_timestamp(-1) == "0:00:00.00"
    with pytest.raises(ValueError):
        caption_ass.hex_to_ass("#FFF")


def _style_fields(ass: str) -> dict:
    fmt = re.search(r"^Format: (Name, Fontname.*)$", ass, re.M).group(1).split(", ")
    values = re.search(r"^Style: (.*)$", ass, re.M).group(1).split(",")
    assert len(fmt) == len(values) == 23
    return dict(zip(fmt, values))


def _dialogues(ass: str) -> list[list[str]]:
    return [line.split(",", 9) for line in ass.splitlines() if line.startswith("Dialogue:")]


def test_ass_style_line_outline_alignment_font_and_scaling():
    from server.runtime.local_edit_runner import build_styled_cues

    cues = build_styled_cues(WORDS, 3)
    ass = caption_ass.build_ass(cues, STYLE, 720, 1280)
    assert "PlayResX: 720" in ass and "PlayResY: 1280" in ass and "ScaledBorderAndShadow: yes" in ass
    f = _style_fields(ass)
    assert f["Fontname"] == "DejaVu Sans" and f["Bold"] == "-1"
    assert f["PrimaryColour"] == "&H000AD6FF" and f["SecondaryColour"] == "&H00FFFFFF"  # karaoke: spoken = highlight
    assert f["OutlineColour"] == "&H00000000" and f["BorderStyle"] == "1"
    assert float(f["Outline"]) == pytest.approx(3.0 * 720 / 1080, abs=0.05)
    assert int(f["Fontsize"]) == round(72 * 720 / 1080) and f["Alignment"] == "2"
    assert int(f["MarginV"]) == round(1280 * caption_ass.EDGE_MARGIN_FRACTION)

    for position, align in [("bottom", "2"), ("middle", "5"), ("top", "8")]:
        assert _style_fields(caption_ass.build_ass(cues, {**STYLE, "position": position}, 1080, 1920))["Alignment"] == align
    for font, family in [("sans", "DejaVu Sans"), ("condensed", "DejaVu Sans Condensed"), ("serif", "Liberation Serif"),
                         ("rounded", "Noto Sans")]:
        assert _style_fields(caption_ass.build_ass(cues, {**STYLE, "font": font}, 1080, 1920))["Fontname"] == family
    assert _style_fields(caption_ass.build_ass(cues, {**STYLE, "weight": "regular"}, 1080, 1920))["Bold"] == "0"
    assert _style_fields(caption_ass.build_ass(cues, {**STYLE, "weight": "black"}, 1080, 1920))["Bold"] == "-1"
    sizes = [int(_style_fields(caption_ass.build_ass(cues, {**STYLE, "size": s}, 1080, 1920))["Fontsize"]) for s in "sml"]
    assert sizes == sorted(sizes) and sizes[1] == 72


def test_ass_box_style_uses_border_style_3_with_box_alpha():
    boxed = {**STYLE, "box_color": "#FFFFFF", "box_opacity": 0.75, "outline_color": None, "highlight_color": None,
             "text_color": "#111111"}
    f = _style_fields(caption_ass.build_ass([], boxed, 1080, 1920))
    assert f["BorderStyle"] == "3" and f["OutlineColour"] == "&H40FFFFFF" and f["BackColour"] == "&H40FFFFFF"
    assert f["PrimaryColour"] == f["SecondaryColour"] == "&H00111111" and float(f["Outline"]) > 0


def test_ass_karaoke_timings_grouping_uppercase_and_escaping():
    from server.runtime.local_edit_runner import build_styled_cues

    cues = build_styled_cues(WORDS, 3)
    assert [len(c["words"]) for c in cues] == [3, 2]  # max_words groups
    ass = caption_ass.build_ass(cues, {**STYLE, "uppercase": True}, 1080, 1920)
    d = _dialogues(ass)
    assert [x[1:3] for x in d] == [["0:00:01.00", "0:00:01.90"], ["0:00:01.95", "0:00:03.00"]]
    first, second = d[0][9], d[1][9]
    ks = [int(k) for k in re.findall(r"\{\\k(\d+)\}", first)]
    assert ks == [25, 30, 35]  # start->next start, last word start->end; sums to the cue length exactly
    assert sum(ks) == 90
    assert [int(k) for k in re.findall(r"\{\\k(\d+)\}", second)] == [55, 50]
    assert "SO" in first and "THIS" in first and "WORKS" in second  # uppercase applied
    # transcribed braces / backslashes can never become override tags or line breaks
    assert first.count("{") == 3 and "\\N" not in first and "(BAD)" in first

    plain = caption_ass.build_ass(cues, {**STYLE, "highlight_color": None}, 1080, 1920)
    assert "\\k" not in plain and _dialogues(plain)[1][9] == "works great"
    f = _style_fields(plain)
    assert f["PrimaryColour"] == f["SecondaryColour"] == "&H00FFFFFF"


def test_styled_cues_respect_pauses_and_the_srt_path_is_unchanged():
    from server.runtime.local_edit_runner import build_caption_cues, build_styled_cues

    words = [{"text": "a", "start": 0.0, "end": 0.2}, {"text": "b", "start": 0.25, "end": 0.4},
             {"text": "c", "start": 2.0, "end": 2.2}]  # 1.6 s pause
    assert [len(c["words"]) for c in build_styled_cues(words, 6)] == [2, 1]
    assert [len(c["words"]) for c in build_styled_cues(words, 1)] == [1, 1, 1]
    assert build_caption_cues(words) == [{"start": 0.0, "end": 0.4, "text": "a b"}, {"start": 2.0, "end": 2.2, "text": "c"}]


needs_libass = pytest.mark.skipif(not shutil.which("ffmpeg") or not _ffmpeg_has_libass(),
                                  reason="ffmpeg with libass (subtitles filter) required")


@needs_libass
@pytest.mark.parametrize("preset_id", ["ink", "night", "sky"])
def test_libass_burns_the_generated_ass_file(tmp_path, preset_id):
    from server.runtime.local_edit_runner import write_styled_ass

    style = preset_style(preset_id).model_dump()
    words = [{"text": "real", "start": 0.1, "end": 0.5}, {"text": "captions", "start": 0.55, "end": 1.2},
             {"text": "here", "start": 1.25, "end": 1.8}]
    assert write_styled_ass(words, style, tmp_path / "captions.ass", 360, 640)
    common = ["-f", "lavfi", "-i", "color=c=0x406080:s=360x640:r=10:d=2"]
    subprocess.run(["ffmpeg", "-y", "-v", "error", *common, "-vf", "subtitles=captions.ass", "-pix_fmt", "rgb24",
                    "-frames:v", "1", "-ss", "1.0", "-f", "rawvideo", "with.raw"], cwd=tmp_path, check=True)
    subprocess.run(["ffmpeg", "-y", "-v", "error", *common, "-pix_fmt", "rgb24", "-frames:v", "1", "-ss", "1.0",
                    "-f", "rawvideo", "without.raw"], cwd=tmp_path, check=True)
    a = np.frombuffer((tmp_path / "with.raw").read_bytes(), np.uint8).astype(int)
    b = np.frombuffer((tmp_path / "without.raw").read_bytes(), np.uint8).astype(int)
    assert a.shape == b.shape and np.abs(a - b).mean() > 0.5  # something was really drawn



# =========================================================================== word reveal (second preset set)
SENTENCE = [{"text": t, "start": round(0.1 + i * 0.3, 2), "end": round(0.1 + i * 0.3 + 0.25, 2)}
            for i, t in enumerate("It's perfectly stretchy. They dry super quick and feel great on long runs".split())]


def test_word_reveal_pages_fit_the_frame_and_never_exceed_max_lines():
    style = preset_style("ink").model_dump()
    pages = caption_ass.layout_pages(SENTENCE, style, 1080, 1920)
    assert [w["text"] for p in pages for ln in p for w in ln] == [w["text"] for w in SENTENCE]  # nothing lost/reordered
    size = caption_ass.font_px(style, 1080, 1920)
    avail = 1080 - 2 * caption_ass.side_margin(style, 1080)
    for page in pages:
        assert 1 <= len(page) <= 2
        for line in page:
            assert caption_ass.text_width(" ".join(w["text"] for w in line), style, size) <= avail
    one = caption_ass.layout_pages(SENTENCE, preset_style("ink_line").model_dump(), 1080, 1920)
    assert all(len(p) == 1 for p in one)
    # a long pause always starts a new page
    paused = SENTENCE[:2] + [{**SENTENCE[2], "start": 5.0, "end": 5.3}]
    assert len(caption_ass.layout_pages(paused, style, 1080, 1920)) == 2


def test_word_reveal_events_colour_spoken_current_and_hide_later_words():
    style = preset_style("ink").model_dump()
    ass = caption_ass.build_ass([{"start": 0, "end": 9, "words": SENTENCE}], style, 1080, 1920)
    assert "WrapStyle: 2" in ass
    f = _style_fields(ass)
    assert f["Fontname"] == "Plus Jakarta Sans" and f["Alignment"] == "1" and f["Outline"] == "0" and f["BorderStyle"] == "1"
    d = _dialogues(ass)
    first = d[0][9]
    ink, soft = "\\1c&H2A170F&", "\\1c&HB8A394&"  # #0F172A and #94A3B8 as ASS BGR
    assert soft in first and ink not in first and first.count("\\1a&HFF&") >= 1  # word 1 current, rest hidden
    second = d[1][9]
    assert second.index(ink) < second.index(soft)  # word 1 spoken (ink), word 2 current (soft)
    # timings follow the words and never overlap
    starts = [caption_ass.ass_timestamp(w["start"]) for w in SENTENCE[:3]]
    assert [x[1] for x in d[:3]] == starts
    times = [(x[1], x[2]) for x in d]
    assert all(a[1] <= b[0] for a, b in zip(times, times[1:]))
    # every word appears in every event of its page (hidden ones keep their space, so nothing shifts)
    assert all(t in first for t in ("It's", "perfectly"))


def test_scrim_png_fades_from_clear_to_mostly_opaque(tmp_path):
    from PIL import Image

    from server.runtime.local_edit_runner import write_scrim

    assert not write_scrim("none", tmp_path / "x.png", 90, 160)
    assert write_scrim("fade_light", tmp_path / "s.png", 90, 160)
    a = np.asarray(Image.open(tmp_path / "s.png"))[..., 3]
    assert a[:70].max() == 0 and a[-1].min() > 200 and np.all(np.diff(a[:, 0].astype(int)) >= 0)
