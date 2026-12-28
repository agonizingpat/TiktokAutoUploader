import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Folder, FolderPlus, Layers, Pencil, Trash2, Inbox } from "lucide-react";
import clsx from "clsx";
import { Groups, type AccountGroup } from "../../api/groups";
import { GROUP_COLORS } from "../ui";

export type GroupFilter = "all" | "ungrouped" | number;

function GroupForm({ initial, onSave, onCancel }: { initial?: AccountGroup; onSave: (name: string, color: string) => void; onCancel: () => void }) {
  const [name, setName] = useState(initial?.name ?? "");
  const [color, setColor] = useState(initial?.color ?? GROUP_COLORS[0]);
  return (
    <form className="space-y-2 rounded-lg border border-slate-200 bg-canvas p-2.5" onSubmit={e => { e.preventDefault(); if (name.trim()) onSave(name.trim(), color); }}>
      <input autoFocus className="input py-1.5" placeholder="Group name" value={name} maxLength={80} onChange={e => setName(e.target.value)} />
      <div className="flex flex-wrap gap-1.5">
        {GROUP_COLORS.map(c => (
          <button type="button" key={c} onClick={() => setColor(c)} aria-label={"Color " + c}
            className={clsx("h-5 w-5 rounded-full ring-offset-2 ring-offset-canvas", color === c && "ring-2 ring-slate-700")} style={{ background: c }} />
        ))}
      </div>
      <div className="flex gap-1.5">
        <button type="submit" className="btn-primary btn-sm flex-1" disabled={!name.trim()}>Save</button>
        <button type="button" className="btn-ghost btn-sm" onClick={onCancel}>Cancel</button>
      </div>
    </form>
  );
}

export default function GroupsPanel({ groups, total, ungrouped, active, onSelect, onError }: {
  groups: AccountGroup[]; total: number; ungrouped: number; active: GroupFilter;
  onSelect: (g: GroupFilter) => void; onError: (e: unknown) => void;
}) {
  const qc = useQueryClient();
  const [adding, setAdding] = useState(false);
  const [editId, setEditId] = useState<number | null>(null);
  const done = () => qc.invalidateQueries({ queryKey: ["account-groups"] });

  const create = (name: string, color: string) => Groups.create({ name, color }).then(g => { setAdding(false); onSelect(g.id); done(); }).catch(onError);
  const update = (id: number, name: string, color: string) => Groups.update(id, { name, color }).then(() => { setEditId(null); done(); }).catch(onError);
  const remove = (g: AccountGroup) => {
    if (!window.confirm('Delete group "' + g.name + '"? Profiles stay; only the group is removed.')) return;
    Groups.remove(g.id).then(() => { if (active === g.id) onSelect("all"); done(); }).catch(onError);
  };

  const row = (key: GroupFilter, label: string, count: number, icon: JSX.Element) => (
    <button key={String(key)} onClick={() => onSelect(key)} className={clsx(
      "flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2 text-[13px] font-semibold transition-colors",
      active === key ? "bg-brand-50 text-brand-300" : "text-slate-600 hover:bg-slate-100 hover:text-slate-900")}>
      {icon}<span className="min-w-0 flex-1 truncate text-left">{label}</span><span className="text-xs text-slate-400">{count}</span>
    </button>
  );

  return (
    <aside className="hidden w-60 shrink-0 flex-col border-r border-slate-200 bg-canvas/40 md:flex">
      <div className="flex items-center justify-between px-4 pb-2 pt-4">
        <span className="text-[10px] font-bold uppercase tracking-widest text-slate-400">Folders</span>
        <button className="icon-btn h-7 w-7" onClick={() => setAdding(true)} title="New group"><FolderPlus size={15} /></button>
      </div>
      <div className="flex-1 space-y-0.5 overflow-y-auto px-2.5 pb-4">
        {row("all", "All profiles", total, <Layers size={15} />)}
        {row("ungrouped", "Ungrouped", ungrouped, <Inbox size={15} />)}
        <div className="my-2 border-t border-slate-200" />
        {groups.map(g => editId === g.id ? (
          <GroupForm key={g.id} initial={g} onSave={(n, c) => update(g.id, n, c)} onCancel={() => setEditId(null)} />
        ) : (
          <div key={g.id} className="group relative">
            {row(g.id, g.name, g.account_count, <Folder size={15} style={{ color: g.color }} fill={g.color} fillOpacity={0.25} />)}
            <div className="absolute right-1.5 top-1/2 hidden -translate-y-1/2 gap-0.5 rounded-md bg-raised group-hover:flex">
              <button className="icon-btn h-6 w-6" onClick={() => setEditId(g.id)} title="Rename"><Pencil size={12} /></button>
              <button className="icon-btn h-6 w-6 hover:text-red-400" onClick={() => remove(g)} title="Delete"><Trash2 size={12} /></button>
            </div>
          </div>
        ))}
        {adding ? <GroupForm onSave={create} onCancel={() => setAdding(false)} /> : groups.length === 0 && (
          <button onClick={() => setAdding(true)} className="w-full rounded-lg border border-dashed border-slate-300 px-3 py-4 text-xs text-slate-500 hover:border-brand-500 hover:text-brand-300">
            Create a group to run many accounts at once
          </button>
        )}
      </div>
    </aside>
  );
}
