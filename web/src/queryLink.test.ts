import { describe, expect, it } from "vitest";
import { decodeFocus, decodeQueryLink, encodeFocusSearch, encodeQueryLink, focusTitle, formatCliExecCommand } from "./queryLink";

describe("query link codec", () => {
  it("round-trips Chinese, newlines, quotes and symbols", () => {
    const original = {
      db: "shop",
      env: "prod",
      sql: "select '中文\"x\"'\nfrom orders where note like '%a&b=c%';",
    };
    const link = encodeQueryLink("http://localhost:9876/quarry/", original);
    const parsed = decodeQueryLink(new URL(link).search);
    expect(parsed).toEqual(original);
  });

  it("treats empty env as null", () => {
    const parsed = decodeQueryLink("?db=testpg&env=&sql=select%201");
    expect(parsed).toEqual({ db: "testpg", env: null, sql: "select 1" });
  });

  it("returns null when required params are missing", () => {
    expect(decodeQueryLink("?db=testpg")).toBeNull();
    expect(decodeQueryLink("?sql=select%201")).toBeNull();
  });
});

describe("focus URL", () => {
  it("encodes db/env/table and strips leftover sql", () => {
    expect(encodeFocusSearch({ db: "shop", env: "dev", table: "customers" })).toBe(
      "?db=shop&env=dev&table=customers",
    );
    expect(encodeFocusSearch({ db: null, env: null, table: null })).toBe("");
  });

  it("decodes a focus URL and ignores share links", () => {
    expect(decodeFocus("?db=shop&env=dev&table=customers")).toEqual({
      db: "shop",
      env: "dev",
      table: "customers",
    });
    expect(decodeFocus("?db=shop&sql=select%201")).toBeNull();
    expect(decodeFocus("?sql=select%201")).toBeNull();
  });

  it("builds a title the address bar can share with an agent", () => {
    expect(focusTitle({ db: null, env: null, table: null })).toBe("Quarry");
    expect(focusTitle({ db: "shop", env: "dev", table: null })).toBe("shop@dev");
    expect(focusTitle({ db: "shop", env: "dev", table: "customers" })).toBe("shop@dev · customers");
  });
});

describe("query link path", () => {
  it("uses the tool path independently of workspace names", () => {
    const url = new URL(encodeQueryLink("http://localhost/quarry/example/", {
      db: "planning", env: "dev", sql: "select 1",
    }));
    expect(url.pathname).toBe("/quarry/");
    expect(url.searchParams.get("db")).toBe("planning");
  });
});

describe("formatCliExecCommand", () => {
  it("formats local target with workspace, env, and safely quoted SQL", () => {
    expect(formatCliExecCommand({
      db: "matrix_runtime",
      env: "dev",
      workspace: "/Users/me/.config/quarry/brain",
      sql: "SELECT 'it''s ok' FROM sessions\nLIMIT 5",
    })).toBe(
      "qy --workspace '/Users/me/.config/quarry/brain' exec 'matrix_runtime' --env 'dev' --sql 'SELECT '\\''it'\\'''\\''s ok'\\'' FROM sessions\nLIMIT 5'",
    );
  });

  it("uses exact cloud resource ID when targeting a cloud route", () => {
    expect(formatCliExecCommand({
      db: "auth_db",
      env: "cloud:f:abc123",
      targetId: "f:abc123",
      sql: "SELECT 1",
    })).toBe("qy exec 'f:abc123' --sql 'SELECT 1'");
  });

  it("uses exact local target ID instead of synthetic GUI disambiguation aliases", () => {
    const localId = "local:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef:auth_db";
    expect(formatCliExecCommand({
      db: "local-db:0123456789abcdef:auth_db",
      env: `local-target:${localId}`,
      targetId: localId,
      sql: "SELECT 1",
    })).toBe(`qy exec '${localId}' --sql 'SELECT 1'`);
  });
});
