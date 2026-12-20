import { Search, X } from 'lucide-react';
import React, {
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from 'react';
import type { ReactElement, ReactNode } from 'react';

/* ==========================================================================
   MODAL COMPONENT
   ========================================================================== */

export interface ModalProps {
  open: boolean;
  title: string;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  size?: 'sm' | 'md' | 'lg' | 'xl';
}

const MODAL_SIZES: Record<NonNullable<ModalProps['size']>, string> = {
  sm: 'max-w-md w-full',
  md: 'max-w-lg w-full',
  lg: 'max-w-4xl w-[90vw] max-h-[85vh]',
  xl: 'max-w-[920px] w-[85vw] max-h-[78vh] rounded-2xl',
};

export function Modal({
  open,
  title,
  onClose,
  children,
  footer,
  size = 'md',
}: ModalProps): ReactElement | null {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const titleId = useId();

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    if (open) {
      openerRef.current = document.activeElement as HTMLElement | null;

      if (typeof dialog.showModal === 'function') {
        try {
          dialog.showModal();
        } catch {
          dialog.setAttribute('open', '');
        }
      } else {
        dialog.setAttribute('open', '');
      }

      // Lock body scroll while open
      const originalOverflow = document.body.style.overflow;
      document.body.style.overflow = 'hidden';

      // Move focus into dialog
      dialog.focus();

      return () => {
        document.body.style.overflow = originalOverflow;
        if (typeof dialog.close === 'function') {
          try {
            dialog.close();
          } catch {
            dialog.removeAttribute('open');
          }
        } else {
          dialog.removeAttribute('open');
        }
        openerRef.current?.focus();
      };
    }

    if (typeof dialog.close === 'function') {
      try {
        dialog.close();
      } catch {
        dialog.removeAttribute('open');
      }
    } else {
      dialog.removeAttribute('open');
    }
    openerRef.current?.focus();
    return undefined;
  }, [open]);

  const handleDialogClick = (e: React.MouseEvent<HTMLDialogElement>): void => {
    // Backdrop click: dialog element itself is clicked outside the content box
    if (e.target === dialogRef.current) {
      onClose();
    }
  };

  return (
    // eslint-disable-next-line jsx-a11y/no-noninteractive-element-interactions
    <dialog
      ref={dialogRef}
      aria-labelledby={titleId}
      onClick={handleDialogClick}
      onKeyDown={(e) => {
        if (e.key === 'Escape') {
          e.preventDefault();
          onClose();
        }
      }}
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
      className={`studio-modal m-auto open:flex flex-col max-h-[88vh] rounded-2xl border border-[var(--color-border)] bg-[var(--color-surface)] p-0 text-[var(--color-fg)] shadow-2xl backdrop:bg-black/50 backdrop:backdrop-blur-sm focus:outline-none ${MODAL_SIZES[size]}`}
    >
      <div className="flex min-h-0 flex-1 flex-col p-6">
        <div className="flex shrink-0 items-center justify-between border-b border-[var(--color-border)] pb-3">
          <h2 id={titleId} className="text-lg font-semibold text-[var(--color-fg)]">
            {title}
          </h2>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close dialog"
            className="cursor-pointer rounded p-1 text-[var(--color-fg-muted)] hover:bg-[var(--color-surface-hover)] hover:text-[var(--color-fg)] focus:outline-none focus-visible:outline-2 focus-visible:outline-[var(--color-accent)]"
          >
            <X size={17} />
          </button>
        </div>

        <div className="py-4 flex-1 min-h-0 overflow-y-auto">{children}</div>

        {footer && (
          <div className="flex shrink-0 items-center justify-end gap-3 border-t border-[var(--color-border)] pt-4">
            {footer}
          </div>
        )}
      </div>
    </dialog>
  );
}

/* ==========================================================================
   TABS COMPONENT
   ========================================================================== */

export interface TabItem {
  id: string;
  label: string;
  icon?: ReactNode;
  badge?: string | number;
}

export interface TabsProps {
  tabs: TabItem[];
  activeId: string;
  onChange: (id: string) => void;
  children: ReactNode;
  className?: string;
}

