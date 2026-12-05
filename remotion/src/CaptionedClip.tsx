import React from "react";
import { AbsoluteFill, Sequence, useCurrentFrame, useVideoConfig } from "remotion";
import { HormoziCaptions } from "./components/HormoziCaptions";
import { KaraokeCaptions } from "./components/KaraokeCaptions";
import { SubtleCaptions } from "./components/SubtleCaptions";
import { BrandedCaptions } from "./components/BrandedCaptions";
import { NameCard } from "./components/NameCard";
import type { NameCardProps } from "./components/NameCard";
import { Watermark } from "./components/Watermark";
import { TopicChip } from "./components/TopicChip";
import type { TopicChipProps } from "./components/TopicChip";
import { ProgressBar } from "./components/ProgressBar";
import type { ProgressBarProps } from "./components/ProgressBar";
import { Cards } from "./components/Cards";
import type { Card } from "./cards";
import type { Brand } from "./components/Cards";
import { MOTION, motionForVoice } from "./motion";
import type { Motion } from "./motion";
import {
  brandCaptions, captionScale, captionZone, styleNamed, LOGO_CAPTION_GAP, LOGO_HEIGHT, LOGO_INSET, safeFor,
} from "./types";
import type { Word, CaptionStyle, CaptionPosition, LogoPosition } from "./types";
import type { FaceBand } from "./placement";
import { resolveTheme } from "./style/theme";
import { withDefaultTextures } from "./style/textures";
import type { ThemeInput } from "./style/theme";
import { StyledCaptions, StyledCards, StyledNameCard } from "./style/styled";
import { cardAt } from "./cards";
import { OVERLAY_KINDS } from "./style/overlay";
import { freeRegion, SAFE_BOTTOM } from "./style/free-band";

export interface CaptionedClipProps {
  videoSrc: string;
  words: Word[];
  style: CaptionStyle;
  logoSrc?: string;
  faceY?: number | null;
  /** Faces over time, for placing the captions clear of the mouth. */
  faces?: FaceBand[] | null;
  /** Clip seconds where the crop jumps or the layout switches. */
  shotCuts?: number[];
  /** Where the captions' middle rests, as a share of the frame height from the top. */
  captionAnchor?: number | null;
  /** Face height as a fraction of the frame, when one was measured. */
  faceH?: number | null;
  captionPosition?: CaptionPosition;
  captionScale?: number;
  logoPosition?: LogoPosition;
  logoScale?: number;
  singleLine?: boolean;
  /** Who is speaking, shown for the first few seconds. */
  nameCard?: NameCardProps | null;
  /** A standing label saying what the clip is about. Null draws nothing. */
  topic?: TopicChipProps | null;
  /** How much of the clip is left. Null draws nothing. */
  progress?: ProgressBarProps | null;
  /** Cards that take the frame for a window each. Empty draws nothing. */
  cards?: Card[] | null;
  /** Where in the source file this composition begins, in frames. */
  startFrom?: number;
  /** The show's colours, for anything the renderer draws itself. */
  brand?: Brand | null;
  /** Per-part overrides; each part falls back to its style's own motion. */
  motion?: { captions?: Partial<Motion>; nameCard?: Partial<Motion> } | null;
  theme?: ThemeInput | null;
}

const CARDED = 0.75;

