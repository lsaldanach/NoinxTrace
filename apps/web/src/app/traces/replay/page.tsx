import type { Metadata } from "next";

import { ReplayWorkspace } from "./replay-workspace";

export const metadata: Metadata = { title: "Replay a model span" };

type Query = Promise<Record<string, string | string[] | undefined>>;

function single(value: string | string[] | undefined) {
  return typeof value === "string" ? value : undefined;
}

export default async function ReplayPage({ searchParams }: { searchParams: Query }) {
  // The link carries only opaque identifiers. Prompts and outputs never travel in a URL.
  const query = await searchParams;
  return <ReplayWorkspace project={single(query.project)} trace={single(query.trace)} span={single(query.span)} />;
}
