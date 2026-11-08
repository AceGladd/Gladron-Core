import type { ReactElement } from 'react';
import createDOMPurify from 'dompurify';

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

// Initialize purifier supporting browser, jsdom, and node environments
const purifier =
  typeof createDOMPurify.sanitize === 'function'
    ? createDOMPurify
    : createDOMPurify(
        typeof window !== 'undefined'
          ? (window as unknown as Parameters<typeof createDOMPurify>[0])
          : undefined
      );

// Setup DOMPurify hook to force security policies on links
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
    } else if (isRelative) {
      // Relative links allowed as-is
    } else {
      // Disallow javascript:, data:, and all other dangerous or non-http protocols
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

export function SafeMarkdown({ source, className }: SafeMarkdownProps): ReactElement {
  const isTruncated = source.length > MAX_SOURCE_LENGTH;
  const processedSource = isTruncated ? source.slice(0, MAX_SOURCE_LENGTH) : source;

  const rawHtml = renderMarkdownSubset(processedSource);
  const sanitizedHtml = purifier.sanitize(rawHtml, {
    ALLOWED_TAGS,
    ALLOWED_ATTR,
    ALLOW_DATA_ATTR: false,
  });

  return (
    <div className={className}>
      <div
        dangerouslySetInnerHTML={{ __html: sanitizedHtml }}
      />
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
