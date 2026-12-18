/**
 * Global desktop interaction lockdown:
 * - Suppresses native browser context menus app-wide without overriding component menus.
 * - Renders a minimal dark desktop context menu ONLY on editable inputs (Cut / Copy / Paste)
 *   or when non-empty text is selected (Copy); stays silent on empty chrome/background.
 * - Blocks accidental browser shortcuts (F5, Ctrl+R, Ctrl+Shift+R, F12, Ctrl+Shift+I/J,
 *   Ctrl+U, Ctrl+P, Alt+Left, Alt+Right) while preserving editor and app shortcuts.
 */

import { useEffect, useRef, useState, type ReactElement } from "react";
import { ClipboardPaste, Copy, Scissors } from "lucide-react";

const TEXT_INPUT_TYPES = new Set([
  "",
  "text",
  "search",
  "url",
  "tel",
  "email",
  "password",
  "number",
]);

type EditableElement = HTMLInputElement | HTMLTextAreaElement | HTMLElement;

interface DesktopMenuState {
  x: number;
  y: number;
  editable: EditableElement | null;
  readOnly: boolean;
  selectedText: string;
}

function resolveElement(target: EventTarget | null): HTMLElement | null {
  if (target === null) return null;
  if (target instanceof HTMLElement) return target;
  if (target instanceof Node && target.parentElement instanceof HTMLElement) {
    return target.parentElement;
  }
  return null;
}

function isTextInputElement(el: HTMLElement): el is HTMLInputElement | HTMLTextAreaElement {
  if (el instanceof HTMLTextAreaElement) return true;
  if (el instanceof HTMLInputElement) {
    return TEXT_INPUT_TYPES.has((el.type || "").toLowerCase());
  }
  return false;
}

function resolveEditableElement(target: EventTarget | null): {
  element: EditableElement;
  readOnly: boolean;
} | null {
  const el = resolveElement(target);
  if (!el) return null;

  if (isTextInputElement(el)) {
    if (el.disabled) return null;
    return { element: el, readOnly: el.readOnly };
  }

  const editableAncestor = el.closest<HTMLElement>('[contenteditable]:not([contenteditable="false"])');
  if (editableAncestor && (editableAncestor.isContentEditable || editableAncestor.getAttribute("contenteditable") !== "false")) {
    return { element: editableAncestor, readOnly: false };
  }

  return null;
}

export function isEditableTarget(target: EventTarget | null): boolean {
  return resolveEditableElement(target) !== null;
}

function getSelectedText(editable: EditableElement | null): string {
  if (editable && isTextInputElement(editable)) {
    const start = editable.selectionStart;
    const end = editable.selectionEnd;
    if (start !== null && end !== null && end > start) {
      return editable.value.slice(start, end);
    }
  }
  if (typeof window === "undefined") return "";
  return window.getSelection()?.toString() ?? "";
}

function setNativeInputValue(
  element: HTMLInputElement | HTMLTextAreaElement,
  nextValue: string,
  caretPos: number,
): void {
  const proto =
    element instanceof HTMLTextAreaElement
      ? HTMLTextAreaElement.prototype
      : HTMLInputElement.prototype;
  const descriptor = Object.getOwnPropertyDescriptor(proto, "value");
  if (descriptor && typeof descriptor.set === "function") {
    descriptor.set.call(element, nextValue);
  } else {
    element.value = nextValue;
  }
  try {
    element.setSelectionRange(caretPos, caretPos);
  } catch {
    // Some input types (e.g. number/email) do not support setSelectionRange.
  }
  element.dispatchEvent(new Event("input", { bubbles: true }));
}

async function writeClipboardText(text: string): Promise<boolean> {
  if (!text) return false;
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to execCommand fallback below.
    }
  }
  if (typeof document !== "undefined" && typeof document.execCommand === "function") {
    try {
      return document.execCommand("copy");
    } catch {
      return false;
    }
  }
  return false;
}

