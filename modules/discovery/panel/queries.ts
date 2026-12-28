"use client";

import { keepPreviousData, useQuery } from "@tanstack/react-query";

import { ApiError, api, rawFetch } from "@/lib/api";
import type {
  BpmnData,
  DfgData,
  DfgLayoutRequest,
  DfgLayoutResponse,
  PetriNetData,
  PrefixTreeData,
  ProcessTreeData,
} from "./types";

const STALE_TIME = 30_000;

/**
 * For the models that are mined when their view is opened, which can take minutes on a
 * log with many activities. A proxy may give up on such a request, but the server goes on
 * and asking again joins the same computation, so keep asking for up to `MAX_ASKS`
 * cut-off requests. An answer (the miner failed, the log is too big) is final.
 */
const MAX_ASKS = 30;
// 0: no response arrived.
const CUT_OFF = [0, 502, 503, 504];
const MINED = {
  staleTime: STALE_TIME,
  retry: (count: number, error: unknown) =>
    count < MAX_ASKS && error instanceof ApiError && CUT_OFF.includes(error.status),
  retryDelay: 5_000,
};

function discoveryUrl(path: string, logId: string, params: Record<string, string | number | null | undefined> = {}): string {
  const search = new URLSearchParams({ log_id: logId });
  for (const [k, v] of Object.entries(params)) {
    if (v != null) search.set(k, String(v));
  }
  return `/api/v1/modules/discovery${path}?${search.toString()}`;
}

export function useDiscoveryDfg(logId: string) {
  return useQuery<DfgData>({
    queryKey: ["modules", "discovery", "dfg", logId],
    queryFn: () => api<DfgData>(discoveryUrl("/dfg", logId)),
    enabled: Boolean(logId),
    staleTime: STALE_TIME,
  });
}

export function useDiscoveryPetriAlpha(logId: string, enabled = true) {
  return useQuery<PetriNetData>({
    queryKey: ["modules", "discovery", "petri-alpha", logId],
    queryFn: ({ signal }) => api<PetriNetData>(discoveryUrl("/petri-net/alpha", logId), { signal }),
    enabled: Boolean(logId) && enabled,
    ...MINED,
  });
}

export function useDiscoveryPetriInductive(logId: string, enabled = true) {
  return useQuery<PetriNetData>({
    queryKey: ["modules", "discovery", "petri-inductive", logId],
    queryFn: ({ signal }) => api<PetriNetData>(discoveryUrl("/petri-net/inductive", logId), { signal }),
    enabled: Boolean(logId) && enabled,
    ...MINED,
  });
}

export function useDiscoveryProcessTree(logId: string, enabled = true) {
  return useQuery<ProcessTreeData>({
    queryKey: ["modules", "discovery", "process-tree", logId],
    queryFn: ({ signal }) => api<ProcessTreeData>(discoveryUrl("/process-tree", logId), { signal }),
    enabled: Boolean(logId) && enabled,
    ...MINED,
  });
}

export function useDiscoveryPetriAlphaPlus(logId: string, enabled = true) {
  return useQuery<PetriNetData>({
    queryKey: ["modules", "discovery", "petri-alpha-plus", logId],
    queryFn: ({ signal }) => api<PetriNetData>(discoveryUrl("/petri-net/alpha-plus", logId), { signal }),
    enabled: Boolean(logId) && enabled,
    ...MINED,
  });
}

export function useDiscoveryPetriIlp(logId: string, enabled: boolean) {
  return useQuery<PetriNetData>({
    queryKey: ["modules", "discovery", "petri-ilp", logId],
    queryFn: ({ signal }) => api<PetriNetData>(discoveryUrl("/petri-net/ilp", logId), { signal }),
    enabled: Boolean(logId) && enabled,
    ...MINED,
  });
}

export function useDiscoveryPetriImf(
  logId: string,
  noiseThreshold: number | null,
  enabled = true,
) {
  return useQuery<PetriNetData>({
    queryKey: ["modules", "discovery", "petri-imf", logId, noiseThreshold],
    queryFn: ({ signal }) =>
      api<PetriNetData>(
        discoveryUrl("/petri-net/imf", logId, { noise_threshold: noiseThreshold }),
        { signal },
      ),
    enabled: Boolean(logId) && enabled && noiseThreshold !== null,
    ...MINED,
  });
}

export function useDiscoveryProcessTreeImf(
  logId: string,
  noiseThreshold: number | null,
  enabled = true,
) {
  return useQuery<ProcessTreeData>({
    queryKey: ["modules", "discovery", "process-tree-imf", logId, noiseThreshold],
    queryFn: ({ signal }) =>
      api<ProcessTreeData>(
        discoveryUrl("/process-tree/imf", logId, { noise_threshold: noiseThreshold }),
        { signal },
      ),
    enabled: Boolean(logId) && enabled && noiseThreshold !== null,
    ...MINED,
  });
}

