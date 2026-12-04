"""How a clip lays its people out on the delivery frame.

speaker  today's tracked single crop.
split    two people, stacked on a tall frame and side by side on a wide or
         square one, each tracked in their own half.
inset    the active speaker full frame, with the other person, or the wide
         camera of a multicam episode, in a small picture in a top corner.
wide     the whole source frame fitted inside the delivery frame, over a
         blurred, darkened copy of itself.
auto     split when two people are on screen for most of the clip and never
         leave it for long, else speaker.

Every layout renders in the one crop encode the speaker crop already uses, so
a layout costs no extra generation. A layout that needs two people and finds
one renders speaker and says so in the report.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from statistics import median
from typing import Optional

from services.face_track_helpers import (
    seats_from_frames,
    update_tripod_camera,
)
from services.motion_filters import (
    build_cam_expr,
    simplify_keyframes,
)
from utils.log import log_event, timed

LAYOUTS = ("auto", "speaker", "split", "inset", "wide")

# Share of sampled frames that must hold both people for auto to pick split.
TWO_SHOT_SHARE = 0.6

# Seconds the pair may be missing in all before auto refuses split: a cut to a
# close-up would slice the one face across both halves. A gap no longer than
# BLINK is the detector missing a face for a frame or two, and does not count.
ONE_FACE_LIMIT = 1.0
BLINK = 0.3
# Sample times subtract a hair off: 0.8 - 0.5 is just over 0.3.
TIME_SLACK = 1e-6

# A face more than this many times the other's width is a picture-in-picture
# or a photo on the wall, not a second person in the conversation.
MAX_FACE_RATIO = 3.0

# The seam between split halves, as a share of the frame's short side.
SEAM_SHARE = 0.011
SEAM_COLOR = "0x0B0B0D"

# A person's crop puts their face this tall in it, and their face's centre
# this far down it.
SPLIT_FACE_SHARE = 0.34
PIP_FACE_SHARE = 0.42
MAIN_FACE_SHARE = 0.30
HEAD_LINE = 0.40

# No person crop is shorter than this share of the source, so a small face
# is never blown up past what the source resolution can hold.
MIN_CROP_SHARE = 0.34

# A head is this much wider and taller than the face box YuNet draws.
HEAD_WIDTH = 1.5
HEAD_HEIGHT = 1.4
# YuNet's box centres near the bridge of the nose; the brows sit this share
# of its height above that, and the forehead above them may be covered.
BROW_LINE = 0.2

PIP_WIDTH_SHARE = 0.30
PIP_RADIUS_SHARE = 0.07
PIP_OUTLINE_ALPHA = 0.55

# Active speaker without diarization: how much better the other face must
# score, for how long, and how long a choice holds before it may change.
ACTIVE_MARGIN = 0.15
ACTIVE_SWITCH_AFTER = 1.5
ACTIVE_HOLD = 3.0

# In a camera pointed at one person, a face further than this share of the
# width from where they sit is someone else.
OWN_FACE_REACH = 0.15

# Yaw under this reads as facing the camera.
FACING_DEAD_YAW = 0.08

# Darkened background of the wide layout: luma kept, chroma kept.
WIDE_LUMA = 0.55
WIDE_CHROMA = 0.8

# Reference geometry from the caption renderer (remotion/src/types.ts), in
# units of a 1920-tall frame.
REFERENCE_HEIGHT = 1920
SAFE_TALL = {"top": 200, "bottom": 460, "side": 120}
SAFE_WIDE = {"top": 90, "bottom": 150, "side": 120}
LOGO_INSET = 180
LOGO_HEIGHT = 126
LOGO_GAP = 24
TWO_LINE_CAPTION = 274


@dataclass(frozen=True)
class Box:
    x: int
    y: int
    w: int
    h: int


def even(value: float) -> int:
    return int(round(value / 2.0)) * 2


def _safe(width: int, height: int) -> dict:
    return SAFE_TALL if width < height else SAFE_WIDE


def _ref(height: int) -> float:
    return height / REFERENCE_HEIGHT


# ── Geometry ────────────────────────────────────────────────────────────


def stacks(width: int, height: int) -> bool:
    """Whether split stacks top and bottom. Only a tall frame does."""
    return width < height


def seam_width(width: int, height: int) -> int:
    return even(min(width, height) * SEAM_SHARE)


def split_boxes(width: int, height: int) -> tuple[Box, Box]:
    """The two halves of a split, first person first, with the seam between."""
    seam = seam_width(width, height)
    if stacks(width, height):
        first = even((height - seam) / 2.0)
        return Box(0, 0, width, first), Box(0, first + seam, width, height - first - seam)
    first = even((width - seam) / 2.0)
    return Box(0, 0, first, height), Box(first + seam, 0, width - first - seam, height)


def pip_aspect(width: int, height: int, wide_shot: bool) -> float:
    """Width over height of the picture in picture."""
    if wide_shot or width > height:
        return 16 / 9
    return 1.0 if width == height else 0.8


def inset_box(
    width: int,
    height: int,
    corner: str,
    aspect: float,
    logo_corner: Optional[str] = None,
    logo_scale: float = 1.0,
) -> Box:
    """The picture in picture, in a top corner, under the logo when they share it.

    corner: "left" or "right". logo_corner the same, for a logo drawn in a
    top corner, else None.
    """
    s = _ref(height)
    safe = _safe(width, height)
    w = even(width * PIP_WIDTH_SHARE)
    h = even(w / aspect)
    top = safe["top"] * s
    if logo_corner == corner:
        top = max(top, (LOGO_INSET + LOGO_HEIGHT * logo_scale + LOGO_GAP) * s)
    side = safe["side"] * s
    x = side if corner == "left" else width - side - w
    return Box(even(x), even(top), w, h)


def inset_corner(yaw: Optional[float], face_offset: float = 0.0) -> str:
    """The top corner opposite where the main subject faces.

    yaw: the subject's median yaw, negative facing image-left. A frontal
    face leaves the side with more room: face_offset is the face's distance
    from the crop centre, negative left of it. Right when nothing decides,
    since a logo defaults to the top left.
    """
    if yaw is not None and abs(yaw) >= FACING_DEAD_YAW:
        return "right" if yaw < 0 else "left"
    if face_offset > 0:
        return "left"
    return "right"


def wide_box(src_w: int, src_h: int, width: int, height: int) -> Box:
    """The sharp source frame of the wide layout.

    Fitted to the frame and centred, then lifted when it would reach into the
    band a two-line caption takes, so the words sit under the picture.
    """
    scale = min(width / src_w, height / src_h)
    w, h = even(src_w * scale), even(src_h * scale)
    w, h = min(w, width), min(h, height)
    s = _ref(height)
    safe = _safe(width, height)
    band = (safe["bottom"] + TWO_LINE_CAPTION + LOGO_GAP) * s
    y = (height - h) / 2.0
    if h < height:
        y = max(min(y, height - band - h), min(safe["top"] * s, (height - h) / 2.0))
    return Box(even((width - w) / 2.0), even(max(0.0, y)), w, h)


def person_crop(
    face_h: float,
    face_cy: float,
    aspect: float,
    src_w: int,
    src_h: int,
    face_share: float,
) -> tuple[int, int, int]:
    """(crop_w, crop_h, crop_y) of a crop that frames one person at `aspect`."""
    crop_h = max(face_h / face_share, src_h * MIN_CROP_SHARE)
    crop_h = min(crop_h, src_h, src_w / aspect)
    crop_w = min(even(crop_h * aspect), src_w - src_w % 2)
    crop_h = min(even(crop_w / aspect), src_h - src_h % 2)
    return crop_w, crop_h, crop_top(face_cy, crop_h, src_h)


def crop_top(face_cy: float, crop_h: int, src_h: int) -> int:
    """The crop's top edge, with the face centre on the head line."""
    return int(min(max(0.0, face_cy - crop_h * HEAD_LINE), src_h - crop_h))


