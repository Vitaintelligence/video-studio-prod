"""Auto Director (server/services/director.py): pure unit tests on synthetic word timelines. No media, no Whisper."""

from __future__ import annotations

import pytest

from server.services import director as d
from server.services.director import Source, apply_restores, direct, timeline_of, tokenize, tokens_match

S1 = "This serum is amazing for dry skin."
S2 = "It soaks in fast and never feels greasy."
S3 = "Honestly, my skin has never looked better!"
SCRIPT = [S1, S2, S3]


def say(*items, start: float = 0.5, wdur: float = 0.28, gap: float = 0.06, probs: dict | None = None):
    """Synthetic faster-whisper words. Strings are spoken word by word; numbers are extra silence (seconds)."""
    words, t = [], start
    for item in items:
        if isinstance(item, (int, float)):
            t += item
            continue
        for tok in item.split():
            words.append({"word": tok, "start": round(t, 3), "end": round(t + wdur, 3),
                          "probability": (probs or {}).get(tok, 0.95)})
            t += wdur + gap
    return words, round(t + 0.6, 3)


def run(script, *items, levels=False, **kw):
    words, dur = say(*items, **kw)
    lv = _levels(words, dur) if levels else None
    return direct(script, [Source(words, dur, lv)]), words, dur


def _levels(words, dur):
    """-60 dB silence, -20 dB speech, with a -70 dB dip in the middle of every gap (the 'quietest point')."""
    n = int(dur / d.LEVEL_HOP) + 1
    lv = [-60.0] * n
    for w in words:
        for k in range(int(w["start"] / d.LEVEL_HOP), min(int(w["end"] / d.LEVEL_HOP) + 1, n)):
            lv[k] = -20.0
    for a, b in zip(words, words[1:]):
        mid = int(((a["end"] + b["start"]) / 2) / d.LEVEL_HOP)
        if lv[mid] < -50:
            lv[mid] = -70.0
    return lv


def kept_text(result):
    return " ".join(s["text"] for s in result["segments"])


def output_pauses(result, words):
    """Silence between consecutive kept words in the OUTPUT timeline."""
    out_words, offset = [], 0.0
    for s in result["segments"]:
        for w in words:
            mid = (w["start"] + w["end"]) / 2
            if s["start"] <= mid <= s["end"]:
                out_words.append((offset + w["start"] - s["start"], offset + w["end"] - s["start"], w["word"]))
        offset += s["end"] - s["start"]
    return [(a[2], b[2], round(b[0] - a[1], 3)) for a, b in zip(out_words, out_words[1:])]


def assert_no_cut_inside_a_word(result, words):
    for s in result["segments"]:
        for w in words:
            for edge in (s["start"], s["end"]):
                assert not (w["start"] + 1e-6 < edge < w["end"] - 1e-6), (edge, w)


def assert_partition(result, dur):
    spans = sorted([(s["start"], s["end"]) for s in result["segments"]] +
                   [(r["start"], r["end"]) for r in result["removed"]])
    assert spans[0][0] == pytest.approx(0.0, abs=1e-3)
    for (a0, a1), (b0, b1) in zip(spans, spans[1:]):
        assert b0 == pytest.approx(a1, abs=2e-3), (a1, b0)  # no gap, no overlap
    assert spans[-1][1] == pytest.approx(dur, abs=1e-3)


# ------------------------------------------------------------------------------------------------ tokens
def test_tokens_fold_numbers_money_percent_and_contractions():
    assert tokenize("It's 25% off, just $29.99!") == ["it", "is", "25", "percent", "off", "just", "29", "99", "dollars"]
    assert tokenize("twenty-five percent, twenty nine ninety nine") == ["25", "percent", "29", "99"]
    assert tokenize("one hundred and twenty") == ["120"]
    assert tokenize("Don't you're I'm") == ["do", "not", "you", "are", "i", "am"]


@pytest.mark.parametrize("a,b", [("glowra", "gloria"), ("hydrating", "hydrated"), ("serum", "serums"),
                                 ("moisturiser", "moisturizer"), ("skin", "skins")])
