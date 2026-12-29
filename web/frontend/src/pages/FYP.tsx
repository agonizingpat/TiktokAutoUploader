import { useEffect, useState } from "react";
import { Fyp, errorMessage, type FYPOverview } from "../api/client";

const ACTIVE = new Set(["queued", "validating", "checking_vpn", "starting_browser", "opening_fyp", "scrolling", "paused", "recovering", "stopping"]);

function statusClass(status: string) {
  if (status === "scrolling") return "bg-emerald-100 text-emerald-800";
  if (status === "paused") return "bg-amber-100 text-amber-800";
  if (["failed", "blocked"].includes(status)) return "bg-rose-100 text-rose-800";
  if (["completed", "stopped"].includes(status)) return "bg-slate-100 text-slate-700";
  return "bg-sky-100 text-sky-800";
}

export default function FYPPage() {
  const [overview, setOverview] = useState<FYPOverview | null>(null);
  const [accountId, setAccountId] = useState<number | "">("");
  const [configId, setConfigId] = useState<number | "">("");
  const [targetUrl, setTargetUrl] = useState("https://www.tiktok.com/foryou");
  const [duration, setDuration] = useState(120);
  const [maxVideos, setMaxVideos] = useState(25);
  // Seconds between scrolls; remembered in this browser. Default matches the server default (2.5s).
  const [scrollEvery, setScrollEvery] = useState(() => Number(localStorage.getItem("autotok.fyp.scrollEvery")) || 2.5);
  useEffect(() => { localStorage.setItem("autotok.fyp.scrollEvery", String(scrollEvery)); }, [scrollEvery]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = async () => {
    try { setOverview(await Fyp.overview()); setError(null); }
    catch (e) { setError(errorMessage(e)); }
  };
  useEffect(() => { load(); const t = setInterval(load, 3000); return () => clearInterval(t); }, []);

  const accounts = (overview?.accounts ?? []).filter(a => (a as { platform?: string }).platform !== "instagram");
  const configs = overview?.configs ?? [];
  const sessions = overview?.sessions ?? [];

  const start = async () => {
    if (!accountId) return;
    setBusy(true); setError(null);
    try {
      let cid = configId || undefined;
      if (!cid) {
        const created = await Fyp.createConfig({ name: `fyp-${Date.now()}`, duration_seconds: duration, max_videos: maxVideos, target_url: targetUrl || undefined, scroll_interval_ms: Math.round(Math.min(60, Math.max(0.25, scrollEvery || 2.5)) * 1000) });
        cid = created.id;
      }
      await Fyp.createSession({ account_id: Number(accountId), config_id: cid, target_url: targetUrl || undefined, idempotency_key: `ui-${accountId}-${Date.now()}` });
      await load();
    } catch (e) { setError(errorMessage(e)); }
    finally { setBusy(false); }
  };

  const act = async (id: string, action: "pause" | "resume" | "stop") => {
    setBusy(true); setError(null);
    try { await Fyp.action(id, action); await load(); }
    catch (e) { setError(errorMessage(e)); }
    finally { setBusy(false); }
  };

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-2xl font-semibold">FYP sessions</h2>
        <p className="text-sm text-slate-500">Start FYP auto-scroll on the account's persistent browser. Live TikTok requires a valid TikTok session and an assigned Proton VPN worker.</p>
      </div>
      {error && <div className="rounded-md bg-rose-50 px-3 py-2 text-sm text-rose-700">{error}</div>}
      <div className="rounded-lg border border-slate-200 bg-white p-4 grid gap-3 md:grid-cols-4">
        <label className="text-sm">Account
          <select className="mt-1 w-full rounded border border-slate-300 px-2 py-1" value={accountId} onChange={e => setAccountId(e.target.value ? Number(e.target.value) : "")}>
            <option value="">Select account</option>
            {accounts.map(a => <option key={a.id} value={a.id}>{a.display_name || a.username}{a.has_valid_session ? "" : " (no session)"}</option>)}
          </select>
        </label>
        <label className="text-sm">Config
          <select className="mt-1 w-full rounded border border-slate-300 px-2 py-1" value={configId} onChange={e => setConfigId(e.target.value ? Number(e.target.value) : "")}>
            <option value="">New config</option>
            {configs.map(c => <option key={c.id} value={c.id}>{c.name}</option>)}
          </select>
        </label>
        <label className="text-sm">Target URL
          <input className="mt-1 w-full rounded border border-slate-300 px-2 py-1" value={targetUrl} onChange={e => setTargetUrl(e.target.value)} placeholder="https://www.tiktok.com/foryou" />
        </label>
        <div className="grid grid-cols-3 gap-2">
          <label className="text-sm" title="Wait this many seconds between scrolls (0.25–60)">Scroll every (s)<input type="number" min={0.25} max={60} step={0.25} className="mt-1 w-full rounded border border-slate-300 px-2 py-1" value={scrollEvery} onChange={e => setScrollEvery(Number(e.target.value))} /></label>
          <label className="text-sm">Seconds<input type="number" className="mt-1 w-full rounded border border-slate-300 px-2 py-1" value={duration} onChange={e => setDuration(Number(e.target.value))} /></label>
          <label className="text-sm">Max videos<input type="number" className="mt-1 w-full rounded border border-slate-300 px-2 py-1" value={maxVideos} onChange={e => setMaxVideos(Number(e.target.value))} /></label>
        </div>
        <div className="md:col-span-4"><button disabled={busy || !accountId} onClick={start} className="rounded bg-brand-600 px-3 py-2 text-sm font-medium text-white disabled:opacity-50">Start FYP session</button></div>
      </div>
      <div className="rounded-lg border border-slate-200 bg-white overflow-hidden">
        <table className="w-full text-sm">
          <thead className="bg-slate-50 text-left"><tr><th className="px-3 py-2">Account</th><th className="px-3 py-2">Status</th><th className="px-3 py-2">Scrolls</th><th className="px-3 py-2">Videos</th><th className="px-3 py-2">Last activity</th><th className="px-3 py-2">Error</th><th className="px-3 py-2"></th></tr></thead>
          <tbody>
            {sessions.map(s => (
              <tr key={s.id} className="border-t border-slate-100">
                <td className="px-3 py-2">{s.username || s.account_id}</td>
                <td className="px-3 py-2"><span className={`rounded px-2 py-0.5 text-xs ${statusClass(s.status)}`}>{s.status}</span></td>
                <td className="px-3 py-2">{s.scrolls}</td>
                <td className="px-3 py-2">{s.videos_encountered}</td>
                <td className="px-3 py-2">{s.last_activity_at ? new Date(s.last_activity_at).toLocaleTimeString() : "—"}</td>
                <td className="px-3 py-2 max-w-xs truncate">{s.last_error || ""}</td>
                <td className="px-3 py-2 space-x-2">
                  {s.status === "scrolling" && <button disabled={busy} onClick={() => act(s.id, "pause")} className="text-xs text-amber-700">Pause</button>}
                  {s.status === "paused" && <button disabled={busy} onClick={() => act(s.id, "resume")} className="text-xs text-emerald-700">Resume</button>}
                  {ACTIVE.has(s.status) && <button disabled={busy} onClick={() => act(s.id, "stop")} className="text-xs text-rose-700">Stop</button>}
                </td>
              </tr>
            ))}
            {!sessions.length && <tr><td className="px-3 py-6 text-center text-slate-500" colSpan={7}>No FYP sessions yet.</td></tr>}
          </tbody>
        </table>
      </div>
    </div>
  );
}
