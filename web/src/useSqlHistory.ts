import { personalStorage, subscribeNativeRecordsReplaced } from "./platform";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { cloudRouteVisible, connectionTargetId, useConnStore } from "./store/connStore";
import {
  applyKeepDraft,
  applyPushHistory,
  createHistoryNavState,
  normalizeHistEntry,
  SQL_HISTORY_MAX_ENTRIES,
  SQL_HISTORY_STORAGE_KEY,
  type HistEntry,
  type HistoryNavState,
} from "./sqlHistory";

export type { HistEntry } from "./sqlHistory";

const STORAGE_KEY = SQL_HISTORY_STORAGE_KEY;
const MAX_ENTRIES = SQL_HISTORY_MAX_ENTRIES;

function readHistory(): HistEntry[] {
  try {
    const raw = JSON.parse(personalStorage.getItem(STORAGE_KEY) ?? "[]");
    if (!Array.isArray(raw)) return [];
    return raw.map(normalizeHistEntry).filter((e): e is HistEntry => e !== null);
  } catch {
    return [];
  }
}

function persist(entries: HistEntry[]): void {
  try {
    personalStorage.setItem(STORAGE_KEY, JSON.stringify(entries));
  } catch {
    // storage full/unavailable — history just won't survive a reload
  }
}

/**
 * Owns the SQL history list plus the "never silently lose a hand-written
 * draft" invariant: any site that's about to overwrite the editor (table
 * click, saved query, history recall, …) must call `keepDraft` first so the
 * draft is recoverable from history instead of vanishing.
 *
 * Cmd/Ctrl+Up/Down walks history without touching it (`navigateHistory`);
 * only `pushHist` (called on run, or via `keepDraft`) mutates the list.
 *
 * Subtlety: while mid-navigation (`hiRef` pointing at a recalled entry, not
 * -1), the user's ORIGINAL hand-written draft lives only in `draftRef` — it
 * is neither in `history` nor the `current` value any overwrite site sees.
 * `pushHist` is the single choke point that resets `hiRef` back to -1
 * (whether reached directly, e.g. running the recalled query, or via
 * `keepDraft`, e.g. clicking a table while mid-navigation), so it also
 * rescues that orphaned draft into history first — otherwise it would
 * become silently unreachable the moment `hiRef` resets.
 */
export function useSqlHistory() {
  const groups = useConnStore((state) => state.groups);
  const [browserHistory, setHistory] = useState<HistEntry[]>(() => readHistory());
  const [executionHistory, setExecutionHistory] = useState<HistEntry[]>([]);
  useEffect(() => subscribeNativeRecordsReplaced((keys) => {
    if (keys.has(STORAGE_KEY)) setHistory(readHistory());
  }), []);
  useEffect(() => {
    if (document.querySelector('meta[name="quarry-mode"]')?.getAttribute("content") !== "native") return;
    const controller = new AbortController();
    async function reload() {
      try {
        const response = await fetch("/api/history", { cache: "no-store", signal: controller.signal });
        if (!response.ok) return;
        const entries: unknown = (await response.json()).history;
        if (Array.isArray(entries)) setExecutionHistory(entries.map(normalizeHistEntry).filter((entry): entry is HistEntry => entry !== null));
      } catch { /* Local browser drafts remain available. */ }
    }
    void reload();
    window.addEventListener("focus", reload);
    return () => {
      controller.abort();
      window.removeEventListener("focus", reload);
    };
  }, []);
  const history = useMemo(() => {
    if (!executionHistory.length) return browserHistory.filter((entry) => cloudRouteVisible(groups, entry.env));
    const seen = new Set<string>();
    return [...browserHistory, ...executionHistory].sort((a, b) => b.ts - a.ts).filter((entry) => {
      if (!cloudRouteVisible(groups, entry.env)) return false;
      const key = JSON.stringify([entry.targetId ?? [entry.db, entry.env], entry.sql]);
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    }).slice(0, MAX_ENTRIES);
  }, [browserHistory, executionHistory, groups]);
  const navRef = useRef<HistoryNavState>(createHistoryNavState());

  const pushHist = useCallback((sql: string, db: string | null, env: string | null) => {
    const navSnapshot = navRef.current;
    navRef.current = { ...navSnapshot, hi: -1 };
    setHistory((prev) => {
      const { entries } = applyPushHistory(prev, navSnapshot, sql, db, env, connectionTargetId);
      if (entries !== prev) persist(entries);
      return entries;
    });
  }, []);

  const keepDraft = useCallback(
    (current: string, next: string, db: string | null, env: string | null) => {
      const navSnapshot = navRef.current;
      const trimmed = current.trim();
      if (trimmed && trimmed !== next.trim()) {
        navRef.current = { ...navSnapshot, hi: -1 };
        setHistory((prev) => {
          const { entries } = applyKeepDraft(prev, navSnapshot, current, next, db, env, connectionTargetId);
          if (entries !== prev) persist(entries);
          return entries;
        });
      }
    },
    [],
  );

  const finishHistoryNavigation = useCallback(() => {
    if (navRef.current.hi !== -1) pushHist("", null, null);
  }, [pushHist]);

  // Walks history in-place without recording it; the in-progress draft is
  // stashed on the way up and restored once navigation returns past the
  // most recent entry (the legacy Cmd/Ctrl+Up/Down behavior).
  const navigateHistory = useCallback(
    (
      dir: "up" | "down",
      currentValue: string,
      db: string | null = null,
      env: string | null = null,
    ): string | null => {
      if (dir === "up") {
        if (navRef.current.hi >= history.length - 1) return null;
        if (navRef.current.hi === -1) {
          navRef.current.draft = currentValue;
          navRef.current.draftMeta = { db, env };
        }
        navRef.current.hi += 1;
        return history[navRef.current.hi]?.sql ?? null;
      }
      if (navRef.current.hi <= -1) return null;
      if (navRef.current.hi === 0) {
        navRef.current.hi = -1;
        return cloudRouteVisible(groups, navRef.current.draftMeta.env) ? navRef.current.draft : null;
      }
      navRef.current.hi -= 1;
      return history[navRef.current.hi]?.sql ?? null;
    },
    [groups, history],
  );

  return { history, pushHist, keepDraft, finishHistoryNavigation, navigateHistory };
}
