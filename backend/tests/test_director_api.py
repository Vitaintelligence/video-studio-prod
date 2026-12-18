"""Auto Director through the API, the worker and the local_edit runtime.

* request validation / fingerprints / billing (mock runtime, no media)
* runtime wiring with the helper processes stubbed (spec handed to the renderer, restores, fallback)
* one real end-to-end run on speech (faster-whisper + ffmpeg), including a restore - skipped when either is missing
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from server.db.models import Generation
from server.db.session import get_sessionmaker
from server.runtime.base import JobContext, RuntimeResult
from server.runtime.local_edit_runtime import LocalEditRuntime, _Proc
from server.runtime.mock_runtime import MockRuntime
from server.runtime.router_runtime import EditRouterRuntime
from server.services.director import Source, direct, timeline_of
from server.worker.tasks import execute_generation
from tests.test_director import S1, S2, S3, SCRIPT, say

INSTRUCTION = "Auto Director: make my scripted take into a finished video."


def _create(client, asset_ids, key=None, **over):
    body = {"asset_ids": asset_ids, "instruction": INSTRUCTION, "aspect_ratio": "9:16", **over}
    return client.post("/v1/edits", json=body, headers={"Idempotency-Key": key or uuid.uuid4().hex})


def _gen(edit_id) -> Generation:
    with get_sessionmaker()() as s:
        return s.get(Generation, uuid.UUID(str(edit_id)))


def _cut():
    words, dur = say("This serum is", 0.9, S1, 0.4, "um", 0.3, S2, 2.0, S3)
    return direct(SCRIPT, [Source(words, dur)])


# ------------------------------------------------------------------------------------------------ API contract
def test_script_is_validated(client, upload_asset):
    a = upload_asset()
    assert _create(client, [a["id"]], script={"sentences": []}).status_code == 422
    assert _create(client, [a["id"]], script={"sentences": ["ok"] * 41}).status_code == 422
    assert _create(client, [a["id"]], script={"sentences": ["   "]}).status_code == 422
    assert _create(client, [a["id"]], script={"sentences": ["x" * 301]}).status_code == 422
    assert _create(client, [a["id"]], script={"sentences": ["x" * 200] * 21}).status_code == 422  # > 4000 chars
    assert _create(client, [a["id"]], script={"sentences": ["fine"], "extra": 1}).status_code == 422
    assert _create(client, [a["id"]], script={"sentences": ["One line."]}).status_code == 202


def test_script_is_stored_fingerprinted_and_charged_like_any_edit(client, upload_asset):
    a = upload_asset()
    before = client.get("/v1/me/account").json()["credits"]["balance"]
    plain = _create(client, [a["id"]])
    after_plain = client.get("/v1/me/account").json()["credits"]["balance"]
    r = _create(client, [a["id"]], key="dir-1", script={"sentences": ["  Line one.  ", "Line\ttwo!"]})
    after_dir = client.get("/v1/me/account").json()["credits"]["balance"]
    assert plain.status_code == r.status_code == 202
    assert before - after_plain == after_plain - after_dir > 0  # a director edit costs exactly what an edit costs
    meta = _gen(r.json()["id"]).meta
    assert meta["script"] == ["Line one.", "Line two!"] and "director_mode" not in meta
    assert "script" not in _gen(plain.json()["id"]).meta
    # idempotent replay; a different script under the same key is a conflict
    again = _create(client, [a["id"]], key="dir-1", script={"sentences": ["Line one.", "Line two!"]})
    assert again.status_code == 202 and again.json()["id"] == r.json()["id"]
    assert client.get("/v1/me/account").json()["credits"]["balance"] == after_dir
    assert _create(client, [a["id"]], key="dir-1", script={"sentences": ["Other."]}).status_code == 409
    assert _create(client, [a["id"]], key="dir-1", script={"sentences": ["Line one.", "Line two!"]},
                   director=False).status_code == 409
    off = _create(client, [a["id"]], script={"sentences": ["x."]}, director=False)
    assert _gen(off.json()["id"]).meta["director_mode"] is False


def test_omitted_fields_keep_the_old_fingerprint(client, upload_asset):
    a = upload_asset()
    first = _create(client, [a["id"]], key="legacy")
    replay = _create(client, [a["id"]], key="legacy", script=None, director=None)
    assert replay.status_code == 202 and replay.json()["id"] == first.json()["id"]


class _DirectorStubRuntime(MockRuntime):
    """Renders the mock video, and reports a director cut like LocalEditRuntime does. Records every ctx."""

    def __init__(self):
        super().__init__(stage_delay_seconds=0.0)
        self.ctxs: list[JobContext] = []

    def run_generation(self, ctx):
        self.ctxs.append(ctx)
        res = super().run_generation(ctx)
        cut = _cut()
        res.director, res.kept_ranges = cut, timeline_of(cut)
        res.insights = {"director": True, "false_starts_removed": 1}
        return res


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")
def test_cut_list_is_returned_and_any_removed_span_restores_through_the_api(client, upload_asset, env):
    a = upload_asset()
    eid = _create(client, [a["id"]], script={"sentences": SCRIPT}).json()["id"]
    rt = _DirectorStubRuntime()
    assert execute_generation(eid, settings=env["settings"], runtime=rt, shutdown_requested=lambda: False) == "completed"
    assert rt.ctxs[0].script == SCRIPT and rt.ctxs[0].director is None

    st = client.get(f"/v1/edits/{eid}").json()
    d = st["director"]
    assert d["before_seconds"] > d["after_seconds"] > 0
    assert {x["reason"] for x in d["removed"]} >= {"false_start", "filler", "silence"}
    assert [k["sentence"] for k in d["kept"] if k["kind"] == "script"] == [0, 1, 2]
    assert [s["chosen"] for s in d["sentences"]] == ["a2", "a3", "a4"]
    assert st["kept_ranges"] == [{"source": 0, "start": k["start"], "end": k["end"]} for k in d["kept"]]
    assert st["insights"]["director"] is True

    fs = next(x for x in d["removed"] if x["reason"] == "false_start")
    r = client.post(f"/v1/edits/{eid}/restore", json={k: fs[k] for k in ("source", "start", "end")})
    assert r.status_code == 202
    rev = r.json()["id"]
    meta = _gen(rev).meta
    assert meta["script"] == SCRIPT and meta["restore_ranges"] == [{k: fs[k] for k in ("source", "start", "end")}]
    assert execute_generation(rev, settings=env["settings"], runtime=rt, shutdown_requested=lambda: False) == "completed"
    assert rt.ctxs[1].script == SCRIPT and rt.ctxs[1].restore_ranges == meta["restore_ranges"]
    # an edit without a script has no director block
    plain = _create(client, [a["id"]]).json()["id"]
    assert client.get(f"/v1/edits/{plain}").json()["director"] is None


def test_revisions_and_variants_inherit_the_script(client, upload_asset):
    a = upload_asset()
    root = _create(client, [a["id"]], script={"sentences": SCRIPT}, director=True).json()["id"]
    with get_sessionmaker()() as s:
        s.get(Generation, uuid.UUID(root)).status = "completed"
        s.commit()
    rev = client.post(f"/v1/edits/{root}/instructions", json={"instruction": "Make it warmer"}).json()["id"]
    var = client.post(f"/v1/edits/{root}/variants", json={"count": 1}).json()["items"][0]["id"]
    for gid in (rev, var):
        assert _gen(gid).meta["script"] == SCRIPT and _gen(gid).meta["director_mode"] is True


# ------------------------------------------------------------------------------------------------ runtime wiring
class _StubSpawnRuntime(LocalEditRuntime):
    """LocalEditRuntime with the helper processes replaced: the director 'returns' a synthetic cut and the renderer
    records the spec it was given."""

    def __init__(self, settings, cut, director_ok=True):
        super().__init__(settings)
        self.cut, self.director_ok, self.calls = cut, director_ok, []

    def _spawn(self, ctx, module, spec, *, timeout, cmd_override=None):
        self.calls.append((module, spec))
        p = _Proc()
        if module == "server.runtime.director_runner":
            p.event = {"ok": True, "director": self.cut} if self.director_ok else {"ok": False, "error": "director_failed"}
        elif module == "server.runtime.local_edit_runner":
            p.event = {"ok": True, "warnings": list(spec.get("warnings", [])), "insights": {}, "source_durations_seconds": [9.0]}
        else:
            p.event = {"ok": False}
        return p


def _ctx(tmp_path, **over):
    src = tmp_path / "take.mp4"
    src.write_bytes(b"0")
    base = dict(generation_id="g", project_id="p", project_dir=tmp_path / "proj", engine_dir=tmp_path, pipeline="app-cinematic",
                stages=[], prompt="Make it pop", duration_seconds=30, aspect_ratio="9:16", style=None, voice_enabled=True,
                captions_enabled=True, quality="standard", budget_usd=1.0, kind="edit", source_files=[src],
                duration_explicit=True, script=SCRIPT)
    base.update(over)
    return JobContext(**base)


@pytest.fixture()
def has_whisper(monkeypatch):
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda n, *a: object() if n == "faster_whisper" else real(n, *a))


def test_director_edit_is_local_deterministic_and_hands_the_cut_to_the_renderer(env, tmp_path, has_whisper):
    cut = _cut()
    rt = _StubSpawnRuntime(env["settings"], cut)
    ctx = _ctx(tmp_path)
    router = EditRouterRuntime(env["settings"], rt, agent=object())  # an agent exists but must not be chosen
    plan = rt.build_plan(ctx)
    assert plan.director and not plan.needs_agent and plan.captions and plan.target_duration_seconds is None
    assert router._choose(ctx)[0] is rt
    res = rt.run_generation(ctx)
    assert res.status == "completed"
    modules = [m for m, _ in rt.calls]
    assert modules == ["server.runtime.director_runner", "server.runtime.local_edit_runner"]  # no take_runner, no LLM
    d_spec, r_spec = rt.calls[0][1], rt.calls[1][1]
    assert d_spec["sentences"] == SCRIPT
    assert r_spec["director"] is True and r_spec["timeline"] == timeline_of(cut)
    assert r_spec["plan"]["director"] is True and r_spec["plan"]["remove_silence"] is False
    assert res.director == cut and res.kept_ranges == timeline_of(cut)
    assert res.insights["director"] is True and res.insights["false_starts_removed"] == 1
    assert all(isinstance(v, (int, float, bool)) for v in res.insights.values())


def test_restores_are_merged_into_the_director_cut_in_script_order(env, tmp_path, has_whisper):
    cut = _cut()
    fs = next(x for x in cut["removed"] if x["reason"] == "false_start")
    rt = _StubSpawnRuntime(env["settings"], cut)
    res = rt.run_generation(_ctx(tmp_path, restore_ranges=[{k: fs[k] for k in ("source", "start", "end")}]))
    tl = rt.calls[1][1]["timeline"]
    assert tl[0]["start"] == fs["start"] and len(tl) == len(timeline_of(cut)) + 1
    assert next(x for x in res.director["removed"] if x["reason"] == "false_start")["restored"] is True


def test_director_off_or_no_script_behaves_as_today(env, tmp_path):
    rt = _StubSpawnRuntime(env["settings"], _cut())
    for ctx in (_ctx(tmp_path, director=False), _ctx(tmp_path, script=None)):
        plan = rt.build_plan(ctx)
        assert not plan.director and plan.needs_agent  # "Make it pop" alone is not a deterministic instruction


def test_director_failure_falls_back_to_the_normal_cleanup_with_a_warning(env, tmp_path, has_whisper):
    rt = _StubSpawnRuntime(env["settings"], _cut(), director_ok=False)
    res = rt.run_generation(_ctx(tmp_path))
    assert "director_unavailable" in res.warnings and res.director is None
    assert [m for m, _ in rt.calls][0] == "server.runtime.director_runner"
    assert "server.runtime.take_runner" in [m for m, _ in rt.calls]  # today's best-take cleanup took over


# ------------------------------------------------------------------------------------------------ real media
MESSY = Path(__file__).parent / "fixtures" / "messy_takes.mp4"
MESSY_SCRIPT = ["So I have been using this serum for two weeks and my skin looks amazing.",
                "Use code GLOW for 20% off today."]


def _speech(path: Path) -> str:
    from faster_whisper import WhisperModel

    segs, _ = WhisperModel("base", device="cpu", compute_type="int8").transcribe(
        str(path), language="en", vad_filter=True, condition_on_previous_text=False)
    return " ".join(s.text.strip() for s in segs).lower()


def _duration(path: Path) -> float:
    return float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                                capture_output=True, text=True, check=True).stdout.strip())


@pytest.mark.skipif(not shutil.which("ffmpeg") or importlib.util.find_spec("faster_whisper") is None,
                    reason="ffmpeg + faster-whisper required")
def test_real_speech_end_to_end_with_restore(client, upload_asset, real_engine):
    from server.services.storage import LocalStorage

    settings = real_engine["settings"]
    a = upload_asset(MESSY)
    eid = _create(client, [a["id"]], script={"sentences": MESSY_SCRIPT}, captions=False).json()["id"]
    run = lambda gid: execute_generation(gid, settings=settings, shutdown_requested=lambda: False,  # noqa: E731
                                         runtime=EditRouterRuntime(settings, LocalEditRuntime(settings), None))
    assert run(eid) == "completed"
    st = client.get(f"/v1/edits/{eid}").json()
    out = LocalStorage(settings.local_storage_path).resolve(st["output_url"].split("/media/", 1)[1])
    d = st["director"]
    assert [s["chosen"] is not None for s in d["sentences"]] == [True, True]
    reasons = {x["reason"] for x in d["removed"]}
    assert {"repeat", "false_start", "offscript", "silence"} <= reasons
    said = _speech(out)
    assert said.count("serum") == 1 and "amazing" in said and "today" in said
    for mess in ("wait", "start again", "um", "twin"):
        assert not re.search(r"\b" + re.escape(mess) + r"\b", said), (mess, said)
    dur = _duration(out)
    assert abs(dur - d["after_seconds"]) < 0.3 and dur < 12.0

    aside = next(x for x in d["removed"] if x["reason"] == "offscript" and "again" in x["text"].lower())
    rev = client.post(f"/v1/edits/{eid}/restore", json={k: aside[k] for k in ("source", "start", "end")}).json()["id"]
    assert run(rev) == "completed"
    st2 = client.get(f"/v1/edits/{rev}").json()
    out2 = LocalStorage(settings.local_storage_path).resolve(st2["output_url"].split("/media/", 1)[1])
    said2 = _speech(out2)
    assert "start again" in said2 and said2.count("serum") == 1
    assert _duration(out2) > dur + 1.0
