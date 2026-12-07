//! Executable architecture, layering, and contract invariants.
//! Replaces prose claims previously kept in ARCHITECTURE.zh-CN.md,
//! docs/rust-migration.md, docs/rust-preview.md, CONTRIBUTING.md,
//! crates/quarry-assistant/README.md, and TESTING.md.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::{Path, PathBuf};

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("crates dir")
        .parent()
        .expect("repo root")
        .to_path_buf()
}

fn direct_dependencies(manifest_path: &Path) -> BTreeSet<String> {
    let text = fs::read_to_string(manifest_path)
        .unwrap_or_else(|e| panic!("read {}: {e}", manifest_path.display()));
    let value: toml::Value =
        toml::from_str(&text).unwrap_or_else(|e| panic!("parse {}: {e}", manifest_path.display()));
    value
        .get("dependencies")
        .and_then(|d| d.as_table())
        .map(|table| table.keys().cloned().collect())
        .unwrap_or_default()
}

#[test]
fn workspace_crate_dependency_layering_is_strict() {
    let root = repo_root();
    let workspace_crates: BTreeSet<&str> = [
        "quarry-core",
        "quarry-runtime",
        "quarry-local",
        "quarry-assistant",
        "quarry-service",
        "quarry-platform",
        "quarry-cli",
        "quarry-server",
    ]
    .into_iter()
    .collect();

    let allowed_workspace_deps: BTreeMap<&str, (&str, BTreeSet<&str>, BTreeSet<&str>)> = [
        (
            "quarry-core",
            (
                "crates/quarry-core/Cargo.toml",
                BTreeSet::new(),
                ["axum", "clap", "tower-http", "actix-web", "warp", "rocket"]
                    .into_iter()
                    .collect(),
            ),
        ),
        (
            "quarry-assistant",
            (
                "crates/quarry-assistant/Cargo.toml",
                BTreeSet::new(),
                ["axum", "clap", "tower-http"].into_iter().collect(),
            ),
        ),
        (
            "quarry-runtime",
            (
                "crates/quarry-runtime/Cargo.toml",
                ["quarry-core"].into_iter().collect(),
                ["axum", "clap", "tower-http"].into_iter().collect(),
            ),
        ),
        (
            "quarry-local",
            (
                "crates/quarry-local/Cargo.toml",
                ["quarry-core", "quarry-runtime"].into_iter().collect(),
                ["axum", "clap", "tower-http"].into_iter().collect(),
            ),
        ),
        (
            "quarry-service",
            (
                "crates/quarry-service/Cargo.toml",
                [
                    "quarry-core",
                    "quarry-runtime",
                    "quarry-local",
                    "quarry-assistant",
                ]
                .into_iter()
                .collect(),
                ["axum", "clap", "tower-http"].into_iter().collect(),
            ),
        ),
        (
            "quarry-platform",
            (
                "crates/quarry-platform/Cargo.toml",
                [
                    "quarry-core",
                    "quarry-runtime",
                    "quarry-local",
                    "quarry-assistant",
                    "quarry-service",
                ]
                .into_iter()
                .collect(),
                ["clap"].into_iter().collect(),
            ),
        ),
    ]
    .into_iter()
    .collect();

    for (crate_name, (rel_path, allowed_ws, forbidden)) in allowed_workspace_deps {
        let deps = direct_dependencies(&root.join(rel_path));
        for dep in &deps {
            if workspace_crates.contains(dep.as_str()) {
                assert!(
                    allowed_ws.contains(dep.as_str()),
                    "{crate_name} depends on disallowed workspace crate '{dep}' (allowed: {allowed_ws:?})"
                );
            }
            assert!(
                !forbidden.contains(dep.as_str()),
                "{crate_name} must not depend on '{dep}' in [dependencies]"
            );
        }
    }
}

fn collect_rs_files(dir: &Path, out: &mut Vec<PathBuf>) {
    for entry in fs::read_dir(dir).unwrap_or_else(|e| panic!("readdir {}: {e}", dir.display())) {
        let path = entry.unwrap().path();
        if path.is_dir() {
            collect_rs_files(&path, out);
        } else if path.extension().and_then(|s| s.to_str()) == Some("rs") {
            out.push(path);
        }
    }
}

