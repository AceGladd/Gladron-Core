/**
 * Project hub: create/select a project, inspect a folder live, and hand off to
 * brownfield analysis approval when the folder already contains code.
 */

import { useCallback, useEffect, useRef, useState, type ReactElement } from "react";

import { ApiError } from "../../api/client";
import type { FolderInspection, ProjectItem } from "../../api/types";
import { useProjectsStore } from "../../store/projects";
import { Badge, Button } from "../ui/primitives";
import { AnalysisApproval } from "./AnalysisApproval";

export const INSPECTION_DEBOUNCE_MS = 400;

export interface ProjectHubProps {
  onOpenChat?: ((projectId: string) => void) | undefined;
  onProjectCreated?: ((project: ProjectItem) => void) | undefined;
  inModal?: boolean | undefined;
}

function folderBasename(repoPath: string): string {
  const parts = repoPath.split(/[\\/]+/).filter(Boolean);
  return parts.at(-1) ?? repoPath;
}

function inspectionSummary(inspection: FolderInspection): string {
  if (inspection.is_empty) {
    return "Empty folder — a new project; the chat opens right away";
  }
  const languages = Object.entries(inspection.languages)
    .sort((left, right) => right[1] - left[1])
    .slice(0, 3)
    .map(([name]) => name)
    .join(", ");
  const manifests = inspection.manifests.slice(0, 3).join(", ");
  return (
    `Existing code base — ${inspection.file_count} files · ` +
    `${languages || "no languages detected"} · ` +
    `${manifests || "no manifests detected"}; analysis will ask for your approval`
  );
}

