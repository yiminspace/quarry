export type HistEntry = { sql: string; db: string | null; env: string | null; targetId?: string; ts: number };

export const SQL_HISTORY_STORAGE_KEY = "qy_hist";
export const SQL_HISTORY_MAX_ENTRIES = 1000;

export function normalizeHistEntry(h: unknown): HistEntry | null {
  if (typeof h === "string") return h ? { sql: h, db: null, env: null, ts: 0 } : null;
  if (!h || typeof h !== "object") return null;
  const o = h as Partial<HistEntry>;
  if (typeof o.sql !== "string" || !o.sql) return null;
  return { sql: o.sql, db: o.db ?? null, env: o.env ?? null, targetId: o.targetId ?? undefined, ts: o.ts ?? 0 };
}

export function unshiftHistEntry(
  prev: HistEntry[],
  sql: string,
  db: string | null,
  env: string | null,
  targetId?: string,
  now = Date.now(),
): HistEntry[] {
  if (prev[0]?.sql === sql && prev[0].db === db && prev[0].env === env && prev[0].targetId === targetId) return prev;
  return [{ sql, db, env, targetId, ts: now }, ...prev].slice(0, SQL_HISTORY_MAX_ENTRIES);
}

export type HistoryNavState = {
  hi: number;
  draft: string;
  draftMeta: { db: string | null; env: string | null };
};

export function createHistoryNavState(): HistoryNavState {
  return { hi: -1, draft: "", draftMeta: { db: null, env: null } };
}

/**
 * Pure state transition for `pushHist` / `keepDraft`: rescues any orphaned
 * hand-written draft held in `nav.draft` while mid-history navigation (`hi !== -1`)
 * before pushing `sql` and resetting `hi` back to `-1`.
 */
export function applyPushHistory(
  entries: HistEntry[],
  nav: HistoryNavState,
  sql: string,
  db: string | null,
  env: string | null,
  resolveTargetId: (d: string | null, e: string | null) => string | undefined,
  now = Date.now(),
): { entries: HistEntry[]; nav: HistoryNavState } {
  let next = entries;
  if (nav.hi !== -1) {
    const orphan = nav.draft.trim();
    if (orphan && orphan !== sql.trim()) {
      next = unshiftHistEntry(
        next,
        orphan,
        nav.draftMeta.db,
        nav.draftMeta.env,
        resolveTargetId(nav.draftMeta.db, nav.draftMeta.env),
        now,
      );
    }
  }
  const trimmed = sql.trim();
  if (trimmed) {
    next = unshiftHistEntry(next, trimmed, db, env, resolveTargetId(db, env), now);
  }
  return { entries: next, nav: { ...nav, hi: -1 } };
}

export function applyKeepDraft(
  entries: HistEntry[],
  nav: HistoryNavState,
  current: string,
  nextSql: string,
  db: string | null,
  env: string | null,
  resolveTargetId: (d: string | null, e: string | null) => string | undefined,
  now = Date.now(),
): { entries: HistEntry[]; nav: HistoryNavState } {
  const s = current.trim();
  if (s && s !== nextSql.trim()) {
    return applyPushHistory(entries, nav, s, db, env, resolveTargetId, now);
  }
  return { entries, nav };
}
