import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

/**
 * Registered browser storage keys and scoped prefixes used by the Quarry SPA.
 * Adding a new key requires registering it here (and covering its persistence
 * in tests) instead of maintaining a separate prose list in TESTING.md.
 */
export const ALLOWED_STORAGE_KEYS = new Set([
  "qy_assistant_conversations",
  "qy_assistant_prompt_drafts",
  "qy_ati",
  "qy_auto_run",
  "qy_collapsed",
  "qy_debug_images",
  "qy_edh",
  "qy_empty_tab_groups",
  "qy_hist",
  "qy_hosted_config:v1",
  "qy_hosted_update_dismissed",
  "qy_lang",
  "qy_last_seen_version",
  "qy_maxrows",
  "qy_native:",
  "qy_pending_query_history",
  "qy_platform:",
  "qy_result",
  "qy_sw",
  "qy_tabres",
  "qy_tabs",
  "qy_ui",
]);

export const BANNED_STORAGE_KEYS = new Set([
  "qy_assistant_language",
]);

const NAMED_CSS_COLORS = new Set([
  "aliceblue", "antiquewhite", "aqua", "aquamarine", "azure", "beige", "bisque",
  "black", "blanchedalmond", "blue", "blueviolet", "brown", "burlywood",
  "cadetblue", "chartreuse", "chocolate", "coral", "cornflowerblue", "cornsilk",
  "crimson", "cyan", "darkblue", "darkcyan", "darkgoldenrod", "darkgray",
  "darkgreen", "darkgrey", "darkkhaki", "darkmagenta", "darkolivegreen",
  "darkorange", "darkorchid", "darkred", "darksalmon", "darkseagreen",
  "darkslateblue", "darkslategray", "darkslategrey", "darkturquoise",
  "darkviolet", "deeppink", "deepskyblue", "dimgray", "dimgrey", "dodgerblue",
  "firebrick", "floralwhite", "forestgreen", "fuchsia", "gainsboro",
  "ghostwhite", "gold", "goldenrod", "gray", "green", "greenyellow", "grey",
  "honeydew", "hotpink", "indianred", "indigo", "ivory", "khaki", "lavender",
  "lavenderblush", "lawngreen", "lemonchiffon", "lightblue", "lightcoral",
  "lightcyan", "lightgoldenrodyellow", "lightgray", "lightgreen", "lightgrey",
  "lightpink", "lightsalmon", "lightseagreen", "lightskyblue", "lightslategray",
  "lightslategrey", "lightsteelblue", "lightyellow", "lime", "limegreen",
  "linen", "magenta", "maroon", "mediumaquamarine", "mediumblue",
  "mediumorchid", "mediumpurple", "mediumseagreen", "mediumslateblue",
  "mediumspringgreen", "mediumturquoise", "mediumvioletred", "midnightblue",
  "mintcream", "mistyrose", "moccasin", "navajowhite", "navy", "oldlace",
  "olive", "olivedrab", "orange", "orangered", "orchid", "palegoldenrod",
  "palegreen", "paleturquoise", "palevioletred", "papayawhip", "peachpuff",
  "peru", "pink", "plum", "powderblue", "purple", "rebeccapurple", "red",
  "rosybrown", "royalblue", "saddlebrown", "salmon", "sandybrown", "seagreen",
  "seashell", "sienna", "silver", "skyblue", "slateblue", "slategray",
  "slategrey", "snow", "springgreen", "steelblue", "tan", "teal", "thistle",
  "tomato", "turquoise", "violet", "wheat", "white", "whitesmoke", "yellow",
  "yellowgreen",
]);

