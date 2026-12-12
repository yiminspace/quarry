import { useEffect, useState } from "react";
import {
  addWorkspace,
  fetchLocalConfig,
  fetchWorkspaces,
  removeWorkspace,
  updateLocalConfig,
  type LocalConfigResponse,
  type LocalConfigSettings,
  type WorkspacesResponse,
} from "./api";
import { t, tv } from "./i18n";
import { useModalEscape } from "./modalStack";
import { useConnStore } from "./store/connStore";
import { useTabsStore } from "./store/tabsStore";
import { toast } from "./store/toastStore";

type Props = { onClose: () => void };

function localBackendLabel(backend: string): string {
  if (backend === "ylab") return t("local_backend_ylab");
  if (backend === "docker") return t("local_backend_docker");
  if (backend === "native") return t("local_backend_native");
  return t("local_backend_stopped");
}

type LocalConfigDraft = {
  mode: LocalConfigSettings["mode"];
  postgresPort: string;
  redisPort: string;
  neptunePort: string;
  redisDatabases: string;
  ylabPostgres: string;
  ylabRedis: string;
};

function toDraft(cfg: LocalConfigSettings): LocalConfigDraft {
  return {
    mode: cfg.mode,
    postgresPort: String(cfg.postgresPort),
    redisPort: String(cfg.redisPort),
    neptunePort: String(cfg.neptunePort),
    redisDatabases: String(cfg.redisDatabases),
    ylabPostgres: cfg.ylabPostgres,
    ylabRedis: cfg.ylabRedis,
  };
}

/** config.toml-registered workspace dirs: list (with missing-dir /
 * no-connections warnings), add, and confirm-gated remove — legacy
 * `openWorkspaces()` DOM (`.wslist/.wsrow/.wspath/.wswarn/.wsadd/.wsconfig`).
 * Every change refreshes the connection tree immediately. */
