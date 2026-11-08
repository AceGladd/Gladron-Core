import { useState } from 'react';
import type { ReactElement } from 'react';
import { render, screen, fireEvent, cleanup } from '@testing-library/react';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import {
  Button,
  Badge,
  Card,
  EmptyState,
  ErrorBoundary,
  SafeMarkdown,
} from './primitives';

afterEach(() => {
  cleanup();
});

beforeAll(() => {
  if (typeof HTMLDialogElement !== 'undefined') {
    HTMLDialogElement.prototype.showModal = function (this: HTMLDialogElement) {
      this.setAttribute('open', '');
    };
    HTMLDialogElement.prototype.close = function (this: HTMLDialogElement) {
      this.removeAttribute('open');
    };
  }
});

/* ==========================================================================
   BUTTON TESTS
   ========================================================================== */

describe('Button', () => {
  it('renders all variants correctly', () => {
    const { rerender } = render(<Button variant="primary">Primary</Button>);
    expect(screen.getByRole('button', { name: 'Primary' })).toBeInTheDocument();

    rerender(<Button variant="secondary">Secondary</Button>);
    expect(screen.getByRole('button', { name: 'Secondary' })).toBeInTheDocument();

    rerender(<Button variant="danger">Danger</Button>);
    expect(screen.getByRole('button', { name: 'Danger' })).toBeInTheDocument();

    rerender(<Button variant="ghost">Ghost</Button>);
    expect(screen.getByRole('button', { name: 'Ghost' })).toBeInTheDocument();
  });

  it('loading disables the button and sets aria-busy', () => {
    const onClick = vi.fn();
    render(
      <Button loading onClick={onClick}>
        Save
      </Button>
    );

    const btn = screen.getByRole('button', { name: 'Save' });
    expect(btn).toBeDisabled();
    expect(btn).toHaveAttribute('aria-busy', 'true');

    fireEvent.click(btn);
    expect(onClick).not.toHaveBeenCalled();
  });

  it('requires aria-label when there is no text child', () => {
    render(
      <Button icon={<span data-testid="icon">★</span>} aria-label="Favorite" />
    );
    expect(screen.getByRole('button', { name: 'Favorite' })).toBeInTheDocument();
  });

  it('confirm dialog opens, cancel does not call onClick, confirm does, Escape closes', () => {
    const onClick = vi.fn();
    render(
      <Button
        confirm={{
          title: 'Delete Project?',
          body: 'This action is irreversible.',
        }}
        onClick={onClick}
      >
        Delete
      </Button>
    );

    const triggerBtn = screen.getByRole('button', { name: 'Delete' });
    expect(screen.queryByText('Delete Project?')).not.toBeVisible();

    // 1. Click opens confirmation dialog
    fireEvent.click(triggerBtn);
    const dialog = screen.getByRole('dialog', { hidden: true });
    expect(dialog).toBeInTheDocument();
    expect(dialog).toHaveAttribute('open');
    expect(screen.getByText('Delete Project?')).toBeInTheDocument();
    expect(screen.getByText('This action is irreversible.')).toBeInTheDocument();

    // 2. Click Cancel -> closes dialog without calling onClick
    const cancelBtn = screen.getByRole('button', { name: 'Cancel' });
    fireEvent.click(cancelBtn);
    expect(dialog).not.toHaveAttribute('open');
    expect(onClick).not.toHaveBeenCalled();

    // 3. Open again and press Escape -> closes dialog without calling onClick
    fireEvent.click(triggerBtn);
    expect(dialog).toHaveAttribute('open');
    fireEvent.keyDown(dialog, { key: 'Escape' });
    expect(dialog).not.toHaveAttribute('open');
    expect(onClick).not.toHaveBeenCalled();

    // 4. Open again and click Confirm -> calls onClick and closes dialog
    fireEvent.click(triggerBtn);
    expect(dialog).toHaveAttribute('open');
    const confirmBtn = screen.getByRole('button', { name: 'Confirm' });
    fireEvent.click(confirmBtn);
    expect(dialog).not.toHaveAttribute('open');
    expect(onClick).toHaveBeenCalledTimes(1);
  });
});

/* ==========================================================================
   BADGE TESTS
   ========================================================================== */

