import { useEffect, useRef, useState, type ReactElement } from 'react';
import createDOMPurify from 'dompurify';
import { Check, Copy } from 'lucide-react';

export interface SafeMarkdownProps {
  source: string;
  className?: string;
}

const MAX_SOURCE_LENGTH = 200_000;

const ALLOWED_TAGS: string[] = [
  'h1',
  'h2',
  'h3',
  'p',
  'strong',
  'em',
  'code',
  'pre',
  'ul',
  'ol',
  'li',
  'a',
  'span',
  'br',
  'hr',
  'blockquote',
];

const ALLOWED_ATTR: string[] = ['href', 'title', 'class'];

const purifier =
  typeof createDOMPurify.sanitize === 'function'
    ? createDOMPurify
    : createDOMPurify(
        typeof window !== 'undefined'
          ? window
          : undefined
      );

purifier.addHook('afterSanitizeAttributes', (node: Element) => {
  if (node.tagName === 'A') {
    const rawHref = node.getAttribute('href');
    if (!rawHref) {
      return;
    }
    const href = rawHref.trim();
    const isHttp = /^https?:\/\//i.test(href);
    const isRelative = /^(\/|\.\/|\.\.\/|#)/i.test(href);

    if (isHttp) {
      node.setAttribute('target', '_blank');
      node.setAttribute('rel', 'noopener noreferrer');
    } else if (!isRelative) {
      node.removeAttribute('href');
    }
  }
});

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function renderInline(text: string): string {
  // 1. Isolate inline code blocks to avoid formatting inner symbols
  const codeSnippets: string[] = [];
  let processed = text.replace(/`([^`]+)`/g, (_, codeContent: string) => {
    const placeholder = `\uE000CODE${codeSnippets.length}\uE000`;
    codeSnippets.push(`<code>${escapeHtml(codeContent)}</code>`);
    return placeholder;
  });

  // 2. Links: [text](url)
  processed = processed.replace(
    /\[([^\]]+)\]\(([^)]+)\)/g,
    (_, linkText: string, linkUrl: string) => {
      return `<a href="${escapeHtml(linkUrl)}">${renderInline(linkText)}</a>`;
    }
  );

  // 3. Bold: **text** or __text__
  processed = processed.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  processed = processed.replace(/__([^_]+)__/g, '<strong>$1</strong>');

  // 4. Italic: *text* or _text_
  processed = processed.replace(/(?<!\*)\*([^*]+)\*(?!\*)/g, '<em>$1</em>');
  processed = processed.replace(/(?<!_)_([^_]+)_(?!_)/g, '<em>$1</em>');

  // 5. Restore inline code
  for (let i = 0; i < codeSnippets.length; i++) {
    const snippet = codeSnippets[i];
    if (snippet !== undefined) {
      processed = processed.replace(`\uE000CODE${i}\uE000`, snippet);
    }
  }

  return processed;
}

function renderMarkdownSubset(raw: string): string {
  const normalized = raw.replace(/\r\n/g, '\n').replace(/\r/g, '\n');
  const lines = normalized.split('\n');
  const htmlBlocks: string[] = [];

  let inCodeBlock = false;
  let codeBlockLines: string[] = [];
  let inUnorderedList = false;
  let inOrderedList = false;
  let listItems: string[] = [];

  const flushList = (): void => {
    if (inUnorderedList) {
      htmlBlocks.push(`<ul>${listItems.map((li) => `<li>${li}</li>`).join('')}</ul>`);
      inUnorderedList = false;
      listItems = [];
    } else if (inOrderedList) {
      htmlBlocks.push(`<ol>${listItems.map((li) => `<li>${li}</li>`).join('')}</ol>`);
      inOrderedList = false;
      listItems = [];
    }
  };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i]!;

    // Fenced code blocks ```
    if (line.trim().startsWith('```')) {
      if (inCodeBlock) {
        const escaped = escapeHtml(codeBlockLines.join('\n'));
        htmlBlocks.push(`<pre><code>${escaped}</code></pre>`);
        inCodeBlock = false;
        codeBlockLines = [];
      } else {
        flushList();
        inCodeBlock = true;
        codeBlockLines = [];
      }
      continue;
    }

    if (inCodeBlock) {
      codeBlockLines.push(line);
      continue;
    }

    // Headings # - ###
    const headingMatch = line.match(/^(#{1,3})\s+(.*)$/);
    if (headingMatch && headingMatch[1] && headingMatch[2]) {
      flushList();
      const level = headingMatch[1].length;
      const content = renderInline(headingMatch[2]);
      htmlBlocks.push(`<h${level}>${content}</h${level}>`);
      continue;
    }

    // Unordered list item (- item or * item)
    const ulMatch = line.match(/^[-*]\s+(.*)$/);
    if (ulMatch && ulMatch[1]) {
      if (inOrderedList) {
        flushList();
      }
      inUnorderedList = true;
      listItems.push(renderInline(ulMatch[1]));
      continue;
    }

    // Ordered list item (1. item)
    const olMatch = line.match(/^\d+\.\s+(.*)$/);
    if (olMatch && olMatch[1]) {
      if (inUnorderedList) {
        flushList();
      }
      inOrderedList = true;
      listItems.push(renderInline(olMatch[1]));
      continue;
    }

    // Empty blank line
    if (!line.trim()) {
      flushList();
      continue;
    }

    // Paragraph
    flushList();
    htmlBlocks.push(`<p>${renderInline(line)}</p>`);
  }

  if (inCodeBlock) {
    const escaped = escapeHtml(codeBlockLines.join('\n'));
    htmlBlocks.push(`<pre><code>${escaped}</code></pre>`);
  }
  flushList();

  return htmlBlocks.join('');
}

type MarkdownSegment =
  | { kind: 'markdown'; content: string }
  | { kind: 'code'; language: string; code: string };

function splitMarkdownSegments(raw: string): MarkdownSegment[] {
  const normalized = raw.replace(/\r\n/g, '\n').replace(/\r/g, '\n');
  const lines = normalized.split('\n');
  const segments: MarkdownSegment[] = [];
  let markdownLines: string[] = [];
  let inCodeBlock = false;
  let codeLanguage = '';
  let codeLines: string[] = [];

  const flushMarkdown = (): void => {
    if (markdownLines.length > 0) {
      segments.push({ kind: 'markdown', content: markdownLines.join('\n') });
      markdownLines = [];
    }
  };

  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i]!;
    const trimmed = line.trim();

    if (trimmed.startsWith('```')) {
      if (inCodeBlock) {
        segments.push({
          kind: 'code',
          language: codeLanguage,
          code: codeLines.join('\n'),
        });
        inCodeBlock = false;
        codeLanguage = '';
        codeLines = [];
      } else {
        flushMarkdown();
        const rawLang = trimmed.slice(3).trim().split(/\s+/)[0] ?? '';
        codeLanguage = rawLang.replace(/[^a-zA-Z0-9_+#.-]/g, '');
        inCodeBlock = true;
        codeLines = [];
      }
      continue;
    }

    if (inCodeBlock) {
      codeLines.push(line);
    } else {
      markdownLines.push(line);
    }
  }

  if (inCodeBlock) {
    segments.push({
      kind: 'code',
      language: codeLanguage,
      code: codeLines.join('\n'),
    });
  } else {
    flushMarkdown();
  }

  return segments;
}

async function copyCodeToClipboard(text: string): Promise<boolean> {
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to execCommand fallback
    }
  }
  if (typeof document !== 'undefined') {
    const el = document.createElement('textarea');
    el.value = text;
    el.setAttribute('readonly', '');
    el.style.position = 'fixed';
    el.style.opacity = '0';
    document.body.appendChild(el);
    el.select();
    try {
      return document.execCommand('copy');
    } catch {
      return false;
    } finally {
      document.body.removeChild(el);
    }
  }
  return false;
}

