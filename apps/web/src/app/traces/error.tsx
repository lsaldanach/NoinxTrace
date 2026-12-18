"use client";

import { ErrorResults } from "@/components/result-states";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/fields";

export default function TraceError({ reset }: { reset: () => void }) {
  return (
    <>
      <div className="page-heading"><div><h1>Traces</h1></div></div>
      <Card><ErrorResults action={<Button onClick={reset}>Retry</Button>} /></Card>
    </>
  );
}
