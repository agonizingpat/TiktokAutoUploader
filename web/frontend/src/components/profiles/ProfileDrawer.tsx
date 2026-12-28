import { useState } from "react";
import { X, ShieldCheck, Globe, Trash2, Loader2 } from "lucide-react";
import { Accounts, Proxies, errorMessage, type Account } from "../../api/client";
import { Groups, type AccountGroup } from "../../api/groups";
import { Avatar, Pill, fmtTime, timeAgo, type NoticeState } from "../ui";

export default function ProfileDrawer({ account, groups, running, onClose, onNotice, onChanged }: {
  account: Account; groups: AccountGroup[]; running: boolean;
  onClose: () => void; onNotice: (n: NoticeState) => void; onChanged: () => void;
}) {
  const [name, setName] = useState(account.display_name ?? "");
  const [proxy, setProxy] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const err = (e: unknown) => onNotice({ kind: "err", text: errorMessage(e) });

  const run = async (key: string, fn: () => Promise<void>) => {
    setBusy(key);
    try { await fn(); } catch (e) { err(e); }
    setBusy(null);
  };
  const save = () => run("save", async () => {
    const patch: { display_name?: string; proxy?: string } = {};
    if (name !== (account.display_name ?? "")) patch.display_name = name;
    if (proxy.trim()) patch.proxy = proxy.trim();
    await Accounts.update(account.id, patch);
    setProxy("");
    onNotice({ kind: "ok", text: "Profile saved" });
    onChanged();
  });
  const clearProxy = () => run("clear", async () => { await Accounts.update(account.id, { proxy: "" }); onNotice({ kind: "ok", text: "Proxy removed; profile uses a direct connection" }); onChanged(); });
  const test = () => run("test", async () => {
    const r = await Proxies.test(proxy.trim() ? { proxy: proxy.trim() } : { account_id: account.id });
    onNotice(r.ok ? { kind: "ok", text: "Proxy works · exit IP " + (r.ip ?? "unknown") } : { kind: "err", text: "Proxy failed: " + (r.error ?? "unknown error") });
  });
  const check = () => run("check", async () => {
    const r = await Accounts.check(account.id);
    onNotice(r.valid ? { kind: "ok", text: "Session is valid" } : { kind: "err", text: "Session expired. Log this profile in again." });
    onChanged();
  });
  const toggleGroup = (g: AccountGroup) => run("g" + g.id, async () => {
    await Groups.members(g.id, [account.id], g.account_ids.includes(account.id) ? "remove" : "add");
    onChanged();
  });
  const remove = () => {
    if (!window.confirm("Delete @" + account.username + "? Its saved session is removed.")) return;
    run("delete", async () => { await Accounts.remove(account.id); onNotice({ kind: "ok", text: "Profile deleted" }); onChanged(); onClose(); });
  };

  return (
    <div className="fixed inset-0 z-40 flex justify-end bg-black/50" onMouseDown={onClose}>
      <aside className="flex h-full w-full max-w-md flex-col border-l border-slate-200 bg-panel shadow-2xl" onMouseDown={e => e.stopPropagation()}>
        <div className="flex items-center gap-3 border-b border-slate-200 px-5 py-4">
          <Avatar name={account.display_name || account.username} />
          <div className="min-w-0 flex-1">
            <div className="truncate font-bold text-slate-900">{account.display_name || account.username}</div>
            <div className="text-xs text-slate-500">@{account.username} · ID {account.id}</div>
          </div>
          <button className="icon-btn" onClick={onClose} aria-label="Close"><X size={16} /></button>
        </div>
        <div className="flex-1 space-y-6 overflow-y-auto px-5 py-5">
          <div className="flex flex-wrap items-center gap-2">
            {running ? <Pill tone="violet" dot>Browser running</Pill> : <Pill tone="gray">Browser stopped</Pill>}
            {account.has_valid_session ? <Pill tone="green" dot>Session valid</Pill> : <Pill tone="amber" dot>Needs login</Pill>}
            <button className="btn-ghost btn-sm ml-auto" onClick={check} disabled={!!busy}>
              {busy === "check" ? <Loader2 size={13} className="animate-spin" /> : <ShieldCheck size={13} />}Check session
            </button>
          </div>
          <section>
            <label className="label" htmlFor="pd-name">Profile name</label>
            <input id="pd-name" className="input" value={name} maxLength={128} onChange={e => setName(e.target.value)} placeholder={account.username} />
          </section>
          <section>
            <label className="label" htmlFor="pd-proxy">Proxy</label>
            <div className="mb-2 flex items-center gap-2 rounded-lg border border-slate-200 bg-canvas px-3 py-2 font-mono text-xs text-slate-600">
              <Globe size={13} className="text-slate-400" /><span className="min-w-0 flex-1 truncate">{account.proxy || "Direct connection"}</span>
              {account.proxy && <button className="text-[11px] font-sans font-semibold text-red-300 hover:underline" onClick={clearProxy} disabled={!!busy}>Remove</button>}
            </div>
            <input id="pd-proxy" className="input font-mono text-xs" value={proxy} onChange={e => setProxy(e.target.value)} placeholder="New proxy: http://user:pass@host:port" />
            <button className="btn-secondary btn-sm mt-2" onClick={test} disabled={!!busy}>
              {busy === "test" && <Loader2 size={13} className="animate-spin" />}Test {proxy.trim() ? "new" : "current"} proxy
            </button>
          </section>
          <section>
            <div className="label">Groups</div>
            {groups.length === 0 && <p className="text-xs text-slate-500">No groups yet. Create one from the Folders panel.</p>}
            <div className="space-y-1">
              {groups.map(g => (
                <label key={g.id} className="flex cursor-pointer items-center gap-2.5 rounded-lg px-2 py-1.5 text-sm hover:bg-slate-100">
                  <input type="checkbox" checked={g.account_ids.includes(account.id)} disabled={busy === "g" + g.id} onChange={() => toggleGroup(g)} />
                  <span className="h-2 w-2 rounded-full" style={{ background: g.color }} />
                  <span className="flex-1 text-slate-800">{g.name}</span>
                  <span className="text-xs text-slate-400">{g.account_count}</span>
                </label>
              ))}
            </div>
          </section>
          <dl className="grid grid-cols-2 gap-3 rounded-lg border border-slate-200 bg-canvas p-3 text-xs">
            <div><dt className="text-slate-500">Created</dt><dd className="text-slate-800">{fmtTime(account.created_at)}</dd></div>
            <div><dt className="text-slate-500">Last used</dt><dd className="text-slate-800">{timeAgo(account.last_used_at)}</dd></div>
          </dl>
        </div>
        <div className="flex items-center gap-2 border-t border-slate-200 px-5 py-3">
          <button className="btn-ghost btn-sm text-red-300" onClick={remove} disabled={!!busy}><Trash2 size={13} />Delete</button>
          <button className="btn-secondary btn-sm ml-auto" onClick={onClose}>Close</button>
          <button className="btn-primary btn-sm" onClick={save} disabled={!!busy || (name === (account.display_name ?? "") && !proxy.trim())}>
            {busy === "save" && <Loader2 size={13} className="animate-spin" />}Save changes
          </button>
        </div>
      </aside>
    </div>
  );
}
