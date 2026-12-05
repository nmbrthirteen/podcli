"""Time an imported transcript's words against a transcription of the same audio.

A speaker-turn transcript only says when each turn starts, so its word times
are guesses spread evenly across the turn and drift by seconds inside a long
answer. Matching its words to a Whisper pass over the audio gives each word
the time it was actually spoken while keeping the transcript's own wording
and speaker labels.
"""
import difflib
import re
from typing import Any, Dict, List, Optional

# Below this share of matched words the transcript is probably not of this
# audio (wrong file, different language), and its own estimates are safer.
MIN_MATCHED_SHARE = 0.5
# How far outside its own turn a match may land, after the transcript's typical
# offset is taken out so a file shifted as a whole still aligns. A word's guessed
# time can be minutes off inside a long turn, but the turn's own bounds are
# real: a repeated "Thank you." matched in another part of the episode is not.
TURN_SLACK_SECONDS = 30.0

_NON_WORD = re.compile(r"[^\w]+", re.UNICODE)


def _norm(word: str) -> str:
    return _NON_WORD.sub("", word.lower())


def _match(ours: List[str], ref: List[str], ours_lo: int, ref_lo: int,
           anchors: Dict[int, int], autojunk: bool) -> None:
    matcher = difflib.SequenceMatcher(None, ref, ours, autojunk=autojunk)
    for a, b, size in matcher.get_matching_blocks():
        for k in range(size):
            if ours[b + k]:
                anchors[ours_lo + b + k] = ref_lo + a + k


def _anchor(ours: List[str], ref: List[str]) -> Dict[int, int]:
    """Map our word index to the reference word index it was matched to."""
    anchors: Dict[int, int] = {}
    # autojunk keeps a full episode fast but leaves common words like "the"
    # unmatched, so each gap between anchors is matched again on its own.
    _match(ours, ref, 0, 0, anchors, autojunk=True)
    pairs = sorted(anchors.items())
    bounds = [(-1, -1)] + pairs + [(len(ours), len(ref))]
    for (o0, r0), (o1, r1) in zip(bounds, bounds[1:]):
        if o1 - o0 > 1 and r1 - r0 > 1:
            _match(ours[o0 + 1:o1], ref[r0 + 1:r1], o0 + 1, r0 + 1, anchors, autojunk=False)
    return anchors


def _fill(words: List[Dict[str, Any]], timed: List[Optional[tuple]]) -> None:
    """Place each unmatched run of words inside the real gap around it, by length."""
    n = len(words)
    i = 0
    while i < n:
        if timed[i] is not None:
            i += 1
            continue
        j = i
        while j < n and timed[j] is None:
            j += 1
        left = timed[i - 1] if i > 0 else None
        right = timed[j] if j < n else None
        if left and right:
            lo, hi = left[1], max(left[1], right[0])
        elif right:
            shift = right[0] - words[j]["start"]
            lo = max(0.0, words[i]["start"] + shift)
            hi = max(lo, right[0])
        elif left:
            shift = left[1] - words[i - 1]["end"]
            lo = left[1]
            hi = max(lo, words[j - 1]["end"] + shift)
        else:
            return
        weights = [max(len(_norm(w["word"])), 1) for w in words[i:j]]
        total = float(sum(weights))
        t = lo
        for k, weight in zip(range(i, j), weights):
            span = (hi - lo) * weight / total
            timed[k] = (t, t + span)
            t += span
        i = j


def _turn_bounds(parsed: Dict[str, Any], count: int) -> Optional[List[tuple]]:
    """Each word's turn as (turn number, start, end), from the segments the words were parsed in order from."""
    bounds: List[tuple] = []
    for n, seg in enumerate(parsed.get("segments") or []):
        bounds.extend([(n, float(seg["start"]), float(seg["end"]))] * len(seg["text"].split()))
    return bounds if len(bounds) == count else None


def _said_once(phrase: List[str], ref: List[str]) -> bool:
    """Whether these words appear together exactly once in the reference."""
    words = [w for w in phrase if w]
    spoken = [w for w in ref if w]
    if not words:
        return False
    n = len(words)
    found = 0
    for i in range(len(spoken) - n + 1):
        if spoken[i] == words[0] and spoken[i:i + n] == words:
            found += 1
            if found > 1:
                return False
    return found == 1