def test_fuzzy_tokens_tolerate_asr_spelling(a, b):
    assert tokens_match(a, b)


@pytest.mark.parametrize("a,b", [("25", "26"), ("it", "is"), ("the", "they"), ("skin", "sing"), ("fast", "last")])
def test_fuzzy_tokens_do_not_confuse_numbers_or_different_words(a, b):
    assert not tokens_match(a, b)


# ------------------------------------------------------------------------------------------------ scenarios
def test_clean_read_keeps_everything_in_order_and_only_trims_the_edges():
    r, words, dur = run(SCRIPT, 1.0, S1, 0.4, S2, 0.5, S3, 1.5)
    assert kept_text(r).split() == " ".join(SCRIPT).split()
    assert [s["chosen"] for s in r["sentences"]] == ["a1", "a2", "a3"]
    assert {x["reason"] for x in r["removed"]} == {"silence"}  # only the dead air before / after
    assert r["warnings"] == []
    pauses = {(a, b): p for a, b, p in output_pauses(r, words)}
    assert pauses[("skin.", "It")] == pytest.approx(0.4 + 0.06, abs=0.01)  # boundary pause kept as said
    assert r["stats"]["before_seconds"] == pytest.approx(dur, abs=0.01)
    assert r["stats"]["after_seconds"] < dur - 2.0
    assert_no_cut_inside_a_word(r, words)
    assert_partition(r, dur)


def test_false_start_then_restart_keeps_only_the_restart():
    r, words, dur = run(SCRIPT, "This serum is", 0.9, S1, 0.4, S2, 0.4, S3)
    assert kept_text(r).split() == " ".join(SCRIPT).split()
    fs = [x for x in r["removed"] if x["reason"] == "false_start"]
    assert len(fs) == 1 and fs[0]["text"] == "This serum is" and fs[0]["sentence"] == 0
    statuses = [a["status"] for a in r["sentences"][0]["attempts"]]
    assert statuses == ["false_start", "kept"]
    assert r["stats"]["counts"]["false_start"] == 1
    assert_no_cut_inside_a_word(r, words)
    assert_partition(r, dur)


def test_restart_in_the_middle_of_a_sentence_is_detected():
    r, words, _ = run(SCRIPT, "This serum is amazing for", 0.3, S1, 0.4, S2, 0.4, S3)
    assert [a["status"] for a in r["sentences"][0]["attempts"]] == ["false_start", "kept"]
    assert kept_text(r).count("serum") == 1


def test_sentence_said_three_times_the_best_take_wins_not_simply_the_last():
    take1 = "It soaks um in fast and never feels greasy."  # filler inside
    take2 = S2  # clean
    take3 = "It soaks in fast and and never feels greasy."  # stutter
    r, words, dur = run(SCRIPT, S1, 0.5, take1, 0.8, take2, 0.8, take3, 0.5, S3)
    att = r["sentences"][1]["attempts"]
    assert [a["status"] for a in att] == ["repeat", "kept", "repeat"]
    assert att[1]["score"] > att[0]["score"] and att[1]["score"] > att[2]["score"]
    assert kept_text(r).count("soaks") == 1 and "um" not in kept_text(r).split()
    assert r["stats"]["counts"]["repeat"] == 2
    assert_no_cut_inside_a_word(r, words)
    assert_partition(r, dur)


def test_equally_good_takes_prefer_the_last_one():
    r, words, _ = run(SCRIPT, S1, 0.5, S2, 0.8, S2, 0.8, S2, 0.5, S3)
    att = r["sentences"][1]["attempts"]
    assert [a["status"] for a in att] == ["repeat", "repeat", "kept"]
    kept_s2 = [s for s in r["segments"] if s["sentence"] == 1]
    assert kept_s2[0]["start"] > att[1]["end"]


def test_long_internal_gap_loses_to_a_fluent_take():
    r, *_ = run(SCRIPT, S1, 0.5, "It soaks in fast", 1.6, "and never feels greasy.", 0.8, S2, 0.5, S3)
    att = r["sentences"][1]["attempts"]
    assert att[0]["status"] == "repeat" and att[1]["status"] == "kept"


