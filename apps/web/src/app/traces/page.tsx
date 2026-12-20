import type { Metadata } from "next";

import { TraceWorkspace } from "./trace-workspace";

export const metadata: Metadata = { title: "Trace explorer" };

export default function TracesPage() {
  return <TraceWorkspace />;
}
