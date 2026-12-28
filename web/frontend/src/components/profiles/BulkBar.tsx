import { Play, Square, ShieldCheck, FolderPlus, FolderMinus, Link2, Trash2, X } from "lucide-react";
import type { AccountGroup } from "../../api/groups";

export type BulkOp = "start" | "stop" | "check" | "delete" | "queue" | "addGroup" | "removeGroup";

export default function BulkBar({ count, groups, inGroup, onRun, onClear }: {
  count: number; groups: AccountGroup[]; inGroup: boolean;
  onRun: (op: BulkOp, groupId?: number) => void; onClear: () => void;
}) {
  return (
    <div className="flex flex-wrap items-center gap-1.5 border-b border-brand-500/30 bg-brand-50/70 px-4 py-2">
      <span className="mr-2 text-xs font-bold text-brand-300">{count} selected</span>
      <button className="btn-primary btn-sm" onClick={() => onRun("start")}><Play size={12} fill="currentColor" />Start</button>
      <button className="btn-secondary btn-sm" onClick={() => onRun("stop")}><Square size={11} fill="currentColor" />Stop</button>
      <button className="btn-secondary btn-sm" onClick={() => onRun("check")}><ShieldCheck size={13} />Check session</button>
      <label className="btn-secondary btn-sm relative cursor-pointer">
        <FolderPlus size={13} />Add to group
        <select className="absolute inset-0 cursor-pointer opacity-0" value="" onChange={e => e.target.value && onRun("addGroup", Number(e.target.value))}>
          <option value="">Choose group</option>
          {groups.map(g => <option key={g.id} value={g.id}>{g.name}</option>)}
        </select>
      </label>
      {inGroup && <button className="btn-secondary btn-sm" onClick={() => onRun("removeGroup")}><FolderMinus size={13} />Remove from group</button>}
      <button className="btn-secondary btn-sm" onClick={() => onRun("queue")}><Link2 size={13} />Queue video action</button>
      <button className="btn-sm btn text-red-300 hover:bg-red-500/10" onClick={() => onRun("delete")}><Trash2 size={13} />Delete</button>
      <button className="icon-btn ml-auto h-7 w-7" onClick={onClear} title="Clear selection"><X size={14} /></button>
    </div>
  );
}
