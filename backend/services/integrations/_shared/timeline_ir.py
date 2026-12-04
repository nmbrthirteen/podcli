"""Timeline IR consumed by editor exporters."""
from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Optional


@dataclass
class MediaClip:
    path: Path
    fps: float
    duration_frames: int
    width: int
    height: int
    has_audio: bool = False
    audio_channels: int = 0


@dataclass
class CaptionLayer:
    path: Path
    fps: float
    duration_frames: int


@dataclass
class Marker:
    time_seconds: float
    name: str
    note: str = ""
    color: str = "blue"


@dataclass
class Short:
    title: str
    source: MediaClip
    captions: Optional[CaptionLayer] = None
    logo: Optional[CaptionLayer] = None
    markers: list[Marker] = field(default_factory=list)


@dataclass
class Project:
    name: str
    fps: float = 30.0
    width: int = 1080
    height: int = 1920
    shorts: list[Short] = field(default_factory=list)


@dataclass
class Reframe:
    """How a piece's picture sits in the sequence frame.

    "fit" shows the whole picture, "fill" covers the frame and crops the
    overflow. offset_x moves the picture right in sequence pixels.
    """
    mode: str = "fit"
    offset_x: float = 0.0


@dataclass
class Piece:
    media: MediaClip
    source_start: Fraction
    frames: int
    reframe: Reframe = field(default_factory=Reframe)


@dataclass
class CaptionCue:
    start_frame: int
    end_frame: int
    text: str


@dataclass
class ShortSequence:
    """One rendered short rebuilt from its source: pieces play back to back."""
    title: str
    width: int
    height: int
    fps: float
    pieces: list[Piece] = field(default_factory=list)
    captions: list[CaptionCue] = field(default_factory=list)

    @property
    def frames(self) -> int:
        return sum(p.frames for p in self.pieces)
