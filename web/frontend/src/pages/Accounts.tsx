import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { Trash2, RefreshCcw, LogIn, Download, Globe, ShieldCheck, MonitorPlay, Square, Plus, Upload } from "lucide-react";
import { Account, Accounts, Proxies, errorMessage, type ZipImportPreview, type ZipImportResult } from "../api/client";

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
  const { data, isLoading } = useQuery({ queryKey: ["accounts"], queryFn: Accounts.list });
  const { data: browserData } = useQuery({
    queryKey: ["browser-profiles"], queryFn: Accounts.browserProfiles, refetchInterval: 3000,
  });
  const [checkNote, setCheckNote] = useState<Record<number, string>>({});
  const [browserNote, setBrowserNote] = useState<Record<number, string>>({});
  const [browserFallbackLink, setBrowserFallbackLink] = useState<Record<number, string>>({});
  const [importNote, setImportNote] = useState("");
  const [jsonText, setJsonText] = useState("");
  const [accountName, setAccountName] = useState("");
  const [profileName, setProfileName] = useState("");
  const fileInputRef = useRef<HTMLInputElement>(null);
  const zipInputRef = useRef<HTMLInputElement>(null);
  const [zipFile, setZipFile] = useState<File | null>(null);
  const [zipPreview, setZipPreview] = useState<ZipImportPreview | null>(null);
  const [zipResult, setZipResult] = useState<ZipImportResult | null>(null);
  const [zipDragging, setZipDragging] = useState(false);

  const previewZipMut = useMutation({
    mutationFn: (file: File) => Accounts.importZipPreview(file),
    onSuccess: (preview) => {
      setZipPreview(preview);
      setZipResult(null);
      setImportNote(`ZIP scan found ${preview.report.independent_session_candidates} usable session candidate(s). Review the preview before importing.`);
    },
    onError: (e) => {
      setZipPreview(null);
      setImportNote(`ZIP scan failed: ${errorMessage(e)}`);
    },
  });

  const commitZipMut = useMutation({
    mutationFn: () => {
      if (!zipFile) throw new Error("Select a ZIP file first.");
      return Accounts.importZipCommit(zipFile);
    },
    onSuccess: (result) => {
      setZipResult(result);
      setZipPreview(null);
      setZipFile(null);
      if (zipInputRef.current) zipInputRef.current.value = "";
      qc.invalidateQueries({ queryKey: ["accounts"] });
      setImportNote(`ZIP import finished: ${result.imported_count} account(s) imported, ${result.failed_count} failed.`);
    },
    onError: (e) => setImportNote(`ZIP import failed: ${errorMessage(e)}`),
  });

  const selectZipFile = (file: File | null | undefined) => {
    if (!file) return;
    if (!file.name.toLowerCase().endsWith(".zip")) {
      setImportNote("Please select a .zip file.");
      return;
    }
    if (file.size > 25 * 1024 * 1024) {
      setImportNote("The ZIP file is too large (maximum 25 MB).");
      return;
    }
    setZipFile(file);
    setZipResult(null);
    setZipPreview(null);
    previewZipMut.mutate(file);
  };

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
      return Accounts.importJson(payload, Array.isArray(payload) ? accountName.trim() : undefined);
    },
    onSuccess: (account) => {
      setImportNote(`Successfully imported account: ${account.username}`);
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

  const openProfile = async (id: number) => {
    // Open synchronously from the click so the browser does not block the tab.
    const popup = window.open("about:blank", "_blank");
    setBrowserNote(n => ({ ...n, [id]: "Starting visible Chromium…" }));
    try {
      const result = await Accounts.openBrowserProfile(id);
      if (popup) {
        popup.location.href = result.vnc_url;
        setBrowserFallbackLink(n => ({ ...n, [id]: "" }));
      } else {
        setBrowserFallbackLink(n => ({ ...n, [id]: result.vnc_url }));
        setBrowserNote(n => ({ ...n, [id]: "Popup blocked. Open the browser link below." }));
      }
      qc.invalidateQueries({ queryKey: ["browser-profiles"] });
    } catch (e) {
      popup?.close();
      setBrowserNote(n => ({ ...n, [id]: errorMessage(e) }));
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

  const checkMut = useMutation({
    mutationFn: (id: number) => Accounts.check(id),
    onSuccess: (r, id) => {
      setCheckNote(n => ({ ...n, [id]: r.valid ? "session OK" : "session rejected" }));
      qc.invalidateQueries({ queryKey: ["accounts"] });
    },
    onError: (e, id) => setCheckNote(n => ({ ...n, [id]: errorMessage(e) })),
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

      <div
        className={`card p-4 space-y-3 border ${zipDragging ? "border-brand-500 bg-brand-50/40" : "border-slate-200"}`}
        onDragOver={e => { e.preventDefault(); setZipDragging(true); }}
        onDragLeave={() => setZipDragging(false)}
        onDrop={e => { e.preventDefault(); setZipDragging(false); selectZipFile(e.dataTransfer.files?.[0]); }}
      >
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h3 className="font-semibold">Import ZIP of TikTok cookies</h3>
            <p className="text-sm text-slate-500 mt-1">Select or drop one ZIP containing exported TikTok cookie JSON files. AutoTok scans it, shows a preview, then creates numbered accounts after you confirm.</p>
          </div>
          <input
            ref={zipInputRef}
            type="file"
            accept=".zip,application/zip"
            className="hidden"
            onChange={e => { selectZipFile(e.target.files?.[0]); e.currentTarget.value = ""; }}
          />
          <button
            className="btn-secondary"
            onClick={() => zipInputRef.current?.click()}
            disabled={previewZipMut.isPending || commitZipMut.isPending}
          >
            <Upload size={16} />
            {previewZipMut.isPending ? "Scanning…" : "Choose ZIP"}
          </button>
        </div>
        <div className="rounded-md border border-dashed border-slate-300 px-3 py-4 text-center text-sm text-slate-500">
          {zipDragging ? "Drop the ZIP here" : "Drag and drop a .zip file here, or use Choose ZIP"}
        </div>
        {zipFile && <div className="text-xs text-slate-500">Selected: {zipFile.name} ({Math.ceil(zipFile.size / 1024)} KB)</div>}
        {zipPreview && (
          <div className="space-y-2 text-sm">
            <div className="grid grid-cols-2 md:grid-cols-4 gap-2 text-xs">
              <div className="rounded bg-slate-50 p-2"><div className="text-slate-500">JSON files</div><div className="font-semibold">{zipPreview.report.json_files_found}</div></div>
              <div className="rounded bg-slate-50 p-2"><div className="text-slate-500">Usable sessions</div><div className="font-semibold">{zipPreview.report.independent_session_candidates}</div></div>
              <div className="rounded bg-slate-50 p-2"><div className="text-slate-500">Duplicate sessions</div><div className="font-semibold">{zipPreview.report.duplicate_sessions}</div></div>
              <div className="rounded bg-slate-50 p-2"><div className="text-slate-500">Ignored/rejected</div><div className="font-semibold">{zipPreview.report.files_ignored.length + zipPreview.report.errors.length}</div></div>
            </div>
            {zipPreview.report.candidates.length > 0 && (
              <div className="rounded-md border border-slate-200 p-3">
                <div className="font-medium mb-2">Accounts to create</div>
                <div className="space-y-1">
                  {zipPreview.report.candidates.map((c, i) => (
                    <div key={`${c.source_file}-${c.source_index}`} className="flex justify-between gap-3 text-xs">
                      <span className="truncate">
                        {c.source_file}
                        {c.session_expired && <span className="ml-2 rounded bg-amber-100 px-1.5 py-0.5 text-amber-800">expired session</span>}
                      </span>
                      <span className="font-mono">{zipPreview.proposed_names[i] ?? "?"}</span>
                    </div>
                  ))}
                </div>
              </div>
            )}
            {(zipPreview.report.errors.length > 0 || zipPreview.report.files_ignored.length > 0) && (
              <div className="rounded-md bg-amber-50 p-3 text-xs text-amber-800 space-y-1">
                {zipPreview.report.errors.slice(0, 8).map((e, i) => <div key={i}>{e}</div>)}
                {zipPreview.report.errors.length > 8 && <div>…and {zipPreview.report.errors.length - 8} more issue(s)</div>}
                {zipPreview.report.files_ignored.slice(0, 5).map((f, i) => <div key={`i${i}`}>Ignored: {f}</div>)}
              </div>
            )}
            <div className="flex justify-end gap-2">
              <button className="btn-secondary" onClick={() => { setZipPreview(null); setZipFile(null); if (zipInputRef.current) zipInputRef.current.value = ""; }} disabled={commitZipMut.isPending}>Cancel</button>
              <button className="btn-primary" onClick={() => commitZipMut.mutate()} disabled={commitZipMut.isPending || zipPreview.report.independent_session_candidates === 0}>
                {commitZipMut.isPending ? "Importing…" : `Import ${zipPreview.report.independent_session_candidates} account(s)`}
              </button>
            </div>
          </div>
        )}
        {zipResult && (
          <div className="rounded-md border border-slate-200 p-3 text-sm space-y-2">
            <div className="font-medium">Import result: {zipResult.imported_count} created, {zipResult.failed_count} failed</div>
            <div className="space-y-1 text-xs">
              {zipResult.results.map((r, i) => (
                <div key={i} className="flex justify-between gap-3">
                  <span className="truncate">{r.source_file} → {r.username}</span>
                  <span className={r.status === "imported" ? "text-emerald-700" : "text-rose-700"}>{r.status}{r.error ? `: ${r.error}` : ""}</span>
                </div>
              ))}
            </div>
            <div className="text-xs text-slate-500">Imported sessions are saved but still require login verification before use.</div>
          </div>
        )}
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
            {!isLoading && data && data.length === 0 && (
              <tr>
                <td className="p-6 text-center text-slate-500" colSpan={5}>
                  No accounts yet. Choose a JSON file or use "Add via browser".
                </td>
              </tr>
            )}
            {data?.map(a => (
              <tr key={a.id} className="hover:bg-slate-50 align-top">
                <td className="p-3">
                  <div className="font-medium">{a.username}</div>
                  {a.display_name && <div className="text-xs text-slate-500">{a.display_name}</div>}
                </td>
                <td className="p-3">
                  <span
                    className={
                      "chip " +
                      (a.has_valid_session
                        ? "bg-emerald-100 text-emerald-700"
                        : "bg-amber-100 text-amber-700")
                    }
                  >
                    {a.has_valid_session ? "valid" : "needs re-login"}
                  </span>
                  {checkNote[a.id] && <div className="text-xs text-slate-500 mt-1">{checkNote[a.id]}</div>}
                </td>
                <td className="p-3">
                  <ProxyCell account={a} />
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
                    <ShieldCheck size={14} /> Check
                  </button>
                  <Link
                    to={`/login?username=${encodeURIComponent(a.username)}`}
                    className="inline-flex items-center gap-1 text-brand-600 text-xs font-medium"
                  >
                    <RefreshCcw size={14} /> Re-login
                  </Link>
                  {activeProfiles.has(a.username) ? (
                    <button
                      className="inline-flex items-center gap-1 text-slate-700 text-xs font-medium"
                      onClick={() => closeProfileMut.mutate(a.id)}
                      disabled={closeProfileMut.isPending && closeProfileMut.variables === a.id}
                    >
                      <Square size={13} /> {closeProfileMut.isPending && closeProfileMut.variables === a.id ? "Closing…" : "Close Profile"}
                    </button>
                  ) : (
                    <button
                      className="inline-flex items-center gap-1 text-brand-600 text-xs font-medium"
                      onClick={() => openProfile(a.id)}
                    >
                      <MonitorPlay size={14} /> Open Profile
                    </button>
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
