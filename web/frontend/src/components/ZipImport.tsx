import { useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { FileArchive, RotateCcw } from "lucide-react";
import { Accounts, errorMessage, type ZipImportPreview, type ZipImportResult } from "../api/client";
import LoginStatusChip, { isVerifying } from "./LoginStatusChip";

const MAX = 25 * 1024 * 1024;

function Stat({ label, value }: { label: string; value: number | string | undefined }) {
  return <div className="rounded-md bg-slate-100 p-2"><div className="text-[11px] text-slate-500">{label}</div><div className="font-semibold text-slate-900">{value ?? "—"}</div></div>;
}

export default function ZipImport({ onDone }: { onDone?: () => void }) {
  const qc = useQueryClient();
  const input = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const [drag, setDrag] = useState(false);
  const [note, setNote] = useState("");
  const [preview, setPreview] = useState<ZipImportPreview | null>(null);
  const [result, setResult] = useState<ZipImportResult | null>(null);
  const [groupName, setGroupName] = useState("");
  const [surname, setSurname] = useState("");
  const [platform, setPlatform] = useState<"auto" | "tiktok" | "instagram">("auto");

  const scan = useMutation({
    mutationFn: (f: File) => Accounts.importZipPreview(f),
    onSuccess: p => { setPreview(p); setNote(""); },
    onError: e => { setPreview(null); setNote(errorMessage(e)); },
  });
  const commit = useMutation({
    mutationFn: () => Accounts.importZipCommit(file!, { group_name: groupName.trim(), surname: surname.trim(), platform }),
    onSuccess: r => { setResult(r); setPreview(null); qc.invalidateQueries({ queryKey: ["accounts"] }); qc.invalidateQueries({ queryKey: ["account-groups"] }); },
    onError: e => setNote(errorMessage(e)),
  });
  const createdIds = new Set((result?.results ?? []).map(r => r.account_id).filter(Boolean) as number[]);
  const accounts = useQuery({
    queryKey: ["accounts"], queryFn: Accounts.list, enabled: createdIds.size > 0,
    refetchInterval: q => (q.state.data ?? []).some(a => createdIds.has(a.id) && isVerifying(a)) ? 3000 : false,
  });
  const verify = useMutation({ mutationFn: (id: number) => Accounts.verifyLogin(id), onSuccess: () => qc.invalidateQueries({ queryKey: ["accounts"] }) });

  const pick = (f?: File | null) => {
    if (!f) return;
    if (!groupName.trim()) return setNote("Enter a group name first — the imported profiles go into that group.");
    if (!/\.(zip|json)$/i.test(f.name)) return setNote("Please choose a .zip or .json file.");
    if (f.size > MAX) return setNote("The ZIP is too large (maximum 25 MB).");
    setFile(f); setResult(null); setPreview(null); setNote(""); scan.mutate(f);
  };
  const reset = () => { setFile(null); setPreview(null); setResult(null); setNote(""); };
  const rep = preview?.report;
  const toCreate = rep?.candidates.filter(c => !c.already_imported_as) ?? [];

  return (
    <div className="space-y-3 text-sm">
      <div className="grid gap-2 sm:grid-cols-3">
        <label className="text-xs text-slate-600">Group name <span className="text-red-600">*</span>
          <input className="input mt-1 w-full" value={groupName} onChange={e => setGroupName(e.target.value)} placeholder="e.g. Batch March" maxLength={80} />
        </label>
        <label className="text-xs text-slate-600">Surname / tag (optional)
          <input className="input mt-1 w-full" value={surname} onChange={e => setSurname(e.target.value)} placeholder="shown on every profile" maxLength={80} />
        </label>
        <label className="text-xs text-slate-600">Platform
          <select className="input mt-1 w-full" value={platform} onChange={e => setPlatform(e.target.value as "auto" | "tiktok" | "instagram")}>
            <option value="auto">Detect per login (TikTok + Instagram)</option>
            <option value="tiktok">Only TikTok</option>
            <option value="instagram">Only Instagram</option>
          </select>
        </label>
      </div>
      <div
        className={`rounded-lg border-2 border-dashed px-4 py-6 text-center transition ${drag ? "border-brand-500 bg-brand-500/10" : "border-slate-300"}`}
        onDragOver={e => { e.preventDefault(); setDrag(true); }} onDragLeave={() => setDrag(false)}
        onDrop={e => { e.preventDefault(); setDrag(false); pick(e.dataTransfer.files?.[0]); }}
      >
        <FileArchive className="mx-auto mb-2 text-slate-400" size={28} />
        <div className="text-slate-700">{scan.isPending ? "Inspecting file…" : drag ? "Drop the file here" : "Drag a ZIP or a JSON file of TikTok cookie exports here"}</div>
        <button className="btn-secondary mt-3" disabled={scan.isPending || commit.isPending} onClick={() => input.current?.click()}>Choose ZIP or JSON</button>
        <input ref={input} type="file" accept=".zip,application/zip,.json,application/json" className="hidden" onChange={e => { pick(e.target.files?.[0]); e.currentTarget.value = ""; }} />
        {file && <div className="mt-2 text-xs text-slate-500">{file.name} · {Math.ceil(file.size / 1024)} KB</div>}
      </div>
      {note && <div className="rounded-md bg-red-500/10 p-2 text-xs text-red-700" role="alert">{note}</div>}

      {rep && (
        <div className="space-y-3">
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            <Stat label="JSON files" value={rep.json_files_found} />
            <Stat label="Cookie records" value={rep.cookie_records_found} />
            <Stat label="TikTok cookies" value={rep.tiktok_cookie_records} />
            <Stat label="Websites" value={rep.domain_count} />
            <Stat label="Independent sessions" value={rep.independent_session_candidates} />
            <Stat label="sessionid cookies" value={rep.sessionid_cookie_records} />
            <Stat label="Ambiguous / expired" value={(rep.rejected ?? []).filter(r => r.reason === "ambiguous" || r.reason === "expired").length} />
            <Stat label="Duplicates" value={rep.duplicate_sessions} />
          </div>
          {(rep.multi_sids_user_ids ?? 0) > rep.independent_session_candidates && (
            <div className="rounded-md bg-sky-500/10 p-3 text-xs text-sky-800">
              The cookies mention {rep.multi_sids_user_ids} TikTok account ids (in <span className="font-mono">multi_sids</span>), but only {rep.independent_session_candidates} independent login session{rep.independent_session_candidates === 1 ? "" : "s"} exist. An account id is not a login: each profile needs its own session cookie, so only {rep.independent_session_candidates} profile{rep.independent_session_candidates === 1 ? " is" : "s are"} proposed.
            </div>
          )}
          {rep.candidates.length > 0 && (
            <div className="rounded-md border border-slate-200">
              <div className="border-b border-slate-200 px-3 py-2 font-medium">Profiles to create</div>
              {rep.candidates.map(c => (
                <div key={`${c.source_file}-${c.source_index}-${c.sub_index ?? 0}`} className="flex flex-wrap items-start justify-between gap-2 border-b border-slate-100 px-3 py-2 last:border-0">
                  <div className="min-w-0">
                    <div className="truncate text-xs text-slate-700">{c.source_file}{c.sub_index ? ` · account ${c.sub_index + 1}` : ""}{c.account_hint ? ` · ${c.account_hint}` : ""} · {c.platform === "instagram" ? "Instagram" : "TikTok"}</div>
                    {c.skip_reason && <div className="text-[11px] text-slate-500">Skipped: {c.skip_reason}</div>}
                    <div className="text-[11px] text-slate-500">{c.tiktok_cookie_count} TikTok cookies{c.expected_uid_hint ? ` · user id ${c.expected_uid_hint}` : " · user id unknown"}</div>
                    {c.warnings?.map((w, i) => <div key={i} className="text-[11px] text-amber-700">{w}</div>)}
                  </div>
                  {c.already_imported_as
                    ? <span className="chip bg-slate-200 text-slate-700">Already profile {c.already_imported_as}</span>
                    : <span className="chip bg-brand-500/15 font-mono text-brand-700">Profile {c.proposed_name}</span>}
                </div>
              ))}
            </div>
          )}
          {((rep.rejected?.length ?? 0) > 0 || rep.errors.length > 0) && (
            <div className="space-y-1 rounded-md bg-amber-500/10 p-3 text-xs text-amber-800">
              {rep.rejected?.map((r, i) => <div key={i}><b className="capitalize">{r.reason}</b> · {r.source_file}: {r.detail}</div>)}
              {rep.errors.map((e, i) => <div key={`e${i}`}>{e}</div>)}
            </div>
          )}
          {rep.notes?.map((n, i) => <div key={i} className="text-[11px] text-slate-500">{n}</div>)}
          <div className="flex justify-end gap-2">
            <button className="btn-secondary" onClick={reset} disabled={commit.isPending}>Cancel</button>
            <button className="btn-primary" disabled={commit.isPending || toCreate.length === 0} onClick={() => commit.mutate()}>
              {commit.isPending ? "Creating profiles…" : `Create ${toCreate.length} profile${toCreate.length === 1 ? "" : "s"}`}
            </button>
          </div>
        </div>
      )}

      {result && (
        <div className="space-y-2 rounded-md border border-slate-200 p-3">
          <div className="font-medium">{result.imported_count} created · {result.already_imported_count ?? 0} already existed · {result.failed_count} failed</div>
          {result.group && <div className="text-xs text-slate-500">Added to group “{result.group.name}” — see it in the Profiles group list</div>}
          {result.results.map((r, i) => {
            const acct = accounts.data?.find(a => a.id === r.account_id);
            return (
              <div key={i} className="flex flex-wrap items-center justify-between gap-2 text-xs">
                <span className="min-w-0 truncate">{r.source_file} → <b>{r.username ?? "—"}</b>{r.cookie_count ? ` · ${r.cookie_count} cookies` : ""}</span>
                <span className="flex items-center gap-2">
                  {r.status === "failed" && <span className="text-red-700">{r.error}</span>}
                  {r.status === "already_imported" && <span className="text-slate-500">{r.reason ?? "already imported"}</span>}
                  {acct && <LoginStatusChip account={acct} />}
                  {acct && !isVerifying(acct) && acct.login_status !== "login_verified" && (
                    <button className="btn-secondary px-2 py-0.5 text-xs" onClick={() => verify.mutate(acct.id)}><RotateCcw size={12} /> Re-check</button>
                  )}
                </span>
              </div>
            );
          })}
          <div className="text-[11px] text-slate-500">Each profile is opened in its own browser, checked with TikTok, closed and reopened to confirm the login persists. A profile is only shown as logged in once TikTok confirms it. If some failed, fix the file and upload the same ZIP again: profiles already created are skipped.</div>
          <div className="flex justify-end gap-2"><button className="btn-secondary" onClick={reset}>Import another ZIP</button>{onDone && <button className="btn-primary" onClick={onDone}>Done</button>}</div>
        </div>
      )}
    </div>
  );
}
