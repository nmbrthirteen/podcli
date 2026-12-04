import React, { useMemo } from "react";
import {
  useCurrentFrame,
  useVideoConfig,
  spring,
} from "remotion";
import type { Word, CaptionStyle, CaptionPosition, LogoPosition } from "../types";
import {
  captionScale, LOGO_CAPTION_GAP, LOGO_HEIGHT, LOGO_INSET, safeFor,
} from "../types";
import { buildChunks, activeChunkAt, splitCaptionLines } from "../chunks";
import type { FaceBand } from "../placement";
import { brandedRows } from "./caption-rows";
import { useCaptionBottoms } from "./use-caption-bottoms";

interface Props {
  words: Word[];
  style: CaptionStyle;
  faceY?: number | null; // normalized 0-1 (0=top, 1=bottom)
  /** Faces over time; the captions hold one spot per shot clear of the mouth. */
  faces?: FaceBand[] | null;
  /** Clip seconds where the crop jumps or the layout switches. */
  shotCuts?: number[];
  /** Where the captions' middle rests, as a share of the frame height from the top. */
  captionAnchor?: number | null;
  captionPosition?: CaptionPosition;
  /**
   * Whether a logo is on the frame, and where. The mark itself is drawn by
   * Watermark one level up so all four styles carry it; this component still
   * has to know, because a bottom-anchored logo and a low caption want the
   * same band of pixels.
   */
  hasLogo?: boolean;
  logoPosition?: LogoPosition;
  singleLine?: boolean;
}

const MAX_CHARS_PER_CHUNK = 18;
const LINE_HEIGHT = 1.25;
const LINE_GAP = 8;
const PILL_PAD = 4;
const FLOOR = 80;
const CAPTION_INSET = 60;

/**
 * Active pill rendered as an absolutely positioned background behind the word.
 * The word itself is always rendered as plain inline text so layout doesn't shift.
 */
const WordWithPill: React.FC<{
  word: Word;
  isActive: boolean;
  frame: number;
  fps: number;
  emphasisColor?: string;
  background?: string;
}> = ({ word, isActive, frame, fps, emphasisColor, background }) => {
  const { height } = useVideoConfig();
  const s = captionScale(height);
  const wordEntryFrame = Math.round(word.start * fps);

  const pillOpacity = isActive
    ? spring({
        frame: frame - wordEntryFrame,
        fps,
        config: { damping: 14, stiffness: 200, mass: 0.4 },
      })
    : 0;

  return (
    <span style={{ position: "relative", display: "inline" }}>
      {/* Pill background: absolutely positioned, doesn't affect layout */}
      <span
        style={{
          position: "absolute",
          top: -PILL_PAD * s,
          left: -16 * s,
          right: -16 * s,
          bottom: -PILL_PAD * s,
          backgroundColor: background ?? "rgba(0, 0, 0, 0.85)",
          borderRadius: 18 * s,
          boxShadow: "0 4px 20px rgba(0, 0, 0, 0.5)",
          opacity: pillOpacity,
          pointerEvents: "none",
        }}
      />
      {/* Word text: always inline, never shifts */}
      <span
        style={{
          position: "relative",
          zIndex: 1,
          ...(word.emphasis && emphasisColor && { color: emphasisColor }),
        }}
      >
        {word.word}
      </span>
    </span>
  );
};

const CaptionLine: React.FC<{
  words: Word[];
  currentTime: number;
  frame: number;
  fps: number;
  style: CaptionStyle;
}> = ({ words, currentTime, frame, fps, style }) => {
  return (
    <div
      style={{
        textAlign: "center",
        fontFamily: style.fontFamily,
        fontSize: style.fontSize,
        fontWeight: 400,
        color: style.color,
        textShadow: "0 0 40px rgba(0, 0, 0, 0.15), 0 0 80px rgba(0, 0, 0, 0.1), 0 0 150px rgba(0, 0, 0, 0.08)",
        lineHeight: LINE_HEIGHT,
        maxWidth: "100%",
        overflowWrap: "anywhere",
        // No nowrap: MAX_CHARS_PER_CHUNK bounds character count, not rendered
        // width, so at captionFontScale 1.6 a chunk can exceed the safe inset.
        // Wrapping degrades better than bleeding off-frame; a chunk that fits
        // still renders on one line.
      }}
    >
      {words.map((word, i) => {
        const isActive = currentTime >= word.start && currentTime < word.end;
        const prefix = i > 0 ? " " : "";

        return (
          <React.Fragment key={i}>
            {prefix}
            <WordWithPill
              word={word}
              isActive={isActive}
              frame={frame}
              fps={fps}
              emphasisColor={style.emphasisColor}
              background={style.background}
            />
          </React.Fragment>
        );
      })}
    </div>
  );
};

