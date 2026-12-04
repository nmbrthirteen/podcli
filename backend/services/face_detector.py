"""
Shared face detector using OpenCV YuNet.

YuNet is a lightweight CNN face detector (227KB) built into OpenCV.
Much faster and more accurate than the old ResNet10 SSD, especially
on side profiles and partially occluded faces.

All face detection in the codebase should go through create_detector()
and detect_faces() to keep the model path and parameters in one place.
"""

import os
from typing import Optional

# Minimum face width as fraction of frame width (filters noise)
MIN_FACE_RATIO = 0.04

# Detection confidence threshold (0.5 balances accuracy vs recall;
# source 16:9 video scores higher than processed 9:16 clips)
CONFIDENCE_THRESHOLD = 0.5

# Max dimension for detection input: keeps inference fast.
# Coordinates are scaled back to original frame size.
_MAX_DIM = 640


def _model_path() -> str:
    backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(backend_dir, "models", "face_detection_yunet_2023mar.onnx")


def create_detector(frame_width: int, frame_height: int):
    """
    Create a YuNet face detector for the given frame dimensions.

    Internally uses a scaled-down input size for speed, but detect_faces()
    returns coordinates in the original frame space.

    Returns (detector, scale_x, scale_y) tuple, or None if model not found.
    """
    import cv2

    model = _model_path()
    if not os.path.exists(model):
        return None

    # Scale down to _MAX_DIM while preserving aspect ratio
    scale = min(_MAX_DIM / frame_width, _MAX_DIM / frame_height, 1.0)
    det_w = int(frame_width * scale)
    det_h = int(frame_height * scale)

    detector = cv2.FaceDetectorYN.create(
        model=model,
        config="",
        input_size=(det_w, det_h),
        score_threshold=CONFIDENCE_THRESHOLD,
        nms_threshold=0.3,
        top_k=10,
    )
    return (detector, det_w, det_h, frame_width / det_w, frame_height / det_h)


def face_yaw(right_eye_x: float, left_eye_x: float, nose_x: float, face_w: float) -> float:
    """Which way the face points, from YuNet's landmarks: -1 image-left, +1 image-right.

    The nose tip swings ahead of the eyes as the head turns, so its offset
    from the midpoint between the eyes, over half the box width, reads about
    0 frontal and 0.5 in profile.
    """
    if face_w <= 0:
        return 0.0
    yaw = (nose_x - (right_eye_x + left_eye_x) / 2.0) / (face_w / 2.0)
    return max(-1.0, min(1.0, yaw))


def detect_faces(detector_tuple, frame, frame_width: int, frame_height: int) -> list[dict]:
    """
    Detect faces in a single frame using YuNet.

    detector_tuple: the return value of create_detector()
    Returns list of dicts: [{cx, cy, fw, fh, confidence, yaw, nose_y, lip_y, mouth_y}, ...]
    lip_y is the higher mouth corner and mouth_y the lower one.
    Coordinates are in original frame space.
    """
    import cv2

    detector, det_w, det_h, scale_x, scale_y = detector_tuple

    resized = cv2.resize(frame, (det_w, det_h))
    _, faces = detector.detect(resized)

    results = []
    if faces is None:
        return results

    for face in faces:
        # Scale bbox back to original frame coordinates
        x = int(face[0] * scale_x)
        y = int(face[1] * scale_y)
        w = int(face[2] * scale_x)
        h = int(face[3] * scale_y)
        conf = float(face[-1])
        # Row layout: box (4), right eye, left eye, nose, mouth corners (2 each), score.
        yaw = face_yaw(float(face[4]), float(face[6]), float(face[8]), float(face[2]))
        nose_y = float(face[9]) * scale_y
        lip_y = min(float(face[11]), float(face[13])) * scale_y
        mouth_y = max(float(face[11]), float(face[13])) * scale_y

        if w < frame_width * MIN_FACE_RATIO:
            continue

        cx = x + w // 2
        cy = y + h // 2

        results.append({
            "cx": cx,
            "cy": cy,
            "fw": w,
            "fh": h,
            "confidence": round(conf, 3),
            "yaw": round(yaw, 3),
            "nose_y": int(nose_y),
            "lip_y": int(lip_y),
            "mouth_y": int(mouth_y),
        })

    return results


def is_available() -> bool:
    """Check if YuNet model file exists."""
    return os.path.exists(_model_path())


