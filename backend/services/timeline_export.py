"""Editor timelines for a folder of rendered shorts.

`podcli export <folder>` reads every clip's .recipe.json and .srt and writes
timelines/ beside them: one sequence per clip, cut from the source episode
exactly where the render cut it, with the captions as an editable layer.

The render's face tracking moves the crop over time, and neither format
carries that path reliably, so each sequence holds one static reframe: the
picture fills the frame and centres on the face the episode shows most.
"""
from __future__ import annotations

import os
from fractions import Fraction
from pathlib import Path
from typing import Optional

from services.integrations._shared import fcpxml as fx
from services.integrations._shared.media_probe import probe_media
from services.integrations._shared.shorts_timeline import write_fcpxml, write_srt, write_xmeml
from services.integrations._shared.timeline_ir import CaptionCue, MediaClip, Piece, Reframe, ShortSequence

TARGETS = ("resolve", "fcp", "premiere")


def export_timelines(folder: str, targets: list[str], *, language: str = "en") -> dict:
    root = Path(folder).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Not a folder: {root}")
    unknown = [t for t in targets if t not in TARGETS]
    if unknown:
        raise ValueError(f"Unknown timeline target: {', '.join(unknown)}. Use {', '.join(TARGETS)} or all.")
    sequences, details, skipped = load_sequences(root)
    if not sequences:
        reasons = "; ".join(f"{os.path.basename(s['recipe'])}: {s['reason']}" for s in skipped)
        raise ValueError(f"No rendered clips with a .recipe.json in {root}" + (f" ({reasons})" if reasons else ""))

    out_dir = root / "timelines"
    name = root.name
    timelines: dict[str, str] = {}
    if "fcp" in targets:
        timelines["fcp"] = str(write_fcpxml(sequences, out_dir / f"{name}.fcpxml", project_name=name, language=language))
    resolve_all: list[str] = []
    if "resolve" in targets:
        # A Resolve timeline has one format and rate, so each group of shorts gets its own file.
        groups: dict[tuple, list[ShortSequence]] = {}
        for seq in sequences:
            groups.setdefault((seq.width, seq.height, round(seq.fps, 3)), []).append(seq)
        for (width, height, fps), group in groups.items():
            label = f" (Resolve, {width}x{height} {fps:g}fps)" if len(groups) > 1 else " (Resolve)"
            resolve_all.append(str(write_fcpxml(
                group, out_dir / f"{name}{label}.fcpxml", project_name=name, language=language, compound=True,
            )))
        timelines["resolve"] = resolve_all[0]
    premiere_captions: list[str] = []
    if "premiere" in targets:
        timelines["premiere"] = str(write_xmeml(sequences, out_dir / f"{name} (Premiere).xml", project_name=name))
        used: set[str] = set()
        for seq, info in zip(sequences, details):
            if not seq.captions:
                continue
            stem = _unique(info["clip_stem"], used)
            path = str(write_srt(seq, out_dir / "Premiere captions" / f"{stem}.srt"))
            info["premiere_captions"] = path
            premiere_captions.append(path)
    for info in details:
        info.pop("clip_stem")

    result = {
        "ok": True,
        "folder": str(root),
        "timelines_dir": str(out_dir),
        "timelines": timelines,
        "premiere_captions": premiere_captions,
        "sequences": details,
        "skipped": skipped,
    }
    if len(resolve_all) > 1:
        result["resolve_all"] = resolve_all
    return result


