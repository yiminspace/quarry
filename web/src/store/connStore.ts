import { create } from "zustand";
import type { ConnectionsResponse, ConnEnv, ConnGroup, ConnItem, KeepAliveResponse, TablesResponse } from "../api";
import { t } from "../i18n";
import { displayEnvironment } from "../platform";

export type CurrentConn = {
  db: string;
  env: string | null;
  engine: string;
  isRedis: boolean;
  production?: boolean;
  source?: ConnEnv["source"];
  targetId?: string;
  sourceStatus?: ConnEnv["sourceStatus"];
} | null;

export type HealthState = { ok: boolean; error?: string };

type ConnState = {
  loaded: boolean;
  /** Bumped on every completed /api/connections load — lets consumers react
   * once per *fresh* tree (reloadToken alone fires before the refetch lands). */
  loadSeq: number;
  workspace: string;
  workspaces: string[];
  groups: ConnGroup[];
  current: CurrentConn;
  /** Selected table (the sidebar highlight); cleared when custom SQL runs. */
  currentTable: string | null;
  /** db -> last known health, painted as the sidebar dots. */
  health: Record<string, HealthState>;
  /** true while the header button is probing every connection. */
  checking: boolean;
  /** `db@env` -> last table/key list (session cache: instant paint + SWR). */
  tcache: Record<string, TablesResponse>;
  /** Bumped when something outside the workbench (currently: the workspace
   * manager after add/remove) needs `/api/connections` reloaded. */
  reloadToken: number;
  keepAlive: KeepAliveResponse | null;
  cloudStatus: ConnectionsResponse["cloudStatus"];
  setConnMeta: (workspace: string, workspaces: string[], groups: ConnGroup[], cloudStatus?: ConnectionsResponse["cloudStatus"]) => void;
  setCloudStatus: (status: ConnectionsResponse["cloudStatus"]) => void;
  setCurrent: (current: CurrentConn) => void;
  setCurrentTable: (table: string | null) => void;
  setHealth: (db: string, ok: boolean, error?: string) => void;
  setChecking: (checking: boolean) => void;
  putTcache: (key: string, data: TablesResponse) => void;
  dropTcache: (key: string) => void;
  requestReload: () => void;
  setKeepAlive: (keepAlive: KeepAliveResponse | null) => void;
};

/** Connection-tree state shared by the shell (production context), header
 * (workspace/health), workbench and sidebar (connections and tables). */
const knownDbLabels = new Map<string, string>();

function rememberDbLabels(groups: ConnGroup[]): void {
  for (const group of groups) {
    for (const item of group.items) {
      if (item.label) knownDbLabels.set(item.db, item.label);
    }
  }
}

export const useConnStore = create<ConnState>((set) => ({
  loaded: false,
  loadSeq: 0,
  workspace: "",
  workspaces: [],
  groups: [],
  current: null,
  currentTable: null,
  health: {},
  checking: false,
  tcache: {},
  reloadToken: 0,
  keepAlive: null,
  cloudStatus: undefined,
  setConnMeta: (workspace, workspaces, groups, cloudStatus) => {
    rememberDbLabels(groups);
    set((s) => ({ workspace, workspaces, groups, cloudStatus, loaded: true, loadSeq: s.loadSeq + 1 }));
  },
  setCloudStatus: (cloudStatus) => set({ cloudStatus }),
  setCurrent: (current) => set({ current }),
  setCurrentTable: (currentTable) => set({ currentTable }),
  setHealth: (db, ok, error) =>
    set((s) => ({ health: { ...s.health, [db]: { ok, error } } })),
  setChecking: (checking) => set({ checking }),
  putTcache: (key, data) => set((s) => ({ tcache: { ...s.tcache, [key]: data } })),
  dropTcache: (key) =>
    set((s) => {
      const tcache = { ...s.tcache };
      delete tcache[key];
      return { tcache };
    }),
  requestReload: () => set((s) => ({ reloadToken: s.reloadToken + 1 })),
  setKeepAlive: (keepAlive) => set({ keepAlive }),
}));

export function connectionEnvLabel(env: ConnEnv): string {
  if (env.workspaceLabel) return `${env.display_env || "default"} · ${env.workspaceLabel}`;
  return env.label || (env.source === "cloud" ? env.display_env || t("platform_default") : env.env || "default");
}

