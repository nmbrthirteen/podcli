import React, { useMemo } from "react";
import { useCurrentFrame, useVideoConfig } from "remotion";
import type { Word, CaptionStyle, CaptionPosition } from "../types";
import { captionScale, safeFor } from "../types";
import { buildChunks, activeChunkAt, splitCaptionLines } from "../chunks";
import type { FaceBand } from "../placement";
import { wrappedRows } from "../placement";
import { GLYPH_EM, useCaptionBottoms } from "./use-caption-bottoms";
import { MOTION, motionAt } from "../motion";
import type { Motion } from "../motion";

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

const LINE_GAP = 2;
const INSET = 60;

/** Stroke width as a share of the font size; half of it lands outside each row. */
const STROKE = 0.13;

const lineHeightFor = (style: CaptionStyle) => (style.stroke ? 1.1 : 1.35);

const linesOf = (words: Word[], singleLine: boolean) =>
  splitCaptionLines(words, Math.ceil(words.length / 2), singleLine);

/**
 * One line of the caption, word by word.
 *
 * Drawn as spans rather than as a joined string so an emphasised word can be
 * coloured; the line reads identically when nothing is emphasised.
 */
const Line: React.FC<{
  words: Word[];
  style: CaptionStyle;
  scale: number;
  nowrap?: boolean;
}> = ({ words, style, scale, nowrap = false }) => (
  <span
    style={{
      fontFamily: style.fontFamily,
      fontSize: style.fontSize * scale,
      fontWeight: style.stroke ? 600 : 400,
      color: style.color,
      /*
       * One legibility trick or the other, never both. A stroked letter over
       * three stacked shadows reads as mud at the size this style is set at.
       */
      ...(style.stroke
        ? {
          WebkitTextStrokeWidth: `${style.fontSize * scale * STROKE}px`,
          WebkitTextStrokeColor: style.stroke,
          paintOrder: "stroke fill",
        }
        : {
          textShadow:
            "0 1px 3px rgba(0,0,0,0.95), 0 0 20px rgba(0,0,0,0.6), 0 0 50px rgba(0,0,0,0.3)",
        }),
      textAlign: "center",
      lineHeight: lineHeightFor(style),
      whiteSpace: nowrap ? "nowrap" : undefined,
    }}
  >
    {words.map((word, i) => (
      <React.Fragment key={i}>
        {i > 0 ? " " : ""}
        <span
          style={
            word.emphasis
              ? { color: style.emphasisColor ?? style.activeColor }
              : undefined
          }
        >
          {word.word}
        </span>
      </React.Fragment>
    ))}
  </span>
);

export const SubtleCaptions: React.FC<Props> = ({
  words, style, singleLine = false, motion, faces, shotCuts, captionAnchor, captionPosition = "auto",
}) => {
  const frame = useCurrentFrame();
  const { fps, width, height, durationInFrames } = useVideoConfig();
  const s = captionScale(height);
  const currentTime = frame / fps;
  const fontSize = style.fontSize * s;

  const chunks = useMemo(() => buildChunks(words, {
    perChunk: style.wordsPerChunk,
    absorbTail: 2,
    clipEnd: durationInFrames / fps,
  }), [words, style.wordsPerChunk, durationInFrames, fps]);

  /*
   * Outline shows a sentence at a time in 96px type, so its two halves often
   * wrap to three or four rows. A single nowrap line is one row.
   */
  const rows = useMemo(() => chunks.map((chunk) => (singleLine ? 1 : linesOf(chunk.words, false)
    .reduce((sum, line) => sum + (line.length > 0
      ? wrappedRows(line.map((w) => w.word), fontSize, width - 2 * INSET * s, GLYPH_EM)
      : 0), 0))), [chunks, singleLine, fontSize, width, s]);

  const bottoms = useCaptionBottoms(
    chunks,
    rows,
    {
      lineHeight: fontSize * lineHeightFor(style),
      lineGap: LINE_GAP * s,
      padding: style.stroke ? fontSize * STROKE : 0,
    },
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

  const { opacity, shift: translateY } = motionAt({
    frame, fps,
    start: activeChunk.start,
    end: activeChunk.end,
    motion: motion ?? MOTION.subtle,
    scale: 8 * s,
  });

  const [line1, line2] = linesOf(activeChunk.words, singleLine);

  return (
    <div
      style={{
        position: "absolute",
        bottom: bottoms?.[chunks.indexOf(activeChunk)] ?? style.marginBottom * s,
        left: INSET * s,
        right: INSET * s,
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        gap: LINE_GAP * s,
        opacity,
        transform: `translateY(${translateY}px)`,
      }}
    >
      <Line words={line1} style={style} scale={s} nowrap={singleLine} />
      {line2.length > 0 && <Line words={line2} style={style} scale={s} />}
    </div>
  );
};