def clear_of_pip(face: Box, pip: Box, margin: int, width: int, keep: Optional[Box] = None) -> int:
    """How far to move the main picture sideways so the face misses the inset.

    Output pixels, negative to the left. Zero when they already miss: the
    margin is kept sideways, and brows just under the inset's edge are clear.
    Never
    so far that `keep`, the head around the face, leaves a frame `width`
    wide: on a close-up an inset over the hair beats half a head.
    """
    keep = keep or face
    if face.y >= pip.y + pip.h or face.y + face.h <= pip.y:
        return 0
    if pip.x + pip.w / 2.0 > face.x + face.w / 2.0:
        overlap = face.x + face.w - (pip.x - margin)
        return -min(overlap, max(0, keep.x - margin)) if overlap > 0 else 0
    overlap = pip.x + pip.w + margin - face.x
    return min(overlap, max(0, width - margin - keep.x - keep.w)) if overlap > 0 else 0


# ── Who is on screen ────────────────────────────────────────────────────


def find_seats(detections: list, width: int) -> Optional[tuple[int, int]]:
    """The x of the two places people sit, left first, or None for one person."""
    return seats_from_frames([[float(f["cx"]) for f in faces] for _, faces in detections], width)


def seat_faces(detections: list, seats: tuple[int, int]) -> list:
    """Each sample as (t, [face in the left seat or None, face in the right seat or None]).

    A face belongs to the nearer seat, and only within half the distance
    between the seats. Two faces on one seat keep the wider.
    """
    reach = (seats[1] - seats[0]) / 2.0
    out = []
    for t, faces in detections:
        held: list = [None, None]
        for face in faces:
            gaps = [abs(face["cx"] - x) for x in seats]
            k = 0 if gaps[0] <= gaps[1] else 1
            if gaps[k] > reach:
                continue
            if held[k] is None or face["fw"] > held[k]["fw"]:
                held[k] = face
        out.append((t, held))
    return out


def _paired(detections: list, width: int) -> list[bool]:
    """Per sample, whether both seats hold comparable faces."""
    seats = find_seats(detections, width)
    if seats is None:
        return [False] * len(detections)
    out = []
    for _, held in seat_faces(detections, seats):
        if held[0] is None or held[1] is None:
            out.append(False)
            continue
        ratio = max(held[0]["fw"], held[1]["fw"]) / max(1.0, min(held[0]["fw"], held[1]["fw"]))
        out.append(ratio <= MAX_FACE_RATIO)
    return out


def two_people_share(detections: list, width: int) -> float:
    """Share of sampled frames that show both seats filled by comparable faces."""
    if not detections:
        return 0.0
    return sum(_paired(detections, width)) / len(detections)


def one_face_time(detections: list, width: int) -> float:
    """Seconds the pair is missing, in gaps longer than BLINK."""
    if not detections:
        return 0.0
    times = [t for t, _ in detections]
    step = median([b - a for a, b in zip(times, times[1:])]) if len(times) > 1 else 0.0
    total = 0.0
    since: Optional[float] = None
    for t, paired in zip(times + [times[-1] + step], _paired(detections, width) + [True]):
        if not paired and since is None:
            since = t
        elif paired and since is not None:
            if t - since > BLINK + TIME_SLACK:
                total += t - since
            since = None
    return total


def pick_layout(detections: list, width: int) -> str:
    """What auto renders: split when two people hold most of the clip and miss under ONE_FACE_LIMIT."""
    if two_people_share(detections, width) < TWO_SHOT_SHARE:
        return "speaker"
    return "split" if one_face_time(detections, width) <= ONE_FACE_LIMIT + TIME_SLACK else "speaker"


def presence_score(face: Optional[dict], width: int) -> float:
    """How much a face looks like the one to watch: its width, more if central."""
    if face is None:
        return 0.0
    off = abs(face["cx"] - width / 2.0) / (width / 2.0)
    return float(face["fw"]) * (1.0 - 0.5 * min(1.0, off))


def _smoothed(values: list[float], times: list[float], window: float = 1.0) -> list[float]:
    out = []
    lo = hi = 0
    for i, t in enumerate(times):
        while times[lo] < t - window / 2:
            lo += 1
        while hi + 1 < len(times) and times[hi + 1] <= t + window / 2:
            hi += 1
        out.append(median(values[lo:hi + 1]))
    return out


