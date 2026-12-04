/**
 * Where the captions sit so they keep off the speaker's mouth without moving.
 *
 * Choosing a spot per caption group made the words hop every second or two on
 * a close-up, between under the chin and over the hair. Words that move are
 * harder to read than words that stay put, so the position is now chosen once
 * per shot, from every face sample in it, and held.
 */

/** A face's vertical extent at one moment, as fractions of the frame height. */
export interface FaceBand {
  t: number;
  top: number;
  bottom: number;
  /** Lowest nose tip, when landmarks gave one. */
  nose?: number;
  /** Highest point a mouth reaches, when landmarks gave one. */
  lips?: number;
  /** Lowest point a mouth reaches, when landmarks gave one. */
  mouth?: number;
}

/** A caption group on screen from `start` until `end`, `lines` lines tall. */
export interface CaptionSpan {
  start: number;
  /** When it leaves the screen. Without it, the group counts as an instant at `start`. */
  end?: number;
  lines: number;
}

/** Pixel geometry of the caption block and the frame, already scaled. */
export interface PlacementFrame {
  height: number;
  /**
   * The style's own margin. It already sits on the bottom edge of the
   * platform's safe area, so it is also the lowest the block may go.
   */
  defaultBottom: number;
  /** Highest the block's top edge may reach. */
  ceiling: number;
  /** Height of one caption line, padding included. */
  lineHeight: number;
  /** Space between lines. */
  lineGap: number;
  /** Clearance kept between the block and a mouth. */
  gap: number;
  /** Height the block adds once around its lines: a box's padding, a stroke. */
  padding?: number;
  /**
   * Where the block's middle rests, in px above the frame's foot, when a
   * layout wants the words somewhere other than the style's margin: on the
   * seam of a split, between the two faces.
   */
  center?: number;
}

/** Share of a shot's samples a position has to keep the mouth clear in. */
export const STEADY_SHARE = 0.9;

/** A stretch covering the mouth must last longer than this to move the words. */
export const STRETCH = 3;

/** After a move, the words stay put at least this long. */
export const HOLD = 3;

/** Samples further apart than this do not make one stretch. */
const SAMPLE_GAP = 0.75;

const blockHeight = (lines: number, frame: PlacementFrame) =>
  lines * frame.lineHeight + Math.max(0, lines - 1) * frame.lineGap + (frame.padding ?? 0);

/** Where a block of `lines` rests when nothing moves it: its bottom margin in px. */
const restingBottom = (lines: number, frame: PlacementFrame) =>
  frame.center == null ? frame.defaultBottom : frame.center - blockHeight(lines, frame) / 2;

/**
 * How many rows these words wrap to in a box `width` px wide.
 *
 * The browser wraps by word, so a short count from the total length alone
 * would miss the row a long word pushes down. Glyph width is an average,
 * `em` of the font size per character: close enough to tell one row from two.
 *
 * `breakWords` matches a renderer with overflowWrap "anywhere", which breaks a
 * word longer than the row across rows. Without it the word keeps one row and
 * runs past its edge.
 */
export function wrappedRows(
  words: string[],
  fontSize: number,
  width: number,
  em: number,
  breakWords = true,
): number {
  const fits = Math.max(1, Math.floor(width / (fontSize * em)));
  let rows = 1;
  let used = 0;

  for (const word of words) {
    const length = word.trim().length;

    if (used > 0 && used + 1 + length <= fits) {
      used += 1 + length;
      continue;
    }

    const spill = breakWords ? Math.floor(Math.max(0, length - 1) / fits) : 0;

    if (used > 0) rows += 1;
    rows += spill;
    used = length - spill * fits;
  }

  return rows;
}

/** Whether a block resting `bottom` px above the frame's foot keeps off this mouth. */
const clearsMouth = (bottom: number, lines: number, face: FaceBand, frame: PlacementFrame) => {
  const blockBottom = frame.height - bottom;
  const blockTop = blockBottom - blockHeight(lines, frame);
  const mouthBottom = (face.mouth ?? face.bottom) * frame.height;
  const mouthTop = (face.lips ?? face.top) * frame.height;

  return blockTop >= mouthBottom + frame.gap || blockBottom <= mouthTop - frame.gap;
};

const share = (bottom: number, lines: number, faces: FaceBand[], frame: PlacementFrame) =>
  faces.filter((f) => clearsMouth(bottom, lines, f, frame)).length / faces.length;

/**
 * The close-up spot: top edge on the nose line, under the nose in nine
 * samples of ten. Null without landmarks, or when it would cross the ceiling
 * or drop below the safe area's floor.
 */
const underNose = (faces: FaceBand[], lines: number, frame: PlacementFrame): number | null => {
  const noses = faces.flatMap((f) => (f.nose == null ? [] : [f.nose])).sort((a, b) => a - b);

  if (noses.length === 0) return null;

  const top = noses[Math.ceil(noses.length * STEADY_SHARE) - 1] * frame.height;

  if (top < frame.ceiling) return null;

  const bottom = frame.height - top - blockHeight(lines, frame);

  return bottom < frame.defaultBottom ? null : bottom;
};

