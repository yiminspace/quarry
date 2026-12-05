//! Personal state lives only in the desktop companion's SQLite file.
use crate::{Result, failure};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde_json::{Value, json};
use std::path::PathBuf;

#[derive(Clone)]
pub struct PersonalStore {
    path: PathBuf,
}
impl PersonalStore {
    pub const MAX_DOCUMENT_BYTES: usize = 16 * 1024 * 1024;
    pub const MAX_QUERY_HISTORY_ENTRIES: usize = 10_000;
    pub const PER_TARGET_HISTORY_FLOOR: usize = 50;
    const MAX_SINGLE_HISTORY_RESULT_BYTES: usize = 512 * 1024;

    pub fn new(path: PathBuf) -> Self {
        Self { path }
    }
    fn open(&self) -> Result<Connection> {
        let parent = self
            .path
            .parent()
            .ok_or_else(|| failure(400, "invalid", "Explicit personal storage path required"))?;
        if self.path.is_symlink() || parent.is_symlink() {
            return Err(failure(
                400,
                "invalid",
                "Personal storage must not be a symbolic link",
            ));
        }
        let created = !parent.exists();
        std::fs::create_dir_all(parent)?;
        #[cfg(unix)]
        if created {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(parent, std::fs::Permissions::from_mode(0o700))?;
        }
        #[cfg(not(unix))]
        let _ = created;
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            std::fs::OpenOptions::new()
                .create(true)
                .truncate(false)
                .read(true)
                .write(true)
                .mode(0o600)
                .open(&self.path)?;
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&self.path, std::fs::Permissions::from_mode(0o600))?;
        }
        let c = Connection::open(&self.path).map_err(store_error)?;
        c.busy_timeout(std::time::Duration::from_secs(5))
            .map_err(store_error)?;
        c.execute_batch(
            "CREATE TABLE IF NOT EXISTS personal_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
             CREATE TABLE IF NOT EXISTS personal_documents (origin TEXT NOT NULL, owner TEXT NOT NULL, kind TEXT NOT NULL, document_key TEXT NOT NULL, revision INTEGER NOT NULL, value TEXT NOT NULL, PRIMARY KEY(origin,owner,kind,document_key));
             CREATE TABLE IF NOT EXISTS personal_query_history (origin TEXT NOT NULL, owner TEXT NOT NULL, id TEXT NOT NULL, target_key TEXT NOT NULL, resource_id TEXT, created_at INTEGER NOT NULL, entry_json TEXT NOT NULL, PRIMARY KEY(origin, owner, id));
             CREATE INDEX IF NOT EXISTS idx_pqh_owner_created ON personal_query_history (origin, owner, created_at DESC);
             CREATE INDEX IF NOT EXISTS idx_pqh_owner_target_created ON personal_query_history (origin, owner, target_key, created_at DESC);",
        )
        .map_err(store_error)?;
        Ok(c)
    }
    /// Stable identity of this personal store on this computer. It is not an
    /// IAM identity or credential; it prevents cross-device Local result aliases.
    pub fn device_id(&self) -> Result<String> {
        let mut connection = self.open()?;
        let tx = connection
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(store_error)?;
        let existing: Option<String> = tx
            .query_row(
                "SELECT value FROM personal_metadata WHERE key='device_id'",
                [],
                |r| r.get(0),
            )
            .optional()
            .map_err(store_error)?;
        let id = match existing {
            Some(id) if uuid::Uuid::parse_str(&id).is_ok() => id,
            Some(_) => {
                return Err(failure(
                    503,
                    "storage_unavailable",
                    "Personal device identity is invalid",
                ));
            }
            None => {
                let id = uuid::Uuid::new_v4().to_string();
                tx.execute(
                    "INSERT INTO personal_metadata(key,value) VALUES('device_id',?1)",
                    [&id],
                )
                .map_err(store_error)?;
                id
            }
        };
        tx.commit().map_err(store_error)?;
        Ok(id)
    }
    pub fn get(&self, origin: &str, owner: &str, kind: &str, key: &str) -> Result<Value> {
        validate(kind, key)?;
        let c = self.open()?;
        let row:Option<(u64,String)>=c.query_row("SELECT revision,value FROM personal_documents WHERE origin=?1 AND owner=?2 AND kind=?3 AND document_key=?4",params![origin,owner,kind,key],|r|Ok((r.get(0)?,r.get(1)?))).optional().map_err(store_error)?;
        match row {
            Some((revision, value)) => {
                Ok(json!({"revision":revision,"value":serde_json::from_str::<Value>(&value)?}))
            }
            None => Ok(json!({"revision":0,"value":null})),
        }
    }
    pub fn put(
        &self,
        origin: &str,
        owner: &str,
        kind: &str,
        key: &str,
        value: Value,
        revision: u64,
    ) -> Result<Value> {
        validate(kind, key)?;
        let raw = serde_json::to_string(&value)?;
        if raw.len() > Self::MAX_DOCUMENT_BYTES {
            return Err(failure(
                413,
                "too_large",
                "Personal document exceeds 16 MiB",
            ));
        }
        let mut c = self.open()?;
        let tx = c
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(store_error)?;
        let current:Option<u64>=tx.query_row("SELECT revision FROM personal_documents WHERE origin=?1 AND owner=?2 AND kind=?3 AND document_key=?4",params![origin,owner,kind,key],|r|r.get(0)).optional().map_err(store_error)?;
        if current.unwrap_or(0) != revision {
            return Err(failure(
                409,
                "conflict",
                "Personal document changed. Reload before saving.",
            ));
        }
        let next = revision
            .checked_add(1)
            .filter(|r| *r <= i64::MAX as u64)
            .ok_or_else(|| failure(400, "invalid", "Invalid revision"))?;
        tx.execute("INSERT INTO personal_documents VALUES (?1,?2,?3,?4,?5,?6) ON CONFLICT(origin,owner,kind,document_key) DO UPDATE SET revision=excluded.revision,value=excluded.value",params![origin,owner,kind,key,next,raw]).map_err(store_error)?;
        tx.commit().map_err(store_error)?;
        Ok(json!({"revision":next,"value":value}))
    }

    fn migrate_legacy_history_tx(
        tx: &rusqlite::Transaction<'_>,
        origin: &str,
        owner: &str,
    ) -> Result<()> {
        let existing_rows: i64 = tx
            .query_row(
                "SELECT COUNT(*) FROM personal_query_history WHERE origin=?1 AND owner=?2",
                params![origin, owner],
                |r| r.get(0),
            )
            .map_err(store_error)?;
        if existing_rows > 0 {
            return Ok(());
        }
        let legacy: Option<String> = tx
            .query_row(
                "SELECT value FROM personal_documents WHERE origin=?1 AND owner=?2 AND kind='query-history' AND document_key='entries'",
                params![origin, owner],
                |r| r.get(0),
            )
            .optional()
            .map_err(store_error)?;
        let Some(raw) = legacy else {
            return Ok(());
        };
        let entries = serde_json::from_str::<Value>(&raw)
            .ok()
            .and_then(|v| v.as_array().cloned())
            .unwrap_or_default();
        // Legacy JSON is newest-first; insert oldest-first so rowid order preserves recency.
        for entry in entries.into_iter().rev() {
            let Some(id) = entry["id"].as_str().filter(|s| !s.is_empty()) else {
                continue;
            };
            let target_key = history_target_key(&entry);
            let resource_id = entry["resourceId"].as_str().map(String::from);
            let created_at = entry["createdAt"].as_i64().unwrap_or(0);
            let serialized = serde_json::to_string(&entry)?;
            tx.execute(
                "INSERT OR IGNORE INTO personal_query_history (origin, owner, id, target_key, resource_id, created_at, entry_json) VALUES (?1,?2,?3,?4,?5,?6,?7)",
                params![origin, owner, id, target_key, resource_id, created_at, serialized],
            )
            .map_err(store_error)?;
        }
        Ok(())
    }

    pub fn list_query_history(
        &self,
        origin: &str,
        owner: &str,
        limit: usize,
    ) -> Result<Vec<Value>> {
        let mut c = self.open()?;
        let tx = c
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(store_error)?;
        Self::migrate_legacy_history_tx(&tx, origin, owner)?;
        let mut stmt = tx
            .prepare(
                "SELECT entry_json FROM personal_query_history WHERE origin=?1 AND owner=?2 ORDER BY created_at DESC, rowid DESC LIMIT ?3",
            )
            .map_err(store_error)?;
        let rows = stmt
            .query_map(params![origin, owner, limit as i64], |r| {
                r.get::<_, String>(0)
            })
            .map_err(store_error)?;
        let mut entries = Vec::new();
        for row in rows {
            let raw = row.map_err(store_error)?;
            if let Ok(value) = serde_json::from_str::<Value>(&raw) {
                entries.push(value);
            }
        }
        drop(stmt);
        tx.commit().map_err(store_error)?;
        Ok(entries)
    }

    pub fn append_query_history(
        &self,
        origin: &str,
        owner: &str,
        entry: Value,
        max_entries: usize,
        per_target_floor: usize,
    ) -> Result<()> {
        let mut entry = entry;
        let Some(id) = entry["id"]
            .as_str()
            .filter(|s| !s.is_empty())
            .map(String::from)
        else {
            return Err(failure(400, "invalid", "History entry id required"));
        };
        if let Some(result) = entry.get_mut("result")
            && result.to_string().len() > Self::MAX_SINGLE_HISTORY_RESULT_BYTES
        {
            *result = Value::Null;
        }
        let target_key = history_target_key(&entry);
        let resource_id = entry["resourceId"].as_str().map(String::from);
        let created_at = entry["createdAt"].as_i64().unwrap_or(0);
        let serialized = serde_json::to_string(&entry)?;

        let mut c = self.open()?;
        let tx = c
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(store_error)?;
        Self::migrate_legacy_history_tx(&tx, origin, owner)?;
        tx.execute(
            "INSERT OR IGNORE INTO personal_query_history (origin, owner, id, target_key, resource_id, created_at, entry_json) VALUES (?1,?2,?3,?4,?5,?6,?7)",
            params![origin, owner, id, target_key, resource_id, created_at, serialized],
        )
        .map_err(store_error)?;

        let total: i64 = tx
            .query_row(
                "SELECT COUNT(*) FROM personal_query_history WHERE origin=?1 AND owner=?2",
                params![origin, owner],
                |r| r.get(0),
            )
            .map_err(store_error)?;
        let cap = max_entries.max(1) as i64;
        if total > cap {
            let excess = total - cap;
            // First trim oldest entries beyond each target's protected floor.
            tx.execute(
                "DELETE FROM personal_query_history
                 WHERE rowid IN (
                     SELECT rowid FROM (
                         SELECT rowid, created_at,
                                ROW_NUMBER() OVER (PARTITION BY target_key ORDER BY created_at DESC, rowid DESC) AS target_rank
                         FROM personal_query_history
                         WHERE origin=?1 AND owner=?2
                     )
                     WHERE target_rank > ?3
                     ORDER BY created_at ASC, rowid ASC
                     LIMIT ?4
                 )",
                params![origin, owner, per_target_floor as i64, excess],
            )
            .map_err(store_error)?;
            // If total still exceeds hard cap (many distinct targets), trim globally oldest.
            let remaining: i64 = tx
                .query_row(
                    "SELECT COUNT(*) FROM personal_query_history WHERE origin=?1 AND owner=?2",
                    params![origin, owner],
                    |r| r.get(0),
                )
                .map_err(store_error)?;
            if remaining > cap {
                tx.execute(
                    "DELETE FROM personal_query_history
                     WHERE rowid IN (
                         SELECT rowid FROM personal_query_history
                         WHERE origin=?1 AND owner=?2
                         ORDER BY created_at ASC, rowid ASC
                         LIMIT ?3
                     )",
                    params![origin, owner, remaining - cap],
                )
                .map_err(store_error)?;
            }
        }
        tx.commit().map_err(store_error)?;
        Ok(())
    }
}

