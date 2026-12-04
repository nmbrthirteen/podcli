"""Non-speech tags in transcripts: "[Laughter]", "[Applause]", "(music)".

Whisper writes these as ordinary words, and a tag can arrive split across
several of them ("[", "Laughter", "]"), so a per-token check misses it.
"""

_CLOSERS = {"[": "]", "(": ")"}
_TRAILING_PUNCT = ".,!?;:"
_MAX_TAG_WORDS = 4
# Whisper keeps square brackets for sound events, but people speak in
# parentheses too ("It was (2019)."), so a parenthesis needs a sound word.
_SOUND_WORDS = {
    "applause", "applauding", "clapping", "cheering", "cheers",
    "laugh", "laughs", "laughing", "laughter",
    "chuckle", "chuckles", "chuckling", "giggle", "giggles", "giggling",
    "music", "singing", "humming", "whistling",
    "sigh", "sighs", "sighing", "gasp", "gasps", "groan", "groans",
    "cough", "coughs", "coughing", "sniff", "sniffs",
    "inaudible", "indistinct", "unintelligible", "crosstalk",
    "silence", "noise", "static", "beep", "bleep",
}


def _text(word: dict) -> str:
    return str(word.get("word", "")).strip()


def _label(run: list[dict]) -> str:
    return " ".join(_text(w) for w in run).rstrip(_TRAILING_PUNCT)[1:-1].strip()


# Words that describe a sound without being speech: "(audience laughing)",
# "(soft music playing)". A parenthesis with any other word is spoken.
_SOUND_MODIFIERS = {
    "audience", "crowd", "people", "everyone", "all",
    "soft", "light", "loud", "quiet", "gentle", "upbeat", "dramatic", "background",
    "playing", "plays", "continues", "fades", "starts", "stops",
    "and", "the", "in",
}


def _is_sound_label(label: str) -> bool:
    parts = [part.strip(_TRAILING_PUNCT).lower() for part in label.split()]
    return any(part in _SOUND_WORDS for part in parts) and all(
        part in _SOUND_WORDS or part in _SOUND_MODIFIERS for part in parts
    )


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
            if closer == ")" and not _is_sound_label(_label(words[i:j + 1])):
                return None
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
        events.append({"label": _label(run), "start": run[0]["start"], "end": run[-1]["end"]})
        i = end + 1
    return speech, events
