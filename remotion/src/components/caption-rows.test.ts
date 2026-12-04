import { describe, it, expect } from "vitest";
import { brandedRows, halvesRows } from "./caption-rows";

// 17 characters fit a 960px row of 100px type.
const LONG = "x".repeat(40);

describe("brandedRows", () => {
  it("counts a line that fits as one row", () => {
    expect(brandedRows(["the", "whole", "thing"], false, 100, 960)).toBe(2);
    expect(brandedRows(["the", "whole"], false, 100, 960)).toBe(1);
  });

  it("counts the rows an oversized word wraps to", () => {
    expect(brandedRows([LONG], false, 100, 960)).toBe(3);
    expect(brandedRows(["a", "b", LONG], false, 100, 960)).toBe(4);
  });

  it("counts wrapped rows with singleLine too", () => {
    expect(brandedRows(["a", LONG], true, 100, 960)).toBe(4);
    expect(brandedRows(["the", "whole", "thing"], true, 100, 960)).toBe(1);
  });
});

describe("halvesRows", () => {
  it("keeps an oversized word on one row", () => {
    expect(halvesRows([LONG], false, 100, 960)).toBe(1);
    expect(halvesRows(["a", LONG, "b", "c"], false, 100, 960)).toBe(3);
  });

  it("counts a single line as one row", () => {
    expect(halvesRows(["a", LONG, "b"], true, 100, 960)).toBe(1);
  });
});
