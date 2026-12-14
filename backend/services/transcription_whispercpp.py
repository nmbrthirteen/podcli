"""whisper.cpp adapter behind the transcribe_file contract.

Tokens carry a leading-space convention (" and", continuations have none); we
merge on that boundary and strip word text. The strip must match the rest of the
pipeline exactly: apply_corrections() and caption spacing key on stripped text.
"""

import bisect
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Optional

from services.non_speech import split_non_speech

# Decoder control tokens ([_BEG_], [_TT_...]). Bracketed speech tags like
# "[Laughter]" are real output and go through split_non_speech instead.
_SPECIAL = re.compile(r"^\[_.*\]$")

# Bumped whenever word times change for the same audio. A cached transcript
# from an older engine is transcribed again: one made in November put words
# after a pause up to 1.4 s early, and every clip cut from it drifted.
# Mirrored in src/services/transcript-cache.ts.
WORD_TIMING_VERSION = 2

# Floor for a word's length when its token offsets give none.
_MIN_WORD_SECONDS = 0.08

# t_dtw trails the audio: on a talk with 122 words after a pause, DTW starts
# came a median 0.13 s (p25 0.09 s) after the voiced onset.
_DTW_LAG_SECONDS = 0.1

# How far a word edge at a pause may sit from where the voice starts or stops.
# The bridge keeps pauses as short as "LA. Actually" apart.
_ONSET_REACH = 0.4
_ONSET_BRIDGE = 0.15

# whisper.cpp's WHISPER_AHEADS_* presets. The alignment heads are per-architecture:
# passing a preset whose layer/head indices exceed the loaded model's dimensions
# aborts whisper-cli with exit 3, so the preset must track the model, not a default.
_DTW_PRESETS = {
    "tiny", "tiny.en", "base", "base.en", "small", "small.en",
    "medium", "medium.en", "large.v1", "large.v2", "large.v3", "large.v3-turbo",
}
_QUANT_SUFFIX = re.compile(r"-(?:q\d+(?:_\d+)?(?:_?[a-z]+)*|f16|f32)$", re.IGNORECASE)


def _dtw_preset_for_model(model_path: str) -> Optional[str]:
    name = os.path.basename(model_path)
    for ext in (".bin", ".gguf"):
        if name.lower().endswith(ext):
            name = name[: -len(ext)]
            break
    if name.lower().startswith("ggml-"):
        name = name[5:]
    name = _QUANT_SUFFIX.sub("", name).lower()
    if name.startswith("large-v"):
        name = "large." + name[len("large-"):]
    return name if name in _DTW_PRESETS else None


def _extract_wav(media_path: str, wav_path: str, ffmpeg: str = "ffmpeg") -> None:
    subprocess.run(
        [ffmpeg, "-y", "-loglevel", "error", "-i", media_path,
         "-vn", "-ar", "16000", "-ac", "1", wav_path],
        check=True,
        timeout=1800,
    )


def _load_whisper_json(path: str) -> dict:
    # whisper.cpp can split one multi-byte character across two tokens, which
    # leaves invalid UTF-8 in the file. surrogateescape keeps those bytes so
    # _heal_utf8 can rejoin them once the tokens are concatenated.
    with open(path, encoding="utf-8", errors="surrogateescape") as f:
        return json.load(f)


def _heal_utf8(text: str) -> str:
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _merge_tokens(tokens: list[dict]) -> list[dict]:
    """Merge whisper.cpp subword tokens into words.

    start/end come from the token offsets. dtw_start/dtw_last carry the t_dtw
    of the word's first and last token in seconds, or None when absent.
    """
    words: list[dict] = []
    cur_text = ""
    cur_start: Optional[float] = None
    cur_end: Optional[float] = None
    dtw_start: Optional[float] = None
    dtw_last: Optional[float] = None
    first_token = True

    def flush():
        nonlocal cur_text, cur_start, cur_end, dtw_start, dtw_last, first_token
        text = _heal_utf8(cur_text.strip().lstrip("▁").strip())
        if text and cur_start is not None:
            words.append({
                "word": text,
                "start": round(cur_start / 1000.0, 3),
                "end": round(cur_end / 1000.0, 3),
                "speaker": None,
                "dtw_start": dtw_start,
                "dtw_last": dtw_last,
            })
        cur_text, cur_start, cur_end, dtw_start, dtw_last = "", None, None, None, None
        first_token = True

    for tok in tokens:
        raw = tok.get("text", "")
        if _SPECIAL.match(raw.strip()):
            continue
        off = tok.get("offsets") or {}
        t0, t1 = off.get("from"), off.get("to")
        starts_word = raw.startswith(" ") or raw.startswith("▁")
        if starts_word and cur_text:
            flush()
        if cur_start is None and t0 is not None:
            cur_start = t0
        cur_text += raw
        if t1 is not None:
            cur_end = t1
        # t_dtw is in 10 ms units; -1 marks a token the alignment skipped.
        t_dtw = tok.get("t_dtw")
        dtw = round(t_dtw / 100.0, 3) if isinstance(t_dtw, (int, float)) and t_dtw >= 0 else None
        if first_token:
            dtw_start = dtw
            first_token = False
        # A punctuation token's t_dtw tends to land on the next word.
        if dtw is not None and any(c.isalnum() for c in raw):
            dtw_last = dtw
    flush()
    return words


