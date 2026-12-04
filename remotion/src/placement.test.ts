import { describe, it, expect } from "vitest";
import { faceSpan, placeCaptionGroups } from "./placement";
import type { FaceBand, PlacementFrame } from "./placement";

// Branded at 1080x1920: 420 margin, 100px type at 1.25 line height.
const FRAME: PlacementFrame = {
  height: 1920,
  defaultBottom: 420,
  floor: 80,
  ceiling: 200,
  lineHeight: 133,
  lineGap: 8,
  gap: 24,
};

const held = (top: number, bottom: number, from = 0, to = 10, mouth?: number): FaceBand[] =>
  Array.from({ length: Math.round((to - from) * 4) + 1 }, (_, i) => ({
    t: from + i / 4,
    top,
    bottom,
    ...(mouth != null && { mouth }),
  }));

const blockOf = (bottom: number, lines: number) => {
  const blockBottom = FRAME.height - bottom;

  return { top: blockBottom - lines * FRAME.lineHeight - (lines - 1) * FRAME.lineGap, bottom: blockBottom };
};

describe("faceSpan", () => {
  it("spans every sample the group shows across, padded a quarter second", () => {
    const faces = [
      { t: 0.0, top: 0.3, bottom: 0.6, mouth: 0.5 },
      { t: 1.0, top: 0.2, bottom: 0.7, mouth: 0.6 },
      { t: 2.0, top: 0.1, bottom: 0.9, mouth: 0.8 },
    ];

    expect(faceSpan(faces, 0.8, 1.2, 1000)).toEqual({ top: 200, bottom: 700, mouth: 600 });
    expect(faceSpan(faces, 1.8, 1.9, 1000)).toEqual({ top: 100, bottom: 900, mouth: 800 });
  });

  it("treats the chin as the mouth when no landmarks came with the box", () => {
    expect(faceSpan([{ t: 1, top: 0.3, bottom: 0.6 }], 1, 1, 1000)?.mouth).toBe(600);
  });

  it("is null when nothing was seen near the group", () => {
    expect(faceSpan([{ t: 5, top: 0.3, bottom: 0.6 }], 0, 1, 1920)).toBeNull();
  });
});

describe("placeCaptionGroups", () => {
  it("keeps the style's margin when the face sits above it", () => {
    // A wide shot: the face ends at 45% of the frame.
    const [bottom] = placeCaptionGroups([{ start: 1, end: 2, lines: 2 }], held(0.2, 0.45), FRAME);
    expect(bottom).toBe(420);
  });

  it("moves under the chin when the default would sit on the mouth", () => {
    // A medium close-up: chin at 68%, the default block spans 1226-1500.
    const faces = held(0.3, 0.68);
    const [bottom] = placeCaptionGroups([{ start: 1, end: 2, lines: 1 }], faces, FRAME);
    const chin = 0.68 * FRAME.height;
    expect(bottom).not.toBeNull();
    const block = blockOf(bottom!, 1);
    expect(block.top).toBeGreaterThanOrEqual(chin + FRAME.gap);
    expect(bottom!).toBeGreaterThanOrEqual(FRAME.floor);
  });

  it("goes above the face when there is no room under the chin", () => {
    const faces = held(0.3, 0.86);
    const [bottom] = placeCaptionGroups([{ start: 1, end: 2, lines: 2 }], faces, FRAME);
    const block = blockOf(bottom!, 2);
    expect(block.bottom).toBeLessThanOrEqual(0.3 * FRAME.height - FRAME.gap);
    expect(block.top).toBeGreaterThanOrEqual(FRAME.ceiling);
  });

  it("keeps off the mouth in a close-up with room neither under the chin nor above", () => {
    // The Nativity close-up at 1.5s: face from 24% to 86%, mouth down to 76%.
    const faces = held(0.24, 0.86, 0, 10, 0.76);
    const [bottom] = placeCaptionGroups([{ start: 1, end: 2, lines: 2 }], faces, FRAME);
    const block = blockOf(bottom!, 2);
    expect(block.top).toBeGreaterThanOrEqual(0.76 * FRAME.height + FRAME.gap);
    expect(bottom!).toBeGreaterThanOrEqual(FRAME.floor);
    // The style's own margin put the words across the mouth.
    expect(blockOf(420, 2).bottom).toBeGreaterThan(0.76 * FRAME.height);
  });

  it("drops to the floor when the face fills the frame", () => {
    const [bottom] = placeCaptionGroups([{ start: 1, end: 2, lines: 2 }], held(0.05, 0.98), FRAME);
    expect(bottom).toBe(FRAME.floor);
  });

  it("decides each group against the faces on screen while it shows", () => {
    const faces = [...held(0.2, 0.45, 0, 3), ...held(0.24, 0.86, 3.25, 6, 0.76)];

    const [wide, close] = placeCaptionGroups(
      [{ start: 1, end: 2, lines: 2 }, { start: 4, end: 5, lines: 2 }],
      faces,
      FRAME,
    );

    expect(wide).toBe(420);
    expect(close).not.toBe(420);
  });

  it("holds a position across groups while it still clears the face", () => {
    // Chin drifts by a few pixels between groups: the words stay put.
    const faces = [...held(0.3, 0.68, 0, 2), ...held(0.3, 0.672, 2.25, 4)];

    const [first, second] = placeCaptionGroups(
      [{ start: 0.5, end: 1.5, lines: 1 }, { start: 2.5, end: 3.5, lines: 1 }],
      faces,
      FRAME,
    );

    expect(second).toBe(first);
  });

  it("leaves groups with no face data to the caller", () => {
    const placed = placeCaptionGroups(
      [{ start: 1, end: 2, lines: 2 }, { start: 20, end: 21, lines: 2 }],
      held(0.24, 0.86, 0, 3),
      FRAME,
    );

    expect(placed[1]).toBeNull();
    expect(placeCaptionGroups([{ start: 1, end: 2, lines: 1 }], [], FRAME)).toEqual([null]);
  });
});
