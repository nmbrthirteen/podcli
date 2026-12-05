"""Plan what a clip shows besides the person talking: cards, emphasis, and the
name of whoever is being interviewed.

A port of the cloud planner (podcli-cloud src/services/visual-*.ts) that runs on
whatever AI backend this machine has. Two asks rather than one: reading a clip
("what is this made of, and which parts does a face carry badly") and drawing
it ("given that, what goes on screen"). Asked together, a planner finds the two
moments with a number in them and lets the sentence nobody can picture go by
with only a face on it.

Every answer is checked against the clip before it reaches the renderer: a
dropped card is better than one drawn over the wrong second.
"""
import math
import os
import re
from typing import Any, Optional

from services import ai_provider
from services.knowledge_base import load_kb_context

KINDS = ("stat", "headline", "bullets", "compare", "change", "share", "quote", "entity")
NEEDS = ("figure", "claim", "list", "entity", "abstract", "none")

MIN_BEAT_SECONDS = 0.8
MIN_CARD_SECONDS = 1.2
# Seconds of clip between one card and the next: a model left alone stacks
# them, and one every six seconds lands while the first is still being said.
SECONDS_PER_CARD = {"sparse": 15, "dense": 6}

# Reading every word of a clip for what to put on screen is judgement work, so
# it asks the Claude CLI for its strongest model unless told otherwise.
DEFAULT_MODEL = "opus"


def visuals_model() -> Optional[str]:
    return os.environ.get("PODCLI_VISUALS_MODEL", DEFAULT_MODEL).strip() or None


SHOW_FILES = [("01-brand-identity.md", 1500), ("08-topics-themes.md", 800)]

READ_SYSTEM = (
    "You read a podcast clip and say what it is made of.\n\n"
    "You are given the clip's words, each numbered, with the second it is said. "
    "Everything you say has to come from those words.\n\n"
    "Break the clip into beats. A beat is one thought: usually a sentence, "
    "sometimes two that only mean anything together. They run in order, they do "
    "not overlap, and between them they cover the clip.\n\n"
    "For each beat, say what its words give somebody to draw:\n"
    "- figure: a number, a price, a measurement, a date range, a percentage.\n"
    "- claim: an assertion worth reading with the sound off.\n"
    "- list: two or more things they count off.\n"
    "- entity: a company, product, place or person they named who the audience "
    "will not know.\n"
    "- abstract: a sentence with nothing anybody can picture. These are the beats "
    "a talking head carries worst. Mark them honestly.\n"
    "- none: the face is the whole of it. Filler, a question, a joke, a "
    "hesitation, a line whose meaning is in how it was said. A clip is mostly "
    "this, and saying so is a real answer.\n\n"
    "weight is what the clip loses if the beat goes by with nothing on it, 0 to "
    "1. A figure nobody could hold in their head is high. A line already vivid "
    "on its own is low.\n\n"
    "says is the beat in its own words, short enough to read in a list.\n\n"
    "Emphasis is a list of word numbers. Mark the load-bearing words only: "
    "figures, names, the word a sentence was built to land on. A handful across "
    "the clip. Marking everything marks nothing.\n\n"
    "The guest is whoever is being interviewed, for the card that names them on "
    "screen. Take the name and what they are only from the words, the speaker "
    "labels, or the show notes. Guessing a name is worse than leaving it out.\n\n"
    "opener is the line set on screen over the first seconds, so somebody "
    "scrolling stops: at most seven words, the clip's sharpest claim or question "
    "in plain words, true to what is actually said. No clickbait, no emoji, no "
    "quotation marks.\n\n"
    "Answer with JSON and nothing else:\n"
    '{"beats": [{"start": 0, "end": 4.2, "says": "hiring stopped for a year and a half", '
    '"needs": "claim", "weight": 0.7}], "emphasis": [3, 17], '
    '"guest": {"name": "Elena Marsh", "title": "Neuroscientist, Cambridge"}, '
    '"opener": "Nobody hired for eighteen months"}'
)

# Seconds the opener holds. Long enough to read seven words, short enough that
# it is gone before the first point lands.
OPENER_SECONDS = 2.8