def _without_dtw(word: dict) -> dict:
    return {k: v for k, v in word.items() if k not in ("dtw_start", "dtw_last", "segment_end")}


def _tokens_to_words(tokens: list[dict]) -> list[dict]:
    """Merge whisper.cpp subword tokens into words timed by token offsets."""
    return [_without_dtw(w) for w in _merge_tokens(tokens)]


def _dtw_timed_words(words: list[dict]) -> Optional[list[dict]]:
    """Retime words from whisper.cpp's DTW alignment, or None without it.

    t_dtw marks where each token starts. Offsets drift by seconds on some
    segments and overlap, which collapsed many words to a 50 ms flash. A word
    ends where the next one starts, capped at its own spoken length so a word
    before a pause does not run into the silence.
    """
    if not words or any(w.get("dtw_start") is None for w in words):
        return None

    def onset(seconds: float) -> float:
        return max(0.0, seconds - _DTW_LAG_SECONDS)

    def dtw_fits(w: dict) -> bool:
        # DTW can run a segment's last words past the segment's own end. The
        # offsets stand in when they give the word real width; zero-width
        # offsets mean whisper squeezed them there instead.
        segment_end = w.get("segment_end")
        late = segment_end is not None and onset(w["dtw_start"]) >= segment_end
        return not (late and w["end"] > w["start"])

    use_dtw = [dtw_fits(w) for w in words]
    starts = [onset(w["dtw_start"]) if ok else w["start"] for w, ok in zip(words, use_dtw)]
    out: list[dict] = []
    limits: list[Optional[float]] = []
    prev_start = 0.0
    for i, w in enumerate(words):
        start = max(starts[i], prev_start)
        last_token = onset(w["dtw_last"]) if use_dtw[i] and w.get("dtw_last") is not None else start
        spoken = max(
            w["end"] - w["start"],
            last_token - start + _MIN_WORD_SECONDS,
            _MIN_WORD_SECONDS,
        )
        end = start + spoken
        if i + 1 < len(words):
            end = min(end, max(starts[i + 1], start))
        # A word that starts past its segment end only does so through the
        # zero-width exception in dtw_fits, and has no end inside it to keep.
        segment_end = w.get("segment_end")
        limit = segment_end if segment_end is not None and start < segment_end else None
        if limit is not None:
            end = min(end, limit)
        out.append({**_without_dtw(w), "start": start, "end": end})
        limits.append(limit)
        prev_start = start
    _widen_short_words(out, limits)
    return [{**w, "start": round(w["start"], 3), "end": round(w["end"], 3)} for w in out]


def _widen_short_words(words: list[dict], limits: list[Optional[float]]) -> None:
    """Give a word under the floor time from a longer neighbour.

    DTW steps in 20 ms frames, so a short function word often lands on two or
    three of them and its caption highlight flashes. Moving a shared boundary
    by a frame or two stays inside that error. limits[i] is the latest end
    words[i] may take, or None.
    """
    for i, w in enumerate(words):
        need = _MIN_WORD_SECONDS - (w["end"] - w["start"])
        if need <= 0:
            continue
        if i + 1 < len(words) and words[i + 1]["start"] - w["end"] < 1e-6:
            nxt = words[i + 1]
            give = min(need, max(0.0, (nxt["end"] - nxt["start"]) - _MIN_WORD_SECONDS))
            if limits[i] is not None:
                give = min(give, max(0.0, limits[i] - w["end"]))
            w["end"] += give
            nxt["start"] += give
            need -= give
        if need > 0 and i > 0 and w["start"] - words[i - 1]["end"] < 1e-6:
            prev = words[i - 1]
            give = min(need, max(0.0, (prev["end"] - prev["start"]) - _MIN_WORD_SECONDS))
            prev["end"] -= give
            w["start"] -= give


