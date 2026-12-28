import { NavLink } from "react-router-dom";
import { Users, Upload, Calendar, Film, LogIn, Activity, Link2, Brain, FolderInput, Fingerprint } from "lucide-react";
import clsx from "clsx";

const sections = [
  { title: "Browser", items: [
    { to: "/profiles", label: "Profiles", icon: Users },
    { to: "/video-links", label: "Video actions", icon: Link2 },
    { to: "/fyp", label: "FYP sessions", icon: Activity },
  ] },
  { title: "Content", items: [
    { to: "/upload", label: "Upload", icon: Upload },
    { to: "/schedules", label: "Schedules", icon: Calendar },
    { to: "/videos", label: "Videos", icon: Film },
  ] },
  { title: "Accounts", items: [
    { to: "/accounts", label: "Import & sessions", icon: FolderInput },
    { to: "/login", label: "Browser login", icon: LogIn },
  ] },
  { title: "Monitor", items: [{ to: "/thought", label: "Thought", icon: Brain }] },
];

export default function Sidebar() {
  return (
    <aside className="sticky top-0 hidden h-screen w-56 shrink-0 flex-col border-r border-slate-200 bg-panel md:flex">
      <div className="flex items-center gap-2.5 px-4 py-4">
        <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-gradient-to-br from-brand-400 to-brand-600 shadow-glow">
          <Fingerprint size={18} className="text-white" />
        </div>
        <div>
          <div className="text-sm font-extrabold tracking-tight text-slate-900">autotok</div>
          <div className="text-[10px] font-medium uppercase tracking-widest text-slate-500">Antidetect panel</div>
        </div>
      </div>
      <nav className="flex-1 space-y-5 overflow-y-auto px-2.5 py-2">
        {sections.map(s => (
          <div key={s.title}>
            <div className="px-2.5 pb-1.5 text-[10px] font-bold uppercase tracking-widest text-slate-400">{s.title}</div>
            {s.items.map(({ to, label, icon: Icon }) => (
              <NavLink key={to} to={to} className={({ isActive }) => clsx(
                "group flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-[13px] font-semibold transition-colors",
                isActive ? "bg-brand-50 text-brand-300" : "text-slate-600 hover:bg-slate-100 hover:text-slate-900",
              )}>
                <Icon size={16} />
                {label}
              </NavLink>
            ))}
          </div>
        ))}
      </nav>
      <div className="border-t border-slate-200 px-4 py-3 text-[11px] text-slate-500">Local control panel</div>
    </aside>
  );
}

/** Compact top navigation for small screens, where the sidebar is hidden. */
export function MobileNav() {
  return (
    <nav className="flex gap-1 overflow-x-auto border-b border-slate-200 bg-panel px-2 py-2 md:hidden">
      {sections.flatMap(s => s.items).map(({ to, label }) => (
        <NavLink key={to} to={to} className={({ isActive }) => clsx(
          "whitespace-nowrap rounded-md px-2.5 py-1.5 text-xs font-semibold",
          isActive ? "bg-brand-50 text-brand-300" : "text-slate-600",
        )}>{label}</NavLink>
      ))}
    </nav>
  );
}
