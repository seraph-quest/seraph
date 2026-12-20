// @vitest-environment node
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

function hexToRgb(hex: string): [number, number, number] {
  const clean = hex.replace("#", "").trim();
  const num = Number.parseInt(clean, 16);
  return [(num >> 16) & 255, (num >> 8) & 255, num & 255];
}

function channelLum(channel: number): number {
  const srgb = channel / 255;
  return srgb <= 0.03928 ? srgb / 12.92 : ((srgb + 0.055) / 1.055) ** 2.4;
}

function relativeLuminance(hex: string): number {
  const [r, g, b] = hexToRgb(hex);
  return 0.2126 * channelLum(r) + 0.7152 * channelLum(g) + 0.0722 * channelLum(b);
}

function contrastRatio(fgHex: string, bgHex: string): number {
  const l1 = relativeLuminance(fgHex);
  const l2 = relativeLuminance(bgHex);
  const lighter = Math.max(l1, l2);
  const darker = Math.min(l1, l2);
  return (lighter + 0.05) / (darker + 0.05);
}

function extractVars(block: string): Record<string, string> {
  const vars: Record<string, string> = {};
  const re = /(--px-[a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{6})\s*;/g;
  let match: RegExpExecArray | null;
  while ((match = re.exec(block)) !== null) {
    vars[match[1]] = match[2];
  }
  return vars;
}

describe("@seraph/pixel-ui WCAG AA token contrast", () => {
  const css = readFileSync(new URL("./tokens.css", import.meta.url), "utf8");
  const lightStart = css.indexOf(':root[data-theme="light"]');
  const darkStart = css.indexOf(':root[data-theme="dark"]');
  const marbleBlock = css.slice(lightStart, darkStart);
  const obsidianBlock = css.slice(darkStart);
  const marble = extractVars(marbleBlock);
  const obsidian = extractVars(obsidianBlock);

  const surfaces = ["--px-bg-0", "--px-bg-1", "--px-bg-2", "--px-user-scroll", "--px-agent-scroll"];
  const textTokens = [
    "--px-ink",
    "--px-ink-2",
    "--px-ink-3",
    "--px-accent",
    "--px-good",
    "--px-warn",
    "--px-bad",
    "--px-gold",
  ];

  it("declares color-scheme and local-first serif/mono font tokens", () => {
    expect(marbleBlock).toContain("color-scheme: light;");
    expect(obsidianBlock).toContain("color-scheme: dark;");
    expect(css).toContain("--px-font-serif:");
    expect(css).toContain("--px-font-mono:");
  });

  const nonTextTokens = ["--px-line-strong", "--px-btn-border", "--px-gold-stroke", "--px-wave-listening"];

  it("maintains >= 4.5:1 contrast for Marble Light text/status tokens, primary buttons, and >= 3:1 for controls/strokes", () => {
    for (const bg of surfaces) {
      for (const fg of textTokens) {
        expect(contrastRatio(marble[fg], marble[bg])).toBeGreaterThanOrEqual(4.5);
      }
      for (const token of nonTextTokens) {
        expect(contrastRatio(marble[token], marble[bg])).toBeGreaterThanOrEqual(3.0);
      }
    }
    expect(contrastRatio(marble["--px-btn-primary-ink"], marble["--px-gold-fill"])).toBeGreaterThanOrEqual(4.5);
  });

  it("maintains >= 4.5:1 contrast for Obsidian Dark text/status tokens, primary buttons, and >= 3:1 for controls/strokes", () => {
    for (const bg of surfaces) {
      for (const fg of textTokens) {
        expect(contrastRatio(obsidian[fg], obsidian[bg])).toBeGreaterThanOrEqual(4.5);
      }
      for (const token of nonTextTokens) {
        expect(contrastRatio(obsidian[token], obsidian[bg])).toBeGreaterThanOrEqual(3.0);
      }
    }
    expect(contrastRatio(obsidian["--px-btn-primary-ink"], obsidian["--px-gold-fill"])).toBeGreaterThanOrEqual(4.5);
  });
});
