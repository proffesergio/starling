import { useCallback, useEffect, useRef, useState } from "react";
import {
  ApiError,
  fetchFleet,
  fetchRunLogs,
  fetchRuns,
  fetchStats,
  fetchTail,
  getToken,
  login,
  setToken,
  type FleetDevice,
  type FleetStats,
  type LogLine,
  type RunSummary,
} from "./api";
import SocialPane from "./Social";
import Composer from "./Composer";

const POLL_MS = 5000;

function relativeTime(iso: string | null): string {
  if (!iso) return "never";
  const delta = (Date.now() - new Date(iso).getTime()) / 1000;
  if (delta < 60) return `${Math.floor(delta)}s ago`;
  if (delta < 3600) return `${Math.floor(delta / 60)}m ago`;
  if (delta < 86400) return `${Math.floor(delta / 3600)}h ago`;
  return `${Math.floor(delta / 86400)}d ago`;
}

function LoginForm({ onDone }: { onDone: () => void }) {
  const [tenant, setTenant] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await login(tenant, email, password);
      onDone();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Login failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="login-shell">
      <form className="login-card" onSubmit={submit}>
        <h1>Starling</h1>
        <p className="muted">Device fleet orchestration</p>
        <label>
          Tenant
          <input value={tenant} onChange={(e) => setTenant(e.target.value)} required />
        </label>
        <label>
          Email
          <input
            type="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            required
          />
        </label>
        <label>
          Password
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
          />
        </label>
        {error && <div className="error">{error}</div>}
        <button disabled={busy}>{busy ? "Signing in…" : "Sign in"}</button>
      </form>
    </div>
  );
}

function StatBar({ stats }: { stats: FleetStats | null }) {
  if (!stats) return <div className="statbar skeleton" />;
  const seatPct = stats.seat_limit
    ? Math.round((stats.seats_used / stats.seat_limit) * 100)
    : 0;
  const items: Array<[string, string, string?]> = [
    ["Online", `${stats.devices_online}/${stats.devices_total}`,
      stats.devices_online === 0 ? "bad" : undefined],
    ["Seats", `${stats.seats_used}/${stats.seat_limit}`, seatPct >= 90 ? "warn" : undefined],
    ["Queued", String(stats.tasks_queued)],
    ["Running", String(stats.tasks_running)],
    ["Failed 1h", String(stats.runs_failed_1h), stats.runs_failed_1h > 0 ? "bad" : undefined],
  ];
  return (
    <div className="statbar">
      {items.map(([label, value, tone]) => (
        <div key={label} className={`stat ${tone ?? ""}`}>
          <span className="stat-value">{value}</span>
          <span className="stat-label">{label}</span>
        </div>
      ))}
    </div>
  );
}

function FleetStrip({
  devices,
  selected,
  onSelect,
}: {
  devices: FleetDevice[];
  selected: string | null;
  onSelect: (id: string | null) => void;
}) {
  if (devices.length === 0) {
    return <div className="empty">No devices enrolled yet.</div>;
  }
  return (
    <div className="fleet-strip">
      {devices.map((d) => (
        <button
          key={d.device_id}
          className={`device-tile ${d.online ? "online" : "offline"} ${
            selected === d.device_id ? "selected" : ""
          }`}
          onClick={() => onSelect(selected === d.device_id ? null : d.device_id)}
        >
          <div className="device-head">
            <span className={`dot ${d.online ? "on" : "off"}`} />
            <span className="device-label">{d.label ?? d.model ?? "unnamed"}</span>
          </div>
          <div className="device-meta">
            {d.manufacturer} {d.model} · Android {d.os_version ?? "?"}
          </div>
          <div className="device-meta">
            {d.current_scenario ? (
              <span className="running">▶ {d.current_scenario}</span>
            ) : (
              <span className="muted">idle</span>
            )}
          </div>
          <div className="device-foot">
            <span className={d.seat_state === "active" ? "" : "warn"}>
              {d.seat_state ?? "no seat"}
            </span>
            {d.battery_pct !== null && (
              <span className={d.battery_pct < 20 ? "bad" : ""}>{d.battery_pct}%</span>
            )}
            <span className="muted">{relativeTime(d.last_heartbeat_at)}</span>
          </div>
          {d.network_profile && <div className="badge">{d.network_profile}</div>}
        </button>
      ))}
    </div>
  );
}

