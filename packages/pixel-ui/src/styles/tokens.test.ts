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
  const darkStart = css.indexOf(':root[data-theme="dark"]');
  const sunlitBlock = css.slice(0, darkStart);
  const starlightBlock = css.slice(darkStart);
  const sunlit = extractVars(sunlitBlock);
  const starlight = extractVars(starlightBlock);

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

  it("maintains >= 4.5:1 contrast for Sunlit Kingdom text/status tokens and >= 3:1 for strong lines", () => {
    for (const bg of surfaces) {
      for (const fg of textTokens) {
        expect(contrastRatio(sunlit[fg], sunlit[bg])).toBeGreaterThanOrEqual(4.5);
      }
      expect(contrastRatio(sunlit["--px-line-strong"], sunlit[bg])).toBeGreaterThanOrEqual(3.0);
    }
  });

  it("maintains >= 4.5:1 contrast for Starlight Kingdom text/status tokens and >= 3:1 for strong lines", () => {
    for (const bg of surfaces) {
      for (const fg of textTokens) {
        expect(contrastRatio(starlight[fg], starlight[bg])).toBeGreaterThanOrEqual(4.5);
      }
      expect(contrastRatio(starlight["--px-line-strong"], starlight[bg])).toBeGreaterThanOrEqual(3.0);
    }
  });
});
