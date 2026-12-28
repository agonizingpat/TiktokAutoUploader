import { useCallback, useMemo, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus, Search, FolderInput, RefreshCw } from "lucide-react";
import { Accounts, errorMessage, type Account } from "../api/client";
import { Groups, type AccountGroup } from "../api/groups";
import GroupsPanel, { type GroupFilter } from "../components/profiles/GroupsPanel";
import ProfilesTable from "../components/profiles/ProfilesTable";
import BulkBar, { type BulkOp } from "../components/profiles/BulkBar";
import ProfileDrawer from "../components/profiles/ProfileDrawer";
import NewProfileModal from "../components/profiles/NewProfileModal";
import { Notice, type NoticeState } from "../components/ui";

type StatusFilter = "all" | "running" | "ready" | "login";
const STATUS_TABS: [StatusFilter, string][] = [["all", "All"], ["running", "Running"], ["ready", "Ready"], ["login", "Needs login"]];

export const isRunning = (status: string | undefined) => status === "active" || status === "starting";

export default function ProfilesPage() {
  const qc = useQueryClient();
  const navigate = useNavigate();
  const accountsQ = useQuery({ queryKey: ["accounts"], queryFn: Accounts.list });
  const groupsQ = useQuery({ queryKey: ["account-groups"], queryFn: Groups.list });
  const browsersQ = useQuery({ queryKey: ["browser-profiles"], queryFn: Accounts.browserProfiles, refetchInterval: 5000 });
  const [group, setGroup] = useState<GroupFilter>("all");
  const [status, setStatus] = useState<StatusFilter>("all");
  const [search, setSearch] = useState("");
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [pending, setPending] = useState<Set<number>>(new Set());
  const [editingId, setEditingId] = useState<number | null>(null);
  const [creating, setCreating] = useState(false);
  const [notice, setNotice] = useState<NoticeState>(null);
  const closeNotice = useCallback(() => setNotice(null), []);

  const accounts = accountsQ.data ?? [];
  const groups = groupsQ.data ?? [];
  const browserStatus = useMemo(() => {
    const m = new Map<string, string>();
    for (const p of browsersQ.data?.profiles ?? []) m.set(p.username, p.status);
    return m;
  }, [browsersQ.data]);
  const groupsByAccount = useMemo(() => {
    const m = new Map<number, AccountGroup[]>();
    for (const g of groups) for (const id of g.account_ids) m.set(id, [...(m.get(id) ?? []), g]);
    return m;
  }, [groups]);

  const visible = useMemo(() => {
    const q = search.trim().toLowerCase();
    const inGroup = typeof group === "number" ? new Set(groups.find(g => g.id === group)?.account_ids ?? []) : null;
    return accounts.filter(a => {
      if (group === "ungrouped" && groupsByAccount.has(a.id)) return false;
      if (inGroup && !inGroup.has(a.id)) return false;
      if (status === "running" && !isRunning(browserStatus.get(a.username))) return false;
      if (status === "ready" && !a.has_valid_session) return false;
      if (status === "login" && a.has_valid_session) return false;
      return !q || [a.username, a.display_name ?? "", a.proxy ?? ""].some(v => v.toLowerCase().includes(q));
    });
  }, [accounts, groups, group, status, search, groupsByAccount, browserStatus]);

  const refresh = () => {
    for (const key of ["accounts", "account-groups", "browser-profiles"]) qc.invalidateQueries({ queryKey: [key] });
  };
  const fail = (e: unknown) => setNotice({ kind: "err", text: errorMessage(e) });
  const mark = (ids: number[], on: boolean) => setPending(prev => {
    const next = new Set(prev);
    ids.forEach(id => (on ? next.add(id) : next.delete(id)));
    return next;
  });

  const openViewer = async (a: Account) => {
    const win = window.open("about:blank", "_blank");
    mark([a.id], true);
    try {
      const r = await Accounts.openBrowserProfile(a.id);
      if (win) win.location.href = r.vnc_url; else window.open(r.vnc_url, "_blank");
    } catch (e) { win?.close(); fail(e); }
    mark([a.id], false);
    qc.invalidateQueries({ queryKey: ["browser-profiles"] });
  };
  const stop = async (a: Account) => {
    mark([a.id], true);
    try { await Accounts.closeBrowserProfile(a.id); } catch (e) { fail(e); }
    mark([a.id], false);
    qc.invalidateQueries({ queryKey: ["browser-profiles"] });
  };

  const runBulk = async (op: BulkOp, groupId?: number) => {
    const ids = [...selected];
    if (op === "queue") return navigate("/video-links?accounts=" + ids.join(","));
    if (op === "delete" && !window.confirm("Delete " + ids.length + " profile(s)? This removes their saved sessions.")) return;
    try {
      if (op === "addGroup" && groupId) { await Groups.members(groupId, ids, "add"); setNotice({ kind: "ok", text: "Added " + ids.length + " profile(s) to the group" }); }
      else if (op === "removeGroup" && typeof group === "number") { await Groups.members(group, ids, "remove"); setNotice({ kind: "ok", text: "Removed from group" }); }
      else {
        mark(ids, true);
        let failed = 0;
        for (const id of ids) {
          try {
            if (op === "start") await Accounts.openBrowserProfile(id);
            else if (op === "stop") await Accounts.closeBrowserProfile(id);
            else if (op === "check") await Accounts.check(id);
            else if (op === "delete") await Accounts.remove(id);
          } catch { failed++; }
        }
        mark(ids, false);
        setNotice(failed ? { kind: "err", text: failed + " of " + ids.length + " failed" } : { kind: "ok", text: "Done for " + ids.length + " profile(s)" });
        if (op === "delete") setSelected(new Set());
      }
    } catch (e) { fail(e); }
    refresh();
  };

  const editing = accounts.find(a => a.id === editingId) ?? null;

  return (
    <div className="flex h-[calc(100vh-1.5rem)] overflow-hidden rounded-xl border border-slate-200 bg-panel sm:h-[calc(100vh-2.5rem)]">
      <GroupsPanel groups={groups} total={accounts.length} ungrouped={accounts.filter(a => !groupsByAccount.has(a.id)).length}
        active={group} onSelect={g => { setGroup(g); setSelected(new Set()); }} onError={fail} />
      <section className="flex min-w-0 flex-1 flex-col">
        <header className="flex flex-wrap items-center gap-2 border-b border-slate-200 px-4 py-3">
          <div className="mr-auto min-w-0">
            <h1 className="text-lg font-extrabold tracking-tight text-slate-900">Profiles</h1>
            <p className="text-xs text-slate-500">{accounts.length} browser profiles · {[...browserStatus.values()].filter(isRunning).length} running</p>
          </div>
          <select className="input w-auto md:hidden" value={String(group)} onChange={e => setGroup(e.target.value === "all" || e.target.value === "ungrouped" ? e.target.value : Number(e.target.value))}>
            <option value="all">All profiles</option>
            <option value="ungrouped">Ungrouped</option>
            {groups.map(g => <option key={g.id} value={g.id}>{g.name}</option>)}
          </select>
          <button className="icon-btn" onClick={refresh} title="Refresh"><RefreshCw size={16} className={accountsQ.isFetching ? "animate-spin" : ""} /></button>
          <Link to="/accounts" className="btn-secondary btn-sm"><FolderInput size={14} />Import</Link>
          <button className="btn-primary btn-sm" onClick={() => setCreating(true)}><Plus size={14} />New profile</button>
        </header>
        <div className="flex flex-wrap items-center gap-2 border-b border-slate-200 px-4 py-2.5">
          <div className="relative min-w-0 flex-1 sm:max-w-xs">
            <Search size={14} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-slate-400" />
            <input className="input py-1.5 pl-8" placeholder="Search name, username, proxy" value={search} onChange={e => setSearch(e.target.value)} />
          </div>
          <div className="seg">
            {STATUS_TABS.map(([key, label]) => <button key={key} data-active={status === key} onClick={() => setStatus(key)}>{label}</button>)}
          </div>
        </div>
        {selected.size > 0 && (
          <BulkBar count={selected.size} groups={groups} inGroup={typeof group === "number"} onRun={runBulk} onClear={() => setSelected(new Set())} />
        )}
        <ProfilesTable rows={visible} loading={accountsQ.isPending} error={accountsQ.error ? errorMessage(accountsQ.error) : null}
          selected={selected} setSelected={setSelected} pending={pending} browserStatus={browserStatus} groupsByAccount={groupsByAccount}
          onOpen={openViewer} onStop={stop} onEdit={a => setEditingId(a.id)} />
      </section>
      {editing && <ProfileDrawer account={editing} groups={groups} running={isRunning(browserStatus.get(editing.username))}
        onClose={() => setEditingId(null)} onNotice={setNotice} onChanged={refresh} />}
      {creating && <NewProfileModal groups={groups} onClose={() => setCreating(false)} onNotice={setNotice} onCreated={refresh} />}
      <Notice notice={notice} onClose={closeNotice} />
    </div>
  );
}
