"use client";

import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/fields";

export default function TraceError({ reset }: { reset: () => void }) {
  return (
    <>
      <div className="page-heading"><div><h1>Traces</h1></div></div>
      <Card className="session-card">
        <p role="alert">Couldn't load the trace explorer.</p>
        <Button onClick={reset}>Retry</Button>
      </Card>
    </>
  );
}
