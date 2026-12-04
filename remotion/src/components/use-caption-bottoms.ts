import { useMemo } from "react";
import { useVideoConfig } from "remotion";
import type { Chunk } from "../chunks";
import { placeCaptionGroups } from "../placement";
import type { FaceBand, PlacementFrame } from "../placement";
import { captionScale } from "../types";
import type { CaptionPosition } from "../types";

/** What a caption style decides about its own block, in px. */
export type CaptionBlock = Pick<PlacementFrame, "lineHeight" | "lineGap" | "padding">;

export interface Placing {
  faces?: FaceBand[] | null;
  shotCuts?: number[];
  captionPosition: CaptionPosition;
  /** The style's margin in px, the lowest the block may sit. */
  defaultBottom: number;
  /** Highest the block's top edge may reach, in px. */
  ceiling: number;
  /** Where the block's middle rests, as a share of the frame height from the top. */
  anchor?: number | null;
}

/** Clearance kept between a caption block and a mouth, in reference units. */
const FACE_GAP = 24;

/** Average glyph advance per character, as a share of the font size. */
export const GLYPH_EM = 0.55;
export const GLYPH_EM_CAPS = 0.68;

/**
 * Bottom margin, in px, for every chunk in order: one steady spot per shot,
 * clear of the speaker's mouth.
 *
 * `rows` is how many rows each chunk takes on screen. Null when a named stop
 * was asked for, or when there are no faces and no anchor; the style keeps
 * its own margin then. A chunk in a shot no face was seen in is null too,
 * unless an anchor gives it a centre line.
 */
export function useCaptionBottoms(
  chunks: Chunk[],
  rows: number[],
  block: CaptionBlock,
  placing: Placing,
): (number | null)[] | null {
  const { height } = useVideoConfig();
  const s = captionScale(height);
  const { faces, shotCuts, captionPosition, defaultBottom, ceiling, anchor } = placing;
  const { lineHeight, lineGap, padding } = block;

  return useMemo(() => {
    const hasFaces = Boolean(faces && faces.length > 0);

    if (captionPosition !== "auto" || (!hasFaces && anchor == null)) return null;

    return placeCaptionGroups(
      chunks.map((chunk, i) => ({ start: chunk.start, lines: rows[i] ?? 1 })),
      faces ?? [],
      {
        height,
        defaultBottom,
        ceiling,
        lineHeight,
        lineGap,
        padding,
        gap: FACE_GAP * s,
        center: anchor == null ? undefined : height * (1 - anchor),
      },
      shotCuts,
    );
  }, [chunks, rows, faces, shotCuts, captionPosition, height, s, defaultBottom, ceiling,
    lineHeight, lineGap, padding, anchor]);
}