const COLOR_FUNC_RE = /\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch)\s*\(/i;
const HEX_COLOR_RE = /#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\b/;
const CSS_COLOR_DECL_RE = /^\s*(?:--[\w-]+|color|background(?:-color)?|border(?:-(?:top|right|bottom|left))?(?:-color)?|outline(?:-color)?|fill|stroke|caret-color|accent-color|text-decoration-color|box-shadow|text-shadow)\s*:\s*([^;{}]+)/i;
const JSX_COLOR_STYLE_RE = /\b(?:color|background|backgroundColor|borderColor|borderTopColor|borderRightColor|borderBottomColor|borderLeftColor|outlineColor|fill|stroke)\s*[:=]\s*["'`]([^"'`]+)["'`]/g;
const CSS_VAR_DECL_RE = /(--[a-zA-Z0-9_-]+)\s*:/g;
const TS_CSS_VAR_SET_RE = /(?:\.setProperty\(\s*["'`](--[a-zA-Z0-9_-]+)["'`]\s*,|[{,]\s*["'`](--[a-zA-Z0-9_-]+)["'`]\s*:)/g;
const CSS_VAR_REF_RE = /var\(\s*(--[a-zA-Z0-9_-]+)\s*([,)])/g;
const VOYAGE_MODE_SEL_RE = /^\.vg\[data-mode=['"](dark|light)['"]\]$/;
const VOYAGE_THEME_MODE_SEL_RE = /^\.vg(?:\[data-theme=['"]([a-z0-9-]+)['"]\]\[data-mode=['"](dark|light)['"]\]|\[data-mode=['"](dark|light)['"]\]\[data-theme=['"]([a-z0-9-]+)['"]\])$/;

/** Strip JS/CSS block and line comments while preserving newlines for line numbers. */
export function stripComments(source, isCss) {
  let out = "";
  let i = 0;
  let quote = null;
  while (i < source.length) {
    const ch = source[i];
    const next = source[i + 1];
    if (quote) {
      out += ch;
      if (ch === "\\" && i + 1 < source.length) {
        out += next;
        i += 2;
        continue;
      }
      if (ch === quote) quote = null;
      i += 1;
      continue;
    }
    if (ch === "/" && next === "*") {
      i += 2;
      while (i < source.length && !(source[i] === "*" && source[i + 1] === "/")) {
        out += source[i] === "\n" ? "\n" : " ";
        i += 1;
      }
      i += 2;
      continue;
    }
    if (!isCss && ch === "/" && next === "/") {
      while (i < source.length && source[i] !== "\n") {
        out += " ";
        i += 1;
      }
      continue;
    }
    if (ch === '"' || ch === "'" || (!isCss && ch === "`")) {
      quote = ch;
    }
    out += ch;
    i += 1;
  }
  return out;
}

function findNamedColorsInValue(value) {
  const withoutVars = value.replace(/var\([^)]*\)/g, " ").replace(/color-mix\(/gi, " ");
  const tokens = withoutVars.match(/\b[a-z]+\b/gi) ?? [];
  return tokens.filter((tok) => NAMED_CSS_COLORS.has(tok.toLowerCase()));
}

/** Check a single source file for literal color values (design tokens are law). */
export function checkDesignTokens(source, filename) {
  const isCss = filename.endsWith(".css");
  const stripped = stripComments(source, isCss);
  const lines = stripped.split("\n");
  const errors = [];

  for (let idx = 0; idx < lines.length; idx += 1) {
    const line = lines[idx];
    const lineNo = idx + 1;

    if (COLOR_FUNC_RE.test(line)) {
      errors.push(`${filename}:${lineNo}: literal color function forbidden (use CSS design tokens)`);
    }

    if (isCss) {
      // Split declarations on `;` so minified/single-line rules are checked too.
      for (const segment of line.split(/[;{}]/)) {
        const trimmed = segment.trim();
        if (!trimmed) continue;
        // Skip CSS selectors (`#side`, `#root`) by only inspecting `prop: value` declarations.
        const colon = trimmed.indexOf(":");
        if (colon === -1) continue;
        const prop = trimmed.slice(0, colon).trim();
        if (!/^-?[a-z][\w-]*$/i.test(prop)) continue;
        const val = trimmed.slice(colon + 1);
        if (HEX_COLOR_RE.test(val)) {
          errors.push(`${filename}:${lineNo}: literal hex color forbidden in CSS declaration '${prop}' (use CSS design tokens)`);
        }
        if (CSS_COLOR_DECL_RE.test(`${prop}:${val}`)) {
          for (const named of findNamedColorsInValue(val)) {
            errors.push(`${filename}:${lineNo}: literal named color '${named}' forbidden in '${prop}' (use CSS design tokens)`);
          }
        }
      }
    } else {
      JSX_COLOR_STYLE_RE.lastIndex = 0;
      let match;
      while ((match = JSX_COLOR_STYLE_RE.exec(line)) !== null) {
        const val = match[1];
        if (HEX_COLOR_RE.test(val)) {
          errors.push(`${filename}:${lineNo}: literal hex color '${val}' forbidden in component style (use CSS design tokens)`);
        }
        for (const named of findNamedColorsInValue(val)) {
          errors.push(`${filename}:${lineNo}: literal named color '${named}' forbidden in component style (use CSS design tokens)`);
        }
      }
    }
  }
  return errors;
}

