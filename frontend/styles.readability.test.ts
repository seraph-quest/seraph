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

function tsxFiles(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return tsxFiles(path);
    return name.endsWith(".tsx") ? [path] : [];
  });
}

/** Rule bodies whose selector list matches `test`, from one stylesheet. */
function rules(css: string): Array<{ selector: string; body: string }> {
  return [...css.replace(/\/\*[\s\S]*?\*\//g, "").matchAll(/([^{}]+)\{([^{}]*)\}/g)].map((match) => ({ selector: match[1].trim(), body: match[2] }));
}

describe("type floor in components (#1368 review)", () => {
  const LIFTED = new Set(["8px", "9px", "10px", "11px"]);
  it("asks for no arbitrary text size under 12px that floor.css does not lift, and none behind a variant", () => {
    const offenders: string[] = [];
    for (const path of tsxFiles(srcRoot)) {
      const source = readFileSync(path, "utf8");
      // The whole class token: anything glued before "text-[" (a variant such as
      // "sm:", an arbitrary variant such as "[&>p]:", or the "!" important
      // modifier) or a trailing "!" makes it a different class.
      for (const match of source.matchAll(/([^\s"'`{}()]*)text-\[([0-9]*\.?[0-9]+)(px|rem|em)\](!?)/g)) {
        const px = match[3] === "px" ? Number(match[2]) : Number(match[2]) * 16;
        if (px >= 12) continue;
        const size = `${match[2]}${match[3]}`;
        // floor.css lifts only the bare class; "sm:text-[10px]" is a different class it never sees.
        if (match[1] || match[4] || !LIFTED.has(size)) offenders.push(`${relative(srcRoot, path)} ${match[0]}`);
      }
    }
    expect(offenders).toEqual([]);
  });

  it("lifts only font-size, leaving line height to the utilities and components", () => {
    for (const { selector, body } of rules(sheet("styles/floor.css"))) {
      if (!selector.includes(".text-\\[")) continue;
      expect({ selector, lineHeight: /line-height/.test(body) }).toEqual({ selector, lineHeight: false });
    }
  });

  it("draws classless buttons, inputs, selects and textareas in the cockpit's own style", () => {
    const floorRules = rules(sheet("styles/floor.css"));
    const button = floorRules.find(({ selector }) => /button:where\(:not\(\[class\]\)\)\s*$/.test(selector));
    const fields = floorRules.find(({ selector }) => /:is\(input, select, textarea\):where\(:not\(\[class\]\)\)/.test(selector));
    for (const rule of [button, fields]) {
      expect(rule).toBeDefined();
      for (const property of ["min-height", "border", "background", "color", "font-size"]) {
        expect(rule!.body).toMatch(new RegExp(`(^|;|\\s)${property}:`));
      }
    }
    // Scoped to the cockpit, at zero added specificity, so component rules win.
    expect(button!.selector.startsWith(":where(.cockpit-shell, .cockpit-modal-shell)")).toBe(true);
    expect(fields!.selector.startsWith(":where(.cockpit-shell, .cockpit-modal-shell)")).toBe(true);
  });

  it("sets image-rendering on no universal selector anywhere, scoped or not", () => {
    const offenders = sheets.flatMap(({ path, css }) =>
      rules(css).filter(({ selector, body }) => /(^|[\s>+~,])\*\s*$/.test(selector) && /image-rendering/.test(body)).map(({ selector }) => `${path} ${selector}`));
    expect(offenders).toEqual([]);
  });
});

describe("priority editor discard confirm (#1368 review)", () => {
  it("is drawn as a panel of its own, not bare text", () => {
    const confirm = rules(sheet("index.css")).find(({ selector }) => selector === ".cockpit-modal-confirm");
    expect(confirm).toBeDefined();
    for (const property of ["border", "background", "padding", "font-size"]) {
      expect(confirm!.body).toMatch(new RegExp(`(^|;|\\s)${property}:`));
    }
  });
});

describe("discard confirm colours (#1368 review)", () => {
  it("uses only tokens the modal defines in both the dark and the light theme", () => {
    const blocks = rules(sheet("index.css"));
    const dark = blocks.filter(({ selector }) => /(^|,)\s*\.cockpit-modal-shell\s*($|,)/.test(selector) && !selector.includes("data-theme")).map(({ body }) => body).join("\n");
    const light = blocks.filter(({ selector }) => /:root\[data-theme="light"\]\s+\.cockpit-modal-shell\s*($|,)/.test(selector)).map(({ body }) => body).join("\n");
    const confirm = blocks.filter(({ selector }) => selector.startsWith(".cockpit-modal-confirm")).map(({ body }) => body).join("\n");
    const used = [...new Set([...confirm.matchAll(/var\((--[\w-]+)/g)].map((match) => match[1]).filter((name) => name.startsWith("--cockpit-")))];
    expect(used.length).toBeGreaterThan(0);
    for (const name of used) {
      expect({ name, dark: new RegExp(`${name}:`).test(dark), light: new RegExp(`${name}:`).test(light) }).toEqual({ name, dark: true, light: true });
    }
  });
});

describe("narrow dock (#1368 review)", () => {
  it("hides the activity detail at 768px only for the quiet or neutral state", () => {
    const css = sheet("components/cockpit/CockpitShell.css");
    const media = css.slice(css.indexOf("@media (max-width: 768px)"));
    const block = media.slice(0, media.indexOf("\n}\n"));
    const hiding = rules(block).filter(({ selector, body }) => selector.includes("cockpit-dock-activity-detail") && /display:\s*none/.test(body));
    expect(hiding.length).toBeGreaterThan(0);
    for (const { selector } of hiding) {
      expect(selector).toMatch(/cockpit-dock-activity--(neutral|quiet)/);
      expect(selector).not.toMatch(/--(warning|error)/);
    }
  });
});

describe("component kit stylesheet (#1368 slice 5)", () => {
  const kit = sheet("components/ui/ui.css");
  const kitRules = rules(kit);

  it("names no colour of its own", () => {
    const offenders = kitRules.flatMap(({ selector, body }) =>
      /#[0-9a-f]{3,8}\b|rgba?\(|hsla?\(/i.test(body) ? [selector] : []);
    expect(offenders).toEqual([]);
  });

  it("uses only cockpit tokens that both the dark and the light theme define", () => {
    const blocks = rules(sheet("index.css"));
    const dark = blocks.filter(({ selector }) => /(^|,)\s*\.cockpit-modal-shell\s*($|,)/.test(selector) && !selector.includes("data-theme")).map(({ body }) => body).join("\n");
    const light = blocks.filter(({ selector }) => /:root\[data-theme="light"\]\s+\.cockpit-modal-shell\s*($|,)/.test(selector)).map(({ body }) => body).join("\n");
    const used = [...new Set([...kit.matchAll(/var\((--[\w-]+)/g)].map((match) => match[1]).filter((name) => name.startsWith("--cockpit-")))];
    expect(used.length).toBeGreaterThan(0);
    for (const name of used) {
      expect({ name, dark: new RegExp(`${name}:`).test(dark), light: new RegExp(`${name}:`).test(light) }).toEqual({ name, dark: true, light: true });
    }
  });

  it("takes every other variable from the design tokens", () => {
    const used = [...new Set([...kit.matchAll(/var\((--[\w-]+)/g)].map((match) => match[1]).filter((name) => !name.startsWith("--cockpit-")))];
    for (const name of used) expect({ name, defined: new RegExp(`${name}:`).test(tokens) }).toEqual({ name, defined: true });
  });

  // Split a selector list at its top-level commas only: the commas inside
  // :is(input, select, textarea) belong to one selector.
  const topLevelSelectors = (list: string): string[] => {
    const parts: string[] = [];
    let depth = 0;
    let current = "";
    for (const char of list) {
      if (char === "(") depth += 1;
      if (char === ")") depth -= 1;
      if (char === "," && depth === 0) {
        parts.push(current.trim());
        current = "";
      } else {
        current += char;
      }
    }
    parts.push(current.trim());
    return parts.filter(Boolean);
  };

  it("splits selector lists only at top-level commas", () => {
    expect(topLevelSelectors(".a :is(input, select):where(:not(.b)),\n.c d")).toEqual([
      ".a :is(input, select):where(:not(.b))",
      ".c d",
    ]);
  });

  it("keeps Settings and Goals scope sizes off kit controls", () => {
    const css = sheet("index.css");
    for (const scope of [".cockpit-settings-scope", ".cockpit-goals-scope"]) {
      const sized = rules(css).filter(({ selector, body }) => selector.includes(scope) && /min-height/.test(body) && /\b(button|input|select|textarea)\b/.test(selector));
      expect(sized.length).toBeGreaterThan(0);
      for (const { selector } of sized) {
        for (const part of topLevelSelectors(selector).filter((entry) => entry.startsWith(scope))) {
          expect({ part, skipsKit: /:where\(:not\(\.ui-(button|control)\)\)/.test(part) }).toEqual({ part, skipsKit: true });
          if (/\binput\b/.test(part)) {
            expect({ part, skipsCheckbox: /:where\(:not\(\.ui-check\)\)/.test(part) }).toEqual({ part, skipsCheckbox: true });
          }
        }
      }
    }
  });

  it("keeps every scope rule in every stylesheet off kit controls", () => {
    // Goals and Settings scope rules are written for controls the kit does not
    // draw. Each selector part that reaches a field or a button must skip the
    // matching kit control, in every stylesheet (CockpitShell.css too).
    const scoped = sheets.flatMap(({ path, css }) =>
      rules(css).flatMap(({ selector }) =>
        topLevelSelectors(selector)
          .filter((part) => /\.cockpit-(goals-surface|goals-scope|settings-scope|tone-scope)\b/.test(part) && /\b(input|select|textarea|button)\b/.test(part))
          .map((part) => ({ path, part }))));
    expect(scoped.length).toBeGreaterThan(0);
    expect(scoped.some(({ path }) => path === "components/cockpit/CockpitShell.css")).toBe(true);
    for (const { path, part } of scoped) {
      const skips = {
        control: !/\b(input|select|textarea)\b/.test(part) || /:where\(:not\(\.ui-control\)\)/.test(part),
        check: !/\binput\b/.test(part) || part.includes("::placeholder") || /:where\(:not\(\.ui-check\)\)/.test(part),
        button: !/\bbutton\b/.test(part) || /:where\(:not\(\.ui-button\)\)/.test(part),
      };
      expect({ path, part, ...skips }).toEqual({ path, part, control: true, check: true, button: true });
    }
  });
});
