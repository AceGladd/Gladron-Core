/**
 * Project hub: create/select a project, inspect a folder live, and hand off to
 * brownfield analysis approval when the folder already contains code.
 */

import { useEffect, useRef, useState, type ReactElement } from "react";

import { ApiError } from "../../api/client";
import type { FolderInspection, ProjectItem } from "../../api/types";
import { useProjectsStore } from "../../store/projects";
import { Badge, Button } from "../ui/primitives";
import { AnalysisApproval } from "./AnalysisApproval";

export const INSPECTION_DEBOUNCE_MS = 400;

export interface ProjectHubProps {
  onOpenChat?: ((projectId: string) => void) | undefined;
}

function folderBasename(repoPath: string): string {
  const parts = repoPath.split(/[\\/]+/).filter(Boolean);
  return parts.at(-1) ?? repoPath;
}

function branchFromInspection(inspection: FolderInspection | null): string {
  const candidate = inspection
    ? (inspection as unknown as { git_branch?: unknown }).git_branch
    : undefined;
  return typeof candidate === "string" && candidate.trim() ? candidate : "main";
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

export function ProjectHub({ onOpenChat }: ProjectHubProps): ReactElement {
  const projects = useProjectsStore((s) => s.projects);
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const analysis = useProjectsStore((s) => s.analysis);
  const select = useProjectsStore((s) => s.select);
  const create = useProjectsStore((s) => s.create);
  const inspect = useProjectsStore((s) => s.inspect);
  const pickFolder = useProjectsStore((s) => s.pickFolder);
  const addRoot = useProjectsStore((s) => s.addRoot);
  const loadAnalysis = useProjectsStore((s) => s.loadAnalysis);

  const [name, setName] = useState("");
  const [folder, setFolder] = useState("");
  const [branch, setBranch] = useState("main");
  const [inspection, setInspection] = useState<FolderInspection | null>(null);
  const [outsideRoots, setOutsideRoots] = useState(false);
  const [inspectionError, setInspectionError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);
  const [approvalProjectId, setApprovalProjectId] = useState<string | null>(null);

  const branchTouchedRef = useRef(false);

  const trimmedFolder = folder.trim();

  useEffect(() => {
    if (!trimmedFolder) {
      return;
    }

    const timer = setTimeout(() => {
      void (async (): Promise<void> => {
        try {
          const result = await inspect(trimmedFolder);
          setInspection(result);
          setOutsideRoots(false);
          setInspectionError(null);
          if (!branchTouchedRef.current) {
            setBranch(branchFromInspection(result));
          }
        } catch (err: unknown) {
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
      })();
    }, INSPECTION_DEBOUNCE_MS);

    return () => clearTimeout(timer);
  }, [trimmedFolder, inspect]);

  const activeProject =
    projects.find((project) => project.id === activeProjectId) ?? null;
  const pendingProjectId =
    approvalProjectId ??
    (activeProject?.onboarding_status === "pending_approval" ? activeProject.id : null);
  const approvedProjectId =
    activeProject && analysis[activeProject.id] ? activeProject.id : null;
  const approvalTarget = pendingProjectId ?? approvedProjectId;

  const handleFolderChange = (value: string): void => {
    setFolder(value);
    if (!value.trim()) {
      setInspection(null);
      setOutsideRoots(false);
      setInspectionError(null);
    }
  };

  const handleBrowse = async (): Promise<void> => {
    const picked = await pickFolder();
    if (!picked.cancelled && picked.path) {
      setFolder(picked.path);
    }
  };

  const handleAllowFolder = async (): Promise<void> => {
    if (!trimmedFolder) return;
    await addRoot(trimmedFolder);
    try {
      const result = await inspect(trimmedFolder);
      setInspection(result);
      setOutsideRoots(false);
      setInspectionError(null);
      if (!branchTouchedRef.current) {
        setBranch(branchFromInspection(result));
      }
    } catch (err: unknown) {
      setInspectionError(
        err instanceof Error ? err.message : "Unable to inspect this folder",
      );
    }
  };

  const handleCreate = async (): Promise<void> => {
    if (!name.trim() || !trimmedFolder || inspection === null) {
      return;
    }
    setCreating(true);
    setCreateError(null);
    try {
      const created = await create({
        name: name.trim(),
        repo_path: trimmedFolder,
        base_branch: branch.trim() || "main",
      });
      await select(created.id);
      if (created.onboarding_status === "pending_approval" || !inspection.is_empty) {
        setApprovalProjectId(created.id);
        await loadAnalysis(created.id);
      } else {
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
      setApprovalProjectId(project.id);
      await loadAnalysis(project.id);
    } else {
      onOpenChat?.(project.id);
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
    <div data-testid="project-hub" className="mx-auto w-full max-w-3xl space-y-5 p-4">
      <div>
        <h2 className="text-sm font-bold text-foreground">New project</h2>
        <p className="mt-1 text-xs text-muted">
          Point Gladron at an existing folder or start from an empty one.
        </p>
      </div>

      <div className="space-y-3 rounded-lg border border-border bg-card p-4">
        <div>
          <label htmlFor="hub-name" className="block pb-1 text-xs font-medium text-foreground">
            Project name
          </label>
          <input
            id="hub-name"
            type="text"
            value={name}
            onChange={(event) => setName(event.target.value)}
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

        <div>
          <label htmlFor="hub-branch" className="block pb-1 text-xs font-medium text-foreground">
            Base branch
          </label>
          <input
            id="hub-branch"
            type="text"
            value={branch}
            onChange={(event) => {
              branchTouchedRef.current = true;
              setBranch(event.target.value);
            }}
            className="w-full rounded border border-border bg-background px-2 py-1.5 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
          />
        </div>

        {outsideRoots && (
          <div
            data-testid="outside-root"
            className="space-y-2 rounded border border-warning bg-muted-bg p-2"
          >
            <p className="text-xs text-warning">
              This folder is outside the allowed roots.
            </p>
            <p className="truncate font-mono text-[11px] text-foreground" title={trimmedFolder}>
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
            disabled={!name.trim() || !trimmedFolder || inspection === null || outsideRoots}
            onClick={() => void handleCreate()}
          >
            Create project
          </Button>
        </div>
      </div>

      {recentProjects.length > 0 && (
        <div className="space-y-2">
          <h3 className="text-[11px] font-semibold uppercase tracking-wider text-muted">
            Recent projects
          </h3>
          <ul className="space-y-1" aria-label="Recent projects">
            {recentProjects.map((project) => (
              <li key={project.id}>
                <button
                  type="button"
                  onClick={() => void handleRecentSelect(project)}
                  aria-current={project.id === activeProjectId ? "true" : undefined}
                  className="flex w-full items-center justify-between gap-2 rounded border border-border bg-card px-2 py-1.5 text-left text-xs text-foreground hover:bg-raised focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                >
                  <span className="truncate">{project.name}</span>
                  <span className="shrink-0 font-mono text-[10px] text-muted">
                    {folderBasename(project.repo_path)}
                  </span>
                  {project.onboarding_status === "pending_approval" && (
                    <Badge tone="warning">Needs approval</Badge>
                  )}
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