/**
 * One position for these samples.
 *
 * The resting band, the style's own margin or a layout's centre line, when
 * it keeps the mouth clear in nine samples of ten. Moving the block up only brings it
 * closer to the mouth, so no higher band under the chin can do better. A
 * close-up that fills the frame can still fit the words between nose and
 * mouth; that spot is taken only when it clears the mouth as often.
 * Otherwise the words stay low and overlap: a block over the hair lands
 * under the app's own header.
 */
export function chooseBand(faces: FaceBand[], lines: number, frame: PlacementFrame): number {
  const low = restingBottom(lines, frame);

  if (share(low, lines, faces, frame) >= STEADY_SHARE) return low;

  const high = underNose(faces, lines, frame);

  if (high != null && share(high, lines, faces, frame) >= STEADY_SHARE) return high;

  return low;
}

interface Hold {
  from: number;
  bottom: number;
}

/**
 * Where the words sit through one shot, as the positions it holds in order.
 *
 * The shot's band holds unless the mouth stays covered for longer than
 * STRETCH, and a band chosen for that stretch alone clears it. The move
 * happens where the stretch starts, and no move follows within HOLD of it,
 * so a head that dips for a second never drags the words along.
 */
export function holdsForShot(
  from: number,
  faces: FaceBand[],
  lines: number,
  frame: PlacementFrame,
): Hold[] {
  let current = chooseBand(faces, lines, frame);
  let since = -Infinity;
  const holds: Hold[] = [{ from, bottom: current }];
  let i = 0;

  while (i < faces.length) {
    if (clearsMouth(current, lines, faces[i], frame)) {
      i += 1;
      continue;
    }

    let j = i;

    while (
      j + 1 < faces.length
      && faces[j + 1].t - faces[j].t <= SAMPLE_GAP
      && !clearsMouth(current, lines, faces[j + 1], frame)
    ) {
      j += 1;
    }

    const start = faces[i].t;
    const end = faces[j].t;
    const at = Math.max(start, since + HOLD);

    if (end - start > STRETCH && at < end) {
      const stretch = faces.slice(i, j + 1);
      const next = chooseBand(stretch, lines, frame);

      if (next !== current && share(next, lines, stretch, frame) >= STEADY_SHARE) {
        holds.push({ from: at, bottom: next });
        current = next;
        since = at;
        continue;
      }
    }

    i = j + 1;
  }

  return holds;
}

/**
 * Bottom margin, in pixels, for every group in order.
 *
 * `cuts` are the clip times where the crop jumps or the layout switches;
 * between two of them is one shot, and a single-camera tracked clip is one
 * shot from end to end. Every group in a shot shares its position, sized for
 * the tallest group in it. A shot no face was seen in rests on the layout's
 * centre line when it has one. Otherwise it gets null, and the caller places
 * it as it would a clip with no face samples.
 *
 * A group still on screen after a cut takes, of the positions its shots hold,
 * the one that keeps the mouth clear in the most samples of its worst shot.
 */
export function placeCaptionGroups(
  spans: CaptionSpan[],
  faces: FaceBand[],
  frame: PlacementFrame,
  cuts: number[] = [],
): (number | null)[] {
  const edges = [-Infinity, ...[...cuts].sort((a, b) => a - b), Infinity];
  const shotOf = (t: number) => edges.findIndex((edge, k) => t >= edge && t < edges[k + 1]);

  const shots = edges.slice(0, -1).map((from, k) => {
    const to = edges[k + 1];
    const seen = faces.filter((f) => f.t >= from && f.t < to).sort((a, b) => a.t - b.t);
    // A group that crosses into this shot from the one before is on screen here too.
    const onScreen = (s: CaptionSpan) => s.start < to && (s.end != null ? s.end > from : s.start >= from);
    const lines = Math.max(1, ...spans.flatMap((s) => (onScreen(s) ? [s.lines] : [])));

    return { lines, holds: seen.length === 0 ? null : holdsForShot(from, seen, lines, frame) };
  });

  const bottomIn = (k: number, span: CaptionSpan, at: number): number | null => {
    const { lines, holds } = shots[k];

    if (!holds) return frame.center == null ? null : restingBottom(span.lines, frame);

    let bottom = holds[0].bottom;

    for (const hold of holds) {
      if (hold.from <= at) bottom = hold.bottom;
    }

    // On a centre line a shorter group keeps the same middle as the tallest.
    if (frame.center != null) {
      bottom += (blockHeight(lines, frame) - blockHeight(span.lines, frame)) / 2;
    }

    return bottom;
  };

  return spans.map((span) => {
    const first = shotOf(span.start);
    const end = span.end ?? span.start;
    const crossed: number[] = [first];

    for (let k = first + 1; k < shots.length && edges[k] < end; k += 1) crossed.push(k);

    const options = crossed.flatMap((k) => {
      const bottom = bottomIn(k, span, Math.max(span.start, edges[k]));

      return bottom == null ? [] : [bottom];
    });

    if (crossed.length === 1 || options.length === 0) return bottomIn(first, span, span.start);

    const shown = crossed.flatMap((k) => {
      const seen = faces.filter((f) => f.t >= Math.max(span.start, edges[k]) && f.t < Math.min(end, edges[k + 1]));

      return seen.length > 0 ? [seen] : [];
    });

    const worst = (bottom: number) => Math.min(1, ...shown.map((seen) => share(bottom, span.lines, seen, frame)));

    return options.reduce((best, bottom) => (worst(bottom) > worst(best) ? bottom : best));
  });
}
