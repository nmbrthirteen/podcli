/**
 * Where a caption group sits so it never covers the speaker's mouth.
 *
 * One face position averaged over the whole clip used to decide this, so a
 * close-up got the margin of a wide shot and the words landed on the lips.
 * The backend now samples the rendered frame a few times a second, and each
 * caption group is placed against the faces on screen while it shows.
 */

/** A face's vertical extent at one moment, as fractions of the frame height. */
export interface FaceBand {
  t: number;
  top: number;
  bottom: number;
  /** Lowest point the mouth reaches, when landmarks gave one. */
  mouth?: number;
}

/** A caption group on screen from `start` to `end`, `lines` lines tall. */
export interface CaptionSpan {
  start: number;
  end: number;
  lines: number;
}

/** Pixel geometry of the caption block and the frame, already scaled. */
export interface PlacementFrame {
  height: number;
  /** Bottom margin the style asks for. */
  defaultBottom: number;
  /** Lowest the block's bottom edge may sit. */
  floor: number;
  /** Highest the block's top edge may reach. */
  ceiling: number;
  /** Height of one caption line, padding included. */
  lineHeight: number;
  /** Space between lines. */
  lineGap: number;
  /** Clearance kept between the block and a face. */
  gap: number;
}

/** Samples this far either side of a group still count for it. */
const SPAN_PAD = 0.25;

const blockHeight = (lines: number, frame: PlacementFrame) =>
  lines * frame.lineHeight + Math.max(0, lines - 1) * frame.lineGap;

interface Span {
  top: number;
  bottom: number;
  mouth: number;
}

/** The faces a group has to keep off, in pixels, or null when none were seen. */
export function faceSpan(
  faces: FaceBand[],
  start: number,
  end: number,
  height: number,
): Span | null {
  const seen = faces.filter((f) => f.t >= start - SPAN_PAD && f.t <= end + SPAN_PAD);

  if (seen.length === 0) return null;

  return {
    top: Math.min(...seen.map((f) => f.top)) * height,
    bottom: Math.max(...seen.map((f) => f.bottom)) * height,
    mouth: Math.max(...seen.map((f) => (f.mouth ?? f.bottom) * height)),
  };
}

const clears = (
  bottom: number,
  lines: number,
  face: { top: number; bottom: number },
  frame: PlacementFrame,
) => {
  const blockBottom = frame.height - bottom;
  const blockTop = blockBottom - blockHeight(lines, frame);

  return blockBottom <= face.top - frame.gap || blockTop >= face.bottom + frame.gap;
};

const fits = (bottom: number, lines: number, frame: PlacementFrame) =>
  bottom >= frame.floor && frame.height - bottom - blockHeight(lines, frame) >= frame.ceiling;

/**
 * Bottom margin, in pixels, for every group in order; null where the group
 * saw no face and the caller keeps its own placement.
 *
 * Preference, per group: the style's own margin when it already clears the
 * face; else the margin the group before it used, if that still clears, so
 * the words do not hop between groups; else just under the chin; else just
 * above the face. A face that fills the frame leaves none of those, and then
 * the block sits just under the mouth, over the chin, or on the floor when
 * even that does not fit.
 */
export function placeCaptionGroups(
  spans: CaptionSpan[],
  faces: FaceBand[],
  frame: PlacementFrame,
): (number | null)[] {
  let previous: number | null = null;

  return spans.map((span) => {
    const face = faceSpan(faces, span.start, span.end, frame.height);

    if (!face) {
      previous = null;

      return null;
    }

    const block = blockHeight(span.lines, frame);
    const ok = (bottom: number) => fits(bottom, span.lines, frame) && clears(bottom, span.lines, face, frame);

    const belowChin = frame.height - face.bottom - frame.gap - block;
    const aboveFace = frame.height - face.top + frame.gap;
    const belowMouth = Math.min(frame.defaultBottom, frame.height - face.mouth - frame.gap - block);

    const choice = [frame.defaultBottom, previous, belowChin, aboveFace]
      .find((bottom): bottom is number => bottom != null && ok(bottom))
      ?? (fits(belowMouth, span.lines, frame) ? belowMouth : frame.floor);

    previous = choice;

    return choice;
  });
}