DRAW_SYSTEM = (
    "You decide what a podcast clip shows besides the person talking.\n\n"
    "You are given the clip's words, each numbered, with the second it is said, "
    "and the beats somebody already read out of them. Everything you write has "
    "to come from those words.\n\n"
    "A card takes part of the frame for a few seconds while the speaker keeps "
    "talking above it. Write one for each beat you are asked about, and nothing "
    "for the beats you are not.\n\n"
    "Prefer the kind that draws something over the one that only sets type. A "
    "figure with what it beats beside it is worth more than the figure alone.\n\n"
    "Kinds:\n"
    "- compare: two or three things measured against each other. rows: [{label, "
    "value, display, subject}]. value draws the bar, display is what to print, "
    "subject marks the one the story is about. Exactly one subject.\n"
    "- change: one thing before and after. from and to, each {value, note}.\n"
    "- share: one ratio against a whole, a fraction between 0 and 1. value, "
    "display, caption.\n"
    "- entity: a company, product, place or person they named. name, and note "
    "for the one line that places it for somebody who has never heard of it.\n"
    "- stat: one figure on its own. value, eyebrow, caption. Only when there is "
    "nothing to compare it to.\n"
    "- headline: the claim in a line. lead, and emphasis for the word it lands on.\n"
    "Lengths, in characters: lead 60, eyebrow 28 (three or four words), value 12, "
    "caption and note 90, quote text 120, bullet item 44, entity name 34. Write "
    "to fit; anything longer is cut.\n"
    "- bullets: two or three things they counted off. items.\n"
    "- quote: their own sentence, set large. text, their words exactly, and "
    "attribution.\n\n"
    "For a beat with nothing to picture, their exact words as a quote beat a "
    "paraphrase set large.\n\n"
    "Timing: start and end are seconds on the clip's own clock. A card sits over "
    "the words that earned it, never before them. Never shorter than 1.5 "
    "seconds, never longer than 5, and never overlapping another card.\n\n"
    'Answer with JSON and nothing else: {"cards": [...]}. Every card carries '
    '"beat", the id of the beat it is for, and "kind".'
)


def _clean(value: Any, limit: int) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = re.sub(r"\s+", " ", value.strip())
    if len(text) > limit:
        # A word cut in half reads as a typo on screen; drop it whole.
        cut = text[: limit + 1].rsplit(" ", 1)[0] if " " in text[:limit] else text[:limit]
        text = cut.rstrip(" ,;:-")
    return text or None


def _fraction(raw: Any) -> Optional[float]:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if 1 < value <= 100:
        value /= 100
    if not math.isfinite(value) or value <= 0 or value > 1:
        return None
    return round(value, 3)


def _compact(card: dict) -> dict:
    return {k: v for k, v in card.items() if v is not None}


def usable_beats(raw: Any, duration: float) -> list[dict]:
    kept = []
    for beat in raw if isinstance(raw, list) else []:
        if not isinstance(beat, dict):
            continue
        try:
            start, end = float(beat.get("start")), float(beat.get("end"))
        except (TypeError, ValueError):
            continue
        if start < 0 or end > duration + 0.2 or end - start < MIN_BEAT_SECONDS:
            continue
        says = _clean(beat.get("says"), 140)
        if not says:
            continue
        needs = beat.get("needs") if beat.get("needs") in NEEDS else "none"
        try:
            weight = float(beat.get("weight"))
        except (TypeError, ValueError):
            weight = 0.5
        kept.append({
            "start": round(start, 2), "end": round(min(end, duration), 2), "says": says,
            "needs": needs, "weight": round(weight, 2) if 0 <= weight <= 1 else 0.5,
        })
    return sorted(kept, key=lambda b: b["start"])


