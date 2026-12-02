import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { Markdown, MarkdownBoundary, inlineScanStats } from "./Markdown";

function renderMarkdown(source: string) {
  const { container } = render(<Markdown>{source}</Markdown>);
  return container.firstElementChild as HTMLElement;
}

describe("Markdown", () => {
  it("renders emphasis, inline code and headings instead of showing the marks", () => {
    const root = renderMarkdown("## Plan\n\nDo **this** first, then *that*, using `npm test`. ~~Not this.~~");
    expect(root.querySelector("h4")).toHaveTextContent("Plan");
    expect(root.querySelector("strong")).toHaveTextContent("this");
    expect(root.querySelector("em")).toHaveTextContent("that");
    expect(root.querySelector("code")).toHaveTextContent("npm test");
    expect(root.querySelector("del")).toHaveTextContent("Not this.");
    expect(root.textContent).not.toMatch(/[*#`~]/);
  });

  it("keeps single newlines as line breaks and blank lines as paragraphs", () => {
    const root = renderMarkdown("line one\nline two\n\nsecond paragraph");
    const paragraphs = root.querySelectorAll("p");
    expect(paragraphs).toHaveLength(2);
    expect(paragraphs[0].querySelectorAll("br")).toHaveLength(1);
    expect(paragraphs[1]).toHaveTextContent("second paragraph");
  });

  it("renders bullet, numbered and nested lists", () => {
    const root = renderMarkdown("- one\n- two\n  - nested\n  - again\n- three\n\n3. third\n4. fourth");
    const lists = root.querySelectorAll(":scope > ul, :scope > ol");
    expect(lists).toHaveLength(2);
    expect(lists[0].querySelectorAll(":scope > li")).toHaveLength(3);
    expect(lists[0].querySelectorAll(":scope > li")[1].querySelectorAll("ul > li")).toHaveLength(2);
    expect(lists[1].tagName).toBe("OL");
    expect(lists[1]).toHaveAttribute("start", "3");
  });

  it("keeps a continuation line with its list item", () => {
    const root = renderMarkdown("1. First step\n   with more detail\n2. Second step");
    const items = root.querySelectorAll("ol > li");
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent("First stepwith more detail");
  });

  it("renders fenced code literally, including an unfinished fence from a streaming reply", () => {
    const root = renderMarkdown("Run:\n```bash\nnpm test -- **all**\n```\nthen\n```\nstill streaming <b>");
    const blocks = root.querySelectorAll("pre");
    expect(blocks).toHaveLength(2);
    expect(blocks[0]).toHaveAttribute("data-language", "bash");
    expect(blocks[0].textContent).toBe("npm test -- **all**");
    expect(blocks[0].querySelector("strong")).toBeNull();
    expect(blocks[1].textContent).toBe("still streaming <b>");
  });

  it("links only http, https and mailto targets", () => {
    renderMarkdown("[docs](https://example.com/a) and [mail](mailto:a@example.com) and [bad](javascript:alert(1)) and https://example.org/x.");
    const docs = screen.getByRole("link", { name: "docs" });
    expect(docs).toHaveAttribute("href", "https://example.com/a");
    expect(docs).toHaveAttribute("rel", "noreferrer noopener");
    expect(docs).toHaveAttribute("target", "_blank");
    expect(screen.getByRole("link", { name: "mail" })).toHaveAttribute("href", "mailto:a@example.com");
    // The bare URL links without its trailing full stop.
    expect(screen.getByRole("link", { name: "https://example.org/x" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "bad" })).not.toBeInTheDocument();
    expect(document.querySelector('a[href^="javascript"]')).toBeNull();
    expect(screen.getByText(/\[bad\]\(javascript:alert\(1\)/)).toBeInTheDocument();
  });

  it("shows HTML in a reply as text and never creates the elements", () => {
    const root = renderMarkdown('Hello <img src=x onerror="alert(1)"> <script>alert(2)</script>');
    expect(root.querySelector("img, script")).toBeNull();
    expect(root.textContent).toContain('<img src=x onerror="alert(1)">');
  });

  it("leaves snake_case names and arithmetic alone", () => {
    const root = renderMarkdown("Set data_quality_reason and __init__ then 2 * 3 * 4.");
    expect(root.querySelector("em, strong")).toBeNull();
    expect(root).toHaveTextContent("Set data_quality_reason and __init__ then 2 * 3 * 4.");
  });

  it("renders a table with its header and pads short rows", () => {
    const root = renderMarkdown("| Task | State |\n| --- | :-: |\n| Review | **done** |\n| Ship |\n\nafter");
    expect(root.querySelectorAll("th")).toHaveLength(2);
    const rows = root.querySelectorAll("tbody tr");
    expect(rows).toHaveLength(2);
    expect(rows[0].querySelector("strong")).toHaveTextContent("done");
    expect(rows[1].querySelectorAll("td")).toHaveLength(2);
    expect(root.querySelector(":scope > p")).toHaveTextContent("after");
  });

  it("renders block quotes and rules", () => {
    const root = renderMarkdown("> quoted **text**\n> second line\n\n---\n\nmiddle\n\n* * *\n\nend");
    expect(root.querySelector("blockquote strong")).toHaveTextContent("text");
    expect(root.querySelectorAll("hr")).toHaveLength(2);
    expect(root.querySelector("ul")).toBeNull();
  });

  it("keeps a very long paragraph literal instead of scanning it for inline marks", () => {
    const listing = Array.from({ length: 1500 }, (_, index) => `src/**/file-${index}.ts`).join("\n");
    expect(listing.length).toBeGreaterThan(20_000);
    const root = renderMarkdown(`Short **bold** line.\n\n${listing}`);
    const paragraphs = root.querySelectorAll("p");
    expect(paragraphs[0].querySelector("strong")).toHaveTextContent("bold");
    expect(paragraphs[1].querySelector("strong, em")).toBeNull();
    expect(paragraphs[1].querySelectorAll("br")).toHaveLength(1499);
    expect(paragraphs[1].textContent).toContain("src/**/file-1499.ts");
  });

  it("shows a very large reply as written", () => {
    const big = `**bold** ${"x".repeat(200_001)}`;
    const root = renderMarkdown(big);
    expect(root.querySelector("strong")).toBeNull();
    expect(root.textContent).toBe(big);
  });

  describe("hostile input (#1368 review)", () => {
    it("caps block quote nesting and shows deeper marks as text instead of exhausting the stack", () => {
      const root = renderMarkdown(">".repeat(3000) + " x");
      expect(root).not.toHaveClass("seraph-markdown--plain");
      expect(root.querySelectorAll("blockquote")).toHaveLength(8);
      const innermost = root.querySelectorAll("blockquote")[7];
      expect(innermost.textContent).toMatch(/^>+ x$/);
      expect(innermost.textContent!.length).toBe(3000 - 8 + 2);
    });

    it("caps list nesting the same way", () => {
      // 400 levels stays under the 200k-character limit for parsing.
      const source = Array.from({ length: 400 }, (_, depth) => `${"  ".repeat(depth)}- item ${depth}`).join("\n");
      const root = renderMarkdown(source);
      let deepest = 0;
      root.querySelectorAll("li").forEach((item) => {
        let depth = 0; let node: Element | null = item;
        while (node && node !== root) { if (node.tagName === "UL") depth += 1; node = node.parentElement; }
        deepest = Math.max(deepest, depth);
      });
      // Rendered as lists (not the plain-text fallback), nine levels deep at most.
      expect(root).not.toHaveClass("seraph-markdown--plain");
      expect(deepest).toBe(9);
      expect(root.textContent).toContain("item 399");
    });

    it("shows a reply as plain text if rendering it fails, without unmounting the page", () => {
      const Throws = () => { throw new Error("render failure"); };
      const spy = vi.spyOn(console, "error").mockImplementation(() => {});
      try {
        const { container } = render(<div data-testid="page"><MarkdownBoundary text="**raw** reply" className="seraph-markdown"><Throws /></MarkdownBoundary></div>);
        expect(screen.getByTestId("page")).toBeInTheDocument();
        expect(container.querySelector(".seraph-markdown--plain")).toHaveTextContent("**raw** reply");
        // The failure is reported, not silently swallowed.
        expect(spy).toHaveBeenCalled();
        expect(spy).toHaveBeenCalledWith("Seraph reply could not be rendered as Markdown; showing it as plain text.", expect.objectContaining({ message: "render failure" }));
      } finally { spy.mockRestore(); }
    });

    it("scans inline marks in near-linear work, counted in characters, not time", () => {
      const inputs = [
        "`x` ".repeat(975),                          // many short matches
        "**a ".repeat(975),                          // bold openers
        "[a](b ".repeat(650),                        // links that never close
        "~~x ".repeat(975),                          // strike openers that never close
        "_a* ".repeat(975),                          // mixed italic openers
        "``a`".repeat(975),                          // backtick runs of different lengths
      ];
      for (const input of inputs) {
        expect(input.length).toBeLessThanOrEqual(4000);
        inlineScanStats.chars = 0;
        renderMarkdown(input);
        // Each of the 7 rules scans each character a bounded number of times.
        expect(inlineScanStats.chars, input.slice(0, 8)).toBeLessThanOrEqual(8 * input.length);
      }
      // A ~10k reply over several paragraphs stays linear in total.
      const long = Array.from({ length: 3 }, () => "`x` **b** [c](https://e.x) ~~d ".repeat(100)).join("\n\n");
      expect(long.length).toBeGreaterThan(9000);
      inlineScanStats.chars = 0;
      renderMarkdown(long);
      expect(inlineScanStats.chars).toBeLessThanOrEqual(8 * long.length);
    });

    it("keeps bold and strikethrough on one line", () => {
      const root = renderMarkdown("**not\nbold** and ~~not\nstruck~~");
      expect(root.querySelector("strong")).toBeNull();
      expect(root.querySelector("del")).toBeNull();
    });

    it("never nests a link inside a link, and titles links with their address", () => {
      const root = renderMarkdown("[see https://example.com/a](https://example.com/b)");
      const links = root.querySelectorAll("a");
      expect(links).toHaveLength(1);
      expect(links[0]).toHaveAttribute("href", "https://example.com/b");
      expect(links[0]).toHaveAttribute("title", "https://example.com/b");
      expect(links[0]).toHaveTextContent("see https://example.com/a");
    });

    it("keeps balanced parentheses in link addresses", () => {
      const root = renderMarkdown("[wiki](https://en.wikipedia.org/wiki/Mercury_(planet)) done");
      expect(root.querySelector("a")).toHaveAttribute("href", "https://en.wikipedia.org/wiki/Mercury_(planet)");
      expect(root.textContent).toBe("wiki done");
    });

    it("lets keyboard users reach scrollable code blocks and tables", () => {
      const root = renderMarkdown("```ts\nconst x = 1;\n```\n\n| a | b |\n| - | - |\n| 1 | 2 |");
      expect(root.querySelector("pre")).toHaveAttribute("tabindex", "0");
      expect(root.querySelector("pre")).toHaveAttribute("aria-label", "Code block, ts");
      const table = screen.getByRole("region", { name: "Table" });
      expect(table).toHaveAttribute("tabindex", "0");
    });
  });
});