def _assemble_words(transcription: list[dict]) -> tuple[list[dict], list[dict]]:
    """Words for the whole transcript, plus the non-speech tags pulled out of
    them. Tags keep their offset timing: DTW does not align non-speech."""
    merged: list[dict] = []
    for seg in transcription:
        to = (seg.get("offsets") or {}).get("to")
        segment_end = to / 1000.0 if isinstance(to, (int, float)) else None
        merged.extend({**w, "segment_end": segment_end} for w in _merge_tokens(seg.get("tokens", [])))
    speech, non_speech = split_non_speech(merged)
    words = _dtw_timed_words(speech) or [_without_dtw(w) for w in speech]
    return words, non_speech


def _frame_rms(samples, hop: int, frame: int, nf: int):
    """Per-frame RMS via a running sum of squares, O(n) instead of the
    O(nf * frame) index-matrix this replaces (see _voiced_intervals).

    The cumulative sum has to be float64. float32 has ~7 decimal digits of
    precision; on a long file the running total grows into the 1e13-1e15
    range, where a single float32 ULP is already bigger than a whole
    frame's sum of squares, so window_sums (a difference of two large
    nearly-equal floats) comes out wrong for frames late in the file. A
    short test clip never sums high enough to show this: the regression
    only appears on real multi-hour episodes.
    """
    import numpy as np

    sq = samples.astype(np.float64) ** 2
    csum = np.concatenate(([0.0], np.cumsum(sq, dtype=np.float64)))
    starts = np.arange(nf) * hop
    window_sums = csum[starts + frame] - csum[starts]
    return np.sqrt(np.maximum(window_sums, 0.0) / frame)


def _voiced_intervals(wav_path: str, bridge: float = 0.3, thresh_ratio: float = 0.07):
    import wave

    import numpy as np

    try:
        w = wave.open(wav_path, "rb")
        sr, width, n = w.getframerate(), w.getsampwidth(), w.getnframes()
        raw = w.readframes(n)
        w.close()
    except Exception:
        return []
    if width != 2 or sr <= 0 or not raw:
        return []
    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
    hop = max(1, int(sr * 0.010))
    frame = max(hop, int(sr * 0.025))
    if len(samples) < frame:
        return []
    nf = 1 + (len(samples) - frame) // hop
    rms = _frame_rms(samples, hop, frame, nf)
    peak = float(rms.max())
    if peak <= 0:
        return []
    voiced = rms > thresh_ratio * peak
    intervals, start = [], None
    for i, v in enumerate(voiced):
        if v and start is None:
            start = i * hop / sr
        elif not v and start is not None:
            intervals.append([start, i * hop / sr])
            start = None
    if start is not None:
        intervals.append([start, nf * hop / sr])
    merged = []
    for iv in intervals:
        if merged and iv[0] - merged[-1][1] <= bridge:
            merged[-1][1] = iv[1]
        else:
            merged.append(iv)
    return merged


def _snap_words_to_voiced(words: list[dict], wav_path: str) -> list[dict]:
    """Pull word timings back into the voiced span. whisper.cpp sometimes
    stretches trailing words across trailing silence; clamping to [first voiced,
    last voiced] (with a small pad) and re-flowing keeps captions in sync without
    disturbing words that already overlap speech."""
    if not words:
        return words
    intervals = _voiced_intervals(wav_path)
    if not intervals:
        return words
    pad = 0.15
    lo = max(0.0, intervals[0][0] - pad)
    hi = intervals[-1][1] + pad
    out, prev_end = [], lo
    for w in words:
        s = min(max(float(w.get("start", 0.0)), lo), hi)
        e = min(max(float(w.get("end", 0.0)), lo), hi)
        if s < prev_end:
            s = prev_end
        if e <= s:
            # A word clamped to hi would otherwise collapse to zero length; a
            # tiny overhang past the voiced pad is harmless, a zero-length
            # caption event is not.
            e = s + 0.05
        prev_end = e
        out.append({**w, "start": round(s, 3), "end": round(e, 3)})
    return out


