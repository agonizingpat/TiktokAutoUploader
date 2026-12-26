import { useCallback, useEffect, useRef, useState } from "react";
import {
  Activity, AlertTriangle, CheckCircle2, Clock, Loader2, RefreshCw,
  Server, Upload, Video, WifiOff, XCircle,
} from "lucide-react";
import clsx from "clsx";
import { Activity as ActivityApi, errorMessage, type ActivityEventItem, type ActivityStatus } from "../api/client";

const POLL_MS = 5000;
const SOURCES = ["", "upload", "schedule", "video_link", "fyp", "login", "browser", "worker", "system"];
const LEVELS = ["", "info", "success", "warning", "error"];

function levelClass(level: string) {
  if (level === "success") return "bg-emerald-100 text-emerald-800";
  if (level === "warning") return "bg-amber-100 text-amber-800";
  if (level === "error") return "bg-rose-100 text-rose-800";
  return "bg-sky-100 text-sky-800";
}

function serviceDot(status: string) {
  if (status === "running") return "bg-emerald-500";
  if (status === "stale") return "bg-amber-500";
  if (status === "down") return "bg-rose-500";
  return "bg-slate-300";
}

function fypStatusClass(status: string) {
  if (status === "scrolling") return "bg-emerald-100 text-emerald-800";
  if (status === "paused") return "bg-amber-100 text-amber-800";
  if (["failed", "blocked"].includes(status)) return "bg-rose-100 text-rose-800";
  return "bg-sky-100 text-sky-800";
}

