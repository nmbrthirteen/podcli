import { describe, it, expect, afterEach, vi } from "vitest";
import { mkdtempSync, rmSync, writeFileSync } from "fs";
import { tmpdir } from "os";
import { join, resolve } from "path";

// The studio passes paths.showSlug to the backend as PODCLI_SHOW, so a show
// really named "none" has to come out as itself, not as the no-show value.
const tmp = mkdtempSync(join(tmpdir(), "podcli-show-"));
const saved = { home: process.env.PODCLI_HOME, show: process.env.PODCLI_SHOW };

async function load(show?: string) {
  process.env.PODCLI_HOME = tmp;

  if (show === undefined) delete process.env.PODCLI_SHOW;
  else process.env.PODCLI_SHOW = show;
  vi.resetModules();

  return import("./paths.js");
}

afterEach(() => {
  for (const [key, value] of [["PODCLI_HOME", saved.home], ["PODCLI_SHOW", saved.show]] as const) {
    if (value === undefined) delete process.env[key];
    else process.env[key] = value;
  }
});

describe("show selection", () => {
  writeFileSync(join(tmp, "active-show"), "none");

  it("hands a show named none to the backend as itself", async () => {
    const { paths, NO_SHOW } = await load();

    expect(paths.showSlug).toBe("none");
    expect(paths.showSlug).not.toBe(NO_SHOW);
    expect(paths.knowledge).toBe(resolve(tmp, "shows", "none", "knowledge"));
  });

  it("reads the no-show value without falling back to the marker", async () => {
    const { paths, NO_SHOW } = await load("-");

    expect(paths.showSlug).toBe(NO_SHOW);
    expect(paths.knowledge).toBe(resolve(tmp, "knowledge"));
  });
});

process.on("exit", () => rmSync(tmp, { recursive: true, force: true }));
