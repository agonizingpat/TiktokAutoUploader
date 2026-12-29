import type { Account as VpnAccount } from "../api/client";
import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { Trash2, RefreshCcw, LogIn, Download, Globe, ShieldCheck, MonitorPlay, Square, Plus } from "lucide-react";
import { Account, Accounts, Proxies, errorMessage } from "../api/client";
import ZipImport from "../components/ZipImport";
import LoginStatusChip, { isVerifying } from "../components/LoginStatusChip";

function ProxyCell({ account }: { account: Account }) {
  const qc = useQueryClient();
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState("");
  const [note, setNote] = useState<string | null>(null);

  const save = useMutation({
    mutationFn: (proxy: string) => Accounts.update(account.id, { proxy }),
    onSuccess: () => {
      setEditing(false);
      setNote(null);
      qc.invalidateQueries({ queryKey: ["accounts"] });
    },
    onError: e => setNote(errorMessage(e)),
  });
  const test = useMutation({
    mutationFn: () => Proxies.test({ account_id: account.id }),
    onSuccess: r => setNote(r.ok ? `TikTok will see ${r.ip}` : r.error ?? "proxy test failed"),
    onError: e => setNote(errorMessage(e)),
  });

  if (editing) {
    return (
      <div className="space-y-1">
        <div className="flex gap-1">
          <input
            className="input py-1 text-xs"
            placeholder="http://user:pass@host:port"
            value={value}
            onChange={e => setValue(e.target.value)}
            autoFocus
          />
          <button className="btn-primary px-2 py-1 text-xs" onClick={() => save.mutate(value)}>
            Save
          </button>
          <button className="btn-secondary px-2 py-1 text-xs" onClick={() => setEditing(false)}>
            Cancel
          </button>
        </div>
        <p className="text-xs text-slate-500">Leave empty and save to remove the proxy.</p>
        {note && <p className="text-xs text-red-600">{note}</p>}
      </div>
    );
  }

  return (
    <div>
      <div className="flex items-center gap-2">
        <span className="font-mono text-xs text-slate-600 truncate max-w-[16rem]" title={account.proxy ?? ""}>
          {account.proxy ?? "direct (no proxy)"}
        </span>
        <button
          className="text-xs text-brand-600"
          onClick={() => {
            setValue("");
            setNote(null);
            setEditing(true);
          }}
        >
          {account.proxy ? "Change" : "Add"}
        </button>
        <button className="text-xs text-slate-500" onClick={() => test.mutate()} disabled={test.isPending}>
          <Globe size={12} className="inline" /> {test.isPending ? "Testing…" : "Test"}
        </button>
      </div>
      {note && <p className="text-xs text-slate-500 mt-1">{note}</p>}
    </div>
  );
}

