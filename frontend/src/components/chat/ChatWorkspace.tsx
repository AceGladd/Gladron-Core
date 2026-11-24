/**
 * Full-width Antigravity 2.0 Chat Workspace:
 * - Virtualized message history without inner tab chrome
 * - Floating run control strip & inline attention card above composer
 * - Bottom composer with Base Model + Effort Tier popovers, Agent/Ask mode, & Turbo/Manual policy
 */

import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type MouseEvent as ReactMouseEvent,
  type ReactElement,
  type UIEvent,
} from "react";

import {
  Check,
  ChevronUp,
  Copy,
  Download,
  OctagonAlert,
  Pause,
  Pencil,
  Play,
  Plus,
  Quote,
  Share2,
  Shield,
  SlidersHorizontal,
} from "lucide-react";

import {
  chats as chatsApi,
  control as controlApi,
  harness as harnessApi,
  planning as planningApi,
  workers as workersApi,
} from "../../api/endpoints";
import type {
  AutoBuildStatus,
  ChatMessage,
  CliToolEntry,
  HarnessUpdateResponse,
  ModelTiersProfile,
  PartialModelTiers,
  RetryApprovalRequest,
  RouteEntry,
} from "../../api/types";
import { logUiEvent } from "../../api/uiLogger";
import { useChatsStore } from "../../store/chats";
import { usePlanningStore } from "../../store/planning";
import { useProjectsStore } from "../../store/projects";
import { useRunStore } from "../../store/run";
import { useSettingsStore } from "../../store/settings";
import {
  filterVisibleCliTools,
  filterVisibleModels,
  isVisibleLlmProvider,
} from "../../utils/providerVisibility";
import { useVirtualList } from "../telemetry/useVirtualList";
import { SafeMarkdown } from "../SafeMarkdown";
import { Badge, Button } from "../ui/primitives";
import { playAgentDoneSound } from "./ChatPane";
import {
  HarnessStagedCard,
  type StagedLifecycleStatus,
} from "./HarnessStagedCard";
import { TaskVerificationCard } from "./TaskVerificationCard";

export const MAX_MESSAGE_CHARS = 32_000;
export const VIRTUALIZE_AFTER = 80;
const MESSAGE_ESTIMATED_HEIGHT = 96;

export type EffortTier = "low" | "medium" | "high" | "xhigh";

export const EFFORT_TIER_ORDER: readonly EffortTier[] = [
  "low",
  "medium",
  "high",
  "xhigh",
];

export const EFFORT_TIER_LABELS: Record<EffortTier, string> = {
  low: "Low",
  medium: "Medium",
  high: "High",
  xhigh: "XHigh",
};

export const BUILTIN_ANTIGRAVITY_MODELS: readonly { id: string; provider: string }[] = [
  { id: "gemini-4-hydrogen-low", provider: "antigravity_cli" },
  { id: "gemini-4-hydrogen-medium", provider: "antigravity_cli" },
  { id: "gemini-4-hydrogen-high", provider: "antigravity_cli" },
  { id: "gemini-4-hydrogen-xhigh", provider: "antigravity_cli" },
  { id: "gemini-4-argon-low", provider: "antigravity_cli" },
  { id: "gemini-4-argon-medium", provider: "antigravity_cli" },
  { id: "gemini-4-argon-high", provider: "antigravity_cli" },
  { id: "gemini-3.8-flash-low", provider: "antigravity_cli" },
  { id: "gemini-3.8-flash-medium", provider: "antigravity_cli" },
  { id: "gemini-3.8-flash-high", provider: "antigravity_cli" },
  { id: "claude-opus-5-5-low", provider: "antigravity_cli" },
  { id: "claude-opus-5-5-medium", provider: "antigravity_cli" },
  { id: "claude-opus-5-5-high", provider: "antigravity_cli" },
  { id: "claude-sonnet-5-5-low", provider: "antigravity_cli" },
  { id: "claude-sonnet-5-5-medium", provider: "antigravity_cli" },
  { id: "claude-sonnet-5-5-high", provider: "antigravity_cli" },
  { id: "gpt-oss-120b-medium", provider: "antigravity_cli" },
];

function normalizeCliProvider(provider: string | null | undefined): string {
  const cleaned = (provider ?? "").trim();
  if (!cleaned || cleaned === "antigravity") {
    return "antigravity_cli";
  }
  return cleaned;
}

function parseModelPreference(pref: string | null | undefined): string | null {
  if (!pref || !pref.trim()) return null;
  const trimmed = pref.trim();
  if (trimmed.startsWith("cli:")) {
    const parts = trimmed.split(":");
    const modelTail = parts.slice(2).join(":").trim();
    return modelTail || null;
  }
  return trimmed;
}

export interface ParsedModelVariant {
  rawId: string;
  baseId: string;
  baseLabel: string;
  tier: EffortTier | null;
}

export interface BaseModelGroup {
  baseId: string;
  baseLabel: string;
  provider: string;
  tiers: EffortTier[];
  variantsByTier: Partial<Record<EffortTier, string>>;
  fallbackModelId: string;
}

const UPPERCASE_TOKENS: Record<string, string> = {
  gpt: "GPT",
  oss: "OSS",
  ai: "AI",
  pro: "Pro",
  flash: "Flash",
  mini: "Mini",
  nano: "Nano",
  ultra: "Ultra",
  fast: "Fast",
  think: "Think",
  thinking: "Thinking",
  coder: "Coder",
  max: "Max",
  lite: "Lite",
  turbo: "Turbo",
  haiku: "Haiku",
  sonnet: "Sonnet",
  opus: "Opus",
  claude: "Claude",
  gemini: "Gemini",
  hydrogen: "Hydrogen",
  argon: "Argon",
  helium: "Helium",
  neon: "Neon",
  krypton: "Krypton",
};

export function formatBaseModelLabel(baseId: string): string {
  const withoutProvider = baseId.includes("/")
    ? baseId.slice(baseId.indexOf("/") + 1)
    : baseId;
  let normalized = withoutProvider.trim();
  // Convert dashed minor versions after known families (e.g. claude-opus-5-5 -> claude-opus-5.5)
  normalized = normalized.replace(/(-\d+)-(\d+)$/, "$1.$2");
  const rawParts = normalized.split("-").filter((part) => part.length > 0);
  const formatted: string[] = [];

  for (let i = 0; i < rawParts.length; i += 1) {
    const part = rawParts[i]!;
    const lower = part.toLowerCase();
    const nextLower = rawParts[i + 1]?.toLowerCase();
    if (lower === "gpt" && nextLower === "oss") {
      formatted.push("GPT-OSS");
      i += 1;
      continue;
    }
    const upper = UPPERCASE_TOKENS[lower];
    if (upper) {
      formatted.push(upper);
      continue;
    }
    if (/^\d+[a-z]$/i.test(part)) {
      const suffix = part.slice(-1).toLowerCase() === "b" ? "B" : part.slice(-1);
      formatted.push(`${part.slice(0, -1)}${suffix}`);
      continue;
    }
    if (/^\d+(\.\d+)?$/.test(part)) {
      formatted.push(part);
      continue;
    }
    formatted.push(part.charAt(0).toUpperCase() + part.slice(1));
  }

  return formatted.join(" ") || baseId;
}

export function parseModelVariant(modelId: string): ParsedModelVariant {
  const trimmed = modelId.trim();
  const match = /^(.*)-(xhigh|high|medium|low)$/i.exec(trimmed);
  if (match && match[1]) {
    const baseId = match[1];
    const tier = match[2]!.toLowerCase() as EffortTier;
    return {
      rawId: trimmed,
      baseId,
      baseLabel: formatBaseModelLabel(baseId),
      tier,
    };
  }
  return {
    rawId: trimmed,
    baseId: trimmed,
    baseLabel: formatBaseModelLabel(trimmed),
    tier: null,
  };
}

export function groupBaseModels(
  candidates: readonly { id: string; provider: string }[],
): BaseModelGroup[] {
  const map = new Map<string, BaseModelGroup>();

  for (const item of candidates) {
    if (!item.id) continue;
    const parsed = parseModelVariant(item.id);
    const key = parsed.baseId.toLowerCase();
    let group = map.get(key);
    if (!group) {
      group = {
        baseId: parsed.baseId,
        baseLabel: parsed.baseLabel,
        provider: item.provider,
        tiers: [],
        variantsByTier: {},
        fallbackModelId: item.id,
      };
      map.set(key, group);
    }
    if (parsed.tier) {
      if (!group.tiers.includes(parsed.tier)) {
        group.tiers.push(parsed.tier);
      }
      group.variantsByTier[parsed.tier] = item.id;
    }
  }

  for (const group of map.values()) {
    group.tiers.sort(
      (a, b) => EFFORT_TIER_ORDER.indexOf(a) - EFFORT_TIER_ORDER.indexOf(b),
    );
  }

  return Array.from(map.values());
}

const WORKING_RUN_STATES = new Set([
  "INCEPTION",
  "PREPARING",
  "DISPATCHED",
  "WORKING",
  "VERIFYING",
  "DIAGNOSING",
]);

interface InlineForkOption {
  id: string;
  label: string;
  tradeoffs: string;
  recommended?: boolean;
}

interface InlineFork {
  id: string;
  question: string;
  options: InlineForkOption[];
}

type ComposerPopover = "model" | "tier" | "mode" | "policy" | null;

export interface ChatWorkspaceProps {
  projectId: string;
  onOpenSettings?: ((tab?: "models") => void) | undefined;
  onOpenPlanDrawer?: ((tab?: "plan" | "inception") => void) | undefined;
  onToggleAutopilot?: ((enabled: boolean) => void | Promise<void>) | undefined;
  defaultMode?: "agent" | "ask" | undefined;
  composerPlaceholder?: string | undefined;
  hideRunControls?: boolean | undefined;
  className?: string;
}

function formatTime(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return "";
  }
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

interface MessageContextMenuState {
  message: ChatMessage;
  x: number;
  y: number;
  selectedText: string;
}

async function copyTextToClipboard(text: string): Promise<boolean> {
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to execCommand fallback
    }
  }
  if (typeof document !== "undefined") {
    const el = document.createElement("textarea");
    el.value = text;
    el.setAttribute("readonly", "");
    el.style.position = "fixed";
    el.style.opacity = "0";
    document.body.appendChild(el);
    el.select();
    try {
      return document.execCommand("copy");
    } catch {
      return false;
    } finally {
      document.body.removeChild(el);
    }
  }
  return false;
}

function formatQuoteSnippet(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return "";
  const quoted = trimmed
    .split(/\r?\n/)
    .map((line) => `> ${line}`)
    .join("\n");
  return `${quoted}\n\n`;
}

function formatShareableMessage(message: ChatMessage): string {
  const speaker =
    message.role === "user"
      ? "You"
      : message.role === "assistant"
        ? message.model
          ? `Assistant (${message.model})`
          : "Assistant"
        : "System";
  const time = formatTime(message.created_at);
  const header = time ? `### ${speaker} · ${time}` : `### ${speaker}`;
  return `${header}\n\n${message.content}`;
}

function formatConversationMarkdown(
  title: string,
  items: readonly ChatMessage[],
): string {
  const heading = `# ${title.trim() || "Chat Transcript"}`;
  const body = items.map((item) => formatShareableMessage(item)).join("\n\n---\n\n");
  return body ? `${heading}\n\n${body}\n` : `${heading}\n`;
}

