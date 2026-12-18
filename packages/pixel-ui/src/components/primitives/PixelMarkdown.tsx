import { Fragment, type ReactNode } from "react";

export interface PixelMarkdownProps {
  content: string;
  className?: string;
}

const ORDERED_ITEM_RE = /^\s*\d+\.\s+(.*)$/;
const UNORDERED_ITEM_RE = /^\s*[-*]\s+(.*)$/;
const HEADING_RE = /^(#{1,3})\s+(.*)$/;
const FENCE_RE = /^```/;

function sanitizeHttpUrl(rawUrl: string): string | null {
  const trimmed = rawUrl.trim();
  if (!trimmed || trimmed.startsWith("//")) {
    return null;
  }
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol === "http:" || parsed.protocol === "https:") {
      return parsed.href;
    }
    return null;
  } catch {
    return null;
  }
}

function isWhitespaceChar(ch: string | undefined): boolean {
  return ch === undefined || /\s/.test(ch);
}

function parseInline(text: string, keyPrefix: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  let buffer = "";
  let i = 0;
  let tokenIdx = 0;

  const flushBuffer = () => {
    if (buffer) {
      nodes.push(<Fragment key={`${keyPrefix}-t${tokenIdx++}`}>{buffer}</Fragment>);
      buffer = "";
    }
  };

  while (i < text.length) {
    // Inline code: `...`
    if (text[i] === "`") {
      const end = text.indexOf("`", i + 1);
      if (end > i + 1) {
        flushBuffer();
        nodes.push(
          <code key={`${keyPrefix}-c${tokenIdx++}`} className="px-md-code">
            {text.slice(i + 1, end)}
          </code>,
        );
        i = end + 1;
        continue;
      }
    }

    // Link: [label](url) with strict http:/https: validation
    if (text[i] === "[") {
      const closeBracket = text.indexOf("]", i + 1);
      if (closeBracket > i + 1 && text[closeBracket + 1] === "(") {
        const closeParen = text.indexOf(")", closeBracket + 2);
        if (closeParen > closeBracket + 2) {
          const label = text.slice(i + 1, closeBracket);
          const rawUrl = text.slice(closeBracket + 2, closeParen);
          const safeUrl = sanitizeHttpUrl(rawUrl);
          flushBuffer();
          if (safeUrl) {
            nodes.push(
              <a
                key={`${keyPrefix}-a${tokenIdx++}`}
                href={safeUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="px-md-link"
              >
                {label}
              </a>,
            );
          } else {
            nodes.push(<Fragment key={`${keyPrefix}-u${tokenIdx++}`}>{label}</Fragment>);
          }
          i = closeParen + 1;
          continue;
        }
      }
    }

    // Bold: **...**
    if (text[i] === "*" && text[i + 1] === "*") {
      const end = text.indexOf("**", i + 2);
      if (end > i + 2) {
        const inner = text.slice(i + 2, end);
        flushBuffer();
        nodes.push(
          <strong key={`${keyPrefix}-b${tokenIdx++}`}>
            {parseInline(inner, `${keyPrefix}-b${tokenIdx}`)}
          </strong>,
        );
        i = end + 2;
        continue;
      }
    }

    // Italic: *...* (only non-whitespace-adjacent; underscores ignored to protect snake_case_identifiers)
    if (text[i] === "*" && text[i + 1] !== "*" && !isWhitespaceChar(text[i + 1])) {
      let end = text.indexOf("*", i + 1);
      while (end > i + 1 && text[end + 1] === "*") {
        end = text.indexOf("*", end + 2);
      }
      if (end > i + 1 && !isWhitespaceChar(text[end - 1])) {
        const inner = text.slice(i + 1, end);
        flushBuffer();
        nodes.push(
          <em key={`${keyPrefix}-i${tokenIdx++}`}>
            {parseInline(inner, `${keyPrefix}-i${tokenIdx}`)}
          </em>,
        );
        i = end + 1;
        continue;
      }
    }

    buffer += text[i];
    i += 1;
  }

  flushBuffer();
  return nodes;
}

function stripInlineText(text: string): string {
  let out = "";
  let i = 0;

  while (i < text.length) {
    if (text[i] === "`") {
      const end = text.indexOf("`", i + 1);
      if (end > i + 1) {
        out += text.slice(i + 1, end);
        i = end + 1;
        continue;
      }
    }

    if (text[i] === "[") {
      const closeBracket = text.indexOf("]", i + 1);
      if (closeBracket > i + 1 && text[closeBracket + 1] === "(") {
        const closeParen = text.indexOf(")", closeBracket + 2);
        if (closeParen > closeBracket + 2) {
          out += text.slice(i + 1, closeBracket);
          i = closeParen + 1;
          continue;
        }
      }
    }

    if (text[i] === "*" && text[i + 1] === "*") {
      const end = text.indexOf("**", i + 2);
      if (end > i + 2) {
        out += stripInlineText(text.slice(i + 2, end));
        i = end + 2;
        continue;
      }
    }

    if (text[i] === "*" && text[i + 1] !== "*" && !isWhitespaceChar(text[i + 1])) {
      let end = text.indexOf("*", i + 1);
      while (end > i + 1 && text[end + 1] === "*") {
        end = text.indexOf("*", end + 2);
      }
      if (end > i + 1 && !isWhitespaceChar(text[end - 1])) {
        out += stripInlineText(text.slice(i + 1, end));
        i = end + 1;
        continue;
      }
    }

    out += text[i];
    i += 1;
  }

  return out;
}