export default function WorkspaceModal({ onClose }: Props) {
  const [data, setData] = useState<WorkspacesResponse | null>(null);
  const [input, setInput] = useState("");
  const [localCfg, setLocalCfg] = useState<LocalConfigResponse | null>(null);
  const [draft, setDraft] = useState<LocalConfigDraft | null>(null);
  const [savingLocal, setSavingLocal] = useState(false);

  useModalEscape(onClose);

  useEffect(() => {
    fetchWorkspaces()
      .then(setData)
      .catch((e) => toast(String((e as Error).message ?? e), false));
    fetchLocalConfig()
      .then((res) => {
        setLocalCfg(res);
        setDraft(toDraft(res.config));
      })
      .catch(() => {});
  }, []);

  const doSaveLocal = async (): Promise<void> => {
    if (!draft) return;
    const parseIntField = (raw: string, min: number, max: number, label: string): number => {
      const n = Number.parseInt(raw.trim(), 10);
      if (!Number.isInteger(n) || String(n) !== raw.trim() || n < min || n > max) {
        throw new Error(`${label} must be ${min}-${max}`);
      }
      return n;
    };
    setSavingLocal(true);
    try {
      const payload: LocalConfigSettings = {
        mode: draft.mode,
        postgresPort: parseIntField(draft.postgresPort, 1, 65535, t("local_cfg_pg_port")),
        redisPort: parseIntField(draft.redisPort, 1, 65535, t("local_cfg_redis_port")),
        neptunePort: parseIntField(draft.neptunePort, 1, 65535, t("local_cfg_neptune_port")),
        redisDatabases: parseIntField(draft.redisDatabases, 16, 256, t("local_cfg_redis_dbs")),
        ylabPostgres: draft.ylabPostgres.trim(),
        ylabRedis: draft.ylabRedis.trim(),
      };
      const next = await updateLocalConfig(payload);
      setLocalCfg(next);
      setDraft(toDraft(next.config));
      toast(t("local_cfg_saved"), true);
      useConnStore.getState().requestReload();
    } catch (e) {
      toast(String((e as Error).message ?? e), false);
    } finally {
      setSavingLocal(false);
    }
  };

  const doAdd = async (): Promise<void> => {
    const dir = input.trim();
    if (!dir) return;
    try {
      const next = await addWorkspace(dir);
      setData(next);
      setInput("");
      toast(t("ws_added"), true);
      // A newly registered workspace may bring its own connections.
      useConnStore.getState().requestReload();
    } catch (e) {
      toast(String((e as Error).message ?? e), false);
    }
  };

  const doRemove = async (dir: string): Promise<void> => {
    if (!window.confirm(tv("ws_remove_confirm", { dir }))) return;
    try {
      const next = await removeWorkspace(dir);
      setData(next);
      const tabs = useTabsStore.getState();
      const active = tabs.tabs.find((tab) => tab.id === tabs.activeId);
      if (active?.workspace === dir) {
        tabs.updateActiveTab({ db: null, env: null });
        const conn = useConnStore.getState();
        conn.setCurrent(null);
        conn.setCurrentTable(null);
      }
      toast(t("ws_removed"), true);
      // The removed workspace's connections must disappear immediately —
      // including unbinding the active connection if it belonged to it.
      useConnStore.getState().requestReload();
    } catch (e) {
      toast(String((e as Error).message ?? e), false);
    }
  };

  return (
    <div className="vg-modal modal" onClick={(e) => e.target === e.currentTarget && onClose()}>
      <div className="vg-box box" id="wsbox" style={{ width: "min(520px, 85%)" }}>
        <div className="vg-mh mh">
          <i className="ti ti-stack-2" /> {t("ws_title")}
        </div>
        <div id="wsbody">
          {!data && (
            <div className="vg-empty spin">
              <i className="ti ti-loader" />
            </div>
          )}
          {data && (
            <>
              {data.items.length === 0 ? (
                <p style={{ color: "var(--fg3)", fontSize: "12.5px", margin: "0 0 8px" }}>
                  {t("ws_empty")}
                </p>
              ) : (
                <div className="vg-wslist wslist">
                  {data.items.map((it) => {
                    const warn = !it.exists
                      ? t("ws_missing")
                      : !it.hasConnections
                        ? t("ws_no_conn")
                        : "";
                    const proxyLabel = !it.proxyEnabled
                      ? t("ws_proxy_off")
                      : data.proxyDiscovered
                        ? tv("ws_proxy_on_addr", { addr: `${data.proxyDiscovered.host}:${data.proxyDiscovered.port}` })
                        : t("ws_proxy_on_none");
                    return (
                      <div className="vg-wsrow wsrow" key={it.dir}>
                        <span className="vg-wspath wspath" title={it.dir}>
                          {it.display}
                        </span>
                        {warn && <span className="vg-wswarn wswarn">{warn}</span>}
                        <span
                          className={`vg-wsproxy wsproxy${it.proxyEnabled ? " on" : ""}`}
                          data-testid="ws-proxy-status"
                          data-dir={it.dir}
                        >
                          {proxyLabel}
                        </span>
                        <button
                          className="vg-iconbtn iconbtn wsdel"
                          data-dir={it.dir}
                          title={t("ws_remove")}
                          onClick={() => void doRemove(it.dir)}
                        >
                          <i className="ti ti-trash" />
                        </button>
                      </div>
                    );
                  })}
                </div>
              )}
              <div className="vg-wsadd wsadd">
                <input
                  className="vg-input"
                  id="wsInput"
                  placeholder={t("ws_add_ph")}
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  onKeyDown={(e) => e.key === "Enter" && void doAdd()}
                />
                <button className="vg-btn btn" id="wsAddBtn" title={t("ws_add")} onClick={() => void doAdd()}>
                  <i className="ti ti-plus" /> {t("ws_add")}
                </button>
              </div>
              {localCfg && draft && (
                <div className="localcfg" data-testid="local-config-section">
                  <div className="localcfg-head">
                    <span>
                      <i className="ti ti-cloud-computing" /> {t("local_cfg_title")}
                    </span>
                    <span className={`localcfg-pill${localCfg.runtime.activeBackend !== "stopped" ? " ok" : ""}`}>
                      {localBackendLabel(localCfg.runtime.activeBackend)}
                    </span>
                  </div>
                  <div className="localcfg-status">
                    <span className={`localcfg-pill${localCfg.runtime.postgres.reachable ? " ok" : ""}`}>
                      PG:{localCfg.runtime.postgres.port} · {localBackendLabel(localCfg.runtime.postgres.backend)}
                    </span>
                    <span className={`localcfg-pill${localCfg.runtime.redis.reachable ? " ok" : ""}`}>
                      Redis:{localCfg.runtime.redis.port} · {localBackendLabel(localCfg.runtime.redis.backend)} ({localCfg.runtime.redis.databases} slots)
                    </span>
                    <span className={`localcfg-pill${localCfg.runtime.neptune.reachable ? " ok" : ""}`}>
                      Neptune:{localCfg.runtime.neptune.port} · {localBackendLabel(localCfg.runtime.neptune.backend)}
                    </span>
                  </div>
                  {localCfg.runtime.fallbackReason && (
                    <div style={{ color: "var(--fg3)", fontSize: "11px" }}>
                      {localCfg.runtime.fallbackReason}
                    </div>
                  )}
                  <div className="localcfg-modes" role="radiogroup" aria-label={t("local_cfg_mode")}>
                    {(["auto", "ylab", "docker"] as const).map((mode) => (
                      <button
                        key={mode}
                        type="button"
                        className={`vg-btn btn${draft.mode === mode ? " on" : ""}`}
                        data-testid={`local-mode-${mode}`}
                        aria-pressed={draft.mode === mode}
                        style={draft.mode === mode ? { borderColor: "var(--acc)", color: "var(--fg)" } : undefined}
                        onClick={() => setDraft({ ...draft, mode })}
                      >
                        {t(`local_cfg_mode_${mode}`)}
                      </button>
                    ))}
                  </div>
                  <div className="localcfg-grid">
                    <label className="localcfg-field">
                      <span>{t("local_cfg_pg_port")}</span>
                      <input
                        type="number"
                        min={1}
                        max={65535}
                        data-testid="local-pg-port"
                        value={draft.postgresPort}
                        onChange={(e) => setDraft({ ...draft, postgresPort: e.target.value })}
                      />
                    </label>
                    <label className="localcfg-field">
                      <span>{t("local_cfg_redis_port")}</span>
                      <input
                        type="number"
                        min={1}
                        max={65535}
                        data-testid="local-redis-port"
                        value={draft.redisPort}
                        onChange={(e) => setDraft({ ...draft, redisPort: e.target.value })}
                      />
                    </label>
                    <label className="localcfg-field">
                      <span>{t("local_cfg_neptune_port")}</span>
                      <input
                        type="number"
                        min={1}
                        max={65535}
                        data-testid="local-neptune-port"
                        value={draft.neptunePort}
                        onChange={(e) => setDraft({ ...draft, neptunePort: e.target.value })}
                      />
                    </label>
                    <label className="localcfg-field">
                      <span>{t("local_cfg_redis_dbs")}</span>
                      <input
                        type="number"
                        min={16}
                        max={256}
                        data-testid="local-redis-dbs"
                        value={draft.redisDatabases}
                        onChange={(e) => setDraft({ ...draft, redisDatabases: e.target.value })}
                      />
                    </label>
                    <label className="localcfg-field">
                      <span>{t("local_cfg_ylab_pg")}</span>
                      <input
                        type="text"
                        data-testid="local-ylab-pg"
                        value={draft.ylabPostgres}
                        onChange={(e) => setDraft({ ...draft, ylabPostgres: e.target.value })}
                      />
                    </label>
                    <label className="localcfg-field">
                      <span>{t("local_cfg_ylab_redis")}</span>
                      <input
                        type="text"
                        data-testid="local-ylab-redis"
                        value={draft.ylabRedis}
                        onChange={(e) => setDraft({ ...draft, ylabRedis: e.target.value })}
                      />
                    </label>
                  </div>
                  <div className="localcfg-actions">
                    <button
                      type="button"
                      className="vg-btn btn"
                      data-testid="local-config-save"
                      disabled={savingLocal}
                      onClick={() => void doSaveLocal()}
                    >
                      <i className={`ti ${savingLocal ? "ti-loader" : "ti-device-floppy"}`} /> {t("local_cfg_save")}
                    </button>
                  </div>
                </div>
              )}
              <div className="vg-wsconfig wsconfig">
                {t("ws_config")}: {data.config}
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
