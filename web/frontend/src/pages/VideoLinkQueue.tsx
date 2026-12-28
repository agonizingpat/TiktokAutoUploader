import { useCallback, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { CalendarClock, Loader2, CheckCircle2, XCircle } from "lucide-react";
import { VideoLinks } from "../api/groups";
import CampaignForm from "../components/queue/CampaignForm";
import CampaignList from "../components/queue/CampaignList";
import { Notice, type NoticeState } from "../components/ui";

export default function VideoLinkQueuePage() {
  const [params] = useSearchParams();
  const preselected = useMemo(
    () => (params.get("accounts") ?? "").split(",").map(Number).filter(n => Number.isInteger(n) && n > 0),
    [params],
  );
  const tasksQ = useQuery({ queryKey: ["video-link-tasks"], queryFn: VideoLinks.list, refetchInterval: 10000 });
  const [notice, setNotice] = useState<NoticeState>(null);
  const closeNotice = useCallback(() => setNotice(null), []);
  const tasks = tasksQ.data ?? [];
  const count = (s: string) => tasks.filter(t => t.status === s).length;
  const stats = [
    { label: "Scheduled", value: count("scheduled"), icon: CalendarClock, color: "text-blue-400" },
    { label: "Running", value: count("running"), icon: Loader2, color: "text-brand-300" },
    { label: "Succeeded", value: count("succeeded"), icon: CheckCircle2, color: "text-emerald-400" },
    { label: "Failed", value: count("failed"), icon: XCircle, color: "text-red-400" },
  ];

  return (
    <div className="mx-auto max-w-[1400px] space-y-5">
      <header>
        <h1 className="text-xl font-extrabold tracking-tight text-slate-900">Video actions</h1>
        <p className="text-sm text-slate-500">Like, save or copy the share link of TikTok videos, repeated on a schedule and rotated across your profiles.</p>
      </header>
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        {stats.map(({ label, value, icon: Icon, color }) => (
          <div key={label} className="flex items-center gap-3 rounded-xl border border-slate-200 bg-panel px-4 py-3">
            <Icon size={18} className={color} />
            <div><div className="text-xl font-extrabold text-slate-900">{value}</div><div className="text-[11px] font-semibold uppercase tracking-wider text-slate-500">{label}</div></div>
          </div>
        ))}
      </div>
      <div className="grid items-start gap-5 xl:grid-cols-[minmax(0,460px)_minmax(0,1fr)]">
        <CampaignForm preselected={preselected} onNotice={setNotice} />
        <CampaignList tasks={tasks} loading={tasksQ.isPending} onNotice={setNotice} />
      </div>
      <Notice notice={notice} onClose={closeNotice} />
    </div>
  );
}
