// @vitest-environment node
import { readdirSync, readFileSync, statSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

// Readability ratchet (#1368): the cockpit draws its text with local fonts,
// and no stylesheet asks for text smaller than the scale's smallest step.
// It reads the stylesheets from disk (Vitest stubs CSS imports), so it lives
// beside vite.proxy.test.ts rather than under src/.

const frontendRoot = dirname(fileURLToPath(import.meta.url));
const srcRoot = join(frontendRoot, "src");

function cssFiles(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return cssFiles(path);
    return name.endsWith(".css") ? [path] : [];
  });
}

const sheets = cssFiles(srcRoot).map((path) => ({
  path: relative(srcRoot, path).split("\\").join("/"),
  css: readFileSync(path, "utf8"),
}));
const sheet = (path: string) => {
  const found = sheets.find((entry) => entry.path === path);
  if (!found) throw new Error(`stylesheet ${path} not found`);
  return found.css;
};

function tokenPx(tokens: string, name: string): number {
  const match = tokens.match(new RegExp(`${name}:\\s*([0-9.]+)px`));
  if (!match) throw new Error(`token ${name} is missing or not in px`);
  return Number(match[1]);
}

const tokens = sheet("styles/tokens.css");
const floorPx = tokenPx(tokens, "--text-xs");

describe("type floor", () => {
  it("sees the cockpit stylesheets", () => {
    expect(sheets.map((entry) => entry.path)).toEqual(
      expect.arrayContaining(["index.css", "styles/floor.css", "components/cockpit/CockpitShell.css"]),
    );
  });

  it("keeps the smallest type step at 12px or more and the scale ascending", () => {
    const scale = ["--text-xs", "--text-sm", "--text-md", "--text-lg", "--text-xl"].map((name) => tokenPx(tokens, name));
    expect(floorPx).toBeGreaterThanOrEqual(12);
    expect([...scale].sort((a, b) => a - b)).toEqual(scale);
    expect(new Set(scale).size).toBe(scale.length);
  });

  it("has no stylesheet font-size below the floor", () => {
    const offenders: string[] = [];
    for (const { path, css } of sheets) {
      css.split("\n").forEach((line, index) => {
        for (const match of line.matchAll(/font-size:\s*([0-9]*\.?[0-9]+)(px|rem|em)\b/g)) {
          const px = match[2] === "px" ? Number(match[1]) : Number(match[1]) * 16;
          if (px < floorPx) offenders.push(`${path}:${index + 1} ${match[0]}`);
        }
      });
    }
    expect(offenders).toEqual([]);
  });

  it("lifts the Tailwind arbitrary sizes that ask for less than the floor", () => {
    const floor = sheet("styles/floor.css");
    for (const size of ["8px", "9px", "10px", "11px"]) {
      expect(floor).toContain(`.text-\\[${size}\\]`);
    }
  });
});

describe("fonts", () => {
  it("fetches no font or stylesheet from another origin", () => {
    const html = readFileSync(join(frontendRoot, "index.html"), "utf8");
    expect(html).not.toMatch(/<link[^>]+href=["']https?:/i);
    for (const { path, css } of sheets) {
      expect({ path, remote: /@import\s+(url\()?["']?https?:|url\(["']?https?:/i.test(css) }).toEqual({ path, remote: false });
    }
  });

  it("names fonts only through the tokens", () => {
    const offenders = sheets
      .filter(({ path }) => path !== "styles/tokens.css")
      .flatMap(({ path, css }) =>
        css.split("\n").flatMap((line, index) =>
          /font-family:/.test(line) && !/font-family:\s*(var\(--(font|cockpit)-[a-z-]+\)|inherit)\s*;/.test(line)
            ? [`${path}:${index + 1} ${line.trim()}`]
            : [],
        ),
      );
    expect(offenders).toEqual([]);
  });

  it("does not render the whole page pixelated", () => {
    for (const { path, css } of sheets) {
      expect({ path, global: /(^|\})\s*\*\s*\{[^}]*image-rendering/.test(css) }).toEqual({ path, global: false });
    }
  });
});
