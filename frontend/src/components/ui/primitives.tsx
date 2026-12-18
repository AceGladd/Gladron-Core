import React, { useId, useRef, useState } from 'react';
import type { ReactElement, ReactNode } from 'react';
import { logUiEvent } from '../../api/uiLogger';

export { SafeMarkdown } from '../SafeMarkdown';
export type { SafeMarkdownProps } from '../SafeMarkdown';

/* ==========================================================================
   BUTTON COMPONENT
   ========================================================================== */

export interface ButtonProps
  extends React.ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: 'primary' | 'secondary' | 'danger' | 'ghost';
  size?: 'sm' | 'md';
  loading?: boolean;
  icon?: ReactNode;
  confirm?: { title: string; body: string } | undefined;
  onClick?: () => void;
  disabled?: boolean;
  children?: ReactNode;
  type?: 'button' | 'submit';
}

const BUTTON_VARIANTS: Record<NonNullable<ButtonProps['variant']>, string> = {
  primary:
    'bg-[var(--color-accent)] text-[var(--color-bg)] hover:opacity-90 font-medium shadow-sm',
  secondary:
    'bg-[var(--color-surface)] text-[var(--color-fg)] border border-[var(--color-border)] hover:bg-[var(--color-surface-hover)]',
  danger:
    'bg-[var(--color-danger)] text-white hover:opacity-90 font-medium shadow-sm',
  ghost:
    'bg-transparent text-[var(--color-fg)] hover:bg-[var(--color-surface-hover)]',
};

const BUTTON_SIZES: Record<NonNullable<ButtonProps['size']>, string> = {
  sm: 'px-2.5 py-1 text-xs gap-1.5 rounded',
  md: 'px-3.5 py-2 text-sm gap-2 rounded-md',
};

export function Button({
  variant = 'primary',
  size = 'md',
  loading = false,
  icon,
  confirm,
  onClick,
  disabled = false,
  children,
  type = 'button',
  className,
  ...rest
}: ButtonProps): ReactElement {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const [, setDialogActive] = useState(false);

  const hasTextChild =
    typeof children === 'string'
      ? children.trim().length > 0
      : typeof children === 'number';

  const ariaLabel =
    rest['aria-label'] ??
    (!hasTextChild
      ? typeof confirm?.title === 'string' && confirm.title.trim()
        ? confirm.title
        : 'button'
      : undefined);

  const openDialog = (): void => {
    setDialogActive(true);
    const dialog = dialogRef.current;
    if (dialog) {
      if (typeof dialog.showModal === 'function') {
        try {
          dialog.showModal();
        } catch {
          dialog.setAttribute('open', '');
        }
      } else {
        dialog.setAttribute('open', '');
      }
    }
  };

  const closeDialog = (): void => {
    setDialogActive(false);
    const dialog = dialogRef.current;
    if (dialog) {
      if (typeof dialog.close === 'function') {
        try {
          dialog.close();
        } catch {
          dialog.removeAttribute('open');
        }
      } else {
        dialog.removeAttribute('open');
      }
    }
  };

  const handleClick = (e: React.MouseEvent<HTMLButtonElement>): void => {
    if (disabled || loading) {
      e.preventDefault();
      return;
    }
    if (confirm) {
      e.preventDefault();
      openDialog();
      return;
    }
    onClick?.();
  };

  const handleConfirm = (): void => {
    closeDialog();
    onClick?.();
  };

  const handleCancel = (): void => {
    closeDialog();
  };

  const isActuallyDisabled = disabled || loading;

  return (
    <>
      <button
        type={type}
        disabled={isActuallyDisabled}
        aria-busy={loading ? 'true' : undefined}
        aria-label={ariaLabel}
        onClick={handleClick}
        className={`inline-flex items-center justify-center font-medium transition-colors cursor-pointer select-none focus:outline-none focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--color-accent)] disabled:opacity-50 disabled:cursor-not-allowed disabled:pointer-events-none ${BUTTON_VARIANTS[variant]} ${BUTTON_SIZES[size]} ${className ?? ''}`.trim()}
        {...rest}
      >
        {loading ? (
          <span
            className="inline-block h-3.5 w-3.5 animate-spin rounded-full border-2 border-current border-t-transparent"
            aria-hidden="true"
          />
        ) : (
          icon && <span aria-hidden="true" className="shrink-0">{icon}</span>
        )}
        {children}
      </button>

      {confirm && (
        <dialog
          ref={dialogRef}
          onKeyDown={(e) => {
            if (e.key === 'Escape') {
              e.preventDefault();
              closeDialog();
            }
          }}
          onCancel={(e) => {
            e.preventDefault();
            closeDialog();
          }}
          className="rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)] p-6 text-[var(--color-fg)] shadow-2xl backdrop:bg-black/60 focus:outline-none"
        >
          <div className="space-y-4">
            <h3 className="text-base font-semibold text-[var(--color-fg)]">
              {confirm.title}
            </h3>
            <p className="text-sm text-[var(--color-fg-muted)]">
              {confirm.body}
            </p>
            <div className="flex justify-end gap-3 pt-2">
              <button
                type="button"
                onClick={handleCancel}
                className="cursor-pointer rounded border border-[var(--color-border)] bg-[var(--color-surface)] px-3 py-1.5 text-sm font-medium text-[var(--color-fg)] hover:bg-[var(--color-surface-hover)] focus:outline-none focus-visible:outline-2 focus-visible:outline-[var(--color-accent)]"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={handleConfirm}
                className="cursor-pointer rounded bg-[var(--color-accent)] px-3 py-1.5 text-sm font-medium text-[var(--color-bg)] hover:opacity-90 focus:outline-none focus-visible:outline-2 focus-visible:outline-[var(--color-accent)]"
              >
                Confirm
              </button>
            </div>
          </div>
        </dialog>
      )}
    </>
  );
}