export function stripInlineMarkdown(content: string): string {
  const lines = content.replace(/\r\n/g, "\n").split("\n");
  const out: string[] = [];
  let inFence = false;

  for (const line of lines) {
    if (FENCE_RE.test(line.trim())) {
      inFence = !inFence;
      continue;
    }
    if (inFence) {
      out.push(line);
      continue;
    }
    const heading = HEADING_RE.exec(line);
    if (heading) {
      out.push(stripInlineText(heading[2]));
      continue;
    }
    const ordered = ORDERED_ITEM_RE.exec(line);
    if (ordered) {
      out.push(stripInlineText(ordered[1]));
      continue;
    }
    const unordered = UNORDERED_ITEM_RE.exec(line);
    if (unordered) {
      out.push(stripInlineText(unordered[1]));
      continue;
    }
    out.push(stripInlineText(line));
  }

  return out.join("\n").replace(/\n{3,}/g, "\n\n").trim();
}

export function PixelMarkdown({ content, className = "" }: PixelMarkdownProps) {
  const lines = content.replace(/\r\n/g, "\n").split("\n");
  const blocks: ReactNode[] = [];
  let i = 0;
  let blockIdx = 0;

  while (i < lines.length) {
    const line = lines[i];

    // Fenced code blocks parsed first so markers inside code are untouched.
    if (FENCE_RE.test(line.trim())) {
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length && !FENCE_RE.test(lines[i].trim())) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) {
        i += 1;
      }
      blocks.push(
        <pre key={`b-${blockIdx++}`} className="px-md-pre">
          <code>{codeLines.join("\n")}</code>
        </pre>,
      );
      continue;
    }

    if (!line.trim()) {
      i += 1;
      continue;
    }

    const headingMatch = HEADING_RE.exec(line);
    if (headingMatch) {
      const level = headingMatch[1].length;
      const key = `b-${blockIdx++}`;
      blocks.push(
        <div key={key} className={`px-md-heading px-md-h${level}`}>
          {parseInline(headingMatch[2], key)}
        </div>,
      );
      i += 1;
      continue;
    }

    if (ORDERED_ITEM_RE.test(line)) {
      const items: string[] = [];
      while (i < lines.length) {
        const m = ORDERED_ITEM_RE.exec(lines[i]);
        if (!m) break;
        items.push(m[1]);
        i += 1;
      }
      const listKey = `b-${blockIdx++}`;
      blocks.push(
        <ol key={listKey} className="px-md-list px-md-ol">
          {items.map((item, idx) => (
            <li key={`${listKey}-${idx}`}>{parseInline(item, `${listKey}-${idx}`)}</li>
          ))}
        </ol>,
      );
      continue;
    }

    if (UNORDERED_ITEM_RE.test(line)) {
      const items: string[] = [];
      while (i < lines.length) {
        const m = UNORDERED_ITEM_RE.exec(lines[i]);
        if (!m) break;
        items.push(m[1]);
        i += 1;
      }
      const listKey = `b-${blockIdx++}`;
      blocks.push(
        <ul key={listKey} className="px-md-list px-md-ul">
          {items.map((item, idx) => (
            <li key={`${listKey}-${idx}`}>{parseInline(item, `${listKey}-${idx}`)}</li>
          ))}
        </ul>,
      );
      continue;
    }

    const paraLines: string[] = [];
    while (
      i < lines.length
      && lines[i].trim()
      && !FENCE_RE.test(lines[i].trim())
      && !HEADING_RE.test(lines[i])
      && !ORDERED_ITEM_RE.test(lines[i])
      && !UNORDERED_ITEM_RE.test(lines[i])
    ) {
      paraLines.push(lines[i]);
      i += 1;
    }
    const pKey = `b-${blockIdx++}`;
    blocks.push(
      <p key={pKey} className="px-md-p">
        {paraLines.map((pl, idx) => (
          <Fragment key={`${pKey}-l${idx}`}>
            {idx > 0 ? <br /> : null}
            {parseInline(pl, `${pKey}-l${idx}`)}
          </Fragment>
        ))}
      </p>,
    );
  }

  return <div className={`px-md ${className}`.trim()}>{blocks}</div>;
}
