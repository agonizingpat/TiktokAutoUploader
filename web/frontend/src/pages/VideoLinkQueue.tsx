import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, Accounts, type Account, errorMessage } from "../api/client";
import { CheckCircle2, ExternalLink, Plus, RefreshCw, Trash2, X } from "lucide-react";

type Task = {
  id: number;
  account_id: number;
  username: string;
  video_url: string;
  action_type: string;
  scheduled_for: string;
  status: "scheduled" | "running" | "succeeded" | "failed" | "cancelled";
  copied_url: string | null;
  result_text: string | null;
  attempts: number;
  completed_at: string | null;
};
type ActionType = "save_and_copy" | "like_and_copy" | "save_like_copy";
type Draft = { key: number; video_url: string; account_id: string; scheduled_local: string; action_type: ActionType };
const actionLabels: Record<ActionType, string> = {
  save_and_copy: "Save + copy link",
  like_and_copy: "Like + copy link",
  save_like_copy: "Save + like + copy link",
};
function actionLabel(value: string): string {
  return actionLabels[value as ActionType] ?? value.replaceAll("_", " ");
}
const Tasks = {
  list: () => api.get<Task[]>("/video-link-tasks").then(r => r.data),
  createMany: (tasks: { account_id: number; video_url: string; scheduled_for: string; action_type: ActionType }[]) =>
    api.post<Task[]>("/video-link-tasks/bulk", { tasks }).then(r => r.data),
  retry: (id: number) => api.post<Task>(`/video-link-tasks/${id}/retry`).then(r => r.data),
  remove: (id: number) => api.delete(`/video-link-tasks/${id}`),
};
let nextKey = 1;

