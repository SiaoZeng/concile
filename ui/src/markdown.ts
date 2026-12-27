/**
 * Pi-inspired streaming Markdown + MathML renderer for Concile:
 * - Safe GFM via `marked` (HTML escaped, scrollable table wrappers, clean file:// & customization:// chips).
 * - Native MathML LaTeX via `katex` (`output: "mathml"` — zero external fonts, 100% CSP `default-src 'none'` safe!).
 * - Protects LaTeX (`$$...$$`, `\[...\]`, `\(...\)`, `$...$`) from Markdown `_` / `*` / `\` mangling.
 * - `trimPartialClosingFence` & `splitStableMarkdownPrefix` (modeled on pi-tui & oh-my-pi).
 */
import katex from 'katex';
import { Marked, type Tokens } from 'marked';
import { getLocale, t } from './i18n';

export function escapeHtml(s: string): string {
  return s
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

function safeWebHref(href: string): string | null {
  const trimmed = (href || '').trim();
  if (/^(?:https?:|mailto:)/i.test(trimmed)) return trimmed;
  return null;
}

function looksLikeMath(expr: string): boolean {
  const s = expr.trim();
  if (!s) return false;
  // Avoid false positives on currency like `$100` or shell vars like `$HOME`.
  if (/^\d[\d.,\s]*$/.test(s)) return false;
  return /\\[A-Za-z]+|[_^=<>±≤≥≠≈∈→⇒∞∫∑√]|^[A-Za-z](\s*[+\-*/=<>]\s*[A-Za-z0-9]+)+$|^[A-Za-z]_[A-Za-z0-9{}]+$|^[A-Za-z]\([A-Za-z0-9, _^\\]+\)$|^[A-Za-z]{1,2}$/.test(
    s,
  );
}

function renderLatexToMathMl(expr: string, displayMode: boolean): string {
  try {
    const mathml = katex.renderToString(expr.trim(), {
      output: 'mathml',
      displayMode,
      throwOnError: false,
      strict: false,
    });
    return displayMode ? `<div class="md-math-block">${mathml}</div>` : `<span class="md-math-inline">${mathml}</span>`;
  } catch {
    return `<code>${escapeHtml(expr)}</code>`;
  }
}

interface MathSlot {
  html: string;
  src: string;
}

/** Unpredictable per-render placeholder nonce: user/LLM text can never forge a slot marker. */
function makeNonce(): string {
  try {
    const buf = new Uint32Array(2);
    crypto.getRandomValues(buf);
    return `${buf[0].toString(36)}${buf[1].toString(36)}`.toUpperCase();
  } catch {
    return Math.random().toString(36).slice(2, 12).toUpperCase();
  }
}

/**
 * Extract math expressions OUTSIDE fenced/inline code spans into unique placeholders
 * before `marked` runs so `_`, `*`, and `\` inside LaTeX are never corrupted.
 */
function extractMathPlaceholders(src: string, nonce: string): { text: string; slots: MathSlot[] } {
  if (!src.includes('$') && !src.includes('\\')) {
    return { text: src, slots: [] };
  }
  const slots: MathSlot[] = [];
  const stash = (expr: string, displayMode: boolean): string => {
    const idx = slots.length;
    slots.push({ html: renderLatexToMathMl(expr, displayMode), src: expr });
    return `CONCILEMATH${nonce}X${idx}END`;
  };

  // Preserve fenced code blocks and inline code spans untouched.
  const codeSegments = src.split(/(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]+`)/g);
  const processed = codeSegments.map((seg, i) => {
    if (i % 2 === 1) return seg; // Inside code: never touch math.

    let out = seg;
    // 1. Display math: $$...$$ and \[...\]
    out = out.replace(/\$\$([\s\S]+?)\$\$/g, (_, expr) => stash(expr, true));
    out = out.replace(/\\\[([\s\S]+?)\\\]/g, (_, expr) => stash(expr, true));
    // 2. Inline math: \(...\)
    out = out.replace(/\\\(([^\n]+?)\\\)/g, (_, expr) => stash(expr, false));
    // 3. Inline math: $...$ (single line, not preceded by backslash, not space-padded)
    out = out.replace(/(?<!\\)\$(?!\s)([^$\n]+?)(?<!\s)\$/g, (full, expr) => {
      if (!looksLikeMath(expr)) return full;
      return stash(expr, false);
    });
    return out;
  });

  return { text: processed.join(''), slots };
}

/**
 * Re-insert rendered math ONLY in text content. A placeholder that ended up inside a tag
 * (e.g. `$x$` within a link URL/title attribute) gets the escaped TeX source instead of
 * markup, so attribute values can never be broken out of.
 */
function restoreMathPlaceholders(html: string, slots: MathSlot[], nonce: string): string {
  if (slots.length === 0) return html;
  const re = new RegExp(`CONCILEMATH${nonce}X(\\d+)END`, 'g');
  const pick = (rawIdx: string): MathSlot | null => {
    const idx = Number(rawIdx);
    return Number.isInteger(idx) && idx >= 0 && idx < slots.length ? slots[idx] : null;
  };
  return html.replace(/(<[^>]*>)|([^<]+)/g, (_m, tag: string | undefined, text: string | undefined) => {
    if (tag !== undefined) {
      return tag.replace(re, (_x, rawIdx) => escapeHtml(pick(rawIdx)?.src ?? ''));
    }
    return (text ?? '').replace(re, (_x, rawIdx) => pick(rawIdx)?.html ?? '');
  });
}

function buildMarked(breaks: boolean): Marked {
  return new Marked({
    gfm: true,
    breaks,
    renderer: {
      html({ text }) {
        return escapeHtml(text);
      },
      table(this: any, token: Tokens.Table) {
        let header = '';
        let cell = '';
        for (let j = 0; j < token.header.length; j++) {
          const align = token.align[j] ? ` style="text-align:${token.align[j]}"` : '';
          cell += `<th${align}>${this.parser.parseInline(token.header[j].tokens)}</th>`;
        }
        header += `<tr>${cell}</tr>`;

        let body = '';
        for (let j = 0; j < token.rows.length; j++) {
          const row = token.rows[j];
          cell = '';
          for (let k = 0; k < row.length; k++) {
            const align = token.align[k] ? ` style="text-align:${token.align[k]}"` : '';
            cell += `<td${align}>${this.parser.parseInline(row[k].tokens)}</td>`;
          }
          body += `<tr>${cell}</tr>`;
        }
        return `<div class="md-table-wrap"><table><thead>${header}</thead><tbody>${body}</tbody></table></div>`;
      },
      image({ href, title, text }: Tokens.Image) {
        // Never auto-load remote images from agent output (tracking / prompt-injection data
        // exfiltration via image URLs). Render a clickable chip instead.
        const url = safeWebHref(href || '');
        const label = escapeHtml(text || title || t('md.imageFallback'));
        if (url === null) return `<span class="md-image-chip">🖼 ${label}</span>`;
        return `<a class="md-image-chip" href="${escapeHtml(url)}" data-ext-href="${escapeHtml(url)}" title="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">🖼 ${label}</a>`;
      },
      link(this: any, { href, title, tokens }: Tokens.Link) {
        const inner = this.parser.parseInline(tokens);
        const trimmed = (href || '').trim();
        if (/^file:\/\//i.test(trimmed)) {
          // Keep the selectable text separate from the focusable wrapper, even at the first glyph.
          return `<span class="md-file-chip" data-file-uri="${escapeHtml(trimmed)}" role="button" tabindex="0" aria-haspopup="dialog" title="${escapeHtml(trimmed.slice(7))}"><span>${inner}</span></span>`;
        }
        if (/^customization:\/\//i.test(trimmed)) {
          return `<span class="md-plugin-chip" title="${escapeHtml(trimmed)}">${inner}</span>`;
        }
        const url = safeWebHref(trimmed);
        if (url === null) return inner;
        const titleAttr = title ? ` title="${escapeHtml(title)}"` : '';
        return `<a href="${escapeHtml(url)}" data-ext-href="${escapeHtml(url)}"${titleAttr} target="_blank" rel="noopener noreferrer">${inner}</a>`;
      },
    },
  });
}

const mdDoc = buildMarked(false);
const mdChat = buildMarked(true);

function hasStructuredMarkdown(text: string): boolean {
  return /(?:^|\n)(?:#{1,6}\s|---+[ \t]*$|>\s|\|[^|\n]+\|[ \t]*\n[ \t]*\|[\s:-]+\||```)/m.test(text);
}

/**
 * Trim a partial closing code fence (e.g. lone `` ` `` or `` `` `` at the end
 * of an open fenced block) so streaming code blocks never flicker.
 */
export function trimPartialClosingFence(src: string): string {
  if (!src.includes('```') && !src.includes('~~~')) return src;
  const lines = src.split('\n');
  let openMarker: string | null = null;
  let closeRe: RegExp | null = null;
  for (let i = 0; i < lines.length; i++) {
    const trimmed = lines[i].trimStart();
    if (openMarker === null) {
      const m = /^(`{3,}|~{3,})/.exec(trimmed);
      if (m) {
        openMarker = m[1];
        closeRe = new RegExp(`^${openMarker[0]}{${openMarker.length},}[ \\t]*$`);
      }
    } else if (closeRe && closeRe.test(trimmed)) {
      openMarker = null;
      closeRe = null;
    }
  }
  if (openMarker !== null && lines.length > 0) {
    const last = lines[lines.length - 1].trimStart();
    if (last.length > 0 && last.length < openMarker.length && last === openMarker[0].repeat(last.length)) {
      lines.pop();
      return lines.join('\n');
    }
  }
  return src;
}

/**
 * Split streaming markdown into immutable frozen top-level blocks + active mutable tail.
 */
export function splitStableMarkdownPrefix(src: string): { frozen: string; tail: string } {
  const lines = src.split('\n');
  let openMarker: string | null = null;
  let closeRe: RegExp | null = null;
  let inDisplayMath: '$$' | '\\[' | null = null;
  let lastSafeBreakLine = -1;

  for (let i = 0; i < lines.length; i++) {
    const trimmed = lines[i].trimStart();
    if (openMarker !== null) {
      if (closeRe && closeRe.test(trimmed)) {
        openMarker = null;
        closeRe = null;
        if (i < lines.length - 1) {
          lastSafeBreakLine = i;
        }
      }
      continue;
    }
    if (inDisplayMath !== null) {
      const endTrim = trimmed.trimEnd();
      if (
        (inDisplayMath === '$$' && endTrim.endsWith('$$')) ||
        (inDisplayMath === '\\[' && endTrim.endsWith('\\]'))
      ) {
        inDisplayMath = null;
        if (i < lines.length - 1) {
          lastSafeBreakLine = i;
        }
      }
      continue;
    }
    const m = /^(`{3,}|~{3,})/.exec(trimmed);
    if (m) {
      openMarker = m[1];
      closeRe = new RegExp(`^${openMarker[0]}{${openMarker.length},}[ \\t]*$`);
      continue;
    }
    if (trimmed.startsWith('$$')) {
      const rest = trimmed.slice(2);
      if (!rest.includes('$$')) {
        inDisplayMath = '$$';
        continue;
      }
    } else if (trimmed.startsWith('\\[')) {
      const rest = trimmed.slice(2);
      if (!rest.includes('\\]')) {
        inDisplayMath = '\\[';
        continue;
      }
    }
    if (trimmed === '' && i > 0 && i < lines.length - 1) {
      const prev = lines[i - 1].trim();
      const next = lines[i + 1].trim();
      if (!prev.startsWith('|') && !next.startsWith('|')) {
        lastSafeBreakLine = i;
      }
    }
  }

  if (lastSafeBreakLine < 0) {
    return { frozen: '', tail: src };
  }
  return {
    frozen: lines.slice(0, lastSafeBreakLine + 1).join('\n'),
    tail: lines.slice(lastSafeBreakLine + 1).join('\n'),
  };
}

const ACTIVITY_LOG_QUICK_RE = /(?:^|\n)"?(?:Analyzed|Ran|Edited|Created|Searched|Deleted|Viewed|Checked)\s/;
const ACTIVITY_LOG_LINE_RE = /^"?(?:Analyzed|Ran|Edited|Created|Searched|Deleted|Viewed|Checked)\s+.+$/;

/**
 * Collapse long pasted Antigravity tool-activity preambles (`Analyzed ...`, `Ran ...`,
 * `Edited ...`, `Created ...`, `Searched ...`) into a clean collapsible block so the
 * actual report content immediately starts cleanly. Never collapses inside fenced code blocks.
 */
function collapseActivityLogBlocks(src: string, nonce: string): { text: string; logBlocks: string[] } {
  if (src.length < 40 || !ACTIVITY_LOG_QUICK_RE.test(src)) {
    return { text: src, logBlocks: [] };
  }
  const lines = src.split('\n');
  const out: string[] = [];
  const logBlocks: string[] = [];
  let openMarker: string | null = null;
  let closeRe: RegExp | null = null;
  let i = 0;
  while (i < lines.length) {
    const trimmedStart = lines[i].trimStart();
    if (openMarker !== null) {
      if (closeRe && closeRe.test(trimmedStart)) {
        openMarker = null;
        closeRe = null;
      }
      out.push(lines[i]);
      i++;
      continue;
    }
    const fence = /^(`{3,}|~{3,})/.exec(trimmedStart);
    if (fence) {
      openMarker = fence[1];
      closeRe = new RegExp(`^${openMarker[0]}{${openMarker.length},}[ \\t]*$`);
      out.push(lines[i]);
      i++;
      continue;
    }
    if (ACTIVITY_LOG_LINE_RE.test(trimmedStart.trimEnd())) {
      let j = i;
      while (j < lines.length && ACTIVITY_LOG_LINE_RE.test(lines[j].trim())) {
        j++;
      }
      if (j - i >= 5) {
        const chunk = lines.slice(i, j);
        const idx = logBlocks.length;
        logBlocks.push(
          `<details class="md-log-collapse"><summary>${escapeHtml(t('md.activityLogSummary', { count: chunk.length }))}</summary><pre><code>${escapeHtml(chunk.join('\n'))}</code></pre></details>`,
        );
        out.push(`CONCILELOG${nonce}X${idx}END`);
        i = j;
        continue;
      }
    }
    out.push(lines[i]);
    i++;
  }
  return { text: out.join('\n'), logBlocks };
}

const MAX_RENDER_CACHE_ENTRIES = 256;
const MAX_RENDER_CACHE_BYTES = 4 * 1024 * 1024;
const renderHtmlCache = new Map<string, { html: string; bytes: number }>();
let renderHtmlCacheBytes = 0;

function fnv1aHash(str: string): string {
  let h1 = 0x811c9dc5;
  let h2 = 0x811c9dc5 ^ str.length;
  for (let i = 0; i < str.length; i++) {
    const c = str.charCodeAt(i);
    h1 = Math.imul(h1 ^ c, 0x01000193);
    h2 = Math.imul(h2 ^ ((c << 7) | (i & 0xff)), 0x01000193);
  }
  return `${(h1 >>> 0).toString(36)}_${(h2 >>> 0).toString(36)}`;
}

export function renderMarkdownHtml(
  text: string,
  isStreaming = false,
  cacheable = true,
  structuredOverride?: boolean,
): string {
  const input = isStreaming ? trimPartialClosingFence(text) : text;
  if (!input.trim()) return '';
  let cacheKey = '';
  const useCache = !isStreaming && cacheable && structuredOverride === undefined && input.length <= 250_000;
  if (useCache) {
    // Compact fingerprint key avoids retaining duplicate copies of huge raw markdown strings in Map keys.
    cacheKey =
      input.length <= 128
        ? `${getLocale()}\0${input}`
        : `${getLocale()}\0${input.length}\0${fnv1aHash(input)}\0${input.slice(0, 32)}\0${input.slice(-32)}`;
    const cached = renderHtmlCache.get(cacheKey);
    if (cached !== undefined) {
      renderHtmlCache.delete(cacheKey);
      renderHtmlCache.set(cacheKey, cached);
      return cached.html;
    }
  }
  try {
    const hasMathHint = input.includes('$') || input.includes('\\');
    const hasLogHint = !isStreaming && input.length >= 40 && ACTIVITY_LOG_QUICK_RE.test(input);
    const nonce = hasMathHint || hasLogHint ? makeNonce() : '';
    const { text: withoutLogs, logBlocks } = hasLogHint
      ? collapseActivityLogBlocks(input, nonce)
      : { text: input, logBlocks: [] as string[] };
    const { text: withMathSlots, slots } = hasMathHint
      ? extractMathPlaceholders(withoutLogs, nonce)
      : { text: withoutLogs, slots: [] as MathSlot[] };
    const useDoc = structuredOverride !== undefined ? structuredOverride : hasStructuredMarkdown(withMathSlots);
    const parser = useDoc ? mdDoc : mdChat;
    let html = String(parser.parse(withMathSlots, { async: false }));
    if (slots.length > 0) {
      html = restoreMathPlaceholders(html, slots, nonce);
    }
    if (logBlocks.length > 0) {
      const logRe = new RegExp(`(?:<p>)?CONCILELOG${nonce}X(\\d+)END(?:<\\/p>)?`, 'g');
      html = html.replace(logRe, (_, rawIdx) => {
        const idx = Number(rawIdx);
        return Number.isInteger(idx) && idx >= 0 && idx < logBlocks.length ? logBlocks[idx] : '';
      });
    }
    if (useCache && cacheKey) {
      const entryBytes = (cacheKey.length + html.length) * 2;
      if (entryBytes <= MAX_RENDER_CACHE_BYTES / 4) {
        renderHtmlCache.set(cacheKey, { html, bytes: entryBytes });
        renderHtmlCacheBytes += entryBytes;
        while (
          renderHtmlCache.size > MAX_RENDER_CACHE_ENTRIES ||
          renderHtmlCacheBytes > MAX_RENDER_CACHE_BYTES
        ) {
          const oldest = renderHtmlCache.entries().next().value;
          if (!oldest) break;
          renderHtmlCache.delete(oldest[0]);
          renderHtmlCacheBytes -= oldest[1].bytes;
        }
      }
    }
    return html;
  } catch {
    return `<p>${escapeHtml(input)}</p>`;
  }
}

export class StreamingMarkdownView {
  readonly el: HTMLDivElement;
  private readonly frozenEl: HTMLDivElement;
  private readonly tailEl: HTMLDivElement;
  private cachedFrozen = '';
  private cachedTail = '';
  private cachedStructured = false;

  constructor() {
    this.el = document.createElement('div');
    this.el.className = 'md-root';
    this.frozenEl = document.createElement('div');
    this.frozenEl.className = 'md-frozen';
    this.tailEl = document.createElement('div');
    this.tailEl.className = 'md-tail';
    this.el.append(this.frozenEl, this.tailEl);
  }

  update(fullText: string, streaming = true): void {
    const structured = hasStructuredMarkdown(fullText);
    if (!streaming) {
      if (this.cachedFrozen !== fullText || this.cachedTail !== '' || this.cachedStructured !== structured) {
        this.cachedFrozen = fullText;
        this.cachedTail = '';
        this.cachedStructured = structured;
        this.frozenEl.innerHTML = renderMarkdownHtml(fullText, false, true);
        this.tailEl.innerHTML = '';
      }
      return;
    }
    // Incremental O(delta) split: when `fullText` strictly extends `cachedFrozen` and document mode
    // has not changed, only scan the mutable suffix beyond `cachedFrozen`.
    let frozen: string;
    let tail: string;
    const prev = this.cachedFrozen;
    const modeChanged = structured !== this.cachedStructured;
    if (prev && !modeChanged && fullText.startsWith(prev) && fullText.charAt(prev.length) === '\n') {
      const suffix = fullText.slice(prev.length + 1);
      const sub = splitStableMarkdownPrefix(suffix);
      if (sub.frozen) {
        const chunk = document.createElement('div');
        chunk.className = 'md-chunk';
        // Do not pollute static LRU cache with transient streaming chunks.
        chunk.innerHTML = renderMarkdownHtml(sub.frozen, false, false, structured);
        this.frozenEl.appendChild(chunk);
        this.cachedFrozen = `${prev}\n${sub.frozen}`;
      }
      tail = sub.tail;
    } else {
      ({ frozen, tail } = splitStableMarkdownPrefix(fullText));
      if (frozen !== prev || modeChanged) {
        this.frozenEl.innerHTML = frozen ? renderMarkdownHtml(frozen, false, false, structured) : '';
        this.cachedFrozen = frozen;
        this.cachedStructured = structured;
      }
    }
    if (tail !== this.cachedTail || modeChanged) {
      this.cachedTail = tail;
      this.cachedStructured = structured;
      this.tailEl.innerHTML = tail ? renderMarkdownHtml(tail, true, false, structured) : '';
    }
  }
}