/** Check a single source file for unregistered or banned `qy_*` storage keys. */
export function checkStorageKeys(source, filename) {
  const isCss = filename.endsWith(".css");
  const stripped = stripComments(source, isCss);
  const lines = stripped.split("\n");
  const errors = [];
  const keyRe = /["'`](qy_[a-zA-Z0-9_:-]+)["'`]/g;

  for (let idx = 0; idx < lines.length; idx += 1) {
    const line = lines[idx];
    const lineNo = idx + 1;
    keyRe.lastIndex = 0;
    let match;
    while ((match = keyRe.exec(line)) !== null) {
      const key = match[1];
      if (BANNED_STORAGE_KEYS.has(key)) {
        errors.push(`${filename}:${lineNo}: banned legacy storage key '${key}'`);
      } else if (!ALLOWED_STORAGE_KEYS.has(key)) {
        errors.push(`${filename}:${lineNo}: unregistered storage key '${key}' (register in web/scripts/check-invariants.mjs)`);
      }
    }
  }
  return errors;
}

/** Check that direct SQL mutations on tabsStore only occur in audited draft-preserving modules.
 * Prevents the recurring ablation failure mode where a new UI action calls
 * `updateTab(..., { sql: "" })` / `updateActiveTab({ sql: "" })` and silently loses drafts. */
const ALLOWED_SQL_WRITE_MODULES = new Set([
  "src/ResultWorkbench.tsx",
  "src/useSqlAssistant.ts",
]);
const DIRECT_TAB_SQL_WRITE_RE = /\bupdate(?:Active)?Tab\s*\([^)]*\bsql\s*:/g;

export function checkSqlWriteSites(source, filename) {
  if (filename.endsWith(".css") || filename === "src/store/tabsStore.ts") return [];
  const stripped = stripComments(source, false);
  const errors = [];
  const lines = stripped.split("\n");

  for (let idx = 0; idx < lines.length; idx += 1) {
    const line = lines[idx];
    const lineNo = idx + 1;
    DIRECT_TAB_SQL_WRITE_RE.lastIndex = 0;
    if (DIRECT_TAB_SQL_WRITE_RE.test(line)) {
      if (!ALLOWED_SQL_WRITE_MODULES.has(filename)) {
        errors.push(
          `${filename}:${lineNo}: direct tabsStore SQL write outside audited write-sink modules — route through keepDraft()/pushHist() in ResultWorkbench or useSqlAssistant`,
        );
      } else if (filename === "src/ResultWorkbench.tsx" && /onClick\s*=\s*\{[^}]*\bupdate(?:Active)?Tab\s*\([^)]*\bsql\s*:/.test(line)) {
        errors.push(
          `${filename}:${lineNo}: inline onClick SQL overwrite bypasses draft preservation — call keepDraft()/pushHist() before setSql()`,
        );
      }
    }
  }
  return errors;
}

/** Check that autoRunEnabled relies only on the explicit `production` boolean, never env names. */
export function checkProductionPolicy(uiStoreSource, filename = "web/src/store/uiStore.ts") {
  const stripped = stripComments(uiStoreSource, false);
  const fnMatch = stripped.match(/export function autoRunEnabled[\s\S]*?\n\}/);
  if (!fnMatch) {
    return [`${filename}: missing exported autoRunEnabled function`];
  }
  const body = fnMatch[0];
  const errors = [];
  if (/\b(?:prod|production|jp)\b/i.test(body.replace(/target\.production/g, ""))) {
    errors.push(`${filename}: autoRunEnabled must classify via target.production boolean, never environment name strings`);
  }
  if (!body.includes("typeof target.production !== \"boolean\"") && !body.includes("typeof target.production !== 'boolean'")) {
    errors.push(`${filename}: autoRunEnabled must fail closed when target.production is not a boolean`);
  }
  return errors;
}