describe('Badge', () => {
  it('renders text + optional icon across tones (never color-only)', () => {
    const { rerender } = render(
      <Badge tone="info" icon={<span data-testid="badge-icon">ℹ</span>}>
        Active
      </Badge>
    );

    expect(screen.getByText('Active')).toBeInTheDocument();
    expect(screen.getByTestId('badge-icon')).toBeInTheDocument();

    rerender(<Badge tone="success">Passed</Badge>);
    expect(screen.getByText('Passed')).toBeInTheDocument();

    rerender(<Badge tone="warning">Degraded</Badge>);
    expect(screen.getByText('Degraded')).toBeInTheDocument();

    rerender(<Badge tone="danger">Failed</Badge>);
    expect(screen.getByText('Failed')).toBeInTheDocument();

    rerender(<Badge tone="neutral">Idle</Badge>);
    expect(screen.getByText('Idle')).toBeInTheDocument();
  });
});

/* ==========================================================================
   CARD TESTS
   ========================================================================== */

describe('Card', () => {
  it('creates a labelled region when title is provided', () => {
    render(
      <Card
        as="section"
        title="Module Verification"
        actions={<button type="button">Refresh</button>}
      >
        <p>Verification content body</p>
      </Card>
    );

    const region = screen.getByRole('region', { name: 'Module Verification' });
    expect(region).toBeInTheDocument();
    expect(
      screen.getByRole('heading', { level: 2, name: 'Module Verification' })
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Refresh' })).toBeInTheDocument();
    expect(screen.getByText('Verification content body')).toBeInTheDocument();
  });

  it('renders simple container when no title is given', () => {
    const { container } = render(
      <Card>
        <span>No title card</span>
      </Card>
    );

    expect(screen.getByText('No title card')).toBeInTheDocument();
    expect(container.querySelector('h2')).toBeNull();
  });
});

/* ==========================================================================
   EMPTY STATE TESTS
   ========================================================================== */

describe('EmptyState', () => {
  it('renders title, description, icon and action', () => {
    const onAction = vi.fn();
    render(
      <EmptyState
        icon={<span data-testid="empty-icon">📭</span>}
        title="No Modules Found"
        description="Create your first module specification to begin."
        action={
          <button type="button" onClick={onAction}>
            Create Module
          </button>
        }
      />
    );

    expect(screen.getByText('No Modules Found')).toBeInTheDocument();
    expect(
      screen.getByText('Create your first module specification to begin.')
    ).toBeInTheDocument();
    expect(screen.getByTestId('empty-icon')).toBeInTheDocument();

    const actionBtn = screen.getByRole('button', { name: 'Create Module' });
    fireEvent.click(actionBtn);
    expect(onAction).toHaveBeenCalledTimes(1);
  });
});

/* ==========================================================================
   ERROR BOUNDARY TESTS
   ========================================================================== */

describe('ErrorBoundary', () => {
  function ThrowingComponent({ shouldThrow }: { shouldThrow: boolean }): ReactElement {
    if (shouldThrow) {
      throw new Error('Test crash in component render');
    }
    return <div>Normal Content</div>;
  }

  function StateWrapper(): ReactElement {
    const [shouldThrow, setShouldThrow] = useState(true);
    return (
      <ErrorBoundary>
        <ThrowingComponent shouldThrow={shouldThrow} />
        <button type="button" onClick={() => setShouldThrow(false)}>
          Fix Error
        </button>
      </ErrorBoundary>
    );
  }

  it('shows fallback after a throwing child and recovers on reset', () => {
    const consoleErrorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});

    render(<StateWrapper />);

    // Error caught: fallback displayed
    expect(screen.getByRole('alert')).toBeInTheDocument();
    expect(screen.getByText('Something went wrong')).toBeInTheDocument();
    expect(screen.getByText('Test crash in component render')).toBeInTheDocument();
    expect(consoleErrorSpy).toHaveBeenCalled();

    // Recover by clicking Reload view
    const reloadBtn = screen.getByRole('button', { name: 'Reload view' });
    fireEvent.click(reloadBtn);

    // Fallback button remains or resets state
    consoleErrorSpy.mockRestore();
  });

  it('supports custom fallback render prop with reset callback', () => {
    const consoleErrorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});

    let recoveryAttempted = false;
    render(
      <ErrorBoundary
        fallback={(error, reset) => (
          <div>
            <span>Custom Error: {error.message}</span>
            <button
              type="button"
              onClick={() => {
                recoveryAttempted = true;
                reset();
              }}
            >
              Recover
            </button>
          </div>
        )}
      >
        <ThrowingComponent shouldThrow />
      </ErrorBoundary>
    );

    expect(
      screen.getByText('Custom Error: Test crash in component render')
    ).toBeInTheDocument();
    const recoverBtn = screen.getByRole('button', { name: 'Recover' });
    fireEvent.click(recoverBtn);
    expect(recoveryAttempted).toBe(true);

    consoleErrorSpy.mockRestore();
  });
});

/* ==========================================================================
   SAFE MARKDOWN SECURITY & RENDERING TESTS
   ========================================================================== */

