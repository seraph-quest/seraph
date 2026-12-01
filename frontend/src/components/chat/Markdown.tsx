import { Component, Fragment, useMemo, type ReactNode } from "react";

/**
 * Small Markdown renderer for Seraph's replies (#1368).
 *
 * It builds React elements only. No HTML is parsed or injected, so markup in a
 * reply is shown as the text it is. Links open only for http, https and
 * mailto; anything else stays plain text.
 *
 * Supported: paragraphs with line breaks, headings, bullet and numbered lists
 * (nested), block quotes, fenced code, tables, rules, and inline code, bold,
 * italic, strikethrough, links and bare URLs. A reply that is still streaming
 * may end inside a code fence; the open fence renders as code to the end.
 * Double-underscore bold is deliberately not supported, so names such as
 * `__init__` stay as written; `**bold**` is.
 */

const MAX_MARKDOWN_CHARS = 200_000;
// One paragraph, list item or cell longer than this keeps its line breaks but
// is not scanned for inline marks.
const MAX_INLINE_CHARS = 4_000;
// Nesting caps (#1368): every level is a recursive call, so an unbounded
// ">>>>…" or deeply indented list would exhaust the stack. Deeper levels are
// shown as the literal text.
const MAX_QUOTE_DEPTH = 8;
const MAX_LIST_DEPTH = 8;
const MAX_INLINE_DEPTH = 8;
const SAFE_LINK = /^(https?:\/\/|mailto:)/i;

/** Characters the inline rules scanned; tests read it to check the parser stays near-linear. */
export const inlineScanStats = { chars: 0 };

interface InlineRule {
  /** Global so a search starts at the cursor in the whole text, without slicing. */
  pattern: RegExp;
  /** Links and bare URLs are not applied inside link text (no nested <a>). */
  link?: boolean;
  render: (match: RegExpExecArray, key: string, depth: number, inLink: boolean) => ReactNode;
}

function link(href: string, children: ReactNode, key: string): ReactNode {
  return (
    <a key={key} href={href} title={href} target="_blank" rel="noreferrer noopener">
      {children}
    </a>
  );
}

