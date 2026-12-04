import { describe, it, expect } from "vitest";
import { chooseBand, placeCaptionGroups, wrappedRows } from "./placement";
import type { CaptionSpan, FaceBand, PlacementFrame } from "./placement";

// Branded at 1080x1920: 420 margin, 100px type at 1.25 line height.
const FRAME: PlacementFrame = {
  height: 1920,
  defaultBottom: 420,
  ceiling: 200,
  lineHeight: 133,
  lineGap: 8,
  gap: 24,
};

type Face = Omit<FaceBand, "t">;

// A face filling the frame: the low band sits on the mouth, and the words fit
// between the nose and the lips.
const CLOSE: Face = { top: 0.2, bottom: 0.9, nose: 0.55, lips: 0.7, mouth: 0.82 };

// The Nativity close-up: no room between nose and mouth either.
const TIGHT: Face = { top: 0.24, bottom: 0.86, nose: 0.62, lips: 0.66, mouth: 0.76 };

// A medium shot: the mouth ends well above the low band.
const MEDIUM: Face = { top: 0.2, bottom: 0.5, nose: 0.38, lips: 0.42, mouth: 0.47 };

// A medium shot whose mouth sits right where the close-up spot would be.
const LOW_MOUTH: Face = { top: 0.3, bottom: 0.68, nose: 0.5, lips: 0.57, mouth: 0.62 };

const held = (face: Face, from: number, to: number): FaceBand[] =>
  Array.from({ length: Math.round((to - from) * 4) }, (_, i) => ({ t: from + i / 4, ...face }));

const groups = (from: number, to: number, lines = 1): CaptionSpan[] =>
  Array.from({ length: Math.round((to - from) * 2) }, (_, i) => ({ start: from + i / 2, lines }));

const blockTop = (bottom: number, lines: number) =>
  FRAME.height - bottom - lines * FRAME.lineHeight - (lines - 1) * FRAME.lineGap;

// Where the close-up spot puts a one-line block: top edge on the nose line.
const UNDER_NOSE = FRAME.height - CLOSE.nose! * FRAME.height - FRAME.lineHeight;

describe("chooseBand", () => {
  it("keeps the low band when nine samples in ten clear it", () => {
    const faces = held(MEDIUM, 0, 10).map((f, i) => (i % 20 === 0 ? { ...f, ...CLOSE } : f));

    expect(chooseBand(faces, 2, FRAME)).toBe(420);
  });

  it("takes the spot under the nose when that clears the mouth and the low band does not", () => {
    expect(chooseBand(held(CLOSE, 0, 5), 1, FRAME)).toBeCloseTo(UNDER_NOSE);
  });

  it("never takes a spot under the nose that sits below the safe area", () => {
    const high = { top: 0.3, bottom: 0.8, nose: 0.625, lips: 0.6875, mouth: 0.75 };
    const low = { top: 0.5, bottom: 0.99, nose: 0.8125, lips: 0.90625, mouth: 0.96875 };
    const faces = [...held(high, 0, 2), ...held(low, 2, 2.5)];

    expect(faces).toHaveLength(10);
    expect(chooseBand(faces, 1, FRAME)).toBe(420);
  });

  it("stays low and accepts the overlap when nothing clears the mouth", () => {
    expect(chooseBand(held(TIGHT, 0, 5), 2, FRAME)).toBe(420);
  });
});