# The mouth corners sit on the lip line. The lower lip and a jaw that moves
# while talking reach about this much of the box height further down, and the
# upper lip about half that further up.
_MOUTH_REACH = 0.1
_LIP_REACH = 0.05


def face_bands(detections: list, frame_height: int, min_share: float = 0.5) -> list[dict]:
    """Where faces sit vertically, per sample, as fractions of the frame height.

    detections: [(t, faces)] from detect_faces. Returns [{t, top, bottom,
    nose, lips, mouth}] for every sample that saw a face, spanning the faces
    at least min_share as wide as the largest: a small face far behind the
    speaker is not one the captions need to keep off. When the landmarks gave
    them, nose is the lowest nose tip, lips the highest point a mouth reaches
    and mouth the lowest.

    Faces side by side share one band. Faces stacked one above the other, as
    in a split layout, get a band each at the same t, so the gap between them
    stays free for the captions.
    """
    bands = []
    if frame_height <= 0:
        return bands
    for t, faces in detections:
        if not faces:
            continue
        widest = max(f["fw"] for f in faces)
        kept = sorted((f for f in faces if f["fw"] >= widest * min_share), key=lambda f: f["cy"] - f["fh"] / 2)
        rows: list[list[dict]] = []
        for face in kept:
            if rows and face["cy"] - face["fh"] / 2 < max(f["cy"] + f["fh"] / 2 for f in rows[-1]):
                rows[-1].append(face)
            else:
                rows.append([face])
        bands.extend(_band(t, row, frame_height) for row in rows)
    return bands


def _band(t: float, faces: list[dict], frame_height: int) -> dict:
    top = min(f["cy"] - f["fh"] / 2 for f in faces) / frame_height
    bottom = max(f["cy"] + f["fh"] / 2 for f in faces) / frame_height
    band = {
        "t": round(t, 3),
        "top": round(max(0.0, top), 4),
        "bottom": round(min(1.0, bottom), 4),
    }
    noses = [f["nose_y"] for f in faces if f.get("nose_y") is not None]
    if noses:
        band["nose"] = round(min(1.0, max(noses) / frame_height), 4)
    lips = [f["lip_y"] - f["fh"] * _LIP_REACH for f in faces if f.get("lip_y") is not None]
    if lips:
        band["lips"] = round(max(0.0, min(lips) / frame_height), 4)
    mouths = [f["mouth_y"] + f["fh"] * _MOUTH_REACH for f in faces if f.get("mouth_y") is not None]
    if mouths:
        band["mouth"] = round(min(1.0, max(mouths) / frame_height), 4)
    return band


def sample_face_bands(video_path: str, step: float = 0.25, workers: int = 4) -> list[dict]:
    """Sample a rendered clip every `step` seconds and return face_bands for it.

    Frames are walked with grab() and only the sampled ones decoded in full,
    which is cheaper than seeking: every seek re-decodes from a keyframe.
    Each is shrunk to the detector's input size as it is read, so a minute of
    1080x1920 holds ~170 MB instead of 1.5 GB, and detection runs on a few
    threads, one detector each: YuNet releases the GIL and is not
    thread-safe.
    """
    import cv2
    from concurrent.futures import ThreadPoolExecutor

    cap = cv2.VideoCapture(video_path)
    try:
        if not cap.isOpened():
            return []
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        probe = create_detector(width, height)
        if probe is None:
            return []
        det_w, det_h = probe[1], probe[2]
        every = max(1, round(fps * step))
        frames = []
        index = 0
        while cap.grab():
            if index % every == 0:
                ok, frame = cap.retrieve()
                if ok:
                    small = cv2.resize(frame, (det_w, det_h), interpolation=cv2.INTER_AREA)
                    frames.append((index / fps, small))
            index += 1
    finally:
        cap.release()

    count = max(1, min(workers, len(frames)))
    detectors = [create_detector(det_w, det_h) for _ in range(count)]

    def _stride(k: int) -> list:
        return [
            (i, (frames[i][0], detect_faces(detectors[k], frames[i][1], det_w, det_h)))
            for i in range(k, len(frames), count)
        ]

    with ThreadPoolExecutor(max_workers=count) as pool:
        found = dict(item for part in pool.map(_stride, range(count)) for item in part)
    return face_bands([found[i] for i in range(len(frames))], det_h)