fn history_target_key(entry: &Value) -> String {
    if let Some(target) = entry.get("target") {
        if let Some(db) = target
            .get("db")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        {
            return db.to_owned();
        }
        if let Some(s) = target.as_str().filter(|s| !s.is_empty()) {
            return s.to_owned();
        }
    }
    entry["resourceId"]
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or("default")
        .to_owned()
}
fn validate(kind: &str, key: &str) -> Result<()> {
    if kind.is_empty()
        || kind.len() > 64
        || key.is_empty()
        || key.len() > 512
        || kind.chars().chain(key.chars()).any(char::is_control)
    {
        return Err(failure(400, "invalid", "Invalid personal document key"));
    }
    Ok(())
}
fn store_error(_: rusqlite::Error) -> quarry_service::Failure {
    failure(
        503,
        "storage_unavailable",
        "Cannot access personal desktop storage",
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn query_history_migrates_legacy_and_protects_per_target_floor() {
        let dir = tempfile::tempdir().unwrap();
        let store = PersonalStore::new(dir.path().join("personal.sqlite3"));
        store
            .put(
                "local",
                "owner",
                "query-history",
                "entries",
                json!([
                    {"id": "legacy-2", "sql": "SELECT 2", "target": {"db": "auth_db"}, "createdAt": 2},
                    {"id": "legacy-1", "sql": "SELECT 1", "target": {"db": "auth_db"}, "createdAt": 1}
                ]),
                0,
            )
            .unwrap();

        // First read migrates legacy entries newest-first.
        let initial = store.list_query_history("local", "owner", 100).unwrap();
        assert_eq!(initial.len(), 2);
        assert_eq!(initial[0]["id"], "legacy-2");
        assert_eq!(initial[1]["id"], "legacy-1");

        // Append 12 entries for a high-volume target with cap=10 and floor=2.
        for i in 0..12 {
            store
                .append_query_history(
                    "local",
                    "owner",
                    json!({
                        "id": format!("hot-{i}"),
                        "sql": format!("SELECT {i}"),
                        "target": {"db": "matrix_runtime"},
                        "createdAt": 100 + i
                    }),
                    10,
                    2,
                )
                .unwrap();
        }
        let after = store.list_query_history("local", "owner", 100).unwrap();
        assert_eq!(after.len(), 10);
        // Both older auth_db entries survived thanks to per-target floor protection.
        let auth_ids: Vec<&str> = after
            .iter()
            .filter(|e| e["target"]["db"] == "auth_db")
            .filter_map(|e| e["id"].as_str())
            .collect();
        assert_eq!(auth_ids, vec!["legacy-2", "legacy-1"]);
    }
}