def load_sequences(root: Path) -> tuple[list[ShortSequence], list[dict], list[dict]]:
    """(sequences, one detail dict per sequence, skipped recipes with reasons)."""
    from services import clip_recipe

    loaded: list[tuple[Path, dict]] = []
    skipped: list[dict] = []
    for path in sorted(root.glob("*.recipe.json")):
        try:
            loaded.append((path, clip_recipe.load(str(path))))
        except (OSError, ValueError) as e:
            skipped.append({"recipe": str(path), "reason": str(e)})
    superseded = {os.path.abspath(r["previous"]) for _, r in loaded if r.get("previous")}

    sequences: list[ShortSequence] = []
    details: list[dict] = []
    for path, recipe in loaded:
        # The folder may have moved since the render, so look beside the recipe first.
        clip = root / os.path.basename(recipe.get("output") or "")
        if not clip.is_file():
            clip = Path(recipe.get("output") or "")
        if os.path.abspath(recipe.get("output") or "") in superseded:
            skipped.append({"recipe": str(path), "reason": "a newer version of this clip replaced it"})
            continue
        if not clip.is_file():
            skipped.append({"recipe": str(path), "reason": "the rendered clip is missing"})
            continue
        try:
            _source_path(recipe)
            words, face_map = clip_recipe.load_words(recipe)
            seq, info = build_sequence(recipe, clip, words=words, face_map=face_map)
        except (OSError, ValueError, RuntimeError) as e:
            skipped.append({"recipe": str(path), "reason": str(e)})
            continue
        sequences.append(seq)
        details.append({"recipe": str(path), **info})
    return sequences, details, skipped


def build_sequence(recipe: dict, clip: Path, *, words: list, face_map: Optional[dict]) -> tuple[ShortSequence, dict]:
    from services.clip_generator import plan_play_ranges
    from services import clip_recipe
    from services.transcript_parser import srt_blocks

    settings = recipe.get("settings") or {}
    source_path = _source_path(recipe)
    out = probe_media(clip)
    source = _media(source_path)
    if not source.width:
        raise ValueError("the episode has no picture, so there is no source video to cut")
    fps = out["fps"]

    ranges = recipe.get("play_ranges") or plan_play_ranges(
        start_second=float(recipe["start_second"]),
        end_second=float(recipe["end_second"]),
        keep_segments=recipe.get("keep_segments"),
        hook=clip_recipe.valid_hook(recipe),
        trim_opening=recipe.get("trim_opening"),
        transcript_words=words,
        source_duration=source.duration_frames / source.fps,
        format=settings.get("format", "vertical"),
    )

    reframe, reframe_kind = _reframe(settings, face_map, source, out["width"], out["height"])
    pieces: list[Piece] = []
    for r in ranges:
        start_frame = round(float(r["start"]) * source.fps)
        pieces.append(Piece(
            media=source,
            source_start=Fraction(start_frame) / fx.fps_fraction(source.fps),
            frames=round((float(r["end"]) - float(r["start"])) * fps),
            reframe=reframe,
        ))
    fade = float(settings.get("bookend_fade") or 0.0)
    overlaps = recipe.get("bookend_overlaps")
    # The render crossfades each bookend into the clip, so the pair overlaps by
    # the fade. The overlapped part drops from the bookend's side, which keeps
    # the clip whole and lands it, and its captions, where the render put it.
    intro = _bookend_path(settings, overlaps, "intro")
    if intro:
        piece = _whole(_media(intro), fps)
        overlap = _rendered_overlap(overlaps, "intro", fade, piece.frames / fps, _seconds(pieces, fps))
        piece.frames -= round(overlap * fps)
        pieces.insert(0, piece)
    outro = _bookend_path(settings, overlaps, "outro")
    if outro:
        piece = _whole(_media(outro), fps)
        cut = round(_rendered_overlap(overlaps, "outro", fade, _seconds(pieces, fps), piece.frames / fps) * fps)
        piece.source_start += fx.frames_to_seconds(cut, fps)
        piece.frames -= cut
        pieces.append(piece)

    captions: list[CaptionCue] = []
    srt = clip.with_suffix(".srt")
    if srt.is_file():
        for block in srt_blocks(srt.read_text(encoding="utf-8", errors="replace")):
            captions.append(CaptionCue(
                start_frame=round(block["start"] * fps),
                end_frame=round(block["end"] * fps),
                text=block["text"],
            ))

    seq = ShortSequence(
        title=recipe.get("title") or clip.stem,
        width=out["width"],
        height=out["height"],
        fps=fps,
        pieces=pieces,
        captions=captions,
    )
    info = {
        "title": seq.title,
        "clip": str(clip),
        "clip_stem": clip.stem,
        "source": str(source_path),
        "width": seq.width,
        "height": seq.height,
        "fps": round(fps, 3),
        "duration": round(seq.frames / fps, 3),
        "pieces": len(pieces),
        "captions": len(captions),
        "reframe": reframe_kind,
    }
    warnings = []
    drift = abs(seq.frames - out["duration_frames"]) / fps
    if drift >= 0.5:
        warnings.append(
            f"the timeline runs {seq.frames / fps:.2f}s and the rendered clip {out['duration_frames'] / fps:.2f}s; "
            "the render may have used settings this recipe does not record"
        )
    if overlaps is None and fade > 0 and (intro or outro):
        warnings.append(
            "this clip was rendered before podcli recorded bookend overlaps, so the intro and outro "
            "assume the full fade; re-render the clip for an exact timeline"
        )
    if warnings:
        info["warning"] = ". ".join(warnings)
    return seq, info