def _typical_offset(anchors: Dict[int, int], turns: List[tuple], reference_words: List[Dict[str, Any]],
                    ours: List[str], ref: List[str]) -> float:
    """How far the audio sits from the transcript's own clock.

    Read from each turn's start, which the transcript states, rather than from
    guessed word times, which are spread across the gap to the next turn and
    can sit minutes from the speech after a pause. A file shifted as a whole
    shows the same offset at every turn; a stray match does not move a median.
    """
    first: Dict[int, int] = {}
    for o in sorted(anchors):
        first.setdefault(turns[o][0], o)
    offsets = sorted(float(reference_words[anchors[o]]["start"]) - turns[o][1] for o in first.values())
    median = offsets[len(offsets) // 2]
    # One turn cannot tell a shifted file from a phrase said twice, so a shift
    # needs a second turn that agrees with it, or a turn whose words occur only
    # once in the audio, leaving nothing to confuse them with. Otherwise the
    # transcript's own clock is taken at its word.
    agreeing = sum(1 for offset in offsets if abs(offset - median) <= TURN_SLACK_SECONDS)
    if agreeing >= 2:
        return median
    if len(first) == 1:
        members = [o for o, turn in enumerate(turns) if turn[0] == turns[next(iter(first.values()))][0]]
        if _said_once(ours[members[0]:members[-1] + 1], ref):
            return median
    return 0.0


def _rematch_turns(ours: List[str], ref: List[str], anchors: Dict[int, int], turns: List[tuple],
                   reference_words: List[Dict[str, Any]], typical: float) -> Dict[int, int]:
    """Match each turn that lost most of its anchors again, against only the
    audio inside its own window, so a repeated phrase finds the occurrence the
    turn was actually said at instead of going unmatched."""
    starts = [float(w["start"]) - typical for w in reference_words]
    by_turn: Dict[int, List[int]] = {}
    for o, (n, _, _) in enumerate(turns):
        by_turn.setdefault(n, []).append(o)
    for n, members in by_turn.items():
        if sum(1 for o in members if o in anchors) >= len(members) / 2:
            continue
        _, lo, hi = turns[members[0]]
        before = [anchors[o] for o in anchors if o < members[0]]
        after = [anchors[o] for o in anchors if o > members[-1]]
        floor = max(before) + 1 if before else 0
        ceiling = min(after) if after else len(ref)
        window = [r for r in range(floor, ceiling)
                  if lo - TURN_SLACK_SECONDS <= starts[r] <= hi + TURN_SLACK_SECONDS]
        if not window:
            continue
        for o in members:
            anchors.pop(o, None)
        a, b = window[0], window[-1] + 1
        _match(ours[members[0]:members[-1] + 1], ref[a:b], members[0], a, anchors, autojunk=False)
    return anchors


def align_to_reference(parsed: Dict[str, Any], reference_words: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return parsed with word, segment and speaker times taken from reference_words.

    None when too few words match for the result to be trusted.
    """
    words = parsed.get("words") or []
    if not words or not reference_words:
        return None
    ours = [_norm(w["word"]) for w in words]
    ref = [_norm(w["word"]) for w in reference_words]
    anchors = _anchor(ours, ref)
    turns = _turn_bounds(parsed, len(words))
    if anchors and turns:
        typical = _typical_offset(anchors, turns, reference_words, ours, ref)

        def inside_turn(o: int, r: int) -> bool:
            _, lo, hi = turns[o]
            at = float(reference_words[r]["start"]) - typical
            return lo - TURN_SLACK_SECONDS <= at <= hi + TURN_SLACK_SECONDS

        anchors = {o: r for o, r in anchors.items() if inside_turn(o, r)}
        anchors = _rematch_turns(ours, ref, anchors, turns, reference_words, typical)
    if len(anchors) < MIN_MATCHED_SHARE * len(words):
        return None

    timed: List[Optional[tuple]] = [None] * len(words)
    for o, r in anchors.items():
        rw = reference_words[r]
        timed[o] = (float(rw["start"]), float(rw["end"]))
    _fill(words, timed)

    aligned_words = []
    floor = 0.0
    for w, (start, end) in zip(words, timed):
        start = max(start, floor)
        end = max(end, start)
        floor = start
        aligned_words.append({**w, "start": round(start, 3), "end": round(end, 3)})

    segments = []
    cursor = 0
    for seg in parsed.get("segments") or []:
        count = len(seg["text"].split())
        span = aligned_words[cursor:cursor + count]
        cursor += count
        if not span:
            continue
        segments.append({**seg, "start": span[0]["start"], "end": span[-1]["end"]})

    speaker_times: Dict[str, float] = {}
    for seg in segments:
        speaker_times[seg["speaker"]] = speaker_times.get(seg["speaker"], 0.0) + seg["end"] - seg["start"]
    speakers = [
        {**s, "total_time": round(speaker_times.get(s["label"], 0.0), 2)}
        for s in parsed.get("speakers") or []
    ]

    return {
        **parsed,
        "words": aligned_words,
        "segments": segments,
        "speakers": speakers,
        "speaker_segments": [
            {"speaker": s["speaker"], "start": s["start"], "end": s["end"]} for s in segments
        ],
        "aligned_words": len(anchors),
    }
