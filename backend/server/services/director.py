"""Auto Director: turns a one-take recording of a script into a cut list. Pure, deterministic, stdlib only.

Inputs: word-timestamped transcripts (one per recording), the script sentences, optional loudness envelopes.
Output: ordered keep-spans (script order) plus every removed span with a reason, so any removal can be restored.

    words -> tokens (numbers, contractions, ASR spelling folded)
          -> candidate attempts per sentence (fuzzy, forward-only, restart-aware)
          -> one consistent reading of the recording (Viterbi over attempts, favouring script order)
          -> best attempt per sentence (coverage, fillers/stutters, gaps > 1.2 s, level, prefer the last good one)
          -> off-script talk dropped unless it is a fluent ad-lib (> 4 words, no filler)
          -> pause policy + padded cuts snapped to the quietest point in each gap (never inside a word)
          -> kept / removed spans that partition every source second

No I/O, no clock, no randomness: the same input always gives the same cut. The renderer (director_render) and the
runtime (local_edit_runtime) do the media work.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Any, Iterable

# ----------------------------------------------------------------------------------------------- tuning
COMPLETE_COVERAGE = 0.85  # an attempt that says >= 85% of the sentence (weighted) is "complete"
MIN_PARTIAL_COVERAGE = 0.5  # if nobody finished the sentence, the best attempt is still used when >= 50% said
PREFER_LAST_MARGIN = 0.05  # among complete attempts within this score of the best, the LAST one wins
FLUENCY_GAP = 1.2  # an internal gap longer than this hurts fluency
MAX_ATTEMPT_GAP = 4.0  # a pause longer than this ends an attempt
LOOKAHEAD = 3  # script words that may be skipped (ASR drop / speaker skip) while matching forward
MAX_INSERT_RUN = 2  # unmatched spoken words tolerated inside an attempt
ADLIB_MIN_WORDS = 5  # "> 4 words"
SILENCE_TRIM_OVER = 0.7  # any silence longer than this is shortened...
SILENCE_TARGET = 0.30  # ...to a natural 0.25-0.35 s
BOUNDARY_KEEP_MAX = 0.6  # pauses at sentence boundaries up to this are kept as spoken
BEAT_KEEP_MAX = 0.8  # before the last sentence / a "!" or "?" sentence: kept up to this (comic / emotional beat)
FILLER_PAUSE_MAX = 0.25  # what remains where a filler word was cut out
PAD_MIN = 0.06  # J/L padding around kept speech: at least 60 ms...
PAD_MAX = 0.12  # ...and normally at most 120 ms
WORD_CLEARANCE = 0.02  # a cut never comes closer than this to a neighbouring (removed) word
HEAD_PAD = 0.10  # before the first kept word of the video
END_TAIL = 0.30  # after the last kept word of the video
LEVEL_HOP = 0.01  # loudness envelope frame (10 ms)
REASONS = ("false_start", "repeat", "filler", "silence", "offscript")

FILLERS = frozenset({"um", "umm", "uh", "uhh", "uhm", "er", "erm", "ah", "ahh", "hmm", "hm", "mm", "mmm", "eh"})
STOPWORDS = frozenset(
    "a an the and or but so to of in on at for with by from it is are was were be been this that these those i you "
    "he she we they my your our their its me us them do does did not no yes just very really can will would should "
    "has have had as if then than there here what when where who how all any some up out about into over".split())
_META = [re.compile(p, re.I) for p in (
    r"\bstart (?:again|over)\b", r"\b(?:one|once) more(?: time)?\b", r"\blet me (?:try|redo|start|do|say|restart)\b",
    r"\blet'?s (?:go|try|do) (?:again|it again)\b", r"\btake (?:one|two|three|four|five|\d+)\b", r"\bfrom the top\b",
    r"\bhold on\b", r"\bwait\b", r"\bsorry\b", r"\bnope\b", r"\bcut\b", r"\bhow was that\b", r"\bdid (?:i|that)\b",
    r"\bmy bad\b", r"\bagain\b", r"\bgive me a (?:sec|second|minute)\b", r"\bhang on\b", r"\bscratch that\b",
    r"\bmessed up\b", r"\boops\b", r"\bdamn\b", r"\bugh\b")]

_UNITS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
          "nine": 9}
_TEENS = {"ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
          "seventeen": 17, "eighteen": 18, "nineteen": 19}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
_LETTER_NAMES = {"b": {"be", "bee"}, "c": {"see", "sea"}, "e": {"ee"}, "g": {"gee"}, "i": {"eye"}, "j": {"jay"},
                  "k": {"kay"}, "o": {"oh"}, "p": {"pee"}, "q": {"queue", "cue"}, "r": {"are"}, "t": {"tea", "tee"},
                  "u": {"you"}, "x": {"ex"}, "y": {"why"}}  # "vitamin C" is heard as "vitamin see"
_CONTRACTIONS = {
    "it's": "it is", "that's": "that is", "there's": "there is", "here's": "here is", "what's": "what is",
    "who's": "who is", "he's": "he is", "she's": "she is", "let's": "let us", "i'm": "i am", "won't": "will not",
    "can't": "can not", "cannot": "can not", "ain't": "is not", "y'all": "you all", "gonna": "going to",
    "wanna": "want to", "gotta": "got to",
}
_SUFFIXES = (("n't", " not"), ("'re", " are"), ("'ve", " have"), ("'ll", " will"), ("'d", " would"), ("'m", " am"))


# ----------------------------------------------------------------------------------------------- tokens
def _expand(raw: str) -> str:
    t = raw.lower().replace("\u2019", "'").replace("\u2018", "'")
    t = t.replace("&", " and ").replace("+", " plus ").replace("%", " percent ").replace("#", " number ")
    t = re.sub(r"\$\s*(\d[\d,]*(?:\.\d+)?)", r"\1 dollars", t)
    t = re.sub(r"(\d),(\d{3})", r"\1\2", t)
    t = re.sub(r"(\d)\.(\d)", r"\1 \2", t)  # 29.99 -> 29 99 (as it is spoken)
    t = re.sub(r"(\d)([a-z])", r"\1 \2", t)
    t = re.sub(r"[-\u2013\u2014/]", " ", t)
    out = []
    for w in t.split():
        w = w.strip(".,!?;:\"()[]{}<>*_~`")
        if w in _CONTRACTIONS:
            out.append(_CONTRACTIONS[w])
            continue
        for suf, rep in _SUFFIXES:
            if w.endswith(suf) and len(w) > len(suf):
                w = w[: -len(suf)] + rep
                break
        out.append(w)
    return " ".join(out)


def _clean_token(t: str) -> str:
    return re.sub(r"[^a-z0-9]", "", t)


def _fold_numbers(toks: list[tuple[str, int]]) -> list[tuple[str, int, int]]:
    """Number words -> digits ("twenty nine" -> "29"). Input (token, word_index); output (token, first_w, last_w)."""
    out: list[tuple[str, int, int]] = []
    cur: int | None = None
    total = 0
    first = last = -1
    last_kind = ""

    def flush() -> None:
        nonlocal cur, total, first, last_kind
        if cur is not None:
            out.append((str(total + cur), first, last))
        cur, total, last_kind = None, 0, ""

    for tok, wi in toks:
        kind, val = "", 0
        if tok in _UNITS:
            kind, val = "unit", _UNITS[tok]
        elif tok in _TEENS:
            kind, val = "teen", _TEENS[tok]
        elif tok in _TENS:
            kind, val = "tens", _TENS[tok]
        elif tok in ("hundred", "thousand") and cur is not None:
            kind = tok
        elif tok == "and" and cur is not None and last_kind == "hundred":
            continue
        if not kind:
            flush()
            out.append((tok, wi, wi))
            continue
        if kind in ("unit", "teen", "tens") and cur is not None:
            starts_new = (
                (kind == "unit" and (cur % 10 != 0 or last_kind in ("unit", "teen")))
                or (kind in ("teen", "tens") and cur % 100 != 0)
            )
            if starts_new:
                flush()
        if cur is None:
            cur, first = 0, wi
        if kind == "hundred":
            cur = (cur or 1) * 100
        elif kind == "thousand":
            total += (cur or 1) * 1000
            cur = 0
        else:
            cur += val
        last, last_kind = wi, kind
    flush()
    return out


def tokenize(text: str) -> list[str]:
    """Normalised tokens of a script sentence (or any text)."""
    raw = [(_clean_token(t), 0) for t in _expand(text).split()]
    return [t for t, _, _ in _fold_numbers([(t, i) for t, i in raw if t])]


def _phonetic(t: str) -> str:
    t = t.replace("ph", "f").replace("ck", "k").replace("qu", "kw").replace("x", "ks")
    t = re.sub(r"c(?=[aou])", "k", t).replace("z", "s")
    if not t:
        return t
    head, rest = t[0], re.sub(r"[aeiouyhw]", "", t[1:])
    return re.sub(r"(.)\1+", r"\1", head + rest)


def _lev(a: str, b: str) -> int:
    if abs(len(a) - len(b)) > 2:
        return 3
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


@lru_cache(maxsize=65536)
def tokens_match(a: str, b: str) -> bool:
    """Fuzzy equality that tolerates ASR spelling ("glowra"/"gloria"), inflection and one-letter slips, but never
    confuses numbers or short function words."""
    if a == b:
        return True
    if not a or not b or a.isdigit() or b.isdigit():
        return False
    if b in _LETTER_NAMES.get(a, ()) or a in _LETTER_NAMES.get(b, ()):
        return True
    la, lb = len(a), len(b)
    if min(la, lb) <= 2:
        return False
    if min(la, lb) <= 4:
        return min(la, lb) >= 4 and a[0] == b[0] and _lev(a, b) <= 1
    if SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.75:
        return True
    common = 0
    for x, y in zip(a, b):
        if x != y:
            break
        common += 1
    if common >= 5:
        return True
    pa, pb = _phonetic(a), _phonetic(b)
    return len(pa) >= 3 and pa == pb and max(la, lb) <= 1.6 * min(la, lb)


# ----------------------------------------------------------------------------------------------- data
@dataclass
class Word:
    i: int  # index within its source
    source: int
    text: str
    start: float
    end: float
    prob: float = 1.0
    filler: bool = False


@dataclass
class Tok:
    text: str
    w0: int  # first word index (within source)
    w1: int  # last word index
    filler: bool = False


@dataclass
class Attempt:
    sentence: int
    source: int
    t0: int  # first matched token
    t1: int  # last matched token
    w0: int
    w1: int
    matched: list[int]  # script token positions matched
    weight: float
    coverage: float = 0.0
    fillers: int = 0
    stutters: int = 0
    inserts: int = 0
    long_gaps: int = 0
    confidence: float = 1.0
    level_db: float | None = None
    score: float = 0.0
    status: str = ""  # kept | false_start | repeat
    id: str = ""


@dataclass
class _Sent:
    index: int
    text: str
    tokens: list[str]
    weights: list[float]
    beat: bool = False  # pause before it may be kept up to BEAT_KEEP_MAX

    @property
    def total(self) -> float:
        return sum(self.weights) or 1.0


@dataclass
class _Block:
    """A unit of kept speech in output order: a chosen attempt or an ad-lib."""

    source: int
    w0: int
    w1: int
    kind: str  # script | adlib
    sentence: int | None
    beat: bool = False
    runs: list[tuple[int, int]] = field(default_factory=list)  # word runs kept inside the block
    head: float = PAD_MAX
    tail: float = PAD_MAX


# ----------------------------------------------------------------------------------------------- words
def _clamp_word(w: Word, prev_end: float, levels: list[float] | None, floor: float | None) -> None:
    """Whisper sometimes stretches a word over neighbouring silence ("and" lasting 1 s). Shrink it to its voiced part
    (from the loudness envelope when available, else toward the side that borders speech)."""
    tok = _clean_token(w.text.lower())
    max_dur = 0.30 + 0.10 * len(tok)
    if w.end - w.start <= max_dur:
        return
    if levels and floor is not None:
        f0, f1 = int(w.start / LEVEL_HOP), min(int(w.end / LEVEL_HOP) + 1, len(levels))
        voiced = [k for k in range(f0, f1) if levels[k] > floor + 9.0]
        if voiced:
            s, e = voiced[0] * LEVEL_HOP - 0.03, (voiced[-1] + 1) * LEVEL_HOP + 0.03
            s, e = max(s, w.start), min(e, w.end)
            if e - s >= 0.08:
                w.start, w.end = round(s, 3), round(e, 3)
                return
    if w.start - prev_end >= 0.3:
        w.start = round(w.end - max_dur, 3)
    else:
        w.end = round(w.start + max_dur, 3)


def _noise_floor(levels: list[float] | None) -> float | None:
    if not levels:
        return None
    s = sorted(levels)
    return s[max(0, int(len(s) * 0.1) - 1)]


def prepare_words(raw: Iterable[dict[str, Any]], source: int, levels: list[float] | None = None) -> list[Word]:
    """faster-whisper style dicts ({word|text, start, end, probability}) -> clean, time-ordered Words."""
    items = []
    for w in raw:
        text = str(w.get("word", w.get("text", ""))).strip()
        try:
            s, e = float(w["start"]), float(w["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if text and e >= s >= 0:
            items.append((s, e, text, float(w.get("probability", w.get("prob", 1.0)) or 0.0)))
    items.sort(key=lambda x: (x[0], x[1]))
    floor = _noise_floor(levels)
    words: list[Word] = []
    for s, e, text, p in items:
        if words and s < words[-1].end:  # overlapping ASR words: trust the later start
            words[-1].end = max(words[-1].start + 0.01, min(words[-1].end, s))
        w = Word(len(words), source, text, s, max(e, s + 0.01), p)
        _clamp_word(w, words[-1].end if words else 0.0, levels, floor)
        w.filler = _clean_token(_expand(text)) in FILLERS
        words.append(w)
    return words


def _tokens_for(words: list[Word]) -> list[Tok]:
    pairs: list[tuple[str, int]] = []
    for w in words:
        for t in _expand(w.text).split():
            t = _clean_token(t)
            if t:
                pairs.append((t, w.i))
    toks = [Tok(t, a, b) for t, a, b in _fold_numbers(pairs)]
    for t in toks:
        t.filler = t.text in FILLERS
    return toks


def _sentences(script: list[str]) -> list[_Sent]:
    out = []
    for i, text in enumerate(script):
        toks = tokenize(text)
        out.append(_Sent(i, text.strip(), toks, [0.5 if t in STOPWORDS else 1.0 for t in toks]))
    if out:
        for s in out:
            s.beat = s.text.rstrip().rstrip("\"')]").endswith(("!", "?"))
        if len(out) > 1:
            out[-1].beat = True
    return out


# ----------------------------------------------------------------------------------------------- attempts
def _joined_match(x: str, y: str) -> bool:
    """Strict match for split / merged words ("every day" vs "everyday"): exact, or one slip in a long word."""
    return x == y or (min(len(x), len(y)) >= 7 and _lev(x, y) <= 1)


def _match_at(toks: list[Tok], q: int, sent: _Sent, j: int) -> int:
    """How many transcript tokens starting at q match script token j: 1, 2 (ASR split "glow ra" / "every day"),
    -1 (one transcript token covers script j and j+1) or 0."""
    t = toks[q].text
    s = sent.tokens[j]
    nxt_t = toks[q + 1].text if q + 1 < len(toks) and not toks[q + 1].filler else None
    nxt_s = sent.tokens[j + 1] if j + 1 < len(sent.tokens) else None
    if t == s:
        return 1
    if nxt_s is not None and _joined_match(t, s + nxt_s):
        return -1
    if nxt_t is not None and _joined_match(t + nxt_t, s):
        return 2
    return 1 if tokens_match(t, s) else 0


def _next_content(toks: list[Tok], q: int) -> int | None:
    q += 1
    while q < len(toks) and toks[q].filler:
        q += 1
    return q if q < len(toks) else None


def _extend(toks: list[Tok], words: list[Word], p: int, sent: _Sent, j0: int, first_len: int) -> Attempt | None:
    m = len(sent.tokens)
    matched = [j0] + ([j0 + 1] if first_len == -1 else [])
    j = j0 + (2 if first_len == -1 else 1)
    q = p + max(first_len, 1)
    last = q - 1
    miss = stutters = inserts = 0
    pending_inserts = 0
    while q < len(toks) and j < m:
        tk = toks[q]
        if words[tk.w0].start - words[toks[last].w1].end > MAX_ATTEMPT_GAP:
            break
        if tk.filler:
            q += 1
            continue
        hit, step = None, 0
        for jj in range(j, min(j + LOOKAHEAD + 1, m)):
            step = _match_at(toks, q, sent, jj)
            if step:
                hit = jj
                break
        if hit is not None:
            matched.append(hit)
            if step == -1:
                matched.append(hit + 1)
            j = hit + (2 if step == -1 else 1)
            q += max(step, 1)
            last = q - 1
            inserts += pending_inserts
            miss = pending_inserts = 0
            continue
        nxt = _next_content(toks, q)
        # restart: jumps back two or more script words and keeps going from there ("this serum is | this serum is ...")
        restart = False
        for jj in range(0, max(j - 1, 0)):
            if _match_at(toks, q, sent, jj) and nxt is not None and jj + 1 < m and _match_at(toks, nxt, sent, jj + 1):
                restart = True
                break
        if restart:
            break
        if j >= 1 and _match_at(toks, q, sent, j - 1) == 1:  # "the the serum": a stutter, not a restart
            stutters += 1
            q += 1
            continue
        miss += 1
        pending_inserts += 1
        if miss > MAX_INSERT_RUN:
            break
        q += 1
    t1 = last
    matched = sorted(set(matched))
    weight = sum(sent.weights[k] for k in matched)
    a = Attempt(sent.index, words[toks[p].w0].source, p, t1, toks[p].w0, toks[t1].w1, matched, weight,
                stutters=stutters, inserts=inserts)
    a.coverage = weight / sent.total
    short_sentence = m <= 2
    if short_sentence:
        return a if a.coverage >= 0.99 else None
    if weight < 1.5 or (len(matched) < 3 and a.coverage < 0.3):
        return None
    if not any(sent.weights[k] >= 1.0 for k in matched):  # function words alone ("it is the") prove nothing
        return None
    return a


def _candidates(toks: list[Tok], words: list[Word], sents: list[_Sent]) -> list[Attempt]:
    out: dict[tuple[int, int, int], Attempt] = {}
    for p, tk in enumerate(toks):
        if tk.filler:
            continue
        for sent in sents:
            if not sent.tokens:
                continue
            for j0 in range(0, min(3, len(sent.tokens))):
                step = _match_at(toks, p, sent, j0)
                if not step:
                    continue
                a = _extend(toks, words, p, sent, j0, step)
                if a is not None:
                    key = (a.sentence, a.t0, a.t1)
                    if key not in out or out[key].weight < a.weight:
                        out[key] = a
                break  # earliest matching script position only
    return list(out.values())


NEXT_BONUS, REPEAT_BONUS, JUMP_PENALTY, FIRST_BONUS, LAST_BONUS = 0.5, 0.3, -1.0, 0.5, 0.5


def _viterbi(cands: list[Attempt], n_sent: int) -> list[Attempt]:
    """Pick non-overlapping attempts that explain the most script, favouring script order (next sentence or a
    re-take of the same one) over random jumps."""
    if not cands:
        return []
    by_start = sorted(range(len(cands)), key=lambda k: (cands[k].t0, cands[k].t1))
    by_end = sorted(range(len(cands)), key=lambda k: cands[k].t1)
    dp = [0.0] * len(cands)
    parent: list[int | None] = [None] * len(cands)
    best_s: dict[int, tuple[float, int]] = {}
    best_any: tuple[float, int] | None = None
    fin = 0
    for k in by_start:
        c = cands[k]
        while fin < len(by_end) and cands[by_end[fin]].t1 < c.t0:
            f = by_end[fin]
            s = cands[f].sentence
            if s not in best_s or dp[f] > best_s[s][0]:
                best_s[s] = (dp[f], f)
            if best_any is None or dp[f] > best_any[0]:
                best_any = (dp[f], f)
            fin += 1
        opts: list[tuple[float, int | None]] = [(FIRST_BONUS if c.sentence == 0 else JUMP_PENALTY, None)]
        if best_any is not None:
            opts.append((best_any[0] + JUMP_PENALTY, best_any[1]))
        if c.sentence - 1 in best_s:
            opts.append((best_s[c.sentence - 1][0] + NEXT_BONUS, best_s[c.sentence - 1][1]))
        if c.sentence in best_s:
            opts.append((best_s[c.sentence][0] + REPEAT_BONUS, best_s[c.sentence][1]))
        val, par = max(opts, key=lambda o: o[0])
        dp[k], parent[k] = c.weight + val, par
    end = max(range(len(cands)), key=lambda k: dp[k] + (LAST_BONUS if cands[k].sentence == n_sent - 1 else 0.0))
    chain = []
    cur: int | None = end
    while cur is not None:
        chain.append(cands[cur])
        cur = parent[cur]
    return sorted(chain, key=lambda a: a.t0)


# ----------------------------------------------------------------------------------------------- scoring
def _mean_level(levels: list[float] | None, words: list[Word]) -> float | None:
    if not levels:
        return None
    vals = []
    for w in words:
        if w.filler:
            continue
        vals += levels[int(w.start / LEVEL_HOP): int(w.end / LEVEL_HOP) + 1]
    return sum(vals) / len(vals) if vals else None


def _score(attempts: list[Attempt], words_by_src: dict[int, list[Word]], levels: dict[int, list[float]]) -> None:
    for a in attempts:
        ws = words_by_src[a.source][a.w0:a.w1 + 1]
        a.fillers = sum(1 for w in ws if w.filler)
        a.long_gaps = sum(1 for x, y in zip(ws, ws[1:]) if y.start - x.end > FLUENCY_GAP)
        probs = [w.prob for w in ws if not w.filler]
        if probs:
            blended = 0.6 * (sum(probs) / len(probs)) + 0.4 * min(probs)
            a.confidence = max(0.0, min(1.0, (blended - 0.4) / 0.5))
        a.level_db = _mean_level(levels.get(a.source), ws)
    loudest = max((a.level_db for a in attempts if a.level_db is not None), default=None)
    for a in attempts:
        clean = 1.0 - min(1.0, 0.35 * a.fillers + 0.35 * a.stutters + 0.2 * a.inserts)
        fluency = 1.0 - min(1.0, 0.6 * a.long_gaps)
        level = 1.0 if loudest is None or a.level_db is None else 1.0 - min(1.0, max(0.0, (loudest - a.level_db) / 12.0))
        a.score = round(0.45 * min(a.coverage, 1.0) + 0.25 * clean + 0.15 * fluency + 0.07 * a.confidence
                        + 0.08 * level, 4)


def _choose(attempts: list[Attempt]) -> Attempt | None:
    complete = [a for a in attempts if a.coverage >= COMPLETE_COVERAGE]
    if complete:
        top = max(a.score for a in complete)
        good = [a for a in complete if a.score >= top - PREFER_LAST_MARGIN]
        return max(good, key=lambda a: (a.source, a.t0))  # the last good one (people improve)
    partial = [a for a in attempts if a.coverage >= MIN_PARTIAL_COVERAGE]
    return max(partial, key=lambda a: (a.score, a.source, a.t0)) if partial else None


# ----------------------------------------------------------------------------------------------- cut geometry
def _quietest(levels: list[float] | None, lo: float, hi: float, want: float) -> float:
    """The quietest 10 ms point in [lo, hi] (ties: closest to `want`); `want` when no envelope / tiny window."""
    want = min(max(want, lo), hi)
    if not levels or hi - lo < 2 * LEVEL_HOP:
        return round(want, 3)
    f0, f1 = max(0, int(round(lo / LEVEL_HOP))), min(len(levels) - 1, int(round(hi / LEVEL_HOP)))
    if f1 <= f0:
        return round(want, 3)
    best = min(range(f0, f1 + 1), key=lambda k: (round(levels[k], 1), abs(k * LEVEL_HOP - want)))
    return round(min(max(best * LEVEL_HOP, lo), hi), 3)


def _pause_target(gap: float, beat: bool) -> float | None:
    """None = keep the gap as spoken; else the length it is shortened to (spec section 2.4)."""
    limit = BEAT_KEEP_MAX if beat else BOUNDARY_KEEP_MAX
    if gap <= limit:
        return None
    if beat:
        return BEAT_KEEP_MAX
    return BOUNDARY_KEEP_MAX if gap <= SILENCE_TRIM_OVER else SILENCE_TARGET


def _split_pause(target: float, avail_tail: float, avail_head: float) -> tuple[float, float]:
    """Share an output pause between the tail of the earlier span and the head of the later one."""
    tail = min(max(PAD_MIN, min(PAD_MAX, target / 2)), max(avail_tail, 0.0))
    head = min(max(target - tail, min(PAD_MIN, target)), max(avail_head, 0.0))
    if tail + head < target:  # give any unused share back to the side that still has room
        tail = min(max(avail_tail, 0.0), target - head)
    return max(tail, 0.0), max(head, 0.0)


# ----------------------------------------------------------------------------------------------- public API
@dataclass
class Source:
    words: list[dict[str, Any]]
    duration: float
    levels: list[float] | None = None  # dBFS per 10 ms frame, optional


def direct(script: list[str], sources: list[Source]) -> dict[str, Any]:
    """Main entry point. Returns a JSON-safe dict:

    {"segments": [{source,start,end,sentence,kind,text}] (output order),
     "removed":  [{source,start,end,reason,sentence,text}],
     "sentences": [{index,text,chosen,attempts:[{id,source,start,end,coverage,score,status}]}],
     "stats": {before_seconds, after_seconds, removed_seconds, removed_by_reason{...}, counts{...}},
     "warnings": [...]}
    """
    sents = _sentences([s for s in script if s and s.strip()])
    words_by_src: dict[int, list[Word]] = {}
    levels: dict[int, list[float]] = {}
    attempts: list[Attempt] = []
    toks_by_src: dict[int, list[Tok]] = {}
    for si, src in enumerate(sources):
        lv = list(src.levels) if src.levels else None
        if lv:
            levels[si] = lv
        words = prepare_words(src.words, si, lv)
        words_by_src[si] = words
        toks = _tokens_for(words)
        toks_by_src[si] = toks
        attempts += _viterbi(_candidates(toks, words, sents), len(sents))
    for n, a in enumerate(attempts, 1):
        a.id = f"a{n}"
    warnings: list[str] = []
    if not any(words_by_src.values()):
        warnings.append("no_speech_detected")

    by_sent: dict[int, list[Attempt]] = {s.index: [] for s in sents}
    for a in attempts:
        by_sent[a.sentence].append(a)
    chosen: dict[int, Attempt] = {}
    for s in sents:
        group = by_sent[s.index]
        _score(group, words_by_src, levels)
        pick = _choose(group)
        for a in group:
            if a is pick:
                a.status = "kept"
            else:
                a.status = "repeat" if a.coverage >= COMPLETE_COVERAGE else "false_start"
        if pick is None:
            warnings.append("director_sentence_missing")
        else:
            chosen[s.index] = pick

    # word labels: (reason, sentence) for everything that is not inside a chosen attempt
    label: dict[tuple[int, int], tuple[str, int | None]] = {}
    for a in attempts:
        for wi in range(a.w0, a.w1 + 1):
            label[(a.source, wi)] = ("kept", a.sentence) if a.status == "kept" else (a.status, a.sentence)
    blocks: list[_Block] = [
        _Block(a.source, a.w0, a.w1, "script", a.sentence, beat=sents[a.sentence].beat)
        for a in sorted(chosen.values(), key=lambda x: x.sentence)
    ]
    adlib_after: dict[int, list[_Block]] = {}
    adlib_before: dict[int, list[_Block]] = {}
    for si, words in words_by_src.items():
        src_attempts = sorted([a for a in attempts if a.source == si], key=lambda a: a.w0)
        for run in _free_runs(words, label, si):
            reason = _classify_run(run, words, src_attempts, sents)
            if reason == "adlib":
                prev = max((a for a in src_attempts if a.w1 < run[0]), key=lambda a: a.w1, default=None)
                nxt = min((a for a in src_attempts if a.w0 > run[-1]), key=lambda a: a.w0, default=None)
                blk = _Block(si, run[0], run[-1], "adlib", None)
                if prev is not None and prev.status == "kept":
                    adlib_after.setdefault(prev.sentence, []).append(blk)
                elif nxt is not None and nxt.status == "kept":
                    adlib_before.setdefault(nxt.sentence, []).append(blk)
                else:
                    reason = "offscript"
            if reason != "adlib":
                for wi in run:
                    label[(si, wi)] = (reason[0], reason[1]) if isinstance(reason, tuple) else (reason, None)
            else:
                for wi in run:
                    label[(si, wi)] = ("kept", None)
    ordered: list[_Block] = []
    for b in blocks:
        ordered += adlib_before.get(b.sentence, [])
        ordered.append(b)
        ordered += adlib_after.get(b.sentence, [])

    segments = _geometry(ordered, words_by_src, levels, {i: s.duration for i, s in enumerate(sources)})
    for seg in segments:
        ws = [w for w in words_by_src[seg["source"]] if seg["start"] <= (w.start + w.end) / 2 <= seg["end"]]
        seg["text"] = " ".join(w.text for w in ws if not w.filler)
    removed = _removed_spans(segments, words_by_src, label, sources)
    sentences_out = []
    for s in sents:
        sentences_out.append({
            "index": s.index, "text": s.text, "chosen": chosen[s.index].id if s.index in chosen else None,
            "attempts": [{"id": a.id, "source": a.source,
                          "start": round(words_by_src[a.source][a.w0].start, 3),
                          "end": round(words_by_src[a.source][a.w1].end, 3),
                          "coverage": round(min(a.coverage, 1.0), 3), "score": a.score, "status": a.status,
                          "fillers": a.fillers, "stutters": a.stutters, "long_gaps": a.long_gaps}
                         for a in sorted(by_sent[s.index], key=lambda x: (x.source, x.t0))],
        })
    return {"version": 1, "segments": segments, "removed": removed, "sentences": sentences_out,
            "stats": stats_for(segments, removed, sum(max(s.duration, 0.0) for s in sources)),
            "warnings": sorted(set(warnings))}


def stats_for(segments: list[dict], removed: list[dict], before: float) -> dict[str, Any]:
    after = sum(s["end"] - s["start"] for s in segments)
    by_reason = {r: 0.0 for r in REASONS}
    counts = {r: 0 for r in REASONS}
    for r in removed:
        if r.get("restored"):
            continue
        by_reason[r["reason"]] += r["end"] - r["start"]
        counts[r["reason"]] += 1
    return {"before_seconds": round(before, 2), "after_seconds": round(after, 2),
            "removed_seconds": round(max(before - after, 0.0), 2),
            "removed_by_reason": {k: round(v, 2) for k, v in by_reason.items()}, "counts": counts,
            "kept_segments": len(segments)}


# ----------------------------------------------------------------------------------------------- off-script
def _free_runs(words: list[Word], label: dict, si: int) -> list[list[int]]:
    """Runs of words outside every attempt, split at long pauses."""
    runs: list[list[int]] = []
    for w in words:
        if (si, w.i) in label:
            continue
        if runs and runs[-1][-1] == w.i - 1 and w.start - words[w.i - 1].end <= FLUENCY_GAP:
            runs[-1].append(w.i)
        else:
            runs.append([w.i])
    return runs


def _classify_run(run: list[int], words: list[Word], src_attempts: list[Attempt], sents: list[_Sent]):
    ws = [words[i] for i in run]
    content = [w for w in ws if not w.filler]
    if not content:
        return "filler"
    text = " ".join(w.text for w in ws)
    nxt = min((a for a in src_attempts if a.w0 > run[-1]), key=lambda a: a.w0, default=None)
    if nxt is not None and words[nxt.w0].start - ws[-1].end <= 3.0:
        toks = [t for w in content for t in tokenize(w.text)]
        head = sents[nxt.sentence].tokens[: len(toks) + 2]
        hits = sum(1 for t in toks if any(tokens_match(t, h) for h in head))
        if toks and hits >= max(1, (len(toks) + 1) // 2) and tokens_match(toks[0], head[0] if head else ""):
            return ("false_start", nxt.sentence)
    meta = any(p.search(text) for p in _META)
    if not meta and len(content) >= ADLIB_MIN_WORDS and len(content) == len(ws):
        return "adlib"
    return "offscript"


# ----------------------------------------------------------------------------------------------- geometry
def _geometry(blocks: list[_Block], words_by_src: dict[int, list[Word]], levels: dict[int, list[float]],
              durations: dict[int, float]) -> list[dict]:
    if not blocks:
        return []

    def prev_end(src: int, wi: int) -> float:
        return words_by_src[src][wi - 1].end if wi > 0 else 0.0

    def next_start(src: int, wi: int) -> float:
        ws = words_by_src[src]
        return ws[wi + 1].start if wi + 1 < len(ws) else max(durations.get(src, ws[wi].end), ws[wi].end)

    # 1) runs inside each block: fillers dropped, split wherever a silence is longer than SILENCE_TRIM_OVER
    for b in blocks:
        ws = words_by_src[b.source]
        runs: list[list[int]] = []
        for i in (i for i in range(b.w0, b.w1 + 1) if not ws[i].filler):
            if runs and i == runs[-1][-1] + 1 and ws[i].start - ws[i - 1].end <= SILENCE_TRIM_OVER:
                runs[-1].append(i)
            else:
                runs.append([i])
        b.runs = [(r[0], r[-1]) for r in runs]
    blocks = [b for b in blocks if b.runs]
    if not blocks:
        return []

    # 2) the pause between output-consecutive blocks (sentence boundaries)
    join_after: set[int] = set()  # block k and k+1 are contiguous in the source and the gap is kept whole
    for k, b in enumerate(blocks):
        ws = words_by_src[b.source]
        first, last = b.runs[0][0], b.runs[-1][1]
        avail_head = ws[first].start - prev_end(b.source, first) - WORD_CLEARANCE
        avail_tail = next_start(b.source, last) - ws[last].end - WORD_CLEARANCE
        if k == 0:
            b.head = min(HEAD_PAD, max(avail_head, 0.0))
        if k == len(blocks) - 1:
            b.tail = min(END_TAIL, max(avail_tail, 0.0))
            continue
        nb = blocks[k + 1]
        nws = words_by_src[nb.source]
        nfirst = nb.runs[0][0]
        n_avail_head = nws[nfirst].start - prev_end(nb.source, nfirst) - WORD_CLEARANCE
        contiguous = nb.source == b.source and nfirst == last + 1
        # the pause the speaker actually left before this line (for a re-take: the pause before the chosen take)
        spoken = (nws[nfirst].start - ws[last].end) if contiguous else max(n_avail_head + WORD_CLEARANCE, 0.0)
        target = _pause_target(spoken, nb.beat)
        if target is None and contiguous:
            join_after.add(k)
            continue
        b.tail, nb.head = _split_pause(spoken if target is None else target, avail_tail, n_avail_head)

    # 3) one span per run; cuts inside a block share the removed filler / silence between its runs
    segs: list[dict] = []
    for k, b in enumerate(blocks):
        ws = words_by_src[b.source]
        mine = [{"source": b.source, "w0": a, "w1": z, "sentence": b.sentence, "kind": b.kind,
                 "start": ws[a].start - b.head, "end": ws[z].end + b.tail, "fix_start": False, "fix_end": False}
                for a, z in b.runs]
        for left, right in zip(mine, mine[1:]):
            x, y = ws[left["w1"]], ws[right["w0"]]
            between = ws[left["w1"] + 1: right["w0"]]  # removed fillers, if any
            if between:
                target = min(max((between[0].start - x.end) + (y.start - between[-1].end), 0.0), FILLER_PAUSE_MAX)
                tail, head = _split_pause(target, between[0].start - x.end, y.start - between[-1].end)
            else:
                tail, head = _split_pause(SILENCE_TARGET, y.start - x.end, y.start - x.end)
            left["end"], right["start"] = x.end + tail, y.start - head
        if k - 1 in join_after:  # keep the whole spoken gap: the two spans meet in the middle of it, no cut
            prev = segs[-1]
            mid = round((words_by_src[prev["source"]][prev["w1"]].end + ws[mine[0]["w0"]].start) / 2, 3)
            prev["end"], mine[0]["start"] = mid, mid
            prev["fix_end"] = mine[0]["fix_start"] = True
        segs += mine

    # 4) snap every other boundary to the quietest 10 ms in its legal window (never inside a word)
    for s in segs:
        ws = words_by_src[s["source"]]
        lv = levels.get(s["source"])
        a, z = ws[s["w0"]], ws[s["w1"]]
        dur = max(durations.get(s["source"], z.end), z.end)
        if not s["fix_start"]:
            lo = prev_end(s["source"], s["w0"]) + WORD_CLEARANCE if s["w0"] > 0 else 0.0
            hi = a.start - min(PAD_MIN, max(a.start - lo, 0.0))
            want = min(max(s["start"], lo), a.start)
            s["start"] = _quietest(lv, max(lo, want - 0.05), min(hi, want + 0.05), want) if want < hi else want
        if not s["fix_end"]:
            hi = next_start(s["source"], s["w1"]) - WORD_CLEARANCE if s["w1"] + 1 < len(ws) else dur
            lo = z.end + min(PAD_MIN, max(hi - z.end, 0.0))
            want = max(min(s["end"], hi), z.end)
            s["end"] = _quietest(lv, max(lo, want - 0.05), min(hi, want + 0.05), want) if want > lo else want
        s["start"], s["end"] = round(max(s["start"], 0.0), 3), round(min(s["end"], dur), 3)

    # 5) spans of different blocks that overlap in the source (both padded into one gap): split it at the midpoint
    by_src: dict[int, list[dict]] = {}
    for s in segs:
        by_src.setdefault(s["source"], []).append(s)
    for lst in by_src.values():
        lst.sort(key=lambda s: s["start"])
        for p, q in zip(lst, lst[1:]):
            if q["start"] < p["end"]:
                mid = round((words_by_src[p["source"]][p["w1"]].end + words_by_src[q["source"]][q["w0"]].start) / 2, 3)
                p["end"], q["start"] = mid, mid
    return [{"source": s["source"], "start": s["start"], "end": s["end"], "sentence": s["sentence"], "kind": s["kind"]}
            for s in segs if s["end"] - s["start"] >= 0.05]


def _removed_spans(segments: list[dict], words_by_src: dict[int, list[Word]], label: dict,
                   sources: list[Source]) -> list[dict]:
    """Everything not kept, as restorable spans with a reason. Kept + removed partition each source exactly."""
    out: list[dict] = []
    for si, src in enumerate(sources):
        dur = max(src.duration, max((w.end for w in words_by_src.get(si, [])), default=0.0))
        kept = sorted([(s["start"], s["end"]) for s in segments if s["source"] == si])
        holes, cur = [], 0.0
        for a, b in kept:
            if a - cur > 1e-3:
                holes.append((cur, a))
            cur = max(cur, b)
        if dur - cur > 1e-3:
            holes.append((cur, dur))
        for a, b in holes:
            out += _classify_hole(si, a, b, words_by_src.get(si, []), label)
    out.sort(key=lambda r: (r["source"], r["start"]))
    return out


def _classify_hole(si: int, a: float, b: float, words: list[Word], label: dict) -> list[dict]:
    inside = [w for w in words if a <= (w.start + w.end) / 2 <= b]
    if not inside:
        return [_span(si, a, b, "silence", None, "")] if b - a >= 0.01 else []
    groups: list[tuple[str, int | None, list[Word]]] = []
    for w in inside:
        reason, sent = label.get((si, w.i), ("offscript", None))
        if w.filler and reason in ("kept", "offscript"):
            reason, sent = "filler", None
        if reason == "kept":  # e.g. a word squeezed out by a short span; still restorable
            reason = "offscript"
        if (groups and groups[-1][0] == reason and groups[-1][1] == sent
                and w.start - groups[-1][2][-1].end <= SILENCE_TRIM_OVER):  # a long silence gets its own span
            groups[-1][2].append(w)
        else:
            groups.append((reason, sent, [w]))
    spans: list[dict] = []
    cursor = a
    for gi, (reason, sent, ws) in enumerate(groups):
        lead = ws[0].start - cursor
        if lead > SILENCE_TRIM_OVER:
            spans.append(_span(si, cursor, ws[0].start - PAD_MAX, "silence", None, ""))
            g_start = ws[0].start - PAD_MAX
        else:
            g_start = cursor
        if gi + 1 < len(groups):
            nxt = groups[gi + 1][2][0]
            gap = nxt.start - ws[-1].end
            g_end = ws[-1].end + PAD_MAX if gap > SILENCE_TRIM_OVER else (ws[-1].end + nxt.start) / 2
        else:
            g_end = b if b - ws[-1].end <= SILENCE_TRIM_OVER else ws[-1].end + PAD_MAX
        g_end = max(min(g_end, b), g_start)
        spans.append(_span(si, g_start, g_end, reason, sent, " ".join(w.text for w in ws)))
        cursor = g_end
    if b - cursor > 1e-3:
        spans.append(_span(si, cursor, b, "silence", None, ""))
    return [s for s in spans if s["end"] - s["start"] >= 0.01]


def _span(si: int, a: float, b: float, reason: str, sentence: int | None, text: str) -> dict:
    return {"source": si, "start": round(a, 3), "end": round(b, 3), "reason": reason, "sentence": sentence,
            "text": text}


# ----------------------------------------------------------------------------------------------- restore
def apply_restores(result: dict[str, Any], restores: list[dict], source_count: int) -> dict[str, Any]:
    """Re-insert user-restored source ranges into a director cut, keeping script order: a restored range joins the
    kept span it touches, or is placed right after the kept span that precedes it in the recording. Removed spans
    fully covered by restores are flagged `restored`. Returns a new result dict."""
    segs = [dict(s) for s in result.get("segments", [])]
    clean: list[tuple[int, float, float]] = []
    for r in restores:
        try:
            src, a, b = int(r["source"]), max(float(r["start"]), 0.0), float(r["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= src < source_count and b > a:
            clean.append((src, round(a, 3), round(b, 3)))
    for src, a, b in sorted(clean):
        pieces = [(a, b)]
        for s in segs:  # never duplicate footage that is already in the cut
            if s["source"] != src:
                continue
            nxt = []
            for x, y in pieces:
                if y <= s["start"] or x >= s["end"]:
                    nxt.append((x, y))
                    continue
                if x < s["start"]:
                    nxt.append((x, s["start"]))
                if y > s["end"]:
                    nxt.append((s["end"], y))
            pieces = nxt
        for x, y in pieces:
            if y - x < 0.01:
                continue
            touch_end = next((s for s in segs if s["source"] == src and abs(s["end"] - x) <= 0.02), None)
            touch_start = next((s for s in segs if s["source"] == src and abs(s["start"] - y) <= 0.02), None)
            if touch_end is not None:
                touch_end["end"] = y
            elif touch_start is not None:
                touch_start["start"] = x
            else:
                before = [k for k, s in enumerate(segs) if s["source"] == src and s["end"] <= x]
                pos = (max(before, key=lambda k: segs[k]["end"]) + 1) if before else next(
                    (k for k, s in enumerate(segs) if s["source"] == src), len(segs))
                segs.insert(pos, {"source": src, "start": x, "end": y, "sentence": None, "kind": "restored"})
    merged = [s for s in segs if s["end"] - s["start"] >= 0.01]
    removed = []
    for r in result.get("removed", []):
        r = dict(r)
        covered = sum(max(0.0, min(b, r["end"]) - max(a, r["start"])) for src, a, b in clean if src == r["source"])
        r["restored"] = covered >= (r["end"] - r["start"]) - 0.02
        removed.append(r)
    before = float(result.get("stats", {}).get("before_seconds", 0.0))
    out = dict(result)
    out["segments"], out["removed"] = merged, removed
    out["stats"] = stats_for(merged, removed, before)
    return out


def timeline_of(result: dict[str, Any]) -> list[dict]:
    """The renderer's explicit timeline: [{source, start, end}] in output order."""
    return [{"source": s["source"], "start": s["start"], "end": s["end"]} for s in result.get("segments", [])]