#[test]
fn library_crates_do_not_exit_process_or_mutate_cwd() {
    let root = repo_root();
    let mut violations = Vec::new();
    for entry in fs::read_dir(root.join("crates")).expect("read crates/") {
        let src_dir = entry.unwrap().path().join("src");
        if !src_dir.is_dir() {
            continue;
        }
        let mut files = Vec::new();
        collect_rs_files(&src_dir, &mut files);
        for file in files {
            let text = fs::read_to_string(&file).expect("read rs");
            let prod = text.split("#[cfg(test)]").next().unwrap_or(&text);
            for (idx, line) in prod.lines().enumerate() {
                let code = line.split("//").next().unwrap_or("");
                if code.contains("process::exit") || code.contains("set_current_dir") {
                    violations.push(format!(
                        "{}:{}: {}",
                        file.strip_prefix(&root).unwrap().display(),
                        idx + 1,
                        line.trim()
                    ));
                }
            }
        }
    }
    assert!(
        violations.is_empty(),
        "Library crates must not call process::exit or set_current_dir:\n{}",
        violations.join("\n")
    );
}

#[test]
fn assistant_exposes_only_metadata_and_proposal_tools_within_safety_bounds() {
    let tools = quarry_assistant::tools();
    let names: BTreeSet<String> = tools
        .iter()
        .filter_map(|t| t.pointer("/function/name").and_then(|v| v.as_str()))
        .map(ToOwned::to_owned)
        .collect();
    let expected: BTreeSet<String> = ["find_tables", "describe_tables", "propose_sql"]
        .into_iter()
        .map(ToOwned::to_owned)
        .collect();
    assert_eq!(
        names, expected,
        "Assistant tool surface must stay strictly metadata + propose_sql (never SQL execution)"
    );
    assert_eq!(quarry_assistant::MAX_ROUNDS, 6);
    assert_eq!(quarry_assistant::MAX_TOOL_CALLS, 16);
    assert_eq!(quarry_assistant::MAX_SQL, 64_000);
    assert_eq!(quarry_assistant::MAX_PROMPT, 8_000);
    assert_eq!(quarry_assistant::MAX_CONTEXT, 120_000);
    assert_eq!(quarry_assistant::MAX_RESPONSE, 64_000);
}

#[test]
fn core_result_shape_and_exit_codes_match_stable_contract() {
    use quarry_core::{Column, Engine, Error, ErrorCode, QueryOutcome, Value};

    assert_eq!(Error::new(ErrorCode::InvalidInput, "bad").exit_code(), 1);
    assert_eq!(Error::new(ErrorCode::Connection, "conn").exit_code(), 2);
    assert_eq!(Error::new(ErrorCode::Execution, "exec").exit_code(), 3);
    assert_eq!(Error::new(ErrorCode::Safety, "safe").exit_code(), 8);
    assert_eq!(Error::new(ErrorCode::Cancelled, "cancel").exit_code(), 3);
    assert_eq!(Error::new(ErrorCode::Timeout, "timeout").exit_code(), 3);

    let outcome = QueryOutcome {
        execution_id: "exec-1".into(),
        engine: Engine::Sqlite,
        query: "SELECT 1 AS id".into(),
        executed_query: "SELECT 1 AS id".into(),
        has_parameters: false,
        columns: vec![
            Column {
                name: "id".into(),
                type_name: Some("integer".into()),
            },
            Column {
                name: "id".into(),
                type_name: Some("bigint".into()),
            },
        ],
        rows: vec![vec![
            Value::Integer(1),
            Value::Integer(9_007_199_254_740_993),
        ]],
        affected_rows: 0,
        truncated: false,
        elapsed_ms: 4,
        download_bytes: 16,
        size_is_estimated: false,
    };
    let json = outcome.to_legacy_json();
    let obj = json.as_object().expect("JSON object");
    for required in [
        "columns",
        "rows",
        "rowCount",
        "truncated",
        "elapsedMs",
        "engine",
        "sql",
        "downloadBytes",
        "sizeIsEstimated",
    ] {
        assert!(
            obj.contains_key(required),
            "QueryResult contract missing required key '{required}'"
        );
    }
    // Duplicate columns are suffixed deterministically and integers outside JS safe range become strings.
    let row0 = obj["rows"][0].as_object().expect("first row");
    assert_eq!(row0["id"], serde_json::json!(1));
    assert_eq!(row0["id_2"], serde_json::json!("9007199254740993"));
}

