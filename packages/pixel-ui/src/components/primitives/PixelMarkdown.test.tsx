import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { PixelMarkdown, stripInlineMarkdown } from "./PixelMarkdown";

describe("PixelMarkdown", () => {
  it("renders headings, bold, italic, inline code, lists, and fenced code blocks without interpreting code contents", () => {
    const sample = [
      "# Heading One",
      "",
      "Check **bold text**, *italic*, `inline_code`, and snake_case_var stays intact.",
      "",
      "1. First item",
      "2. Second **bold** item",
      "",
      "- Bullet A",
      "- Bullet B",
      "",
      "```python",
      "def foo_bar():",
      "    # **not bold**",
      "    return 42",
      "```",
    ].join("\n");

    const { container } = render(<PixelMarkdown content={sample} />);

    expect(screen.getByText("Heading One")).toHaveClass("px-md-heading", "px-md-h1");
    expect(screen.getByText("bold text").tagName).toBe("STRONG");
    expect(screen.getByText("italic").tagName).toBe("EM");
    expect(screen.getByText("inline_code").tagName).toBe("CODE");
    expect(container.textContent).toContain("snake_case_var");
    expect(container.querySelector("em")?.textContent).toBe("italic");
    expect(container.querySelectorAll("ol > li")).toHaveLength(2);
    expect(container.querySelectorAll("ul > li")).toHaveLength(2);

    const pre = container.querySelector("pre.px-md-pre");
    expect(pre).not.toBeNull();
    expect(pre?.textContent).toContain("# **not bold**");
    expect(pre?.querySelector("strong")).toBeNull();
  });

  it("allows only http/https links and strips unsafe schemes", () => {
    const sample = [
      "[Safe HTTPS](https://example.com/docs)",
      "[Safe HTTP](http://127.0.0.1:8004)",
      "[Bad JS](javascript:alert(1))",
      "[Bad Data](data:text/html,<script>alert(1)</script>)",
      "[Protocol Rel](//evil.example.com)",
    ].join(" ");

    const { container } = render(<PixelMarkdown content={sample} />);
    const links = Array.from(container.querySelectorAll("a"));
    expect(links).toHaveLength(2);
    expect(links[0]).toHaveAttribute("href", "https://example.com/docs");
    expect(links[0]).toHaveAttribute("rel", "noopener noreferrer");
    expect(links[1]).toHaveAttribute("href", "http://127.0.0.1:8004/");
    expect(container.textContent).toContain("Bad JS");
    expect(container.textContent).toContain("Bad Data");
    expect(container.textContent).toContain("Protocol Rel");
    expect(container.innerHTML).not.toContain("javascript:");
    expect(container.innerHTML).not.toContain("data:text/html");
  });

  it("strips inline markdown cleanly for compact HUD bubbles", () => {
    expect(
      stripInlineMarkdown("1. **Aujourd'hui** : check `snake_case` and [docs](https://example.com)"),
    ).toBe("Aujourd'hui : check snake_case and docs");
  });
});
