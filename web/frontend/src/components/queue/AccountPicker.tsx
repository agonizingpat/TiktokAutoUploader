import { useState } from "react";
import { Search, Folder } from "lucide-react";
import type { Account } from "../../api/client";
import type { AccountGroup } from "../../api/groups";
import { Pill } from "../ui";

export default function AccountPicker({ accounts, groups, accountIds, groupIds, setAccountIds, setGroupIds }: {
  accounts: Account[]; groups: AccountGroup[];
  accountIds: number[]; groupIds: number[];
  setAccountIds: (ids: number[]) => void; setGroupIds: (ids: number[]) => void;
}) {
  const [tab, setTab] = useState<"groups" | "accounts">(groups.length ? "groups" : "accounts");
  const [q, setQ] = useState("");
  const toggle = (list: number[], id: number) => (list.includes(id) ? list.filter(x => x !== id) : [...list, id]);
  const shown = accounts.filter(a => (a.platform ?? "tiktok") === "tiktok").filter(a => !q || (a.username + " " + (a.display_name ?? "")).toLowerCase().includes(q.toLowerCase()));
  const readyShown = shown.filter(a => a.has_valid_session).map(a => a.id);

  return (
    <div className="rounded-lg border border-slate-200 bg-canvas">
      <div className="flex items-center justify-between gap-2 border-b border-slate-200 px-2 py-2">
        <div className="seg">
          <button type="button" data-active={tab === "groups"} onClick={() => setTab("groups")}>Groups{groupIds.length ? " · " + groupIds.length : ""}</button>
          <button type="button" data-active={tab === "accounts"} onClick={() => setTab("accounts")}>Accounts{accountIds.length ? " · " + accountIds.length : ""}</button>
        </div>
        {tab === "accounts" && (
          <button type="button" className="text-xs font-semibold text-brand-300 hover:underline"
            onClick={() => setAccountIds(readyShown.every(id => accountIds.includes(id)) ? accountIds.filter(id => !readyShown.includes(id)) : [...new Set([...accountIds, ...readyShown])])}>
            {readyShown.length > 0 && readyShown.every(id => accountIds.includes(id)) ? "Clear" : "Select all ready"}
          </button>
        )}
      </div>
      {tab === "accounts" && (
        <div className="relative border-b border-slate-200">
          <Search size={13} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-slate-400" />
          <input className="w-full bg-transparent py-2 pl-8 pr-3 text-sm text-slate-900 outline-none placeholder:text-slate-400" placeholder="Search accounts" value={q} onChange={e => setQ(e.target.value)} />
        </div>
      )}
      <div className="max-h-56 overflow-y-auto p-1.5">
        {tab === "groups" && groups.length === 0 && <p className="px-2 py-4 text-center text-xs text-slate-500">No groups yet. Create them on the Profiles page.</p>}
        {tab === "groups" && groups.map(g => (
          <label key={g.id} className="flex cursor-pointer items-center gap-2.5 rounded-md px-2 py-1.5 text-sm hover:bg-slate-100">
            <input type="checkbox" checked={groupIds.includes(g.id)} onChange={() => setGroupIds(toggle(groupIds, g.id))} />
            <Folder size={14} style={{ color: g.color }} />
            <span className="flex-1 text-slate-800">{g.name}</span>
            <span className="text-xs text-slate-500">{g.account_count} accounts</span>
          </label>
        ))}
        {tab === "accounts" && shown.map(a => (
          <label key={a.id} className={"flex items-center gap-2.5 rounded-md px-2 py-1.5 text-sm " + (a.has_valid_session ? "cursor-pointer hover:bg-slate-100" : "opacity-50")}>
            <input type="checkbox" disabled={!a.has_valid_session} checked={accountIds.includes(a.id)} onChange={() => setAccountIds(toggle(accountIds, a.id))} />
            <span className="min-w-0 flex-1 truncate text-slate-800">{a.display_name || a.username} <span className="text-slate-500">@{a.username}</span></span>
            {!a.has_valid_session && <Pill tone="amber">Needs login</Pill>}
          </label>
        ))}
      </div>
    </div>
  );
}