function walkSourceFiles(dir) {
  const out = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      out.push(...walkSourceFiles(full));
    } else if (/\.(css|ts|tsx)$/.test(entry.name) && !/\.test\./.test(entry.name)) {
      out.push(full);
    }
  }
  return out.sort();
}

function extractDeclaredCssVars(source, isCss) {
  const stripped = stripComments(source, isCss);
  const vars = new Set();
  const re = isCss ? CSS_VAR_DECL_RE : TS_CSS_VAR_SET_RE;
  re.lastIndex = 0;
  let match;
  while ((match = re.exec(stripped)) !== null) {
    const varName = match[1] || match[2];
    if (varName) vars.add(varName);
  }
  return vars;
}

function intersectSets(sets) {
  if (sets.length === 0) return new Set();
  const [first, ...rest] = sets;
  const out = new Set();
  for (const item of first) {
    if (rest.every((s) => s.has(item))) out.add(item);
  }
  return out;
}

/**
 * Extract only unconditionally available CSS custom properties from Voyage CSS:
 * - `.vg` / `:root` global rules
 * - intersection of `.vg[data-mode='dark']` and `.vg[data-mode='light']`
 * - intersection across all `.vg[data-theme=...][data-mode=...]` theme-matrix blocks
 * Conditional style/tone overrides (e.g. `--line2-c`, `--blur`) and scoped
 * component/exam blocks (`.vg-exam`, `.vg-iconbtn`, `.vg-spinner-*`) are excluded.
 */
function extractVoyageGlobalCssVars(cssSources) {
  const globalVars = new Set();
  const modeBuckets = new Map();
  const themeModeBuckets = new Map();

  for (const rawCss of cssSources) {
    const stripped = stripComments(rawCss, true);
    let i = 0;
    while (i < stripped.length) {
      const openIdx = stripped.indexOf("{", i);
      if (openIdx === -1) break;
      const header = stripped.slice(i, openIdx).trim();
      let depth = 1;
      let j = openIdx + 1;
      while (j < stripped.length && depth > 0) {
        if (stripped[j] === "{") depth += 1;
        else if (stripped[j] === "}") depth -= 1;
        j += 1;
      }
      const body = stripped.slice(openIdx + 1, j - 1);
      i = j;

      if (!header || header.startsWith("@")) continue;
      const decls = extractDeclaredCssVars(body, true);
      if (decls.size === 0) continue;

      for (const rawSel of header.split(",")) {
        const sel = rawSel.trim().replace(/\s+/g, " ");
        if (sel === ".vg" || sel === ":root") {
          for (const v of decls) globalVars.add(v);
          continue;
        }
        const modeMatch = sel.match(VOYAGE_MODE_SEL_RE);
        if (modeMatch) {
          const mode = modeMatch[1];
          if (!modeBuckets.has(mode)) modeBuckets.set(mode, new Set());
          for (const v of decls) modeBuckets.get(mode).add(v);
          continue;
        }
        const tmMatch = sel.match(VOYAGE_THEME_MODE_SEL_RE);
        if (tmMatch) {
          const theme = tmMatch[1] || tmMatch[4];
          const mode = tmMatch[2] || tmMatch[3];
          const key = `${theme}:${mode}`;
          if (!themeModeBuckets.has(key)) themeModeBuckets.set(key, new Set());
          for (const v of decls) themeModeBuckets.get(key).add(v);
        }
      }
    }
  }

  if (modeBuckets.has("dark") && modeBuckets.has("light")) {
    for (const v of intersectSets([modeBuckets.get("dark"), modeBuckets.get("light")])) {
      globalVars.add(v);
    }
  }
  if (themeModeBuckets.size > 0) {
    for (const v of intersectSets([...themeModeBuckets.values()])) {
      globalVars.add(v);
    }
  }
  return globalVars;
}