/** A log with many variants has a prefix for nearly every event; that many nodes freeze the page. */
const PREFIX_TREE_LIMIT = 400;

export function useDiscoveryPrefixTree(logId: string) {
  return useQuery<PrefixTreeData>({
    queryKey: ["modules", "discovery", "prefix-tree", logId],
    queryFn: ({ signal }) =>
      api<PrefixTreeData>(discoveryUrl("/prefix-tree", logId, { limit: PREFIX_TREE_LIMIT }), { signal }),
    enabled: Boolean(logId),
    ...MINED,
  });
}

export type BpmnAlgo = "inductive" | "imf";

function bpmnQueryKey(logId: string, algo: BpmnAlgo, noiseThreshold: number) {
  return ["modules", "discovery", "bpmn", logId, algo, noiseThreshold] as const;
}

export function useDiscoveryBpmn(
  logId: string,
  algo: BpmnAlgo = "inductive",
  noiseThreshold = 0.2,
) {
  return useQuery<BpmnData>({
    queryKey: bpmnQueryKey(logId, algo, noiseThreshold),
    queryFn: ({ signal }) =>
      api<BpmnData>(
        discoveryUrl(
          "/bpmn",
          logId,
          algo === "imf" ? { algo, noise_threshold: noiseThreshold } : { algo },
        ),
        { signal },
      ),
    enabled: Boolean(logId),
    ...MINED,
  });
}

/**
 * Fetch the active BPMN with auth and save it client-side as `process.bpmn`.
 *
 * A plain `<a href={apiUrl(...)} download>` navigates the browser straight to
 * the API, which omits the Keycloak bearer token (only the `@/lib/api` fetch
 * wrappers attach it) and the endpoint replies 401 "Missing or invalid bearer
 * token". Going through `rawFetch` attaches the token, then we trigger the
 * download from the in-memory blob.
 */
export async function downloadBpmn(logId: string): Promise<void> {
  const res = await rawFetch(discoveryUrl("/bpmn/download", logId));
  if (!res.ok) throw new Error(`Download failed (${res.status})`);
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "process.bpmn";
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

/** FNV-1a over the request graph — keeps the query key short and stable. */
function layoutRequestKey(request: DfgLayoutRequest): string {
  const canonical = JSON.stringify({
    n: request.nodes.map((n) => `${n.id}:${n.width}x${n.height}`).sort(),
    e: request.edges.map(([s, t]) => `${s}>${t}`).sort(),
    s: request.start_id,
    t: request.end_id,
    p: request.params ?? {},
  });
  let hash = 0x811c9dc5;
  for (let i = 0; i < canonical.length; i++) {
    hash ^= canonical.charCodeAt(i);
    hash = Math.imul(hash, 0x01000193);
  }
  return (hash >>> 0).toString(16);
}

/**
 * Server-side layout for the visible DFG subgraph (POST /dfg/layout).
 *
 * `keepPreviousData`: a slider tweak refetches with new nodes — the previous
 * geometry stays rendered until the fresh one lands, so the canvas morphs
 * instead of flashing a skeleton. The server caches by graph digest, so
 * repeat requests are near-instant.
 */
export function useDfgServerLayout(logId: string, request: DfgLayoutRequest | null) {
  return useQuery<DfgLayoutResponse>({
    queryKey: [
      "modules",
      "discovery",
      "dfg-layout",
      logId,
      request?.algorithm ?? "",
      request ? layoutRequestKey(request) : "",
    ],
    queryFn: () =>
      api<DfgLayoutResponse>(discoveryUrl("/dfg/layout", logId), {
        method: "POST",
        json: request,
      }),
    enabled: Boolean(logId) && request !== null && request.nodes.length > 0,
    staleTime: STALE_TIME,
    placeholderData: keepPreviousData,
    retry: 1,
  });
}

export interface HeuristicsThresholds {
  dependency_threshold?: number;
  and_threshold?: number;
  loop_two_threshold?: number;
}

export function useDiscoveryHeuristicsNet(
  logId: string,
  thresholds: HeuristicsThresholds = {},
  enabled = true,
) {
  return useQuery<DfgData>({
    queryKey: ["modules", "discovery", "heuristics-net", logId, thresholds],
    queryFn: ({ signal }) =>
      api<DfgData>(
        discoveryUrl("/heuristics-net", logId, {
          dependency_threshold: thresholds.dependency_threshold,
          and_threshold: thresholds.and_threshold,
          loop_two_threshold: thresholds.loop_two_threshold,
        }),
        { signal },
      ),
    enabled: Boolean(logId) && enabled,
    ...MINED,
  });
}