export const BrandedCaptions: React.FC<Props> = ({
  words,
  style,
  faceY,
  faces,
  shotCuts,
  captionAnchor,
  captionPosition = "auto",
  hasLogo = false,
  logoPosition = "top-left",
  singleLine = false,
}) => {
  const frame = useCurrentFrame();
  const { fps, width, height, durationInFrames } = useVideoConfig();
  const s = captionScale(height);
  const currentTime = frame / fps;
  const scaledStyle = { ...style, fontSize: style.fontSize * s };

  const chunks = useMemo(() => buildChunks(words, {
    perChunk: style.wordsPerChunk,
    maxChars: MAX_CHARS_PER_CHUNK,
    splitTail: true,
    clipEnd: durationInFrames / fps,
  }), [words, style.wordsPerChunk, durationInFrames, fps]);

  const activeChunk = activeChunkAt(chunks, currentTime);

  // Dynamic margin: if face is in the lower portion, push captions further down
  // faceY is normalized 0-1 (0=top, 1=bottom)
  // Default margin is style.marginBottom. If face center is below 0.55, reduce margin.
  // This is the placement when the clip came with no face samples.
  const baseMargin = style.marginBottom * s;
  let dynamicMargin = baseMargin;

  if (captionPosition === "auto" && faceY != null && faceY > 0.55) {
    // Face is low: push captions to the very bottom
    dynamicMargin = Math.max(FLOOR * s, baseMargin - Math.round((faceY - 0.55) * height * 0.6));
  } else if (captionPosition === "auto" && faceY != null && faceY < 0.35) {
    // Face is high: can bring captions up a bit
    dynamicMargin = baseMargin + 60 * s;
  }

  // A bottom-anchored logo spans 180-306 scaled units. Captions sitting inside
  // that band (captionPosition "lower" starts at 220) would render over it.
  const logoFloor = (LOGO_INSET + LOGO_HEIGHT + LOGO_CAPTION_GAP) * s;
  const bottomLogo = hasLogo && logoPosition.startsWith("bottom-");
  const topLogo = hasLogo && logoPosition.startsWith("top-");

  if (bottomLogo) {
    dynamicMargin = Math.max(dynamicMargin, logoFloor);
  }

  const fontSize = scaledStyle.fontSize;

  const rows = useMemo(() => chunks.map((chunk) => brandedRows(
    chunk.words.map((w) => w.word), singleLine, fontSize, width - 2 * CAPTION_INSET * s,
  )), [chunks, singleLine, fontSize, width, s]);

  const placements = useCaptionBottoms(
    chunks,
    rows,
    { lineHeight: fontSize * LINE_HEIGHT + 2 * PILL_PAD * s, lineGap: LINE_GAP * s },
    {
      faces,
      shotCuts,
      captionPosition,
      anchor: captionAnchor,
      defaultBottom: bottomLogo ? Math.max(baseMargin, logoFloor) : baseMargin,
      ceiling: Math.max(safeFor(width, height).top * s, topLogo ? logoFloor : 0),
    },
  );

  const placed = activeChunk && placements ? placements[chunks.indexOf(activeChunk)] : null;
  const captionBottom = placed ?? dynamicMargin;

  return (
    <>
      {activeChunk && (() => {
        const [line1, line2] = splitCaptionLines(activeChunk.words, 2, singleLine);

        return (
          <div
            style={{
              position: "absolute",
              bottom: captionBottom,
              left: CAPTION_INSET * s,
              right: CAPTION_INSET * s,
              display: "flex",
              flexDirection: "column",
              alignItems: "center",
              gap: LINE_GAP * s,
            }}
          >
            <CaptionLine
              words={line1}
              currentTime={currentTime}
              frame={frame}
              fps={fps}
              style={scaledStyle}
            />
            {line2.length > 0 && (
              <CaptionLine
                words={line2}
                currentTime={currentTime}
                frame={frame}
                fps={fps}
                style={scaledStyle}
              />
            )}
          </div>
        );
      })()}
    </>
  );
};