/* ==========================================================================
   BADGE COMPONENT
   ========================================================================== */

export interface BadgeProps {
  tone?: 'neutral' | 'info' | 'success' | 'warning' | 'danger';
  icon?: ReactNode;
  children: ReactNode;
  className?: string;
}

const BADGE_TONES: Record<NonNullable<BadgeProps['tone']>, string> = {
  neutral:
    'bg-[var(--color-surface)] text-[var(--color-fg-muted)] border border-[var(--color-border)]',
  info:
    'bg-[var(--color-surface)] text-[var(--color-info)] border border-[var(--color-info)]/40',
  success:
    'bg-[var(--color-surface)] text-[var(--color-success)] border border-[var(--color-success)]/40',
  warning:
    'bg-[var(--color-surface)] text-[var(--color-warning)] border border-[var(--color-warning)]/40',
  danger:
    'bg-[var(--color-surface)] text-[var(--color-danger)] border border-[var(--color-danger)]/40',
};

export function Badge({
  tone = 'neutral',
  icon,
  children,
  className,
}: BadgeProps): ReactElement {
  return (
    <span
      className={`inline-flex items-center gap-1.5 px-2 py-0.5 text-xs font-medium rounded-full ${BADGE_TONES[tone]} ${className ?? ''}`.trim()}
    >
      {icon && (
        <span aria-hidden="true" className="shrink-0">
          {icon}
        </span>
      )}
      <span>{children}</span>
    </span>
  );
}

/* ==========================================================================
   CARD COMPONENT
   ========================================================================== */

export interface CardProps {
  title?: string;
  actions?: ReactNode;
  children: ReactNode;
  as?: 'section' | 'div';
  className?: string;
}