export default function AccountsPage() {
  const qc = useQueryClient();
  const { data, isLoading } = useQuery({ queryKey: ["accounts"], queryFn: Accounts.list,
    refetchInterval: q => (q.state.data ?? []).some(x => isVerifying(x) || x.vpn_status === "connecting") ? 3000 : 60000,
  });
  const { data: browserData } = useQuery({
    queryKey: ["browser-profiles"], queryFn: Accounts.browserProfiles, refetchInterval: 3000,
  });
  const [checkNote, setCheckNote] = useState<Record<number, string>>({});
  const [browserNote, setBrowserNote] = useState<Record<number, string>>({});
  const [platformTab, setPlatformTab] = useState<"tiktok" | "instagram">("tiktok");
  const shown = (data ?? []).filter(a => (a.platform ?? "tiktok") === platformTab);
  const [browserFallbackLink, setBrowserFallbackLink] = useState<Record<number, string>>({});
  const [importNote, setImportNote] = useState("");
  const [jsonText, setJsonText] = useState("");
  const [accountName, setAccountName] = useState("");
  const [profileName, setProfileName] = useState("");
  const fileInputRef = useRef<HTMLInputElement>(null);
  const jsonImportMut = useMutation({
    mutationFn: async (file: File) => {
      if (!file.name.toLowerCase().endsWith(".json")) {
        throw new Error("Please select a .json file.");
      }
      if (file.size > 5 * 1024 * 1024) {
        throw new Error("The JSON file is too large (maximum 5 MB).");
      }
      const payload: unknown = JSON.parse(await file.text());
      if (!payload || typeof payload !== "object") {
        throw new Error("The selected file must contain a JSON account object or cookie array.");
      }
      if (Array.isArray(payload) && !accountName.trim()) {
        throw new Error("Enter an account name before importing a cookie array.");
      }
      return Accounts.importJson(payload, Array.isArray(payload) ? accountName.trim() : undefined, file.name);
    },
    onSuccess: (account) => {
      setImportNote(`Successfully imported account: ${account.username}`);
      qc.invalidateQueries({ queryKey: ["account-groups"] });
      qc.invalidateQueries({ queryKey: ["accounts"] });
    },
    onError: (e) => setImportNote(`Import failed: ${errorMessage(e)}`),
  });

  const pasteImportMut = useMutation({
    mutationFn: (text: string) => {
      if (!text.trim()) throw new Error("Paste your account JSON first.");
      if (text.length > 5 * 1024 * 1024) {
        throw new Error("The JSON text is too large (maximum 5 MB).");
      }
      const payload: unknown = JSON.parse(text);
      if (!payload || typeof payload !== "object") {
        throw new Error("The pasted text must be a JSON account object or cookie array.");
      }
      if (Array.isArray(payload) && !accountName.trim()) {
        throw new Error("Enter an account name before importing a cookie array.");
      }
      return Accounts.importJson(payload, Array.isArray(payload) ? accountName.trim() : undefined);
    },
    onSuccess: (account) => {
      setImportNote(`Successfully imported account: ${account.username}`);
      qc.invalidateQueries({ queryKey: ["account-groups"] });
      setJsonText("");
      qc.invalidateQueries({ queryKey: ["accounts"] });
    },
    onError: (e) => {
      setImportNote(`Import failed: ${errorMessage(e)}`);
      setJsonText("");
    },
  });

  const importMut = useMutation({
    mutationFn: Accounts.importFromDisk,
    onSuccess: (imported) => {
      setImportNote(
        imported.length > 0
          ? `Successfully imported ${imported.length} account(s): ${imported.map(a => a.username).join(", ")}`
          : "No new accounts were imported. Any account files found may already be registered."
      );
      qc.invalidateQueries({ queryKey: ["accounts"] });
    },
    onError: (e) => {
      setImportNote(`Import failed: ${errorMessage(e)}`);
    },
  });

  const createProfileMut = useMutation({
    mutationFn: () => {
      const name = profileName.trim();
      if (!/^[A-Za-z0-9_.-]{1,128}$/.test(name) || name === "." || name === "..") {
        throw new Error("Use 1–128 letters, numbers, dots, underscores or hyphens.");
      }
      return Accounts.createBrowserProfile(name);
    },
    onSuccess: (account) => {
      setProfileName("");
      setImportNote(`Persistent browser profile created: ${account.username}. You can open it before logging into TikTok.`);
      qc.invalidateQueries({ queryKey: ["accounts"] });
    },
    onError: (e) => setImportNote(`Profile creation failed: ${errorMessage(e)}`),
  });

  const deleteMut = useMutation({
    mutationFn: (id: number) => Accounts.remove(id),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["accounts"] });
      qc.invalidateQueries({ queryKey: ["browser-profiles"] });
    },
  });

  const closeProfileMut = useMutation({
    mutationFn: (id: number) => Accounts.closeBrowserProfile(id),
    onSuccess: (_result, id) => {
      setBrowserNote(n => ({ ...n, [id]: "Browser is closing…" }));
      qc.invalidateQueries({ queryKey: ["browser-profiles"] });
    },
    onError: (e, id) => setBrowserNote(n => ({ ...n, [id]: errorMessage(e) })),
  });

  const openProfile = async (id: number, target: "local" | "vps" = "local") => {
    const openOn = () => (target === "vps" ? Accounts.openBrowserProfileVps(id) : Accounts.openBrowserProfile(id));
    // Open synchronously from the click so the browser does not block the tab.
    const popup = window.open("about:blank", "_blank");
    const say = (text: string) => {
      setBrowserNote(n => ({ ...n, [id]: text }));
      try {
        if (popup && !popup.closed) {
          popup.document.body.innerHTML = "";
          const p = popup.document.createElement("p");
          p.textContent = text;
          p.style.cssText = "font-family:system-ui,sans-serif;max-width:560px;margin:15vh auto;padding:0 24px;color:#0f172a;line-height:1.6";
          popup.document.body.appendChild(p);
        }
      } catch { /* popup may have navigated already */ }
    };
    say(target === "vps" ? "Opening on the VPS…" : "Starting visible Chromium…");
    let result: any = null;
    let lastErr: any = null;
    // Cold VPN workers take 30-60s to boot and browsers sometimes drop the
    // request meanwhile — retry transient failures instead of erroring once.
    for (let attempt = 0; attempt < 3 && !result; attempt++) {
      try {
        result = await openOn();
      } catch (e: any) {
        lastErr = e;
        const status = e?.response?.status;
        if (status === 409) {
          say("Previous browser session is still closing — retrying…");
          await new Promise(res => setTimeout(res, 5000));
          continue;
        }
        if (status && status < 500) break; // a real API error: show it, don't retry
        say(`Connection problem — retrying (${attempt + 1}/3)…`);
        await new Promise(res => setTimeout(res, 3000));
      }
    }
    try {
      if (!result) throw lastErr;
      if (popup) {
        popup.location.href = result.vnc_url;
        setBrowserFallbackLink(n => ({ ...n, [id]: "" }));
      } else {
        setBrowserFallbackLink(n => ({ ...n, [id]: result.vnc_url }));
        setBrowserNote(n => ({ ...n, [id]: "Popup blocked. Open the browser link below." }));
      }
      qc.invalidateQueries({ queryKey: ["browser-profiles"] });
    } catch (e) {
      const msg = errorMessage(e);
      if (popup && !popup.closed) showPopupError(popup, msg);
      setBrowserNote(n => ({ ...n, [id]: `Could not open profile: ${msg}` }));
    }
  };

  const activeProfiles = new Set(
    (browserData?.profiles ?? [])
      .filter(p => ["starting", "active", "stopping"].includes(p.status))
      .map(p => p.username),
  );

  useEffect(() => {
    const profiles = browserData?.profiles ?? [];
    setBrowserNote(prev => {
      let changed = false;
      const next = { ...prev };
      for (const acct of data ?? []) {
        const note = prev[acct.id];
        if (!note) continue;
        const matches = profiles.filter(p => p.username === acct.username);
        const live = matches.some(p => ["starting", "active", "stopping"].includes(p.status));
        const active = matches.some(p => p.status === "active");
        const failed = matches.find(p => p.status === "failed");
        if (note === "Starting visible Chromium…" && active) {
          next[acct.id] = "Browser is open";
          changed = true;
        } else if (note === "Starting visible Chromium…" && !live && failed) {
          next[acct.id] = failed.error || "Browser failed to start";
          changed = true;
        } else if (note === "Browser is open" && !live) {
          next[acct.id] = failed?.error || "Browser is not running — click Open Profile";
          changed = true;
        } else if (note === "Browser is closing…" && !live) {
          delete next[acct.id];
          changed = true;
        }
      }
      return changed ? next : prev;
    });
    setBrowserFallbackLink(prev => {
      let changed = false;
      const next = { ...prev };
      for (const acct of data ?? []) {
        if (prev[acct.id] && !profiles.some(p => p.username === acct.username && ["starting", "active", "stopping"].includes(p.status))) {
          delete next[acct.id];
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [browserData, data]);

  // Real check: opens the profile's own browser and asks TikTok who is logged in.
  const checkMut = useMutation({
    mutationFn: (id: number) => Accounts.verifyLogin(id),
    onSuccess: (r, id) => {
      setCheckNote(n => ({ ...n, [id]: r.queued ? "checking login in its browser…" : `status: ${r.login_status.replace(/_/g, " ")}` }));
      qc.invalidateQueries({ queryKey: ["accounts"] });
    },
    onError: (e, id) => setCheckNote(n => ({ ...n, [id]: errorMessage(e) })),
  });

  const [checkBatch, setCheckBatch] = useState<number[]>([]);
  const checkAllMut = useMutation({
    mutationFn: () => Accounts.verifyAll(),
    onSuccess: r => {
      setImportNote(`Checking ${r.queued} profile(s) in their own browsers, one at a time`
        + (r.no_session ? ` · ${r.no_session} have no saved session (manual login required)` : "")
        + (r.already_running ? ` · ${r.already_running} already being checked` : ""));
      setCheckBatch(r.account_ids ?? []);
      qc.invalidateQueries({ queryKey: ["accounts"] });
    },
    onError: e => setImportNote(errorMessage(e)),
  });

  const vpnCheckMut = useMutation({
    mutationFn: (id: number) => Accounts.vpnStatus(id),
    onSuccess: (r, id) => {
      setBrowserNote(n => ({ ...n, [id]: r.vpn_ip ? `VPN exit IP ${r.vpn_ip} (${r.vpn_status})` : (r.error || r.detail) }));
      qc.invalidateQueries({ queryKey: ["accounts"] });
    },
    onError: (e, id) => setBrowserNote(n => ({ ...n, [id]: errorMessage(e) })),
  });

  const backfillMut = useMutation({
    mutationFn: () => Accounts.vpnBackfill(),
    onSuccess: r => {
      setImportNote(`VPN for existing profiles: ${r.assigned.length} assigned`
        + (r.failed.length ? ` · ${r.failed.length} still without a VPN (see Activity for the reason)` : "")
        + ` · ${r.checked} checked`);
      qc.invalidateQueries({ queryKey: ["accounts"] });
    },
    onError: e => setImportNote(errorMessage(e)),
  });

  const newVpnMut = useMutation({
    mutationFn: (id: number) => Accounts.newUsaVpn(id),
    onSuccess: (_r, id) => {
      setBrowserNote(n => ({ ...n, [id]: "new USA Proton IP assigned — open the profile to use it" }));
      qc.invalidateQueries({ queryKey: ["accounts"] });
    },
    onError: (e, id) => setBrowserNote(n => ({ ...n, [id]: errorMessage(e) })),
  });

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h2 className="text-2xl font-semibold">Accounts</h2>
          <p className="text-sm text-slate-500 mt-1">
            TikTok accounts and persistent browser profiles. Profiles can be created before login. Each account uses its own proxy for
            login, signing and uploads.
          </p>
        </div>
        <div className="flex gap-2">
          <div className="mb-3">
            <label className="block text-sm font-medium mb-1">
              Account name (for cookie-array files)
            </label>
            <input
              className="input w-full"
              placeholder="Enter the TikTok account username"
              value={accountName}
              onChange={e => setAccountName(e.target.value)}
              autoComplete="off"
              disabled={jsonImportMut.isPending || pasteImportMut.isPending}
            />
          </div>

          <input
            ref={fileInputRef}
            type="file"
            accept=".json,application/json"
            className="hidden"
            onChange={e => {
              const file = e.target.files?.[0];
              if (file) jsonImportMut.mutate(file);
              e.currentTarget.value = "";
            }}
          />
          <button
            className="btn-secondary"
            onClick={() => fileInputRef.current?.click()}
            disabled={jsonImportMut.isPending}
          >
            <Download size={16} />
            {jsonImportMut.isPending ? "Importing…" : "Choose JSON file"}
          </button>
          <button
            className="btn-secondary"
            onClick={() => importMut.mutate()}
            disabled={importMut.isPending}
          >
            {importMut.isPending ? "Scanning…" : "Scan saved sessions"}
          </button>
          {checkBatch.length > 0 && <CheckProgress ids={checkBatch} accounts={data ?? []} />}
          <button className="btn-secondary" onClick={() => checkAllMut.mutate()} disabled={checkAllMut.isPending}>
            <ShieldCheck size={16} />
            {checkAllMut.isPending ? "Starting…" : "Check all logins"}
          </button>
          <button className="btn-secondary" onClick={() => backfillMut.mutate()} disabled={backfillMut.isPending}>
            <Globe size={16} />
            {backfillMut.isPending ? "Assigning…" : "Give all profiles a USA VPN"}
          </button>
          <Link to="/login" className="btn-primary">
            <LogIn size={16} />
            Add via browser
          </Link>
        </div>
      </div>

      <div className="card p-4 space-y-3">
        <div>
          <h3 className="font-semibold">Create persistent browser profile</h3>
          <p className="text-sm text-slate-500 mt-1">Create an independent Chromium profile with no TikTok login required. Browser data is kept when you close it.</p>
        </div>
        <div className="flex flex-wrap gap-2">
          <input
            className="input flex-1 min-w-56"
            placeholder="Profile name (e.g. creator01)"
            value={profileName}
            onChange={e => setProfileName(e.target.value)}
            autoComplete="off"
            maxLength={128}
          />
          <button
            className="btn-primary"
            onClick={() => createProfileMut.mutate()}
            disabled={createProfileMut.isPending || !profileName.trim()}
          >
            <Plus size={16} /> {createProfileMut.isPending ? "Creating…" : "Create profile"}
          </button>
        </div>
      </div>

      {importNote && (
        <div className="text-sm text-slate-600" role="status">
          {importNote}
        </div>
      )}

      <div className="card p-4 space-y-3">
        <div>
          <h3 className="font-semibold">Import TikTok accounts from ZIP or JSON</h3>
          <p className="text-sm text-slate-500 mt-1">One independent TikTok login session = one separate browser profile, named 1, 2, 3… Drop a ZIP, or a JSON file that's already extracted.</p>
        </div>
        <ZipImport />
      </div>

      <div className="card p-4 space-y-3">
        <div>
          <h3 className="font-semibold">Import account using JSON text</h3>
          <p className="text-sm text-slate-500 mt-1">
            Paste the complete account JSON below. The text is cleared after each import attempt.
          </p>
        </div>
        <input
          className="input w-full"
          placeholder="Account name (required for cookie arrays)"
          value={accountName}
          onChange={e => setAccountName(e.target.value)}
          autoComplete="off"
          disabled={pasteImportMut.isPending || jsonImportMut.isPending}
        />
        <textarea
          className="input w-full font-mono text-xs"
          rows={9}
          placeholder={'Paste account JSON here...'}
          value={jsonText}
          onChange={e => setJsonText(e.target.value)}
          spellCheck={false}
          autoComplete="off"
          disabled={pasteImportMut.isPending}
        />
        <div className="flex justify-end">
          <button
            className="btn-primary"
            onClick={() => pasteImportMut.mutate(jsonText)}
            disabled={pasteImportMut.isPending || !jsonText.trim()}
          >
            {pasteImportMut.isPending ? "Importing…" : "Import account"}
          </button>
        </div>
      </div>

      <div className="flex gap-1 border-b border-slate-200" role="tablist">
        {(["tiktok", "instagram"] as const).map(p => (
          <button key={p} role="tab" aria-selected={platformTab === p} onClick={() => setPlatformTab(p)}
            className={`px-4 py-2 text-sm font-medium border-b-2 -mb-px ${platformTab === p ? "border-brand-600 text-brand-700" : "border-transparent text-slate-500 hover:text-slate-700"}`}>
            {p === "tiktok" ? "TikTok" : "Instagram"} ({(data ?? []).filter(a => (a.platform ?? "tiktok") === p).length})
          </button>
        ))}
      </div>

      <div className="card p-0 overflow-x-auto">
        <table className="w-full text-sm">
          <thead className="bg-slate-50 text-xs uppercase tracking-wide text-slate-500">
            <tr>
              <th className="text-left p-3">Username</th>
              <th className="text-left p-3">Session</th>
              <th className="text-left p-3">Proxy</th>
              <th className="text-left p-3">Last used</th>
              <th className="p-3 text-right">Actions</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {isLoading && (
              <tr>
                <td className="p-4 text-slate-500" colSpan={5}>
                  Loading…
                </td>
              </tr>
            )}
            {!isLoading && data && shown.length === 0 && (
              <tr>
                <td className="p-6 text-center text-slate-500" colSpan={5}>
                  No {platformTab === "tiktok" ? "TikTok" : "Instagram"} profiles yet. Import a ZIP/JSON of cookies{platformTab === "tiktok" ? ' or use "Add via browser"' : ""}.
                </td>
              </tr>
            )}
            {shown.map(a => (
              <tr key={a.id} className="hover:bg-slate-50 align-top">
                <td className="p-3">
                  <ProfileName account={a} onSaved={() => qc.invalidateQueries({ queryKey: ["accounts"] })} />
                </td>
                <td className="p-3">
                  <LoginStatusChip account={a} />
                  {checkNote[a.id] && <div className="text-xs text-slate-500 mt-1">{checkNote[a.id]}</div>}
                </td>
                <td className="p-3">
                  <ProxyCell account={a} />
                  <VpnInfo account={a} onCheck={() => vpnCheckMut.mutate(a.id)} checking={vpnCheckMut.isPending && vpnCheckMut.variables === a.id} />
                </td>
                <td className="p-3 text-slate-500">
                  {a.last_used_at ? new Date(a.last_used_at).toLocaleString() : "—"}
                </td>
                <td className="p-3 text-right space-x-2 whitespace-nowrap">
                  <button
                    className="inline-flex items-center gap-1 text-slate-600 text-xs font-medium"
                    onClick={() => checkMut.mutate(a.id)}
                    disabled={checkMut.isPending && checkMut.variables === a.id}
                  >
                    <ShieldCheck size={14} /> {checkMut.isPending && checkMut.variables === a.id ? "Checking…" : "Check login"}
                  </button>
                  <button
                    className="inline-flex items-center gap-1 text-slate-600 text-xs font-medium"
                    onClick={() => newVpnMut.mutate(a.id)}
                    disabled={newVpnMut.isPending && newVpnMut.variables === a.id}
                    title="Create a fresh USA Proton WireGuard config for this profile"
                  >
                    <Globe size={14} /> {newVpnMut.isPending && newVpnMut.variables === a.id ? "Getting IP…" : "New USA IP"}
                  </button>
                  {(a.platform ?? "tiktok") === "tiktok" && <Link
                    to={`/login?username=${encodeURIComponent(a.username)}`}
                    className="inline-flex items-center gap-1 text-brand-600 text-xs font-medium"
                  >
                    <RefreshCcw size={14} /> Re-login
                  </Link>}
                  {activeProfiles.has(a.username) ? (
                    <button
                      className="inline-flex items-center gap-1 text-slate-700 text-xs font-medium"
                      onClick={() => closeProfileMut.mutate(a.id)}
                      disabled={closeProfileMut.isPending && closeProfileMut.variables === a.id}
                    >
                      <Square size={13} /> {closeProfileMut.isPending && closeProfileMut.variables === a.id ? "Closing…" : "Close Profile"}
                    </button>
                  ) : (
                    <>
                      <button
                        className="inline-flex items-center gap-1 text-brand-600 text-xs font-medium"
                        onClick={() => openProfile(a.id, "local")}
                        title="Open this profile's browser on this machine"
                      >
                        <MonitorPlay size={14} /> Open here
                      </button>
                      <button
                        className="inline-flex items-center gap-1 text-brand-600 text-xs font-medium"
                        onClick={() => openProfile(a.id, "vps")}
                        title="Open this profile's browser on the VPS AutoTok deployment"
                      >
                        <Globe size={14} /> Open on VPS
                      </button>
                    </>
                  )}
                  <button
                    className="inline-flex items-center gap-1 text-red-600 text-xs font-medium"
                    onClick={() => {
                      if (window.confirm(`Delete AutoTok account '${a.username}'? Its saved cookie session will also be deleted.`)) deleteMut.mutate(a.id);
                    }}
                  >
                    <Trash2 size={14} /> Delete
                  </button>
                  {browserNote[a.id] && <div className="text-xs text-slate-500 mt-2">{browserNote[a.id]}</div>}
                  {browserData?.profiles.find(p => p.username === a.username)?.error && (
                    <div className="text-xs text-red-600 mt-1">{browserData.profiles.find(p => p.username === a.username)?.error}</div>
                  )}
                  {browserFallbackLink[a.id] && <a className="text-xs text-brand-600 underline" href={browserFallbackLink[a.id]} target="_blank" rel="noreferrer">Open virtual desktop</a>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}


function VpnInfo({ account, onCheck, checking }: { account: VpnAccount; onCheck: () => void; checking: boolean }) {
  if (!account.vpn_config_id) {
    return <div className="text-xs text-amber-700 mt-1">No Proton VPN assigned — would use the machine's own IP</div>;
  }
  return (
    <div className="text-xs mt-1 space-y-0.5">
      <div className="text-slate-600">
        {account.vpn_status === "connecting"
          ? <span className="text-sky-700">VPN connecting… (can take up to ~90s)</span>
          : <>VPN {account.vpn_status || "not started"}</>}
        {account.vpn_ip && account.vpn_status !== "connecting" && <> · exit IP <span className="font-mono">{account.vpn_ip}</span></>}
        {account.vpn_checked_at && <span className={ageMinutes(account.vpn_checked_at) > 5 ? "text-amber-700" : "text-slate-400"}> · checked {timeAgo(account.vpn_checked_at)}{ageMinutes(account.vpn_checked_at) > 5 ? " (may be stale)" : ""}</span>}{" "}
        <button className="text-brand-600 font-medium" onClick={onCheck} disabled={checking}>{checking ? "checking…" : "check IP"}</button>
      </div>
      {account.vpn_error && account.vpn_status !== "connecting" && <div className="text-red-600">{account.vpn_error}</div>}
    </div>
  );
}

// Server times are UTC; SQLite returns them without a zone suffix.
function ageMinutes(iso: string) {
  const t = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : iso + "Z").getTime();
  return Math.max(0, (Date.now() - t) / 60000);
}

function timeAgo(iso: string) {
  const m = Math.floor(ageMinutes(iso));
  if (m < 1) return "just now";
  if (m < 60) return m + " min ago";
  return Math.floor(m / 60) + " h ago";
}

function CheckProgress({ ids, accounts }: { ids: number[]; accounts: VpnAccount[] }) {
  const rows = accounts.filter(a => ids.includes(a.id));
  const done = rows.filter(a => !isVerifying(a)).length;
  const current = rows.find(a => a.login_status === "verifying");
  if (!rows.length) return null;
  return (
    <span className="text-sm text-slate-600 self-center">
      {done < rows.length
        ? <>Checking logins: {done} of {rows.length} done{current ? <> · now <b>{current.username}</b></> : null}</>
        : <>Login check finished: {rows.length} of {rows.length}</>}
    </span>
  );
}

// Keep the popup open and explain the failure instead of flashing it closed.
// Built with textContent so a server message can never inject markup.
function showPopupError(popup: Window, message: string) {
  try {
    const d = popup.document;
    d.title = "Profile could not open";
    d.body.innerHTML = "";
    d.body.style.cssText = "font-family:system-ui,sans-serif;max-width:560px;margin:15vh auto;padding:0 24px;color:#0f172a";
    const h = d.createElement("h1");
    h.textContent = "This browser profile could not open";
    h.style.fontSize = "20px";
    const p = d.createElement("p");
    p.textContent = message;
    p.style.cssText = "color:#b91c1c;white-space:pre-wrap;line-height:1.5";
    const b = d.createElement("button");
    b.textContent = "Close this tab";
    b.style.cssText = "padding:8px 16px;border-radius:8px;border:1px solid #cbd5e1;background:#fff;cursor:pointer";
    b.onclick = () => popup.close();
    d.body.append(h, p, b);
  } catch {
    // The popup already navigated elsewhere; leave it alone.
  }
}

function ProfileName({ account, onSaved }: { account: VpnAccount; onSaved: () => void }) {
  const [editing, setEditing] = useState(false);
  const [name, setName] = useState(account.display_name ?? "");
  const [surname, setSurname] = useState(account.surname ?? "");
  const [err, setErr] = useState("");
  const label = account.display_name || account.login_identity || `Profile ${account.username}`;
  const save = async () => {
    try {
      await Accounts.update(account.id, { display_name: name.trim(), surname: surname.trim() });
      setEditing(false); setErr(""); onSaved();
    } catch (e) { setErr(errorMessage(e)); }
  };
  if (editing) {
    return (
      <div className="space-y-1">
        <input className="input text-xs w-40" value={name} onChange={e => setName(e.target.value)} placeholder="Username" aria-label="Username" />
        <input className="input text-xs w-40" value={surname} onChange={e => setSurname(e.target.value)} placeholder="Surname / tag" aria-label="Surname" />
        <div className="space-x-2 text-xs">
          <button className="text-brand-600 font-medium" onClick={save}>Save</button>
          <button className="text-slate-500" onClick={() => setEditing(false)}>Cancel</button>
        </div>
        {err && <div className="text-xs text-red-600">{err}</div>}
      </div>
    );
  }
  return (
    <div>
      <div className="font-medium">{label}{account.surname ? <span className="text-slate-500 font-normal"> · {account.surname}</span> : null}</div>
      <div className="text-xs text-slate-400">
        profile #{account.username}{" "}
        <button className="text-brand-600" onClick={() => { setName(account.display_name ?? ""); setSurname(account.surname ?? ""); setEditing(true); }}>edit</button>
      </div>
    </div>
  );
}
