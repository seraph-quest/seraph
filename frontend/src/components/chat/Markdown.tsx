import { Fragment, useMemo, type ReactNode } from "react";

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
// is not scanned for inline marks: a long listing full of unmatched "**"
// (glob patterns, say) would otherwise cost quadratic time.
const MAX_INLINE_CHARS = 20_000;
const SAFE_LINK = /^(https?:\/\/|mailto:)/i;

interface InlineRule {
  pattern: RegExp;
  render: (match: RegExpExecArray, key: string) => ReactNode;
}

function link(href: string, children: ReactNode, key: string): ReactNode {
  return (
    <a key={key} href={href} target="_blank" rel="noreferrer noopener">
      {children}
    </a>
  );
}

const INLINE_RULES: InlineRule[] = [
  {
    // `code` (any run of backticks; content is literal)
    pattern: /(`+)(?!`)([\s\S]*?[^`])\1(?!`)/,
    render: (match, key) => <code key={key}>{match[2].replace(/^ (.+) $/s, "$1")}</code>,
  },
  {
    // [text](url "optional title")
    pattern: /\[([^\]\n]+)\]\(\s*([^)\s]+)(?:\s+"[^"\n]*")?\s*\)/,
    render: (match, key) =>
      SAFE_LINK.test(match[2]) ? link(match[2], renderInline(match[1], key), key) : <Fragment key={key}>{match[0]}</Fragment>,
  },
  {
    pattern: /\*\*(?=\S)([\s\S]*?\S)\*\*/,
    render: (match, key) => <strong key={key}>{renderInline(match[1], key)}</strong>,
  },
  {
    pattern: /~~(?=\S)([\s\S]*?\S)~~/,
    render: (match, key) => <del key={key}>{renderInline(match[1], key)}</del>,
  },
  {
    pattern: /\*(?=[^\s*])([^*\n]*?[^\s*])\*(?!\*)/,
    render: (match, key) => <em key={key}>{renderInline(match[1], key)}</em>,
  },
  {
    // _italic_ only at word edges, so snake_case names stay literal.
    pattern: /(?<![\w_])_(?=[^\s_])([^_\n]*?[^\s_])_(?![\w_])/,
    render: (match, key) => <em key={key}>{renderInline(match[1], key)}</em>,
  },
  {
    // Bare URL; trailing punctuation stays outside the link.
    pattern: /https?:\/\/[^\s<>()[\]]*[^\s<>()[\].,;:!?'"]/,
    render: (match, key) => link(match[0], match[0], key),
  },
];

function renderInline(text: string, keyPrefix: string): ReactNode[] {
  if (text.length > MAX_INLINE_CHARS) return withBreaks(text, keyPrefix);
  const nodes: ReactNode[] = [];
  let rest = text;
  let index = 0;
  while (rest) {
    let best: { rule: InlineRule; match: RegExpExecArray } | null = null;
    for (const rule of INLINE_RULES) {
      const match = rule.pattern.exec(rest);
      if (match && (!best || match.index < best.match.index)) best = { rule, match };
    }
    if (!best) break;
    if (best.match.index > 0) nodes.push(...withBreaks(rest.slice(0, best.match.index), `${keyPrefix}t${index}`));
    nodes.push(best.rule.render(best.match, `${keyPrefix}i${index}`));
    rest = rest.slice(best.match.index + best.match[0].length);
    index += 1;
  }
  if (rest) nodes.push(...withBreaks(rest, `${keyPrefix}t${index}`));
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
function readList(lines: string[], from: number): { list: ListNode; next: number } {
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
      if (depth >= indent + 2 && list.items.length) {
        const nested = readList(lines, cursor);
        list.items[list.items.length - 1].children.push(nested.list);
        cursor = nested.next;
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

function renderBlocks(source: string, keyPrefix: string): ReactNode[] {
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
        <pre key={key} data-language={fence[2] || undefined}>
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

    if (RULE.test(line) && !LIST_ITEM.test(line)) {
      flush();
      blocks.push(<hr key={key} />);
      cursor += 1;
      continue;
    }

    if (QUOTE.test(line)) {
      flush();
      const quoted: string[] = [];
      while (cursor < lines.length && QUOTE.test(lines[cursor])) {
        quoted.push(QUOTE.exec(lines[cursor])![1]);
        cursor += 1;
      }
      blocks.push(<blockquote key={key}>{renderBlocks(quoted.join("\n"), `${key}q`)}</blockquote>);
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
        <div key={key} className="seraph-markdown-table">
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

export function Markdown({ children, className }: { children: string; className?: string }) {
  const classes = `seraph-markdown${className ? ` ${className}` : ""}`;
  // A very large reply is shown as written rather than parsed.
  const plain = children.length > MAX_MARKDOWN_CHARS;
  // A streaming reply re-renders its neighbours often; parse only when the text changes.
  const blocks = useMemo(() => (plain ? null : renderBlocks(children, "m")), [children, plain]);
  if (plain) return <div className={`${classes} seraph-markdown--plain`}>{children}</div>;
  return <div className={classes}>{blocks}</div>;
}
