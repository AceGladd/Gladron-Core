/**
 * SettingsModal, Onboarding, and MiniWidget components.
 *
 * Provides application configuration modal (Providers with secret masking,
 * Custom endpoint validation, Models & routing, Worker probes & priority,
 * Safety modes, Daily budget, and Doctor diagnostics), multi-step live Onboarding wizard,
 * and a compact 320x140 MiniWidget without navigation chrome.
 */

import {
  useEffect,
  useId,
  useState,
} from "react";
import type { ReactElement } from "react";

import {
  codemap as codemapApi,
  control as controlApi,
  doctor as doctorApi,
  llm as llmApi,
} from "../../api/endpoints";
import type {
  PrivacyConfig,
  ProbeResult,
  RouteEntry,
} from "../../api/types";
import { useProjectsStore } from "../../store/projects";
import { useRunStore } from "../../store/run";
import { useSettingsStore } from "../../store/settings";
import {
  Badge,
  Button,
  Card,
  EmptyState,
} from "../ui/primitives";
import { Modal, Tabs, type TabItem } from "../ui/primitives2";

// ============================================================================
// Types & Interfaces
// ============================================================================

export const BUILTIN_PROVIDERS = [
  "openai",
  "groq",
  "gemini",
  "anthropic",
  "ollama",
] as const;

export type BuiltinProvider = (typeof BUILTIN_PROVIDERS)[number];

export interface CustomEndpointData {
  name: string;
  baseUrl: string;
  keyName?: string | undefined;
  keyless?: boolean | undefined;
  confirmedRemote?: boolean | undefined;
}

export interface CustomEndpointValidationResult {
  valid: boolean;
  errors: Record<string, string>;
}

export interface DoctorCheckItem {
  check: string;
  status: "OK" | "WARN" | "FAIL";
  cause?: string | undefined;
  fix_command?: string | undefined;
}

export interface SafetyModesConfig {
  mutation_mode: "off" | "warn" | "block";
  red_team: "off" | "advisory" | "block_high";
  visual_gate: "off" | "auto" | "on";
  strict_mode: boolean;
}

export interface SettingsModalProps {
  open: boolean;
  onClose: () => void;
  projectId?: string | undefined;
  defaultTab?:
    | "providers"
    | "custom"
    | "models"
    | "workers"
    | "safety"
    | "budget"
    | "doctor"
    | undefined;
  hasCustomEndpointApi?: boolean | undefined;
  hasSafetyModesApi?: boolean | undefined;
  hasBudgetEditEndpoint?: boolean | undefined;
  hasDoctorEndpoint?: boolean | undefined;
  className?: string | undefined;
}

export interface OnboardingProps {
  projectId?: string | undefined;
  onComplete?: (() => void) | undefined;
  hasDoctorEndpoint?: boolean | undefined;
  className?: string | undefined;
}

export interface MiniWidgetProps {
  projectId?: string | undefined;
  forceRender?: boolean | undefined;
  initialRunState?: string | undefined;
  initialModuleTitle?: string | undefined;
  initialAttempt?: number | undefined;
  className?: string | undefined;
}

// ============================================================================
// Validation Helpers
// ============================================================================

const CUSTOM_ENDPOINT_RE = /^[a-z][a-z0-9_-]{1,30}$/;

export function validateCustomEndpoint(
  endpoint: CustomEndpointData
): CustomEndpointValidationResult {
  const errors: Record<string, string> = {};

  // 1. Name validation
  if (!endpoint.name || !CUSTOM_ENDPOINT_RE.test(endpoint.name)) {
    errors["name"] = "Name must match ^[a-z][a-z0-9_-]{1,30}$";
  } else if (
    BUILTIN_PROVIDERS.includes(endpoint.name as BuiltinProvider)
  ) {
    errors["name"] = `Name '${endpoint.name}' collides with built-in provider name`;
  }

  // 2. Base URL validation
  if (!endpoint.baseUrl || endpoint.baseUrl.trim().length === 0) {
    errors["baseUrl"] = "Base URL is required";
  } else {
    try {
      const parsed = new URL(endpoint.baseUrl);
      const host = parsed.hostname.toLowerCase();
      const isLoopback =
        host === "localhost" ||
        host === "127.0.0.1" ||
        host === "::1" ||
        host === "[::1]";

      if (parsed.username || parsed.password) {
        errors["baseUrl"] = "URL must not contain user credentials";
      }

      if (parsed.search) {
        errors["baseUrl"] = "URL must not contain query parameters";
      }

      if (!isLoopback) {
        if (parsed.protocol !== "https:") {
          errors["baseUrl"] = "Non-loopback URL must use HTTPS";
        }
        if (!endpoint.confirmedRemote) {
          errors["confirmedRemote"] =
            "Must confirm sending data to a remote server that is not this computer";
        }
      } else {
        if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
          errors["baseUrl"] = "Loopback URL must use HTTP or HTTPS";
        }
      }
    } catch {
      errors["baseUrl"] = "Invalid URL format";
    }
  }

  return {
    valid: Object.keys(errors).length === 0,
    errors,
  };
}

function defaultModelForProvider(provider: string): string {
  if (provider === "anthropic") return "claude-3-5-sonnet-20241022";
  if (provider === "openai") return "gpt-4o";
  if (provider === "groq") return "llama-3.3-70b-versatile";
  if (provider === "gemini") return "gemini-1.5-pro";
  if (provider === "ollama") return "llama3.1";
  return "default";
}

// ============================================================================
// SettingsModal Component
// ============================================================================