/** Collect all CSS custom properties unconditionally available from @yiminlab/voyage and this repo's web/src. */
export function collectDeclaredCssVars(srcDir) {
  const declared = new Set();
  const webDir = path.dirname(srcDir);
  const scriptWebDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
  const candidateVoyageDirs = [
    path.join(webDir, "node_modules/@yiminlab/voyage"),
    path.join(scriptWebDir, "node_modules/@yiminlab/voyage"),
  ];
  let voyageLoaded = false;
  for (const voyageDir of candidateVoyageDirs) {
    const cssFiles = ["tokens.css", "voyage.css"]
      .map((name) => path.join(voyageDir, name))
      .filter((p) => fs.existsSync(p));
    if (cssFiles.length > 0) {
      const cssSources = cssFiles.map((cssPath) => fs.readFileSync(cssPath, "utf8"));
      for (const v of extractVoyageGlobalCssVars(cssSources)) {
        declared.add(v);
      }
      voyageLoaded = true;
      break;
    }
  }
  for (const file of walkSourceFiles(srcDir)) {
    const source = fs.readFileSync(file, "utf8");
    for (const v of extractDeclaredCssVars(source, file.endsWith(".css"))) {
      declared.add(v);
    }
  }
  return { declared, voyageLoaded };
}

/** Reject `var(--xxx)` references without fallback when `--xxx` is undeclared. */
export function checkCssCustomProperties(source, filename, declaredVars) {
  const isCss = filename.endsWith(".css");
  const stripped = stripComments(source, isCss);
  const errors = [];

  CSS_VAR_REF_RE.lastIndex = 0;
  let match;
  while ((match = CSS_VAR_REF_RE.exec(stripped)) !== null) {
    const varName = match[1];
    const delimiter = match[2];
    if (delimiter === ")" && !declaredVars.has(varName)) {
      const lineNo = stripped.slice(0, match.index).split("\n").length;
      errors.push(
        `${filename}:${lineNo}: undefined CSS custom property '${varName}' without fallback (declare in CSS or use a Voyage token)`,
      );
    }
  }
  return errors;
}

export function runAll(srcDir) {
  const errors = [];
  const { declared, voyageLoaded } = collectDeclaredCssVars(srcDir);
  if (!voyageLoaded) {
    errors.push(
      "node_modules/@yiminlab/voyage/{tokens,voyage}.css not found; run npm install before checking CSS variables",
    );
  }
  for (const file of walkSourceFiles(srcDir)) {
    const rel = path.relative(path.dirname(srcDir), file);
    const source = fs.readFileSync(file, "utf8");
    errors.push(...checkDesignTokens(source, rel));
    if (voyageLoaded) {
      errors.push(...checkCssCustomProperties(source, rel, declared));
    }
    errors.push(...checkStorageKeys(source, rel));
    errors.push(...checkSqlWriteSites(source, rel));
    if (rel === "src/store/uiStore.ts") {
      errors.push(...checkProductionPolicy(source, rel));
    }
  }
  return errors;
}

const isMain = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isMain) {
  const srcDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../src");
  const errors = runAll(srcDir);
  if (errors.length > 0) {
    console.error("Frontend invariant violations:\n" + errors.map((e) => `  - ${e}`).join("\n"));
    process.exit(1);
  }
}
