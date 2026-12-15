import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import {
  checkCssCustomProperties,
  checkDesignTokens,
  checkProductionPolicy,
  checkSqlWriteSites,
  checkStorageKeys,
  collectDeclaredCssVars,
  runAll,
} from "./check-invariants.mjs";

const SRC_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../src");

describe("frontend static invariants", () => {
  it("passes cleanly across the live web/src tree", () => {
    expect(runAll(SRC_DIR)).toEqual([]);
  });

  it("rejects literal hex, functional, and named colors in CSS", () => {
    expect(checkDesignTokens(".btn { color: #c0824f; }", "App.css").length).toBeGreaterThan(0);
    expect(checkDesignTokens(".btn { background: rgba(14, 17, 22, 0.5); }", "App.css").length).toBeGreaterThan(0);
    expect(checkDesignTokens(".btn { color: oklch(0.7 0.1 40); }", "App.css").length).toBeGreaterThan(0);
    expect(checkDesignTokens(".btn { color: white; }", "App.css").length).toBeGreaterThan(0);
  });

  it("allows CSS custom properties, color-mix over tokens, selectors, and comments", () => {
    const valid = `
      /* issue #106 comment mentioning #ffffff and rgb(1, 2, 3) */
      #runBtn {
        color: var(--accent-ink);
        background: color-mix(in srgb, var(--accent) 20%, transparent);
        border: 1px solid currentColor;
      }
    `;
    expect(checkDesignTokens(valid, "App.css")).toEqual([]);
  });

  it("rejects undefined CSS custom properties without fallback including multiline var()", () => {
    const declared = new Set(["--fg", "--acc"]);
    expect(checkCssCustomProperties(".btn { color: var(--missing-token); }", "App.css", declared).length).toBe(1);
    expect(checkCssCustomProperties(".btn {\n  color: var(\n    --missing-token\n  );\n}", "App.css", declared)).toEqual([
      "App.css:2: undefined CSS custom property '--missing-token' without fallback (declare in CSS or use a Voyage token)",
    ]);
    expect(checkCssCustomProperties(".btn { color: var(--missing-token, var(--fg)); }", "App.css", declared)).toEqual([]);
    expect(checkCssCustomProperties(".btn { color: var(--fg); }", "App.css", declared)).toEqual([]);
  });

  it("collects unconditional Voyage and app CSS vars without CLI flags or scoped/conditional overrides", () => {
    const { declared, voyageLoaded } = collectDeclaredCssVars(SRC_DIR);
    expect(voyageLoaded).toBe(true);
    // Unconditional Voyage base/global/matrix tokens & app tokens
    expect(declared.has("--fg")).toBe(true);
    expect(declared.has("--accent")).toBe(true);
    expect(declared.has("--ok-fg")).toBe(true);
    expect(declared.has("--vg-mono")).toBe(true);
    expect(declared.has("--ui-line")).toBe(true);
    // CLI flags in queryLink.ts must not pollute declared CSS vars
    expect(declared.has("--workspace")).toBe(false);
    expect(declared.has("--env")).toBe(false);
    expect(declared.has("--sql")).toBe(false);
    // Conditional style overrides & scoped exam/component tokens must not be treated as globally available
    expect(declared.has("--line2-c")).toBe(false);
    expect(declared.has("--blur")).toBe(false);
    expect(declared.has("--vg-exam-ink")).toBe(false);
    expect(declared.has("--vg-ctl-h")).toBe(false);
    expect(declared.has("--vg-spinner-size")).toBe(false);
  });

  it("rejects literal colors in TSX inline styles and props", () => {
    expect(checkDesignTokens(`<div style={{ color: "#ff0000" }} />`, "Comp.tsx").length).toBeGreaterThan(0);
    expect(checkDesignTokens(`<div style={{ backgroundColor: "rgb(1, 2, 3)" }} />`, "Comp.tsx").length).toBeGreaterThan(0);
    expect(checkDesignTokens(`<svg fill="red" />`, "Comp.tsx").length).toBeGreaterThan(0);
    expect(checkDesignTokens(`<div style={{ color: "var(--fg)" }} /><svg fill="currentColor" />`, "Comp.tsx")).toEqual([]);
  });

  it("rejects unregistered and banned storage keys", () => {
    expect(checkStorageKeys(`localStorage.setItem("qy_rogue_key", "1")`, "Comp.tsx").length).toBeGreaterThan(0);
    expect(checkStorageKeys(`localStorage.setItem("qy_assistant_language", "en")`, "Comp.tsx").length).toBeGreaterThan(0);
    expect(checkStorageKeys(`localStorage.getItem("qy_tabs")`, "Comp.tsx")).toEqual([]);
  });

  it("rejects environment-name heuristics inside autoRunEnabled", () => {
    const bad = `export function autoRunEnabled(target, prefs) { if (target.env === "prod") return false; return !target.production; }`;
    expect(checkProductionPolicy(bad, "uiStore.ts").length).toBeGreaterThan(0);
  });

  it("rejects unaudited direct tabsStore SQL overwrites that could drop drafts", () => {
    expect(
      checkSqlWriteSites(`useTabsStore.getState().updateActiveTab({ sql: "" });`, "src/Toolbar.tsx").length,
    ).toBeGreaterThan(0);
    expect(
      checkSqlWriteSites(`<button onClick={() => updateTab(activeId, { sql: "" })} />`, "src/ResultWorkbench.tsx").length,
    ).toBeGreaterThan(0);
    expect(
      checkSqlWriteSites(`useTabsStore.getState().updateActiveTab({ db: null, env: null });`, "src/WorkspaceModal.tsx"),
    ).toEqual([]);
  });
});