def test_fillers_are_cut_inside_and_between_sentences():
    r, words, dur = run(SCRIPT, "um", 0.3, S1, 0.3, "uh", 0.3, "It soaks in fast, um, and never feels greasy.", 0.4, S3)
    assert "um" not in kept_text(r).lower().replace(",", "").split()
    assert "uh" not in kept_text(r).lower().split()
    fillers = [x for x in r["removed"] if x["reason"] == "filler"]
    assert len(fillers) == 3
    um_inside = [w for w in words if w["word"] == "um,"][0]
    for s in r["segments"]:  # the filler's audio is not in the cut
        assert not (s["start"] < (um_inside["start"] + um_inside["end"]) / 2 < s["end"])
    pauses = {(a, b): p for a, b, p in output_pauses(r, words)}
    assert pauses[("fast,", "and")] <= d.FILLER_PAUSE_MAX + 0.01
    assert_no_cut_inside_a_word(r, words)
    assert_partition(r, dur)


def test_long_silence_is_shortened_but_the_beat_before_the_punchline_is_kept():
    r, words, dur = run(SCRIPT, S1, 2.5, S2, 0.7, S3, levels=True)
    pauses = {(a, b): p for a, b, p in output_pauses(r, words)}
    assert 0.25 <= pauses[("skin.", "It")] <= 0.36  # dead air -> natural pause
    assert pauses[("greasy.", "Honestly,")] == pytest.approx(0.7 + 0.06, abs=0.01)  # 0.76 s kept whole: no cut at all
    silence = [x for x in r["removed"] if x["reason"] == "silence" and 2.5 < x["start"] < 6.5]
    assert len(silence) == 1
    assert_no_cut_inside_a_word(r, words)
    assert_partition(r, dur)


def test_very_long_pause_before_the_punchline_becomes_a_08s_beat_and_other_long_pauses_03():
    r, words, _ = run(SCRIPT, S1, 0.75, S2, 2.0, S3, levels=True)
    pauses = {(a, b): p for a, b, p in output_pauses(r, words)}
    assert 0.25 <= pauses[("skin.", "It")] <= 0.36  # 0.81 s mid-script (not a beat) -> 0.3
    assert pauses[("greasy.", "Honestly,")] == pytest.approx(d.BEAT_KEEP_MAX, abs=0.06)


def test_question_sentence_gets_a_beat_too_and_short_boundary_pauses_stay():
    script = ["Want skin that drinks this up?", "This serum is amazing for dry skin.", "It soaks in fast."]
    r, words, _ = run(script, script[0], 0.5, script[1], 0.7, script[2])
    pauses = {(a, b): p for a, b, p in output_pauses(r, words)}
    assert pauses[("up?", "This")] == pytest.approx(0.5 + 0.06, abs=0.01)  # <= 0.6 boundary: kept
    assert pauses[("skin.", "It")] == pytest.approx(0.7 + 0.06, abs=0.01)  # before the last sentence: kept


def test_beat_before_a_question_or_exclamation():
    script = ["This serum is amazing for dry skin.", "Want to know the best part?", "It costs ten dollars."]
    r, words, _ = run(script, script[0], 0.7, script[1], 0.4, script[2])
    pauses = {(a, b): p for a, b, p in output_pauses(r, words)}
    assert pauses[("skin.", "Want")] == pytest.approx(0.7 + 0.06, abs=0.01)  # before a "?" sentence: a beat
    assert pauses[("part?", "It")] == pytest.approx(0.4 + 0.06, abs=0.01)


def test_pause_policy_table():
    assert d._pause_target(0.5, beat=False) is None
    assert d._pause_target(0.65, beat=False) == d.BOUNDARY_KEEP_MAX
    assert d._pause_target(1.5, beat=False) == d.SILENCE_TARGET
    assert d._pause_target(0.79, beat=True) is None
    assert d._pause_target(3.0, beat=True) == d.BEAT_KEEP_MAX