def _align_pauses_to_voice(words: list[dict], intervals: list) -> list[dict]:
    """Move word edges at a pause to where the voice starts and stops.

    DTW can start a word up to ~0.4 s after the speaker does, and end one
    before the voice trails off. A clip cut there clips the word's first or
    last sound.
    """
    onsets = [iv[0] for iv in intervals]

    def interval_at(t: float):
        j = bisect.bisect_right(onsets, t) - 1
        return intervals[j] if j >= 0 and t <= intervals[j][1] else None

    out = [dict(w) for w in words]
    for i, w in enumerate(out):
        prev_end = out[i - 1]["end"] if i else 0.0
        voiced = interval_at(w["start"])
        if voiced and prev_end <= voiced[0] < w["start"] and w["start"] - voiced[0] <= _ONSET_REACH:
            w["start"] = round(voiced[0], 3)
    for i, w in enumerate(out):
        next_start = out[i + 1]["start"] if i + 1 < len(out) else float("inf")
        voiced = interval_at(w["end"])
        if voiced and w["end"] < voiced[1] <= next_start and voiced[1] - w["end"] <= _ONSET_REACH:
            w["end"] = round(voiced[1], 3)
    return out


def transcribe_file(
    file_path: str,
    model_path: str,
    whisper_cli: str = "whisper-cli",
    ffmpeg: str = "ffmpeg",
    language: Optional[str] = None,
    dtw_model: Optional[str] = None,
    threads: int = 4,
    vad: bool = False,
    vad_model: Optional[str] = None,
    wav_path: Optional[str] = None,
    **_ignored,
) -> dict:
    if not os.path.exists(file_path):
        raise FileNotFoundError(file_path)
    if not os.path.exists(model_path):
        raise FileNotFoundError(f"ggml model not found: {model_path}")

    tmpdir = tempfile.mkdtemp(prefix="wcpp_")
    out_base = os.path.join(tmpdir, "out")
    try:
        if wav_path and os.path.exists(wav_path):
            wav = wav_path
        else:
            wav = os.path.join(tmpdir, "audio.wav")
            _extract_wav(file_path, wav, ffmpeg)

        cmd = [whisper_cli, "-m", model_path, "-f", wav, "-ojf",
               "-of", out_base, "-t", str(threads)]
        dtw = dtw_model if dtw_model is not None else _dtw_preset_for_model(model_path)
        if dtw:
            cmd += ["-dtw", dtw]
        if vad and vad_model and os.path.exists(vad_model):
            # VAD removes the trailing-words-into-silence failure mode but adds a
            # systematic early bias (silence-removal remapping). Off by default;
            # the energy-snap below addresses the same defect without the bias.
            cmd += ["--vad", "--vad-model", vad_model]
        # An unset language must not fall through to whisper-cli's own "en"
        # default; "auto" makes it run language detection instead.
        cmd += ["-l", language or "auto"]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=7200)

        data = _load_whisper_json(out_base + ".json")

        transcription = data.get("transcription", [])
        segments = []
        for i, seg in enumerate(transcription):
            off = seg.get("offsets") or {}
            segments.append({
                "id": i,
                "start": round((off.get("from") or 0) / 1000.0, 3),
                "end": round((off.get("to") or 0) / 1000.0, 3),
                "text": _heal_utf8((seg.get("text") or "").strip()),
                "speaker": None,
            })
        words, non_speech = _assemble_words(transcription)

        if os.environ.get("PODCLI_WHISPERCPP_NO_SNAP", "").strip().lower() not in ("1", "true", "yes", "on"):
            words = _snap_words_to_voiced(words, wav)
            words = _align_pauses_to_voice(words, _voiced_intervals(wav, bridge=_ONSET_BRIDGE))

        return {
            "transcript": " ".join(s["text"] for s in segments).strip(),
            "segments": segments,
            "words": words,
            "non_speech": non_speech,
            "timing_version": WORD_TIMING_VERSION,
            "duration": segments[-1]["end"] if segments else 0.0,
            # whisper-cli reports the language it actually detected under
            # "result"; "params" only echoes back what we passed in ("auto"
            # when unset), so it can't label the output.
            "language": (
                (data.get("result") or {}).get("language")
                or (data.get("params") or {}).get("language")
                or language
                or "en"
            ),
        }
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    # Quick CLI: transcribe_whispercpp <media> <model> [out.json]
    media, model = sys.argv[1], sys.argv[2]
    out = sys.argv[3] if len(sys.argv) > 3 else None
    result = transcribe_file(media, model)
    payload = json.dumps(result, indent=2, ensure_ascii=False)
    if out:
        with open(out, "w", encoding="utf-8") as f:
            f.write(payload)
        print(f"{len(result['words'])} words, {len(result['segments'])} segments -> {out}")
    else:
        print(payload)
