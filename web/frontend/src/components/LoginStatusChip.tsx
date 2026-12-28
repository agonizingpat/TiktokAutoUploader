import clsx from "clsx";
import type { Account } from "../api/client";

export const LOGIN_LABELS: Record<string, [string, string]> = {
  login_verified: ["Login verified", "bg-emerald-100 text-emerald-700"],
  logged_in_identity_unconfirmed: ["Logged in, identity unconfirmed", "bg-teal-100 text-teal-700"],
  login_failed: ["Login failed", "bg-red-100 text-red-700"],
  manual_login_required: ["Manual login required", "bg-amber-100 text-amber-700"],
  identity_mismatch: ["Identity mismatch", "bg-red-100 text-red-700"],
  verification_unavailable: ["Verification unavailable", "bg-slate-200 text-slate-700"],
  pending_verification: ["Waiting to verify", "bg-slate-200 text-slate-700"],
  verifying: ["Verifying in browser…", "bg-sky-100 text-sky-700"],
};

export function isVerifying(a: Pick<Account, "login_status">) {
  return a.login_status === "pending_verification" || a.login_status === "verifying";
}

export default function LoginStatusChip({ account }: { account: Account }) {
  const known = account.login_status ? LOGIN_LABELS[account.login_status] : undefined;
  const [label, style] = known ?? (account.has_valid_session ? ["Session saved · not checked yet", "bg-slate-200 text-slate-700"] : ["Manual login required", "bg-amber-100 text-amber-700"]);
  return <span className={clsx("chip whitespace-nowrap", style)} title={account.login_detail || undefined}>{label}</span>;
}
