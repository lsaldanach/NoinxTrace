import type { Metadata } from "next";
import Link from "next/link";

import { EmptyResults, ErrorResults, LoadingResults } from "@/components/result-states";
import { TraceTable } from "@/components/trace-table";
import { buttonVariants } from "@/components/ui/button";
import { Card } from "@/components/ui/fields";
import { traces } from "@/lib/traces";

export const metadata: Metadata = { title: "State preview" };

const scenarios = [
  { key: "ready", title: "Ready" },
  { key: "loading", title: "Loading" },
  { key: "empty", title: "Empty" },
  { key: "error", title: "Error" },
] as const;

export default async function StatePreviewPage({ searchParams }: {
  searchParams: Promise<{ state?: string | string[] }>;
}) {
  const { state } = await searchParams;
  const scenario = scenarios.find(({ key }) => key === state)?.key ?? "ready";

  return (
    <>
      <div className="page-heading">
        <div><h1>State preview</h1><p>Exercise dashboard states with local fixtures.</p></div>
      </div>
      <nav className="scenario-nav" aria-label="Preview states">
        {scenarios.map(({ key, title }) => (
          <Link key={key} href={`/traces/states?state=${key}`} aria-current={scenario === key ? "page" : undefined}>{title}</Link>
        ))}
      </nav>
      {scenario === "ready" ? <TraceTable traces={traces.slice(0, 7)} /> : (
        <Card aria-labelledby="preview-title">
          <div className="trace-card-heading"><div><h2 id="preview-title">Recent traces</h2></div></div>
          {scenario === "loading" && <LoadingResults />}
          {scenario === "empty" && <EmptyResults />}
          {scenario === "error" && <ErrorResults action={<Link className={buttonVariants()} href="/traces/states?state=ready">Retry</Link>} />}
        </Card>
      )}
    </>
  );
}
