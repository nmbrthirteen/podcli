"""Non-speech tags in transcripts: "[Laughter]", "[Applause]", "(music)".

Whisper writes these as ordinary words, and a tag can arrive split across
several of them ("[", "Laughter", "]"), so a per-token check misses it.
"""

_CLOSERS = {"[": "]", "(": ")"}
_TRAILING_PUNCT = ".,!?;:"
_MAX_TAG_WORDS = 4


def _text(word: dict) -> str:
    return str(word.get("word", "")).strip()


def _tag_end(words: list[dict], i: int) -> int | None:
    """Index of the word that closes a tag opened at words[i], else None."""
    text = _text(words[i])
    if not text or text[0] not in _CLOSERS:
        return None
    closer = _CLOSERS[text[0]]
    for j in range(i, min(len(words), i + _MAX_TAG_WORDS)):
        part = _text(words[j]).rstrip(_TRAILING_PUNCT)
        if j > i and part[:1] in _CLOSERS:
            return None
        if part.endswith(closer):
            return j
    return None


def is_non_speech(word: dict) -> bool:
    """True for a word that is a whole tag on its own, like "[Laughter]"."""
    return _tag_end([word], 0) == 0


def split_non_speech(words: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split words into (speech words, non-speech events).

    Each event is {"label", "start", "end"} and keeps the tag's own timing.
    """
    speech: list[dict] = []
    events: list[dict] = []
    i = 0
    while i < len(words):
        end = _tag_end(words, i)
        if end is None:
            speech.append(words[i])
            i += 1
            continue
        run = words[i:end + 1]
        label = " ".join(_text(w) for w in run).rstrip(_TRAILING_PUNCT)[1:-1].strip()
        events.append({"label": label, "start": run[0]["start"], "end": run[-1]["end"]})
        i = end + 1
    return speech, events
