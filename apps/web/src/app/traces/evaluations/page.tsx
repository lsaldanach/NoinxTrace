import type { Metadata } from "next";

import { EvaluationWorkspace } from "./evaluation-workspace";

export const metadata: Metadata = { title: "Evaluation review" };

export default function EvaluationPage() {
  return <EvaluationWorkspace />;
}