function InteractiveCodeBlock({
  language,
  code,
}: {
  language: string;
  code: string;
}): ReactElement {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
      }
    };
  }, []);

  const handleCopy = (): void => {
    void copyCodeToClipboard(code).then((ok) => {
      if (!ok) return;
      setCopied(true);
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
      }
      timerRef.current = window.setTimeout(() => {
        setCopied(false);
        timerRef.current = null;
      }, 1800);
    });
  };

  return (
    <div
      data-testid="markdown-code-block"
      className="my-2 overflow-hidden rounded-lg border border-border/80 bg-background/80"
    >
      <div className="flex items-center justify-between gap-2 border-b border-border/60 bg-raised/80 px-2.5 py-1 text-[0.625rem]">
        <span
          data-testid="code-block-language"
          className="font-mono uppercase tracking-wider text-muted"
        >
          {language}
        </span>
        <button
          type="button"
          data-testid="code-block-copy-btn"
          aria-label={copied ? 'Copied!' : 'Copy code'}
          onClick={handleCopy}
          className="inline-flex cursor-pointer items-center gap-1 rounded px-1.5 py-0.5 text-[0.625rem] font-medium text-muted transition-colors hover:bg-card hover:text-foreground focus:outline-none focus-visible:ring-1 focus-visible:ring-primary"
        >
          {copied ? (
            <>
              <Check size={11} className="text-success" aria-hidden="true" />
              <span>Copied!</span>
            </>
          ) : (
            <>
              <Copy size={11} aria-hidden="true" />
              <span>Copy</span>
            </>
          )}
        </button>
      </div>
      <pre className="select-text overflow-x-auto p-2.5 text-[0.75rem] leading-relaxed">
        <code className="select-text font-mono">{code}</code>
      </pre>
    </div>
  );
}

export function SafeMarkdown({ source, className }: SafeMarkdownProps): ReactElement {
  const isTruncated = source.length > MAX_SOURCE_LENGTH;
  const processedSource = isTruncated ? source.slice(0, MAX_SOURCE_LENGTH) : source;
  const segments = splitMarkdownSegments(processedSource);

  return (
    <div className={`select-text ${className ?? ''}`.trim()}>
      {segments.map((segment, index) => {
        if (segment.kind === 'code') {
          return (
            <InteractiveCodeBlock
              key={`code-${index}`}
              language={segment.language}
              code={segment.code}
            />
          );
        }
        const rawHtml = renderMarkdownSubset(segment.content);
        const sanitizedHtml = purifier.sanitize(rawHtml, {
          ALLOWED_TAGS,
          ALLOWED_ATTR,
          ALLOW_DATA_ATTR: false,
        });
        return (
          <div
            key={`md-${index}`}
            className="select-text"
            dangerouslySetInnerHTML={{ __html: sanitizedHtml }}
          />
        );
      })}
      {isTruncated && (
        <div
          role="status"
          className="mt-2 rounded border border-[var(--color-warning)] bg-[var(--color-surface)] p-2 text-xs text-[var(--color-warning)]"
        >
          [Content truncated: exceeds 200,000 characters]
        </div>
      )}
    </div>
  );
}