def test_off_script_aside_is_removed_but_a_fluent_ad_lib_is_kept():
    aside = "wait sorry let me start again"
    adlib = "I use this every single morning now"
    r, words, dur = run(SCRIPT, S1, 0.4, adlib, 0.4, S2, 0.6, aside, 0.6, S2, 0.4, S3)
    text = kept_text(r)
    assert adlib in text and "sorry" not in text
    assert text.index("amazing") < text.index("morning") < text.index("soaks")  # ad-lib stays where it was said
    off = [x for x in r["removed"] if x["reason"] == "offscript"]
    assert any("sorry" in x["text"] for x in off)
    assert any(s["kind"] == "adlib" for s in r["segments"])
    assert_partition(r, dur)


def test_short_or_disfluent_chatter_is_not_an_ad_lib():
    r, *_ = run(SCRIPT, S1, 0.4, "you know what", 0.4, S2, 0.4, "so um like I really mean", 0.4, S3)
    text = kept_text(r)
    assert "know" not in text and "mean" not in text
    assert not any(s["kind"] == "adlib" for s in r["segments"])


def test_asr_misspellings_numbers_and_split_words_still_align():
    script = ["Glowra serum has twenty-five percent vitamin C.", "Use it every day for two weeks."]
    r, words, _ = run(script, "Gloria serum has 25% vitamin see.", 0.4, "Use it everyday for 2 weeks.")
    assert [s["chosen"] for s in r["sentences"]] == ["a1", "a2"]
    for s in r["sentences"]:
        assert s["attempts"][0]["coverage"] >= 0.85
    assert r["warnings"] == []


def test_low_confidence_mumbled_take_loses_to_a_clear_one():
    probs = {w: 0.3 for w in S2.split()}
    w1, _ = say(S2, start=0.5, probs=probs)
    w2, dur = say(S2, start=w1[-1]["end"] + 0.9)
    r = direct([S2], [Source(w1 + w2, dur)])
    assert [a["status"] for a in r["sentences"][0]["attempts"]] == ["repeat", "kept"]


def test_quiet_take_loses_on_audio_level():
    w1, _ = say(S2, start=0.5)
    w2, dur = say(S2, start=w1[-1]["end"] + 0.9)
    lv = _levels(w1 + w2, dur)
    for w in w2:  # second take mumbled 20 dB quieter
        for k in range(int(w["start"] / d.LEVEL_HOP), int(w["end"] / d.LEVEL_HOP) + 1):
            lv[k] = -40.0
    r = direct([S2], [Source(w1 + w2, dur, lv)])
    att = r["sentences"][0]["attempts"]
    assert [a["status"] for a in att] == ["kept", "repeat"]


def test_missing_sentence_is_reported_and_the_rest_still_cut():
    r, *_ = run(SCRIPT, S1, 0.4, S3)
    assert r["sentences"][1]["chosen"] is None
    assert "director_sentence_missing" in r["warnings"]
    assert "soaks" not in kept_text(r) and "amazing" in kept_text(r) and "better" in kept_text(r)


def test_script_order_is_used_even_if_a_line_was_re_said_later():
    r, *_ = run(SCRIPT, "This serum is amazing um for dry skin.", 0.5, S2, 0.8, S1, 0.5, S3)
    order = [s["sentence"] for s in r["segments"] if s["kind"] == "script"]
    assert order == sorted(order)
    assert r["sentences"][0]["attempts"][-1]["status"] == "kept"


def test_retake_recording_as_a_second_source():
    w0, dur0 = say("This serum is", 1.0, "uh", 2.0)
    w1, dur1 = say(S1, 0.4, S2, 0.4, S3)
    r = direct(SCRIPT, [Source(w0, dur0), Source(w1, dur1)])
    assert {s["source"] for s in r["segments"]} == {1}
    assert r["stats"]["before_seconds"] == pytest.approx(dur0 + dur1, abs=0.01)
    assert any(x["source"] == 0 and x["reason"] in ("false_start", "offscript") for x in r["removed"])


def test_cuts_snap_to_the_quietest_point_inside_the_gap():
    r, words, _ = run(SCRIPT, S1, 2.0, S2, 0.4, S3, levels=True)
    end_s1 = [s for s in r["segments"] if s["sentence"] == 0][0]["end"]
    last = [w for w in words if w["word"] == "skin."][0]
    assert d.PAD_MIN - 1e-6 <= end_s1 - last["end"] <= d.PAD_MAX + 0.06


