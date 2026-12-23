export function LoadingResults() {
  return (
    <div className="result-state">
      <p className="loading-label" role="status">Loading traces…</p>
      <div className="skeletons" aria-hidden="true"><span /><span /><span /></div>
    </div>
  );
}
