"""Design one show's look once, so every clip of every episode wears it.

The renderer draws from a theme: a pack to start from and the values that
make it this show's (colours, type, surface, corners, tilt, motion). A person
should not have to know those knobs exist. This reads what the show already
says about itself, its brand notes and its logo, asks a model to choose the
values, and then checks the answer rather than trusting it: a theme that
cannot be read over the footage is worse than the default.
"""
import json
import os
from datetime import datetime, timezone
from typing import Any, Optional

from config.paths import paths
from services import ai_provider
from services.knowledge_base import load_kb_context

PACKS = ("clean", "collage", "editorial", "swiss", "poster", "terminal", "riso")
MOTIONS = (
    "stop-motion", "smooth", "kinetic", "calm", "digital", "snappy", "elastic", "cinematic",
    "slide", "reveal", "split", "typewriter", "zoom", "newsroom", "settle", "pinned",
    "highlighter", "grid", "slam", "typed",
)
FONTS = ("grotesk", "serif", "condensed", "mono")
SURFACES = ("none", "glass", "tag", "paper")
MARKS = ("fill", "color")
COLORS = ("ground", "sheet", "strip", "stripAlt", "ink", "muted", "accent", "highlight", "label", "onLabel", "figure")

BRAND_FILES = [
    ("01-brand-identity.md", 2500),
    ("07-thumbnail-guide.md", 3000),
    ("02-voice-and-tone.md", 1200),
    ("11-inspiration-channels.md", 1200),
]

SYSTEM = (
    "You are the designer for one podcast's short clips. Every clip of every episode "
    "will wear the look you choose, so it has to be unmistakably this show's and "
    "it has to stay legible over any footage.\n\n"
    "What goes on screen: an opening line over the first seconds, a name card for "
    "the guest, and short cards for figures, claims, quotes and named companies or "
    "people. They sit over the video in the space a face does not use.\n\n"
    "Choose:\n"
    f"- pack: the starting point, one of {', '.join(PACKS)}.\n"
    f"- motion: how things arrive, one of {', '.join(MOTIONS)}.\n"
    f"- fonts: display and label, each one of {', '.join(FONTS)}.\n"
    "- surface: what a card sits on. none is bold type straight on the shot with a "
    "shadow under it; glass a translucent tinted panel; tag a solid rounded label "
    "like a phone's own text tool; paper cut or torn stock.\n"
    "- radius: corner radius for glass and tag, 0 to 48.\n"
    "- tilt: degrees a tag or label leans, -6 to 6. 0 is calm, 2 to 3 is playful.\n"
    "- shadow: 0 to 0.6.\n"
    "- mark: how the word a line lands on stands out. fill puts a block of the "
    "highlight colour behind it; color sets the word in the highlight colour.\n"
    "- color: hex values for ink (main text), sheet (card surface), accent, "
    "highlight, muted (secondary text), label and onLabel (a small label and the "
    "text on it), figure (big numbers). Take them from the show's own brand.\n\n"
    "A show with a strong colour should see it. A calm interview show should not "
    "look like a hype channel. Prefer restraint to decoration.\n\n"
    "Answer with JSON and nothing else:\n"
    '{"pack": "clean", "motion": "settle", "fonts": {"display": "grotesk", "label": "grotesk"}, '
    '"surface": "none", "radius": 0, "tilt": 0, "shadow": 0.2, "mark": "fill", '
    '"color": {"ink": "#FFFFFF", "sheet": "#0D0D0D", "accent": "#00CED1", "highlight": "#00CED1", '
    '"muted": "#CCCCCC", "label": "#00CED1", "onLabel": "#0D0D0D", "figure": "#00CED1"}, '
    '"why": "two sentences on what this look says about the show"}'
)


def brand_kit_path() -> str:
    return os.path.join(paths["show"], "brand-kit.json")


def load_brand_kit() -> Optional[dict]:
    try:
        with open(brand_kit_path(), encoding="utf-8") as fh:
            kit = json.load(fh)
        return kit if isinstance(kit, dict) else None
    except (OSError, ValueError):
        return None


def save_brand_kit(kit: dict) -> str:
    path = brand_kit_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(kit, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, path)
    return path


