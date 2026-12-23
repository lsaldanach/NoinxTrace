"use client";

import { Activity, ArrowUpRight, ChevronRight, ListChecks, ScanLine } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";

const destinations = [
  { href: "/traces", label: "Trace explorer", icon: Activity },
  { href: "/traces/evaluations", label: "Evaluations", icon: ListChecks, prefetch: false },
];

export default function TraceLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  const pathname = usePathname();
  const replaying = pathname === "/traces/replay";
  const current = destinations.find(({ href }) => href === pathname) ?? destinations[0];

  return (
    <div className="shell">
      <a className="skip-link" href="#main-content">Skip to main content</a>
      <aside className="sidebar">
        <div className="brand">
          <span className="brand-mark"><ScanLine size={23} aria-hidden="true" /></span>
          <span>Noinx<span className="brand-trace">Trace</span></span>
        </div>
        <nav aria-label="Workspace" className="sidebar-nav">
          <p className="sidebar-label">Workspace</p>
          {destinations.map(({ href, label, icon: Icon, prefetch }) => (
            <Link key={href} href={href} prefetch={prefetch} aria-current={current.href === href ? "page" : undefined}>
              <Icon size={17} aria-hidden="true" /> {label}
              {current.href === href && <ChevronRight className="nav-indicator" size={15} aria-hidden="true" />}
            </Link>
          ))}
        </nav>
        <div className="sidebar-footer">
          <span className="local-dot" aria-hidden="true" />
          Trace dashboard
        </div>
      </aside>
      <div className="workspace">
        <header className="topbar">
          <div className="breadcrumb">
            <span>Workspace</span><ChevronRight size={14} aria-hidden="true" /><strong>{replaying ? "Replay" : current.label}</strong>
          </div>
        </header>
        <main className="workspace-main" id="main-content" tabIndex={-1}>{children}</main>
        <footer className="workspace-footer">
          <span>NoinxTrace</span>
          {current.href !== "/traces" && (
            <Link href="/traces">
              Back to traces
              <ArrowUpRight size={14} aria-hidden="true" />
            </Link>
          )}
        </footer>
      </div>
    </div>
  );
}
