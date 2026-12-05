export type QueryLinkPayload = {
  db: string;
  env: string | null;
  sql: string;
  targetId?: string;
};

/** Address-bar focus (no `sql`) — restore selection, never auto-run. */
export type FocusPayload = {
  db: string | null;
  env: string | null;
  table: string | null;
  targetId?: string;
};

function normalizeEnv(env: string | null): string | null {
  if (env === null) return null;
  return env.trim() === "" ? null : env;
}

export function encodeQueryLink(baseHref: string, payload: QueryLinkPayload): string {
  const url = new URL(baseHref);
  url.pathname = "/quarry/";
  const params = new URLSearchParams(url.search);
  params.set("db", payload.db);
  params.set("sql", payload.sql);
  if (payload.env) params.set("env", payload.env);
  else params.delete("env");
  if (payload.targetId) params.set("target", payload.targetId);
  else params.delete("target");
  url.search = params.toString();
  return url.toString();
}

export function decodeQueryLink(search: string): QueryLinkPayload | null {
  const params = new URLSearchParams(search);
  const db = params.get("db");
  const sql = params.get("sql");
  if (!db || sql === null) return null;
  const targetId = params.get("target");
  return { db, env: normalizeEnv(params.get("env")), sql, ...(targetId ? { targetId } : {}) };
}

export function encodeFocusSearch(payload: FocusPayload): string {
  const params = new URLSearchParams();
  if (payload.db) params.set("db", payload.db);
  if (payload.env) params.set("env", payload.env);
  if (payload.targetId) params.set("target", payload.targetId);
  if (payload.table) params.set("table", payload.table);
  const q = params.toString();
  return q ? `?${q}` : "";
}

export function decodeFocus(search: string): (FocusPayload & { db: string }) | null {
  const params = new URLSearchParams(search);
  if (params.has("sql")) return null;
  const db = params.get("db");
  if (!db) return null;
  const table = params.get("table");
  const targetId = params.get("target");
  return { db, env: normalizeEnv(params.get("env")), table: table && table.trim() ? table : null, ...(targetId ? { targetId } : {}) };
}

export function focusTitle(payload: FocusPayload): string {
  if (!payload.db) return "Quarry";
  const conn = payload.env ? `${payload.db}@${payload.env}` : payload.db;
  return payload.table ? `${conn} · ${payload.table}` : conn;
}

export type CliExecCommandPayload = {
  db: string;
  env: string | null;
  sql: string;
  workspace?: string | null;
  targetId?: string;
};

function shellSingleQuote(value: string): string {
  return `'${value.replace(/'/g, `'\\''`)}'`;
}

/** Build a ready-to-run `qy exec` shell command for the active tab. */
export function formatCliExecCommand(payload: CliExecCommandPayload): string {
  const parts: string[] = ["qy"];
  if (payload.workspace && payload.workspace.trim()) {
    parts.push("--workspace", shellSingleQuote(payload.workspace.trim()));
  }
  parts.push("exec");
  const isCloudTarget = payload.targetId?.startsWith("f:") || payload.env?.startsWith("cloud:");
  const isSyntheticLocal = payload.db.startsWith("local-db:") || payload.env?.startsWith("local-target:");
  const exactLocalId = payload.targetId?.startsWith("local:")
    ? payload.targetId
    : payload.env?.startsWith("local-target:")
      ? payload.env.slice("local-target:".length)
      : undefined;
  if (isCloudTarget && payload.targetId) {
    parts.push(shellSingleQuote(payload.targetId));
  } else if (isSyntheticLocal && exactLocalId) {
    parts.push(shellSingleQuote(exactLocalId));
  } else {
    parts.push(shellSingleQuote(payload.db));
    if (payload.env && !payload.env.startsWith("cloud:") && !payload.env.startsWith("remote:") && !payload.env.startsWith("local-target:")) {
      parts.push("--env", shellSingleQuote(payload.env));
    }
  }
  const sql = payload.sql.trim() || "SELECT 1";
  parts.push("--sql", shellSingleQuote(sql));
  return parts.join(" ");
}
