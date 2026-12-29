import { Dispatch, SetStateAction } from "react";
import { Play, Square, Pencil, Globe, Loader2, MonitorPlay } from "lucide-react";
import type { Account } from "../../api/client";
import type { AccountGroup } from "../../api/groups";
import { Avatar, Pill, timeAgo } from "../ui";

type Props = {
  rows: Account[]; loading: boolean; error: string | null;
  selected: Set<number>; setSelected: Dispatch<SetStateAction<Set<number>>>; pending: Set<number>;
  browserStatus: Map<string, string>; groupsByAccount: Map<number, AccountGroup[]>;
  onOpen: (a: Account) => void; onStop: (a: Account) => void; onEdit: (a: Account) => void;
};

function StatusCell({ account, status }: { account: Account; status?: string }) {
  if (status === "active") return <Pill tone="violet" dot>Running</Pill>;
  if (status === "starting") return <Pill tone="blue" dot>Starting</Pill>;
  if (status === "stopping") return <Pill tone="gray" dot>Stopping</Pill>;
  if (status === "failed") return <Pill tone="red" dot>Browser error</Pill>;
  return account.has_valid_session ? <Pill tone="green" dot>Ready</Pill> : <Pill tone="amber" dot>Needs login</Pill>;
}

export default function ProfilesTable(p: Props) {
  const allSelected = p.rows.length > 0 && p.rows.every(r => p.selected.has(r.id));
  const toggleAll = () => p.setSelected(allSelected ? new Set() : new Set(p.rows.map(r => r.id)));
  const toggle = (id: number) => p.setSelected(prev => { const n = new Set(prev); n.has(id) ? n.delete(id) : n.add(id); return n; });

  if (p.error) return <div className="p-6 text-sm text-red-400">{p.error}</div>;
  return (
    <div className="min-h-0 flex-1 overflow-auto">
      <table className="w-full min-w-[820px] text-sm">
        <thead>
          <tr>
            <th className="th w-10"><input type="checkbox" checked={allSelected} onChange={toggleAll} aria-label="Select all" /></th>
            <th className="th">Profile</th><th className="th">Status</th><th className="th">Groups</th>
            <th className="th">Proxy</th><th className="th">Last used</th><th className="th text-right">Browser</th>
          </tr>
        </thead>
        <tbody>
          {p.loading && Array.from({ length: 6 }).map((_, i) => (
            <tr key={i}><td className="td" colSpan={7}><div className="h-8 animate-pulse rounded-md bg-slate-100" /></td></tr>
          ))}
          {!p.loading && p.rows.length === 0 && (
            <tr><td colSpan={7} className="px-4 py-16 text-center text-sm text-slate-500">No profiles match. Create one or change the filters.</td></tr>
          )}
          {p.rows.map(a => {
            const status = p.browserStatus.get(a.username);
            const running = status === "active" || status === "starting";
            const busy = p.pending.has(a.id);
            const groups = p.groupsByAccount.get(a.id) ?? [];
            return (
              <tr key={a.id} className={p.selected.has(a.id) ? "bg-brand-50/60" : "hover:bg-slate-50"}>
                <td className="td"><input type="checkbox" checked={p.selected.has(a.id)} onChange={() => toggle(a.id)} aria-label={"Select " + a.username} /></td>
                <td className="td">
                  <button className="flex min-w-0 items-center gap-2.5 text-left" onClick={() => p.onEdit(a)}>
                    <Avatar name={a.display_name || a.username} />
                    <span className="min-w-0">
                      <span className="block truncate font-semibold text-slate-900">{a.display_name || a.login_identity || `Profile ${a.username}`}{a.surname ? <span className="font-normal text-slate-500"> · {a.surname}</span> : null}</span>
                      <span className="block truncate text-xs text-slate-500">{a.platform === "instagram" ? "Instagram" : "TikTok"} · profile #{a.username}</span>
                    </span>
                  </button>
                </td>
                <td className="td"><StatusCell account={a} status={status} /></td>
                <td className="td">
                  <div className="flex max-w-[180px] flex-wrap gap-1">
                    {groups.length === 0 && <span className="text-xs text-slate-400">—</span>}
                    {groups.slice(0, 3).map(g => (
                      <span key={g.id} className="inline-flex items-center gap-1 rounded-md bg-slate-100 px-1.5 py-0.5 text-[11px] font-medium text-slate-700">
                        <span className="h-1.5 w-1.5 rounded-full" style={{ background: g.color }} />{g.name}
                      </span>
                    ))}
                    {groups.length > 3 && <span className="text-[11px] text-slate-500">+{groups.length - 3}</span>}
                  </div>
                </td>
                <td className="td">
                  <span className="inline-flex max-w-[200px] items-center gap-1.5 truncate font-mono text-xs text-slate-600">
                    <Globe size={12} className="shrink-0 text-slate-400" />{a.proxy || "Direct"}
                  </span>
                </td>
                <td className="td text-xs text-slate-500">{timeAgo(a.last_used_at)}</td>
                <td className="td">
                  <div className="flex items-center justify-end gap-1.5">
                    {running ? (
                      <>
                        <button className="btn-secondary btn-sm" disabled={busy} onClick={() => p.onOpen(a)}><MonitorPlay size={13} />View</button>
                        <button className="btn-sm btn border border-red-500/30 bg-red-500/10 text-red-300 hover:bg-red-500/20" disabled={busy} onClick={() => p.onStop(a)}>
                          {busy ? <Loader2 size={13} className="animate-spin" /> : <Square size={12} fill="currentColor" />}Stop
                        </button>
                      </>
                    ) : (
                      <button className="btn-primary btn-sm min-w-[78px]" disabled={busy} onClick={() => p.onOpen(a)}>
                        {busy ? <Loader2 size={13} className="animate-spin" /> : <Play size={12} fill="currentColor" />}Start
                      </button>
                    )}
                    <button className="icon-btn" onClick={() => p.onEdit(a)} title="Edit profile"><Pencil size={14} /></button>
                  </div>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