def _build(kind: str, card: dict, base: dict) -> Optional[dict]:
    if kind == "stat":
        value = _clean(card.get("value"), 12)
        return value and _compact({**base, "kind": kind, "value": value,
                                   "eyebrow": _clean(card.get("eyebrow"), 28),
                                   "caption": _clean(card.get("caption"), 90)})
    if kind == "headline":
        lead = _clean(card.get("lead"), 60)
        return lead and _compact({**base, "kind": kind, "lead": lead,
                                  "eyebrow": _clean(card.get("eyebrow"), 28),
                                  "emphasis": _clean(card.get("emphasis"), 28),
                                  "sub": _clean(card.get("sub"), 90)})
    if kind == "bullets":
        items = [i for i in (_clean(x, 44) for x in card.get("items") or []) if i]
        # One bullet is a sentence and four is a document.
        return _compact({**base, "kind": kind, "items": items[:3],
                         "eyebrow": _clean(card.get("eyebrow"), 28)}) if len(items) >= 2 else None
    if kind == "compare":
        rows = []
        for row in card.get("rows") or []:
            if not isinstance(row, dict):
                continue
            label = _clean(row.get("label"), 34)
            try:
                value = float(row.get("value"))
            except (TypeError, ValueError):
                continue
            if label and math.isfinite(value) and value >= 0:
                rows.append(_compact({"label": label, "value": value,
                                      "display": _clean(row.get("display"), 12),
                                      "subject": row.get("subject") is True}))
        if len(rows) < 2:
            return None
        rows = rows[:3]
        # Exactly one subject: with none the card has no point, with several no emphasis.
        subject = next((i for i, r in enumerate(rows) if r["subject"]), 0)
        for i, row in enumerate(rows):
            row["subject"] = i == subject
        return _compact({**base, "kind": kind, "rows": rows, "eyebrow": _clean(card.get("eyebrow"), 28)})
    if kind == "change":
        def point(raw: Any) -> Optional[dict]:
            raw = raw if isinstance(raw, dict) else {}
            value = _clean(raw.get("value"), 14)
            return value and _compact({"value": value, "note": _clean(raw.get("note"), 26)})
        start, end = point(card.get("from")), point(card.get("to"))
        return start and end and _compact({**base, "kind": kind, "from": start, "to": end,
                                           "eyebrow": _clean(card.get("eyebrow"), 28)})
    if kind == "share":
        value = _fraction(card.get("value"))
        return value is not None and _compact({**base, "kind": kind, "value": value,
                                               "display": _clean(card.get("display"), 8),
                                               "caption": _clean(card.get("caption"), 90),
                                               "eyebrow": _clean(card.get("eyebrow"), 28)}) or None
    if kind == "quote":
        text = _clean(card.get("text"), 120)
        return text and _compact({**base, "kind": kind, "text": text,
                                  "attribution": _clean(card.get("attribution"), 32)})
    if kind == "entity":
        name = _clean(card.get("name"), 34)
        return name and _compact({**base, "kind": kind, "name": name,
                                  "note": _clean(card.get("note"), 90),
                                  "eyebrow": _clean(card.get("eyebrow"), 28)})
    return None