def _hex(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    v = value.strip()
    if len(v) == 4 and v.startswith("#"):
        v = "#" + "".join(c * 2 for c in v[1:])
    try:
        int(v[1:], 16)
    except ValueError:
        return None
    return v.upper() if len(v) == 7 and v.startswith("#") else None


def _luminance(hex_color: str) -> float:
    def channel(c: int) -> float:
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    n = int(hex_color[1:], 16)
    r, g, b = n >> 16, (n >> 8) & 255, n & 255
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _readable_on(background: str) -> str:
    return "#FFFFFF" if contrast("#FFFFFF", background) >= contrast("#111111", background) else "#111111"


def logo_palette(path: Optional[str], count: int = 4) -> list[str]:
    """The logo's main colours, most used first, ignoring transparency."""
    if not path or not os.path.exists(path):
        return []
    try:
        from PIL import Image
        image = Image.open(path).convert("RGBA")
        image.thumbnail((200, 200))
        opaque = [(r, g, b) for r, g, b, a in image.getdata() if a > 200]
        if not opaque:
            return []
        flat = Image.new("RGB", (len(opaque), 1))
        flat.putdata(opaque)
        quant = flat.quantize(colors=count)
        palette = quant.getpalette() or []
        counts = sorted(quant.getcolors() or [], reverse=True)
        return [
            "#{:02X}{:02X}{:02X}".format(*palette[i * 3:i * 3 + 3])
            for _, i in counts
        ]
    except Exception:
        return []


def usable_theme(raw: Any) -> Optional[dict]:
    """The model's choice as a theme the renderer accepts, made legible where it was not."""
    if not isinstance(raw, dict):
        return None
    colors = raw.get("color") if isinstance(raw.get("color"), dict) else {}
    color = {k: h for k in COLORS if (h := _hex(colors.get(k)))}
    surface = raw.get("surface") if raw.get("surface") in SURFACES else "none"

    if surface == "none":
        # Type straight on footage only reads light, with its shadow under it.
        if "ink" not in color or _luminance(color["ink"]) < 0.6:
            color["ink"] = "#FFFFFF"
    else:
        sheet = color.setdefault("sheet", "#111111")
        if "ink" not in color or contrast(color["ink"], sheet) < 4.5:
            color["ink"] = _readable_on(sheet)
    if "highlight" in color and raw.get("mark") == "fill" and contrast(color["ink"], color["highlight"]) < 3:
        # A word on a highlight block it cannot be read against is a block.
        mark = "color"
    else:
        mark = raw.get("mark") if raw.get("mark") in MARKS else "fill"
    if "label" in color and ("onLabel" not in color or contrast(color["onLabel"], color["label"]) < 4.5):
        color["onLabel"] = _readable_on(color["label"])

    def number(key: str, lo: float, hi: float, default: float) -> float:
        try:
            return round(max(lo, min(hi, float(raw.get(key)))), 2)
        except (TypeError, ValueError):
            return default

    fonts = raw.get("fonts") if isinstance(raw.get("fonts"), dict) else {}
    theme = {
        "pack": raw.get("pack") if raw.get("pack") in PACKS else "clean",
        "placement": "overlay",
        "overrides": {
            "surface": surface,
            "radius": number("radius", 0, 48, 0),
            "tilt": number("tilt", -6, 6, 0),
            "shadow": number("shadow", 0, 0.6, 0.2),
            "mark": mark,
            "color": color,
        },
    }
    if raw.get("motion") in MOTIONS:
        theme["motion"] = raw["motion"]
    picked = {k: fonts[k] for k in ("display", "label") if fonts.get(k) in FONTS}
    if picked:
        theme["fonts"] = picked
    return theme


def _default_logo() -> Optional[str]:
    try:
        from services.asset_store import default_logo
        return default_logo()
    except Exception:
        return None


def design_show(model: Optional[str] = None, logo_path: Optional[str] = None,
                timeout: int = 300) -> Optional[dict]:
    """Ask for this show's look and return the brand kit to save, or None."""
    from services.visual_planner import visuals_model

    brand = load_kb_context(BRAND_FILES) or "(The show has not written down its brand.)"
    logo = logo_path or _default_logo()
    palette = logo_palette(logo)
    context = f"The show's own notes:\n{brand}"
    if palette:
        context += f"\n\nColours in the show's logo, most used first: {', '.join(palette)}."
    data, result = ai_provider.generate_json(
        f"{SYSTEM}\n\n{context}", purpose="show_design", timeout=timeout,
        model=model or visuals_model(),
    )
    theme = usable_theme(data)
    if not theme:
        return None
    return {
        "theme": theme,
        "why": data.get("why") if isinstance(data.get("why"), str) else None,
        "logo": logo,
        "logo_palette": palette,
        "designed_by": result.label or result.provider,
        "designed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