describe("placeCaptionGroups", () => {
  it("uses the crossing group's height in both shots", () => {
    const faces = [...held({ ...MEDIUM, mouth: 0.48 }, 0, 10), ...held({ ...CLOSE, lips: 0.71 }, 10, 20)];
    const placed = placeCaptionGroups([{ start: 9, end: 11.5, lines: 2 }], faces, FRAME, [10]);

    expect(placed[0]).toBeCloseTo(590);
  });

  it("holds the low band through a steady medium shot", () => {
    const placed = placeCaptionGroups(groups(0, 20, 2), held(MEDIUM, 0, 20), FRAME);

    expect(new Set(placed)).toEqual(new Set([420]));
  });

  it("never puts a close-up's words above the head", () => {
    for (const face of [TIGHT, CLOSE, { top: 0.05, bottom: 0.98 }]) {
      for (const lines of [1, 2]) {
        const placed = placeCaptionGroups(groups(0, 12, lines), held(face, 0, 12), FRAME);

        expect(new Set(placed).size).toBe(1);

        for (const bottom of placed) {
          expect(bottom).not.toBeNull();
          expect(blockTop(bottom ?? FRAME.defaultBottom, lines)).toBeGreaterThan(face.top * FRAME.height);
        }
      }
    }
  });

  it("holds one position across the Nativity close-up", () => {
    const placed = placeCaptionGroups(groups(0, 38, 2), held(TIGHT, 0, 38), FRAME);

    expect(new Set(placed)).toEqual(new Set([420]));
  });

  it("lets a shot change bring a new position, right at the cut", () => {
    const faces = [...held(MEDIUM, 0, 10), ...held(CLOSE, 10, 20)];
    const spans = groups(0, 20);
    const placed = placeCaptionGroups(spans, faces, FRAME, [10]);

    spans.forEach((span, i) => {
      if (span.start < 10) expect(placed[i]).toBe(420);
      else expect(placed[i]).toBeCloseTo(UNDER_NOSE);
    });
  });

  it("clears the mouth in every shot a group stays on screen through", () => {
    const faces = [...held(MEDIUM, 0, 10), ...held(CLOSE, 10, 20)];
    const placed = placeCaptionGroups([{ start: 9, end: 11.5, lines: 1 }], faces, FRAME, [10]);

    expect(placed[0]).toBeCloseTo(UNDER_NOSE);
  });

  it("keeps its own shot's position when a group leaves at the cut", () => {
    const faces = [...held(MEDIUM, 0, 10), ...held(CLOSE, 10, 20)];
    const placed = placeCaptionGroups([{ start: 9, end: 10, lines: 1 }], faces, FRAME, [10]);

    expect(placed[0]).toBe(420);
  });

  it("holds against a one second blip", () => {
    const faces = [...held(MEDIUM, 0, 8), ...held(CLOSE, 8, 9), ...held(MEDIUM, 9, 20)];
    const placed = placeCaptionGroups(groups(0, 20), faces, FRAME);

    expect(new Set(placed)).toEqual(new Set([420]));
  });

  it("holds the new spot against a one second blip right after a move", () => {
    const faces = [
      ...held(LOW_MOUTH, 0, 5),
      ...held(CLOSE, 5, 10),
      ...held(LOW_MOUTH, 10, 11),
      ...held(CLOSE, 11, 20),
    ];

    const spans = groups(0, 20);
    const placed = placeCaptionGroups(spans, faces, FRAME);

    spans.forEach((span, i) => {
      if (span.start < 5) expect(placed[i]).toBe(420);
      else expect(placed[i]).toBeCloseTo(UNDER_NOSE);
    });
  });

  it("moves once for a long stretch on the mouth and moves back after it", () => {
    const faces = [...held(LOW_MOUTH, 0, 6), ...held(CLOSE, 6, 12), ...held(LOW_MOUTH, 12, 20)];
    const spans = groups(0, 20);
    const placed = placeCaptionGroups(spans, faces, FRAME);

    spans.forEach((span, i) => {
      if (span.start < 6 || span.start >= 12) expect(placed[i]).toBe(420);
      else expect(placed[i]).toBeCloseTo(UNDER_NOSE);
    });
  });

  it("leaves a shot with no face to the caller's own placement", () => {
    const faces = held(CLOSE, 0, 10);

    const placed = placeCaptionGroups(
      [{ start: 5, lines: 1 }, { start: 15, lines: 1 }],
      faces,
      FRAME,
      [10],
    );

    expect(placed[0]).toBeCloseTo(UNDER_NOSE);
    expect(placed[1]).toBeNull();
    expect(placeCaptionGroups([{ start: 1, lines: 1 }], [], FRAME)).toEqual([null]);
  });
});