async function readClipboardText(): Promise<string | null> {
  if (typeof navigator !== "undefined" && navigator.clipboard?.readText) {
    try {
      return await navigator.clipboard.readText();
    } catch {
      return null;
    }
  }
  return null;
}

export function shouldBlockBrowserShortcut(event: KeyboardEvent): boolean {
  const key = event.key;
  const lower = key.toLowerCase();
  const hasPrimaryMod = event.ctrlKey || event.metaKey;

  if (key === "F5" || key === "F12") {
    return true;
  }

  if (hasPrimaryMod && !event.altKey) {
    if (lower === "r" || lower === "u" || lower === "p") {
      return true;
    }
    if (event.shiftKey && (lower === "i" || lower === "j")) {
      return true;
    }
  }

  if (event.altKey && !event.ctrlKey && !event.metaKey) {
    if (key === "ArrowLeft" || key === "ArrowRight") {
      return true;
    }
  }

  return false;
}

export function DesktopContextMenu(): ReactElement | null {
  const [menu, setMenu] = useState<DesktopMenuState | null>(null);
  const menuRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const handleContextMenu = (event: MouseEvent): void => {
      if (event.defaultPrevented) {
        setMenu(null);
        return;
      }

      event.preventDefault();

      const editableInfo = resolveEditableElement(event.target);
      const editable = editableInfo?.element ?? null;
      const readOnly = editableInfo?.readOnly ?? true;
      const selectedText = getSelectedText(editable);

      if (!editable && selectedText.trim().length === 0) {
        setMenu(null);
        return;
      }

      const menuWidth = 172;
      const menuHeight = editable ? 124 : 44;
      const maxX =
        typeof window !== "undefined"
          ? Math.max(8, window.innerWidth - menuWidth - 8)
          : event.clientX;
      const maxY =
        typeof window !== "undefined"
          ? Math.max(8, window.innerHeight - menuHeight - 8)
          : event.clientY;

      setMenu({
        x: Math.min(Math.max(8, event.clientX), maxX),
        y: Math.min(Math.max(8, event.clientY), maxY),
        editable,
        readOnly,
        selectedText,
      });
    };

    const handleKeyDown = (event: KeyboardEvent): void => {
      if (shouldBlockBrowserShortcut(event)) {
        event.preventDefault();
        event.stopPropagation();
      }
    };

    document.addEventListener("contextmenu", handleContextMenu);
    window.addEventListener("keydown", handleKeyDown, { capture: true });

    return () => {
      document.removeEventListener("contextmenu", handleContextMenu);
      window.removeEventListener("keydown", handleKeyDown, { capture: true });
    };
  }, []);

  useEffect(() => {
    if (!menu) return;

    const handleOutside = (event: Event): void => {
      const node = menuRef.current;
      const target = event.target as Node | null;
      if (!node || !target || !node.contains(target)) {
        setMenu(null);
      }
    };

    const handleEscape = (event: KeyboardEvent): void => {
      if (event.key === "Escape") {
        setMenu(null);
      }
    };

    const handleClose = (): void => {
      setMenu(null);
    };

    document.addEventListener("pointerdown", handleOutside);
    document.addEventListener("mousedown", handleOutside);
    window.addEventListener("keydown", handleEscape);
    window.addEventListener("scroll", handleClose, true);
    window.addEventListener("resize", handleClose);
    window.addEventListener("blur", handleClose);

    return () => {
      document.removeEventListener("pointerdown", handleOutside);
      document.removeEventListener("mousedown", handleOutside);
      window.removeEventListener("keydown", handleEscape);
      window.removeEventListener("scroll", handleClose, true);
      window.removeEventListener("resize", handleClose);
      window.removeEventListener("blur", handleClose);
    };
  }, [menu]);

  if (!menu) return null;

  const hasSelection = menu.selectedText.length > 0;
  const canCut = menu.editable !== null && !menu.readOnly && hasSelection;
  const canPaste = menu.editable !== null && !menu.readOnly;

  const handleCopy = (): void => {
    const text = menu.selectedText;
    setMenu(null);
    if (!text) return;
    void writeClipboardText(text);
  };

  const handleCut = (): void => {
    const target = menu.editable;
    const text = menu.selectedText;
    setMenu(null);
    if (!target || menu.readOnly || !text) return;

    void writeClipboardText(text);

    if (isTextInputElement(target)) {
      const start = target.selectionStart ?? 0;
      const end = target.selectionEnd ?? 0;
      if (end > start) {
        const nextValue = target.value.slice(0, start) + target.value.slice(end);
        target.focus();
        setNativeInputValue(target, nextValue, start);
      }
      return;
    }

    target.focus();
    if (typeof document.execCommand === "function") {
      try {
        document.execCommand("cut");
      } catch {
        // Ignore unsupported execCommand in sandboxed environments.
      }
    }
  };

  const handlePaste = (): void => {
    const target = menu.editable;
    setMenu(null);
    if (!target || menu.readOnly) return;

    void readClipboardText().then((clipText) => {
      if (clipText === null) return;
      target.focus();

      if (isTextInputElement(target)) {
        const start = target.selectionStart ?? target.value.length;
        const end = target.selectionEnd ?? target.value.length;
        const nextValue =
          target.value.slice(0, start) + clipText + target.value.slice(end);
        setNativeInputValue(target, nextValue, start + clipText.length);
        return;
      }

      if (typeof document.execCommand === "function") {
        try {
          document.execCommand("insertText", false, clipText);
        } catch {
          // Ignore unsupported execCommand in sandboxed environments.
        }
      }
    });
  };

  return (
    <div
      ref={menuRef}
      role="menu"
      tabIndex={-1}
      aria-label="Edit actions"
      data-testid="desktop-context-menu"
      style={{ left: `${menu.x}px`, top: `${menu.y}px` }}
      className="fixed z-50 min-w-[164px] rounded-xl border border-border bg-card p-1 text-xs shadow-2xl"
      onContextMenu={(event) => event.preventDefault()}
    >
      {menu.editable !== null && (
        <button
          type="button"
          role="menuitem"
          data-testid="desktop-ctx-cut"
          disabled={!canCut}
          onClick={handleCut}
          className="flex w-full cursor-pointer items-center justify-between gap-3 rounded-lg px-2.5 py-1.5 text-left text-foreground transition-colors hover:bg-raised disabled:cursor-not-allowed disabled:opacity-40 disabled:hover:bg-transparent"
        >
          <span className="flex items-center gap-2">
            <Scissors size={12} className="text-muted" aria-hidden="true" />
            <span>Cut</span>
          </span>
          <span className="text-[10px] text-muted">Ctrl+X</span>
        </button>
      )}
      <button
        type="button"
        role="menuitem"
        data-testid="desktop-ctx-copy"
        disabled={!hasSelection}
        onClick={handleCopy}
        className="flex w-full cursor-pointer items-center justify-between gap-3 rounded-lg px-2.5 py-1.5 text-left text-foreground transition-colors hover:bg-raised disabled:cursor-not-allowed disabled:opacity-40 disabled:hover:bg-transparent"
      >
        <span className="flex items-center gap-2">
          <Copy size={12} className="text-muted" aria-hidden="true" />
          <span>Copy</span>
        </span>
        <span className="text-[10px] text-muted">Ctrl+C</span>
      </button>
      {menu.editable !== null && (
        <button
          type="button"
          role="menuitem"
          data-testid="desktop-ctx-paste"
          disabled={!canPaste}
          onClick={handlePaste}
          className="flex w-full cursor-pointer items-center justify-between gap-3 rounded-lg px-2.5 py-1.5 text-left text-foreground transition-colors hover:bg-raised disabled:cursor-not-allowed disabled:opacity-40 disabled:hover:bg-transparent"
        >
          <span className="flex items-center gap-2">
            <ClipboardPaste size={12} className="text-muted" aria-hidden="true" />
            <span>Paste</span>
          </span>
          <span className="text-[10px] text-muted">Ctrl+V</span>
        </button>
      )}
    </div>
  );
}