function RunTable({
  runs,
  selected,
  onSelect,
}: {
  runs: RunSummary[];
  selected: string | null;
  onSelect: (id: string) => void;
}) {
  if (runs.length === 0) return <div className="empty">No runs recorded.</div>;
  return (
    <div className="run-table-wrap">
      <table className="run-table">
        <thead>
          <tr>
            <th>Scenario</th>
            <th>Device</th>
            <th>Att</th>
            <th>Result</th>
            <th className="num">Pass</th>
            <th className="num">Fail</th>
            <th>Started</th>
          </tr>
        </thead>
        <tbody>
          {runs.map((r) => (
            <tr
              key={r.run_id}
              className={`${selected === r.run_id ? "selected" : ""} outcome-${
                r.outcome ?? "pending"
              }`}
              onClick={() => onSelect(r.run_id)}
            >
              <td>
                <div className="cell-main">{r.scenario_key ?? r.task_name}</div>
                <div className="cell-sub">{r.target_package}</div>
              </td>
              <td>{r.device_label ?? r.device_id.slice(0, 8)}</td>
              <td className="num">{r.attempt}</td>
              <td>
                <span className={`pill ${r.outcome ?? "pending"}`}>
                  {r.outcome ?? "running"}
                </span>
              </td>
              <td className="num">{r.assertions_passed}</td>
              <td className={`num ${r.assertions_failed > 0 ? "bad" : ""}`}>
                {r.assertions_failed}
              </td>
              <td className="muted">{relativeTime(r.started_at)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function LogTail({ lines, title }: { lines: LogLine[]; title: string }) {
  const boxRef = useRef<HTMLDivElement>(null);
  const pinnedRef = useRef(true);

  // Only autoscroll while the operator is already at the bottom, so reading
  // back through history is not yanked away by incoming lines.
  useEffect(() => {
    const el = boxRef.current;
    if (el && pinnedRef.current) el.scrollTop = el.scrollHeight;
  }, [lines]);

  function onScroll() {
    const el = boxRef.current;
    if (!el) return;
    pinnedRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
  }

  return (
    <section className="log-pane">
      <header className="pane-header">
        <h2>{title}</h2>
        <span className="muted">{lines.length} lines</span>
      </header>
      <div className="log-box" ref={boxRef} onScroll={onScroll}>
        {lines.length === 0 && <div className="empty">Waiting for output…</div>}
        {lines.map((l) => (
          <div key={l.id} className={`log-line lvl-${l.level}`}>
            <span className="log-ts">
              {new Date(l.observed_at).toLocaleTimeString()}
            </span>
            <span className={`log-lvl lvl-${l.level}`}>{l.level.toUpperCase()}</span>
            <span className="log-msg">{l.message}</span>
          </div>
        ))}
      </div>
    </section>
  );
}

export default function App() {
  const [authed, setAuthed] = useState(getToken() !== null);
  const [stats, setStats] = useState<FleetStats | null>(null);
  const [devices, setDevices] = useState<FleetDevice[]>([]);
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [logs, setLogs] = useState<LogLine[]>([]);
  const [selectedDevice, setSelectedDevice] = useState<string | null>(null);
  const [selectedRun, setSelectedRun] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [view, setView] = useState<"fleet" | "social" | "compose">("fleet");
  const cursorRef = useRef(0);

  // Switching between the global tail and a single run resets the cursor,
  // otherwise the new stream would be filtered by the old stream's high-water id.
  useEffect(() => {
    cursorRef.current = 0;
    setLogs([]);
  }, [selectedRun]);

  const poll = useCallback(async () => {
    if (view !== "fleet") return;
    try {
      const [s, f, r] = await Promise.all([
        fetchStats(),
        fetchFleet(),
        fetchRuns(selectedDevice ?? undefined),
      ]);
      setStats(s);
      setDevices(f);
      setRuns(r);

      const fresh = selectedRun
        ? await fetchRunLogs(selectedRun, cursorRef.current)
        : await fetchTail(cursorRef.current);
      if (fresh.length > 0) {
        cursorRef.current = fresh[fresh.length - 1].id;
        setLogs((prev) => [...prev, ...fresh].slice(-1000));
      }
      setError(null);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setAuthed(false);
        return;
      }
      setError(err instanceof Error ? err.message : "Request failed");
    }
  }, [selectedDevice, selectedRun, view]);

  useEffect(() => {
    if (!authed) return;
    void poll();
    const id = setInterval(() => void poll(), POLL_MS);
    return () => clearInterval(id);
  }, [authed, poll]);

  if (!authed) return <LoginForm onDone={() => setAuthed(true)} />;

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">Starling</div>
        <nav className="tabs">
          <button
            className={`tab ${view === "fleet" ? "active" : ""}`}
            onClick={() => setView("fleet")}
          >
            Fleet
          </button>
          <button
            className={`tab ${view === "social" ? "active" : ""}`}
            onClick={() => setView("social")}
          >
            Community
          </button>
          <button
            className={`tab ${view === "compose" ? "active" : ""}`}
            onClick={() => setView("compose")}
          >
            Compose
          </button>
        </nav>
        {view === "fleet" && <StatBar stats={stats} />}
        {error && <div className="error inline">{error}</div>}
        <button
          className="ghost"
          onClick={() => {
            setToken(null);
            setAuthed(false);
          }}
        >
          Sign out
        </button>
      </header>

      {view === "social" && <SocialPane />}

      {view === "compose" && <Composer />}

      {view === "fleet" && (
      <>
      <section className="pane fleet-pane">
        <header className="pane-header">
          <h2>Fleet</h2>
          {selectedDevice && (
            <button className="ghost sm" onClick={() => setSelectedDevice(null)}>
              Clear filter
            </button>
          )}
        </header>
        <FleetStrip
          devices={devices}
          selected={selectedDevice}
          onSelect={setSelectedDevice}
        />
      </section>

      <div className="split">
        <section className="pane run-pane">
          <header className="pane-header">
            <h2>Runs{selectedDevice ? " — filtered" : ""}</h2>
            {selectedRun && (
              <button className="ghost sm" onClick={() => setSelectedRun(null)}>
                Back to live tail
              </button>
            )}
          </header>
          <RunTable runs={runs} selected={selectedRun} onSelect={setSelectedRun} />
        </section>

        <LogTail lines={logs} title={selectedRun ? "Run log" : "Live tail"} />
      </div>
      </>
      )}
    </div>
  );
}