// Outline at 1080x1920: 460 margin, 96px type at 1.1, a 12.5px stroke.
const OUTLINE: PlacementFrame = {
  height: 1920,
  defaultBottom: 460,
  ceiling: 200,
  lineHeight: 105.6,
  lineGap: 2,
  gap: 24,
  padding: 12.48,
};

// Hormozi at 1080x1920: one box, 90px type at 1.2, 14px padding above and below.
const HORMOZI: PlacementFrame = {
  height: 1920,
  defaultBottom: 400,
  ceiling: 200,
  lineHeight: 108,
  lineGap: 0,
  gap: 24,
  padding: 28,
};

describe("wrappedRows", () => {
  it("keeps words that fit on one row", () => {
    expect(wrappedRows(["the", "whole", "thing"], 100, 960, 0.55)).toBe(1);
  });

  it("starts a row when the next word does not fit", () => {
    // 17 characters fit a row at 100px and 0.55em.
    expect(wrappedRows(["every", "single", "school", "kills", "it"], 100, 960, 0.55)).toBe(2);
  });

  it("breaks a word longer than the row across rows", () => {
    expect(wrappedRows(["a", "x".repeat(40)], 100, 960, 0.55)).toBe(4);
  });

  it("keeps a word longer than the row on one row when words do not break", () => {
    expect(wrappedRows(["a", "x".repeat(40), "b"], 100, 960, 0.55, false)).toBe(3);
  });
});

describe("block heights per style", () => {
  it("counts a box's padding once when it sits under the nose", () => {
    const bottom = chooseBand(held(CLOSE, 0, 5), 1, HORMOZI);

    expect(bottom).toBeCloseTo(1920 - CLOSE.nose! * 1920 - 108 - 28);
  });

  it("fits one outline row under the nose and keeps a four-row sentence low", () => {
    expect(chooseBand(held(CLOSE, 0, 5), 1, OUTLINE)).toBeGreaterThan(OUTLINE.defaultBottom);
    expect(chooseBand(held(CLOSE, 0, 5), 4, OUTLINE)).toBe(OUTLINE.defaultBottom);
  });

  it("sizes each shot for its tallest sentence", () => {
    const placed = placeCaptionGroups(
      [{ start: 1, lines: 1 }, { start: 3, lines: 4 }, { start: 12, lines: 1 }],
      [...held(CLOSE, 0, 10), ...held(CLOSE, 10, 20)],
      OUTLINE,
      [10],
    );

    expect(placed[0]).toBe(OUTLINE.defaultBottom);
    expect(placed[1]).toBe(OUTLINE.defaultBottom);
    expect(placed[2]).toBeGreaterThan(OUTLINE.defaultBottom);
  });
});

// Branded on a split: the captions rest on the seam between the two faces.
const SEAM: PlacementFrame = { ...FRAME, center: 960 };

// The top person's face in the top half, the bottom person's in the bottom.
const TOP: Face = { top: 0.1, bottom: 0.3, nose: 0.22, lips: 0.25, mouth: 0.28 };
const BOTTOM: Face = { top: 0.6, bottom: 0.8, nose: 0.72, lips: 0.75, mouth: 0.78 };

describe("a centre line", () => {
  const middle = (bottom: number | null, lines: number) =>
    SEAM.height - (bottom ?? NaN) - (lines * SEAM.lineHeight + (lines - 1) * SEAM.lineGap) / 2;

  it("rests every group's middle on the seam between stacked faces", () => {
    const spans = [{ start: 1, lines: 2 }, { start: 3, lines: 1 }, { start: 5, lines: 2 }];
    const placed = placeCaptionGroups(spans, [...held(TOP, 0, 8), ...held(BOTTOM, 0, 8)], SEAM);

    spans.forEach((span, i) => expect(middle(placed[i], span.lines)).toBeCloseTo(960));
  });

  it("rests on the seam with no faces at all", () => {
    const placed = placeCaptionGroups([{ start: 1, lines: 1 }, { start: 2, lines: 2 }], [], SEAM);

    expect(middle(placed[0], 1)).toBeCloseTo(960);
    expect(middle(placed[1], 2)).toBeCloseTo(960);
  });
});