function downloadMarkdownFile(filename: string, content: string): boolean {
  if (typeof document === "undefined" || typeof URL === "undefined") {
    return false;
  }
  if (typeof URL.createObjectURL !== "function") {
    return false;
  }
  const blob = new Blob([content], { type: "text/markdown;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.style.display = "none";
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  if (typeof URL.revokeObjectURL === "function") {
    URL.revokeObjectURL(url);
  }
  return true;
}

export function ChatWorkspace({
  projectId,
  onOpenSettings,
  onOpenPlanDrawer,
  onToggleAutopilot,
  defaultMode = "agent",
  composerPlaceholder,
  hideRunControls = false,
  className,
}: ChatWorkspaceProps): ReactElement {
  const bucket = useChatsStore((s) => s.byProject[projectId]);
  const load = useChatsStore((s) => s.load);
  const create = useChatsStore((s) => s.create);
  const remove = useChatsStore((s) => s.remove);
  const select = useChatsStore((s) => s.select);
  const loadMore = useChatsStore((s) => s.loadMore);
  const send = useChatsStore((s) => s.send);

  const runSnapshot = useRunStore((s) => s.byProject[projectId]);
  const runState = runSnapshot?.runState ?? "IDLE";
  const defaultExecutionPolicy = useSettingsStore((s) => s.defaultExecutionPolicy);
  const autoPilot = runSnapshot?.autoPilot ?? (defaultExecutionPolicy === "turbo");
  const pendingDecisions = runSnapshot?.pendingDecisions ?? [];

  const inception = usePlanningStore((s) => s.inception);
  const answerFork = usePlanningStore((s) => s.answerFork);

  const catalog = useSettingsStore((s) => s.catalog);
  const showExtraProviders = useSettingsStore((s) => s.showExtraProviders);
  const advancedWorkspaceEnabled = useSettingsStore((s) => s.advancedWorkspaceEnabled);
  const geminiQuotaOnlyModels = useSettingsStore((s) => s.geminiQuotaOnlyModels);
  const globalModelTiers = useSettingsStore((s) => s.globalModelTiers);
  const projectModelTiers = useSettingsStore((s) => s.projectModelTiers[projectId] ?? null);
  const loadGlobalModelTiers = useSettingsStore((s) => s.loadGlobalModelTiers);
  const loadProjectModelTiers = useSettingsStore((s) => s.loadProjectModelTiers);
  const saveProjectModelTiers = useSettingsStore((s) => s.saveProjectModelTiers);
  const routesByProject = useSettingsStore((s) => s.routesByProject);
  const globalRoutes = useSettingsStore((s) => s.routes);
  const workersProbe = useSettingsStore((s) => s.workersProbe);
  const projectExecutionModes = useSettingsStore((s) => s.projectExecutionModes);
  const saveRoutes = useSettingsStore((s) => s.saveRoutes);
  const projects = useProjectsStore((s) => s.projects);

  const activeId = bucket?.activeId ?? null;
  const sessions = bucket?.sessions ?? [];
  const messages = activeId !== null ? (bucket?.messages[activeId] ?? []) : [];
  const hasMore = activeId !== null ? Boolean(bucket?.hasMore[activeId]) : false;
  const sending = bucket?.sending ?? false;
  const activeSessionStartedIso =
    activeId !== null
      ? (sessions.find((s) => s.id === activeId)?.active_job_started_at ?? null)
      : null;
  const storeStartedAt =
    activeId !== null ? bucket?.sendStartedAtByChatId?.[activeId] : undefined;
  const parsedBackendStart =
    activeSessionStartedIso && Number.isFinite(Date.parse(activeSessionStartedIso))
      ? Date.parse(activeSessionStartedIso)
      : null;
  const persistentStartedAt = storeStartedAt ?? parsedBackendStart;

  const taskStage = useChatsStore((s) => s.taskStageByProject[projectId] ?? null);
  const verificationByMessageId = useChatsStore((s) => s.verificationByMessageId);
  const unifiedProfile = useSettingsStore(
    (s) => s.unifiedProfileByProject[projectId] ?? null,
  );
  const saveUnifiedProfile = useSettingsStore((s) => s.saveUnifiedProfile);
  const loadUnifiedProfile = useSettingsStore((s) => s.loadUnifiedProfile);

  const [autoBuildStatus, setAutoBuildStatus] = useState<AutoBuildStatus | null>(null);
  const [autoBuildBusy, setAutoBuildBusy] = useState(false);

  useEffect(() => {
    void loadUnifiedProfile(projectId).catch(() => undefined);
    void loadGlobalModelTiers().catch(() => undefined);
    void loadProjectModelTiers(projectId).catch(() => undefined);
    void planningApi
      .getAutoBuildStatus(projectId)
      .then((st) => {
        if (st && st.phase !== "idle") {
          setAutoBuildStatus(st);
        }
      })
      .catch(() => undefined);
  }, [projectId, loadUnifiedProfile, loadGlobalModelTiers, loadProjectModelTiers]);

  const handleStartAutoBuild = async (): Promise<void> => {
    const spec = draft.trim();
    if (!spec || autoBuildBusy) return;
    setAutoBuildBusy(true);
    setSendError(null);
    try {
      const st = await planningApi.startAutoBuild(projectId, {
        spec,
        autonomy_mode: "silent_autopilot",
        unlimited_modules: true,
      });
      setAutoBuildStatus(st);
      setDraft("");
      setCommandToast("Autonomous build started");
    } catch (err: unknown) {
      setSendError(
        err instanceof Error ? err.message : "Failed to start autonomous build",
      );
    } finally {
      setAutoBuildBusy(false);
    }
  };

  const [draft, setDraft] = useState("");
  const [chatMode, setChatMode] = useState<"agent" | "ask" | "verified_update">(defaultMode);
  const [harnessBusy, setHarnessBusy] = useState(false);
  const [harnessStage, setHarnessStage] = useState<{
    promptText: string;
    response: HarnessUpdateResponse;
    status: StagedLifecycleStatus;
  } | null>(null);
  const [harnessActionBusy, setHarnessActionBusy] = useState(false);
  const [harnessActionError, setHarnessActionError] = useState<string | null>(null);
  const [timerSample, setTimerSample] = useState<{
    chatId: string | null;
    startedAt: number;
    now: number;
  } | null>(null);
  const [sendError, setSendError] = useState<string | null>(null);
  const [openPopover, setOpenPopover] = useState<ComposerPopover>(null);
  const [cliTools, setCliTools] = useState<CliToolEntry[]>([]);
  const [localModelByProject, setLocalModelByProject] = useState<Record<string, string>>({});
  const [commandToast, setCommandToast] = useState<string | null>(null);
  const [commandBusy, setCommandBusy] = useState(false);
  const [forkSelections, setForkSelections] = useState<Record<string, string>>({});
  const [forkNotes, setForkNotes] = useState<Record<string, string>>({});
  const [submittingForkId, setSubmittingForkId] = useState<string | null>(null);
  const [contextMenu, setContextMenu] = useState<MessageContextMenuState | null>(null);
  const [copiedMessageId, setCopiedMessageId] = useState<string | null>(null);

  const listRef = useRef<HTMLDivElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const composerToolbarRef = useRef<HTMLDivElement | null>(null);
  const contextMenuRef = useRef<HTMLDivElement | null>(null);
  const copiedTimerRef = useRef<number | null>(null);
  const stickToBottomRef = useRef(true);

  const virtual = useVirtualList({
    count: messages.length,
    itemHeight: MESSAGE_ESTIMATED_HEIGHT,
    overscan: 6,
    containerRef: listRef,
  });

  useEffect(() => {
    if (useChatsStore.getState().byProject[projectId]) {
      return;
    }
    void load(projectId).catch(() => undefined);
  }, [projectId, load]);

  useEffect(() => {
    let active = true;
    if (typeof workersApi?.catalog !== "function") {
      return () => {
        active = false;
      };
    }
    void workersApi
      .catalog()
      .then((res) => {
        if (active && Array.isArray(res?.tools)) {
          setCliTools(res.tools);
        }
      })
      .catch(() => undefined);
    return () => {
      active = false;
    };
  }, [projectId]);

  useEffect(() => {
    if (!sending) {
      return;
    }
    const activeKey = activeId ?? "__default__";
    const initialStartedAt = persistentStartedAt ?? Date.now();
    const initialTimer = window.setTimeout(() => {
      setTimerSample({
        chatId: activeKey,
        startedAt: initialStartedAt,
        now: Date.now(),
      });
    }, 0);
    const intervalId = window.setInterval(() => {
      setTimerSample((prev) => ({
        chatId: activeKey,
        startedAt:
          persistentStartedAt ??
          (prev?.chatId === activeKey ? prev.startedAt : Date.now()),
        now: Date.now(),
      }));
    }, 1000);
    return () => {
      window.clearTimeout(initialTimer);
      window.clearInterval(intervalId);
    };
  }, [sending, activeId, persistentStartedAt]);

  const activeKey = activeId ?? "__default__";
  const effectiveStartedAt =
    persistentStartedAt ??
    (timerSample && timerSample.chatId === activeKey ? timerSample.startedAt : null);
  const effectiveNow =
    timerSample && timerSample.chatId === activeKey ? timerSample.now : null;
  const elapsedS =
    sending && effectiveStartedAt !== null && effectiveNow !== null
      ? Math.max(0, Math.floor((effectiveNow - effectiveStartedAt) / 1000))
      : 0;

  useEffect(() => {
    const textarea = textareaRef.current;
    if (!textarea) return;
    textarea.style.height = "auto";
    textarea.style.height = `${Math.min(textarea.scrollHeight, 144)}px`;
  }, [draft]);

  useEffect(() => {
    const element = listRef.current;
    if (element && stickToBottomRef.current) {
      element.scrollTop = element.scrollHeight;
    }
  }, [messages.length, activeId, sending]);

  useEffect(() => {
    if (!openPopover) return;
    const handleOutside = (event: Event): void => {
      const container = composerToolbarRef.current;
      const target = event.target as Node | null;
      if (container && target && !container.contains(target)) {
        setOpenPopover(null);
      }
    };
    const handleKey = (event: globalThis.KeyboardEvent): void => {
      if (event.key === "Escape") {
        setOpenPopover(null);
      }
    };
    document.addEventListener("pointerdown", handleOutside);
    document.addEventListener("mousedown", handleOutside);
    document.addEventListener("click", handleOutside);
    window.addEventListener("keydown", handleKey);
    return () => {
      document.removeEventListener("pointerdown", handleOutside);
      document.removeEventListener("mousedown", handleOutside);
      document.removeEventListener("click", handleOutside);
      window.removeEventListener("keydown", handleKey);
    };
  }, [openPopover]);

  useEffect(() => {
    if (!commandToast) return;
    const id = window.setTimeout(() => setCommandToast(null), 3500);
    return () => window.clearTimeout(id);
  }, [commandToast]);

  useEffect(() => {
    return () => {
      if (copiedTimerRef.current !== null) {
        window.clearTimeout(copiedTimerRef.current);
      }
    };
  }, []);

  useEffect(() => {
    if (!contextMenu) return;
    const handleOutside = (event: Event): void => {
      const menu = contextMenuRef.current;
      const target = event.target as Node | null;
      if (!menu || !target || !menu.contains(target)) {
        setContextMenu(null);
      }
    };
    const handleKey = (event: globalThis.KeyboardEvent): void => {
      if (event.key === "Escape") {
        setContextMenu(null);
      }
    };
    const handleClose = (): void => {
      setContextMenu(null);
    };
    document.addEventListener("pointerdown", handleOutside);
    document.addEventListener("mousedown", handleOutside);
    window.addEventListener("keydown", handleKey);
    window.addEventListener("scroll", handleClose, true);
    window.addEventListener("resize", handleClose);
    return () => {
      document.removeEventListener("pointerdown", handleOutside);
      document.removeEventListener("mousedown", handleOutside);
      window.removeEventListener("keydown", handleKey);
      window.removeEventListener("scroll", handleClose, true);
      window.removeEventListener("resize", handleClose);
    };
  }, [contextMenu]);

  const cycleChat = (direction: number): void => {
    const current = useChatsStore.getState().byProject[projectId];
    if (!current || current.sessions.length === 0) return;
    const index = current.sessions.findIndex(
      (session) => session.id === current.activeId,
    );
    const base = index < 0 ? 0 : index;
    const next =
      (base + direction + current.sessions.length) % current.sessions.length;
    const session = current.sessions[next];
    if (session) {
      void select(projectId, session.id).catch(() => undefined);
    }
  };

  useEffect(() => {
    const handler = (event: globalThis.KeyboardEvent): void => {
      if (!event.ctrlKey) return;
      const key = event.key.toLowerCase();
      if (key === "t") {
        event.preventDefault();
        void create(projectId).catch(() => undefined);
      } else if (key === "w") {
        const current = useChatsStore.getState().byProject[projectId];
        if (current?.activeId) {
          event.preventDefault();
          void remove(projectId, current.activeId).catch(() => undefined);
        }
      } else if (event.key === "Tab") {
        event.preventDefault();
        cycleChat(event.shiftKey ? -1 : 1);
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
    // Handlers read fresh store snapshots without re-subscribing listeners.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId]);

  const activeProject = projects.find((project) => project.id === projectId) ?? null;
  const projectRoutes: Record<string, RouteEntry> =
    routesByProject[projectId] ?? globalRoutes ?? {};
  const chatRoute = projectRoutes.chat ?? null;
  const defaultRoute = projectRoutes.default ?? null;
  const localSelectedModelId = localModelByProject[projectId] ?? "";
  const activeModelId =
    localSelectedModelId ||
    chatRoute?.model ||
    defaultRoute?.model ||
    parseModelPreference(activeProject?.model_preference) ||
    "gemini-4-hydrogen-xhigh";

  const modelGroups = useMemo((): BaseModelGroup[] => {
    const preflight = projectExecutionModes[projectId]?.preflight;
    const activeToolId =
      preflight?.active_coder_tool ??
      (workersProbe?.antigravity?.ok ? "antigravity" : null) ??
      cliTools.find((tool) => tool.installed)?.tool_id ??
      null;
    const activeCliProvider = normalizeCliProvider(
      preflight?.active_cli_provider ??
        (activeToolId === "antigravity" ? "antigravity_cli" : null),
    );
    const normalizedChatProvider = chatRoute?.provider
      ? normalizeCliProvider(chatRoute.provider)
      : null;

    const activeTool = activeToolId
      ? cliTools.find((t) => t.tool_id === activeToolId) ?? null
      : null;

    const candidates: { id: string; provider: string }[] = [];
    const seenIds = new Set<string>();
    const addCandidate = (id: string, provider: string): void => {
      const normProvider = normalizeCliProvider(provider);
      const key = `${normProvider}:${id}`;
      if (!seenIds.has(key) && id.trim().length > 0) {
        seenIds.add(key);
        candidates.push({ id, provider: normProvider });
      }
    };

    const catalogModels = (catalog?.models ?? []).filter((m) =>
      isVisibleLlmProvider(m.provider, showExtraProviders),
    );
    const useAntigravityModels =
      normalizedChatProvider === "antigravity_cli" ||
      (!normalizedChatProvider && activeCliProvider === "antigravity_cli") ||
      (activeToolId === "antigravity");

    if (useAntigravityModels) {
      const agyFromCatalog = catalogModels.filter(
        (m) => normalizeCliProvider(m.provider) === "antigravity_cli",
      );
      for (const m of agyFromCatalog) {
        addCandidate(m.id, m.provider);
      }
      if (activeTool) {
        for (const m of activeTool.available_models) {
          if (
            normalizeCliProvider(m.provider) === "antigravity_cli" ||
            candidates.length === 0
          ) {
            addCandidate(m.id, m.provider);
          }
        }
      }
    } else if (activeTool && activeTool.available_models.length > 0) {
      for (const m of activeTool.available_models) {
        addCandidate(m.id, m.provider);
      }
    } else if (normalizedChatProvider) {
      const providerModels = catalogModels.filter(
        (m) => normalizeCliProvider(m.provider) === normalizedChatProvider,
      );
      for (const m of providerModels) {
        addCandidate(m.id, m.provider);
      }
    }

    if (candidates.length === 0 && catalogModels.length > 0) {
      for (const m of catalogModels) {
        addCandidate(m.id, m.provider);
      }
    }

    // Always include built-in Antigravity CLI seed models when catalog/cliTools haven't loaded or Antigravity is active
    if (catalogModels.length === 0 || cliTools.length === 0 || useAntigravityModels) {
      for (const m of BUILTIN_ANTIGRAVITY_MODELS) {
        addCandidate(m.id, m.provider);
      }
    }

    if (activeModelId) {
      const providerForCurrent =
        normalizedChatProvider ?? activeCliProvider ?? "antigravity_cli";
      const alreadyHasModel = candidates.some((c) => c.id === activeModelId);
      if (!alreadyHasModel) {
        addCandidate(activeModelId, providerForCurrent);
      }
    }

    return groupBaseModels(candidates);
  }, [
    activeModelId,
    catalog?.models,
    chatRoute,
    cliTools,
    projectExecutionModes,
    projectId,
    showExtraProviders,
    workersProbe,
  ]);

  const currentParsed = activeModelId
    ? parseModelVariant(activeModelId)
    : null;
  const activeGroup =
    modelGroups.find(
      (g) =>
        currentParsed !== null &&
        g.baseId.toLowerCase() === currentParsed.baseId.toLowerCase(),
    ) ??
    modelGroups[0] ??
    null;

  const activeTier: EffortTier | null =
    currentParsed?.tier && activeGroup?.tiers.includes(currentParsed.tier)
      ? currentParsed.tier
      : activeGroup?.tiers.includes("high")
        ? "high"
        : (activeGroup?.tiers[0] ?? null);

  const applyModelSelection = async (
    provider: string,
    modelId: string,
  ): Promise<void> => {
    const normalizedProvider = normalizeCliProvider(provider);
    setLocalModelByProject((prev) => ({ ...prev, [projectId]: modelId }));
    setOpenPopover(null);
    const updatedRoute: RouteEntry = {
      ...(chatRoute ?? { provider: normalizedProvider, model: modelId }),
      provider: normalizedProvider,
      model: modelId,
      custom: true,
    };
    const nextRoutes: Record<string, RouteEntry> = {
      ...projectRoutes,
      chat: updatedRoute,
      default: {
        ...(projectRoutes.default ?? updatedRoute),
        provider: normalizedProvider,
        model: modelId,
        custom: true,
      },
    };
    useSettingsStore.setState((state) => ({
      routes: nextRoutes,
      routesByProject: {
        ...state.routesByProject,
        [projectId]: nextRoutes,
      },
    }));
    await Promise.all([
      saveUnifiedProfile(projectId, {
        tool_id: unifiedProfile?.active_tool_id ?? null,
        provider: normalizedProvider,
        model: modelId,
      }).catch(() => undefined),
      saveRoutes(projectId, nextRoutes).catch(() => undefined),
      useProjectsStore
        .getState()
        .updateProject(projectId, { model_preference: modelId })
        .catch(() => undefined),
    ]);
  };

  const handleSelectBaseModel = (group: BaseModelGroup): void => {
    const preferredTier =
      (activeTier && group.variantsByTier[activeTier] ? activeTier : null) ??
      (group.variantsByTier.high ? "high" : null) ??
      (group.variantsByTier.medium ? "medium" : null) ??
      group.tiers[0] ??
      null;
    const nextModel =
      (preferredTier ? group.variantsByTier[preferredTier] : undefined) ??
      group.fallbackModelId;
    void applyModelSelection(group.provider, nextModel);
  };

  const handleSelectTier = (tier: EffortTier): void => {
    if (!activeGroup) return;
    const nextModel = activeGroup.variantsByTier[tier] ?? activeGroup.fallbackModelId;
    void applyModelSelection(activeGroup.provider, nextModel);
  };

  const dispatchRunCommand = async (
    command: string,
    payload?: Record<string, unknown>,
  ): Promise<void> => {
    setCommandBusy(true);
    try {
      const res = await controlApi.send(projectId, command, payload);
      setCommandToast(res.message);
      void useRunStore.getState().loadState(projectId).catch(() => undefined);
    } catch (err: unknown) {
      setCommandToast(err instanceof Error ? err.message : "Command failed");
    } finally {
      setCommandBusy(false);
    }
  };

  const handleToggleAutopilot = async (nextEnabled: boolean): Promise<void> => {
    setOpenPopover(null);
    const previous = autoPilot;
    useRunStore.getState().setAutoPilotOptimistic(projectId, nextEnabled);
    try {
      if (onToggleAutopilot) {
        await Promise.resolve(onToggleAutopilot(nextEnabled));
      } else {
        await dispatchRunCommand("toggle_auto_pilot", {
          enabled: nextEnabled,
          confirm: true,
        });
      }
      void useProjectsStore
        .getState()
        .updateProject(projectId, {
          auto_pilot: nextEnabled,
          execution_policy: nextEnabled ? "turbo" : "manual",
        })
        .catch(() => undefined);
    } catch {
      useRunStore.getState().setAutoPilotOptimistic(projectId, previous);
    }
  };

  const rawForks = Array.isArray(inception?.forks)
    ? (inception.forks as unknown as InlineFork[])
    : [];
  const answeredIds = new Set(
    (Array.isArray(inception?.answers) ? inception.answers : []).map(
      (a) => (a as { fork_id?: string }).fork_id ?? "",
    ),
  );
  const unansweredForks = rawForks.filter((f) => f.id && !answeredIds.has(f.id));
  const activeFork = unansweredForks[0] ?? null;

  const showAttentionCard =
    activeFork !== null ||
    pendingDecisions.length > 0 ||
    runState === "AWAITING_DECISION" ||
    runState === "AWAITING_APPROVAL";

  const handleAnswerInlineFork = async (): Promise<void> => {
    if (!activeFork) return;
    const chosen =
      forkSelections[activeFork.id] ??
      activeFork.options.find((o) => o.recommended)?.id ??
      activeFork.options[0]?.id;
    if (!chosen) return;
    setSubmittingForkId(activeFork.id);
    try {
      await answerFork(projectId, {
        fork_id: activeFork.id,
        option_id: chosen,
        ...(forkNotes[activeFork.id]?.trim()
          ? { note: forkNotes[activeFork.id]!.trim() }
          : {}),
      });
      setCommandToast("Decision submitted");
    } finally {
      setSubmittingForkId(null);
    }
  };

  const canStart =
    runState === "IDLE" || runState === "PAUSED" || runState === "BLOCKED_INFRA";
  const canApprove = runState === "AWAITING_APPROVAL";
  const canPause = WORKING_RUN_STATES.has(runState) || sending;
  const canStop = (runState !== "COMPLETED" && runState !== "ABORTED") || sending;

  const handlePauseControl = async (): Promise<void> => {
    if (sending) {
      await useChatsStore.getState().cancelActive(projectId).catch(() => undefined);
    }
    if (WORKING_RUN_STATES.has(runState)) {
      await dispatchRunCommand("pause");
    } else if (sending) {
      setCommandToast("Active request paused");
    }
  };

  const handleStopControl = async (): Promise<void> => {
    if (sending) {
      await useChatsStore.getState().cancelActive(projectId).catch(() => undefined);
    }
    if (runState !== "COMPLETED" && runState !== "ABORTED" && (!sending || runState !== "IDLE")) {
      await dispatchRunCommand("abort");
    } else if (sending) {
      setCommandToast("Stopped active request");
    }
  };

  const handleScroll = (event: UIEvent<HTMLDivElement>): void => {
    if (contextMenu !== null) {
      setContextMenu(null);
    }
    virtual.onScroll(event);
    const element = event.currentTarget;
    stickToBottomRef.current =
      element.scrollHeight - element.scrollTop - element.clientHeight < 48;
  };

  const handleCopyMessage = (message: ChatMessage): void => {
    setContextMenu(null);
    void copyTextToClipboard(message.content).then((ok) => {
      if (!ok) return;
      setCopiedMessageId(message.id);
      setCommandToast("Copied");
      if (copiedTimerRef.current !== null) {
        window.clearTimeout(copiedTimerRef.current);
      }
      copiedTimerRef.current = window.setTimeout(() => {
        setCopiedMessageId(null);
        copiedTimerRef.current = null;
      }, 1800);
    });
  };

  const handleCopySelection = (selectedText: string): void => {
    setContextMenu(null);
    if (!selectedText) return;
    void copyTextToClipboard(selectedText).then((ok) => {
      if (ok) {
        setCommandToast("Selection copied");
      }
    });
  };

  const handleQuoteMessage = (message: ChatMessage, overrideText?: string): void => {
    setContextMenu(null);
    const snippet = formatQuoteSnippet(overrideText || message.content);
    if (!snippet) return;
    setDraft((prev) => (prev.trim() ? `${prev.trimEnd()}\n\n${snippet}` : snippet));
    textareaRef.current?.focus();
  };

  const handleReusePrompt = (message: ChatMessage): void => {
    setContextMenu(null);
    if (message.role !== "user") return;
    setDraft(message.content);
    textareaRef.current?.focus();
  };

  const handleShareMessage = (message: ChatMessage): void => {
    setContextMenu(null);
    const snippet = formatShareableMessage(message);
    void copyTextToClipboard(snippet).then((ok) => {
      if (ok) {
        setCommandToast("Shareable Markdown copied");
      }
    });
  };

  const handleExportConversation = (): void => {
    setContextMenu(null);
    const activeSession = sessions.find((s) => s.id === activeId);
    const title = activeSession?.title ?? "chat-transcript";
    const slug =
      title
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, "-")
        .replace(/^-+|-+$/g, "") || "chat-transcript";
    const markdown = formatConversationMarkdown(title, messages);
    if (downloadMarkdownFile(`${slug}.md`, markdown)) {
      setCommandToast("Exported chat (.md)");
    } else {
      void copyTextToClipboard(markdown).then((ok) => {
        if (ok) {
          setCommandToast("Transcript Markdown copied");
        }
      });
    }
  };

  const handleMessageContextMenu = (
    event: ReactMouseEvent<HTMLDivElement>,
    message: ChatMessage,
  ): void => {
    event.preventDefault();
    const selectedText =
      typeof window !== "undefined" ? (window.getSelection()?.toString().trim() ?? "") : "";
    const menuWidth = 224;
    const menuHeight = 250;
    const maxX =
      typeof window !== "undefined"
        ? Math.max(8, window.innerWidth - menuWidth - 8)
        : event.clientX;
    const maxY =
      typeof window !== "undefined"
        ? Math.max(8, window.innerHeight - menuHeight - 8)
        : event.clientY;
    setContextMenu({
      message,
      x: Math.min(Math.max(8, event.clientX), maxX),
      y: Math.min(Math.max(8, event.clientY), maxY),
      selectedText,
    });
  };

  const handleHarnessApply = async (stageId: string): Promise<void> => {
    setHarnessActionBusy(true);
    setHarnessActionError(null);
    try {
      const updated = await harnessApi.apply(projectId, stageId);
      setHarnessStage((prev) => (prev ? { ...prev, status: updated.status } : null));
    } catch (err: unknown) {
      setHarnessActionError(
        err instanceof Error ? err.message : "Failed to apply staged update",
      );
    } finally {
      setHarnessActionBusy(false);
    }
  };

  const handleHarnessRollback = async (stageId: string): Promise<void> => {
    setHarnessActionBusy(true);
    setHarnessActionError(null);
    try {
      const updated = await harnessApi.rollback(projectId, stageId);
      setHarnessStage((prev) => (prev ? { ...prev, status: updated.status } : null));
    } catch (err: unknown) {
      setHarnessActionError(
        err instanceof Error ? err.message : "Failed to roll back staged update",
      );
    } finally {
      setHarnessActionBusy(false);
    }
  };

  const handleSend = async (): Promise<void> => {
    if (activeId === null || sending || harnessBusy) return;
    const text = draft.trim();
    if (!text) return;
    setSendError(null);

    if (chatMode === "verified_update") {
      setHarnessBusy(true);
      setHarnessActionError(null);
      setDraft("");
      logUiEvent({
        category: "harness.update",
        level: "INFO",
        component: "ChatWorkspace",
        message: "Running verified V5 update",
      });
      try {
        const res = await harnessApi.update(projectId, {
          prompt: text,
          session_key: activeId,
          mode: "update",
          stage_in_worktree: true,
        });
        setHarnessStage({
          promptText: text,
          response: res,
          status: "staged",
        });
        playAgentDoneSound();
      } catch (err: unknown) {
        setDraft(text);
        const msg =
          err instanceof Error ? err.message : "Verified update failed";
        setSendError(msg);
        logUiEvent({
          category: "harness.error",
          level: "ERROR",
          component: "ChatWorkspace",
          message: msg,
        });
      } finally {
        setHarnessBusy(false);
      }
      return;
    }

    setTimerSample({
      chatId: activeId,
      startedAt: persistentStartedAt ?? Date.now(),
      now: Date.now(),
    });
    setDraft("");
    stickToBottomRef.current = true;
    logUiEvent({
      category: "chat.send",
      level: "INFO",
      component: "ChatWorkspace",
      message: "Sending chat message",
    });
    try {
      await send(projectId, activeId, text, chatMode);
      playAgentDoneSound();
    } catch (err: unknown) {
      const latestMsgs =
        useChatsStore.getState().byProject[projectId]?.messages[activeId] ?? [];
      const persistedPrompt = latestMsgs.some(
        (message) => message.role === "user" && message.content === text,
      );
      if (!persistedPrompt) {
        setDraft(text);
      }
      const msg = err instanceof Error ? err.message : "Failed to send message";
      setSendError(msg);
      logUiEvent({
        category: "chat.error",
        level: "ERROR",
        component: "ChatWorkspace",
        message: msg,
      });
    }
  };

  const handleComposerKeyDown = (
    event: ReactKeyboardEvent<HTMLTextAreaElement>,
  ): void => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      void handleSend();
    }
  };

  const handleRetryApproval = async (
    payload: RetryApprovalRequest,
  ): Promise<void> => {
    if (!activeId) return;
    setSendError(null);
    try {
      const res = await chatsApi.retryApproval(projectId, activeId, payload);
      if (res.verification && res.assistant_message) {
        useChatsStore.setState((state) => ({
          verificationByMessageId: {
            ...state.verificationByMessageId,
            [res.assistant_message!.id]: res.verification!,
          },
        }));
      }
      await select(projectId, activeId);
    } catch (err) {
      setSendError(
        err instanceof Error ? err.message : "Retry approval request failed.",
      );
    }
  };

  const renderedMessages =
    messages.length > VIRTUALIZE_AFTER
      ? messages.slice(virtual.startIndex, virtual.endIndex)
      : messages;

  return (
    <div
      data-testid="chat-workspace"
      className={`relative flex min-h-0 flex-col overflow-visible bg-transparent text-foreground ${className ?? ""}`.trim()}
    >
      {/* Subtle Crimson Watermark Background */}
      <div
        aria-hidden="true"
        className="pointer-events-none absolute inset-0 z-0 flex items-center justify-center overflow-hidden select-none"
      >
        <img
          src="/gladron_core_logo.png"
          alt=""
          className="w-[30vmin] min-w-[180px] max-w-[340px] object-contain opacity-[0.13] drop-shadow-[0_0_32px_rgba(225,29,72,0.55)]"
        />
      </div>

      {/* Full-Width Message History */}
      <div
        ref={listRef}
        data-testid="chat-messages"
        onScroll={handleScroll}
        className="relative z-10 min-h-0 flex-1 overflow-y-auto px-4 py-3"
      >
        <div className="mx-auto flex w-full max-w-4xl flex-col">
          {hasMore && activeId !== null && (
            <div className="pb-2 text-center">
              <Button
                size="sm"
                variant="secondary"
                onClick={() => void loadMore(projectId, activeId).catch(() => undefined)}
              >
                Load earlier
              </Button>
            </div>
          )}

          {messages.length === 0 ? (
            <div className="gladron-welcome-glow my-8 flex flex-col items-center justify-center rounded-2xl border border-border/60 px-6 py-12 text-center">
              <p className="text-xs font-medium tracking-wide text-foreground/90">
                No messages yet. Instruct or ask anything about this project.
              </p>
            </div>
          ) : messages.length > VIRTUALIZE_AFTER ? (
            <div style={{ height: `${virtual.totalHeight}px`, position: "relative" }}>
              <div style={{ transform: `translateY(${virtual.offsetTop}px)` }}>
                {renderedMessages.map((message) => (
                  <div key={message.id}>
                    <MessageRow
                      message={message}
                      isCopied={copiedMessageId === message.id}
                      onOpenSettings={onOpenSettings}
                      onCopy={handleCopyMessage}
                      onQuote={handleQuoteMessage}
                      onReuse={handleReusePrompt}
                      onShare={handleShareMessage}
                      onContextMenu={handleMessageContextMenu}
                    />
                    {verificationByMessageId[message.id] && (
                      <TaskVerificationCard
                        verification={verificationByMessageId[message.id]!}
                        onRetryApproval={handleRetryApproval}
                      />
                    )}
                  </div>
                ))}
              </div>
            </div>
          ) : (
            renderedMessages.map((message) => (
              <div key={message.id}>
                <MessageRow
                  message={message}
                  isCopied={copiedMessageId === message.id}
                  onOpenSettings={onOpenSettings}
                  onCopy={handleCopyMessage}
                  onQuote={handleQuoteMessage}
                  onReuse={handleReusePrompt}
                  onShare={handleShareMessage}
                  onContextMenu={handleMessageContextMenu}
                />
                {verificationByMessageId[message.id] && (
                  <TaskVerificationCard
                    verification={verificationByMessageId[message.id]!}
                    onRetryApproval={handleRetryApproval}
                  />
                )}
              </div>
            ))
          )}

          {autoBuildStatus &&
            autoBuildStatus.phase !== "idle" &&
            autoBuildStatus.total_modules > 0 && (
            <div
              data-testid="autobuild-progress-strip"
              className="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-primary/40 bg-card/90 px-3.5 py-2 text-xs shadow-sm"
            >
              <div className="flex flex-wrap items-center gap-2">
                <Badge tone={autoBuildStatus.phase === "completed" ? "success" : autoBuildStatus.phase === "halted" ? "danger" : "info"}>
                  Auto-Build: {autoBuildStatus.phase}
                </Badge>
                <span className="font-mono text-[11px] text-foreground">
                  {autoBuildStatus.passed_modules}/{autoBuildStatus.total_modules} modules
                </span>
                {autoBuildStatus.current_module_title && (
                  <span className="text-[11px] text-muted">
                    · {autoBuildStatus.current_module_title} (att {autoBuildStatus.current_attempt})
                  </span>
                )}
                {autoBuildStatus.resume_at_utc && (
                  <span className="text-[11px] text-amber-300">
                    · Quota pause until {autoBuildStatus.resume_at_utc}
                  </span>
                )}
                {autoBuildStatus.active_wave_modules &&
                  autoBuildStatus.active_wave_modules.length > 1 && (
                    <Badge tone="info" data-testid="autobuild-wave-badge">
                      Parallel Wave: {autoBuildStatus.active_wave_modules.length}
                    </Badge>
                  )}
                {autoBuildStatus.parked_modules &&
                  autoBuildStatus.parked_modules.length > 0 && (
                    <Badge tone="warning" data-testid="autobuild-parked-badge">
                      Parked: {autoBuildStatus.parked_modules.length}
                    </Badge>
                  )}
              </div>
              <div className="flex items-center gap-1.5">
                {autoBuildStatus.phase === "building" && (
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={() =>
                      void planningApi
                        .controlAutoBuild(projectId, "pause")
                        .then(() => planningApi.getAutoBuildStatus(projectId))
                        .then(setAutoBuildStatus)
                        .catch(() => undefined)
                    }
                  >
                    Pause
                  </Button>
                )}
                {autoBuildStatus.phase === "quota_paused" && (
                  <Button
                    size="sm"
                    variant="primary"
                    onClick={() =>
                      void planningApi
                        .controlAutoBuild(projectId, "resume")
                        .then(() => planningApi.getAutoBuildStatus(projectId))
                        .then(setAutoBuildStatus)
                        .catch(() => undefined)
                    }
                  >
                    Resume
                  </Button>
                )}
              </div>
            </div>
          )}

          {sending && (
            <div
              data-testid="chat-working-indicator"
              role="status"
              aria-live="polite"
              className="mb-3 mr-auto flex max-w-[90%] items-center gap-2.5 rounded-xl border border-primary/30 bg-card px-3.5 py-2.5 font-mono text-[11px] text-foreground/90"
            >
              <span
                aria-hidden="true"
                className="h-2 w-2 shrink-0 animate-pulse rounded-full bg-primary"
              />
              <span>
                {taskStage
                  ? `[${taskStage.stage} · ${taskStage.attempt}/${taskStage.max_attempts}] ${taskStage.message} (${elapsedS}s)`
                  : chatMode === "agent"
                    ? `Agent is working on your project… (${elapsedS}s)`
                    : `Assistant is analyzing your project… (${elapsedS}s)`}
              </span>
            </div>
          )}
        </div>
      </div>

      {/* Floating Run Controls, Inline Attention Card & Antigravity Composer */}
      <div className="relative z-20 mx-auto w-full max-w-4xl shrink-0 overflow-visible px-4 pb-3 pt-1">
        {!hideRunControls && (
          <div
            data-testid="composer-run-controls"
            className="mb-2 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-border bg-card px-2.5 py-1.5"
          >
            <div className="flex flex-wrap items-center gap-1.5">
              <Button
                size="sm"
                variant="secondary"
                aria-label="Start / Resume"
                disabled={!canStart || commandBusy}
                onClick={() =>
                  void dispatchRunCommand(runState === "IDLE" ? "start" : "resume")
                }
              >
                <Play size={11} aria-hidden="true" />
                <span>Start / Resume</span>
              </Button>
              <Button
                size="sm"
                variant="primary"
                aria-label="Approve & next"
                disabled={!canApprove || commandBusy}
                onClick={() => void dispatchRunCommand("approve")}
              >
                <Check size={11} aria-hidden="true" />
                <span>Approve &amp; next</span>
              </Button>
              <Button
                size="sm"
                variant="secondary"
                aria-label="Pause"
                disabled={!canPause || commandBusy}
                onClick={() => void handlePauseControl()}
              >
                <Pause size={11} aria-hidden="true" />
                <span>Pause</span>
              </Button>
              <Button
                size="sm"
                variant="danger"
                aria-label="Emergency stop"
                disabled={!canStop || commandBusy}
                confirm={{
                  title: "Emergency Stop",
                  body: "Stop the active run cleanly right now?",
                }}
                onClick={() => void handleStopControl()}
              >
                <OctagonAlert size={11} aria-hidden="true" />
                <span>Emergency stop</span>
              </Button>
            </div>
            {commandToast && (
              <span role="status" className="text-[0.6875rem] font-medium text-muted">
                {commandToast}
              </span>
            )}
          </div>
        )}

        {hideRunControls && commandToast && (
          <div className="mb-1.5 flex justify-end">
            <span
              role="status"
              className="rounded-md border border-border/80 bg-card/90 px-2 py-0.5 text-[0.6875rem] font-medium text-muted"
            >
              {commandToast}
            </span>
          </div>
        )}

        {showAttentionCard && (
          <div
            data-testid="inline-attention-card"
            role="region"
            aria-label="Action required"
            className={`mb-2 rounded-xl border p-3 text-xs shadow-md ${
              activeFork !== null || pendingDecisions.length > 0
                ? "border-danger/70 bg-danger/10"
                : "border-warning/70 bg-warning/10"
            }`}
          >
            {activeFork ? (
              <div className="space-y-2">
                <div className="flex items-center justify-between gap-2">
                  <span className="font-semibold text-foreground">
                    Decision Needed: {activeFork.question}
                  </span>
                  {onOpenPlanDrawer && (
                    <button
                      type="button"
                      onClick={() => onOpenPlanDrawer("inception")}
                      className="text-[0.6875rem] font-medium text-primary hover:underline"
                    >
                      Open Plan &amp; Review
                    </button>
                  )}
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {activeFork.options.map((opt) => {
                    const selectedId =
                      forkSelections[activeFork.id] ??
                      activeFork.options.find((o) => o.recommended)?.id ??
                      activeFork.options[0]?.id;
                    const isSelected = selectedId === opt.id;
                    return (
                      <button
                        key={opt.id}
                        type="button"
                        onClick={() =>
                          setForkSelections((prev) => ({
                            ...prev,
                            [activeFork.id]: opt.id,
                          }))
                        }
                        className={`cursor-pointer rounded-lg border px-2.5 py-1.5 text-left transition-colors ${
                          isSelected
                            ? "border-primary bg-primary/20 text-foreground"
                            : "border-border bg-card text-muted hover:text-foreground"
                        }`}
                      >
                        <div className="font-medium text-foreground">
                          {opt.label}
                          {opt.recommended && (
                            <span className="ml-1.5 text-[0.625rem] text-success">
                              (Recommended)
                            </span>
                          )}
                        </div>
                        {opt.tradeoffs && (
                          <div className="text-[0.625rem] text-muted">{opt.tradeoffs}</div>
                        )}
                      </button>
                    );
                  })}
                </div>
                <div className="flex items-center gap-2">
                  <input
                    type="text"
                    aria-label="Optional decision note"
                    value={forkNotes[activeFork.id] ?? ""}
                    onChange={(event) =>
                      setForkNotes((prev) => ({
                        ...prev,
                        [activeFork.id]: event.target.value,
                      }))
                    }
                    placeholder="Optional note..."
                    className="min-w-0 flex-1 rounded border border-border bg-background px-2.5 py-1 text-xs text-foreground placeholder-muted focus:outline-none focus:ring-1 focus:ring-primary"
                  />
                  <Button
                    size="sm"
                    variant="primary"
                    loading={submittingForkId === activeFork.id}
                    onClick={() => void handleAnswerInlineFork()}
                  >
                    Submit decision
                  </Button>
                </div>
              </div>
            ) : runState === "AWAITING_APPROVAL" ? (
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="space-y-0.5">
                  <div className="font-semibold text-foreground">
                    Approval Required
                  </div>
                  <div className="text-[0.6875rem] text-muted">
                    Review the generated plan or module verification before advancing.
                  </div>
                </div>
                <div className="flex items-center gap-2">
                  {onOpenPlanDrawer && (
                    <Button
                      size="sm"
                      variant="secondary"
                      onClick={() => onOpenPlanDrawer("plan")}
                    >
                      Review in Plan &amp; Review
                    </Button>
                  )}
                  <Button
                    size="sm"
                    variant="primary"
                    disabled={commandBusy}
                    onClick={() => void dispatchRunCommand("approve")}
                  >
                    Approve &amp; continue
                  </Button>
                </div>
              </div>
            ) : (
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="space-y-0.5">
                  <div className="font-semibold text-foreground">
                    Decision Required
                  </div>
                  <div className="text-[0.6875rem] text-muted">
                    {pendingDecisions[0]?.summary ??
                      "Provide clarification in chat or open Plan & Review to continue."}
                  </div>
                </div>
                <div className="flex items-center gap-2">
                  {onOpenPlanDrawer && (
                    <Button
                      size="sm"
                      variant="secondary"
                      onClick={() => onOpenPlanDrawer("inception")}
                    >
                      Open Plan &amp; Review
                    </Button>
                  )}
                  <Button
                    size="sm"
                    variant="primary"
                    onClick={() => textareaRef.current?.focus()}
                  >
                    Answer in chat
                  </Button>
                </div>
              </div>
            )}
          </div>
        )}

        {harnessStage && (
          <HarnessStagedCard
            promptText={harnessStage.promptText}
            response={harnessStage.response}
            stageStatus={harnessStage.status}
            busy={harnessActionBusy}
            actionError={harnessActionError}
            onApply={(stageId) => void handleHarnessApply(stageId)}
            onRollback={(stageId) => void handleHarnessRollback(stageId)}
            onDismiss={() => {
              setHarnessStage(null);
              setHarnessActionError(null);
            }}
          />
        )}

        {sendError && (
          <p role="alert" className="pb-1.5 text-xs text-danger">
            {sendError}
          </p>
        )}

        {/* Antigravity Rounded Composer Box */}
        <div
          data-testid="chat-composer-box"
          className="gladron-composer-halo relative overflow-visible rounded-xl border border-border bg-card p-3 shadow-lg"
        >
          <textarea
            ref={textareaRef}
            aria-label="Message"
            rows={1}
            maxLength={MAX_MESSAGE_CHARS}
            value={draft}
            disabled={sending || harnessBusy || activeId === null}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={handleComposerKeyDown}
            placeholder={
              composerPlaceholder ??
              (chatMode === "verified_update"
                ? "Describe the verified change to stage & check… (Enter to send, Shift+Enter for newline)"
                : chatMode === "agent"
                  ? "Describe what you want (Turkish or English)… Prompt Model prepares the prompt, Coding Model implements it (Enter to send, Shift+Enter for newline)"
                  : "Ask anything about this project… (Enter to send, Shift+Enter for newline)")
            }
            className="min-h-[40px] max-h-36 w-full resize-none bg-transparent px-1.5 py-1 text-xs text-foreground placeholder-muted focus:outline-none disabled:opacity-60"
          />

          <div
            ref={composerToolbarRef}
            className="relative z-40 mt-2 flex flex-wrap items-center justify-between gap-2 overflow-visible border-t border-border/50 pt-2"
          >
            {/* Bottom-Left: Spec Trigger + Base Model + Effort Tier */}
            <div className="flex flex-wrap items-center gap-1.5">
              {onOpenPlanDrawer && (
                <button
                  type="button"
                  data-testid="composer-attach-spec-btn"
                  aria-label="Open Plan & Specification"
                  title="Open Plan & Specification"
                  onClick={() => onOpenPlanDrawer("inception")}
                  className="inline-flex h-6 w-6 cursor-pointer items-center justify-center rounded-md border border-border bg-raised text-muted transition-colors hover:border-primary/50 hover:text-foreground focus:outline-none focus-visible:ring-1 focus-visible:ring-primary"
                >
                  <Plus size={13} aria-hidden="true" />
                </button>
              )}

              {/* V6 Zero-Friction CLI Tool Selector */}
              <div className="relative">
                <select
                  aria-label="CLI Tool"
                  data-testid="composer-cli-tool-select"
                  value={unifiedProfile?.active_tool_id ?? "antigravity"}
                  onChange={(e) => {
                    const toolId = e.target.value;
                    const targetModel =
                      activeModelId ??
                      unifiedProfile?.primary_model ??
                      "gemini-3.8-flash-high";
                    void saveUnifiedProfile(projectId, {
                      tool_id: toolId,
                      model: targetModel,
                    })
                      .then(() => setCommandToast(`Switched CLI tool to ${toolId}`))
                      .catch(() => undefined);
                  }}
                  className="cursor-pointer rounded-md border border-border bg-raised px-2 py-1 text-[0.6875rem] font-medium text-foreground transition-colors hover:border-primary/50 focus:outline-none focus-visible:ring-1 focus-visible:ring-primary"
                >
                  {(() => {
                    const visibleTools = filterVisibleCliTools(cliTools, showExtraProviders);
                    const installedVisible = visibleTools.filter((t) => t.installed);
                    const fallbackTools = showExtraProviders
                      ? [
                          { tool_id: "antigravity", display_name: "Antigravity CLI" },
                          { tool_id: "gemini_cli", display_name: "Gemini CLI" },
                          { tool_id: "claude_code", display_name: "Claude Code" },
                          { tool_id: "codex", display_name: "Codex CLI" },
                          { tool_id: "opencode", display_name: "OpenCode" },
                        ]
                      : [
                          { tool_id: "antigravity", display_name: "Antigravity CLI" },
                          { tool_id: "gemini_cli", display_name: "Gemini CLI" },
                        ];
                    return (installedVisible.length > 0 ? installedVisible : fallbackTools).map(
                      (tool) => (
                        <option key={tool.tool_id} value={tool.tool_id}>
                          {tool.display_name}
                        </option>
                      ),
                    );
                  })()}
                </select>
              </div>

              {/* V6 One-Click Auto-Build Trigger (Pro mode only; Sıfırdan Proje lives in Sidebar) */}
              {advancedWorkspaceEnabled && (
                <button
                  type="button"
                  data-testid="composer-autobuild-trigger"
                  disabled={autoBuildBusy || draft.trim().length < 10}
                  onClick={() => void handleStartAutoBuild()}
                  title="Start zero-touch autonomous greenfield build from your prompt"
                  className="inline-flex cursor-pointer items-center gap-1 rounded-md border border-primary/40 bg-primary/10 px-2 py-1 text-[0.6875rem] font-medium text-primary transition-colors hover:bg-primary/20 disabled:cursor-not-allowed disabled:opacity-40"
                >
                  <span>{autoBuildBusy ? "Starting…" : "Auto-Build"}</span>
                </button>
              )}

              {/* Agent (Edit) Dual-Model Bar: Prompt Model + Coding Model with Use Defaults toggle */}
              {chatMode === "agent" && (() => {
                const useGlobalModels = projectModelTiers?.use_global_models ?? true;
                const activeTiers: ModelTiersProfile | PartialModelTiers | null = useGlobalModels
                  ? globalModelTiers
                  : (projectModelTiers?.effective ?? projectModelTiers?.overrides ?? globalModelTiers);

                const geminiModels = filterVisibleModels(
                  catalog?.models ?? [],
                  showExtraProviders,
                  geminiQuotaOnlyModels,
                )
                  .filter((m) => m.provider === "gemini")
                  .map((m) => m.id);
                const fallbackGeminiModels = [
                  "gemini-4-hydrogen",
                  "gemini-3.8-flash",
                  "gemini-3.6-flash",
                  "gemini-3.5-flash-lite",
                  "gemini-3.1-flash-lite",
                  "gemini-3-flash-preview",
                  "gemma-4-31b-it",
                  "gemma-4-26b-a4b-it",
                ];
                const geminiChoices =
                  geminiModels.length > 0 ? geminiModels : fallbackGeminiModels;

                const agyRawModels = [
                  ...(catalog?.models ?? [])
                    .filter((m) => m.provider === "antigravity_cli")
                    .map((m) => m.id),
                  ...BUILTIN_ANTIGRAVITY_MODELS.map((m) => m.id),
                ];
                const agyGroupsMap = new Map<
                  string,
                  { baseId: string; label: string; variants: Partial<Record<EffortTier, string>>; fallback: string }
                >();
                for (const id of agyRawModels) {
                  const lower = id.toLowerCase();
                  let tier: EffortTier | null = null;
                  let baseId = id;
                  for (const t of EFFORT_TIER_ORDER) {
                    if (lower.endsWith(`-${t}`)) {
                      tier = t;
                      baseId = id.slice(0, -(t.length + 1));
                      break;
                    }
                  }
                  const key = baseId.toLowerCase();
                  const existing = agyGroupsMap.get(key) ?? {
                    baseId,
                    label: baseId,
                    variants: {},
                    fallback: id,
                  };
                  if (tier) {
                    existing.variants[tier] = id;
                  }
                  agyGroupsMap.set(key, existing);
                }
                const agyGroups = Array.from(agyGroupsMap.values());

                const splitAgyModel = (modelId: string): { baseId: string; tier: EffortTier } => {
                  const lower = modelId.toLowerCase();
                  for (const t of EFFORT_TIER_ORDER) {
                    if (lower.endsWith(`-${t}`)) {
                      return { baseId: modelId.slice(0, -(t.length + 1)), tier: t };
                    }
                  }
                  return { baseId: modelId, tier: "high" };
                };

                const persistSlot = (
                  slot: "prompt" | "coder",
                  nextProvider: string,
                  nextModel: string,
                ): void => {
                  const base: PartialModelTiers = {
                    ...(projectModelTiers?.overrides ?? {}),
                  };
                  const entry = { provider: nextProvider, model: nextModel };
                  if (slot === "prompt") {
                    base.tier1_architect = entry;
                    base.tier3_reviewer = entry;
                  } else {
                    base.tier2_coder = entry;
                    base.tier4_fast = entry;
                  }
                  void saveProjectModelTiers(projectId, {
                    use_global_models: false,
                    tiers: base,
                  }).catch(() => undefined);
                };

                const renderSlot = (
                  slot: "prompt" | "coder",
                  label: string,
                  entry: { provider: string; model: string } | undefined,
                ): ReactElement => {
                  const rawProv = entry?.provider ?? "antigravity_cli";
                  const provider = rawProv === "gemini" ? "gemini" : "antigravity_cli";
                  const model =
                    entry?.model ??
                    (provider === "gemini"
                      ? geminiChoices[0] ?? "gemini-4-hydrogen"
                      : "gemini-4-hydrogen-high");
                  const agyParts = splitAgyModel(model);
                  const activeAgyGroup =
                    agyGroups.find(
                      (g) => g.baseId.toLowerCase() === agyParts.baseId.toLowerCase(),
                    ) ?? agyGroups[0];
                  const availableTiers = activeAgyGroup
                    ? EFFORT_TIER_ORDER.filter((t) => Boolean(activeAgyGroup.variants[t]))
                    : EFFORT_TIER_ORDER;

                  return (
                    <div
                      key={slot}
                      className={`inline-flex items-center gap-1 rounded-md border border-border/80 bg-raised/70 px-1.5 py-0.5 text-[0.6875rem] ${
                        useGlobalModels ? "opacity-75" : ""
                      }`}
                    >
                      <span className="font-medium text-muted">{label}:</span>
                      <select
                        aria-label={`${label} provider`}
                        data-testid={`composer-${slot}-provider`}
                        value={provider}
                        disabled={sending || harnessBusy}
                        onChange={(e) => {
                          const nextProv = e.target.value;
                          const nextModel =
                            nextProv === "gemini"
                              ? geminiChoices[0] ?? "gemini-4-hydrogen"
                              : "gemini-4-hydrogen-high";
                          persistSlot(slot, nextProv, nextModel);
                        }}
                        className="cursor-pointer rounded bg-surface px-1 py-0.5 text-[0.6875rem] text-foreground focus:outline-none"
                      >
                        <option value="antigravity_cli">Antigravity</option>
                        <option value="gemini">Google API</option>
                      </select>

                      {provider === "gemini" ? (
                        <select
                          aria-label={`${label} Google API model`}
                          data-testid={`composer-${slot}-model`}
                          value={geminiChoices.includes(model) ? model : geminiChoices[0] ?? model}
                          disabled={sending || harnessBusy}
                          onChange={(e) => persistSlot(slot, "gemini", e.target.value)}
                          className="max-w-[145px] cursor-pointer rounded bg-surface px-1 py-0.5 text-[0.6875rem] text-foreground focus:outline-none"
                        >
                          {geminiChoices.map((id) => (
                            <option key={id} value={id}>
                              {id}
                            </option>
                          ))}
                        </select>
                      ) : (
                        <>
                          <select
                            aria-label={`${label} Antigravity model`}
                            data-testid={`composer-${slot}-model`}
                            value={activeAgyGroup?.baseId ?? agyParts.baseId}
                            disabled={sending || harnessBusy}
                            onChange={(e) => {
                              const nextBase = e.target.value;
                              const grp = agyGroups.find((g) => g.baseId === nextBase);
                              const nextFull =
                                grp?.variants[agyParts.tier] ??
                                grp?.variants.high ??
                                grp?.fallback ??
                                `${nextBase}-${agyParts.tier}`;
                              persistSlot(slot, "antigravity_cli", nextFull);
                            }}
                            className="max-w-[130px] cursor-pointer rounded bg-surface px-1 py-0.5 text-[0.6875rem] text-foreground focus:outline-none"
                          >
                            {agyGroups.map((g) => (
                              <option key={g.baseId} value={g.baseId}>
                                {g.label}
                              </option>
                            ))}
                          </select>
                          <select
                            aria-label={`${label} effort`}
                            data-testid={`composer-${slot}-effort`}
                            value={
                              availableTiers.includes(agyParts.tier)
                                ? agyParts.tier
                                : availableTiers[0] ?? "high"
                            }
                            disabled={sending || harnessBusy}
                            onChange={(e) => {
                              const nextTier = e.target.value as EffortTier;
                              const nextFull =
                                activeAgyGroup?.variants[nextTier] ??
                                `${activeAgyGroup?.baseId ?? agyParts.baseId}-${nextTier}`;
                              persistSlot(slot, "antigravity_cli", nextFull);
                            }}
                            className="cursor-pointer rounded bg-surface px-1 py-0.5 text-[0.6875rem] text-muted focus:outline-none"
                          >
                            {availableTiers.map((t) => (
                              <option key={t} value={t}>
                                {EFFORT_TIER_LABELS[t]}
                              </option>
                            ))}
                          </select>
                        </>
                      )}
                    </div>
                  );
                };

                return (
                  <div
                    data-testid="composer-dual-model-bar"
                    className="flex flex-wrap items-center gap-1.5"
                  >
                    <label
                      className="inline-flex cursor-pointer items-center gap-1 rounded-md border border-border/70 bg-raised/50 px-1.5 py-0.5 text-[0.6875rem] text-muted hover:text-foreground"
                      title="Use global default models from Settings"
                    >
                      <input
                        type="checkbox"
                        data-testid="composer-use-default-models"
                        checked={useGlobalModels}
                        disabled={sending || harnessBusy}
                        onChange={(e) => {
                          const nextUseGlobal = e.target.checked;
                          void saveProjectModelTiers(projectId, {
                            use_global_models: nextUseGlobal,
                            tiers: nextUseGlobal ? {} : (projectModelTiers?.overrides ?? {}),
                          }).catch(() => undefined);
                        }}
                        className="h-3 w-3 accent-primary"
                      />
                      <span>Defaults</span>
                    </label>
                    {renderSlot("prompt", "Prompt", activeTiers?.tier1_architect ?? undefined)}
                    {renderSlot("coder", "Code", activeTiers?.tier2_coder ?? undefined)}
                  </div>
                );
              })()}

              {/* Ask mode keeps manual model picker. */}
              {chatMode !== "agent" && (
                <>
                  {/* Base Model Popover */}
                  <div className="relative">
                    <button
                      type="button"
                      data-testid="composer-base-model-trigger"
                      aria-haspopup="listbox"
                      aria-expanded={openPopover === "model"}
                      onClick={() =>
                        setOpenPopover((prev) => (prev === "model" ? null : "model"))
                      }
                      className="inline-flex cursor-pointer items-center gap-1.5 rounded-md border border-border bg-raised px-2.5 py-1 text-[0.6875rem] font-medium text-foreground transition-colors hover:border-primary/50 focus:outline-none focus-visible:ring-1 focus-visible:ring-primary"
                    >
                      <span>{activeGroup ? activeGroup.baseLabel : "Configure Model"}</span>
                      <ChevronUp size={11} className="text-muted" aria-hidden="true" />
                    </button>

                    {openPopover === "model" && (
                      <div
                        role="listbox"
                        aria-label="Base Model"
                        data-testid="composer-base-model-popover"
                        className="absolute bottom-full left-0 z-50 mb-1.5 min-w-[200px] rounded-xl border border-border bg-card p-1 shadow-xl"
                      >
                        {modelGroups.length === 0 ? (
                          <button
                            type="button"
                            onClick={() => {
                              setOpenPopover(null);
                              onOpenSettings?.("models");
                            }}
                            className="w-full cursor-pointer rounded-lg px-2.5 py-1.5 text-left text-xs text-primary hover:bg-raised"
                          >
                            Open Model Settings…
                          </button>
                        ) : (
                          modelGroups.map((group) => {
                            const selected =
                              activeGroup?.baseId.toLowerCase() ===
                              group.baseId.toLowerCase();
                            return (
                              <button
                                key={group.baseId}
                                type="button"
                                role="option"
                                aria-selected={selected}
                                onClick={() => handleSelectBaseModel(group)}
                                className={`flex w-full cursor-pointer items-center justify-between rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors ${
                                  selected
                                    ? "bg-primary/15 font-medium text-foreground"
                                    : "text-muted hover:bg-raised hover:text-foreground"
                                }`}
                              >
                                <span>{group.baseLabel}</span>
                                {selected && (
                                  <Check size={12} className="text-primary" aria-hidden="true" />
                                )}
                              </button>
                            );
                          })
                        )}
                      </div>
                    )}
                  </div>

                  {/* Adjacent Effort Tier Popover */}
                  {activeGroup && activeGroup.tiers.length > 0 && (
                    <div className="relative">
                      <button
                        type="button"
                        data-testid="composer-effort-tier-trigger"
                        aria-haspopup="listbox"
                        aria-expanded={openPopover === "tier"}
                        onClick={() =>
                          setOpenPopover((prev) => (prev === "tier" ? null : "tier"))
                        }
                        className="inline-flex cursor-pointer items-center gap-1 rounded-md border border-border bg-raised px-2 py-1 text-[0.6875rem] font-medium text-muted transition-colors hover:border-primary/50 hover:text-foreground focus:outline-none focus-visible:ring-1 focus-visible:ring-primary"
                      >
                        <SlidersHorizontal size={11} aria-hidden="true" />
                        <span>{activeTier ? EFFORT_TIER_LABELS[activeTier] : "Tier"}</span>
                        <ChevronUp size={11} aria-hidden="true" />
                      </button>

                      {openPopover === "tier" && (
                        <div
                          role="listbox"
                          aria-label="Effort Tier"
                          data-testid="composer-effort-tier-popover"
                          className="absolute bottom-full left-0 z-50 mb-1.5 min-w-[120px] rounded-xl border border-border bg-card p-1 shadow-xl"
                        >
                          {activeGroup.tiers.map((tier) => {
                            const selected = activeTier === tier;
                            return (
                              <button
                                key={tier}
                                type="button"
                                role="option"
                                aria-selected={selected}
                                onClick={() => handleSelectTier(tier)}
                                className={`flex w-full cursor-pointer items-center justify-between rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors ${
                                  selected
                                    ? "bg-primary/15 font-medium text-foreground"
                                    : "text-muted hover:bg-raised hover:text-foreground"
                                }`}
                              >
                                <span>{EFFORT_TIER_LABELS[tier]}</span>
                                {selected && (
                                  <Check size={12} className="text-primary" aria-hidden="true" />
                                )}
                              </button>
                            );
                          })}
                        </div>
                      )}
                    </div>
                  )}
                </>
              )}

              {chatMode === "agent" &&
                sending &&
                typeof taskStage?.detail?.active_model === "string" &&
                taskStage.detail.active_model.trim() && (
                  <span
                    data-testid="composer-active-agent-model"
                    className="inline-flex items-center gap-1.5 rounded-md border border-border/70 bg-raised/70 px-2 py-1 font-mono text-[0.6875rem] text-muted"
                  >
                    <span
                      aria-hidden="true"
                      className="h-1.5 w-1.5 animate-pulse rounded-full bg-primary"
                    />
                    <span>{taskStage.detail.active_model}</span>
                  </span>
                )}
            </div>

            {/* Bottom-Right: Execution Mode Popover, Policy Popover, Char Count, Send */}
            <div className="flex flex-wrap items-center gap-1.5">
              {/* Execution Mode Popover */}
              <div className="relative">
                <button
                  type="button"
                  data-testid="composer-mode-trigger"
                  aria-haspopup="listbox"
                  aria-expanded={openPopover === "mode"}
                  disabled={sending || harnessBusy}
                  onClick={() =>
                    setOpenPopover((prev) => (prev === "mode" ? null : "mode"))
                  }
                  className="inline-flex cursor-pointer items-center gap-1 rounded-md border border-border bg-raised px-2.5 py-1 text-[0.6875rem] font-medium text-foreground transition-colors hover:border-primary/50 focus:outline-none focus-visible:ring-1 focus-visible:ring-primary disabled:opacity-50"
                >
                  <span>
                    {chatMode === "verified_update"
                      ? "Verified Update (V5)"
                      : chatMode === "agent"
                        ? "Agent (Edit)"
                        : "Ask (Read-only)"}
                  </span>
                  <ChevronUp size={11} className="text-muted" aria-hidden="true" />
                </button>

                {openPopover === "mode" && (
                  <div
                    role="listbox"
                    aria-label="Chat execution mode"
                    data-testid="composer-mode-popover"
                    className="absolute bottom-full right-0 z-50 mb-1.5 min-w-[210px] rounded-xl border border-border bg-card p-1 shadow-xl"
                  >
                    {advancedWorkspaceEnabled && (
                      <button
                        type="button"
                        role="option"
                        data-testid="chat-mode-verified-update"
                        aria-selected={chatMode === "verified_update"}
                        onClick={() => {
                          setChatMode("verified_update");
                          setOpenPopover(null);
                        }}
                        className={`flex w-full cursor-pointer items-center justify-between rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors ${
                          chatMode === "verified_update"
                            ? "bg-primary/15 font-medium text-foreground"
                            : "text-muted hover:bg-raised hover:text-foreground"
                        }`}
                      >
                        <span>Verified Update (V5)</span>
                        {chatMode === "verified_update" && (
                          <Check size={12} className="text-primary" aria-hidden="true" />
                        )}
                      </button>
                    )}
                    <button
                      type="button"
                      role="option"
                      data-testid="chat-mode-agent"
                      aria-selected={chatMode === "agent"}
                      onClick={() => {
                        setChatMode("agent");
                        setOpenPopover(null);
                      }}
                      className={`flex w-full cursor-pointer items-center justify-between rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors ${
                        chatMode === "agent"
                          ? "bg-primary/15 font-medium text-foreground"
                          : "text-muted hover:bg-raised hover:text-foreground"
                      }`}
                    >
                      <span>Agent (Edit)</span>
                      {chatMode === "agent" && (
                        <Check size={12} className="text-primary" aria-hidden="true" />
                      )}
                    </button>
                    <button
                      type="button"
                      role="option"
                      data-testid="chat-mode-ask"
                      aria-selected={chatMode === "ask"}
                      onClick={() => {
                        setChatMode("ask");
                        setOpenPopover(null);
                      }}
                      className={`flex w-full cursor-pointer items-center justify-between rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors ${
                        chatMode === "ask"
                          ? "bg-primary/15 font-medium text-foreground"
                          : "text-muted hover:bg-raised hover:text-foreground"
                      }`}
                    >
                      <span>Ask (Read-only)</span>
                      {chatMode === "ask" && (
                        <Check size={12} className="text-primary" aria-hidden="true" />
                      )}
                    </button>
                  </div>
                )}
              </div>

              {/* Auto-pilot Policy Popover (Turbo vs Manual Review) */}
              <div className="relative">
                <button
                  type="button"
                  data-testid="composer-policy-trigger"
                  aria-haspopup="listbox"
                  aria-expanded={openPopover === "policy"}
                  onClick={() =>
                    setOpenPopover((prev) => (prev === "policy" ? null : "policy"))
                  }
                  className={`inline-flex cursor-pointer items-center gap-1 rounded-md border px-2.5 py-1 text-[0.6875rem] font-medium transition-colors focus:outline-none focus-visible:ring-1 focus-visible:ring-primary ${
                    autoPilot
                      ? "border-primary/50 bg-primary/15 text-foreground"
                      : "border-border bg-raised text-muted hover:text-foreground"
                  }`}
                >
                  <Shield size={11} aria-hidden="true" />
                  <span>{autoPilot ? "Turbo" : "Manual"}</span>
                  <ChevronUp size={11} aria-hidden="true" />
                </button>

                {openPopover === "policy" && (
                  <div
                    role="listbox"
                    aria-label="Execution policy"
                    data-testid="composer-policy-popover"
                    className="absolute bottom-full right-0 z-50 mb-1.5 min-w-[200px] rounded-xl border border-border bg-card p-1 shadow-xl"
                  >
                    <button
                      type="button"
                      role="option"
                      data-testid="policy-option-turbo"
                      aria-selected={autoPilot}
                      onClick={() => void handleToggleAutopilot(true)}
                      className={`flex w-full cursor-pointer items-center justify-between rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors ${
                        autoPilot
                          ? "bg-primary/15 font-medium text-foreground"
                          : "text-muted hover:bg-raised hover:text-foreground"
                      }`}
                    >
                      <span>Turbo (Auto-pilot)</span>
                      {autoPilot && (
                        <Check size={12} className="text-primary" aria-hidden="true" />
                      )}
                    </button>
                    <button
                      type="button"
                      role="option"
                      data-testid="policy-option-manual"
                      aria-selected={!autoPilot}
                      onClick={() => void handleToggleAutopilot(false)}
                      className={`flex w-full cursor-pointer items-center justify-between rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors ${
                        !autoPilot
                          ? "bg-primary/15 font-medium text-foreground"
                          : "text-muted hover:bg-raised hover:text-foreground"
                      }`}
                    >
                      <span>Manual Review</span>
                      {!autoPilot && (
                        <Check size={12} className="text-primary" aria-hidden="true" />
                      )}
                    </button>
                  </div>
                )}
              </div>

              <span
                data-testid="char-counter"
                className={`px-1 text-[0.625rem] ${
                  draft.length > MAX_MESSAGE_CHARS ? "text-danger" : "text-muted"
                }`}
              >
                {draft.length} / {MAX_MESSAGE_CHARS}
              </span>

              <Button
                size="sm"
                variant="primary"
                disabled={sending || harnessBusy || activeId === null || !draft.trim()}
                onClick={() => void handleSend()}
              >
                {harnessBusy ? "Verifying…" : sending ? "Working…" : "Send"}
              </Button>
            </div>
          </div>
        </div>
      </div>

      {contextMenu && (
        <div
          ref={contextMenuRef}
          role="menu"
          aria-label="Message actions"
          data-testid="message-context-menu"
          style={{ left: `${contextMenu.x}px`, top: `${contextMenu.y}px` }}
          className="fixed z-50 min-w-[210px] rounded-xl border border-border bg-card p-1 text-xs shadow-2xl"
        >
          {contextMenu.selectedText.length > 0 && (
            <button
              type="button"
              role="menuitem"
              data-testid="ctx-copy-selection"
              onClick={() => handleCopySelection(contextMenu.selectedText)}
              className="flex w-full cursor-pointer items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-foreground transition-colors hover:bg-raised"
            >
              <Copy size={12} className="text-muted" aria-hidden="true" />
              <span>Copy selection</span>
            </button>
          )}
          <button
            type="button"
            role="menuitem"
            data-testid="ctx-copy-message"
            onClick={() => handleCopyMessage(contextMenu.message)}
            className="flex w-full cursor-pointer items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-foreground transition-colors hover:bg-raised"
          >
            <Copy size={12} className="text-muted" aria-hidden="true" />
            <span>Copy message</span>
          </button>
          <button
            type="button"
            role="menuitem"
            data-testid="ctx-quote-message"
            onClick={() =>
              handleQuoteMessage(
                contextMenu.message,
                contextMenu.selectedText || undefined,
              )
            }
            className="flex w-full cursor-pointer items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-foreground transition-colors hover:bg-raised"
          >
            <Quote size={12} className="text-muted" aria-hidden="true" />
            <span>Quote / Reply</span>
          </button>
          {contextMenu.message.role === "user" && (
            <button
              type="button"
              role="menuitem"
              data-testid="ctx-reuse-prompt"
              onClick={() => handleReusePrompt(contextMenu.message)}
              className="flex w-full cursor-pointer items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-foreground transition-colors hover:bg-raised"
            >
              <Pencil size={12} className="text-muted" aria-hidden="true" />
              <span>Reuse / Edit prompt</span>
            </button>
          )}
          <div className="my-1 border-t border-border/60" />
          <button
            type="button"
            role="menuitem"
            data-testid="ctx-share-message"
            onClick={() => handleShareMessage(contextMenu.message)}
            className="flex w-full cursor-pointer items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-foreground transition-colors hover:bg-raised"
          >
            <Share2 size={12} className="text-muted" aria-hidden="true" />
            <span>Share / Export</span>
          </button>
          <button
            type="button"
            role="menuitem"
            data-testid="ctx-export-chat"
            onClick={handleExportConversation}
            className="flex w-full cursor-pointer items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-foreground transition-colors hover:bg-raised"
          >
            <Download size={12} className="text-muted" aria-hidden="true" />
            <span>Export chat (.md)</span>
          </button>
        </div>
      )}
    </div>
  );
}

function MessageActionBar({
  message,
  isCopied,
  onCopy,
  onQuote,
  onReuse,
  onShare,
}: {
  message: ChatMessage;
  isCopied: boolean;
  onCopy: (message: ChatMessage) => void;
  onQuote: (message: ChatMessage) => void;
  onReuse: (message: ChatMessage) => void;
  onShare: (message: ChatMessage) => void;
}): ReactElement {
  return (
    <div
      className={`flex items-center gap-1 transition-opacity ${
        isCopied
          ? "opacity-100"
          : "opacity-0 group-hover:opacity-100 focus-within:opacity-100"
      }`}
    >
      <button
        type="button"
        data-testid={`msg-copy-${message.id}`}
        aria-label={isCopied ? "Copied" : "Copy message"}
        title={isCopied ? "Copied" : "Copy message"}
        onClick={() => onCopy(message)}
        className="inline-flex cursor-pointer items-center gap-1 rounded px-1.5 py-0.5 text-[0.625rem] text-muted transition-colors hover:bg-raised hover:text-foreground focus:outline-none focus-visible:ring-1 focus-visible:ring-primary"
      >
        {isCopied ? (
          <>
            <Check size={11} className="text-success" aria-hidden="true" />
            <span className="text-success">Copied</span>
          </>
        ) : (
          <Copy size={11} aria-hidden="true" />
        )}
      </button>
      <button
        type="button"
        data-testid={`msg-quote-${message.id}`}
        aria-label="Quote message"
        title="Quote / Reply"
        onClick={() => onQuote(message)}
        className="inline-flex cursor-pointer items-center rounded px-1.5 py-0.5 text-[0.625rem] text-muted transition-colors hover:bg-raised hover:text-foreground focus:outline-none focus-visible:ring-1 focus-visible:ring-primary"
      >
        <Quote size={11} aria-hidden="true" />
      </button>
      {message.role === "user" && (
        <button
          type="button"
          data-testid={`msg-reuse-${message.id}`}
          aria-label="Reuse prompt"
          title="Reuse / Edit prompt"
          onClick={() => onReuse(message)}
          className="inline-flex cursor-pointer items-center rounded px-1.5 py-0.5 text-[0.625rem] text-muted transition-colors hover:bg-raised hover:text-foreground focus:outline-none focus-visible:ring-1 focus-visible:ring-primary"
        >
          <Pencil size={11} aria-hidden="true" />
        </button>
      )}
      <button
        type="button"
        data-testid={`msg-share-${message.id}`}
        aria-label="Share message"
        title="Share / Export"
        onClick={() => onShare(message)}
        className="inline-flex cursor-pointer items-center rounded px-1.5 py-0.5 text-[0.625rem] text-muted transition-colors hover:bg-raised hover:text-foreground focus:outline-none focus-visible:ring-1 focus-visible:ring-primary"
      >
        <Share2 size={11} aria-hidden="true" />
      </button>
    </div>
  );
}

function MessageRow({
  message,
  isCopied,
  onOpenSettings,
  onCopy,
  onQuote,
  onReuse,
  onShare,
  onContextMenu,
}: {
  message: ChatMessage;
  isCopied: boolean;
  onOpenSettings?: ((tab?: "models") => void) | undefined;
  onCopy: (message: ChatMessage) => void;
  onQuote: (message: ChatMessage) => void;
  onReuse: (message: ChatMessage) => void;
  onShare: (message: ChatMessage) => void;
  onContextMenu: (event: ReactMouseEvent<HTMLDivElement>, message: ChatMessage) => void;
}): ReactElement {
  if (message.role === "system") {
    const isPreflightBlocked = message.content.includes("[PRE-FLIGHT BLOCKED]");
    return (
      <div
        data-testid={
          isPreflightBlocked
            ? `preflight-blocked-message-${message.id}`
            : `chat-message-${message.id}`
        }
        role="note"
        onContextMenu={(event) => onContextMenu(event, message)}
        className={`group select-text mb-3 rounded-xl border p-3 text-xs ${
          isPreflightBlocked
            ? "border-amber-500/70 bg-amber-500/10"
            : "border-warning bg-raised"
        }`}
      >
        <div className="mb-1 flex items-center justify-between gap-2 text-[0.625rem] uppercase tracking-wider text-warning">
          <div className="flex items-center gap-2">
            <span>
              {isPreflightBlocked
                ? "0 tokens spent — Blocked before model call"
                : "System notice"}
            </span>
            <time>{formatTime(message.created_at)}</time>
          </div>
          <MessageActionBar
            message={message}
            isCopied={isCopied}
            onCopy={onCopy}
            onQuote={onQuote}
            onReuse={onReuse}
            onShare={onShare}
          />
        </div>
        <SafeMarkdown source={message.content} />
        <button
          type="button"
          onClick={() => onOpenSettings?.("models")}
          className="mt-1.5 text-xs font-medium text-primary hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-primary"
        >
          {isPreflightBlocked ? "Open Settings / Deep Scan" : "Open Settings → Models"}
        </button>
      </div>
    );
  }

  const isUser = message.role === "user";
  const isSendingOptimistic = message.id.startsWith("optimistic-");

  if (isUser) {
    return (
      <div
        data-testid={`chat-message-${message.id}`}
        onContextMenu={(event) => onContextMenu(event, message)}
        className="group select-text mb-3.5 ml-auto max-w-[85%] rounded-xl border border-primary/35 bg-primary/10 px-3.5 py-3 transition-colors duration-150"
      >
        <div className="mb-1 flex flex-wrap items-center justify-between gap-2 text-[0.625rem] text-muted">
          <MessageActionBar
            message={message}
            isCopied={isCopied}
            onCopy={onCopy}
            onQuote={onQuote}
            onReuse={onReuse}
            onShare={onShare}
          />
          <div className="flex flex-wrap items-center justify-end gap-2">
            <span className="font-semibold uppercase tracking-wider text-foreground">
              You
            </span>
            <time>{formatTime(message.created_at)}</time>
            {isSendingOptimistic && <Badge tone="neutral">Sending…</Badge>}
          </div>
        </div>
        <div className="select-text max-w-none text-xs leading-relaxed text-foreground">
          <SafeMarkdown source={message.content} />
        </div>
      </div>
    );
  }

  return (
    <div
      data-testid={`chat-message-${message.id}`}
      onContextMenu={(event) => onContextMenu(event, message)}
      className="group select-text mb-3.5 mr-auto max-w-[90%] rounded-xl border border-border bg-card px-4 py-3.5 transition-colors duration-150"
    >
      <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2 text-[0.625rem] text-muted">
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-semibold uppercase tracking-wider text-foreground">
            Assistant
          </span>
          <time>{formatTime(message.created_at)}</time>
          {message.used_fallback && <Badge tone="warning">Quota fallback</Badge>}
        </div>
        <MessageActionBar
          message={message}
          isCopied={isCopied}
          onCopy={onCopy}
          onQuote={onQuote}
          onReuse={onReuse}
          onShare={onShare}
        />
      </div>
      <div className="select-text max-w-none text-xs leading-relaxed text-foreground">
        <SafeMarkdown source={message.content} />
      </div>
    </div>
  );
}
