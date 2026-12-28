import { useState, type FormEvent } from "react";
import { Loader2 } from "lucide-react";
import { Accounts, errorMessage } from "../../api/client";
import { Groups, type AccountGroup } from "../../api/groups";
import { Modal, type NoticeState } from "../ui";

export default function NewProfileModal({ groups, onClose, onNotice, onCreated }: {
  groups: AccountGroup[]; onClose: () => void; onNotice: (n: NoticeState) => void; onCreated: () => void;
}) {
  const [username, setUsername] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [groupIds, setGroupIds] = useState<number[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const clean = username.trim().replace(/^@/, "");

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (!/^[A-Za-z0-9._-]{1,128}$/.test(clean)) { setError("Use letters, numbers, dots, dashes or underscores."); return; }
    setSaving(true);
    setError(null);
    try {
      const acct = await Accounts.createBrowserProfile(clean, displayName.trim() || undefined);
      for (const gid of groupIds) await Groups.members(gid, [acct.id], "add");
      onNotice({ kind: "ok", text: "Profile @" + acct.username + " created. Start it to log in to TikTok." });
      onCreated();
      onClose();
    } catch (err) {
      setError(errorMessage(err));
    }
    setSaving(false);
  };

  return (
    <Modal title="New browser profile" onClose={onClose}>
      <form onSubmit={submit} className="space-y-4">
        <div>
          <label className="label" htmlFor="np-user">Username</label>
          <input id="np-user" autoFocus className="input" value={username} onChange={e => setUsername(e.target.value)} placeholder="creator_account" />
          {error && <p className="mt-1.5 text-xs text-red-400">{error}</p>}
        </div>
        <div>
          <label className="label" htmlFor="np-name">Profile name (optional)</label>
          <input id="np-name" className="input" value={displayName} onChange={e => setDisplayName(e.target.value)} placeholder="Main account" />
        </div>
        {groups.length > 0 && (
          <div>
            <div className="label">Add to groups</div>
            <div className="flex flex-wrap gap-1.5">
              {groups.map(g => {
                const on = groupIds.includes(g.id);
                return (
                  <button type="button" key={g.id} onClick={() => setGroupIds(on ? groupIds.filter(x => x !== g.id) : [...groupIds, g.id])}
                    className={"inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-semibold " + (on ? "border-brand-500 bg-brand-50 text-brand-300" : "border-slate-200 text-slate-600 hover:border-slate-300")}>
                    <span className="h-2 w-2 rounded-full" style={{ background: g.color }} />{g.name}
                  </button>
                );
              })}
            </div>
          </div>
        )}
        <div className="flex justify-end gap-2 pt-1">
          <button type="button" className="btn-ghost" onClick={onClose}>Cancel</button>
          <button type="submit" className="btn-primary" disabled={saving || !clean}>{saving && <Loader2 size={14} className="animate-spin" />}Create profile</button>
        </div>
      </form>
    </Modal>
  );
}