// datetime-local values are local wall-clock values, not UTC. Building the
// value from local date parts avoids the previous toISOString() timezone shift.
function toLocalDateTimeValue(date: Date): string {
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export default function VideoLinkQueuePage() {
  const qc = useQueryClient();
  const [urls, setUrls] = useState("");
  const [drafts, setDrafts] = useState<Draft[]>([]);
  const [message, setMessage] = useState("");
  const accounts = useQuery({ queryKey: ["accounts"], queryFn: Accounts.list });
  const tasks = useQuery({ queryKey: ["video-link-tasks"], queryFn: Tasks.list, refetchInterval: 5000 });
  const createMany = useMutation({ mutationFn: Tasks.createMany, onSuccess: () => qc.invalidateQueries({ queryKey: ["video-link-tasks"] }) });
  const retry = useMutation({ mutationFn: Tasks.retry, onSuccess: () => qc.invalidateQueries({ queryKey: ["video-link-tasks"] }) });
  const remove = useMutation({ mutationFn: Tasks.remove, onSuccess: () => qc.invalidateQueries({ queryKey: ["video-link-tasks"] }) });

  function prepare() {
    const pasted = urls.split(/\r?\n/).map(x => x.trim()).filter(Boolean);
    const links = [...new Set(pasted)];
    if (!links.length) { setMessage("Paste at least one TikTok video link, one per line."); return; }
    if (links.length !== pasted.length) setMessage(`Removed ${pasted.length - links.length} duplicate link(s).`);
    setDrafts(links.map(video_url => ({ key: nextKey++, video_url, account_id: "", scheduled_local: toLocalDateTimeValue(new Date(Date.now() + 60_000)), action_type: "save_and_copy" })));
    setMessage(`${links.length} video task(s) ready. Assign an account, action, and time to each.`);
  }
  function update(key: number, patch: Partial<Draft>) {
    setDrafts(old => old.map(d => d.key === key ? { ...d, ...patch } : d));
  }
  async function schedule() {
    setMessage("");
    if (!drafts.length) { setMessage("Prepare your links first."); return; }
    const invalid = drafts.find(d => !d.account_id || !d.scheduled_local || Number.isNaN(new Date(d.scheduled_local).getTime()));
    if (invalid) { setMessage("Every row needs an account and a valid date/time."); return; }
    try {
      await createMany.mutateAsync(drafts.map(d => ({
        account_id: Number(d.account_id), video_url: d.video_url,
        scheduled_for: new Date(d.scheduled_local).toISOString(),
        action_type: d.action_type,
      })));
      setDrafts([]); setUrls(""); setMessage("All video-link tasks were scheduled.");
    } catch (e) { setMessage(errorMessage(e)); }
  }
  const rows = tasks.data ?? [];
  const active = rows.filter(t => t.status === "scheduled" || t.status === "running");
  const finished = rows.filter(t => t.status === "succeeded" || t.status === "failed");

  return <div className="space-y-6">
    <header>
      <h2 className="text-2xl font-semibold">Act on videos + verify share links</h2>
      <p className="text-sm text-slate-500 mt-1">Paste many links, assign accounts, choose save/like actions, and let the background worker copy each link through TikTok Share.</p>
    </header>
    <section className="card p-5 space-y-3">
      <h3 className="font-semibold">Add video links</h3>
      <textarea className="w-full min-h-28 rounded-md border border-slate-300 p-3 text-sm" placeholder="Paste one TikTok video link per line" value={urls} onChange={e => setUrls(e.target.value)} />
      <button className="btn-secondary" onClick={prepare}><Plus size={15} /> Prepare videos</button>
      {drafts.length > 0 && <div className="space-y-3 pt-2">
        <div className="flex justify-between items-center"><h3 className="font-semibold">Assign account and time</h3><span className="text-xs text-slate-500">{drafts.length} videos</span></div>
        {drafts.map((d, i) => <div key={d.key} className="rounded-lg border border-slate-200 p-3 space-y-2">
          <div className="flex items-start gap-2"><span className="text-xs text-slate-500 pt-1">{i + 1}.</span><p className="text-xs break-all flex-1">{d.video_url}</p><button title="Remove row" onClick={() => setDrafts(old => old.filter(x => x.key !== d.key))}><X size={15} /></button></div>
          <div className="grid grid-cols-1 md:grid-cols-3 gap-2">
            <label className="text-xs">TikTok account<select className="input mt-1 w-full" value={d.account_id} onChange={e => update(d.key, { account_id: e.target.value })}><option value="">Choose account</option>{accounts.data?.map((a: Account) => <option key={a.id} value={a.id} disabled={!a.has_valid_session}>@{a.username}{a.has_valid_session ? "" : " (login required)"}</option>)}</select></label>
            <label className="text-xs">Action<select className="input mt-1 w-full" value={d.action_type} onChange={e => update(d.key, { action_type: e.target.value as ActionType })}>{(Object.keys(actionLabels) as ActionType[]).map(action => <option key={action} value={action}>{actionLabels[action]}</option>)}</select></label>
            <label className="text-xs">Run at<input className="input mt-1 w-full" type="datetime-local" value={d.scheduled_local} onChange={e => update(d.key, { scheduled_local: e.target.value })} /></label>
          </div>
        </div>)}
        <button className="btn-primary" disabled={createMany.isPending} onClick={schedule}>{createMany.isPending ? "Scheduling…" : "Schedule all videos"}</button>
      </div>}
      {message && <p role="status" className="text-sm text-slate-600">{message}</p>}
      {accounts.isError && <p role="alert" className="text-sm text-red-700">Could not load TikTok accounts: {errorMessage(accounts.error)}</p>}
      {!accounts.isLoading && !accounts.isError && (accounts.data?.filter(a => a.has_valid_session).length ?? 0) === 0 && <p className="text-sm text-amber-700">Add an account and complete its TikTok login before scheduling.</p>}
    </section>

    <section className="card p-5 space-y-3">
      <h3 className="font-semibold">Background queue ({active.length})</h3>
      {active.map(t => <div key={t.id} className="flex flex-wrap items-center gap-3 border-b last:border-0 py-2">
        <div className="min-w-0 flex-1"><p className="text-sm font-medium">@{t.username} · {t.status === "running" ? "Working…" : "Scheduled"} · {actionLabel(t.action_type)}</p><p className="text-xs text-slate-500 truncate">{t.video_url}</p><p className="text-xs text-slate-500">{new Date(t.scheduled_for).toLocaleString()}</p></div>
        {t.status === "running" && <span className="text-xs text-blue-700">Acting + copying</span>}
        <button title="Delete task" onClick={() => remove.mutate(t.id)} disabled={t.status === "running"}><Trash2 size={15} /></button>
      </div>)}
      {tasks.isError && <p role="alert" className="p-3 text-sm text-red-700">Could not load the queue: {errorMessage(tasks.error)}</p>}
      {active.length === 0 && !tasks.isError && <p className="text-sm text-slate-500">No scheduled or running tasks.</p>}
    </section>

    <section className="card p-0 overflow-hidden">
      <div className="p-4 font-semibold">Completed results</div>
      <div className="divide-y">{finished.map(t => <div key={t.id} className="p-4 space-y-2">
        <div className="flex flex-wrap items-center gap-2"><span className="text-sm font-medium">@{t.username}</span><span className={`text-xs rounded px-2 py-1 ${t.status === "succeeded" ? "bg-green-50 text-green-700" : "bg-red-50 text-red-700"}`}>{t.status}</span><span className="text-xs text-slate-500">Attempts: {t.attempts}</span><div className="ml-auto flex gap-3">{t.status === "failed" && <button className="text-xs text-blue-700 inline-flex items-center gap-1" onClick={() => retry.mutate(t.id)}><RefreshCw size={13} /> Retry</button>}<button title="Delete" onClick={() => remove.mutate(t.id)}><Trash2 size={15} /></button></div></div>
        <p className="text-xs break-all text-slate-600">{t.video_url}</p>
        <p className="text-xs text-slate-600 inline-flex items-center gap-1"><CheckCircle2 size={13} /> {t.result_text || "No result details"}</p>
        {t.copied_url && <div className="flex items-center gap-2 text-sm"><a className="text-brand-700 underline break-all" href={t.copied_url} target="_blank" rel="noreferrer">Verified TikTok Share link</a><button className="text-xs text-slate-600" onClick={async () => { try { await navigator.clipboard.writeText(t.copied_url!); setMessage("Verified link copied to clipboard."); } catch { setMessage("Clipboard access was blocked. Open the verified link and copy it manually."); } }}>Copy saved link</button><ExternalLink size={13} /></div>}
      </div>)}{finished.length === 0 && <p className="p-4 text-sm text-slate-500">No completed tasks yet.</p>}</div>
    </section>
  </div>;
}