export function Tabs({
  tabs,
  activeId,
  onChange,
  children,
  className,
}: TabsProps): ReactElement {
  const tabRefs = useRef<(HTMLButtonElement | null)[]>([]);

  const handleKeyDown = (
    e: React.KeyboardEvent<HTMLButtonElement>,
    index: number
  ): void => {
    const count = tabs.length;
    if (count === 0) return;

    let targetIndex: number | null = null;

    if (e.key === 'ArrowRight') {
      e.preventDefault();
      targetIndex = (index + 1) % count;
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault();
      targetIndex = (index - 1 + count) % count;
    } else if (e.key === 'Home') {
      e.preventDefault();
      targetIndex = 0;
    } else if (e.key === 'End') {
      e.preventDefault();
      targetIndex = count - 1;
    } else if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      const selectedTab = tabs[index];
      if (selectedTab) {
        onChange(selectedTab.id);
      }
      return;
    }

    if (targetIndex !== null) {
      tabRefs.current[targetIndex]?.focus();
    }
  };

  return (
    <div className={`space-y-4 ${className ?? ''}`.trim()}>
      <div
        role="tablist"
        aria-orientation="horizontal"
        className="workspace-tabs flex border-b border-[var(--color-border)] gap-2"
      >
        {tabs.map((tab, idx) => {
          const isActive = tab.id === activeId;
          return (
            <button
              key={tab.id}
              ref={(el) => {
                tabRefs.current[idx] = el;
              }}
              role="tab"
              id={`tab-${tab.id}`}
              type="button"
              aria-selected={isActive}
              aria-controls={`tabpanel-${tab.id}`}
              tabIndex={isActive ? 0 : -1}
              onClick={() => onChange(tab.id)}
              onKeyDown={(e) => handleKeyDown(e, idx)}
              className={`flex items-center gap-2 border-b-2 px-3.5 py-2 text-sm font-medium motion-safe:transition-colors cursor-pointer focus:outline-none focus-visible:outline-2 focus-visible:outline-[var(--color-accent)] ${
                isActive
                  ? 'border-[var(--color-accent)] text-foreground'
                  : 'border-transparent text-[var(--color-fg-muted)] hover:border-[var(--color-border)] hover:text-[var(--color-fg)]'
              }`}
            >
              {tab.icon && (
                <span aria-hidden="true" className="shrink-0">
                  {tab.icon}
                </span>
              )}
              <span>{tab.label}</span>
              {tab.badge !== undefined && (
                <span className="rounded-full bg-[var(--color-surface-hover)] px-1.5 py-0.5 text-xs text-[var(--color-fg-muted)]">
                  {tab.badge}
                </span>
              )}
            </button>
          );
        })}
      </div>

      <div
        role="tabpanel"
        id={`tabpanel-${activeId}`}
        aria-labelledby={`tab-${activeId}`}
        tabIndex={0}
        className="focus:outline-none focus-visible:outline-2 focus-visible:outline-[var(--color-accent)]"
      >
        {children}
      </div>
    </div>
  );
}

/* ==========================================================================
   TABLE COMPONENT
   ========================================================================== */

export interface Column<T> {
  key: string;
  header: string;
  render: (row: T) => ReactNode;
  width?: string;
}

export interface TableProps<T> {
  columns: Column<T>[];
  rows: readonly T[];
  rowKey: (row: T) => string;
  onRowClick?: (row: T) => void;
  empty: ReactNode;
  caption: string;
  className?: string;
}

