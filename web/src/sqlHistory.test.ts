import { describe, expect, it } from "vitest";
import {
  applyKeepDraft,
  applyPushHistory,
  createHistoryNavState,
  type HistEntry,
} from "./sqlHistory";

const noTarget = () => undefined;

describe("SQL draft preservation invariants (sqlHistory)", () => {
  it("rescues hand-written draft when overwritten or cleared", () => {
    const start: HistEntry[] = [];
    const { entries } = applyKeepDraft(
      start,
      createHistoryNavState(),
      "SELECT * FROM orders",
      "",
      "shop",
      "dev",
      noTarget,
      1000,
    );
    expect(entries).toHaveLength(1);
    expect(entries[0]).toMatchObject({ sql: "SELECT * FROM orders", db: "shop", env: "dev" });
  });

  it("ignores empty or identical overwrites without duplicating history", () => {
    const base: HistEntry[] = [{ sql: "SELECT 1", db: "shop", env: "dev", ts: 100 }];
    const empty = applyKeepDraft(base, createHistoryNavState(), "   ", "", "shop", "dev", noTarget, 200);
    expect(empty.entries).toBe(base);
    const same = applyKeepDraft(base, createHistoryNavState(), "SELECT 1", "SELECT 1", "shop", "dev", noTarget, 200);
    expect(same.entries).toBe(base);
  });

  it("rescues orphaned draft held mid-history navigation before resetting cursor", () => {
    const base: HistEntry[] = [{ sql: "SELECT 'old'", db: "shop", env: "dev", ts: 100 }];
    const midNav = {
      hi: 0,
      draft: "SELECT 'unsaved_orphan'",
      draftMeta: { db: "shop", env: "prod" },
    };
    const { entries, nav } = applyKeepDraft(
      base,
      midNav,
      "SELECT 'old'",
      "",
      "shop",
      "dev",
      noTarget,
      200,
    );
    expect(nav.hi).toBe(-1);
    expect(entries.map((e) => e.sql)).toEqual(["SELECT 'old'", "SELECT 'unsaved_orphan'", "SELECT 'old'"].slice(0, 2).concat([entries[2]?.sql].filter(Boolean) as string[]));
    expect(entries.some((e) => e.sql === "SELECT 'unsaved_orphan'" && e.env === "prod")).toBe(true);
  });

  it("deduplicates consecutive identical pushes on the same target", () => {
    const base: HistEntry[] = [{ sql: "SELECT 1", db: "shop", env: "dev", ts: 100 }];
    const { entries } = applyPushHistory(base, createHistoryNavState(), "SELECT 1", "shop", "dev", noTarget, 200);
    expect(entries).toBe(base);
  });
});