function timeAgo(iso: string | null | undefined): string {
  if (!iso) return "—";
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return "—";
  const s = Math.max(0, Math.floor((Date.now() - then) / 1000));
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

function fmtTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function fmtDuration(seconds: number | null | undefined): string {
  if (seconds == null) return "—";
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${Math.round(seconds % 60)}s`;
  return `${Math.floor(seconds / 3600)}h ${Math.floor((seconds % 3600) / 60)}m`;
}

function elapsedSeconds(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return null;
  return Math.max(0, (Date.now() - t) / 1000);
}

function ProgressBar({ pct, tone = "bg-brand-500" }: { pct: number; tone?: string }) {
  const clamped = Math.max(0, Math.min(100, pct));
  return (
    <div className="h-1.5 w-full rounded-full bg-slate-100 overflow-hidden">
      <div className={clsx("h-full rounded-full transition-all", tone)} style={{ width: `${clamped}%` }} />
    </div>
  );
}

function Card({ title, icon: Icon, children, right }: {
  title: string; icon: any; children: React.ReactNode; right?: React.ReactNode;
}) {
  return (
    <section className="rounded-lg border border-slate-200 bg-white">
      <header className="flex items-center justify-between border-b border-slate-100 px-4 py-2.5">
        <h3 className="flex items-center gap-2 text-sm font-semibold text-slate-700">
          <Icon size={15} className="text-slate-400" /> {title}
        </h3>
        {right}
      </header>
      <div className="px-4 py-3">{children}</div>
    </section>
  );
}

function Empty({ children }: { children: React.ReactNode }) {
  return <p className="text-sm text-slate-400 py-2">{children}</p>;
}

export default function ThoughtPage() {
  const [status, setStatus] = useState<ActivityStatus | null>(null);
  const [events, setEvents] = useState<ActivityEventItem[]>([]);
  const [hasMore, setHasMore] = useState(false);
  const [source, setSource] = useState("");
  const [level, setLevel] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const filtersRef = useRef({ source, level });
  filtersRef.current = { source, level };

  const load = useCallback(async (mode: "reset" | "poll" = "reset") => {
    const { source: s, level: l } = filtersRef.current;
    try {
      const [st, ev] = await Promise.all([
        ActivityApi.status(),
        ActivityApi.events({ limit: 100, source: s || undefined, level: l || undefined }),
      ]);
      setStatus(st);
      setEvents(prev => {
        if (mode === "reset") return ev;
        // Merge only brand-new head items so paginated history stays put.
        const ids = new Set(prev.map(e => e.id));
        const fresh = ev.filter(e => !ids.has(e.id));
        return fresh.length ? [...fresh, ...prev] : prev;
      });
      setHasMore(ev.length >= 100);
      setError(null);
    } catch (e) {
      setError(errorMessage(e));
    }
  }, []);

  // Poll live status + first page of events; merge so "load earlier" survives.
  useEffect(() => {
    load("reset");
    const t = setInterval(() => load("poll"), POLL_MS);
    return () => clearInterval(t);
  }, [load]);

  // Refetch the feed immediately when filters change.
  useEffect(() => {
    load("reset");
  }, [source, level, load]);

  const loadEarlier = async () => {
    if (events.length === 0) return;
    setLoadingMore(true);
    try {
      const { source: s, level: l } = filtersRef.current;
      const older = await ActivityApi.events({
        limit: 100,
        before_id: events[0].id,
        source: s || undefined,
        level: l || undefined,
      });
      setEvents(prev => [...older, ...prev]);
      setHasMore(older.length >= 100);
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setLoadingMore(false);
    }
  };

  const svc = status?.services ?? [];
  const anyServiceDown = svc.some(s => s.status === "down" || s.status === "stale");
  const feed = [...events].reverse(); // newest first

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="text-2xl font-semibold">Thought</h2>
          <p className="text-sm text-slate-500">
            What AutoTok is doing right now — uploads, scheduling, FYP browsing, browsers and workers.
          </p>
        </div>
        <div className="flex items-center gap-2 text-xs text-slate-400">
          <RefreshCw size={12} className="animate-spin [animation-duration:3s]" />
          live · refreshes every {POLL_MS / 1000}s
        </div>
      </div>

      {error && (
        <div className="flex items-center gap-2 rounded-md border border-rose-200 bg-rose-50 px-4 py-2.5 text-sm text-rose-700">
          <WifiOff size={15} /> API unreachable: {error}. Showing the last known state.
        </div>
      )}

      {/* Services */}
      <section>
        <h3 className="mb-2 text-sm font-semibold text-slate-500 uppercase tracking-wide">Services</h3>
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
          {svc.length === 0 && <p className="text-sm text-slate-400">Waiting for first status…</p>}
          {svc.map(s => (
            <div key={s.name} className="rounded-lg border border-slate-200 bg-white px-3 py-2.5">
              <div className="flex items-center gap-2">
                <span className={clsx("h-2 w-2 rounded-full", serviceDot(s.status))} />
                <span className="text-sm font-medium text-slate-700">{s.name}</span>
              </div>
              <p className="mt-1 text-xs text-slate-400">
                {s.status === "running" ? "running" : s.status}
                {s.age_seconds != null && s.status !== "running" ? ` · ${timeAgo(s.last_seen)}` : ""}
              </p>
            </div>
          ))}
        </div>
        {anyServiceDown && (
          <p className="mt-2 flex items-center gap-1.5 text-xs text-amber-600">
            <AlertTriangle size={12} /> One or more background services look stopped or stale.
          </p>
        )}
      </section>

      {/* Queue summary */}
      {status && (
        <section className="flex flex-wrap gap-2 text-xs">
          {[
            ["pending uploads", status.queue.uploads_pending],
            ["running uploads", status.queue.uploads_running],
            ["active FYP", status.queue.fyp_active],
            ["video-link jobs", status.queue.video_link_active],
            ["failed total", status.queue.failed_total],
          ].map(([label, n]) => (
            <span key={label as string} className="rounded-full border border-slate-200 bg-white px-3 py-1 text-slate-600">
              {label}: <span className="font-semibold text-slate-800">{n}</span>
            </span>
          ))}
          {status.queue.next_upload_at && (
            <span className="rounded-full border border-slate-200 bg-white px-3 py-1 text-slate-600">
              next upload: <span className="font-semibold text-slate-800">{fmtTime(status.queue.next_upload_at)}</span>
            </span>
          )}
        </section>
      )}

      {/* Last success + recent errors */}
      {status?.last_success && (
        <div className="flex items-start gap-2 rounded-md border border-emerald-200 bg-emerald-50 px-4 py-2.5 text-sm text-emerald-800">
          <CheckCircle2 size={15} className="mt-0.5 shrink-0" />
          <span>
            Last successful operation — <span className="font-medium">{status.last_success.message}</span>
            <span className="text-emerald-600"> · {fmtTime(status.last_success.created_at)} ({timeAgo(status.last_success.created_at)})</span>
          </span>
        </div>
      )}
      {status && status.recent_errors.length > 0 && (
        <div className="rounded-md border border-rose-200 bg-rose-50 px-4 py-3">
          <h3 className="mb-2 flex items-center gap-1.5 text-sm font-semibold text-rose-700">
            <XCircle size={15} /> Recent errors
          </h3>
          <ul className="space-y-1 text-sm text-rose-800">
            {status.recent_errors.slice(0, 5).map(e => (
              <li key={e.id} className="flex flex-wrap gap-x-2">
                <span className="text-rose-500">{fmtTime(e.created_at)}</span>
                {e.account && <span className="font-medium">@{e.account}</span>}
                <span>{e.message}</span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {/* Current work */}
      <div className="grid gap-4 lg:grid-cols-2">
        <Card title="Uploads in progress" icon={Upload}>
          {!status?.current.uploads.length ? <Empty>No uploads running.</Empty> : (
            <ul className="space-y-3">
              {status.current.uploads.map(u => (
                <li key={u.id} className="text-sm">
                  <div className="flex flex-wrap items-baseline justify-between gap-x-3">
                    <span className="font-medium text-slate-800">
                      {u.username ? `@${u.username}` : `account #${u.account_id}`}
                      <span className="ml-2 font-normal text-slate-500">{u.title}</span>
                    </span>
                    <span className="text-xs text-slate-400">
                      attempt {u.attempts} · heartbeat {u.heartbeat_age_seconds != null ? `${Math.round(u.heartbeat_age_seconds)}s ago` : "—"}
                    </span>
                  </div>
                  {u.stale && (
                    <p className="mt-1 flex items-center gap-1 text-xs text-amber-600">
                      <AlertTriangle size={11} /> heartbeat is stale — the scheduler may reclaim this job as failed.
                    </p>
                  )}
                </li>
              ))}
            </ul>
          )}
        </Card>

        <Card title="FYP browsing" icon={Video}>
          {!status?.current.fyp_sessions.length ? <Empty>No FYP sessions active.</Empty> : (
            <ul className="space-y-4">
              {status.current.fyp_sessions.map(s => {
                const elapsed = elapsedSeconds(s.started_at);
                const timePct = s.duration_seconds && elapsed != null
                  ? Math.min(100, (elapsed / s.duration_seconds) * 100) : null;
                const vidPct = s.max_videos ? Math.min(100, (s.videos_encountered / s.max_videos) * 100) : null;
                const stale = s.heartbeat_age_seconds != null && s.heartbeat_age_seconds > 45;
                return (
                  <li key={s.id} className="text-sm">
                    <div className="flex flex-wrap items-baseline justify-between gap-x-3">
                      <span className="font-medium text-slate-800">
                        @{s.username}
                        <span className={clsx("ml-2 rounded px-1.5 py-0.5 text-xs font-medium", fypStatusClass(s.status))}>
                          {s.status}
                        </span>
                      </span>
                      <span className="text-xs text-slate-400">
                        {s.scrolls} scrolls · {s.videos_encountered}{s.max_videos ? `/${s.max_videos}` : ""} videos
                      </span>
                    </div>
                    {timePct != null && (
                      <div className="mt-2 space-y-1">
                        <ProgressBar pct={timePct} />
                        <p className="text-xs text-slate-400">
                          {fmtDuration(elapsed ?? 0)} of {fmtDuration(s.duration_seconds)} elapsed
                          {vidPct != null && ` · ${Math.round(vidPct)}% of video limit`}
                        </p>
                      </div>
                    )}
                    {stale && (
                      <p className="mt-1 flex items-center gap-1 text-xs text-amber-600">
                        <AlertTriangle size={11} /> no heartbeat for {Math.round(s.heartbeat_age_seconds ?? 0)}s — session may be stuck.
                      </p>
                    )}
                    {s.last_error && <p className="mt-1 text-xs text-rose-600">{s.last_error}</p>}
                  </li>
                );
              })}
            </ul>
          )}
        </Card>

        <Card title="Video link tasks" icon={Server}>
          {!status?.current.video_link_tasks.length ? <Empty>No video link tasks queued or running.</Empty> : (
            <ul className="space-y-2 text-sm">
              {status.current.video_link_tasks.map(t => (
                <li key={t.id} className="flex flex-wrap items-baseline justify-between gap-x-3">
                  <span className="font-medium text-slate-800">
                    @{t.username}
                    <span className="ml-2 font-normal text-slate-500">{t.action_type.replace(/_/g, " ")}</span>
                  </span>
                  <span className="text-xs text-slate-400">
                    {t.status} · scheduled {fmtTime(t.scheduled_for)} · attempt {t.attempts}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </Card>

        <Card title="Browser logins" icon={Clock}>
          {!status?.current.logins.length ? <Empty>No login sessions in progress.</Empty> : (
            <ul className="space-y-2 text-sm">
              {status.current.logins.map(l => (
                <li key={l.id} className="flex flex-wrap items-baseline justify-between gap-x-3">
                  <span className="font-medium text-slate-800">@{l.username}</span>
                  <span className="text-xs text-slate-400">{l.status} · started {timeAgo(l.started_at)}</span>
                </li>
              ))}
            </ul>
          )}
        </Card>
      </div>

      {/* Activity timeline */}
      <Card
        title="Activity history"
        icon={Activity}
        right={
          <div className="flex items-center gap-2">
            <select
              value={source}
              onChange={e => setSource(e.target.value)}
              className="rounded-md border border-slate-200 px-2 py-1 text-xs text-slate-600"
            >
              {SOURCES.map(s => <option key={s} value={s}>{s || "all sources"}</option>)}
            </select>
            <select
              value={level}
              onChange={e => setLevel(e.target.value)}
              className="rounded-md border border-slate-200 px-2 py-1 text-xs text-slate-600"
            >
              {LEVELS.map(l => <option key={l} value={l}>{l || "all levels"}</option>)}
            </select>
          </div>
        }
      >
        {feed.length === 0 ? (
          <Empty>{status ? "No activity recorded yet." : "Waiting for the API…"}</Empty>
        ) : (
          <>
            <ul className="divide-y divide-slate-100">
              {feed.map(e => (
                <li key={e.id} className="flex items-start gap-3 py-2 text-sm">
                  <span className="w-32 shrink-0 pt-0.5 text-xs text-slate-400" title={fmtTime(e.created_at)}>
                    {timeAgo(e.created_at)}
                  </span>
                  <span className={clsx("mt-0.5 shrink-0 rounded px-1.5 py-0.5 text-xs font-medium", levelClass(e.level))}>
                    {e.level}
                  </span>
                  <span className="shrink-0 rounded bg-slate-100 px-1.5 py-0.5 text-xs text-slate-500">
                    {e.source.replace("_", " ")}
                  </span>
                  <span className="min-w-0 flex-1 text-slate-700 break-words">
                    {e.account && <span className="font-medium text-slate-800">@{e.account} </span>}
                    {e.message}
                  </span>
                </li>
              ))}
            </ul>
            {hasMore && (
              <button
                onClick={loadEarlier}
                disabled={loadingMore}
                className="mt-3 flex items-center gap-1.5 rounded-md border border-slate-200 px-3 py-1.5 text-xs font-medium text-slate-600 hover:bg-slate-50 disabled:opacity-50"
              >
                {loadingMore && <Loader2 size={12} className="animate-spin" />}
                Load earlier activity
              </button>
            )}
          </>
        )}
      </Card>
    </div>
  );
}
