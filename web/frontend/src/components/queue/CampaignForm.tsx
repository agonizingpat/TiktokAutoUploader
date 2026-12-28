import { useMemo, useState, type FormEvent } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Heart, Bookmark, Link2, Loader2, Rocket, Repeat } from "lucide-react";
import clsx from "clsx";
import { Accounts, errorMessage } from "../../api/client";
import { Groups, VideoLinks, STEP_ORDER, type VideoStep } from "../../api/groups";
import AccountPicker from "./AccountPicker";
import { fmtTime, type NoticeState } from "../ui";

export const STEP_META: Record<VideoStep, { label: string; icon: typeof Heart; hint: string }> = {
  like: { label: "Like", icon: Heart, hint: "Tap the heart" },
  save: { label: "Save", icon: Bookmark, hint: "Add to Favorites" },
  copy: { label: "Copy link", icon: Link2, hint: "Share > Copy link" },
};

export default function CampaignForm({ preselected, onNotice }: { preselected: number[]; onNotice: (n: NoticeState) => void }) {
  const qc = useQueryClient();
  const accountsQ = useQuery({ queryKey: ["accounts"], queryFn: Accounts.list });
  const groupsQ = useQuery({ queryKey: ["account-groups"], queryFn: Groups.list });
  const accounts = accountsQ.data ?? [];
  const groups = groupsQ.data ?? [];
  const [urls, setUrls] = useState("");
  const [steps, setSteps] = useState<VideoStep[]>(["copy"]);
  const [repeat, setRepeat] = useState(1);
  const [interval, setIntervalMin] = useState(30);
  const [startLater, setStartLater] = useState(false);
  const [startAt, setStartAt] = useState("");
  const [accountIds, setAccountIds] = useState<number[]>(preselected);
  const [groupIds, setGroupIds] = useState<number[]>([]);
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [saving, setSaving] = useState(false);

  const urlList = urls.split(/\s+/).map(u => u.trim()).filter(Boolean);
  // Same order the server uses: picked accounts first, then group members by id.
  const rotation = useMemo(() => {
    const order = accounts.filter(a => accountIds.includes(a.id)).map(a => a.id);
    const fromGroups = [...new Set(groups.filter(g => groupIds.includes(g.id)).flatMap(g => g.account_ids))].sort((a, b) => a - b);
    for (const id of fromGroups) if (!order.includes(id)) order.push(id);
    const byId = new Map(accounts.map(a => [a.id, a]));
    const all = order.map(id => byId.get(id)).filter((a): a is NonNullable<typeof a> => !!a);
    return { ready: all.filter(a => a.has_valid_session), skipped: all.filter(a => !a.has_valid_session) };
  }, [accounts, groups, accountIds, groupIds]);

  const start = startLater && startAt ? new Date(startAt) : new Date();
  const preview = rotation.ready.length ? Array.from({ length: Math.min(repeat, 6) }, (_, i) => ({
    step: i + 1, at: new Date(start.getTime() + i * interval * 60000), account: rotation.ready[i % rotation.ready.length],
  })) : [];
  const lastAt = new Date(start.getTime() + (repeat - 1) * interval * 60000);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    const errs: Record<string, string> = {};
    if (!urlList.length) errs.urls = "Paste at least one TikTok video link.";
    else if (urlList.some(u => !/^https:\/\/([a-z]+\.)?tiktok\.com\//i.test(u))) errs.urls = "Every line must be an https://…tiktok.com link.";
    if (!steps.length) errs.steps = "Pick at least one action.";
    if (!Number.isInteger(repeat) || repeat < 1 || repeat > 1000) errs.repeat = "Times must be 1–1000.";
    if (!Number.isInteger(interval) || interval < 0 || interval > 10080) errs.repeat = "Minutes must be 0–10080.";
    if (startLater && (!startAt || Number.isNaN(new Date(startAt).getTime()))) errs.start = "Pick a start time.";
    if (!rotation.ready.length) errs.accounts = "Select at least one logged-in account or group.";
    setErrors(errs);
    if (Object.keys(errs).length) return;
    setSaving(true);
    try {
      const r = await VideoLinks.campaign({
        video_urls: urlList, actions: steps, account_ids: rotation.ready.map(a => a.id).filter(id => accountIds.includes(id)),
        group_ids: groupIds, repeat_count: repeat, interval_minutes: interval,
        start_at: startLater ? new Date(startAt).toISOString() : undefined,
      });
      onNotice({ kind: "ok", text: "Scheduled " + r.created + " task(s) across " + r.accounts_used + " account(s)" + (r.skipped_accounts.length ? ". Skipped (needs login): " + r.skipped_accounts.join(", ") : "") });
      setUrls("");
      qc.invalidateQueries({ queryKey: ["video-link-tasks"] });
    } catch (err) {
      onNotice({ kind: "err", text: errorMessage(err) });
    }
    setSaving(false);
  };

  const err = (k: string) => errors[k] && <p className="mt-1.5 text-xs text-red-400">{errors[k]}</p>;

  return (
    <form onSubmit={submit} className="card space-y-5 xl:sticky xl:top-5">
      <div className="flex items-center gap-2">
        <Rocket size={16} className="text-brand-300" />
        <h2 className="font-bold text-slate-900">New campaign</h2>
      </div>
      <div>
        <label className="label" htmlFor="cf-urls">Video links <span className="normal-case tracking-normal text-slate-400">· one per line</span></label>
        <textarea id="cf-urls" rows={4} className="input font-mono text-xs" value={urls} onChange={e => setUrls(e.target.value)}
          placeholder={"https://www.tiktok.com/@creator/video/7312345678901234567\nhttps://vm.tiktok.com/ZMabc123/"} />
        {urlList.length > 0 && <p className="mt-1 text-xs text-slate-500">{urlList.length} link(s)</p>}
        {err("urls")}
      </div>
      <div>
        <div className="label">Actions</div>
        <div className="grid grid-cols-3 gap-2">
          {STEP_ORDER.map(s => {
            const { label, icon: Icon, hint } = STEP_META[s];
            const on = steps.includes(s);
            return (
              <button type="button" key={s} aria-pressed={on}
                onClick={() => setSteps(on ? steps.filter(x => x !== s) : STEP_ORDER.filter(x => x === s || steps.includes(x)))}
                className={clsx("rounded-lg border px-2 py-3 text-center transition-all",
                  on ? "border-brand-500 bg-brand-50 text-brand-300 shadow-glow" : "border-slate-200 bg-canvas text-slate-600 hover:border-slate-300")}>
                <Icon size={18} className="mx-auto" fill={on && s !== "copy" ? "currentColor" : "none"} />
                <div className="mt-1.5 text-xs font-bold">{label}</div>
                <div className="text-[10px] text-slate-500">{hint}</div>
              </button>
            );
          })}
        </div>
        {err("steps")}
      </div>
      <div>
        <div className="label">Repeat</div>
        <div className="flex flex-wrap items-center gap-2 text-sm text-slate-700">
          <Repeat size={14} className="text-slate-400" />
          <input type="number" min={1} max={1000} className="input w-20" value={repeat} onChange={e => setRepeat(Math.floor(Number(e.target.value)))} aria-label="Times" />
          <span>times, every</span>
          <input type="number" min={0} max={10080} className="input w-20" value={interval} onChange={e => setIntervalMin(Math.floor(Number(e.target.value)))} aria-label="Minutes" />
          <span>minutes</span>
        </div>
        <p className="mt-1.5 text-xs text-slate-500">Each run is done once, by the next account in line.</p>
        {err("repeat")}
      </div>
      <div>
        <div className="label">Start</div>
        <div className="seg">
          <button type="button" data-active={!startLater} onClick={() => setStartLater(false)}>Now</button>
          <button type="button" data-active={startLater} onClick={() => setStartLater(true)}>Later</button>
        </div>
        {startLater && <input type="datetime-local" className="input mt-2" value={startAt} onChange={e => setStartAt(e.target.value)} />}
        {err("start")}
      </div>
      <div>
        <div className="label">Accounts</div>
        <AccountPicker accounts={accounts} groups={groups} accountIds={accountIds} groupIds={groupIds} setAccountIds={setAccountIds} setGroupIds={setGroupIds} />
        <p className="mt-1.5 text-xs text-slate-500">
          {rotation.ready.length} account(s) will rotate{rotation.skipped.length ? " · " + rotation.skipped.length + " skipped (need login)" : ""}
        </p>
        {err("accounts")}
      </div>
      {preview.length > 0 && urlList.length > 0 && steps.length > 0 && (
        <div className="rounded-lg border border-slate-200 bg-canvas p-3">
          <div className="mb-2 text-xs font-semibold text-slate-700">
            {urlList.length * repeat} task(s) · {steps.map(s => STEP_META[s].label).join(" + ")} · ends {fmtTime(lastAt)}
          </div>
          <ol className="space-y-1">
            {preview.map(p => (
              <li key={p.step} className="flex items-center gap-2 text-xs">
                <span className="w-10 font-mono text-slate-400">#{p.step}</span>
                <span className="w-28 text-slate-600">{fmtTime(p.at)}</span>
                <span className="min-w-0 truncate font-semibold text-slate-800">@{p.account.username}</span>
              </li>
            ))}
            {repeat > preview.length && <li className="pl-12 text-xs text-slate-500">…and {repeat - preview.length} more per link</li>}
          </ol>
        </div>
      )}
      <button type="submit" className="btn-primary w-full" disabled={saving}>
        {saving && <Loader2 size={14} className="animate-spin" />}Schedule campaign
      </button>
    </form>
  );
}
