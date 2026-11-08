import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError, hasToken, setToken } from "../api/client";
import { projects as projectsApi } from "../api/endpoints";
import type { StreamEvent } from "../api/events";
import { dispatchEvent, resyncAll } from "./dispatch";
import { useProjectsStore } from "./projects";
import {
  selectActiveRun,
  selectBadge,
  useRunStore,
  type RunSnapshot,
} from "./run";
import { resetStreamClientForTesting, useSessionStore } from "./session";

describe("Core Zustand Stores", () => {
  beforeEach(() => {
    setToken(null);
    resetStreamClientForTesting();
    useSessionStore.setState({
      status: "booting",
      wsStatus: "closed",
      lastSeq: 0,
      error: null,
    });
    useProjectsStore.setState({
      projects: [],
      activeProjectId: null,
      loading: false,
      error: null,
    });
    useRunStore.setState({
      byProject: {},
      loading: false,
      error: null,
    });
    vi.restoreAllMocks();
  });

  describe("Session Bootstrap & Token Security", () => {
    it("reads token from hash, removes hash with replaceState, and never touches Storage APIs or cookies", async () => {
      const setItemSpy = vi.spyOn(Storage.prototype, "setItem");
      const getItemSpy = vi.spyOn(Storage.prototype, "getItem");
      const cookieSpy = vi.spyOn(document, "cookie", "set");

      // Set hash token
      window.location.hash = "#token=secret_agent_token_777";

      // Mock successful projects list call
      vi.spyOn(projectsApi, "list").mockResolvedValueOnce([
        {
          id: "p1",
          name: "Project 1",
          repo_path: "repo",
          base_branch: "master",
          created_at: "2026-11-08T00:00:00Z",
        },
      ]);

      await useSessionStore.getState().bootstrap();

      expect(hasToken()).toBe(true);
      expect(useSessionStore.getState().status).toBe("ready");
      expect(window.location.hash).toBe("");

      // Verify no storage APIs or cookies were touched
      expect(setItemSpy).not.toHaveBeenCalled();
      expect(getItemSpy).not.toHaveBeenCalled();
      expect(cookieSpy).not.toHaveBeenCalled();
    });

    it("transitions to needs_token when URL hash is missing and no token is stored", async () => {
      window.location.hash = "";
      setToken(null);

      await useSessionStore.getState().bootstrap();

      expect(useSessionStore.getState().status).toBe("needs_token");
      expect(useSessionStore.getState().error).toBeNull();
    });

    it("transitions to unauthorized when token validation returns 401", async () => {
      window.location.hash = "#token=invalid_expired_token";

      vi.spyOn(projectsApi, "list").mockRejectedValueOnce(
        new ApiError(401, "UNAUTHORIZED", "Token expired or invalid"),
      );

      await useSessionStore.getState().bootstrap();

      expect(useSessionStore.getState().status).toBe("unauthorized");
      expect(useSessionStore.getState().error).toContain("Token expired");
      expect(window.location.hash).toBe("");
    });
  });

  describe("Projects Store & Run State Loading", () => {
    it("select(id) sets activeProjectId and triggers runStore.loadState(id)", async () => {
      const stateSpy = vi.spyOn(projectsApi, "state").mockResolvedValueOnce({
        run_state: "IDLE",
        run_version: 1,
        current_module_id: null,
        auto_pilot: false,
        pause: null,
        last_event_seq: 10,
        modules: [
          {
            id: "mod-1",
            order_index: 1,
            title: "Init",
            status: "PENDING",
            code_attempts: 0,
            kind: "CODE",
          },
        ],
      });

      await useProjectsStore.getState().select("proj-alpha");

      expect(useProjectsStore.getState().activeProjectId).toBe("proj-alpha");
      expect(stateSpy).toHaveBeenCalledWith("proj-alpha");

      const runSnapshot =
        useRunStore.getState().byProject["proj-alpha"];
      expect(runSnapshot).toBeDefined();
      expect(runSnapshot?.runState).toBe("IDLE");
      expect(runSnapshot?.modules.length).toBe(1);
    });

    it("resyncAll() re-fetches state for active project", async () => {
      useProjectsStore.setState({ activeProjectId: "proj-sync" });

      const stateSpy = vi.spyOn(projectsApi, "state").mockResolvedValueOnce({
        run_state: "WORKING",
        run_version: 3,
        current_module_id: "m2",
        auto_pilot: true,
        pause: null,
        last_event_seq: 42,
        modules: [],
      });

      await resyncAll();

      expect(stateSpy).toHaveBeenCalledWith("proj-sync");
      expect(
        useRunStore.getState().byProject["proj-sync"]?.runVersion,
      ).toBe(3);
    });
  });

  describe("Event Dispatch & Version Control", () => {
    it("updates session sequence counter and applies run events", () => {
      useRunStore.setState({
        byProject: {
          "proj-1": {
            runState: "IDLE",
            runVersion: 1,
            currentModuleId: null,
            autoPilot: false,
            pause: null,
            modules: [],
            attempts: {},
            lastEventSeq: 0,
            pendingDecisions: [],
          },
        },
      });

      const event: StreamEvent = {
        seq: 55,
        event_seq: 20,
        project_id: "proj-1",
        type: "run_state_changed",
        timestamp: "2026-11-08T12:00:00Z",
        payload: {
          from: "IDLE",
          to: "WORKING",
          reason: "start command",
          version: 2,
        },
      };

      dispatchEvent(event);

      expect(useSessionStore.getState().lastSeq).toBe(55);
      expect(
        useRunStore.getState().byProject["proj-1"]?.runState,
      ).toBe("WORKING");
      expect(
        useRunStore.getState().byProject["proj-1"]?.runVersion,
      ).toBe(2);
    });

    it("ignores run_state_changed events with version <= current runVersion", () => {
      useRunStore.setState({
        byProject: {
          "proj-1": {
            runState: "WORKING",
            runVersion: 5,
            currentModuleId: null,
            autoPilot: false,
            pause: null,
            modules: [],
            attempts: {},
            lastEventSeq: 10,
            pendingDecisions: [],
          },
        },
      });

      const staleEvent: StreamEvent = {
        seq: 60,
        event_seq: 11,
        project_id: "proj-1",
        type: "run_state_changed",
        timestamp: "2026-11-08T12:00:00Z",
        payload: {
          from: "PREPARING",
          to: "DISPATCHED",
          reason: "old event",
          version: 4, // stale: 4 <= 5
        },
      };

      dispatchEvent(staleEvent);

      // Sequence updated in session
      expect(useSessionStore.getState().lastSeq).toBe(60);
      // State NOT modified
      expect(
        useRunStore.getState().byProject["proj-1"]?.runState,
      ).toBe("WORKING");
      expect(
        useRunStore.getState().byProject["proj-1"]?.runVersion,
      ).toBe(5);
    });

    it("updates modules on module_status_changed events", () => {
      useRunStore.setState({
        byProject: {
          "proj-1": {
            runState: "WORKING",
            runVersion: 2,
            currentModuleId: "m1",
            autoPilot: true,
            pause: null,
            modules: [
              {
                id: "m1",
                order_index: 1,
                title: "Module 1",
                status: "PENDING",
                code_attempts: 0,
                kind: "CODE",
              },
            ],
            attempts: {},
            lastEventSeq: 10,
            pendingDecisions: [],
          },
        },
      });

      const event: StreamEvent = {
        seq: 70,
        event_seq: 12,
        project_id: "proj-1",
        type: "module_status_changed",
        timestamp: "2026-11-08T12:00:00Z",
        payload: {
          module_id: "m1",
          order_index: 1,
          status: "PASSED",
          code_attempts: 2,
        },
      };

      dispatchEvent(event);

      const mod =
        useRunStore.getState().byProject["proj-1"]?.modules[0];
      expect(mod?.status).toBe("PASSED");
      expect(mod?.code_attempts).toBe(2);
    });

    it("appends to pendingDecisions list on decision_required events", () => {
      useRunStore.setState({
        byProject: {
          "proj-1": {
            runState: "AWAITING_DECISION",
            runVersion: 2,
            currentModuleId: null,
            autoPilot: false,
            pause: null,
            modules: [],
            attempts: {},
            lastEventSeq: 10,
            pendingDecisions: [],
          },
        },
      });

      const event: StreamEvent = {
        seq: 80,
        event_seq: 15,
        project_id: "proj-1",
        type: "decision_required",
        timestamp: "2026-11-08T12:00:00Z",
        payload: {
          kind: "arr",
          ref_id: "arr-999",
          summary: "Architecture Review required",
        },
      };

      dispatchEvent(event);

      const decisions =
        useRunStore.getState().byProject["proj-1"]?.pendingDecisions;
      expect(decisions?.length).toBe(1);
      expect(decisions?.[0]?.ref_id).toBe("arr-999");
    });
  });

  describe("Badge Selectors & Referential Stability", () => {
    it("returns correct labels for all 16 states and handles Retry n/5 fix cycles", () => {
      const baseRun: RunSnapshot = {
        runState: "IDLE",
        runVersion: 1,
        currentModuleId: null,
        autoPilot: false,
        pause: null,
        modules: [],
        attempts: {},
        lastEventSeq: 0,
        pendingDecisions: [],
      };

      const expectedLabels: Record<string, string> = {
        IDLE: "Idle",
        INCEPTION: "Inception",
        AWAITING_DECISION: "Awaiting decision",
        PREPARING: "Preparing",
        DISPATCHED: "Dispatched",
        WORKING: "Waiting for worker",
        VERIFYING: "Verifying",
        DIAGNOSING: "Diagnosing",
        AWAITING_APPROVAL: "Awaiting approval",
        PAUSED: "Paused",
        BLOCKED_INFRA: "Blocked (infra)",
        HALTED_MAX_ATTEMPTS: "Halted 5/5",
        HALTED_STALLED: "Halted (stalled)",
        HALTED_POLICY: "Halted (policy)",
        COMPLETED: "Completed",
        ABORTED: "Aborted",
      };

      for (const [state, label] of Object.entries(expectedLabels)) {
        const badge = selectBadge({ ...baseRun, runState: state });
        expect(badge.label).toBe(label);
      }

      // Retry <n>/5 rule: for PREPARING, DISPATCHED, WORKING, VERIFYING, DIAGNOSING when code_attempts > 0
      const retryStates = [
        "PREPARING",
        "DISPATCHED",
        "WORKING",
        "VERIFYING",
        "DIAGNOSING",
      ];
      for (const rState of retryStates) {
        const retryRun: RunSnapshot = {
          ...baseRun,
          runState: rState,
          currentModuleId: "mod-fix",
          modules: [
            {
              id: "mod-fix",
              order_index: 1,
              title: "Fix Cycle Module",
              status: "IN_PROGRESS",
              code_attempts: 3,
              kind: "CODE",
            },
          ],
        };
        const retryBadge = selectBadge(retryRun);
        expect(retryBadge.label).toBe("Retry 3/5");
        expect(retryBadge.tone).toBe("warning");
      }
    });

    it("verifies selectors are referentially stable when state does not change", () => {
      const snapshot: RunSnapshot = {
        runState: "IDLE",
        runVersion: 1,
        currentModuleId: null,
        autoPilot: false,
        pause: null,
        modules: [],
        attempts: {},
        lastEventSeq: 0,
        pendingDecisions: [],
      };

      useRunStore.setState({
        byProject: { "p-static": snapshot },
      });

      const state1 = useRunStore.getState();
      const run1 = selectActiveRun(state1, "p-static");

      const state2 = useRunStore.getState();
      const run2 = selectActiveRun(state2, "p-static");

      expect(run1).toBe(run2);
      expect(Object.is(run1, run2)).toBe(true);
    });
  });
});