def test_no_speech_gives_an_empty_cut_with_a_warning():
    r = direct(SCRIPT, [Source([], 10.0)])
    assert r["segments"] == [] and "no_speech_detected" in r["warnings"]
    assert r["removed"] == [{"source": 0, "start": 0.0, "end": 10.0, "reason": "silence", "sentence": None, "text": ""}]


def test_deterministic():
    a, *_ = run(SCRIPT, "This serum is", 0.9, S1, 0.4, S2, 2.0, S3, levels=True)
    b, *_ = run(SCRIPT, "This serum is", 0.9, S1, 0.4, S2, 2.0, S3, levels=True)
    assert a == b


def test_stretched_whisper_word_is_trimmed_to_its_voiced_part():
    words, dur = say(S1, 0.4, S2)
    words[6]["end"] += 1.4  # "skin." stretched over the following silence, a classic Whisper artefact
    words[7]["start"] += 1.4
    for w in words[7:]:
        w["start"] += 0.0
    r = direct([S1, S2], [Source(words, dur + 1.4)])
    seg = [s for s in r["segments"] if s["sentence"] == 0][0]
    assert seg["end"] < words[6]["end"] - 0.5


# ------------------------------------------------------------------------------------------------ restore
def test_every_removed_span_can_be_restored_in_place():
    r, words, dur = run(SCRIPT, "This serum is", 0.9, S1, 0.4, S2, 0.6, "sorry hold on", 0.6, S2, 0.4, S3)
    fs = [x for x in r["removed"] if x["reason"] == "false_start"][0]
    out = apply_restores(r, [{"source": 0, "start": fs["start"], "end": fs["end"]}], 1)
    tl = timeline_of(out)
    assert tl[0]["start"] == pytest.approx(fs["start"])  # the false start now opens the video, before sentence 1
    assert [x for x in out["removed"] if x["reason"] == "false_start"][0]["restored"] is True
    assert out["stats"]["after_seconds"] > r["stats"]["after_seconds"]
    for x in r["removed"]:  # any removed span is restorable and lands next to a kept neighbour
        o = apply_restores(r, [{"source": x["source"], "start": x["start"], "end": x["end"]}], 1)
        covered = sum(min(s["end"], x["end"]) - max(s["start"], x["start"]) for s in timeline_of(o)
                      if s["end"] > x["start"] and s["start"] < x["end"])
        assert covered == pytest.approx(x["end"] - x["start"], abs=2e-3)
        assert sum(s["end"] - s["start"] for s in timeline_of(o)) == pytest.approx(
            r["stats"]["after_seconds"] + x["end"] - x["start"], abs=0.02)


def test_restoring_a_trimmed_pause_rejoins_the_two_spans():
    r, words, _ = run(SCRIPT, S1, 2.5, S2, 0.4, S3, levels=True)
    gap = [x for x in r["removed"] if x["reason"] == "silence" and 2.0 < x["start"] < 6.0][0]
    out = apply_restores(r, [{"source": 0, "start": gap["start"], "end": gap["end"]}], 1)
    tl = timeline_of(out)
    assert len(tl) == len(timeline_of(r)) and tl[0]["end"] == tl[1]["start"]  # S1 now runs straight into S2
    assert out["stats"]["after_seconds"] == pytest.approx(r["stats"]["after_seconds"] + gap["end"] - gap["start"], abs=0.01)


def test_restore_ignores_bad_ranges_and_never_duplicates_kept_footage():
    r, *_ = run(SCRIPT, S1, 0.4, S2, 0.4, S3)
    seg = r["segments"][0]
    out = apply_restores(r, [{"source": 0, "start": seg["start"] + 0.1, "end": seg["end"] - 0.1},
                             {"source": 5, "start": 0, "end": 1}, {"source": 0, "start": 3, "end": 2}, {"x": 1}], 1)
    assert timeline_of(out) == timeline_of(r)