export function Card({
  title,
  actions,
  children,
  as = 'div',
  className,
}: CardProps): ReactElement {
  const Component = as;
  const headingId = useId();

  return (
    <Component
      aria-labelledby={title ? headingId : undefined}
      className={`rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)] p-5 text-[var(--color-fg)] shadow-sm ${className ?? ''}`.trim()}
    >
      {title && (
        <div className="mb-4 flex items-center justify-between border-b border-[var(--color-border)] pb-3">
          <h2
            id={headingId}
            className="text-base font-semibold text-[var(--color-fg)]"
          >
            {title}
          </h2>
          {actions && <div className="flex items-center gap-2">{actions}</div>}
        </div>
      )}
      <div>{children}</div>
    </Component>
  );
}

/* ==========================================================================
   EMPTY STATE COMPONENT
   ========================================================================== */

export interface EmptyStateProps {
  title: string;
  description?: string;
  action?: ReactNode;
  icon?: ReactNode;
  className?: string;
}

export function EmptyState({
  title,
  description,
  action,
  icon,
  className,
}: EmptyStateProps): ReactElement {
  return (
    <div
      role="region"
      aria-label={title}
      className={`flex flex-col items-center justify-center rounded-lg border border-dashed border-[var(--color-border)] bg-[var(--color-surface)]/30 p-8 text-center text-[var(--color-fg)] ${className ?? ''}`.trim()}
    >
      {icon && (
        <div className="mb-3 text-[var(--color-fg-muted)]" aria-hidden="true">
          {icon}
        </div>
      )}
      <h3 className="text-base font-semibold text-[var(--color-fg)]">
        {title}
      </h3>
      {description && (
        <p className="mt-1 max-w-sm text-sm text-[var(--color-fg-muted)]">
          {description}
        </p>
      )}
      {action && <div className="mt-4">{action}</div>}
    </div>
  );
}

/* ==========================================================================
   ERROR BOUNDARY COMPONENT
   ========================================================================== */

export interface ErrorBoundaryProps {
  fallback?: (error: Error, reset: () => void) => ReactNode;
  children: ReactNode;
}

export interface ErrorBoundaryState {
  hasError: boolean;
  error: Error | null;
}

export class ErrorBoundary extends React.Component<
  ErrorBoundaryProps,
  ErrorBoundaryState
> {
  override state: ErrorBoundaryState = {
    hasError: false,
    error: null,
  };

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { hasError: true, error };
  }

  override componentDidCatch(error: Error, errorInfo: React.ErrorInfo): void {
    // eslint-disable-next-line no-console
    console.error('ErrorBoundary caught unhandled error:', error, errorInfo);
    logUiEvent({
      category: 'ui.error',
      level: 'ERROR',
      component: 'ErrorBoundary',
      message: error.message || error.name || 'Component render error',
      detail: {
        kind: 'react.error_boundary',
        componentStack: (errorInfo.componentStack ?? '').trim().slice(0, 600),
      },
    });
  }

  reset = (): void => {
    this.setState({ hasError: false, error: null });
  };

  override render(): ReactNode {
    if (this.state.hasError && this.state.error) {
      if (typeof this.props.fallback === 'function') {
        return this.props.fallback(this.state.error, this.reset);
      }
      return (
        <div
          role="alert"
          className="rounded-lg border border-[var(--color-danger)] bg-[var(--color-surface)] p-6 text-[var(--color-fg)]"
        >
          <h2 className="text-base font-semibold text-[var(--color-danger)]">
            Something went wrong
          </h2>
          <p className="mt-2 text-sm text-[var(--color-fg-muted)]">
            {this.state.error.message}
          </p>
          <button
            type="button"
            onClick={this.reset}
            className="mt-4 cursor-pointer rounded bg-[var(--color-accent)] px-3.5 py-1.5 text-sm font-medium text-[var(--color-bg)] hover:opacity-90 focus:outline-none focus-visible:outline-2 focus-visible:outline-[var(--color-accent)]"
          >
            Reload view
          </button>
        </div>
      );
    }
    return this.props.children;
  }
}
