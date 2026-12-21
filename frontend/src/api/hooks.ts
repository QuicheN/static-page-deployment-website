"use client";

import {
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { API_URL } from "@/lib/config";

import { api, unwrap } from "./client";
import { isTerminal } from "./domain";
import { ApiError } from "./errors";
import type { components } from "./schema";

export type Run = components["schemas"]["RunOut"];
export type RunDetail = components["schemas"]["RunDetailOut"];
export type Host = components["schemas"]["HostOut"];
export type Repo = components["schemas"]["RepoOut"];
export type Gate = components["schemas"]["Gate"];

const keys = {
  me: ["me"] as const,
  repos: ["repos"] as const,
  branches: (owner: string, repo: string) => ["branches", owner, repo] as const,
  hosts: (runId?: string) => ["hosts", runId ?? null] as const,
  runs: ["runs"] as const,
  run: (id: string) => ["run", id] as const,
};

// ---- who am I ----------------------------------------------------------------------------

/** The signed-in user, or null when signed out (the backend answers 401). */
export function useMe() {
  return useQuery({
    queryKey: keys.me,
    queryFn: async () => {
      const result = await api.GET("/me");
      if (result.response.status === 401) return null;
      return unwrap(result);
    },
    staleTime: 60_000,
  });
}

export function useLogout() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async () => unwrap(await api.POST("/auth/logout")),
    onSuccess: () => {
      client.clear();
      client.setQueryData(keys.me, null);
    },
  });
}

// ---- repositories ------------------------------------------------------------------------

export function useRepos(enabled = true) {
  return useQuery({
    queryKey: keys.repos,
    enabled,
    queryFn: async () => unwrap(await api.GET("/repos")),
  });
}

export function useBranches(owner: string | null, repo: string | null) {
  return useQuery({
    queryKey: keys.branches(owner ?? "", repo ?? ""),
    enabled: Boolean(owner && repo),
    queryFn: async () =>
      unwrap(
        await api.GET("/repos/{owner}/{repo}/branches", {
          params: { path: { owner: owner as string, repo: repo as string } },
        }),
      ),
  });
}

// ---- runs --------------------------------------------------------------------------------

export function useRuns() {
  return useQuery({
    queryKey: keys.runs,
    queryFn: async () => unwrap(await api.GET("/runs")),
    refetchInterval: 10_000,
  });
}

export function useRun(id: string) {
  return useQuery({
    queryKey: keys.run(id),
    queryFn: async () =>
      unwrap(
        await api.GET("/runs/{run_id}", { params: { path: { run_id: id } } }),
      ),
    // The event stream normally refreshes this; polling is the safety net.
    refetchInterval: (query) => {
      const status = query.state.data?.status;
      return status && isTerminal(status) ? false : 5_000;
    },
  });
}

export function useCreateRun() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async (input: { repo_full_name: string; branch: string }) =>
      unwrap(await api.POST("/runs", { body: input })),
    onSuccess: () => client.invalidateQueries({ queryKey: keys.runs }),
  });
}

function refreshRun(client: QueryClient, id: string) {
  void client.invalidateQueries({ queryKey: keys.run(id) });
  void client.invalidateQueries({ queryKey: keys.runs });
  void client.invalidateQueries({ queryKey: ["hosts"] });
}

/** Send an approval. `stepAttempt` comes from the run's `awaiting`, so a stale click is refused
 * by the backend and shown to the user. */
export function useApprove(runId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async (input: {
      gate: Gate;
      stepAttempt: number;
      payload: Record<string, unknown>;
    }) =>
      unwrap(
        await api.POST("/runs/{run_id}/approvals/{gate}", {
          params: { path: { run_id: runId, gate: input.gate } },
          body: { step_attempt: input.stepAttempt, payload: input.payload },
        }),
      ),
    // Success or refusal, the run may have moved on: look again either way.
    onSettled: () => refreshRun(client, runId),
  });
}

export function useCancel(runId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async () =>
      unwrap(
        await api.POST("/runs/{run_id}/cancel", {
          params: { path: { run_id: runId } },
        }),
      ),
    onSettled: () => refreshRun(client, runId),
  });
}

/** A short-lived link to a stored file (such as a screenshot) of this run. */
export function useArtifactUrl(runId: string, key: string | null | undefined) {
  return useQuery({
    queryKey: ["artifact", runId, key],
    enabled: Boolean(key),
    // The link lasts 15 minutes; refetch before it dies.
    staleTime: 10 * 60_000,
    queryFn: async () =>
      unwrap(
        await api.GET("/runs/{run_id}/artifacts/{key}", {
          params: { path: { run_id: runId, key: key as string } },
        }),
      ),
  });
}

// ---- hosts -------------------------------------------------------------------------------

export function useHosts(runId?: string) {
  return useQuery({
    queryKey: keys.hosts(runId),
    queryFn: async () =>
      unwrap(
        await api.GET("/hosts", {
          params: { query: runId ? { run_id: runId } : {} },
        }),
      ),
  });
}

export function useConnectHost() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async (input: { host: string; token: string }) =>
      unwrap(
        await api.POST("/hosts/{host}/connect", {
          params: { path: { host: input.host } },
          body: { token: input.token },
        }),
      ),
    onSuccess: () => client.invalidateQueries({ queryKey: ["hosts"] }),
  });
}

// ---- live events -------------------------------------------------------------------------

export type RunEvent = {
  id: number;
  ts: string;
  type: string;
  message: string;
  data: Record<string, unknown> | null;
};

const EVENT_TYPES = [
  "run_created",
  "state_changed",
  "approval_recorded",
  "step_started",
  "step_finished",
  "step_retry",
  "step_failed",
];

/** Follow a run's event stream. Each event refreshes the run; the list feeds the timeline.
 * The browser reconnects by itself and resumes with Last-Event-ID. */
export function useRunEvents(runId: string) {
  const client = useQueryClient();
  // The list belongs to one run; a different run id starts a fresh list without an effect reset.
  const [state, setState] = useState<{ runId: string; list: RunEvent[] }>({
    runId,
    list: [],
  });
  const seen = useRef(new Set<number>());

  useEffect(() => {
    seen.current = new Set();
    const source = new EventSource(`${API_URL}/runs/${runId}/events`, {
      withCredentials: true,
    });
    const onEvent = (e: MessageEvent<string>) => {
      try {
        const event = JSON.parse(e.data) as RunEvent;
        if (!seen.current.has(event.id)) {
          seen.current.add(event.id);
          setState((prev) => ({
            runId,
            list: prev.runId === runId ? [...prev.list, event] : [event],
          }));
        }
      } catch {
        // A frame we cannot read is not worth breaking the page for.
      }
      void client.invalidateQueries({ queryKey: keys.run(runId) });
    };
    for (const type of EVENT_TYPES) source.addEventListener(type, onEvent);
    source.addEventListener("end", () => {
      source.close();
      void client.invalidateQueries({ queryKey: keys.run(runId) });
    });
    return () => source.close();
  }, [client, runId]);

  return state.runId === runId ? state.list : [];
}

export { ApiError };