fn extract_api_paths(text: &str) -> BTreeSet<String> {
    let mut out = BTreeSet::new();
    let bytes = text.as_bytes();
    let mut i = 0;
    while i + 5 < bytes.len() {
        if matches!(bytes[i], b'"' | b'\'' | b'`') && text[i + 1..].starts_with("/api/") {
            let quote = bytes[i];
            let start = i + 1;
            let mut end = start + 5;
            while end < bytes.len()
                && bytes[end] != quote
                && bytes[end] != b'?'
                && bytes[end] != b'$'
                && bytes[end] != b' '
            {
                end += 1;
            }
            let route = text[start..end].trim_end_matches('/');
            if route.len() > 4 {
                out.insert(route.to_string());
            }
            i = end;
        } else {
            i += 1;
        }
    }
    out
}

#[test]
fn frontend_api_endpoints_exist_in_rust_backends() {
    let root = repo_root();
    let mut backend_routes = BTreeSet::new();
    for rel in [
        "apps/qy/src/http.rs",
        "apps/qy/src/gui_launch.rs",
        "apps/server/src/lib.rs",
        "crates/quarry-platform/src/lib.rs",
    ] {
        let text = fs::read_to_string(root.join(rel)).expect("read backend");
        let prod = text.split("#[cfg(test)]").next().unwrap_or(&text);
        backend_routes.extend(extract_api_paths(prod));
    }

    // Legacy external IAM fallback path is served by the deploying host, not Quarry itself.
    let external_or_prefix: BTreeSet<&str> = ["/api/assistant", "/api/db", "/api/iam/auth/refresh"]
        .into_iter()
        .collect();

    let mut frontend_files = Vec::new();
    fn walk_web(dir: &Path, out: &mut Vec<PathBuf>) {
        for entry in fs::read_dir(dir).expect("read web/src") {
            let path = entry.unwrap().path();
            if path.is_dir() {
                walk_web(&path, out);
            } else if let Some(name) = path.file_name().and_then(|s| s.to_str())
                && (name.ends_with(".ts") || name.ends_with(".tsx"))
                && !name.contains(".test.")
            {
                out.push(path);
            }
        }
    }
    walk_web(&root.join("web/src"), &mut frontend_files);

    let mut frontend_routes = BTreeSet::new();
    for file in frontend_files {
        let text = fs::read_to_string(&file).expect("read web/src file");
        frontend_routes.extend(extract_api_paths(&text));
    }

    let missing: Vec<&String> = frontend_routes
        .iter()
        .filter(|r| !external_or_prefix.contains(r.as_str()) && !backend_routes.contains(*r))
        .collect();
    assert!(
        missing.is_empty(),
        "Frontend calls /api/* endpoints missing from Rust backend routers: {missing:?}"
    );
}

#[test]
fn policy_module_caches_compiled_regexes() {
    let root = repo_root();
    let text =
        fs::read_to_string(root.join("crates/quarry-core/src/policy.rs")).expect("read policy.rs");
    let prod = text.split("#[cfg(test)]").next().unwrap_or(&text);
    let direct_calls: Vec<usize> = prod
        .lines()
        .enumerate()
        .filter(|(_, line)| {
            let code = line.split("//").next().unwrap_or("");
            code.contains("Regex::new(")
        })
        .map(|(i, _)| i + 1)
        .collect();
    assert!(
        direct_calls.len() <= 1 && prod.contains("OnceLock"),
        "policy.rs must compile constant regexes through a OnceLock cache (found Regex::new at lines {direct_calls:?})"
    );
}
