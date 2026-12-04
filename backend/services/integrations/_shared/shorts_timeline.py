"""Editor timelines for rendered shorts: FCPXML 1.10 and xmeml v4.

Each short becomes its own sequence at the short's resolution and frame rate.
The pieces reference the source episode trimmed to what the render played,
so the editor can roll any in or out point back into the full recording.

FCPXML carries the captions as native SRT captions anchored to the piece
they start in. xmeml has no caption element Premiere imports, so its
captions travel as an .srt beside the timeline, on the same clock.

Final Cut opens every project in an event. Resolve imports one timeline per
file, so its variant wraps each short in a compound clip and lines them up on
one timeline, the shape the Resolve integration already ships.
"""
from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path

from . import fcpxml as fx
from .multicam_xml import _basic_motion, _pathurl, _rate, _text
from .timeline_ir import MediaClip, Piece, Reframe, ShortSequence


def _scale(media: MediaClip, reframe: Reframe, width: int, height: int) -> float:
    return (min if reframe.mode == "fit" else max)(width / media.width, height / media.height)


def write_fcpxml(
    sequences: list[ShortSequence],
    out_path: Path,
    *,
    project_name: str,
    language: str = "en",
    compound: bool = False,
) -> Path:
    if not sequences:
        raise ValueError("No shorts to put on a timeline")
    formats: dict[tuple, str] = {}
    format_els: list[ET.Element] = []
    assets: dict[Path, str] = {}
    asset_els: list[ET.Element] = []
    next_id = [1]
    style_ids = [0]

    def new_id() -> str:
        rid = f"r{next_id[0]}"
        next_id[0] += 1
        return rid

    def format_id(width: int, height: int, fps: float) -> str:
        key = (width, height, round(fps, 3))
        if key not in formats:
            formats[key] = new_id()
            format_els.append(fx.make_format(formats[key], fps, width, height))
        return formats[key]

    def asset_id(media: MediaClip) -> str:
        if media.path not in assets:
            assets[media.path] = new_id()
            asset_els.append(fx.make_asset(
                asset_id=assets[media.path],
                name=media.path.name,
                media_path=media.path,
                frames=media.duration_frames,
                fps=media.fps,
                format_id=format_id(media.width, media.height, media.fps),
                has_video=True,
                has_audio=media.has_audio,
                audio_channels=media.audio_channels,
            ))
        return assets[media.path]

    def caption(parent: ET.Element, local_offset: Fraction, duration: Fraction, text: str) -> None:
        style_ids[0] += 1
        sid = f"ts{style_ids[0]}"
        el = ET.SubElement(parent, "caption", {
            "lane": "1",
            "offset": fx.seconds_to_time(local_offset),
            "name": text[:64],
            # FCP gives every caption its own clock starting at one hour.
            "start": "3600s",
            "duration": fx.seconds_to_time(duration),
            "role": f"SRT?captionFormat=SRT.{language}",
        })
        body = ET.SubElement(el, "text")
        ET.SubElement(body, "text-style", {"ref": sid}).text = text
        style = ET.SubElement(el, "text-style-def", {"id": sid})
        ET.SubElement(style, "text-style", {
            "font": "Helvetica",
            "fontSize": "13",
            "fontFace": "Regular",
            "fontColor": "1 1 1 1",
            "backgroundColor": "0 0 0 1",
        })

    def sequence_el(seq: ShortSequence) -> ET.Element:
        fmt = format_id(seq.width, seq.height, seq.fps)
        el = ET.Element("sequence", {
            "format": fmt,
            "tcStart": "0s",
            "tcFormat": fx.tc_format(seq.fps),
            "duration": fx.rational_time(seq.frames, seq.fps),
            "audioLayout": "stereo",
            "audioRate": "48k",
        })
        spine = ET.SubElement(el, "spine")
        at = 0
        for piece in seq.pieces:
            attrs = {
                "ref": asset_id(piece.media),
                "offset": fx.rational_time(at, seq.fps),
                "name": seq.title,
                "start": fx.seconds_to_time(piece.source_start),
                "duration": fx.rational_time(piece.frames, seq.fps),
                "tcFormat": fx.tc_format(piece.media.fps),
            }
            if piece.media.has_audio:
                attrs["audioRole"] = "dialogue"
            clip = ET.SubElement(spine, "asset-clip", attrs)
            ET.SubElement(clip, "adjust-conform", {"type": piece.reframe.mode})
            if piece.reframe.offset_x:
                # FCPXML positions in percent of the frame height on both axes.
                ET.SubElement(clip, "adjust-transform", {
                    "position": f"{piece.reframe.offset_x / seq.height * 100:.4f} 0",
                })
            for cue in seq.captions:
                end = min(cue.end_frame, seq.frames)
                if not at <= cue.start_frame < at + piece.frames or end <= cue.start_frame:
                    continue
                # A connected clip's offset is on its parent's clock, which is
                # source time. It may run past the parent's end, so a caption
                # that spans a cut stays one caption.
                caption(
                    clip,
                    piece.source_start + fx.frames_to_seconds(cue.start_frame - at, seq.fps),
                    fx.frames_to_seconds(end - cue.start_frame, seq.fps),
                    cue.text,
                )
            at += piece.frames
        return el

    built = [(seq, sequence_el(seq)) for seq in sequences]
    library = ET.Element("library")
    event = ET.SubElement(library, "event", {"name": project_name})
    media_els: list[ET.Element] = []
    if compound:
        first = sequences[0]
        master_fmt = format_id(first.width, first.height, first.fps)
        # Floored so a ref-clip never runs past the compound it plays.
        master_frames = [math.floor(fx.frames_to_seconds(s.frames, s.fps) * fx.fps_fraction(first.fps)) for s in sequences]
        project = ET.SubElement(event, "project", {"name": project_name})
        master = ET.SubElement(project, "sequence", {
            "format": master_fmt,
            "tcStart": "0s",
            "tcFormat": fx.tc_format(first.fps),
            "duration": fx.rational_time(sum(master_frames), first.fps),
            "audioLayout": "stereo",
            "audioRate": "48k",
        })
        spine = ET.SubElement(master, "spine")
        at = 0
        for (seq, seq_el), frames in zip(built, master_frames):
            mid = new_id()
            media = ET.Element("media", {"id": mid, "name": seq.title})
            media.append(seq_el)
            media_els.append(media)
            ET.SubElement(spine, "ref-clip", {
                "ref": mid,
                "offset": fx.rational_time(at, first.fps),
                "name": seq.title,
                "start": "0s",
                "duration": fx.rational_time(frames, first.fps),
            })
            at += frames
    else:
        for seq, seq_el in built:
            ET.SubElement(event, "project", {"name": seq.title}).append(seq_el)

    fx.write_fcpxml(out_path, format_els + asset_els + media_els, library, version="1.10")
    return out_path