export const CaptionedClip: React.FC<CaptionedClipProps> = ({
  videoSrc,
  words,
  style,
  logoSrc,
  faceY,
  faces,
  shotCuts,
  captionAnchor,
  faceH,
  captionPosition = "auto",
  captionScale: captionSize = 1,
  logoPosition = "top-left",
  logoScale = 1,
  singleLine = false,
  nameCard,
  topic,
  progress,
  cards,
  startFrom = 0,
  brand,
  motion,
  theme: themeInput,
}) => {
  const theme = resolveTheme(withDefaultTextures(themeInput ?? null));
  const preset = theme ? styleNamed(theme.captions) : undefined;

  const voice: CaptionStyle = preset && preset.name !== style.name
    ? {
      ...preset,
      fontFamily: style.fontFamily,
      fontSize: preset.fontSize * (style.fontSize / (styleNamed(style.name)?.fontSize ?? style.fontSize)),
    }
    : style;

  const { fps, height, width } = useVideoConfig();
  const SAFE = safeFor(width, height);
  const frame = useCurrentFrame();

  const nameCardSeconds = nameCard?.title ? (nameCard.seconds ?? 3) : 0;
  const nameCardFrom = Math.round((nameCard?.start ?? 0) * fps);
  // Cards stand aside only while the name card is up, so an opening line can
  // hold the frame before it arrives.
  const t = frame / fps;
  const nameCardStart = nameCardFrom / fps;
  const pastNameCard = t < nameCardStart || t >= nameCardStart + nameCardSeconds;
  // A card laid over a full-frame shot takes the chest, where the captions
  // live, and it says the line anyway: the captions step aside while it is up
  // rather than both fighting for the only room that is not a face.
  const overlaid = theme?.placement === "overlay" && pastNameCard ? cardAt(cards ?? [], t) : null;
  const cardHoldsCaptions = Boolean(overlaid && OVERLAY_KINDS.has(overlaid.kind));
  // Roughly a name and a title line, plus the caption block it has to clear:
  // unlike a card, a name card shares the moment with the captions.
  const NAME_CARD_HEIGHT = 200 + 260;

  const nameRegion = freeRegion(faces, nameCardStart, nameCardStart + nameCardSeconds, height,
    0, height * SAFE_BOTTOM);

  const captionShrink = cards?.length ? CARDED : 1;

  /*
   * Captions used to drop toward the bottom edge while a card held the frame,
   * on the reasoning that there is no chin down there to clear. There is no
   * chin, but there is a YouTube title, a handle and a link chip, and the
   * margin that bought the speaker a taller band was spending the one part of
   * the frame the viewer never sees. They hold above the chrome now, and the
   * band the speaker lost is taken off its own floor instead.
   */
  /*
   * A four-stop placement model, easier to reason about than pixels.
   *
   * The three named stops are fractions of the frame and travel between
   * shapes on their own. Auto does not. A style's own margin was authored
   * against a 1920-tall phone, and the same number on a 1080-tall landscape
   * frame is half the picture. Off a phone, auto means as low as the
   * furniture allows.
   */
  const placementMargin = captionPosition === "upper" ? 1120
    : captionPosition === "center" ? 820
      : captionPosition === "lower" ? SAFE.bottom
        : width < height ? voice.marginBottom : SAFE.bottom;

  const captionStyle: CaptionStyle = {
    ...brandCaptions(voice, brand),
    marginBottom: Math.max(placementMargin, SAFE.bottom),
    fontSize: voice.fontSize * captionSize * captionShrink,
  };

  /*
   * What the card lays itself out against.
   *
   * Not the caption that is halfway through shrinking. The reserved band is a
   * function of the caption's size, so handing the card the interpolating one
   * made its whole body creep and resize through the six frames of its own
   * fade. It reserves for the settled size instead: the card holds still and
   * only the captions move.
   */
  const settledStyle: CaptionStyle = {
    ...captionStyle,
    fontSize: voice.fontSize * captionSize * captionShrink,
  };

  /*
   * Who owns the top corners, so nothing else writes into them.
   *
   * The logo and the chip both default to the same corner at the same inset,
   * which drew one straight through the other on any clip carrying both. The
   * chip drops below the logo when they collide, and a card given the whole
   * frame is told how much of the top is already spoken for.
   */
  const logoTop = Boolean(logoSrc) && logoPosition.startsWith("top-");

  const chipTop = Boolean(topic?.label)
    && (topic?.position ?? "top-left").startsWith("top-");

  const chipClashes = logoTop
    && chipTop
    && (topic?.position ?? "top-left").slice(4) === logoPosition.slice(4);

  const chipInset = LOGO_INSET
    + (chipClashes ? LOGO_HEIGHT * logoScale + LOGO_CAPTION_GAP : 0);

  const CHIP_HEIGHT = 48;

  const topTaken = Math.max(
    SAFE.top,
    logoTop ? LOGO_INSET + LOGO_HEIGHT * logoScale + LOGO_CAPTION_GAP : 0,
    chipTop ? chipInset + CHIP_HEIGHT + LOGO_CAPTION_GAP : 0,
  );

  const captionMotion: Motion = {
    ...motionForVoice(voice.name), ...motion?.captions,
  };

  const cardMotion: Motion = { ...MOTION.nameCard, ...motion?.nameCard };

  const CaptionComponent = {
    hormozi: HormoziCaptions,
    karaoke: KaraokeCaptions,
    subtle: SubtleCaptions,
    branded: BrandedCaptions,
    outline: SubtleCaptions,
  }[voice.name];

  return (
    <AbsoluteFill style={{ backgroundColor: "transparent" }}>
      {/* First, so everything below stays up while a card holds the frame. */}
      {theme && cards && cards.length > 0 && pastNameCard && (
        <StyledCards cards={cards} theme={theme} topInset={topTaken} faces={faces} />
      )}
      {!theme && cards && cards.length > 0 && pastNameCard && (
        <Cards
          cards={cards}
          videoSrc={videoSrc}
          startFrom={startFrom}
          style={settledStyle}
          topInset={topTaken}
          faceY={faceY}
          faceH={faceH}
          brand={brand}
        />
      )}
      <Watermark src={logoSrc} height={height} position={logoPosition} scale={logoScale} />
      {cardHoldsCaptions ? null : theme && theme.captions === "pack" ? (
        <StyledCaptions theme={theme} words={words} style={captionStyle} />
      ) : voice.name === "branded" ? (
        <BrandedCaptions words={words} style={captionStyle} faceY={faceY} faces={faces}
          shotCuts={shotCuts} captionAnchor={captionAnchor} captionPosition={captionPosition}
          hasLogo={Boolean(logoSrc)}
          logoPosition={logoPosition} singleLine={singleLine} />
      ) : (
        <CaptionComponent words={words} style={captionStyle} motion={captionMotion}
          singleLine={singleLine} faces={faces} shotCuts={shotCuts} captionAnchor={captionAnchor}
          captionPosition={captionPosition} />
      )}
      {theme && nameCard?.title && (
        <Sequence from={nameCardFrom} layout="none">
          <StyledNameCard
            theme={theme}
            title={nameCard.title}
            subtitle={nameCard.subtitle}
            seconds={nameCardSeconds}
            top={(nameRegion.align === "center" ? (nameRegion.top + nameRegion.bottom) / 2 : nameRegion.bottom)
              - NAME_CARD_HEIGHT * captionScale(height) * (nameRegion.align === "center" ? 0.5 : 1)}
          />
        </Sequence>
      )}
      {!theme && nameCard?.title && (
        <Sequence from={nameCardFrom} layout="none">
          <NameCard
            {...nameCard}
            bottom={nameCard.bottom ?? captionZone(captionStyle) + 24}
            motion={cardMotion}
          />
        </Sequence>
      )}
      {topic?.label && <TopicChip {...topic} inset={chipInset} />}
      {progress && <ProgressBar {...progress} />}
    </AbsoluteFill>
  );
};
