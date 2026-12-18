import { Activity, CalendarDays, CircleCheck, Clock3, Coins } from "lucide-react";
import type { Metadata } from "next";

import { TraceTable } from "@/components/trace-table";
import { Card } from "@/components/ui/fields";
import { activity, formatCount, formatDuration, traces } from "@/lib/traces";

export const metadata: Metadata = { title: "Trace explorer" };

const total = traces.length;
const failed = traces.filter(({ status }) => status === "error").length;
const success = total - failed;
const durations = traces.map(({ durationMs }) => durationMs).sort((a, b) => a - b);
const tokenTotal = traces.reduce((sum, trace) => sum + trace.tokens, 0);

const metrics = [
  { label: "Total traces", value: formatCount(total), detail: "Across 3 services", icon: Activity, tone: "violet" },
  { label: "Success rate", value: `${(success / total * 100).toFixed(1)}%`, detail: `${formatCount(failed)} failed traces`, icon: CircleCheck, tone: "mint" },
  { label: "P95 latency", value: formatDuration(durations[Math.ceil(total * 0.95) - 1]), detail: "95th percentile duration", icon: Clock3, tone: "amber" },
  { label: "Total tokens", value: formatCount(tokenTotal), detail: "Input and output combined", icon: Coins, tone: "blue" },
];

export default function TracesPage() {
  return (
    <>
      <div className="page-heading">
        <div>
          <h1>Trace explorer</h1>
          <p>Inspect agent requests, latency, and failures in a local sample.</p>
        </div>
        <span className="date-chip"><CalendarDays size={16} aria-hidden="true" /> Dec 17, 2026 · UTC</span>
      </div>
      <div className="metrics" aria-label="Trace metrics">
        {metrics.map(({ label, value, detail, icon: Icon, tone }) => (
          <Card className="metric" key={label}>
            <div className="metric-label"><span className={`metric-icon ${tone}`}><Icon size={17} aria-hidden="true" /></span><h2>{label}</h2></div>
            <p className="metric-value">{value}</p>
            <p className="metric-detail">{detail}</p>
          </Card>
        ))}
      </div>
      <div className="overview">
        <Card className="overview-card" aria-labelledby="activity-heading">
          <div className="chart-heading">
            <div><h2 id="activity-heading">Trace activity</h2><p>Requests per hour</p></div>
            <div className="chart-legend"><span className="legend-success">Success</span><span className="legend-error">Error</span></div>
          </div>
          <div className="activity-chart">
            <div className="chart-axis" aria-hidden="true"><span>20</span><span>15</span><span>10</span><span>5</span><span>0</span></div>
            <ol className="chart-bars" role="list" aria-label="Hourly totals">
              {activity.map(({ total, errors, hour }) => (
                <li key={hour}>
                  <span className="sr-only">{`${String(hour + 8).padStart(2, "0")}:00 UTC, ${total - errors} successful, ${errors} failed`}</span>
                  <div className="chart-bar" style={{ height: `${total * 5}%` }} aria-hidden="true">
                    <span className="bar-error" style={{ flexGrow: errors }} />
                    <span className="bar-success" style={{ flexGrow: total - errors }} />
                  </div>
                </li>
              ))}
            </ol>
            <div className="chart-ticks" aria-hidden="true"><span>08:00</span><span>10:00</span><span>12:00</span><span>14:00</span><span>16:00</span><span>19:00</span></div>
          </div>
        </Card>
        <Card className="overview-card health-card" aria-labelledby="health-heading">
          <div className="chart-heading"><div><h2 id="health-heading">Trace health</h2><p>Outcomes across the sample</p></div><Activity size={18} aria-hidden="true" /></div>
          <div className="health-total"><strong>{formatCount(total)}</strong><span>total traces</span></div>
          <div className="health-bar" aria-hidden="true">
            <span style={{ flexGrow: success }} /><span style={{ flexGrow: failed }} />
          </div>
          <dl className="health-list">
            <div><dt className="legend-success">Successful</dt><dd>{formatCount(success)}</dd></div>
            <div><dt className="legend-error">Failed</dt><dd>{formatCount(failed)}</dd></div>
          </dl>
        </Card>
      </div>
      <TraceTable traces={traces} />
    </>
  );
}
