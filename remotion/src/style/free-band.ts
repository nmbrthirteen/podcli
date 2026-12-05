import type { FaceBand } from "../placement";

export type Region = { top: number; bottom: number; align: "center" | "end" };

/**
 * Below this share of the frame the platforms draw their own UI: the account
 * name, the description, the buttons. A card down there is covered in the app.
 */
export const SAFE_BOTTOM = 0.8;

/** Above a face's detected top there is still hair, below its bottom a chin. */
const HAIR = 0.07;
const CHIN = 0.03;

/** Less room than this is a card squeezed onto somebody's face either way. */
const SMALLEST = 0.14;

/**
 * Where a card can sit while it is up without covering anybody's face.
 *
 * Faces over the card's whole window count, not one frame: a card that clears
 * the speaker at its first frame and lands on them when they lean in is the
 * thing this is for. Between two stacked faces (a split layout's seam) the
 * card is centred; under a face (the chest of a full-frame shot) it sits on
 * the captions. With no room anywhere it falls back to sitting on the
 * captions, which covers a chin rather than eyes.
 */
export const freeRegion = (
  faces: FaceBand[] | null | undefined,
  from: number,
  to: number,
  height: number,
  topLimit: number,
  bottomLimit: number,
): Region => {
  const lo = topLimit / height;
  const hi = bottomLimit / height;
  const fallback: Region = { top: topLimit, bottom: bottomLimit, align: "end" };
  const during = (faces ?? []).filter((b) => b.t >= from - 0.25 && b.t <= to + 0.25);

  if (!during.length) return fallback;

  const taken = during
    .map((b) => [Math.max(lo, b.top - HAIR), Math.min(hi, b.bottom + CHIN)] as const)
    .filter(([a, b]) => b > a)
    .sort((a, b) => a[0] - b[0]);

  const merged: [number, number][] = [];

  for (const [a, b] of taken) {
    const last = merged[merged.length - 1];

    if (last && a <= last[1]) last[1] = Math.max(last[1], b);
    else merged.push([a, b]);
  }

  const gaps: { a: number; b: number; between: boolean }[] = [];
  let cursor = lo;
  merged.forEach(([a, b], i) => {
    if (a > cursor) gaps.push({ a: cursor, b: a, between: i > 0 });
    cursor = Math.max(cursor, b);
  });

  if (cursor < hi) gaps.push({ a: cursor, b: hi, between: false });

  const best = gaps
    .filter((g) => g.b - g.a >= SMALLEST)
    // The roomiest gap, and the lower of two that are close: text over a chest
    // reads as part of the shot, text over a forehead reads as a mistake.
    .sort((x, y) => (y.b - y.a) - (x.b - x.a) + (y.a - x.a) * 0.2)[0];

  if (!best) return fallback;

  return {
    top: best.a * height,
    bottom: best.b * height,
    align: best.between ? "center" : "end",
  };
};
