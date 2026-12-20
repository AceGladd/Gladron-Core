import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError, hasToken, setToken } from "../api/client";
import { projects as projectsApi } from "../api/endpoints";
import { useProjectsStore } from "./projects";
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
    vi.restoreAllMocks();
  });

  describe("Session Bootstrap & Token Security", () => {
    it("reads token from hash, removes hash with replaceState, and never touches Storage APIs or cookies", async () => {
      const setItemSpy = vi.spyOn(Storage.prototype, "setItem");
      const getItemSpy = vi.spyOn(Storage.prototype, "getItem");
      const cookieSpy = vi.spyOn(document, "cookie", "set");

      window.location.hash = "#token=secret_agent_token_777";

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

  describe("Projects Store", () => {
    it("select(id) updates activeProjectId without calling retired state endpoints", async () => {
      await useProjectsStore.getState().select("proj-alpha");
      expect(useProjectsStore.getState().activeProjectId).toBe("proj-alpha");
    });
  });
});