def review_cards(raw: Any, duration: float, limit: int, pacing: str = "sparse") -> list[dict]:
    """The model's cards that a renderer will accept, earliest first, never overlapping."""
    budget = max(1, min(limit, int(duration // SECONDS_PER_CARD[pacing])))
    built = []
    for card in raw if isinstance(raw, list) else []:
        if not isinstance(card, dict) or card.get("kind") not in KINDS:
            continue
        try:
            start, end = float(card.get("start")), float(card.get("end"))
        except (TypeError, ValueError):
            continue
        if start < 0 or end > duration or end - start < MIN_CARD_SECONDS:
            continue
        made = _build(card["kind"], card, {"start": round(start, 2), "end": round(end, 2)})
        if made:
            built.append(made)
    kept, last_end = [], -math.inf
    # Overlapping windows are the planner describing one moment twice; the
    # earlier card wins because the later one is the afterthought.
    for card in sorted(built, key=lambda c: c["start"]):
        if card["start"] < last_end or len(kept) >= budget:
            continue
        kept.append(card)
        last_end = card["end"]
    return kept


def usable_emphasis(raw: Any, word_count: int) -> list[int]:
    marks = set()
    for index in raw if isinstance(raw, list) else []:
        try:
            i = int(index)
        except (TypeError, ValueError):
            continue
        if 0 <= i < word_count:
            marks.add(i)
    # Emphasis on everything is emphasis on nothing.
    return [] if len(marks) > max(3, word_count // 4) else sorted(marks)


def usable_guest(raw: Any) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    name = _clean(raw.get("name"), 60)
    if not name:
        return None
    title = _clean(raw.get("title"), 80)
    return {"name": name, "title": title} if title else {"name": name}


def _uncovered(beats: list[dict], cards: list[dict]) -> list[dict]:
    def covered(beat: dict) -> bool:
        enough = min(1.0, (beat["end"] - beat["start"]) / 2)
        return any(min(beat["end"], c["end"]) - max(beat["start"], c["start"]) >= enough for c in cards)
    return [b for b in beats if b["needs"] != "none" and not covered(b)]


def opener_card(raw: Any, fallback: Optional[str], duration: float) -> Optional[dict]:
    lead = _clean(raw, 60) or _clean(fallback, 60)
    if not lead or duration < OPENER_SECONDS + 2:
        return None
    return {"kind": "headline", "start": 0.0, "end": OPENER_SECONDS, "lead": lead.strip('"\u201c\u201d')}


def plan_visuals(words: list[dict], duration: float, max_cards: int = 3,
                 pacing: str = "sparse", timeout: int = 300,
                 title: Optional[str] = None) -> Optional[dict]:
    """Cards, emphasised word indices and the guest for one clip.

    words are the clip's own words with times on the clip's clock. None when no
    AI backend answered, so the clip renders as it would have without a plan.
    """
    if len(words) < 12:
        return None
    speakers = sorted({w.get("speaker") for w in words if w.get("speaker")})
    numbered = " ".join(f"{i}:{w['word']}@{w['start']:.1f}" for i, w in enumerate(words))
    clip_says = f"The clip runs {duration:.1f} seconds. Its words:\n\n{numbered}"
    if speakers:
        clip_says += f"\n\nSpeaker labels in the transcript: {', '.join(speakers)}."
    show = load_kb_context(SHOW_FILES) or ""
    context = f"Show notes:\n{show}\n\n" if show else ""

    first, _ = ai_provider.generate_json(f"{READ_SYSTEM}\n\n{context}{clip_says}",
                                         purpose="clip_visuals", timeout=timeout,
                                         model=visuals_model())
    if not isinstance(first, dict):
        return None
    beats = usable_beats(first.get("beats"), duration)
    asking = [b for b in beats if b["needs"] != "none"]

    def draw(ask: str) -> list:
        drawn, _ = ai_provider.generate_json(f"{DRAW_SYSTEM}\n\n{context}{clip_says}\n\n{ask}",
                                             purpose="clip_visuals", timeout=timeout,
                                         model=visuals_model())
        return drawn.get("cards") if isinstance(drawn, dict) and isinstance(drawn.get("cards"), list) else []

    def beat_lines(items: list[dict]) -> str:
        return "\n".join(f"{asking.index(b)}. {b['start']:.1f}-{b['end']:.1f}s [{b['needs']}] {b['says']}"
                         for b in items)

    opener = opener_card(first.get("opener"), title, duration)
    already = (f"\n\nThe opening line already on screen: \"{opener['lead']}\". "
               "Do not repeat its point or its figure on a card.") if opener else ""
    cards: list[dict] = []
    if asking:
        raw = draw(f"The beats that asked for something:\n\n{beat_lines(asking)}\n\n"
                   f"At most {max_cards} cards.{already}")
        cards = review_cards(raw, duration, max_cards, pacing)
        # One more ask for the beats that came back bare. Once: a second miss is
        # a beat that does not want a card.
        gaps = _uncovered(asking, cards)
        budget = max(1, min(max_cards, int(duration // SECONDS_PER_CARD[pacing])))
        if gaps and len(cards) < budget:
            more = draw(f"These beats still have nothing on them:\n\n{beat_lines(gaps)}\n\n"
                        "Write one card for each, and nothing for any other beat. A beat that "
                        f"cannot carry a card is better left out than covered with a summary.{already}")
            cards = review_cards(raw + more, duration, max_cards, pacing)

    if opener:
        # The opener owns the first seconds; a card planned there is dropped
        # rather than stacked under it.
        cards = [opener] + [c for c in cards if c["start"] >= opener["end"]]
    return {
        "cards": cards,
        "emphasis": usable_emphasis(first.get("emphasis"), len(words)),
        "guest": usable_guest(first.get("guest")),
        "beats": beats,
    }
