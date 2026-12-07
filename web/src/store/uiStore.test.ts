import { beforeEach, describe, expect, it } from "vitest";
import { autoRunEnabled, useUiStore } from "./uiStore";

describe("autoRunEnabled production classification invariant", () => {
  beforeEach(() => {
    localStorage.clear();
    useUiStore.setState({ autoRunPreferences: {} });
  });

  it("defaults production=true to off and non-production to on in standalone mode", () => {
    expect(autoRunEnabled({ workspace: "w", db: "shop", env: "main", production: true }, {})).toBe(false);
    expect(autoRunEnabled({ workspace: "w", db: "shop", env: "dev", production: false }, {})).toBe(true);
  });

  it("treats environment names including prod and jp as labels only", () => {
    expect(autoRunEnabled({ workspace: "w", db: "shop", env: "prod", production: false }, {})).toBe(true);
    expect(autoRunEnabled({ workspace: "w", db: "shop", env: "jp", production: true }, {})).toBe(false);
    expect(autoRunEnabled({ workspace: "w", db: "shop", env: "jp", production: false }, {})).toBe(true);
  });

  it("fails closed when target or production metadata is missing", () => {
    expect(autoRunEnabled(null, {})).toBe(false);
    expect(autoRunEnabled({ workspace: "w", db: "shop", env: "dev" }, {})).toBe(false);
  });

  it("scopes opt-in by workspace, db, env, and production flag so reclassification resets it", () => {
    const devTarget = { workspace: "w", db: "shop", env: "jp", production: false };
    const prodTarget = { workspace: "w", db: "shop", env: "jp", production: true };
    const otherWs = { workspace: "other", db: "shop", env: "jp", production: true };

    useUiStore.getState().setAutoRun(devTarget, true);
    expect(autoRunEnabled(prodTarget, useUiStore.getState().autoRunPreferences)).toBe(false);

    useUiStore.getState().setAutoRun(prodTarget, true);
    expect(autoRunEnabled(prodTarget, useUiStore.getState().autoRunPreferences)).toBe(true);
    expect(autoRunEnabled(otherWs, useUiStore.getState().autoRunPreferences)).toBe(false);
  });
});
