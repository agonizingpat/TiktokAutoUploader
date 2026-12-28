import { ReactNode, useEffect } from "react";
import { CheckCircle2, AlertTriangle, X } from "lucide-react";
import clsx from "clsx";

export type Tone = "green" | "amber" | "red" | "violet" | "blue" | "gray";

export function Pill({ tone, children, dot }: { tone: Tone; children: ReactNode; dot?: boolean }) {
  return (
    <span className={"pill pill-" + tone}>
      {dot && <span className="h-1.5 w-1.5 rounded-full bg-current" />}
      {children}
    </span>
  );
}

export function Modal({ title, onClose, children, wide }: { title: string; onClose: () => void; children: ReactNode; wide?: boolean }) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-sm" onMouseDown={onClose}>
      <div className={clsx("w-full rounded-xl border border-slate-200 bg-panel shadow-2xl", wide ? "max-w-2xl" : "max-w-md")} onMouseDown={e => e.stopPropagation()}>
        <div className="flex items-center justify-between border-b border-slate-200 px-5 py-3">
          <h3 className="text-sm font-bold text-slate-900">{title}</h3>
          <button className="icon-btn" onClick={onClose} aria-label="Close"><X size={16} /></button>
        </div>
        <div className="p-5">{children}</div>
      </div>
    </div>
  );
}

export type NoticeState = { kind: "ok" | "err"; text: string } | null;

export function Notice({ notice, onClose }: { notice: NoticeState; onClose: () => void }) {
  useEffect(() => {
    if (!notice) return;
    const t = window.setTimeout(onClose, notice.kind === "ok" ? 4000 : 8000);
    return () => window.clearTimeout(t);
  }, [notice, onClose]);
  if (!notice) return null;
  const Icon = notice.kind === "ok" ? CheckCircle2 : AlertTriangle;
  return (
    <div className="fixed bottom-4 right-4 z-[60] flex max-w-sm items-start gap-2.5 rounded-xl border border-slate-200 bg-raised px-4 py-3 text-sm shadow-2xl">
      <Icon size={18} className={notice.kind === "ok" ? "mt-0.5 shrink-0 text-emerald-400" : "mt-0.5 shrink-0 text-red-400"} />
      <span className="min-w-0 flex-1 text-slate-800">{notice.text}</span>
      <button className="text-slate-500 hover:text-slate-900" onClick={onClose} aria-label="Dismiss"><X size={14} /></button>
    </div>
  );
}

export function timeAgo(iso: string | null | undefined): string {
  if (!iso) return "Never";
  const diff = (Date.now() - new Date(iso).getTime()) / 1000;
  const abs = Math.abs(diff);
  const unit: [number, string] = abs < 60 ? [Math.round(abs), "s"] : abs < 3600 ? [Math.round(abs / 60), "m"] : abs < 86400 ? [Math.round(abs / 3600), "h"] : [Math.round(abs / 86400), "d"];
  return diff >= 0 ? unit[0] + unit[1] + " ago" : "in " + unit[0] + unit[1];
}

export function fmtTime(iso: string | Date): string {
  return new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

const AVATAR_COLORS = ["#7d5cff", "#22c55e", "#f59e0b", "#3b82f6", "#ec4899", "#14b8a6", "#ef4444", "#a855f7"];

export function Avatar({ name }: { name: string }) {
  let hash = 0;
  for (const ch of name) hash = (hash * 31 + ch.charCodeAt(0)) >>> 0;
  const color = AVATAR_COLORS[hash % AVATAR_COLORS.length];
  return (
    <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-xs font-bold text-white" style={{ background: color }}>
      {name.replace(/^@/, "").slice(0, 2).toUpperCase()}
    </div>
  );
}

export const GROUP_COLORS = ["#7d5cff", "#3b82f6", "#22c55e", "#f59e0b", "#ef4444", "#ec4899", "#14b8a6", "#8a91a2"];
