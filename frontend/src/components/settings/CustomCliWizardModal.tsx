/**
 * Modal wizard for registering declarative Custom CLI worker manifests via structured form or raw TOML.
 */

import { useState, type FormEvent, type ReactElement } from "react";

import { ApiError } from "../../api/client";
import type { CreateCustomCliRequest, CreateCustomCliResponse } from "../../api/types";
import { useSettingsStore } from "../../store/settings";
import { Badge, Button } from "../ui/primitives";
import { Modal } from "../ui/primitives2";

const FORBIDDEN_SHELLS = new Set([
  "cmd",
  "cmd.exe",
  "powershell",
  "powershell.exe",
  "pwsh",
  "pwsh.exe",
  "sh",
  "bash",
]);

export interface CustomCliWizardModalProps {
  open: boolean;
  onClose: () => void;
  onCreated?: (res: CreateCustomCliResponse) => void;
}

function splitArgLines(raw: string): string[] {
  return raw
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
}

function splitCsv(raw: string): string[] {
  return raw
    .split(",")
    .map((part) => part.trim())
    .filter((part) => part.length > 0);
}

function escapeTomlString(value: string): string {
  return value.replace(/\\/g, "\\\\").replace(/"/g, '\\"');
}

function buildPreviewToml(req: CreateCustomCliRequest): string {
  const name = (req.name ?? "custom_cli").trim() || "custom_cli";
  const displayName = (req.display_name ?? name).trim() || name;
  const cmd = (req.command ?? []).map((arg) => `"${escapeTomlString(arg)}"`).join(", ");
  const ver = (req.version_args ?? []).map((arg) => `"${escapeTomlString(arg)}"`).join(", ");
  const compat = (req.compatible_providers ?? [])
    .map((p) => `"${escapeTomlString(p)}"`)
    .join(", ");

  const lines = [
    `name = "${escapeTomlString(name)}"`,
    `display_name = "${escapeTomlString(displayName)}"`,
    `command = [${cmd}]`,
    `prompt_via = "${req.prompt_via ?? "file"}"`,
    `cwd_mode = "process_cwd"`,
    `version_args = [${ver}]`,
    `default_model = "${escapeTomlString(req.default_model ?? "")}"`,
    `compatible_providers = [${compat}]`,
    `requires_api_key = ${Boolean(req.requires_api_key) ? "true" : "false"}`,
    `timeout_s = ${req.timeout_s ?? 120}`,
  ];
  return lines.join("\n") + "\n";
}

function checkForbiddenShell(args: string[], label: string): string | null {
  const exe = (args[0] ?? "").trim();
  if (!exe) {
    return `${label} must contain at least the executable path/name.`;
  }
  const base = exe.split(/[\\/]/).pop()?.toLowerCase() ?? exe.toLowerCase();
  const stem = base.replace(/\.exe$/i, "");
  if (FORBIDDEN_SHELLS.has(base) || FORBIDDEN_SHELLS.has(stem)) {
    return `Shell executables (${base}) are forbidden for ${label}; point directly to the CLI binary.`;
  }
  return null;
}

export function CustomCliWizardModal({
  open,
  onClose,
  onCreated,
}: CustomCliWizardModalProps): ReactElement {
  const createCustomCli = useSettingsStore((s) => s.createCustomCli);

  const [tab, setTab] = useState<"form" | "toml">("form");
  const [name, setName] = useState("qwen_coder");
  const [displayName, setDisplayName] = useState("Qwen Code CLI");
  const [commandLines, setCommandLines] = useState(
    "qwen\n--model\n{model}\n--prompt\n{prompt_file}",
  );
  const [versionLines, setVersionLines] = useState("qwen\n--version");
  const [promptVia, setPromptVia] = useState<"arg" | "stdin" | "file">("file");
  const [defaultModel, setDefaultModel] = useState("qwen-coder-plus");
  const [compatibleCsv, setCompatibleCsv] = useState("qwen, openai");
  const [requiresApiKey, setRequiresApiKey] = useState(false);
  const [rawToml, setRawToml] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const buildPayloadFromForm = (): CreateCustomCliRequest => {
    const cleanId = name.trim().toLowerCase().replace(/[^a-z0-9_-]+/g, "_");
    const cmdArgs = splitArgLines(commandLines);
    const verArgs = splitArgLines(versionLines);
    return {
      name: cleanId,
      display_name: displayName.trim() || cleanId,
      command: cmdArgs,
      version_args: verArgs.length > 0 ? verArgs : [cmdArgs[0] ?? "", "--version"],
      prompt_via: promptVia,
      cwd_mode: "process_cwd",
      default_model: defaultModel.trim(),
      compatible_providers: splitCsv(compatibleCsv),
      requires_api_key: requiresApiKey,
      timeout_s: 120,
    };
  };

  const handleSwitchTab = (nextTab: "form" | "toml"): void => {
    setErrorMsg(null);
    if (nextTab === "toml" && !rawToml.trim()) {
      setRawToml(buildPreviewToml(buildPayloadFromForm()));
    }
    setTab(nextTab);
  };

  const handleSubmit = async (e: FormEvent): Promise<void> => {
    e.preventDefault();
    setErrorMsg(null);

    let payload: CreateCustomCliRequest;
    if (tab === "toml") {
      if (!rawToml.trim()) {
        setErrorMsg("Enter TOML manifest configuration before saving.");
        return;
      }
      payload = { raw_toml: rawToml };
    } else {
      const formPayload = buildPayloadFromForm();
      if (!formPayload.name || !/^[a-z][a-z0-9_-]{1,39}$/.test(formPayload.name)) {
        setErrorMsg(
          "Tool ID must start with a letter and contain 2–40 lowercase letters, digits, underscores, or hyphens.",
        );
        return;
      }
      const cmdErr = checkForbiddenShell(formPayload.command ?? [], "Command");
      if (cmdErr) {
        setErrorMsg(cmdErr);
        return;
      }
      const verErr = checkForbiddenShell(
        formPayload.version_args ?? [],
        "Version Probe",
      );
      if (verErr) {
        setErrorMsg(verErr);
        return;
      }
      payload = formPayload;
    }

    setSubmitting(true);
    try {
      const res = await createCustomCli(payload);
      onCreated?.(res);
      onClose();
    } catch (err: unknown) {
      if (err instanceof ApiError) {
        setErrorMsg(err.message);
      } else {
        setErrorMsg(err instanceof Error ? err.message : "Failed to register custom CLI");
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="Add Custom CLI Worker (Manifest Wizard)"
      size="lg"
    >
      <form
        onSubmit={(e) => {
          void handleSubmit(e);
        }}
        data-testid="custom-cli-wizard-form"
        className="space-y-4 text-xs"
      >
        <div className="flex items-center justify-between gap-2 border-b border-border pb-2">
          <div className="flex items-center gap-1.5" role="tablist" aria-label="Manifest input mode">
            <button
              type="button"
              role="tab"
              aria-selected={tab === "form"}
              data-testid="custom-cli-tab-form"
              onClick={() => handleSwitchTab("form")}
              className={`cursor-pointer rounded px-2.5 py-1 font-medium transition-colors ${
                tab === "form"
                  ? "bg-primary/20 text-foreground border border-primary/50"
                  : "text-muted hover:bg-raised hover:text-foreground border border-transparent"
              }`}
            >
              Guided Builder
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={tab === "toml"}
              data-testid="custom-cli-tab-toml"
              onClick={() => handleSwitchTab("toml")}
              className={`cursor-pointer rounded px-2.5 py-1 font-medium transition-colors ${
                tab === "toml"
                  ? "bg-primary/20 text-foreground border border-primary/50"
                  : "text-muted hover:bg-raised hover:text-foreground border border-transparent"
              }`}
            >
              Raw TOML Manifest
            </button>
          </div>
          <Badge tone="info">No shell wrappers (shell=False)</Badge>
        </div>

        {tab === "form" ? (
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div className="space-y-1">
              <label htmlFor="custom-cli-id" className="block font-medium text-foreground">
                Tool ID
              </label>
              <input
                id="custom-cli-id"
                data-testid="custom-cli-input-name"
                type="text"
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="e.g. qwen_coder"
                className="w-full rounded border border-border bg-[var(--color-surface)] px-2.5 py-1.5 font-mono text-foreground"
              />
            </div>

            <div className="space-y-1">
              <label htmlFor="custom-cli-display" className="block font-medium text-foreground">
                Display Name
              </label>
              <input
                id="custom-cli-display"
                data-testid="custom-cli-input-display"
                type="text"
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
                placeholder="e.g. Qwen Code CLI"
                className="w-full rounded border border-border bg-[var(--color-surface)] px-2.5 py-1.5 text-foreground"
              />
            </div>

            <div className="space-y-1 sm:col-span-2">
              <label htmlFor="custom-cli-command" className="block font-medium text-foreground">
                Command Arguments (one token per line; supports{" "}
                <code className="font-mono text-primary">{"{model}"}</code>,{" "}
                <code className="font-mono text-primary">{"{prompt_file}"}</code>,{" "}
                <code className="font-mono text-primary">{"{instruction}"}</code>,{" "}
                <code className="font-mono text-primary">{"{cwd}"}</code>)
              </label>
              <textarea
                id="custom-cli-command"
                data-testid="custom-cli-input-command"
                rows={4}
                value={commandLines}
                onChange={(e) => setCommandLines(e.target.value)}
                className="w-full rounded border border-border bg-[var(--color-surface)] px-2.5 py-1.5 font-mono text-foreground"
              />
            </div>

            <div className="space-y-1">
              <label htmlFor="custom-cli-version" className="block font-medium text-foreground">
                Version Probe Args (one token per line)
              </label>
              <textarea
                id="custom-cli-version"
                data-testid="custom-cli-input-version"
                rows={2}
                value={versionLines}
                onChange={(e) => setVersionLines(e.target.value)}
                className="w-full rounded border border-border bg-[var(--color-surface)] px-2.5 py-1.5 font-mono text-foreground"
              />
            </div>

            <div className="space-y-1">
              <label htmlFor="custom-cli-prompt-via" className="block font-medium text-foreground">
                Prompt Delivery
              </label>
              <select
                id="custom-cli-prompt-via"
                data-testid="custom-cli-select-prompt-via"
                value={promptVia}
                onChange={(e) =>
                  setPromptVia(e.target.value as "arg" | "stdin" | "file")
                }
                className="w-full rounded border border-border bg-[var(--color-surface)] px-2.5 py-1.5 text-foreground"
              >
                <option value="file">File path argument (file)</option>
                <option value="stdin">Standard input (stdin)</option>
                <option value="arg">Inline instruction argument (arg)</option>
              </select>
            </div>

            <div className="space-y-1">
              <label htmlFor="custom-cli-model" className="block font-medium text-foreground">
                Default Model ID
              </label>
              <input
                id="custom-cli-model"
                data-testid="custom-cli-input-model"
                type="text"
                value={defaultModel}
                onChange={(e) => setDefaultModel(e.target.value)}
                placeholder="e.g. qwen-coder-plus"
                className="w-full rounded border border-border bg-[var(--color-surface)] px-2.5 py-1.5 font-mono text-foreground"
              />
            </div>

            <div className="space-y-1">
              <label htmlFor="custom-cli-providers" className="block font-medium text-foreground">
                Compatible Providers (comma-separated)
              </label>
              <input
                id="custom-cli-providers"
                data-testid="custom-cli-input-providers"
                type="text"
                value={compatibleCsv}
                onChange={(e) => setCompatibleCsv(e.target.value)}
                placeholder="e.g. anthropic, openai"
                className="w-full rounded border border-border bg-[var(--color-surface)] px-2.5 py-1.5 font-mono text-foreground"
              />
            </div>

            <div className="flex items-center gap-2 sm:col-span-2 pt-1">
              <input
                id="custom-cli-req-key"
                data-testid="custom-cli-checkbox-apikey"
                type="checkbox"
                checked={requiresApiKey}
                onChange={(e) => setRequiresApiKey(e.target.checked)}
              />
              <label htmlFor="custom-cli-req-key" className="text-foreground">
                Requires paid API key env var (leave unchecked for local subscription CLIs)
              </label>
            </div>
          </div>
        ) : (
          <div className="space-y-1.5">
            <label htmlFor="custom-cli-toml" className="block font-medium text-foreground">
              TOML Manifest Definition
            </label>
            <textarea
              id="custom-cli-toml"
              data-testid="custom-cli-input-toml"
              rows={11}
              value={rawToml}
              onChange={(e) => setRawToml(e.target.value)}
              spellCheck={false}
              className="w-full rounded border border-border bg-[var(--color-surface)] px-3 py-2 font-mono text-[0.6875rem] text-foreground"
            />
          </div>
        )}

        {errorMsg && (
          <div
            role="alert"
            data-testid="custom-cli-wizard-error"
            className="rounded border border-rose-500/60 bg-rose-950/40 px-3 py-2 text-rose-200"
          >
            {errorMsg}
          </div>
        )}

        <div className="flex items-center justify-end gap-2 border-t border-border pt-3">
          <Button variant="ghost" size="sm" onClick={onClose} disabled={submitting}>
            Cancel
          </Button>
          <Button
            variant="primary"
            size="sm"
            type="submit"
            loading={submitting}
            data-testid="custom-cli-submit-btn"
          >
            Save & Probe Custom CLI
          </Button>
        </div>
      </form>
    </Modal>
  );
}
