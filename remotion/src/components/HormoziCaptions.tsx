import React, { useMemo } from "react";
import {
  useCurrentFrame,
  useVideoConfig,
} from "remotion";
import type { Word, CaptionStyle, CaptionPosition } from "../types";
import { captionScale, safeFor } from "../types";
import { buildChunks, activeChunkAt } from "../chunks";
import type { FaceBand } from "../placement";
import { wrappedRows } from "../placement";
import { GLYPH_EM, GLYPH_EM_CAPS } from "./caption-rows";
import { useCaptionBottoms } from "./use-caption-bottoms";
import { MOTION, motionAt } from "../motion";
import type { Motion } from "../motion";
import { safeUpper } from "../text";

interface Props {
  words: Word[];
  style: CaptionStyle;
  singleLine?: boolean;
  motion?: Motion;
  /** Faces over time; the captions hold one spot per shot clear of the mouth. */
  faces?: FaceBand[] | null;
  /** Clip seconds where the crop jumps or the layout switches. */
  shotCuts?: number[];
  /** Where the captions' middle rests, as a share of the frame height from the top. */
  captionAnchor?: number | null;
  captionPosition?: CaptionPosition;
}

const LINE_HEIGHT = 1.2;
const PAD_Y = 14;
const PAD_X = 32;
const INSET = 60;

export const HormoziCaptions: React.FC<Props> = ({
  words, style, singleLine = false, motion, faces, shotCuts, captionAnchor, captionPosition = "auto",
}) => {
  const frame = useCurrentFrame();
  const { fps, width, height, durationInFrames } = useVideoConfig();
  const s = captionScale(height);
  const currentTime = frame / fps;
  const fontSize = style.fontSize * s;

  const chunks = useMemo(() => buildChunks(words, {
    perChunk: style.wordsPerChunk,
    absorbTail: 1,
    clipEnd: durationInFrames / fps,
  }), [words, style.wordsPerChunk, durationInFrames, fps]);

  const rows = useMemo(() => chunks.map((chunk) => (singleLine ? 1 : wrappedRows(
    chunk.words.map((w) => w.word),
    fontSize,
    width - 2 * (INSET + PAD_X) * s,
    style.uppercase ? GLYPH_EM_CAPS : GLYPH_EM,
  ))), [chunks, singleLine, fontSize, width, s, style.uppercase]);

  const bottoms = useCaptionBottoms(
    chunks,
    rows,
    { lineHeight: fontSize * LINE_HEIGHT, lineGap: 0, padding: 2 * PAD_Y * s },
    {
      faces,
      shotCuts,
      captionPosition,
      anchor: captionAnchor,
      defaultBottom: style.marginBottom * s,
      ceiling: safeFor(width, height).top * s,
    },
  );

  const activeChunk = activeChunkAt(chunks, currentTime);

  if (!activeChunk) return null;

  const { opacity, scale } = motionAt({
    frame, fps,
    start: activeChunk.start,
    end: activeChunk.end,
    motion: motion ?? MOTION.hormozi,
  });

  return (
    <div
      style={{
        position: "absolute",
        bottom: bottoms?.[chunks.indexOf(activeChunk)] ?? style.marginBottom * s,
        left: 0,
        right: 0,
        display: "flex",
        justifyContent: "center",
        opacity,
        transform: `scale(${scale})`,
      }}
    >
      <div
        style={{
          backgroundColor: style.background ?? "rgba(0, 0, 0, 0.8)",
          borderRadius: 16 * s,
          padding: `${PAD_Y * s}px ${PAD_X * s}px`,
          maxWidth: `calc(100% - ${2 * INSET * s}px)`,
          boxSizing: "border-box",
          overflowWrap: "anywhere",
          whiteSpace: singleLine ? "nowrap" : undefined,
          textAlign: "center",
          fontFamily: style.fontFamily,
          fontSize,
          fontWeight: 800,
          lineHeight: LINE_HEIGHT,
          textShadow: "0 0 20px rgba(0, 0, 0, 0.5)",
        }}
      >
        {activeChunk.words.map((word, i) => {
          const isActive = currentTime >= word.start && currentTime < word.end;

          const text = style.uppercase
            ? safeUpper(word.word)
            : word.word;

          // The word being spoken still wins: the sweep is what this style is.
          // Emphasis colours it for the rest of the chunk, which is the part
          // somebody reads with the sound off.
          const emphasis = word.emphasis
            ? style.emphasisColor ?? style.activeColor
            : null;

          return (
            <React.Fragment key={i}>
              {i > 0 ? " " : ""}
              <span
                style={{
                  color: isActive ? style.activeColor : emphasis ?? style.color,
                  textShadow: isActive
                    ? `0 0 30px ${style.activeColor}60, 0 0 60px ${style.activeColor}30`
                    : "none",
                }}
              >
                {text}
              </span>
            </React.Fragment>
          );
        })}
      </div>
    </div>
  );
};
