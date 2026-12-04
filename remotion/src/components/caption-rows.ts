import { splitCaptionLines } from "../chunks";
import { wrappedRows } from "../placement";

/** Average glyph advance per character, as a share of the font size. */
export const GLYPH_EM = 0.55;
export const GLYPH_EM_CAPS = 0.68;

const rowsOf = (lines: string[][], fontSize: number, width: number, breakWords: boolean) =>
  lines.reduce((sum, line) => sum + (line.length > 0
    ? wrappedRows(line, fontSize, width, GLYPH_EM, breakWords)
    : 0), 0);

/**
 * Rows a Branded caption takes: two words on its first line, the rest on its
 * second. Its lines wrap even with singleLine, and break a word longer than
 * the row, so the count follows both.
 */
export function brandedRows(words: string[], singleLine: boolean, fontSize: number, width: number): number {
  return rowsOf(splitCaptionLines(words, 2, singleLine), fontSize, width, true);
}

/**
 * Rows a Karaoke or Subtle caption takes: its words in two halves. A single
 * nowrap line is one row. Neither breaks a word longer than the row: the
 * karaoke sweep is one nowrap span laid over the word, and cannot follow it
 * onto a second row.
 */
export function halvesRows(words: string[], singleLine: boolean, fontSize: number, width: number): number {
  if (singleLine) return 1;

  return rowsOf(splitCaptionLines(words, Math.ceil(words.length / 2)), fontSize, width, false);
}