export function ProjectHub({
  onOpenChat,
  onProjectCreated,
  inModal = false,
}: ProjectHubProps): ReactElement {
  const projects = useProjectsStore((s) => s.projects);
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const analysis = useProjectsStore((s) => s.analysis);
  const select = useProjectsStore((s) => s.select);
  const create = useProjectsStore((s) => s.create);
  const inspect = useProjectsStore((s) => s.inspect);
  const pickFolder = useProjectsStore((s) => s.pickFolder);
  const addRoot = useProjectsStore((s) => s.addRoot);
  const loadAnalysis = useProjectsStore((s) => s.loadAnalysis);
  const remove = useProjectsStore((s) => s.remove);

  const [name, setName] = useState("");
  const [folder, setFolder] = useState("");
  const [inspection, setInspection] = useState<FolderInspection | null>(null);
  const [outsideRoots, setOutsideRoots] = useState(false);
  const [inspectionError, setInspectionError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);
  const [approvalProjectId, setApprovalProjectId] = useState<string | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);

  const nameTouchedRef = useRef(false);
  const inspectedPathRef = useRef<string | null>(null);

  const trimmedFolder = folder.trim();

  const runInspect = useCallback(
    async (targetPath: string, allowAutoRoot: boolean): Promise<void> => {
      try {
        const result = await inspect(targetPath);
        inspectedPathRef.current = targetPath;
        setInspection(result);
        setOutsideRoots(false);
        setInspectionError(null);
      } catch (err: unknown) {
        if (err instanceof ApiError && err.code === "PATH_ESCAPE" && allowAutoRoot) {
          try {
            await addRoot(targetPath);
            const retried = await inspect(targetPath);
            inspectedPathRef.current = targetPath;
            setInspection(retried);
            setOutsideRoots(false);
            setInspectionError(null);
            return;
          } catch (retryErr: unknown) {
            setInspection(null);
            if (retryErr instanceof ApiError && retryErr.code === "PATH_ESCAPE") {
              setOutsideRoots(true);
              setInspectionError(null);
            } else {
              setOutsideRoots(false);
              setInspectionError(
                retryErr instanceof Error
                  ? retryErr.message
                  : "Unable to inspect this folder",
              );
            }
            return;
          }
        }
        setInspection(null);
        if (err instanceof ApiError && err.code === "PATH_ESCAPE") {
          setOutsideRoots(true);
          setInspectionError(null);
        } else {
          setOutsideRoots(false);
          setInspectionError(
            err instanceof Error ? err.message : "Unable to inspect this folder",
          );
        }
      }
    },
    [addRoot, inspect],
  );

  useEffect(() => {
    if (!trimmedFolder) {
      inspectedPathRef.current = null;
      return;
    }
    if (inspectedPathRef.current === trimmedFolder) {
      return;
    }

    const timer = setTimeout(() => {
      void runInspect(trimmedFolder, false);
    }, INSPECTION_DEBOUNCE_MS);

    return () => clearTimeout(timer);
  }, [trimmedFolder, runInspect]);

  const activeProject =
    projects.find((project) => project.id === activeProjectId) ?? null;
  const pendingProjectId =
    approvalProjectId ??
    (!inModal && activeProject?.onboarding_status === "pending_approval"
      ? activeProject.id
      : null);
  const approvedProjectId =
    !inModal && activeProject && analysis[activeProject.id]
      ? activeProject.id
      : null;
  const approvalTarget = pendingProjectId ?? approvedProjectId;

  const handleFolderChange = (value: string): void => {
    setFolder(value);
    const trimmed = value.trim();
    if (!trimmed) {
      inspectedPathRef.current = null;
      setInspection(null);
      setOutsideRoots(false);
      setInspectionError(null);
    } else if (!name.trim() || !nameTouchedRef.current) {
      setName(folderBasename(trimmed));
    }
  };

  const handleBrowse = async (): Promise<void> => {
    const picked = await pickFolder();
    if (!picked.cancelled && picked.path) {
      setFolder(picked.path);
      if (!name.trim() || !nameTouchedRef.current) {
        setName(folderBasename(picked.path));
      }
      await runInspect(picked.path, true);
    }
  };

  const handleAllowFolder = async (): Promise<void> => {
    if (!trimmedFolder) return;
    await addRoot(trimmedFolder);
    await runInspect(trimmedFolder, false);
  };

  const handleCreate = async (): Promise<void> => {
    if (!name.trim() || !trimmedFolder || outsideRoots) {
      return;
    }
    setCreating(true);
    setCreateError(null);
    try {
      const created = await create({
        name: name.trim(),
        repo_path: trimmedFolder,
        base_branch: "main",
      });
      await select(created.id);
      if (created.onboarding_status === "pending_approval" || inspection?.is_empty === false) {
        if (inModal) {
          onProjectCreated?.(created);
          void loadAnalysis(created.id).catch(() => undefined);
        } else {
          setApprovalProjectId(created.id);
          await loadAnalysis(created.id);
        }
      } else {
        onProjectCreated?.(created);
        onOpenChat?.(created.id);
      }
    } catch (err: unknown) {
      setCreateError(
        err instanceof Error ? err.message : "Failed to create project",
      );
    } finally {
      setCreating(false);
    }
  };

  const handleRecentSelect = async (project: ProjectItem): Promise<void> => {
    await select(project.id);
    if (project.onboarding_status === "pending_approval") {
      if (inModal) {
        onProjectCreated?.(project);
        void loadAnalysis(project.id).catch(() => undefined);
      } else {
        setApprovalProjectId(project.id);
        await loadAnalysis(project.id);
      }
    } else {
      onProjectCreated?.(project);
      onOpenChat?.(project.id);
    }
  };

  const handleConfirmDelete = async (projectId: string): Promise<void> => {
    setDeletingId(projectId);
    setDeleteError(null);
    try {
      await remove(projectId);
      setConfirmDeleteId((prev) => (prev === projectId ? null : prev));
      setApprovalProjectId((prev) => (prev === projectId ? null : prev));
    } catch (err: unknown) {
      setDeleteError(
        err instanceof Error ? err.message : "Failed to remove project",
      );
    } finally {
      setDeletingId(null);
    }
  };

  const recentProjects = [...projects].slice(-5).reverse();

  if (approvalTarget) {
    return (
      <AnalysisApproval
        projectId={approvalTarget}
        onOpenChat={onOpenChat}
        onNotNow={() => setApprovalProjectId(null)}
      />
    );
  }

  return (
    <div
      data-testid="project-hub"
      className={inModal ? "w-full space-y-4" : "mx-auto w-full max-w-3xl space-y-5 p-4"}
    >
      {!inModal && (
        <div>
          <h2 className="text-sm font-bold text-foreground">New project</h2>
          <p className="mt-1 text-xs text-muted">
            Point Gladron at an existing folder or start from an empty one.
          </p>
        </div>
      )}

      <div className="space-y-3 rounded-lg border border-border bg-card p-4">
        <div>
          <label htmlFor="hub-name" className="block pb-1 text-xs font-medium text-foreground">
            Project name
          </label>
          <input
            id="hub-name"
            type="text"
            value={name}
            onChange={(event) => {
              const nextName = event.target.value;
              nameTouchedRef.current = nextName.trim().length > 0;
              setName(nextName);
            }}
            placeholder="e.g. Acme Web"
            className="w-full rounded border border-border bg-background px-2 py-1.5 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
          />
        </div>

        <div>
          <label htmlFor="hub-folder" className="block pb-1 text-xs font-medium text-foreground">
            Folder
          </label>
          <div className="flex items-center gap-2">
            <input
              id="hub-folder"
              type="text"
              value={folder}
              onChange={(event) => handleFolderChange(event.target.value)}
              placeholder="C:\\work\\my-project"
              className="min-w-0 flex-1 rounded border border-border bg-background px-2 py-1.5 font-mono text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
            />
            <Button size="sm" variant="secondary" onClick={() => void handleBrowse()}>
              Browse…
            </Button>
          </div>
        </div>

        {outsideRoots && (
          <div
            data-testid="outside-root"
            className="space-y-2 rounded border border-warning bg-muted-bg p-2"
          >
            <p className="text-xs text-warning">
              This folder is outside the allowed roots.
            </p>
            <p className="truncate font-mono text-[0.6875rem] text-foreground" title={trimmedFolder}>
              {trimmedFolder}
            </p>
            <Button size="sm" variant="secondary" onClick={() => void handleAllowFolder()}>
              Allow this folder
            </Button>
          </div>
        )}

        {inspection && (
          <div data-testid="inspection-summary" className="flex items-start gap-2">
            <Badge tone={inspection.is_empty ? "info" : "warning"}>
              {inspection.is_empty ? "Empty" : "Existing"}
            </Badge>
            <p className="min-w-0 text-xs leading-relaxed text-muted">
              {inspectionSummary(inspection)}
            </p>
          </div>
        )}

        {inspectionError && (
          <p role="alert" className="text-xs text-danger">
            {inspectionError}
          </p>
        )}

        {createError && (
          <p role="alert" className="text-xs text-danger">
            {createError}
          </p>
        )}

        <div className="flex items-center justify-end">
          <Button
            variant="primary"
            loading={creating}
            disabled={!name.trim() || !trimmedFolder || outsideRoots}
            onClick={() => void handleCreate()}
          >
            Create project
          </Button>
        </div>
      </div>

      {recentProjects.length > 0 && (
        <div className="space-y-2">
          <h3 className="text-[0.6875rem] font-semibold uppercase tracking-wider text-muted">
            Recent projects
          </h3>
          {deleteError && (
            <div
              role="alert"
              data-testid="delete-project-error"
              className="text-xs text-danger"
            >
              {deleteError}
            </div>
          )}
          <ul className="space-y-1.5" aria-label="Recent projects">
            {recentProjects.map((project) => (
              <li
                key={project.id}
                className="space-y-1.5 rounded border border-border bg-card p-1.5"
              >
                <div className="flex items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => void handleRecentSelect(project)}
                    aria-current={project.id === activeProjectId ? "true" : undefined}
                    className="flex min-w-0 flex-1 items-center justify-between gap-2 rounded px-1.5 py-1 text-left text-xs text-foreground hover:bg-raised focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                  >
                    <span className="truncate">{project.name}</span>
                    <span className="shrink-0 font-mono text-[0.625rem] text-muted">
                      {folderBasename(project.repo_path)}
                    </span>
                    {project.onboarding_status === "pending_approval" && (
                      <Badge tone="warning">Needs approval</Badge>
                    )}
                  </button>
                  <Button
                    variant="ghost"
                    size="sm"
                    aria-label={`Delete ${project.name}`}
                    data-testid={`delete-project-${project.id}`}
                    disabled={deletingId === project.id}
                    onClick={() => {
                      setDeleteError(null);
                      setConfirmDeleteId((prev) =>
                        prev === project.id ? null : project.id,
                      );
                    }}
                  >
                    Delete
                  </Button>
                </div>
                {confirmDeleteId === project.id && (
                  <div
                    data-testid={`confirm-delete-${project.id}`}
                    className="flex flex-wrap items-center justify-between gap-2 rounded border border-danger/40 bg-bg/60 px-2 py-1.5 text-xs"
                  >
                    <span className="text-foreground">
                      Remove from Gladron? Folder on disk is kept.
                    </span>
                    <div className="flex items-center gap-1.5">
                      <Button
                        variant="danger"
                        size="sm"
                        loading={deletingId === project.id}
                        data-testid={`confirm-delete-yes-${project.id}`}
                        onClick={() => void handleConfirmDelete(project.id)}
                      >
                        Remove
                      </Button>
                      <Button
                        variant="secondary"
                        size="sm"
                        disabled={deletingId === project.id}
                        data-testid={`confirm-delete-cancel-${project.id}`}
                        onClick={() => setConfirmDeleteId(null)}
                      >
                        Cancel
                      </Button>
                    </div>
                  </div>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