// Every body is bounded: a mark that never closes costs at most this much
// look-ahead from each place it could open, so the parser stays near-linear.
const INLINE_RULES: InlineRule[] = [
  {
    // `code` (any run of backticks; content is literal)
    pattern: /(`+)(?!`)([\s\S]{0,2000}?[^`])\1(?!`)/g,
    render: (match, key) => <code key={key}>{match[2].replace(/^ (.+) $/s, "$1")}</code>,
  },
  {
    // [text](url "optional title"); the URL may hold balanced parentheses.
    pattern: /\[([^\]\n]{1,500})\]\(\s*((?:[^()\s]|\([^()\s]{0,500}\)){1,2000})(?:\s+"[^"\n]{0,500}")?\s*\)/g,
    link: true,
    render: (match, key, depth) =>
      SAFE_LINK.test(match[2]) ? link(match[2], renderInline(match[1], key, depth, true), key) : <Fragment key={key}>{match[0]}</Fragment>,
  },
  {
    // **bold** within one line
    pattern: /\*\*(?=\S)([^\n]{0,2000}?\S)\*\*/g,
    render: (match, key, depth, inLink) => <strong key={key}>{renderInline(match[1], key, depth, inLink)}</strong>,
  },
  {
    // ~~strike~~ within one line
    pattern: /~~(?=\S)([^\n]{0,2000}?\S)~~/g,
    render: (match, key, depth, inLink) => <del key={key}>{renderInline(match[1], key, depth, inLink)}</del>,
  },
  {
    pattern: /\*(?=[^\s*])([^*\n]{0,2000}?[^\s*])\*(?!\*)/g,
    render: (match, key, depth, inLink) => <em key={key}>{renderInline(match[1], key, depth, inLink)}</em>,
  },
  {
    // _italic_ only at word edges, so snake_case names stay literal.
    pattern: /(?<![\w_])_(?=[^\s_])([^_\n]{0,2000}?[^\s_])_(?![\w_])/g,
    render: (match, key, depth, inLink) => <em key={key}>{renderInline(match[1], key, depth, inLink)}</em>,
  },
  {
    // Bare URL; trailing punctuation stays outside the link.
    pattern: /https?:\/\/[^\s<>()[\]]{0,2000}[^\s<>()[\].,;:!?'"]/g,
    link: true,
    render: (match, key) => link(match[0], match[0], key),
  },
];

function findFrom(rule: InlineRule, text: string, from: number): RegExpExecArray | null {
  rule.pattern.lastIndex = from;
  const match = rule.pattern.exec(text);
  inlineScanStats.chars += (match ? match.index + match[0].length : text.length) - from;
  return match;
}

/**
 * Inline marks in one pass over the text (#1368). Each rule remembers its next
 * match and is searched again only once the cursor has moved past it, so a
 * rule is never re-run over the same text; before, every rule re-scanned the
 * remaining text after each mark, which made long replies cubic.
 */
function renderInline(text: string, keyPrefix: string, depth = 0, inLink = false): ReactNode[] {
  if (text.length > MAX_INLINE_CHARS || depth >= MAX_INLINE_DEPTH) return withBreaks(text, keyPrefix);
  const rules = inLink ? INLINE_RULES.filter((rule) => !rule.link) : INLINE_RULES;
  const next: Array<RegExpExecArray | null | undefined> = rules.map(() => undefined);
  const nodes: ReactNode[] = [];
  let cursor = 0;
  let index = 0;
  while (cursor < text.length) {
    let best = -1;
    for (let ruleIndex = 0; ruleIndex < rules.length; ruleIndex += 1) {
      let match = next[ruleIndex];
      if (match === undefined || (match !== null && match.index < cursor)) {
        match = findFrom(rules[ruleIndex], text, cursor);
        next[ruleIndex] = match;
      }
      if (match && (best < 0 || match.index < next[best]!.index)) best = ruleIndex;
    }
    if (best < 0) break;
    const match = next[best]!;
    if (match.index > cursor) nodes.push(...withBreaks(text.slice(cursor, match.index), `${keyPrefix}t${index}`));
    nodes.push(rules[best].render(match, `${keyPrefix}i${index}`, depth + 1, inLink));
    cursor = match.index + match[0].length;
    index += 1;
  }
  if (cursor < text.length) nodes.push(...withBreaks(text.slice(cursor), `${keyPrefix}t${index}`));
  return nodes;
}

/** A single newline inside a paragraph is a line break, as people type in chat. */
function withBreaks(text: string, keyPrefix: string): ReactNode[] {
  const lines = text.split("\n");
  return lines.flatMap((line, index) =>
    index === 0 ? [line] : [<br key={`${keyPrefix}b${index}`} />, line],
  );
}

const FENCE = /^\s{0,3}(`{3,}|~{3,})\s*([\w+#.-]*)\s*$/;
const HEADING = /^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$/;
const RULE = /^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/;
const QUOTE = /^\s{0,3}>\s?(.*)$/;
const LIST_ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
const TABLE_DIVIDER = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;

function tableCells(line: string): string[] {
  return line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((cell) => cell.trim());
}

interface ListNode {
  ordered: boolean;
  start: number;
  items: Array<{ text: string; children: ListNode[] }>;
}

/** Reads one list starting at `from`; items indented deeper become a nested list. */
function readList(lines: string[], from: number, listDepth = 0): { list: ListNode; next: number } {
  const first = LIST_ITEM.exec(lines[from])!;
  const indent = first[1].length;
  const ordered = /\d/.test(first[2]);
  const list: ListNode = { ordered, start: ordered ? Number.parseInt(first[2], 10) : 1, items: [] };
  let cursor = from;
  while (cursor < lines.length) {
    const line = lines[cursor];
    const item = LIST_ITEM.exec(line);
    if (item) {
      const depth = item[1].length;
      if (depth < indent) break;
      if (depth >= indent + 2 && list.items.length && listDepth < MAX_LIST_DEPTH) {
        const nested = readList(lines, cursor, listDepth + 1);
        list.items[list.items.length - 1].children.push(nested.list);
        cursor = nested.next;
        continue;
      }
      if (depth >= indent + 2 && list.items.length) {
        // Deeper than the nesting cap: kept as text of the current item.
        list.items[list.items.length - 1].text += `\n${line.trim()}`;
        cursor += 1;
        continue;
      }
      if (/\d/.test(item[2]) !== ordered) break;
      list.items.push({ text: item[3], children: [] });
      cursor += 1;
      continue;
    }
    // An indented, non-empty line continues the current item.
    if (line.trim() && /^\s{2,}/.test(line) && list.items.length && !FENCE.test(line)) {
      list.items[list.items.length - 1].text += `\n${line.trim()}`;
      cursor += 1;
      continue;
    }
    // One blank line inside a list is allowed when another item follows.
    if (!line.trim() && cursor + 1 < lines.length && LIST_ITEM.test(lines[cursor + 1]) && LIST_ITEM.exec(lines[cursor + 1])![1].length >= indent) {
      cursor += 1;
      continue;
    }
    break;
  }
  return { list, next: cursor };
}

function renderList(list: ListNode, key: string): ReactNode {
  const items = list.items.map((item, index) => (
    <li key={`${key}-${index}`}>
      {renderInline(item.text, `${key}-${index}-`)}
      {item.children.map((child, childIndex) => renderList(child, `${key}-${index}-${childIndex}`))}
    </li>
  ));
  return list.ordered
    ? <ol key={key} start={list.start === 1 ? undefined : list.start}>{items}</ol>
    : <ul key={key}>{items}</ul>;
}

function renderBlocks(source: string, keyPrefix: string, quoteDepth = 0): ReactNode[] {
  const lines = source.replace(/\r\n?/g, "\n").split("\n");
  const blocks: ReactNode[] = [];
  let paragraph: string[] = [];
  const flush = () => {
    if (!paragraph.length) return;
    const key = `${keyPrefix}p${blocks.length}`;
    blocks.push(<p key={key}>{renderInline(paragraph.join("\n"), key)}</p>);
    paragraph = [];
  };
  let cursor = 0;
  while (cursor < lines.length) {
    const line = lines[cursor];
    const key = `${keyPrefix}b${blocks.length}`;

    const fence = FENCE.exec(line);
    if (fence) {
      flush();
      const marker = fence[1][0];
      const close = new RegExp(`^\\s{0,3}${marker === "`" ? "`" : "~"}{${fence[1].length},}\\s*$`);
      const body: string[] = [];
      cursor += 1;
      while (cursor < lines.length && !close.test(lines[cursor])) {
        body.push(lines[cursor]);
        cursor += 1;
      }
      cursor += 1;
      blocks.push(
        <pre key={key} data-language={fence[2] || undefined} tabIndex={0} aria-label={fence[2] ? `Code block, ${fence[2]}` : "Code block"}>
          <code>{body.join("\n")}</code>
        </pre>,
      );
      continue;
    }

    if (!line.trim()) {
      flush();
      cursor += 1;
      continue;
    }

    const heading = HEADING.exec(line);
    if (heading) {
      flush();
      // Replies sit inside a chat card: the largest heading is a modest h3.
      const level = Math.min(6, heading[1].length + 2);
      const Tag = `h${level}` as "h3" | "h4" | "h5" | "h6";
      blocks.push(<Tag key={key}>{renderInline(heading[2], key)}</Tag>);
      cursor += 1;
      continue;
    }

    if (RULE.test(line)) {
      flush();
      blocks.push(<hr key={key} />);
      cursor += 1;
      continue;
    }

    // Past the nesting cap the remaining ">" marks are shown as written.
    if (quoteDepth < MAX_QUOTE_DEPTH && QUOTE.test(line)) {
      flush();
      const quoted: string[] = [];
      while (cursor < lines.length && QUOTE.test(lines[cursor])) {
        quoted.push(QUOTE.exec(lines[cursor])![1]);
        cursor += 1;
      }
      blocks.push(<blockquote key={key}>{renderBlocks(quoted.join("\n"), `${key}q`, quoteDepth + 1)}</blockquote>);
      continue;
    }

    if (LIST_ITEM.test(line)) {
      flush();
      const { list, next } = readList(lines, cursor);
      blocks.push(renderList(list, key));
      cursor = next;
      continue;
    }

    if (line.includes("|") && cursor + 1 < lines.length && lines[cursor + 1].includes("-") && TABLE_DIVIDER.test(lines[cursor + 1])) {
      flush();
      const header = tableCells(line);
      const rows: string[][] = [];
      cursor += 2;
      while (cursor < lines.length && lines[cursor].trim() && lines[cursor].includes("|")) {
        rows.push(tableCells(lines[cursor]));
        cursor += 1;
      }
      blocks.push(
        <div key={key} className="seraph-markdown-table" tabIndex={0} role="region" aria-label="Table">
          <table>
            <thead>
              <tr>{header.map((cell, index) => <th key={index} scope="col">{renderInline(cell, `${key}h${index}`)}</th>)}</tr>
            </thead>
            <tbody>
              {rows.map((row, rowIndex) => (
                <tr key={rowIndex}>
                  {header.map((_, index) => <td key={index}>{renderInline(row[index] ?? "", `${key}r${rowIndex}c${index}`)}</td>)}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      );
      continue;
    }

    paragraph.push(line.trim());
    cursor += 1;
  }
  flush();
  return blocks;
}

function MarkdownBlocks({ children, className }: { children: string; className: string }) {
  // A streaming reply re-renders its neighbours often; parse only when the text changes.
  const blocks = useMemo(() => renderBlocks(children, "m"), [children]);
  return <div className={className}>{blocks}</div>;
}

/**
 * If rendering a reply ever fails, show it as plain text instead of taking the
 * cockpit down; the reply is stored, so a crash would repeat on every load of
 * its thread (#1368).
 */
export class MarkdownBoundary extends Component<{ text: string; className: string; children: ReactNode }, { failed: boolean; text: string }> {
  state = { failed: false, text: this.props.text };
  // A new text (a streamed chunk, say) gets a fresh attempt.
  static getDerivedStateFromProps(props: { text: string }, state: { failed: boolean; text: string }) {
    return props.text !== state.text ? { failed: false, text: props.text } : null;
  }
  static getDerivedStateFromError() { return { failed: true }; }
  componentDidCatch(error: unknown) {
    // Reported, not swallowed: the fallback hides the failure from the page only.
    console.error("Seraph reply could not be rendered as Markdown; showing it as plain text.", error);
  }
  render() {
    if (this.state.failed) return <div className={`${this.props.className} seraph-markdown--plain`}>{this.props.text}</div>;
    return this.props.children;
  }
}

export function Markdown({ children, className }: { children: string; className?: string }) {
  const classes = `seraph-markdown${className ? ` ${className}` : ""}`;
  // A very large reply is shown as written rather than parsed.
  if (children.length > MAX_MARKDOWN_CHARS) return <div className={`${classes} seraph-markdown--plain`}>{children}</div>;
  return <MarkdownBoundary text={children} className={classes}><MarkdownBlocks className={classes}>{children}</MarkdownBlocks></MarkdownBoundary>;
}