def _source_path(recipe: dict) -> Path:
    path = Path(recipe["video"])
    if not path.is_file():
        raise ValueError(f"the source episode is missing: {path}")
    return path


def _media(path: Path) -> MediaClip:
    info = probe_media(path)
    return MediaClip(
        path=path.resolve(),
        fps=info["fps"],
        duration_frames=info["duration_frames"],
        width=info["width"],
        height=info["height"],
        has_audio=info["has_audio"],
        audio_channels=info["audio_channels"],
    )


def _whole(media: MediaClip, fps: float) -> Piece:
    frames = round(Fraction(media.duration_frames) / fx.fps_fraction(media.fps) * fx.fps_fraction(fps))
    return Piece(media=media, source_start=Fraction(0), frames=frames)


def _seconds(pieces: list[Piece], fps: float) -> float:
    return sum(p.frames for p in pieces) / fps


def _bookend_path(settings: dict, overlaps: Optional[dict], kind: str) -> Optional[Path]:
    """The intro or outro file the render used, or None when it used none."""
    path = settings.get(f"{kind}_path")
    if not path:
        return None
    # Recipes from before bookend_overlaps cannot say whether the render found
    # the file, so a missing one fails the clip rather than shifting captions.
    if overlaps is not None and kind not in overlaps:
        return None
    if not os.path.isfile(path):
        raise ValueError(f"the {kind} this clip was rendered with is missing: {path}")
    return Path(path)


def _rendered_overlap(overlaps: Optional[dict], kind: str, fade: float, first: float, second: float) -> float:
    if overlaps is not None:
        return float(overlaps.get(kind) or 0.0)
    return _bookend_overlap(fade, first, second)


def _bookend_overlap(fade: float, first: float, second: float) -> float:
    """Seconds concat_outro crossfades when it joins `first` to `second`, clamped the way it clamps."""
    if fade <= 0:
        return 0.0
    overlap = min(fade, max(0.05, first - 0.05))
    if second > 0:
        overlap = min(overlap, max(0.05, second - 0.05))
    return overlap if first - overlap >= 0.05 and overlap >= 0.05 else 0.0


def _reframe(settings: dict, face_map: Optional[dict], source: MediaClip, width: int, height: int) -> tuple[Reframe, str]:
    """A static stand-in for the render's crop: fill the frame, centred on the main face."""
    from services.formats import get_format

    if not get_format(settings.get("format", "vertical")).reframe:
        return Reframe("fit"), "fit"
    scale = max(width / source.width, height / source.height)
    center_x = source.width / 2
    kind = "center"
    clusters = (face_map or {}).get("clusters") or []
    if settings.get("crop_strategy", "face") != "center" and clusters and not (face_map or {}).get("is_split_screen"):
        center_x = float(max(clusters, key=lambda c: c.get("count", 0))["center_x"])
        kind = "face"
    limit = (source.width * scale - width) / 2
    offset = max(-limit, min(limit, (source.width / 2 - center_x) * scale))
    return Reframe("fill", offset), kind


def _unique(stem: str, used: set[str]) -> str:
    name, n = stem, 2
    while name in used:
        name = f"{stem}-{n}"
        n += 1
    used.add(name)
    return name
