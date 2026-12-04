import React, { useMemo } from "react";
import { useCurrentFrame, useVideoConfig } from "remotion";
import type { Word, CaptionStyle, CaptionPosition } from "../types";
import { captionScale, safeFor } from "../types";
import { buildChunks, activeChunkAt, splitCaptionLines } from "../chunks";
import type { FaceBand } from "../placement";
import { wrappedRows } from "../placement";
import { GLYPH_EM, useCaptionBottoms } from "./use-caption-bottoms";

interface Props {
  words: Word[];
  style: CaptionStyle;
  singleLine?: boolean;
  /** Accepted for one shape across the caption components; karaoke holds still. */
  motion?: unknown;
  /** Faces over time; the captions hold one spot per shot clear of the mouth. */
  faces?: FaceBand[] | null;
  /** Clip seconds where the crop jumps or the layout switches. */
  shotCuts?: number[];
  /** Where the captions' middle rests, as a share of the frame height from the top. */
  captionAnchor?: number | null;
  captionPosition?: CaptionPosition;
}

const LINE_HEIGHT = 1.25;
const LINE_GAP = 4;
const INSET = 60;

const linesOf = (words: Word[], singleLine: boolean) =>
  splitCaptionLines(words, Math.ceil(words.length / 2), singleLine);

const KaraokeLine: React.FC<{
  words: Word[];
  currentTime: number;
  style: CaptionStyle;
  singleLine?: boolean;
}> = ({ words, currentTime, style, singleLine = false }) => {
  return (
    <div
      style={{
        textAlign: "center",
        fontFamily: style.fontFamily,
        fontSize: style.fontSize,
        fontWeight: 600,
        lineHeight: LINE_HEIGHT,
        textShadow: "0 2px 12px rgba(0,0,0,0.9), 0 0 40px rgba(0,0,0,0.4)",
        whiteSpace: singleLine ? "nowrap" : undefined,
      }}
    >
      {words.map((word, i) => {
        const isSpoken = currentTime >= word.start;

        const progress = isSpoken
          ? Math.min(1, (currentTime - word.start) / Math.max(0.05, word.end - word.start))
          : 0;

        return (
          <React.Fragment key={i}>
            {i > 0 ? " " : ""}
            <span style={{ position: "relative", display: "inline" }}>
              {/* Base text (dim). Emphasis lifts it out of the dim state so a
                  key word is legible before the sweep reaches it. */}
              <span
                style={{
                  color: word.emphasis
                    ? style.emphasisColor ?? style.activeColor
                    : style.color,
                }}
              >
                {word.word}
              </span>
              {/* Active overlay (clips left to right) */}
              <span
                style={{
                  position: "absolute",
                  top: 0,
                  left: 0,
                  color: style.activeColor,
                  clipPath: `inset(0 ${(1 - progress) * 100}% 0 0)`,
                  whiteSpace: "nowrap",
                }}
              >
                {word.word}
              </span>
            </span>
          </React.Fragment>
        );
      })}
    </div>
  );
};

export const KaraokeCaptions: React.FC<Props> = ({
  words, style, singleLine = false, faces, shotCuts, captionAnchor, captionPosition = "auto",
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

  // A single nowrap line is one row however long it runs.
  const rows = useMemo(() => chunks.map((chunk) => (singleLine ? 1 : linesOf(chunk.words, false)
    .reduce((sum, line) => sum + (line.length > 0
      ? wrappedRows(line.map((w) => w.word), fontSize, width - 2 * INSET * s, GLYPH_EM)
      : 0), 0))), [chunks, singleLine, fontSize, width, s]);

  const bottoms = useCaptionBottoms(
    chunks,
    rows,
    { lineHeight: fontSize * LINE_HEIGHT, lineGap: LINE_GAP * s },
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

  const [line1, line2] = linesOf(activeChunk.words, singleLine);

  const scaledStyle = { ...style, fontSize };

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
      }}
    >
      <KaraokeLine words={line1} currentTime={currentTime} style={scaledStyle} singleLine={singleLine} />
      {line2.length > 0 && (
        <KaraokeLine words={line2} currentTime={currentTime} style={scaledStyle} singleLine={singleLine} />
      )}
    </div>
  );
};
