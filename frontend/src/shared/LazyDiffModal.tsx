import { Suspense, lazy, useLayoutEffect, useRef, useState, type ReactElement } from "react";
import { Check, FileDiff, X } from "lucide-react";
import type { editor } from "monaco-editor/editor/editor.api.js";
import type { AuditFinding } from "../api/brainApi";
import { Button, Skeleton, displayFile } from "../components/ui/primitives";

interface DiffProps {
  original: string;
  modified: string;
}

const LazyMonacoDiff = lazy(async () => {
  const [monaco, worker] = await Promise.all([
    import("monaco-editor/editor/editor.api.js"),
    import("monaco-editor/editor/editor.worker.js?worker"),
  ]);
  Object.assign(self, { MonacoEnvironment: { getWorker: () => new worker.default() } });
  monaco.editor.defineTheme("obsidian", {
    base: "vs-dark", inherit: true, rules: [],
    colors: {
      "editor.background": "#08080C",
      "editor.foreground": "#F5F5F7",
      "editorLineNumber.foreground": "#9A9AA9",
      "diffEditor.removedTextBackground": "#E11D4840",
      "diffEditor.insertedTextBackground": "#10B98132",
    },
  });
  function MonacoDiff({ original, modified }: DiffProps): ReactElement {
    const host = useRef<HTMLDivElement>(null);
    const replacement = useRef<editor.ITextModel | null>(null);

    useLayoutEffect(() => {
      if (!host.current) return;
      const view = monaco.editor.createDiffEditor(host.current, {
        theme: "obsidian", readOnly: true, automaticLayout: true,
        minimap: { enabled: false }, fontFamily: "Lilex, monospace", fontSize: 13,
        renderIndicators: false, renderGutterMenu: false, renderMarginRevertIcon: false,
        wordWrap: "on", scrollBeyondLastLine: false, padding: { top: 12 },
      });
      const before = monaco.editor.createModel(original, "markdown");
      const after = monaco.editor.createModel("", "markdown");
      replacement.current = after;
      view.setModel({ original: before, modified: after });
      return () => {
        replacement.current = null;
        view.setModel(null);
        view.dispose();
        before.dispose();
        after.dispose();
      };
    }, [original]);

    useLayoutEffect(() => {
      replacement.current?.setValue(modified);
    }, [original, modified]);

    return <div ref={host} className="h-full w-full" />;
  }

  return { default: MonacoDiff };
});

interface LazyDiffModalProps {
  finding: AuditFinding;
  onApprove: (replacementContent: string) => Promise<void>;
  onReject: () => void;
}

export function LazyDiffModal({ finding, onApprove, onReject }: LazyDiffModalProps): ReactElement {
  const [replacement, setReplacement] = useState(finding.proposed_patch_diff ?? "");
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const el = dialog.current;
    if (!el) return;
    if (typeof el.showModal === "function") el.showModal();
    else el.setAttribute("open", "");
    return () => el.close?.();
  }, []);

  const handleApprove = (): void => {
    setBusy(true);
    setFailed(false);
    void onApprove(replacement).catch(() => setFailed(true)).finally(() => setBusy(false));
  };

  return (
    <dialog ref={dialog} aria-modal="true" aria-label={`Review diff for ${finding.title}`}
      data-testid="lazy-diff-modal" onCancel={(e) => { e.preventDefault(); onReject(); }}
      className="diff-modal w-[90vw] max-w-6xl">
      <div className="flex items-center gap-3 border-b border-border px-6 py-4">
        <span className="symbol"><FileDiff size={18} /></span>
        <div className="min-w-0 flex-1">
          <h2 className="truncate text-lg">{finding.title}</h2>
          <div className="flex items-center gap-2 text-xs text-muted">
            <code className="truncate">{displayFile(finding.file_path ?? "repo")}</code>
            {finding.line_range && <code>{finding.line_range}</code>} · {finding.category}
          </div>
        </div>
        <span className="chip uppercase" data-severity={finding.severity}>{finding.severity}</span>
        <button type="button" aria-label="Close" onClick={onReject} className="icon-btn"><X size={17} /></button>
      </div>
      <div className="max-h-24 overflow-auto px-6 py-3 text-muted wrap-anywhere">{finding.explanation}</div>
      <div className="micro grid grid-cols-2 border-t border-border bg-raised py-2">
        <span className="px-6">Finding</span><span className="px-6">Proposed replacement</span>
      </div>
      <div className="h-[36vh] min-h-48 overflow-hidden border-y border-border bg-background">
        <Suspense fallback={<Skeleton label="Loading Monaco diff viewer…" />}>
          <LazyMonacoDiff original={finding.explanation} modified={replacement} />
        </Suspense>
      </div>
      <div className="px-6 py-4">
        <label className="micro mb-2 block" htmlFor="diff-replacement">Approved Replacement Content</label>
        <textarea id="diff-replacement" rows={4} value={replacement} onChange={(e) => setReplacement(e.target.value)}
          className="field w-full font-mono" spellCheck={false} />
      </div>
      <div className="flex items-center justify-end gap-2 border-t border-border px-6 py-4">
        {failed && <p role="alert" className="mr-auto text-danger">Patch could not be applied. Review the replacement and retry.</p>}
        <Button variant="secondary" data-testid="diff-reject-btn" onClick={onReject}>Reject</Button>
        <Button data-testid="diff-approve-btn" loading={busy} disabled={!replacement.trim()}
          onClick={handleApprove} icon={<Check size={15} />}>{busy ? "Applying…" : "Approve & Apply"}</Button>
      </div>
    </dialog>
  );
}