def active_runs_from_presence(
    samples: list,
    width: int,
    duration: float,
    margin: float = ACTIVE_MARGIN,
    switch_after: float = ACTIVE_SWITCH_AFTER,
    hold: float = ACTIVE_HOLD,
) -> list[tuple[float, float, int]]:
    """Who is active when, by size and centrality: [(start, end, seat)].

    For a clip with no speaker labels. Scores are median-filtered over a
    second, then the other seat takes over only when it has led by `margin`
    for `switch_after` seconds, and never within `hold` of the last change.
    The change lands where its lead began, which an offline render can do.
    """
    if not samples:
        return [(0.0, duration, 0)]
    times = [t for t, _ in samples]
    scores = [
        _smoothed([presence_score(held[k], width) for _, held in samples], times)
        for k in (0, 1)
    ]
    opening = [i for i, t in enumerate(times) if t <= times[0] + 2.0]
    current = 0 if sum(scores[0][i] for i in opening) >= sum(scores[1][i] for i in opening) else 1
    runs = [[0.0, current]]
    lead_from = None
    for i, t in enumerate(times):
        other = 1 - current
        leads = scores[other][i] > scores[current][i] * (1.0 + margin)
        if not leads:
            lead_from = None
            continue
        if lead_from is None:
            lead_from = t
        at = max(lead_from, runs[-1][0] + hold)
        if t - lead_from >= switch_after and at <= t:
            runs.append([at, other])
            current = other
            lead_from = None
    return [
        (start, runs[k + 1][0] if k + 1 < len(runs) else duration, seat)
        for k, (start, seat) in enumerate(runs)
    ]


def active_runs_from_turns(
    turns: list,
    seat_of: dict,
    duration: float,
    hold: float = ACTIVE_HOLD,
) -> Optional[list[tuple[float, float, int]]]:
    """Who is active when, from speaker turns: [(start, end, seat)], or None.

    turns: [(start, end, speaker)] in clip time. A turn whose speaker has no
    seat, or one shorter than `hold`, keeps the seat before it. None when no
    turn could be seated.
    """
    runs: list[list] = []
    for start, end, speaker in sorted(turns):
        seat = seat_of.get(speaker)
        if seat is None:
            continue
        if not runs:
            runs.append([0.0, seat])
        elif seat != runs[-1][1] and start - runs[-1][0] >= hold and end - start >= hold / 2:
            runs.append([start, seat])
    if not runs:
        return None
    return [
        (start, runs[k + 1][0] if k + 1 < len(runs) else duration, seat)
        for k, (start, seat) in enumerate(runs)
    ]


def speaker_turns(words: Optional[list], clip_start: float, duration: float) -> list:
    """[(start, end, speaker)] in clip time, one per run of a speaker's words."""
    turns: list[list] = []
    for w in sorted(words or [], key=lambda x: x["start"]):
        speaker = w.get("speaker")
        if speaker is None:
            continue
        start = round(max(0.0, w["start"] - clip_start), 3)
        end = round(min(duration, w["end"] - clip_start), 3)
        if turns and turns[-1][2] == speaker:
            turns[-1][1] = end
        else:
            turns.append([start, end, speaker])
    return [tuple(t) for t in turns]


def seats_for_speakers(face_map: Optional[dict], seats: tuple[int, int]) -> dict:
    """Speaker label to seat, through the episode face map's clusters."""
    if not face_map:
        return {}
    clusters = face_map.get("clusters") or []
    out = {}
    for speaker, index in (face_map.get("speaker_mappings") or {}).items():
        if index is None or not 0 <= index < len(clusters):
            continue
        x = float(clusters[index].get("center_x", 0))
        out[speaker] = 0 if abs(x - seats[0]) <= abs(x - seats[1]) else 1
    return out


# ── Camera paths ────────────────────────────────────────────────────────


def follow_path(
    points: list,
    crop_w: int,
    src_w: int,
    snaps: tuple = (),
    lane: Optional[tuple[int, int]] = None,
) -> list[tuple[float, int]]:
    """[(t, crop_x)] for a crop that follows one face with the tripod camera.

    points: [(t, face cx or None)]. The camera snaps at the first face, at
    every time in `snaps`, and when the face jumps a quarter of the frame
    between samples, which is a cut in the source. A hard cut lands exactly
    on its time, with the old position held up to it. Every move starts with
    a key holding where the camera sat, or the expression would spread the
    move across the whole hold before it. lane keeps the crop between two x
    positions when it fits there.
    """
    lo, hi = fit_lane(lane, crop_w, src_w)
    keys: list[tuple[float, int]] = []
    cam = None
    prev_t = 0.0
    prev_cx = None
    pending = sorted(snaps)
    for t, cx in points:
        snap = False
        while pending and pending[0] <= t:
            pending.pop(0)
            snap = True
        if cx is not None and prev_cx is not None and abs(cx - prev_cx) > src_w * 0.25:
            snap = True
        if cam is None:
            if cx is None:
                continue
            cam = update_tripod_camera(cx, cx, crop_w, src_w, 0.0, force_snap=True)
        else:
            cam = update_tripod_camera(cam, cx, crop_w, src_w, max(0.01, t - prev_t),
                                       force_snap=snap and cx is not None)
        x = int(min(max(lo, cam - crop_w / 2.0), hi))
        if keys and x != keys[-1][1]:
            held_until = t - 0.001 if snap else prev_t
            if held_until > keys[-1][0]:
                keys.append((round(held_until, 3), keys[-1][1]))
        if not keys or x != keys[-1][1]:
            keys.append((round(t, 3), x))
        prev_t = t
        if cx is not None:
            prev_cx = cx
    return keys


def fit_lane(lane: Optional[tuple[int, int]], crop_w: int, src_w: int) -> tuple[int, int]:
    """The lowest and highest crop x inside a lane, or the whole frame when it is too narrow."""
    if lane is None or lane[1] - lane[0] < crop_w:
        return 0, max(0, src_w - crop_w)
    return max(0, lane[0]), min(lane[1], src_w) - crop_w


def lanes_between(seats: tuple[int, int], src_w: int) -> list[tuple[int, int]]:
    """Each seat's side of the frame, split halfway between them.

    On a split-screen source that halfway line is the tile edge, and a crop
    that crosses it shows a sliver of the other person.
    """
    mid = int((seats[0] + seats[1]) / 2)
    return [(0, mid), (mid, src_w)]