export function SettingsModal({
  open,
  onClose,
  projectId = "default",
  defaultTab = "providers",
  hasCustomEndpointApi = false,
  hasSafetyModesApi = false,
  hasBudgetEditEndpoint = false,
  hasDoctorEndpoint = false,
  className,
}: SettingsModalProps): ReactElement | null {
  const [activeTab, setActiveTab] = useState<string>(defaultTab);

  // Settings Store bindings
  const vaultKeys = useSettingsStore((s) => s.vaultKeys);
  const models = useSettingsStore((s) => s.models);
  const routes = useSettingsStore((s) => s.routes);
  const privacy = useSettingsStore((s) => s.privacy);
  const budget = useSettingsStore((s) => s.budget);
  const workersProbe = useSettingsStore((s) => s.workersProbe);
  const workersPriority = useSettingsStore((s) => s.workersPriority);
  const hooksStatus = useSettingsStore((s) => s.hooksStatus);
  const doctorResults = useSettingsStore((s) => s.doctorResults);

  const loadVault = useSettingsStore((s) => s.loadVault);
  const putKey = useSettingsStore((s) => s.putKey);
  const deleteKey = useSettingsStore((s) => s.deleteKey);
  const loadModels = useSettingsStore((s) => s.loadModels);
  const loadRoutes = useSettingsStore((s) => s.loadRoutes);
  const saveRoutes = useSettingsStore((s) => s.saveRoutes);
  const loadPrivacy = useSettingsStore((s) => s.loadPrivacy);
  const savePrivacy = useSettingsStore((s) => s.savePrivacy);
  const loadBudget = useSettingsStore((s) => s.loadBudget);
  const loadWorkersProbe = useSettingsStore((s) => s.loadWorkersProbe);
  const loadWorkersPriority = useSettingsStore((s) => s.loadWorkersPriority);
  const saveWorkersPriority = useSettingsStore((s) => s.saveWorkersPriority);
  const loadHooksStatus = useSettingsStore((s) => s.loadHooksStatus);
  const installHooks = useSettingsStore((s) => s.installHooks);
  const runDoctor = useSettingsStore((s) => s.runDoctor);

  // Providers state
  const [activeInputProvider, setActiveInputProvider] = useState<string | null>(null);
  const [secretInput, setSecretInput] = useState<string>("");
  const [deleteTargetProvider, setDeleteTargetProvider] = useState<string | null>(null);
  const [testResults, setTestResults] = useState<
    Record<string, { ok: boolean; statusText: string }>
  >({});
  const [testingProvider, setTestingProvider] = useState<string | null>(null);

  // Custom Endpoint Form state
  const [customForm, setCustomForm] = useState<CustomEndpointData>({
    name: "",
    baseUrl: "",
    keyName: "",
    keyless: false,
    confirmedRemote: false,
  });
  const [customFormErrors, setCustomFormErrors] = useState<Record<string, string>>({});
  const [customFormSuccess, setCustomFormSuccess] = useState(false);

  // Models & Routing state
  const [isRefreshingModels, setIsRefreshingModels] = useState(false);

  // Safety Modes state
  const [safetyModes, setSafetyModes] = useState<SafetyModesConfig>({
    mutation_mode: "warn",
    red_team: "advisory",
    visual_gate: "auto",
    strict_mode: true,
  });

  // Budget state
  const [editBudgetValue, setEditBudgetValue] = useState<string>("");

  // Doctor state
  const [copiedFixIndex, setCopiedFixIndex] = useState<number | null>(null);
  const [isDiagnosing, setIsDiagnosing] = useState(false);

  const customNameId = useId();
  const customUrlId = useId();
  const customKeyNameId = useId();
  const customKeylessId = useId();
  const customRemoteId = useId();
  const budgetInputId = useId();
  const mutationModeId = useId();
  const redTeamId = useId();
  const visualGateId = useId();

  // Load store data on modal open
  useEffect(() => {
    if (!open) return;
    void loadVault();
    void loadModels();
    void loadRoutes(projectId);
    void loadPrivacy(projectId);
    void loadBudget(projectId);
    void loadWorkersProbe();
    void loadWorkersPriority();
    void loadHooksStatus(projectId);
  }, [
    open,
    projectId,
    loadVault,
    loadModels,
    loadRoutes,
    loadPrivacy,
    loadBudget,
    loadWorkersProbe,
    loadWorkersPriority,
    loadHooksStatus,
  ]);

  if (!open) return null;

  // Key check helper
  const isKeyConfigured = (providerName: string): boolean => {
    return vaultKeys.some(
      (k) =>
        k.name === providerName ||
        k.name === `llm.${providerName}` ||
        k.name.endsWith(`.${providerName}`)
    );
  };

  // 1. Submit password key (clears and unmounts immediately)
  const handleSaveKey = async (providerName: string): Promise<void> => {
    const valueToSubmit = secretInput;
    // Clear and unmount immediately before async network dispatch
    setSecretInput("");
    setActiveInputProvider(null);

    if (valueToSubmit.trim().length > 0) {
      await putKey(providerName, valueToSubmit);
    }
  };

  // 2. Test Connection
  const handleTestConnection = async (providerName: string): Promise<void> => {
    setTestingProvider(providerName);
    const start = performance.now();
    try {
      const res = await llmApi.test({
        provider: providerName,
        model: defaultModelForProvider(providerName),
      });
      const latencyMs = Math.round(performance.now() - start);
      setTestResults((prev) => ({
        ...prev,
        [providerName]: {
          ok: res.ok,
          statusText: res.ok ? `OK (${latencyMs}ms)` : `FAILED (${latencyMs}ms)`,
        },
      }));
    } catch (err: unknown) {
      const latencyMs = Math.round(performance.now() - start);
      let errCode = "FAILED";
      if (err && typeof err === "object" && "status" in err) {
        const statusVal = err.status;
        if (typeof statusVal === "number" || typeof statusVal === "string") {
          errCode = `HTTP ${statusVal}`;
        }
      }
      // Never render raw provider error text
      setTestResults((prev) => ({
        ...prev,
        [providerName]: {
          ok: false,
          statusText: `ERROR ${errCode} (${latencyMs}ms)`,
        },
      }));
    } finally {
      setTestingProvider(null);
    }
  };

  // 3. Delete Key
  const handleConfirmDelete = async (): Promise<void> => {
    if (!deleteTargetProvider) return;
    const target = deleteTargetProvider;
    setDeleteTargetProvider(null);
    await deleteKey(target);
  };

  // 4. Custom Endpoint Form Submit
  const handleCustomFormSubmit = (e: React.FormEvent): void => {
    e.preventDefault();
    const res = validateCustomEndpoint(customForm);
    if (!res.valid) {
      setCustomFormErrors(res.errors);
      setCustomFormSuccess(false);
      return;
    }
    setCustomFormErrors({});
    setCustomFormSuccess(true);
  };

  // 5. Worker Priority Reordering
  const handleMovePriority = async (
    index: number,
    direction: "up" | "down"
  ): Promise<void> => {
    const list = [...workersPriority];
    const targetIndex = direction === "up" ? index - 1 : index + 1;
    if (targetIndex < 0 || targetIndex >= list.length) return;

    const item = list[index];
    const neighbor = list[targetIndex];
    if (item === undefined || neighbor === undefined) return;

    list[index] = neighbor;
    list[targetIndex] = item;
    await saveWorkersPriority(list);
  };

  // 6. Copy Fix Command
  const handleCopyFix = async (cmd: string, index: number): Promise<void> => {
    if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(cmd);
      setCopiedFixIndex(index);
      setTimeout(() => setCopiedFixIndex(null), 2000);
    }
  };

  // 7. Diagnostics trigger
  const handleRunDoctor = async (): Promise<void> => {
    setIsDiagnosing(true);
    try {
      await runDoctor();
    } finally {
      setIsDiagnosing(false);
    }
  };

  const tabs: TabItem[] = [
    { id: "providers", label: "Providers" },
    { id: "custom", label: "Custom Endpoint" },
    { id: "models", label: "Models & Routing" },
    { id: "workers", label: "Workers" },
    { id: "safety", label: "Safety Modes" },
    { id: "budget", label: "Budget" },
    { id: "doctor", label: "Doctor" },
  ];

  return (
    <Modal
      open={open}
      title="System Settings"
      size="lg"
      onClose={onClose}
      footer={
        <div className="flex justify-end gap-2">
          <Button variant="secondary" onClick={onClose}>
            Close
          </Button>
        </div>
      }
    >
      <div className={`space-y-4 ${className ?? ""}`} data-testid="settings-modal">
        <Tabs tabs={tabs} activeId={activeTab} onChange={setActiveTab}>
          {/* ================================================================
              TAB 1: PROVIDERS
              ================================================================ */}
          {activeTab === "providers" && (
            <div className="space-y-4" data-testid="tab-providers">
              <div className="text-xs text-[var(--color-fg-muted)]">
                Configure LLM provider API credentials. Secrets are masked and stored securely in the system vault.
              </div>

              <div className="space-y-3">
                {BUILTIN_PROVIDERS.map((provider) => {
                  const configured = isKeyConfigured(provider);
                  const isSettingThis = activeInputProvider === provider;
                  const testRes = testResults[provider];

                  return (
                    <div
                      key={provider}
                      data-testid={`provider-row-${provider}`}
                      className="p-3 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md space-y-2 text-xs"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-3">
                          <span className="font-medium text-sm text-[var(--color-fg)] capitalize">
                            {provider}
                          </span>
                          <span
                            data-testid={`key-state-${provider}`}
                            className="font-mono text-xs text-[var(--color-fg-muted)]"
                          >
                            {configured ? "••••••••••••" : "not set"}
                          </span>
                          {testRes && (
                            <span
                              data-testid={`test-result-${provider}`}
                              className={`font-mono text-xs font-semibold ${
                                testRes.ok ? "text-emerald-400" : "text-red-400"
                              }`}
                            >
                              {testRes.statusText}
                            </span>
                          )}
                        </div>

                        <div className="flex items-center gap-2">
                          <Button
                            variant="secondary"
                            size="sm"
                            onClick={() => {
                              setActiveInputProvider(isSettingThis ? null : provider);
                              setSecretInput("");
                            }}
                          >
                            {configured ? "Replace key" : "Set key"}
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            loading={testingProvider === provider}
                            disabled={testingProvider === provider}
                            onClick={() => {
                              void handleTestConnection(provider);
                            }}
                          >
                            Test connection
                          </Button>
                          <Button
                            variant="danger"
                            size="sm"
                            disabled={!configured}
                            onClick={() => setDeleteTargetProvider(provider)}
                          >
                            Delete
                          </Button>
                        </div>
                      </div>

                      {/* Password input shown strictly in local component state */}
                      {isSettingThis && (
                        <div
                          data-testid={`key-input-container-${provider}`}
                          className="pt-2 border-t border-[var(--color-border)] flex gap-2 items-center"
                        >
                          <input
                            type="password"
                            autoComplete="off"
                            spellCheck={false}
                            aria-label={`API key for ${provider}`}
                            value={secretInput}
                            onChange={(e) => setSecretInput(e.target.value)}
                            placeholder={`Enter API key for ${provider}...`}
                            className="flex-1 px-3 py-1.5 text-xs bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                          />
                          <Button
                            variant="primary"
                            size="sm"
                            disabled={secretInput.trim().length === 0}
                            onClick={() => {
                              void handleSaveKey(provider);
                            }}
                          >
                            Save
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => {
                              setSecretInput("");
                              setActiveInputProvider(null);
                            }}
                          >
                            Cancel
                          </Button>
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>

              {/* Confirm Delete Key Modal */}
              <Modal
                open={deleteTargetProvider !== null}
                title="Delete Provider API Key?"
                onClose={() => setDeleteTargetProvider(null)}
                footer={
                  <div className="flex justify-end gap-2">
                    <Button variant="secondary" onClick={() => setDeleteTargetProvider(null)}>
                      Cancel
                    </Button>
                    <Button
                      variant="danger"
                      onClick={() => {
                        void handleConfirmDelete();
                      }}
                    >
                      Delete key
                    </Button>
                  </div>
                }
              >
                <p className="text-sm text-[var(--color-fg-muted)]">
                  Are you sure you want to delete the stored API key for{" "}
                  <strong className="text-[var(--color-fg)] capitalize">
                    {deleteTargetProvider}
                  </strong>
                  ? This will revoke access for all modules using this provider.
                </p>
              </Modal>
            </div>
          )}

          {/* ================================================================
              TAB 2: CUSTOM ENDPOINT
              ================================================================ */}
          {activeTab === "custom" && (
            <div className="space-y-4" data-testid="tab-custom">
              {!hasCustomEndpointApi ? (
                <div
                  data-testid="custom-endpoint-note"
                  className="p-4 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md text-xs text-[var(--color-fg-muted)] space-y-2"
                >
                  <div className="font-semibold text-sm text-[var(--color-fg)]">
                    Custom Endpoints Managed Locally
                  </div>
                  <p>
                    Custom endpoint registration is not exposed via OpenAPI. Custom endpoints are configured
                    in <code>policy.toml</code> or registered directly on the server runtime.
                  </p>
                </div>
              ) : (
                <form
                  onSubmit={handleCustomFormSubmit}
                  className="space-y-4 text-xs"
                  data-testid="custom-endpoint-form"
                >
                  <div className="space-y-1">
                    <label htmlFor={customNameId} className="block font-medium text-[var(--color-fg)]">
                      Endpoint Name (lowercase a-z, 0-9, hyphen, underscore)
                    </label>
                    <input
                      id={customNameId}
                      type="text"
                      aria-label="Endpoint name"
                      value={customForm.name}
                      onChange={(e) =>
                        setCustomForm({ ...customForm, name: e.target.value.toLowerCase() })
                      }
                      placeholder="e.g. my-vllm-server"
                      className="w-full px-3 py-1.5 bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                    />
                    {customFormErrors["name"] && (
                      <p className="text-red-400 text-xs" data-testid="error-name">
                        {customFormErrors["name"]}
                      </p>
                    )}
                  </div>

                  <div className="space-y-1">
                    <label htmlFor={customUrlId} className="block font-medium text-[var(--color-fg)]">
                      Base URL (HTTPS required for remote; HTTP allowed for localhost)
                    </label>
                    <input
                      id={customUrlId}
                      type="text"
                      aria-label="Base URL"
                      value={customForm.baseUrl}
                      onChange={(e) =>
                        setCustomForm({ ...customForm, baseUrl: e.target.value })
                      }
                      placeholder="https://api.my-endpoint.com/v1"
                      className="w-full px-3 py-1.5 bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                    />
                    {customFormErrors["baseUrl"] && (
                      <p className="text-red-400 text-xs" data-testid="error-baseUrl">
                        {customFormErrors["baseUrl"]}
                      </p>
                    )}
                  </div>

                  <div className="space-y-1">
                    <label htmlFor={customKeyNameId} className="block font-medium text-[var(--color-fg)]">
                      Vault Key Name (Optional)
                    </label>
                    <input
                      id={customKeyNameId}
                      type="text"
                      aria-label="Vault key name"
                      value={customForm.keyName ?? ""}
                      onChange={(e) =>
                        setCustomForm({ ...customForm, keyName: e.target.value })
                      }
                      placeholder="e.g. custom_token"
                      className="w-full px-3 py-1.5 bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                    />
                  </div>

                  <div className="flex items-center gap-2">
                    <input
                      id={customKeylessId}
                      type="checkbox"
                      aria-label="Keyless toggle"
                      checked={Boolean(customForm.keyless)}
                      onChange={(e) =>
                        setCustomForm({ ...customForm, keyless: e.target.checked })
                      }
                    />
                    <label htmlFor={customKeylessId} className="text-[var(--color-fg)]">
                      Keyless endpoint (no Authorization header sent)
                    </label>
                  </div>

                  <div className="p-3 bg-amber-950/30 border border-amber-800/80 rounded space-y-2">
                    <div className="flex items-start gap-2">
                      <input
                        id={customRemoteId}
                        type="checkbox"
                        aria-label="Confirmed remote"
                        checked={Boolean(customForm.confirmedRemote)}
                        onChange={(e) =>
                          setCustomForm({ ...customForm, confirmedRemote: e.target.checked })
                        }
                        className="mt-0.5"
                      />
                      <label htmlFor={customRemoteId} className="text-amber-200 text-xs leading-relaxed">
                        This sends your project data to a remote server that is not this computer
                      </label>
                    </div>
                    {customFormErrors["confirmedRemote"] && (
                      <p className="text-red-400 text-xs" data-testid="error-confirmedRemote">
                        {customFormErrors["confirmedRemote"]}
                      </p>
                    )}
                  </div>

                  <div className="flex justify-end">
                    <Button variant="primary" size="sm" type="submit">
                      Register Endpoint
                    </Button>
                  </div>

                  {customFormSuccess && (
                    <div
                      data-testid="custom-endpoint-success"
                      className="p-3 bg-emerald-950/50 border border-emerald-800 text-emerald-300 rounded text-xs"
                    >
                      Custom endpoint validated and registered successfully.
                    </div>
                  )}
                </form>
              )}
            </div>
          )}

          {/* ================================================================
              TAB 3: MODELS & ROUTING
              ================================================================ */}
          {activeTab === "models" && (
            <div className="space-y-4 text-xs" data-testid="tab-models">
              <div className="flex items-center justify-between p-3 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md">
                <div>
                  <div className="font-semibold text-sm text-[var(--color-fg)]">Model Registry</div>
                  <div className="text-[var(--color-fg-muted)]">
                    {models.length} model(s) available across configured providers.
                  </div>
                </div>
                <Button
                  variant="secondary"
                  size="sm"
                  loading={isRefreshingModels}
                  disabled={isRefreshingModels}
                  onClick={() => {
                    setIsRefreshingModels(true);
                    void (async () => {
                      try {
                        await llmApi.refresh({});
                        await loadModels();
                      } finally {
                        setIsRefreshingModels(false);
                      }
                    })();
                  }}
                >
                  Refresh models
                </Button>
              </div>

              {/* Purpose Routing Table */}
              <Card title="Purpose Model Routes">
                <div className="space-y-3">
                  {["chat", "code", "architect", "review", "diagnose"].map((purpose) => {
                    const currentRoute: RouteEntry = routes[purpose] ?? {
                      provider: "anthropic",
                      model: "claude-3-5-sonnet-20241022",
                    };

                    return (
                      <div
                        key={purpose}
                        data-testid={`route-row-${purpose}`}
                        className="flex flex-wrap items-center justify-between gap-3 p-2 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded"
                      >
                        <div className="font-mono font-medium text-[var(--color-fg)] uppercase">
                          {purpose}
                        </div>
                        <div className="flex items-center gap-2">
                          <select
                            aria-label={`Provider for ${purpose}`}
                            value={currentRoute.provider}
                            onChange={(e) => {
                              const nextRoutes = {
                                ...routes,
                                [purpose]: {
                                  ...currentRoute,
                                  provider: e.target.value,
                                },
                              };
                              void saveRoutes(projectId, nextRoutes);
                            }}
                            className="px-2 py-1 bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                          >
                            {BUILTIN_PROVIDERS.map((p) => (
                              <option key={p} value={p}>
                                {p}
                              </option>
                            ))}
                          </select>
                          <select
                            aria-label={`Model for ${purpose}`}
                            value={currentRoute.model}
                            onChange={(e) => {
                              const nextRoutes = {
                                ...routes,
                                [purpose]: {
                                  ...currentRoute,
                                  model: e.target.value,
                                },
                              };
                              void saveRoutes(projectId, nextRoutes);
                            }}
                            className="px-2 py-1 bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                          >
                            {models.length > 0 ? (
                              models.map((m) => (
                                <option key={m} value={m}>
                                  {m}
                                </option>
                              ))
                            ) : (
                              <option value={currentRoute.model}>{currentRoute.model}</option>
                            )}
                          </select>
                        </div>
                      </div>
                    );
                  })}
                </div>
              </Card>

              {/* Privacy Policies */}
              <Card title="Privacy Settings">
                <div className="space-y-4">
                  <div className="flex items-center justify-between p-2.5 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded">
                    <div>
                      <div className="font-semibold text-[var(--color-fg)]">Local-only inference</div>
                      <div className="text-[var(--color-fg-muted)]">
                        Restrict model calls strictly to local runners (e.g. Ollama).
                      </div>
                    </div>
                    <input
                      type="checkbox"
                      aria-label="Local-only switch"
                      data-testid="local-only-switch"
                      checked={Boolean(privacy?.local_only)}
                      onChange={(e) => {
                        const updated: PrivacyConfig = {
                          ...privacy,
                          local_only: e.target.checked,
                        };
                        void savePrivacy(projectId, updated);
                      }}
                      className="w-4 h-4"
                    />
                  </div>

                  <div className="space-y-2">
                    <div className="font-semibold text-[var(--color-fg)]">
                      Acknowledged Free-Tier Providers
                    </div>
                    <div className="flex flex-wrap gap-4">
                      {["gemini", "groq"].map((p) => {
                        const ackList = privacy?.acknowledged_providers ?? [];
                        const isChecked = ackList.includes(p);
                        return (
                          <label
                            key={p}
                            className="flex items-center gap-2 cursor-pointer text-[var(--color-fg)]"
                          >
                            <input
                              type="checkbox"
                              aria-label={`Acknowledge ${p}`}
                              data-testid={`ack-${p}`}
                              checked={isChecked}
                              onChange={(e) => {
                                const nextAck = e.target.checked
                                  ? [...ackList, p]
                                  : ackList.filter((item) => item !== p);
                                void savePrivacy(projectId, {
                                  ...privacy,
                                  acknowledged_providers: nextAck,
                                });
                              }}
                            />
                            <span className="capitalize">{p}</span>
                          </label>
                        );
                      })}
                    </div>
                  </div>
                </div>
              </Card>
            </div>
          )}

          {/* ================================================================
              TAB 4: WORKERS
              ================================================================ */}
          {activeTab === "workers" && (
            <div className="space-y-4 text-xs" data-testid="tab-workers">
              {/* Adapter Priority Reordering */}
              <Card title="Adapter Priority Hierarchy">
                <div className="space-y-2" data-testid="workers-priority-list">
                  {workersPriority.length === 0 ? (
                    <div className="text-[var(--color-fg-muted)]">No adapters configured.</div>
                  ) : (
                    workersPriority.map((adapter, idx) => (
                      <div
                        key={adapter}
                        data-testid={`priority-row-${adapter}`}
                        className="flex items-center justify-between p-2.5 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md"
                      >
                        <div className="flex items-center gap-3">
                          <span className="font-mono text-xs font-semibold text-[var(--color-accent)]">
                            #{idx + 1}
                          </span>
                          <span className="font-medium text-[var(--color-fg)]">{adapter}</span>
                        </div>
                        <div className="flex items-center gap-1">
                          <Button
                            variant="ghost"
                            size="sm"
                            disabled={idx === 0}
                            aria-label={`Move ${adapter} up`}
                            onClick={() => {
                              void handleMovePriority(idx, "up");
                            }}
                          >
                            ▲
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            disabled={idx === workersPriority.length - 1}
                            aria-label={`Move ${adapter} down`}
                            onClick={() => {
                              void handleMovePriority(idx, "down");
                            }}
                          >
                            ▼
                          </Button>
                        </div>
                      </div>
                    ))
                  )}
                </div>
              </Card>

              {/* Live Probe Status */}
              <Card title="Live Adapter Probes">
                {workersProbe === null || Object.keys(workersProbe).length === 0 ? (
                  <div className="text-[var(--color-fg-muted)]">No probe records available.</div>
                ) : (
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-3" data-testid="probe-grid">
                    {Object.entries(workersProbe).map(([name, res]: [string, ProbeResult]) => (
                      <div
                        key={name}
                        data-testid={`probe-card-${name}`}
                        className="p-3 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md space-y-1.5"
                      >
                        <div className="flex items-center justify-between">
                          <span className="font-medium text-sm text-[var(--color-fg)]">{name}</span>
                          <Badge tone={res.ok ? "success" : "danger"}>
                            {res.ok ? "OK" : "FAIL"}
                          </Badge>
                        </div>
                        <div className="text-[var(--color-fg-muted)] text-xs">{res.detail}</div>
                        {res.version && (
                          <div className="font-mono text-[var(--color-fg)] text-[11px]">
                            v{res.version}
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </Card>

              {/* Git Hooks Management */}
              <Card title="Git Verification Hooks">
                <div className="flex flex-wrap items-center justify-between gap-3 p-3 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md">
                  <div>
                    <div className="font-medium text-[var(--color-fg)]">Pre-commit and push gates</div>
                    <div className="text-[var(--color-fg-muted)]">
                      Status:{" "}
                      <span className="font-semibold text-[var(--color-fg)]" data-testid="hooks-status">
                        {hooksStatus && (hooksStatus["installed"] || hooksStatus["ok"])
                          ? "Installed"
                          : "Not installed"}
                      </span>
                    </div>
                  </div>
                  <Button
                    variant="primary"
                    size="sm"
                    onClick={() => {
                      void installHooks(projectId);
                    }}
                  >
                    Install/Repair hooks
                  </Button>
                </div>
              </Card>
            </div>
          )}

          {/* ================================================================
              TAB 5: SAFETY MODES
              ================================================================ */}
          {activeTab === "safety" && (
            <div className="space-y-4 text-xs" data-testid="tab-safety">
              {!hasSafetyModesApi ? (
                /* Read-only display with source citation */
                <Card
                  title="Active Safety Configurations"
                  actions={<Badge tone="neutral">set in policy.toml</Badge>}
                >
                  <div className="space-y-3" data-testid="safety-readonly-panel">
                    <div className="flex justify-between p-2 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded">
                      <span>Mutation mode</span>
                      <span className="font-mono font-medium">{safetyModes.mutation_mode}</span>
                    </div>
                    <div className="flex justify-between p-2 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded">
                      <span>Red team evaluation</span>
                      <span className="font-mono font-medium">{safetyModes.red_team}</span>
                    </div>
                    <div className="flex justify-between p-2 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded">
                      <span>Visual inspection gate</span>
                      <span className="font-mono font-medium">{safetyModes.visual_gate}</span>
                    </div>
                    <div className="flex justify-between p-2 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded">
                      <span>Strict architecture mode</span>
                      <span className="font-mono font-medium">
                        {safetyModes.strict_mode ? "ON" : "OFF"}
                      </span>
                    </div>
                  </div>
                </Card>
              ) : (
                /* Editable controls when API exists */
                <Card title="Configure Safety Modes">
                  <div className="space-y-3" data-testid="safety-controls-panel">
                    <div>
                      <label htmlFor={mutationModeId} className="block text-[var(--color-fg-muted)] mb-1">
                        Mutation mode
                      </label>
                      <select
                        id={mutationModeId}
                        aria-label="Mutation mode"
                        value={safetyModes.mutation_mode}
                        onChange={(e) =>
                          setSafetyModes({
                            ...safetyModes,
                            mutation_mode: e.target.value as "off" | "warn" | "block",
                          })
                        }
                        className="w-full px-2 py-1 bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                      >
                        <option value="off">off</option>
                        <option value="warn">warn</option>
                        <option value="block">block</option>
                      </select>
                    </div>

                    <div>
                      <label htmlFor={redTeamId} className="block text-[var(--color-fg-muted)] mb-1">
                        Red team
                      </label>
                      <select
                        id={redTeamId}
                        aria-label="Red team"
                        value={safetyModes.red_team}
                        onChange={(e) =>
                          setSafetyModes({
                            ...safetyModes,
                            red_team: e.target.value as "off" | "advisory" | "block_high",
                          })
                        }
                        className="w-full px-2 py-1 bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                      >
                        <option value="off">off</option>
                        <option value="advisory">advisory</option>
                        <option value="block_high">block_high</option>
                      </select>
                    </div>

                    <div>
                      <label htmlFor={visualGateId} className="block text-[var(--color-fg-muted)] mb-1">
                        Visual gate
                      </label>
                      <select
                        id={visualGateId}
                        aria-label="Visual gate"
                        value={safetyModes.visual_gate}
                        onChange={(e) =>
                          setSafetyModes({
                            ...safetyModes,
                            visual_gate: e.target.value as "off" | "auto" | "on",
                          })
                        }
                        className="w-full px-2 py-1 bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                      >
                        <option value="off">off</option>
                        <option value="auto">auto</option>
                        <option value="on">on</option>
                      </select>
                    </div>

                    <div className="flex items-center justify-between pt-2">
                      <span className="text-[var(--color-fg)]">Strict mode</span>
                      <input
                        type="checkbox"
                        aria-label="Strict mode"
                        checked={safetyModes.strict_mode}
                        onChange={(e) =>
                          setSafetyModes({ ...safetyModes, strict_mode: e.target.checked })
                        }
                        className="w-4 h-4"
                      />
                    </div>
                  </div>
                </Card>
              )}
            </div>
          )}

          {/* ================================================================
              TAB 6: BUDGET
              ================================================================ */}
          {activeTab === "budget" && (
            <div className="space-y-4 text-xs" data-testid="tab-budget">
              <Card
                title="Daily Spending Quota"
                actions={!hasBudgetEditEndpoint ? <Badge tone="neutral">set in policy.toml</Badge> : undefined}
              >
                <div className="space-y-3">
                  <div className="flex justify-between p-2.5 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded">
                    <span className="text-[var(--color-fg-muted)]">Daily budget:</span>
                    <span className="font-mono font-medium text-[var(--color-fg)]" data-testid="budget-display">
                      {budget?.budget !== null && budget?.budget !== undefined
                        ? `$${budget.budget.toFixed(2)}`
                        : "No budget set"}
                    </span>
                  </div>
                  <div className="flex justify-between p-2.5 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded">
                    <span className="text-[var(--color-fg-muted)]">Spent today:</span>
                    <span className="font-mono font-medium text-[var(--color-fg)]">
                      ${(budget?.spent_today ?? 0).toFixed(2)}
                    </span>
                  </div>

                  {hasBudgetEditEndpoint && (
                    <div className="pt-2 flex gap-2 items-center" data-testid="budget-edit-form">
                      <label htmlFor={budgetInputId} className="sr-only">
                        Daily budget amount
                      </label>
                      <input
                        id={budgetInputId}
                        type="number"
                        step="0.50"
                        min="0"
                        aria-label="Daily budget amount"
                        value={editBudgetValue}
                        onChange={(e) => setEditBudgetValue(e.target.value)}
                        placeholder="Enter daily USD budget..."
                        className="flex-1 px-3 py-1.5 bg-[var(--color-surface)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
                      />
                      <Button variant="primary" size="sm">
                        Save budget
                      </Button>
                    </div>
                  )}
                </div>
              </Card>
            </div>
          )}

          {/* ================================================================
              TAB 7: DOCTOR
              ================================================================ */}
          {activeTab === "doctor" && (
            <div className="space-y-4 text-xs" data-testid="tab-doctor">
              {!hasDoctorEndpoint ? (
                <div
                  data-testid="doctor-cli-note"
                  className="p-6 text-center bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md space-y-2"
                >
                  <div className="text-sm font-semibold text-[var(--color-fg)]">
                    Doctor CLI Diagnostics
                  </div>
                  <p className="text-[var(--color-fg-muted)]">
                    Run <code className="text-[var(--color-accent)] font-mono">gladron doctor</code> from the command line.
                  </p>
                </div>
              ) : (
                <div className="space-y-4" data-testid="doctor-panel">
                  <div className="flex justify-between items-center">
                    <span className="text-[var(--color-fg-muted)]">
                      Run automated health checks for system runtimes, tools, and vaults.
                    </span>
                    <Button
                      variant="primary"
                      size="sm"
                      loading={isDiagnosing}
                      disabled={isDiagnosing}
                      onClick={() => {
                        void handleRunDoctor();
                      }}
                    >
                      Run diagnostics
                    </Button>
                  </div>

                  {doctorResults?.checks && doctorResults.checks.length > 0 ? (
                    <div className="overflow-x-auto">
                      <table className="w-full text-left text-xs border-collapse">
                        <thead>
                          <tr className="border-b border-[var(--color-border)] text-[var(--color-fg-muted)]">
                            <th className="py-2 px-3 font-semibold">Check</th>
                            <th className="py-2 px-3 font-semibold">Status</th>
                            <th className="py-2 px-3 font-semibold">Cause</th>
                            <th className="py-2 px-3 font-semibold text-right">Fix Command</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-[var(--color-border)] text-[var(--color-fg)]">
                          {(doctorResults.checks as DoctorCheckItem[]).map((chk, idx) => (
                            <tr key={idx} data-testid={`doctor-row-${chk.check}`}>
                              <td className="py-2 px-3 font-medium">{chk.check}</td>
                              <td className="py-2 px-3">
                                <Badge
                                  tone={
                                    chk.status === "OK"
                                      ? "success"
                                      : chk.status === "WARN"
                                      ? "warning"
                                      : "danger"
                                  }
                                >
                                  {chk.status}
                                </Badge>
                              </td>
                              <td className="py-2 px-3 text-[var(--color-fg-muted)]">
                                {chk.cause ?? "-"}
                              </td>
                              <td className="py-2 px-3 text-right">
                                {chk.fix_command ? (
                                  <div className="inline-flex items-center gap-2">
                                    <code className="text-[11px] font-mono bg-zinc-950 px-2 py-0.5 rounded border border-zinc-800">
                                      {chk.fix_command}
                                    </code>
                                    <Button
                                      variant="ghost"
                                      size="sm"
                                      onClick={() => {
                                        void handleCopyFix(chk.fix_command ?? "", idx);
                                      }}
                                    >
                                      {copiedFixIndex === idx ? "Copied" : "Copy"}
                                    </Button>
                                  </div>
                                ) : (
                                  <span className="text-[var(--color-fg-muted)]">-</span>
                                )}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <EmptyState
                      title="No diagnostic checks run yet"
                      description="Click 'Run diagnostics' to evaluate runtime dependencies."
                    />
                  )}
                </div>
              )}
            </div>
          )}
        </Tabs>
      </div>
    </Modal>
  );
}

// ============================================================================
// Onboarding Component
// ============================================================================

export function Onboarding({
  projectId = "default",
  onComplete,
  hasDoctorEndpoint = false,
  className,
}: OnboardingProps): ReactElement {
  const [currentStep, setCurrentStep] = useState<number>(1);

  const vaultKeys = useSettingsStore((s) => s.vaultKeys);
  const projects = useProjectsStore((s) => s.projects);
  const activeProjectId = useProjectsStore((s) => s.activeProjectId);
  const hooksStatus = useSettingsStore((s) => s.hooksStatus);

  const putKey = useSettingsStore((s) => s.putKey);
  const installHooks = useSettingsStore((s) => s.installHooks);
  const createProject = useProjectsStore((s) => s.create);

  const [providerKeyInput, setProviderKeyInput] = useState("");
  const [repoPathInput, setRepoPathInput] = useState("");
  const [isRunningDiag, setIsRunningDiag] = useState(false);
  const [diagDone, setDiagDone] = useState(false);
  const [isInstallingHooks, setIsInstallingHooks] = useState(false);
  const [isBuildingMap, setIsBuildingMap] = useState(false);
  const [mapDone, setMapDone] = useState(false);

  // Live data derivations
  const hasProviderKey = vaultKeys.length > 0;
  const hasProject = projects.length > 0 || activeProjectId !== null;
  const hasHooks = Boolean(hooksStatus && (hooksStatus["installed"] || hooksStatus["ok"]));

  const handleRunDiagnostics = async (): Promise<void> => {
    setIsRunningDiag(true);
    try {
      if (hasDoctorEndpoint) {
        await doctorApi.diagnose();
      }
      setDiagDone(true);
      setCurrentStep(2);
    } finally {
      setIsRunningDiag(false);
    }
  };

  const handleSaveKey = async (): Promise<void> => {
    if (providerKeyInput.trim().length > 0) {
      await putKey("openai", providerKeyInput.trim());
      setProviderKeyInput("");
      setCurrentStep(3);
    }
  };

  const handleCreateProject = async (): Promise<void> => {
    if (repoPathInput.trim().length > 0) {
      await createProject({
        name: "starter-project",
        repo_path: repoPathInput.trim(),
      });
      setCurrentStep(4);
    }
  };

  const handleInstallHooks = async (): Promise<void> => {
    setIsInstallingHooks(true);
    try {
      await installHooks(projectId);
      setCurrentStep(5);
    } finally {
      setIsInstallingHooks(false);
    }
  };

  const handleBuildCodeMap = async (): Promise<void> => {
    setIsBuildingMap(true);
    try {
      await codemapApi.refresh(projectId);
      setMapDone(true);
      setCurrentStep(6);
    } finally {
      setIsBuildingMap(false);
    }
  };

  const steps = [
    { num: 1, label: "Diagnostics", done: diagDone },
    { num: 2, label: "Add a provider key", done: hasProviderKey },
    { num: 3, label: "Choose the target repository", done: hasProject },
    { num: 4, label: "Install hooks", done: hasHooks },
    { num: 5, label: "Build the first code map", done: mapDone },
  ];

  return (
    <div
      data-testid="onboarding-wizard"
      className={`max-w-xl mx-auto p-6 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-lg space-y-6 text-xs ${
        className ?? ""
      }`}
    >
      <div className="space-y-1">
        <h2 className="text-base font-semibold text-[var(--color-fg)]">
          Welcome to Gladron Core Setup
        </h2>
        <div className="text-[var(--color-fg-muted)]">
          Complete the foundational preflight checklist before orchestrating pipelines.
        </div>
      </div>

      {/* Stepper Header */}
      <div className="flex items-center justify-between border-b border-[var(--color-border)] pb-3">
        {steps.map((st) => (
          <div
            key={st.num}
            data-testid={`step-indicator-${st.num}`}
            className={`flex items-center gap-1.5 ${
              currentStep === st.num
                ? "text-[var(--color-accent)] font-semibold"
                : st.done
                ? "text-emerald-400"
                : "text-[var(--color-fg-muted)]"
            }`}
          >
            <span
              className={`w-5 h-5 rounded-full flex items-center justify-center text-[10px] font-mono border ${
                currentStep === st.num
                  ? "border-[var(--color-accent)] bg-[var(--color-accent)] text-[var(--color-bg)]"
                  : st.done
                  ? "border-emerald-500 bg-emerald-950 text-emerald-300"
                  : "border-[var(--color-border)] bg-[var(--color-surface-hover)]"
              }`}
            >
              {st.done ? "✓" : st.num}
            </span>
            <span className="hidden sm:inline">{st.label}</span>
          </div>
        ))}
      </div>

      {/* Step 1: Diagnostics (NO Skip button) */}
      {currentStep === 1 && (
        <div className="space-y-4" data-testid="onboarding-step-1">
          <div className="space-y-1">
            <div className="text-sm font-medium text-[var(--color-fg)]">Step 1: Diagnostics</div>
            <p className="text-[var(--color-fg-muted)]">
              Verify platform environment, python runtime, and security sandboxes.
            </p>
          </div>
          <div className="flex justify-end">
            <Button
              variant="primary"
              loading={isRunningDiag}
              onClick={() => {
                void handleRunDiagnostics();
              }}
            >
              Run diagnostics
            </Button>
          </div>
        </div>
      )}

      {/* Step 2: Add Provider Key */}
      {currentStep === 2 && (
        <div className="space-y-4" data-testid="onboarding-step-2">
          <div className="space-y-1">
            <div className="text-sm font-medium text-[var(--color-fg)]">
              Step 2: Add a provider key
            </div>
            <p className="text-[var(--color-fg-muted)]">
              Enter an LLM provider key to empower automated code and review workers.
            </p>
          </div>
          <div className="space-y-2">
            <input
              type="password"
              autoComplete="off"
              spellCheck={false}
              aria-label="Provider key input"
              value={providerKeyInput}
              onChange={(e) => setProviderKeyInput(e.target.value)}
              placeholder="Enter OpenAI or Anthropic API key..."
              className="w-full px-3 py-1.5 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
            />
          </div>
          <div className="flex justify-between items-center">
            <Button variant="ghost" onClick={() => setCurrentStep(3)}>
              Skip for now
            </Button>
            <Button
              variant="primary"
              disabled={providerKeyInput.trim().length === 0}
              onClick={() => {
                void handleSaveKey();
              }}
            >
              Save key
            </Button>
          </div>
        </div>
      )}

      {/* Step 3: Choose target repository */}
      {currentStep === 3 && (
        <div className="space-y-4" data-testid="onboarding-step-3">
          <div className="space-y-1">
            <div className="text-sm font-medium text-[var(--color-fg)]">
              Step 3: Choose the target repository
            </div>
            <p className="text-[var(--color-fg-muted)]">
              Provide the absolute path to your local git repository.
            </p>
          </div>
          <div className="space-y-2">
            <input
              type="text"
              aria-label="Repository path input"
              value={repoPathInput}
              onChange={(e) => setRepoPathInput(e.target.value)}
              placeholder="e.g. C:\Users\repos\my-project"
              className="w-full px-3 py-1.5 bg-[var(--color-surface-hover)] border border-[var(--color-border)] rounded text-[var(--color-fg)]"
            />
          </div>
          <div className="flex justify-between items-center">
            <Button variant="ghost" onClick={() => setCurrentStep(4)}>
              Skip for now
            </Button>
            <Button
              variant="primary"
              disabled={repoPathInput.trim().length === 0}
              onClick={() => {
                void handleCreateProject();
              }}
            >
              Continue
            </Button>
          </div>
        </div>
      )}

      {/* Step 4: Install hooks */}
      {currentStep === 4 && (
        <div className="space-y-4" data-testid="onboarding-step-4">
          <div className="space-y-1">
            <div className="text-sm font-medium text-[var(--color-fg)]">Step 4: Install hooks</div>
            <p className="text-[var(--color-fg-muted)]">
              Install pre-commit and pre-push verification gates in your repository.
            </p>
          </div>
          <div className="flex justify-between items-center">
            <Button variant="ghost" onClick={() => setCurrentStep(5)}>
              Skip for now
            </Button>
            <Button
              variant="primary"
              loading={isInstallingHooks}
              onClick={() => {
                void handleInstallHooks();
              }}
            >
              Install hooks
            </Button>
          </div>
        </div>
      )}

      {/* Step 5: Build code map */}
      {currentStep === 5 && (
        <div className="space-y-4" data-testid="onboarding-step-5">
          <div className="space-y-1">
            <div className="text-sm font-medium text-[var(--color-fg)]">
              Step 5: Build the first code map
            </div>
            <p className="text-[var(--color-fg-muted)]">
              Index the repository symbols and dependency graph for architectural navigation.
            </p>
          </div>
          <div className="flex justify-between items-center">
            <Button variant="ghost" onClick={() => setCurrentStep(6)}>
              Skip for now
            </Button>
            <Button
              variant="primary"
              loading={isBuildingMap}
              onClick={() => {
                void handleBuildCodeMap();
              }}
            >
              Build code map
            </Button>
          </div>
        </div>
      )}

      {/* Step 6: Done */}
      {currentStep === 6 && (
        <div className="space-y-4 text-center py-4" data-testid="onboarding-done">
          <div className="text-2xl">🎉</div>
          <div className="space-y-1">
            <div className="text-sm font-semibold text-[var(--color-fg)]">Setup Completed</div>
            <p className="text-[var(--color-fg-muted)]">
              Your Gladron workspace is configured. You can now start inception and verification runs.
            </p>
          </div>
          <Button
            variant="primary"
            onClick={() => {
              if (onComplete) onComplete();
            }}
          >
            Launch workspace
          </Button>
        </div>
      )}
    </div>
  );
}

// ============================================================================
// MiniWidget Component
// ============================================================================

export function MiniWidget({
  projectId = "default",
  forceRender = false,
  initialRunState,
  initialModuleTitle,
  initialAttempt,
  className,
}: MiniWidgetProps): ReactElement | null {
  // Call hooks unconditionally at the top level
  const snapshot = useRunStore((s) => s.byProject[projectId]);
  const [showStopModal, setShowStopModal] = useState(false);
  const [isStopping, setIsStopping] = useState(false);
  const [isApproving, setIsApproving] = useState(false);

  // Check location.pathname === "/mini"
  const isMiniRoute =
    typeof window !== "undefined" && window.location.pathname === "/mini";

  if (!isMiniRoute && !forceRender) {
    return null;
  }

  const runState = initialRunState ?? snapshot?.runState ?? "IDLE";
  const currentModuleId = snapshot?.currentModuleId;
  const currentModule = snapshot?.modules?.find((m) => m.id === currentModuleId);
  const moduleTitle = initialModuleTitle ?? currentModule?.title ?? "No active module";
  const attempts = initialAttempt ?? currentModule?.code_attempts ?? 0;

  const canApprove =
    runState === "AWAITING_APPROVAL" || runState === "AWAITING_DECISION";

  const handleStop = async (): Promise<void> => {
    setIsStopping(true);
    try {
      await controlApi.send(projectId, "stop");
      setShowStopModal(false);
    } finally {
      setIsStopping(false);
    }
  };

  const handleApprove = async (): Promise<void> => {
    if (!canApprove) return;
    setIsApproving(true);
    try {
      await controlApi.send(projectId, "approve");
    } finally {
      setIsApproving(false);
    }
  };

  const renderBadgeTone = (): "neutral" | "info" | "success" | "warning" | "danger" => {
    if (runState === "RUNNING") return "info";
    if (runState === "AWAITING_APPROVAL" || runState === "AWAITING_DECISION") return "warning";
    if (runState.startsWith("HALTED") || runState === "FAILED") return "danger";
    if (runState === "PASSED" || runState === "COMPLETED") return "success";
    return "neutral";
  };

  return (
    <div
      data-testid="mini-widget"
      className={`w-[320px] h-[140px] max-w-[320px] max-h-[140px] p-3 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-md shadow-md flex flex-col justify-between text-xs select-none ${
        className ?? ""
      }`}
    >
      {/* Top Header Row */}
      <div className="flex items-center justify-between">
        <Badge tone={renderBadgeTone()}>{runState}</Badge>
        <span className="font-mono text-[var(--color-fg-muted)]" data-testid="mini-attempts">
          Attempt {attempts}/5
        </span>
      </div>

      {/* Middle Module Title */}
      <div
        className="font-medium text-sm text-[var(--color-fg)] truncate"
        title={moduleTitle}
        data-testid="mini-module-title"
      >
        {moduleTitle}
      </div>

      {/* Action Buttons Row */}
      <div className="flex items-center justify-between gap-2 pt-1 border-t border-[var(--color-border)]">
        <Button
          variant="danger"
          size="sm"
          onClick={() => setShowStopModal(true)}
        >
          Stop
        </Button>
        <Button
          variant="primary"
          size="sm"
          loading={isApproving}
          disabled={!canApprove || isApproving}
          onClick={() => {
            void handleApprove();
          }}
        >
          Approve
        </Button>
      </div>

      {/* Stop Confirmation Dialog */}
      <Modal
        open={showStopModal}
        title="Stop Run?"
        size="sm"
        onClose={() => setShowStopModal(false)}
        footer={
          <div className="flex justify-end gap-2">
            <Button
              variant="secondary"
              disabled={isStopping}
              onClick={() => setShowStopModal(false)}
            >
              Cancel
            </Button>
            <Button
              variant="danger"
              loading={isStopping}
              disabled={isStopping}
              onClick={() => {
                void handleStop();
              }}
            >
              Confirm Stop
            </Button>
          </div>
        }
      >
        <p className="text-xs text-[var(--color-fg-muted)]">
          Are you sure you want to stop the active pipeline execution?
        </p>
      </Modal>
    </div>
  );
}