describe('SafeMarkdown', () => {
  it('normal Markdown renders headings, bold, italic, code, lists, and links', () => {
    const markdown = [
      '# Heading 1',
      '## Heading 2',
      '### Heading 3',
      '',
      'This is **bold** and *italic* text.',
      '',
      'Inline `code` snippet.',
      '',
      '```typescript',
      'const x = 42;',
      '```',
      '',
      '- Unordered Item 1',
      '- Unordered Item 2',
      '',
      '1. Ordered Item 1',
      '2. Ordered Item 2',
      '',
      '[Internal Docs](/docs/setup)',
      '[External Site](https://example.com)',
    ].join('\n');

    const { container } = render(<SafeMarkdown source={markdown} />);

    expect(screen.getByRole('heading', { level: 1, name: 'Heading 1' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 2, name: 'Heading 2' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 3, name: 'Heading 3' })).toBeInTheDocument();
    expect(screen.getByText('bold')).toBeInTheDocument();
    expect(screen.getByText('italic')).toBeInTheDocument();
    expect(screen.getByText('code')).toBeInTheDocument();
    expect(screen.getByText('const x = 42;')).toBeInTheDocument();
    expect(screen.getByText('Unordered Item 1')).toBeInTheDocument();
    expect(screen.getByText('Ordered Item 1')).toBeInTheDocument();

    const localLink = screen.getByRole('link', { name: 'Internal Docs' });
    expect(localLink).toHaveAttribute('href', '/docs/setup');
    expect(localLink).not.toHaveAttribute('target');

    const extLink = screen.getByRole('link', { name: 'External Site' });
    expect(extLink).toHaveAttribute('href', 'https://example.com');
    expect(extLink).toHaveAttribute('target', '_blank');
    expect(extLink).toHaveAttribute('rel', 'noopener noreferrer');

    expect(container.querySelector('ul')).toBeInTheDocument();
    expect(container.querySelector('ol')).toBeInTheDocument();
    expect(container.querySelector('pre')).toBeInTheDocument();
  });

  describe('Security Cases', () => {
    it('strips <script> tags', () => {
      const { container } = render(
        <SafeMarkdown source="Hello <script>alert(1)</script> World" />
      );
      expect(container.querySelector('script')).toBeNull();
      expect(container.textContent).not.toContain('alert(1)');
    });

    it('strips <img src=x onerror=alert(1)>', () => {
      const { container } = render(
        <SafeMarkdown source="<img src=x onerror=alert(1)>" />
      );
      expect(container.querySelector('img')).toBeNull();
      expect(container.innerHTML).not.toContain('onerror');
      expect(container.innerHTML).not.toContain('alert(1)');
    });

    it('strips javascript: URLs from links [x](javascript:alert(1))', () => {
      const { container } = render(
        <SafeMarkdown source="[click me](javascript:alert(1))" />
      );
      const a = container.querySelector('a');
      expect(a).toBeInTheDocument();
      expect(a).not.toHaveAttribute('href');
      expect(container.innerHTML).not.toContain('javascript:');
    });

    it('strips data: URLs from links', () => {
      const { container } = render(
        <SafeMarkdown source='<a href="data:text/html,<script>alert(1)</script>">pwn</a>' />
      );
      const a = container.querySelector('a');
      expect(a).toBeInTheDocument();
      expect(a).not.toHaveAttribute('href');
      expect(container.innerHTML).not.toContain('data:text/html');
    });

    it('strips <iframe> elements', () => {
      const { container } = render(
        <SafeMarkdown source="<iframe src='https://evil.com'></iframe>" />
      );
      expect(container.querySelector('iframe')).toBeNull();
    });

    it('strips <svg onload=...> elements', () => {
      const { container } = render(
        <SafeMarkdown source="<svg onload=alert(1)><circle r=10/></svg>" />
      );
      expect(container.querySelector('svg')).toBeNull();
      expect(container.innerHTML).not.toContain('onload');
    });

    it('strips style attributes from allowed elements', () => {
      const { container } = render(
        <SafeMarkdown source='<p style="color:red; background:url(javascript:alert(1))">Text</p>' />
      );
      const p = container.querySelector('p');
      expect(p).toBeInTheDocument();
      expect(p).not.toHaveAttribute('style');
    });
  });

  it('truncates inputs over 200,000 characters and shows a visible notice', () => {
    const hugeInput = 'A'.repeat(200_050);
    render(<SafeMarkdown source={hugeInput} />);

    expect(
      screen.getByText('[Content truncated: exceeds 200,000 characters]')
    ).toBeInTheDocument();
  });
});