def path_expr(keys: list, duration: float, fallback_x: int) -> str:
    """The ffmpeg crop x expression for a path, or a fixed x when it is still."""
    if not keys:
        return str(fallback_x)
    keys = simplify_keyframes(keys)
    expr = build_cam_expr(keys, duration, False)
    if expr is None:
        xs = sorted(x for _, x in keys)
        return str(xs[len(xs) // 2])
    return expr


def path_cuts(keys: list, crop_w: int) -> list[float]:
    """Times the path cuts rather than pans, for the captions' shots."""
    return [
        round(t1, 3) for (t0, x0), (t1, x1) in zip(keys, keys[1:])
        if t1 - t0 < 0.01 and abs(x1 - x0) >= crop_w * 0.25
    ]


# ── Picture in picture ──────────────────────────────────────────────────


def write_pip_masks(w: int, h: int, folder: str) -> tuple[str, str]:
    """PNGs for the picture in picture: its rounded alpha mask and its 1px outline."""
    import cv2
    import numpy as np

    radius = max(2.0, w * PIP_RADIUS_SHARE)
    ys, xs = np.mgrid[0:h, 0:w].astype(np.float32) + 0.5
    # Signed distance to a rounded rectangle, negative inside.
    qx = np.abs(xs - w / 2.0) - (w / 2.0 - radius)
    qy = np.abs(ys - h / 2.0) - (h / 2.0 - radius)
    outside = np.hypot(np.maximum(qx, 0), np.maximum(qy, 0))
    inside = np.minimum(np.maximum(qx, qy), 0)
    dist = outside + inside - radius
    fill = np.clip(0.5 - dist, 0.0, 1.0)
    ring = np.clip(1.0 - np.abs(dist + 0.5), 0.0, 1.0) * PIP_OUTLINE_ALPHA

    mask_path = os.path.join(folder, "pip_mask.png")
    ring_path = os.path.join(folder, "pip_ring.png")
    cv2.imwrite(mask_path, (fill * 255).astype(np.uint8))
    outline = np.zeros((h, w, 4), dtype=np.uint8)
    outline[..., :3] = 255
    outline[..., 3] = (ring * 255).astype(np.uint8)
    cv2.imwrite(ring_path, outline)
    return mask_path, ring_path


# ── Multicam ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Piece:
    """A stretch of a camera file that plays in the clip: source seconds."""
    path: str
    start: float
    duration: float


def multicam_cameras(video_path: str, ranges: list) -> Optional[dict]:
    """The episode's own cameras for these clip ranges, when it is a multicam render.

    ranges: [{start, end}] on the rendered episode's clock, in playback order.
    Returns {"wide": [Piece] or None, "people": [[Piece], [Piece]] or None},
    or None when the file is not a multicam render, or a range crosses a
    removal and so plays two separate stretches of every camera.
    """
    try:
        from services import multicam as mc
        session = mc.session_for_render(video_path)
    except Exception as exc:
        log_event("layout", "multicam_lookup_failed", level="warn", error=f"{type(exc).__name__}: {exc}")
        return None
    if session is None:
        return None

    timeline = []
    for r in ranges:
        a = mc.render_to_timeline(session, float(r["start"]))
        b = mc.render_to_timeline(session, max(float(r["start"]), float(r["end"]) - 0.02))
        span = float(r["end"]) - float(r["start"])
        if a is None or b is None or abs((b - a) - (span - 0.02)) > 0.05:
            return None
        timeline.append((a, span))

    def pieces_for(person: str) -> Optional[list]:
        for cam in session.cameras():
            if cam.person != person or cam.virtual or not cam.synced or not cam.path:
                continue
            if all(cam.timeline_start() <= a and a + span <= cam.timeline_end() for a, span in timeline):
                return [Piece(cam.path, cam.source_in(a, span), span) for a, span in timeline]
        return None

    people = [pieces_for(p.id) for p in session.people[:2]]
    return {
        "wide": pieces_for("wide"),
        "people": people if len(people) == 2 and all(people) else None,
    }


def cameras_for(layout: str, video_path: str, ranges: list) -> Optional[dict]:
    """multicam_cameras for a layout that may render split or inset, else None."""
    if layout not in ("auto", "split", "inset"):
        return None
    return multicam_cameras(video_path, ranges)


def piece_inputs(pieces: list) -> list[str]:
    args: list[str] = []
    for p in pieces:
        args += ["-ss", f"{p.start:.3f}", "-t", f"{p.duration:.3f}", "-i", p.path]
    return args


def piece_chain(first_input: int, count: int, fps: float, label: str) -> str:
    """Graph text that joins `count` camera inputs into one stream named `label`."""
    parts = [f"[{first_input + k}:v]fps={fps:.6f},setpts=PTS-STARTPTS[{label}p{k}]" for k in range(count)]
    joined = "".join(f"[{label}p{k}]" for k in range(count))
    if count == 1:
        return f"{parts[0].rsplit('[', 1)[0]}[{label}]"
    return ";".join(parts) + f";{joined}concat=n={count}:v=1:a=0[{label}]"


def sample_pieces(pieces: list, step: float = 0.25) -> list:
    """Faces in camera pieces as [(clip t, faces)], every `step` seconds."""
    import cv2
    from services.face_detector import create_detector, detect_faces

    out = []
    offset = 0.0
    detector = None
    for piece in pieces:
        cap = cv2.VideoCapture(piece.path)
        try:
            if not cap.isOpened():
                offset += piece.duration
                continue
            w, h = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            if detector is None:
                detector = create_detector(w, h)
            if detector is None:
                return []
            cap.set(cv2.CAP_PROP_POS_MSEC, piece.start * 1000.0)
            fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
            every = max(1, round(fps * step))
            frames = int(piece.duration * fps)
            for i in range(frames):
                if not cap.grab():
                    break
                if i % every:
                    continue
                ok, frame = cap.retrieve()
                if ok:
                    out.append((offset + i / fps, detect_faces(detector, frame, w, h)))
        finally:
            cap.release()
        offset += piece.duration
    return out


def own_face(detections: list, width: int) -> list:
    """[(t, face or None)]: in a camera pointed at one person, the face where they sit.

    The seat is the median position of frames with one face. A face further
    than OWN_FACE_REACH of the width from it, someone walking past or an
    insert of another shot, is not them.
    """
    alone = [faces[0]["cx"] for _, faces in detections if len(faces) == 1]
    if not alone:
        return [(t, max(faces, key=lambda f: f["fw"]) if faces else None) for t, faces in detections]
    seat = median(alone)
    out = []
    for t, faces in detections:
        near = min(faces, key=lambda f: abs(f["cx"] - seat), default=None)
        out.append((t, near if near is not None and abs(near["cx"] - seat) <= width * OWN_FACE_REACH else None))
    return out


def _source_dims(path: str) -> tuple[int, int]:
    from services.media_probe import get_dimensions
    return get_dimensions(path)


# ── Plans ───────────────────────────────────────────────────────────────


@dataclass
class Person:
    """One person's crop through the clip, in their source's pixels."""
    crop_w: int
    crop_h: int
    crop_y: int
    x_expr: str
    keys: list


def _median_or(values: list, default: float) -> float:
    return float(median(values)) if values else default


def rescale_person(person: Person, from_dims: tuple[int, int], to_dims: tuple[int, int]) -> Person:
    """person's crop carried to a source of to_dims: scaled by height, shrunk to fit, same aspect."""
    if tuple(from_dims) == tuple(to_dims):
        return person
    to_w, to_h = to_dims
    s = to_h / from_dims[1]
    crop_w, crop_h = person.crop_w * s, person.crop_h * s
    fit = min(1.0, (to_w - to_w % 2) / crop_w, (to_h - to_h % 2) / crop_h)
    crop_w, crop_h = even(crop_w * fit), even(crop_h * fit)
    crop_y = int(min(max(0.0, person.crop_y * s), to_h - crop_h))
    return Person(crop_w, crop_h, crop_y, person.x_expr, person.keys)


def frame_person(
    faces: list,
    src_w: int,
    src_h: int,
    aspect: float,
    face_share: float,
    duration: float,
    face_h: Optional[float] = None,
    fallback: Optional[Person] = None,
    lane: Optional[tuple[int, int]] = None,
) -> Person:
    """A tracked crop of one person from their faces: [(t, face or None)].

    face_h fixes the face height the crop is sized from, so two people can
    share one crop size. With no face seen, the crop takes `fallback`'s size
    and height on the frame and sits centred, which suits a camera pointed
    at that person. lane keeps the crop on that person's side of the frame,
    zooming in when the framing would be wider than their side.
    """
    seen = [f for _, f in faces if f is not None]
    if seen or fallback is None:
        face_cy = _median_or([f["cy"] for f in seen], src_h * 0.4)
        crop_w, crop_h, crop_y = person_crop(
            face_h or _median_or([f["fh"] for f in seen], src_h * 0.2),
            face_cy, aspect, src_w, src_h, face_share,
        )
        if lane is not None and crop_w > lane[1] - lane[0]:
            crop_w = even(lane[1] - lane[0] - 1)
            crop_h = even(crop_w / aspect - 1)
            crop_y = crop_top(face_cy, crop_h, src_h)
    else:
        crop_w, crop_h, crop_y = fallback.crop_w, fallback.crop_h, fallback.crop_y
    keys = follow_path([(t, None if f is None else float(f["cx"])) for t, f in faces], crop_w, src_w, lane=lane)
    lo, hi = fit_lane(lane, crop_w, src_w)
    person = Person(crop_w, crop_h, crop_y, path_expr(keys, duration, (lo + hi) // 2), keys)
    person.x_expr = _look_room(person, faces, src_w)
    if (lo, hi) != (0, max(0, src_w - crop_w)):
        person.x_expr = f"clip({person.x_expr}\\,{lo}\\,{hi})"
    return person


def _look_room(person: Person, faces: list, src_w: int) -> str:
    from services.video_processor import _look_room_x

    if not person.keys:
        return person.x_expr
    detections = [(t, [f]) for t, f in faces if f is not None]
    return _look_room_x(person.x_expr, person.keys, detections, person.crop_w, src_w)


def crop_chain(person: Person, out_w: int, out_h: int, source_path: str) -> str:
    from services.video_processor import _scale

    return (
        f"crop={person.crop_w}:{person.crop_h}:x='{person.x_expr}':y={person.crop_y},"
        f"{_scale(out_w, out_h, source_path)}"
    )


def blurred_fit_graph(source_path: str, width: int, height: int, box: Box, darken: bool) -> str:
    """Graph text from [0:v] to [v]: the sharp frame in `box` over a blurred copy of it.

    The speaker crop's centre fallback draws the same picture without the
    darkening, for a wide source with no face to follow.
    """
    from services.encoder import BT709_FRAMES
    from services.video_processor import _scale

    dim = (
        f",lutyuv=y=val*{WIDE_LUMA}:u=128+(val-128)*{WIDE_CHROMA}:v=128+(val-128)*{WIDE_CHROMA}"
        if darken else ""
    )
    # Blurred at a quarter of the size and scaled back up: the same picture
    # as a full-size boxblur=25:3, in a fifth of the time.
    small_w, small_h = even(width / 4), even(height / 4)
    return (
        f"[0:v]split[bg][fg];"
        f"[bg]{_scale(small_w, small_h, source_path, 'force_original_aspect_ratio=increase')},"
        f"crop={small_w}:{small_h},boxblur=6:3{dim},scale={width}:{height}:flags=bilinear,{BT709_FRAMES}[bbg];"
        f"[fg]{_scale(box.w, box.h, source_path)}[sfg];"
        f"[bbg][sfg]overlay={box.x}:{box.y}[v]"
    )


def seat_at(runs: list, t: float) -> int:
    seat = runs[0][2]
    for start, _, k in runs:
        if start <= t:
            seat = k
    return seat


def pip_enable(runs: list, seat: int) -> str:
    """When seat's inset shows: through every run another seat leads.

    Runs are half-open, so a switch frame shows one inset. The last run is
    left open, so the final frame keeps its inset.
    """
    last = len(runs) - 1
    return "+".join(
        f"gte(t\\,{a:.3f})" + ("" if i == last else f"*lt(t\\,{b:.3f})")
        for i, (a, b, k) in enumerate(runs) if k != seat
    )


def step_expr(runs: list, values: list) -> str:
    """An expression that holds values[k] through runs[k]."""
    expr = str(values[-1])
    for (_, end, _), value in zip(reversed(runs[:-1]), reversed(values[:-1])):
        expr = f"if(lt(t\\,{end:.3f})\\,{value}\\,{expr})"
    return expr


# ── Rendering ───────────────────────────────────────────────────────────


def _encode(input_args: list, graph: str, output_path: str, label: str) -> str:
    from services.video_processor import _run_ffmpeg_with_fallback

    return _run_ffmpeg_with_fallback(
        intermediate=True,
        cmd_parts_before_enc=[
            "ffmpeg", "-y", *input_args,
            "-filter_complex", graph,
            "-map", "[v]", "-map", "0:a?",
        ],
        cmd_parts_after_enc=["-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-movflags", "+faststart"],
        output_path=output_path,
        label=label,
    )


def _fps(path: str) -> float:
    from services.media_probe import get_video_info

    try:
        for stream in get_video_info(path).get("streams", []):
            if stream.get("codec_type") == "video":
                num, _, den = str(stream.get("r_frame_rate", "30/1")).partition("/")
                rate = float(num) / float(den or 1)
                if rate > 0 and math.isfinite(rate):
                    return rate
    except (RuntimeError, ValueError, ZeroDivisionError):
        pass
    return 30.0


def _mask_inputs(box: Box, folder: str, duration: float, fps: float) -> list[str]:
    """The inset's mask and ring as looped stills.

    At the source's rate: at the image default of 25 fps the last mask frame
    starts before the clip's last frame, and the shortest=1 overlays end there.
    """
    mask, ring = write_pip_masks(box.w, box.h, folder)
    looped = ["-framerate", f"{fps:.6f}", "-loop", "1", "-t", f"{duration:.3f}"]
    return [*looped, "-i", mask, *looped, "-i", ring]


def _pip_chain(picture: str, mask: str, ring: str, label: str) -> list[str]:
    """The outline goes on before the rounded mask, so the mask also trims it."""
    return [
        f"{picture}format=yuv420p[{label}c]",
        f"[{label}c]{ring}overlay=0:0:shortest=1,format=yuva420p[{label}r]",
        f"[{label}r]{mask}alphamerge[{label}]",
    ]


def render_wide(input_path: str, output_path: str, target_dims: tuple, report: dict) -> str:
    width, height = target_dims
    src_w, src_h = _source_dims(input_path)
    box = wide_box(src_w, src_h, width, height)
    report.update(layout_used="wide", strategy_used="wide", shot_cuts=[])
    if box.w == width and box.h == height:
        from services.video_processor import _scale
        graph = f"[0:v]{_scale(width, height, input_path)}[v]"
    else:
        graph = blurred_fit_graph(input_path, width, height, box, darken=True)
    return _encode(["-i", input_path], graph, output_path, "layout_wide")


def render_split(
    input_path: str,
    output_path: str,
    target_dims: tuple,
    detections: list,
    duration: float,
    report: dict,
    cameras: Optional[dict] = None,
) -> Optional[str]:
    """Both people, each tracked in a half. None when there are not two."""
    width, height = target_dims
    boxes = split_boxes(width, height)
    aspect = boxes[0].w / boxes[0].h
    seam = seam_width(width, height)

    if cameras and cameras.get("people"):
        # A multicam episode cuts between people; their own cameras hold both.
        pieces = cameras["people"]
        sources = [pieces[0][0].path, pieces[1][0].path]
        dims = [_source_dims(path) for path in sources]
        try:
            sampled = [sample_pieces(pieces[k]) for k in (0, 1)]
        except Exception as exc:
            log_event("layout", "camera_faces_failed", level="warn", error=f"{type(exc).__name__}: {exc}")
            report["layout_reason"] = "split could not find faces in the cameras"
            return None
        faces = [own_face(sampled[k], dims[k][0]) for k in (0, 1)]
        people = [frame_person(faces[k], *dims[k], aspect, SPLIT_FACE_SHARE, duration) for k in (0, 1)]
        for k in (0, 1):
            if not any(f for _, f in faces[k]) and any(f for _, f in faces[1 - k]):
                people[k] = frame_person(faces[k], *dims[k], aspect, SPLIT_FACE_SHARE, duration,
                                         fallback=rescale_person(people[1 - k], dims[1 - k], dims[k]))
        fps = _fps(input_path)
        inputs = ["-i", input_path, *piece_inputs(pieces[0]), *piece_inputs(pieces[1])]
        chains = [
            piece_chain(1, len(pieces[0]), fps, "c0"),
            piece_chain(1 + len(pieces[0]), len(pieces[1]), fps, "c1"),
        ]
        mode = "cameras"
    else:
        src_w, src_h = _source_dims(input_path)
        seats = find_seats(detections, src_w)
        if seats is None:
            return None
        seated = seat_faces(detections, seats)
        faces = [[(t, held[k]) for t, held in seated] for k in (0, 1)]
        lanes = lanes_between(seats, src_w)
        people = [
            frame_person(faces[k], src_w, src_h, aspect, SPLIT_FACE_SHARE, duration, lane=lanes[k])
            for k in (0, 1)
        ]
        sources = [input_path, input_path]
        inputs = ["-i", input_path]
        chains = ["[0:v]split=2[c0][c1]"]
        mode = "seats"

    chains += [f"[c{k}]{crop_chain(people[k], boxes[k].w, boxes[k].h, sources[k])}[h{k}]" for k in (0, 1)]
    if stacks(width, height):
        chains.append(f"[h0]pad={width}:{boxes[0].h + seam}:0:0:color={SEAM_COLOR}[p0];[p0][h1]vstack[v]")
    else:
        chains.append(f"[h0]pad={boxes[0].w + seam}:{height}:0:0:color={SEAM_COLOR}[p0];[p0][h1]hstack[v]")
    report.update(
        layout_used="split", strategy_used="split", shot_cuts=[],
        caption_anchor=0.5 if stacks(width, height) else None,
    )
    log_event("layout", "split", mode=mode, crops=[f"{p.crop_w}x{p.crop_h}" for p in people])
    return _encode(inputs, ";".join(chains), output_path, "layout_split")


def _active_runs(
    seated: list,
    src_w: int,
    duration: float,
    transcript_words: Optional[list],
    clip_start: float,
    face_map: Optional[dict],
    seats: tuple[int, int],
) -> tuple[list, str]:
    turns = speaker_turns(transcript_words, clip_start, duration)
    runs = active_runs_from_turns(turns, seats_for_speakers(face_map, seats), duration)
    if runs is not None:
        return runs, "speakers"
    return active_runs_from_presence(seated, src_w, duration), "presence"


def render_inset(
    input_path: str,
    output_path: str,
    target_dims: tuple,
    detections: list,
    duration: float,
    report: dict,
    transcript_words: Optional[list] = None,
    clip_start: float = 0.0,
    face_map: Optional[dict] = None,
    cameras: Optional[dict] = None,
    logo_corner: Optional[str] = None,
    logo_scale: float = 1.0,
) -> Optional[str]:
    """The active speaker full frame, with the other person or the wide camera in a corner.

    None when there is neither a second person nor a wide camera.
    """
    width, height = target_dims
    src_w, src_h = _source_dims(input_path)
    aspect = width / height
    wide_pieces = (cameras or {}).get("wide")
    seats = find_seats(detections, src_w)
    if seats is None and not wide_pieces:
        return None

    # Seats pick the main person even with a wide camera, which only fills the inset.
    if seats is not None:
        seated = seat_faces(detections, seats)
        runs, decided_by = _active_runs(seated, src_w, duration, transcript_words, clip_start, face_map, seats)
        main_faces = [(t, held[seat_at(runs, t)]) for t, held in seated]
    else:
        seated = []
        runs, decided_by = [(0.0, duration, 0)], "one camera"
        main_faces = [(t, max(faces, key=lambda f: f["fw"]) if faces else None) for t, faces in detections]

    # A tall frame takes the speaker crop's full height; a wide one zooms in,
    # or it would show the whole two-shot again.
    seen = [f for _, f in main_faces if f is not None]
    if src_h * aspect <= src_w * 0.6 or not seen:
        main_h = src_h - src_h % 2
        main_w = min(even(main_h * aspect), src_w - src_w % 2)
        main_y = 0
    else:
        main_w, main_h, main_y = person_crop(
            _median_or([f["fh"] for f in seen], src_h * 0.2),
            _median_or([f["cy"] for f in seen], src_h * 0.4),
            aspect, src_w, src_h, MAIN_FACE_SHARE,
        )
    main_keys = follow_path(
        [(t, None if f is None else float(f["cx"])) for t, f in main_faces],
        main_w, src_w, tuple(a for a, _, _ in runs[1:]),
    )
    if seated:
        lanes = [fit_lane(lane, main_w, src_w) for lane in lanes_between(seats, src_w)]
        main_keys = [
            (t, min(max(x, lanes[seat_at(runs, t)][0]), lanes[seat_at(runs, t)][1])) for t, x in main_keys
        ]
    # No look room here: it leads the face away from where it points, which
    # is the corner the inset takes.
    main = Person(main_w, main_h, main_y, path_expr(main_keys, duration, max(0, (src_w - main_w) // 2)), main_keys)
    scale = width / main_w

    def corner_for(seat: Optional[int]) -> str:
        """The inset corner for one seat's runs, or for every run when seat is None."""
        rel = [(t, f) for t, f in main_faces if f is not None and seat in (None, seat_at(runs, t))]
        yaws = [f["yaw"] for _, f in rel if f.get("yaw") is not None]
        offsets = [f["cx"] - (_keyframe_x(main_keys, t) + main_w / 2.0) for t, f in rel]
        return inset_corner(_median_or(yaws, 0.0) if yaws else None, _median_or(offsets, 0.0))

    def shift_for(seat: int, pip: Box) -> int:
        """The sideways move, in output pixels, that keeps this seat's face clear of the inset."""
        rel = [(t, f) for t, f in main_faces if f is not None and seat_at(runs, t) == seat]
        if not rel:
            return 0
        cx = _median_or([f["cx"] - _keyframe_x(main_keys, t) for t, f in rel], main_w / 2.0) * scale
        cy = _median_or([f["cy"] - main_y for _, f in rel], main_h / 2.0) * scale
        fw = _median_or([f["fw"] for _, f in rel], 0.0) * scale
        fh = _median_or([f["fh"] for _, f in rel], 0.0) * scale
        # Brows to chin: an inset over a forehead reads fine, one over the eyes does not.
        face = Box(int(cx - fw / 2), int(cy - fh * BROW_LINE), int(fw), int(fh * (BROW_LINE + 0.5)))
        # YuNet's box stops short of the hair and the ears.
        head = Box(int(cx - fw * HEAD_WIDTH / 2), int(cy - fh * HEAD_HEIGHT * 0.55),
                   int(fw * HEAD_WIDTH), int(fh * HEAD_HEIGHT))
        return clear_of_pip(face, pip, LOGO_GAP, width, keep=head)

    pip_wide = bool(wide_pieces)
    p_aspect = pip_aspect(width, height, pip_wide)
    fps = _fps(input_path)
    folder = os.path.dirname(os.path.abspath(output_path))
    inputs = ["-i", input_path]
    chains: list[str] = []
    overlays: list[tuple[str, Box, Optional[str]]] = []
    # Per run: the inset's box, and the sideways move that keeps it off the face.
    shifts: list[int] = []

    if pip_wide:
        box = inset_box(width, height, corner_for(None), p_aspect, logo_corner, logo_scale)
        n = len(wide_pieces)
        inputs += piece_inputs(wide_pieces) + _mask_inputs(box, folder, duration, fps)
        from services.video_processor import _scale
        chains.append("[0:v]null[m]")
        chains.append(piece_chain(1, n, fps, "w"))
        chains += _pip_chain(
            f"[w]{_scale(box.w, box.h, wide_pieces[0].path, 'force_original_aspect_ratio=increase')},"
            f"crop={box.w}:{box.h},",
            f"[{1 + n}:v]", f"[{2 + n}:v]", "pip0",
        )
        overlays.append(("pip0", box, None))
        shifts.extend(shift_for(seat, box) for _, _, seat in runs)
    else:
        faces_by_seat = [[(t, held[k]) for t, held in seated] for k in (0, 1)]
        heights = [f["fh"] for _, held in seated for f in held if f is not None]
        # One crop size for both, so the inset never changes scale on a switch.
        lanes = lanes_between(seats, src_w)
        pips = [
            frame_person(faces_by_seat[k], src_w, src_h, p_aspect, PIP_FACE_SHARE, duration,
                         face_h=_median_or(heights, src_h * 0.2), lane=lanes[k])
            for k in (0, 1)
        ]
        narrowest = min(b - a for a, b in lanes)
        if max(main_w, pips[0].crop_w) > narrowest:
            # A close two-shot on a wide frame: any crop of one person holds both.
            report["layout_reason"] = (
                "inset needs a crop that holds one person, and every crop this frame's shape holds both"
            )
            return None
        boxes = [inset_box(width, height, corner_for(1 - k), p_aspect, logo_corner, logo_scale) for k in (0, 1)]
        shown = [k for k in (0, 1) if any(seat != k for _, _, seat in runs)]
        inputs += _mask_inputs(boxes[0], folder, duration, fps)
        chains.append(f"[0:v]split={1 + len(shown)}[m]" + "".join(f"[s{k}]" for k in shown))
        chains.append(f"[1:v]format=gray,split={len(shown)}" + "".join(f"[mk{k}]" for k in shown))
        chains.append(f"[2:v]split={len(shown)}" + "".join(f"[rg{k}]" for k in shown))
        for k in shown:
            chains += _pip_chain(
                f"[s{k}]{crop_chain(pips[k], boxes[k].w, boxes[k].h, input_path)},",
                f"[mk{k}]", f"[rg{k}]", f"pip{k}",
            )
            overlays.append((f"pip{k}", boxes[k], pip_enable(runs, k)))
        shifts.extend(shift_for(seat, boxes[1 - seat]) for _, _, seat in runs)

    if any(shifts):
        moves = [-round(dx / scale) for dx in shifts]
        shift = step_expr(runs, moves) if len(runs) > 1 else str(moves[0])
        main.x_expr = f"clip(({main.x_expr})+({shift})\\,0\\,{max(0, src_w - main_w)})"

    chains.append(f"[m]{crop_chain(main, width, height, input_path)}[base0]")
    for i, (label, box, when) in enumerate(overlays):
        enable = f":enable='{when}'" if when else ""
        chains.append(f"[base{i}][{label}]overlay={box.x}:{box.y}:shortest=1{enable}[base{i + 1}]")
    chains.append(f"[base{len(overlays)}]null[v]")

    switches = [round(a, 3) for a, _, _ in runs[1:]]
    report.update(
        layout_used="inset", strategy_used="inset",
        shot_cuts=sorted(set(switches + path_cuts(main_keys, main_w))),
    )
    log_event("layout", "inset", inset="wide camera" if pip_wide else "person", active=decided_by,
              switches=len(switches), moved=shifts)
    return _encode(inputs, ";".join(chains), output_path, "layout_inset")


def _keyframe_x(keys: list, t: float) -> float:
    from services.video_processor import _keyframe_x_at

    return _keyframe_x_at(keys, t) if keys else 0.0


def frame_clip(
    input_path: str,
    output_path: str,
    *,
    layout: str,
    target_dims: tuple,
    reframe: bool,
    report: dict,
    strategy: str = "face",
    transcript_words: Optional[list] = None,
    clip_start: float = 0.0,
    face_map: Optional[dict] = None,
    crop_keyframes: Optional[list] = None,
    cameras: Optional[dict] = None,
    logo_corner: Optional[str] = None,
    logo_scale: float = 1.0,
) -> str:
    """Frame the cut clip in `layout`, in one encode, and fill report with:

    layout_used    the layout that rendered.
    layout_warning why that differs from the one asked for, when it does.
    caption_anchor where the captions' middle rests, as a share of the frame
                   height from the top, when the layout wants them off the
                   style's own margin.
    strategy_used and shot_cuts, as crop_to_vertical reports them.

    Auto only weighs split on a reframed format: a horizontal two-shot is
    already both people, so auto keeps it whole there.
    """
    from services.video_processor import crop_to_vertical, fit_to_frame, sample_clip_faces

    if layout not in LAYOUTS:
        raise ValueError(f"unknown layout {layout!r}; use one of {', '.join(LAYOUTS)}")

    def speaker(sampled=None) -> str:
        report["layout_used"] = "speaker"
        if reframe:
            return crop_to_vertical(
                input_path, output_path, strategy=strategy, transcript_words=transcript_words,
                clip_start=clip_start, face_map=face_map, crop_keyframes=crop_keyframes,
                target_dims=target_dims, report=report, sampled=sampled,
            )
        report["strategy_used"] = "fit"
        return fit_to_frame(input_path, output_path, target_dims=target_dims)

    hand_placed = strategy == "manual" and bool(crop_keyframes)
    if layout == "speaker" or (layout == "auto" and (hand_placed or not reframe or strategy == "center")):
        return speaker()

    if layout == "wide":
        with timed("layout", "wide"):
            return render_wide(input_path, output_path, target_dims, report)

    src_w, src_h = _source_dims(input_path)
    try:
        with timed("layout", "faces"):
            sampled = sample_clip_faces(input_path, src_w, src_h)
    except Exception as exc:
        # The speaker crop samples again inside its own fallback to the face map or centre.
        log_event("layout", "faces_failed", level="warn", error=f"{type(exc).__name__}: {exc}")
        sampled = None
    if sampled:
        detections, duration = sampled
    else:
        from services.media_probe import get_media_duration_seconds
        detections, duration = [], get_media_duration_seconds(input_path)

    if layout == "auto":
        share = two_people_share(detections, src_w)
        apart = one_face_time(detections, src_w)
        layout = pick_layout(detections, src_w)
        log_event("layout", "auto", chose=layout, two_people=round(share, 2), one_face_s=round(apart, 2))
        if layout == "speaker":
            return speaker(sampled)

    with timed("layout", layout):
        if layout == "split":
            result = render_split(input_path, output_path, target_dims, detections, duration, report, cameras)
        else:
            result = render_inset(
                input_path, output_path, target_dims, detections, duration, report,
                transcript_words=transcript_words, clip_start=clip_start, face_map=face_map,
                cameras=cameras, logo_corner=logo_corner, logo_scale=logo_scale,
            )
    if result:
        return result

    seen = sum(1 for _, faces in detections if faces)
    reason = report.pop("layout_reason", None) or (
        f"{layout} needs two people on screen and found {'one' if seen else 'no face'}"
    )
    report["layout_warning"] = f"{reason}, so this clip rendered as speaker"
    log_event("layout", "fallback", level="warn", asked=layout, to="speaker")
    return speaker(sampled)