export function Table<T>({
  columns,
  rows,
  rowKey,
  onRowClick,
  empty,
  caption,
  className,
}: TableProps<T>): ReactElement {
  const isInteractive = typeof onRowClick === 'function';

  return (
    <div
      className={`overflow-x-auto rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)] ${className ?? ''}`.trim()}
    >
      <table className="studio-table w-full border-collapse text-left text-sm text-[var(--color-fg)]">
        <caption className="sr-only">{caption}</caption>
        <thead className="sticky top-0 z-10 border-b border-[var(--color-border)] bg-[var(--color-surface)] font-semibold text-[var(--color-fg-muted)]">
          <tr>
            {columns.map((col) => (
              <th
                key={col.key}
                scope="col"
                style={col.width ? { width: col.width } : undefined}
                className="px-4 py-3"
              >
                {col.header}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-y divide-[var(--color-border)]">
          {rows.length === 0 ? (
            <tr>
              <td
                colSpan={columns.length}
                className="p-8 text-center text-[var(--color-fg-muted)]"
              >
                {empty}
              </td>
            </tr>
          ) : (
            rows.map((row) => {
              const key = rowKey(row);
              return (
                <tr
                  key={key}
                  tabIndex={isInteractive ? 0 : undefined}
                  role={isInteractive ? 'button' : undefined}
                  onClick={isInteractive ? () => onRowClick(row) : undefined}
                  onKeyDown={
                    isInteractive
                      ? (e) => {
                          if (e.key === 'Enter' || e.key === ' ') {
                            e.preventDefault();
                            onRowClick(row);
                          }
                        }
                      : undefined
                  }
                  className={
                    isInteractive
                      ? 'cursor-pointer transition-colors hover:bg-[var(--color-surface-hover)] focus:outline-none focus-visible:outline-2 focus-visible:outline-[var(--color-accent)]'
                      : undefined
                  }
                >
                  {columns.map((col) => (
                    <td key={col.key} className="px-4 py-3">
                      {col.render(row)}
                    </td>
                  ))}
                </tr>
              );
            })
          )}
        </tbody>
      </table>
    </div>
  );
}

/* ==========================================================================
   COMMAND PALETTE COMPONENT
   ========================================================================== */

export interface CommandItem {
  id: string;
  title: string;
  hint?: string;
  run: () => void;
  keywords?: string[];
}

export interface CommandPaletteProps {
  commands: CommandItem[];
}

function isSubsequence(pattern: string, text: string): boolean {
  const p = pattern.toLowerCase();
  const t = text.toLowerCase();
  if (!p) return true;
  if (p.length > t.length) return false;
  let pIdx = 0;
  let tIdx = 0;
  while (pIdx < p.length && tIdx < t.length) {
    if (p[pIdx] === t[tIdx]) {
      pIdx++;
    }
    tIdx++;
  }
  return pIdx === p.length;
}

export function CommandPalette({
  commands,
}: CommandPaletteProps): ReactElement | null {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [activeIndex, setActiveIndex] = useState(0);

  const openerRef = useRef<HTMLElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const dialogRef = useRef<HTMLDialogElement | null>(null);

  // Global Ctrl+K / Cmd+K key listener
  useEffect(() => {
    const handleGlobalKeyDown = (e: KeyboardEvent): void => {
      if ((e.ctrlKey || e.metaKey) && (e.key === 'k' || e.key === 'K')) {
        e.preventDefault();
        setOpen((prev) => {
          const next = !prev;
          if (next) {
            setQuery('');
            setActiveIndex(0);
          }
          return next;
        });
      }
    };
    window.addEventListener('keydown', handleGlobalKeyDown);
    return () => {
      window.removeEventListener('keydown', handleGlobalKeyDown);
    };
  }, []);

  // Filter commands by subsequence match over title and keywords
  const filteredCommands = useMemo(() => {
    const trimmed = query.trim();
    if (!trimmed) return commands;
    return commands.filter((cmd) => {
      const combined = `${cmd.title} ${(cmd.keywords ?? []).join(' ')}`;
      return isSubsequence(trimmed, combined);
    });
  }, [commands, query]);

  // Handle open / close lifecycle and focus preservation
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    if (open) {
      openerRef.current = document.activeElement as HTMLElement | null;

      if (typeof dialog.showModal === 'function') {
        try {
          dialog.showModal();
        } catch {
          dialog.setAttribute('open', '');
        }
      } else {
        dialog.setAttribute('open', '');
      }

      // Focus input
      setTimeout(() => {
        inputRef.current?.focus();
      }, 0);

      return () => {
        if (typeof dialog.close === 'function') {
          try {
            dialog.close();
          } catch {
            dialog.removeAttribute('open');
          }
        } else {
          dialog.removeAttribute('open');
        }
        openerRef.current?.focus();
      };
    }

    if (typeof dialog.close === 'function') {
      try {
        dialog.close();
      } catch {
        dialog.removeAttribute('open');
      }
    } else {
      dialog.removeAttribute('open');
    }
    openerRef.current?.focus();
    return undefined;
  }, [open]);

  const handleQueryChange = (e: React.ChangeEvent<HTMLInputElement>): void => {
    setQuery(e.target.value);
    setActiveIndex(0);
  };

  const handleInputKeyDown = (
    e: React.KeyboardEvent<HTMLInputElement>
  ): void => {
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (filteredCommands.length > 0) {
        setActiveIndex((prev) => (prev + 1) % filteredCommands.length);
      }
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (filteredCommands.length > 0) {
        setActiveIndex(
          (prev) => (prev - 1 + filteredCommands.length) % filteredCommands.length
        );
      }
    } else if (e.key === 'Enter') {
      e.preventDefault();
      const selected = filteredCommands[activeIndex];
      if (selected) {
        setOpen(false);
        selected.run();
      }
    } else if (e.key === 'Escape') {
      e.preventDefault();
      setOpen(false);
    }
  };

  const handleSelectCommand = (cmd: CommandItem): void => {
    setOpen(false);
    cmd.run();
  };

  const activeOptionId =
    filteredCommands[activeIndex] !== undefined
      ? `command-opt-${filteredCommands[activeIndex]?.id}`
      : undefined;

  return (
    // eslint-disable-next-line jsx-a11y/no-noninteractive-element-interactions
    <dialog
      ref={dialogRef}
      aria-label="Command palette"
      onClick={(e) => {
        if (e.target === dialogRef.current) {
          setOpen(false);
        }
      }}
      onKeyDown={(e) => {
        if (e.key === 'Escape') {
          e.preventDefault();
          setOpen(false);
        }
      }}
      onCancel={(e) => {
        e.preventDefault();
        setOpen(false);
      }}
      className="w-full max-w-xl rounded-xl border border-[var(--color-border)] bg-[var(--color-surface)] p-0 text-[var(--color-fg)] shadow-2xl backdrop:bg-black/65 focus:outline-none"
    >
      <div className="flex items-center border-b border-[var(--color-border)] px-4 py-3">
        <span className="mr-3 text-lg text-[var(--color-fg-muted)]" aria-hidden="true">
          <Search size={16} />
        </span>
        <input
          ref={inputRef}
          type="text"
          role="combobox"
          aria-expanded={open}
          aria-autocomplete="list"
          aria-controls="command-listbox"
          aria-activedescendant={activeOptionId}
          value={query}
          onChange={handleQueryChange}
          onKeyDown={handleInputKeyDown}
          placeholder="Type a command or search..."
          className="w-full bg-transparent text-sm text-[var(--color-fg)] placeholder-[var(--color-fg-muted)] focus:outline-none"
        />
        <span className="rounded border border-[var(--color-border)] px-1.5 py-0.5 text-xs text-[var(--color-fg-muted)]">
          ESC
        </span>
      </div>

      <div
        id="command-listbox"
        role="listbox"
        className="max-h-72 overflow-y-auto p-2"
      >
        {filteredCommands.length === 0 ? (
          <div
            role="status"
            className="p-6 text-center text-sm text-[var(--color-fg-muted)]"
          >
            No matching command
          </div>
        ) : (
          filteredCommands.map((cmd, idx) => {
            const isSelected = idx === activeIndex;
            return (
              <div
                key={cmd.id}
                id={`command-opt-${cmd.id}`}
                role="option"
                tabIndex={-1}
                aria-selected={isSelected}
                onClick={() => handleSelectCommand(cmd)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    handleSelectCommand(cmd);
                  }
                }}
                className={`flex cursor-pointer items-center justify-between rounded-md px-3 py-2 text-sm transition-colors ${
                  isSelected
                    ? 'bg-primary/15 text-foreground'
                    : 'text-[var(--color-fg)] hover:bg-[var(--color-surface-hover)]'
                }`}
              >
                <span className="font-medium">{cmd.title}</span>
                {cmd.hint && (
                  <span
                    className={`text-xs ${
                      isSelected
                        ? 'text-muted'
                        : 'text-[var(--color-fg-muted)]'
                    }`}
                  >
                    {cmd.hint}
                  </span>
                )}
              </div>
            );
          })
        )}
      </div>
    </dialog>
  );
}