def write_xmeml(sequences: list[ShortSequence], out_path: Path, *, project_name: str) -> Path:
    if not sequences:
        raise ValueError("No shorts to put on a timeline")
    root = ET.Element("xmeml", {"version": "4"})
    project = ET.SubElement(root, "project")
    _text(project, "name", project_name)
    children = ET.SubElement(project, "children")
    files: dict[Path, str] = {}
    counter = [0]

    def file_el(parent: ET.Element, media: MediaClip) -> None:
        if media.path in files:
            ET.SubElement(parent, "file", {"id": files[media.path]})
            return
        files[media.path] = f"file-{len(files) + 1}"
        f = ET.SubElement(parent, "file", {"id": files[media.path]})
        _text(f, "name", media.path.name)
        _text(f, "pathurl", _pathurl(str(media.path)))
        _rate(f, media.fps)
        _text(f, "duration", media.duration_frames)
        fm = ET.SubElement(f, "media")
        sc = ET.SubElement(ET.SubElement(fm, "video"), "samplecharacteristics")
        _rate(sc, media.fps)
        _text(sc, "width", media.width)
        _text(sc, "height", media.height)
        if media.has_audio:
            _text(ET.SubElement(fm, "audio"), "channelcount", media.audio_channels or 2)

    def clipitem(track: ET.Element, seq: ShortSequence, piece: Piece, at: int) -> ET.Element:
        counter[0] += 1
        item = ET.SubElement(track, "clipitem", {"id": f"clipitem-{counter[0]}"})
        _text(item, "name", seq.title)
        _text(item, "enabled", "TRUE")
        _text(item, "duration", round(Fraction(piece.media.duration_frames) / fx.fps_fraction(piece.media.fps) * fx.fps_fraction(seq.fps)))
        _rate(item, seq.fps)
        _text(item, "start", at)
        _text(item, "end", at + piece.frames)
        src_in = round(piece.source_start * fx.fps_fraction(seq.fps))
        _text(item, "in", src_in)
        _text(item, "out", src_in + piece.frames)
        file_el(item, piece.media)
        return item

    for i, seq in enumerate(sequences, start=1):
        el = ET.SubElement(children, "sequence", {"id": f"sequence-{i}"})
        _text(el, "name", seq.title)
        _text(el, "duration", seq.frames)
        _rate(el, seq.fps)
        media = ET.SubElement(el, "media")
        video = ET.SubElement(media, "video")
        chars = ET.SubElement(ET.SubElement(video, "format"), "samplecharacteristics")
        _rate(chars, seq.fps)
        _text(chars, "width", seq.width)
        _text(chars, "height", seq.height)
        _text(chars, "pixelaspectratio", "square")
        vtrack = ET.SubElement(video, "track")
        audio = ET.SubElement(media, "audio")
        _text(audio, "numOutputChannels", 2)
        channels = max((min(2, p.media.audio_channels or 2) for p in seq.pieces if p.media.has_audio), default=0)
        atracks = [ET.SubElement(audio, "track") for _ in range(channels)]
        at = 0
        for piece in seq.pieces:
            item = clipitem(vtrack, seq, piece, at)
            scale = _scale(piece.media, piece.reframe, seq.width, seq.height)
            center = (piece.reframe.offset_x / seq.width, 0.0) if piece.reframe.offset_x else None
            if abs(scale - 1.0) > 1e-6 or center:
                _basic_motion(item, scale * 100, center)
            if piece.media.has_audio:
                # xmeml addresses one channel per track, so a stereo source
                # lands as an L and an R clip.
                for ch in range(min(len(atracks), piece.media.audio_channels or 2)):
                    a = clipitem(atracks[ch], seq, piece, at)
                    st = ET.SubElement(a, "sourcetrack")
                    _text(st, "mediatype", "audio")
                    _text(st, "trackindex", ch + 1)
            at += piece.frames
        for track in atracks:
            _text(track, "enabled", "TRUE")

    ET.indent(ET.ElementTree(root), space="  ")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n'
        + ET.tostring(root, encoding="unicode") + "\n",
        encoding="utf-8",
    )
    return out_path


def write_srt(seq: ShortSequence, out_path: Path) -> Path:
    """The sequence's captions as an .srt that lines up with it at 00:00."""
    from services.subtitle_export import _timestamp

    cues = [c for c in seq.captions if min(c.end_frame, seq.frames) > c.start_frame]
    blocks = []
    for n, cue in enumerate(cues, start=1):
        start = float(fx.frames_to_seconds(cue.start_frame, seq.fps))
        end = float(fx.frames_to_seconds(min(cue.end_frame, seq.frames), seq.fps))
        blocks.append(f"{n}\n{_timestamp(start, False)} --> {_timestamp(end, False)}\n{cue.text}\n")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(blocks), encoding="utf-8")
    return out_path
