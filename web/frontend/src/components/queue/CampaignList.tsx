import { useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { ChevronDown, Copy, RotateCcw, Ban, Trash2, ExternalLink } from "lucide-react";
import clsx from "clsx";
import { errorMessage } from "../../api/client";
import { VideoLinks, parseSteps, type VideoLinkTask } from "../../api/groups";
import { STEP_META } from "./CampaignForm";
import { Pill, fmtTime, type NoticeState, type Tone } from "../ui";

const TONE: Record<string, Tone> = { scheduled: "blue", running: "violet", succeeded: "green", failed: "red", cancelled: "gray" };
type Campaign = { key: string; campaignId: string | null; tasks: VideoLinkTask[] };
type Filter = "active" | "done" | "all";

function group(tasks: VideoLinkTask[]): Campaign[] {
  const map = new Map<string, Campaign>();
  for (const t of tasks) {
    const key = t.campaign_id ?? "task-" + t.id;
    if (!map.has(key)) map.set(key, { key, campaignId: t.campaign_id, tasks: [] });
    map.get(key)!.tasks.push(t);
  }
  const list = [...map.values()];
  for (const c of list) c.tasks.sort((a, b) => a.scheduled_for.localeCompare(b.scheduled_for) || a.video_url.localeCompare(b.video_url));
  const active = (c: Campaign) => c.tasks.some(t => t.status === "scheduled" || t.status === "running");
  const created = (c: Campaign) => Math.max(...c.tasks.map(t => new Date(t.created_at).getTime()));
  return list.sort((a, b) => Number(active(b)) - Number(active(a)) || created(b) - created(a));
}

function CopyBtn({ text, onNotice }: { text: string; onNotice: (n: NoticeState) => void }) {
  return (
    <button className="icon-btn h-6 w-6" title="Copy" onClick={() => navigator.clipboard.writeText(text).then(() => onNotice({ kind: "ok", text: "Copied" }), () => onNotice({ kind: "err", text: "Clipboard not available" }))}>
      <Copy size={12} />
    </button>
  );
}

function CampaignCard({ c, onNotice }: { c: Campaign; onNotice: (n: NoticeState) => void }) {
  const qc = useQueryClient();
  const [open, setOpen] = useState(false);
  const counts = (s: string) => c.tasks.filter(t => t.status === s).length;
  const done = counts("succeeded"), failed = counts("failed"), total = c.tasks.length;
  const urls = [...new Set(c.tasks.map(t => t.video_url))];
  const accountsUsed = new Set(c.tasks.map(t => t.username)).size;
  const next = c.tasks.find(t => t.status === "scheduled");
  const steps = parseSteps(c.tasks[0].action_type);
  const links = c.tasks.map(t => t.copied_url).filter((u): u is string => !!u);
  const act = (fn: () => Promise<unknown>, msg: string) => fn().then(() => { onNotice({ kind: "ok", text: msg }); qc.invalidateQueries({ queryKey: ["video-link-tasks"] }); }, e => onNotice({ kind: "err", text: errorMessage(e) }));
  const cid = c.campaignId;

  return (
    <div className="overflow-hidden rounded-xl border border-slate-200 bg-panel">
      <button className="flex w-full flex-wrap items-center gap-3 px-4 py-3 text-left hover:bg-slate-50" onClick={() => setOpen(!open)}>
        <div className="flex gap-1">
          {steps.map(s => { const Icon = STEP_META[s].icon; return <span key={s} title={STEP_META[s].label} className="flex h-7 w-7 items-center justify-center rounded-md bg-brand-50 text-brand-300"><Icon size={14} /></span>; })}
        </div>
        <div className="min-w-0 flex-1">
          <div className="truncate font-mono text-xs text-slate-800">{urls[0]}{urls.length > 1 ? "  +" + (urls.length - 1) + " more" : ""}</div>
          <div className="text-[11px] text-slate-500">
            {total} run(s) · {accountsUsed} account(s){c.tasks[0].campaign_total ? " · " + c.tasks[0].campaign_total + "× per link" : ""}{next ? " · next " + fmtTime(next.scheduled_for) : ""}
          </div>
        </div>
        <div className="w-32">
          <div className="mb-1 flex justify-between text-[10px] font-semibold text-slate-500"><span>{done}/{total}</span>{failed > 0 && <span className="text-red-400">{failed} failed</span>}</div>
          <div className="flex h-1.5 overflow-hidden rounded-full bg-slate-200">
            <div className="bg-emerald-500" style={{ width: (done / total) * 100 + "%" }} />
            <div className="bg-red-500" style={{ width: (failed / total) * 100 + "%" }} />
          </div>
        </div>
        <ChevronDown size={16} className={clsx("text-slate-400 transition-transform", open && "rotate-180")} />
      </button>
      {open && (
        <div className="border-t border-slate-200">
          <div className="flex flex-wrap gap-1.5 px-4 py-2">
            {links.length > 0 && <button className="btn-secondary btn-sm" onClick={() => navigator.clipboard.writeText(links.join("\n")).then(() => onNotice({ kind: "ok", text: "Copied " + links.length + " link(s)" }))}><Copy size={12} />Copy all links</button>}
            {cid && counts("scheduled") > 0 && <button className="btn-secondary btn-sm" onClick={() => act(() => VideoLinks.cancelCampaign(cid), "Remaining runs cancelled")}><Ban size={12} />Cancel remaining</button>}
            {cid && <button className="btn-ghost btn-sm text-red-300" onClick={() => window.confirm("Delete this campaign's history?") && act(() => VideoLinks.deleteCampaign(cid), "Campaign deleted")}><Trash2 size={12} />Delete</button>}
          </div>
          <div className="overflow-x-auto">
            <table className="w-full min-w-[720px] text-xs">
              <thead><tr><th className="th">Run</th><th className="th">Account</th><th className="th">When</th><th className="th">Status</th><th className="th">Result</th><th className="th" /></tr></thead>
              <tbody>
                {c.tasks.map(t => (
                  <tr key={t.id} className="hover:bg-slate-50">
                    <td className="td font-mono text-slate-500">{t.campaign_step ? "#" + t.campaign_step + "/" + t.campaign_total : "—"}{urls.length > 1 && <div className="max-w-[120px] truncate" title={t.video_url}>{t.video_url.replace(/^https:\/\//, "")}</div>}</td>
                    <td className="td font-semibold text-slate-800">@{t.username}</td>
                    <td className="td text-slate-600">{fmtTime(t.completed_at ?? t.scheduled_for)}</td>
                    <td className="td"><Pill tone={TONE[t.status] ?? "gray"} dot>{t.status}</Pill></td>
                    <td className="td">
                      {t.copied_url ? (
                        <span className="flex items-center gap-1"><a href={t.copied_url} target="_blank" rel="noreferrer" className="max-w-[200px] truncate font-mono text-brand-300 hover:underline">{t.copied_url}</a><CopyBtn text={t.copied_url} onNotice={onNotice} /></span>
                      ) : <span className="line-clamp-2 max-w-[260px] text-slate-500" title={t.result_text ?? ""}>{t.result_text ?? "—"}</span>}
                    </td>
                    <td className="td">
                      <div className="flex justify-end gap-0.5">
                        <a className="icon-btn h-6 w-6" href={t.video_url} target="_blank" rel="noreferrer" title="Open video"><ExternalLink size={12} /></a>
                        {t.status === "scheduled" && <button className="icon-btn h-6 w-6" title="Cancel" onClick={() => act(() => VideoLinks.cancel(t.id), "Run cancelled")}><Ban size={12} /></button>}
                        {(t.status === "failed" || t.status === "cancelled") && <button className="icon-btn h-6 w-6" title="Retry now" onClick={() => act(() => VideoLinks.retry(t.id), "Run re-queued")}><RotateCcw size={12} /></button>}
                        {t.status !== "running" && <button className="icon-btn h-6 w-6 hover:text-red-400" title="Delete" onClick={() => act(() => VideoLinks.remove(t.id), "Run deleted")}><Trash2 size={12} /></button>}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}

export default function CampaignList({ tasks, loading, onNotice }: { tasks: VideoLinkTask[]; loading: boolean; onNotice: (n: NoticeState) => void }) {
  const [filter, setFilter] = useState<Filter>("active");
  const campaigns = useMemo(() => group(tasks), [tasks]);
  const isActive = (c: Campaign) => c.tasks.some(t => t.status === "scheduled" || t.status === "running");
  const shown = campaigns.filter(c => filter === "all" || (filter === "active" ? isActive(c) : !isActive(c)));
  return (
    <section className="space-y-3">
      <div className="flex items-center justify-between">
        <h2 className="font-bold text-slate-900">Campaigns</h2>
        <div className="seg">
          {(["active", "done", "all"] as Filter[]).map(f => <button key={f} data-active={filter === f} onClick={() => setFilter(f)}>{f === "active" ? "Active" : f === "done" ? "Finished" : "All"}</button>)}
        </div>
      </div>
      {loading && [0, 1, 2].map(i => <div key={i} className="h-16 animate-pulse rounded-xl bg-panel" />)}
      {!loading && shown.length === 0 && (
        <div className="rounded-xl border border-dashed border-slate-300 px-6 py-14 text-center text-sm text-slate-500">
          {filter === "active" ? "Nothing scheduled. Set up a campaign on the left." : "No campaigns here yet."}
        </div>
      )}
      {shown.map(c => <CampaignCard key={c.key} c={c} onNotice={onNotice} />)}
    </section>
  );
}