export function localTargetRoute(env: string | null | undefined): boolean {
  return env?.startsWith("local-target:local:") === true;
}

export function needsLocalTargetChoice(item: ConnItem): boolean {
  const labels = item.envs.filter((env) => localTargetRoute(env.env)).map((env) => env.display_env ?? null);
  return new Set(labels).size < labels.length;
}

function matchingEnvironments(db: string | null, env: string | null): ConnEnv[] {
  if (!db) return [];
  return useConnStore.getState().groups.flatMap((group) => group.items)
    .filter((item) => item.db === db).flatMap((item) => item.envs.filter((entry) => entry.env === env));
}

export function connectionTargetId(db: string | null, env: string | null): string | undefined {
  const matches = matchingEnvironments(db, env);
  return matches.length === 1 ? matches[0].targetId : undefined;
}

export function ambiguousConnection(db: string, env: string | null): boolean {
  return matchingEnvironments(db, env).length > 1;
}

export function federatedRoute(env: string | null | undefined): boolean {
  return env?.startsWith("cloud:f:") === true;
}

export function cloudRouteVisible(groups: ConnGroup[], env: string | null | undefined): boolean {
  return !federatedRoute(env) || groups.some((group) => group.items.some((item) =>
    item.envs.some((entry) => entry.env === env && entry.source === "cloud")));
}

export function defaultEnvFor(item: ConnItem): string | null {
  const configured = item.envs.filter((entry) => entry.source !== "cloud");
  const candidates = configured.length ? configured : item.envs;
  const preferred = candidates.find((entry) =>
    (entry.source === "cloud" || entry.workspaceLabel ? entry.display_env : entry.env) === "dev");
  return (preferred ?? candidates[0])?.env ?? null;
}

/** Extract the short provider name (e.g. "YLab") from a full federated label
 * like "YLab · https://console.yiminlab.site/ · production". */
export function shortProviderLabel(label: string | undefined | null): string | null {
  const trimmed = label?.trim();
  if (!trimmed) return null;
  const head = trimmed.split(" · ")[0]?.trim();
  return head || trimmed;
}

/** Return the concise badge text for a federated cloud environment, appending
 * the profile name only when multiple distinct providers share the same short label. */
export function providerBadgeLabel(env: ConnEnv, siblings?: ConnEnv[]): string {
  const short = env.providerShortLabel?.trim() || shortProviderLabel(env.providerLabel) || t("cloud_source");
  if (!siblings?.length) return short;
  const sameShort = new Set(
    siblings
      .filter((entry) => entry.source === "cloud")
      .filter((entry) => (entry.providerShortLabel?.trim() || shortProviderLabel(entry.providerLabel) || t("cloud_source")) === short)
      .map((entry) => entry.providerLabel || entry.providerProfile || short),
  );
  if (sameShort.size > 1 && env.providerProfile?.trim()) {
    return `${short} · ${env.providerProfile.trim()}`;
  }
  return short;
}

/** Resolve the human-readable database label for a logical db or opaque cloud-db id,
 * retaining the last seen label if the cloud item was later folded or went offline. */
export function displayDatabaseName(db: string): string {
  const item = useConnStore.getState().groups.flatMap((group) => group.items).find((entry) => entry.db === db);
  if (item?.label) {
    knownDbLabels.set(db, item.label);
    return item.label;
  }
  return knownDbLabels.get(db) || db;
}

/** Keep route IDs in tab/request state and show the environment name to users. */
export function displayConnectionEnvironment(db: string, env: string | null): string {
  if (env?.startsWith("cloud:") || localTargetRoute(env)) {
    const state = useConnStore.getState();
    const item = state.groups.flatMap((group) => group.items).find((candidate) => candidate.db === db);
    const entry = item?.envs.find((candidate) => candidate.env === env);
    if (entry?.source === "cloud") {
      if (entry.localCloudPill) return `${connectionEnvLabel(entry)} ☁`;
      return `${connectionEnvLabel(entry)} · ${providerBadgeLabel(entry, item?.envs)}`;
    }
    if (entry?.workspaceLabel) return connectionEnvLabel(entry);
    if (!entry && state.cloudStatus) return t("cloud_target_unavailable");
  }
  return displayEnvironment(db, env);
}
