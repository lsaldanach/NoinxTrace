import { CircleAlert, Database, SearchX } from "lucide-react";
import type { ReactNode } from "react";

export function EmptyResults({ filtered = false, action }: { filtered?: boolean; action?: ReactNode }) {
  const Icon = filtered ? SearchX : Database;

  return (
    <div className="result-state">
      <div className="state-icon"><Icon size={22} aria-hidden="true" /></div>
      <h3>{filtered ? "No matching traces" : "No traces yet"}</h3>
      <p>{filtered ? "Try another search or reset the filters." : "This sample contains no trace records."}</p>
      {action}
    </div>
  );
}

export function LoadingResults() {
  return (
    <div className="result-state">
      <p className="loading-label" role="status">Loading traces…</p>
      <div className="skeletons" aria-hidden="true"><span /><span /><span /></div>
    </div>
  );
}

export function ErrorResults({ action }: { action: ReactNode }) {
  return (
    <div className="result-state">
      <div className="state-icon is-error"><CircleAlert size={22} aria-hidden="true" /></div>
      <div role="alert">
        <h3>Couldn’t load traces</h3>
        <p>Retry to load the local sample again.</p>
      </div>
      {action}
    </div>
  );
}
