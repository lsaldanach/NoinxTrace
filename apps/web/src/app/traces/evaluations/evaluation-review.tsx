"use client";

import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import { Button } from "@/components/ui/button";
import { Card, Input } from "@/components/ui/fields";
import {
  evaluationPageSize, isEvaluationId, readDatasetRevision, readEvaluationPage,
  type DatasetCase, type EvaluationPage, type EvaluationRun, type EvaluationTarget,
} from "@/lib/evaluation-api";
import { ApiError, type ProjectMembership } from "@/lib/trace-api";

import { CaseComparison, RunTotals } from "./evaluation-results";
import { RecentRuns } from "./recent-runs";

export type ReviewAccess = {
  signal: AbortSignal;
  active: () => boolean;
  touch: (startedAt: number) => boolean;
  expire: () => void;
};

const fields = [
  ["datasetId", "Dataset ID"],
  ["revisionId", "Dataset revision ID"],
  ["runId", "Evaluation run ID"],
] as const;
const emptyIds = { datasetId: "", revisionId: "", runId: "" };

const scopeError = "The run or dataset revision is unavailable for this project and selection.";
const loadError = "Couldn't read evaluation results. Try refreshing the selection.";

type Selection = { target: EvaluationTarget; after: number; compare: boolean };
type Ready = {
  kind: "ready";
  selection: Selection;
  run: EvaluationPage;
  baseline: EvaluationPage | "unavailable" | null;
  version: number;
  cases: DatasetCase[];
};
type Result = Ready | { kind: "loading"; selection: Selection } | { kind: "error"; selection: Selection; message: string };

async function comparison(selection: Selection, run: EvaluationPage, signal: AbortSignal) {
  if (!selection.compare || !run.baselineId) return null;
  try {
    const baseline = await readEvaluationPage(selection.target, run.baselineId, selection.after, signal);
    if (baseline.state !== "completed" || baseline.outcome !== "passed" || baseline.expectedCases !== run.expectedCases
      || run.cases.some((item, index) => {
        const other = baseline.cases[index];
        return !other || other.position !== item.position || other.outcome !== item.baselineOutcome
          || other.evaluations.length !== item.evaluations.length
          || item.evaluations.some((row, n) => row.kind !== other.evaluations[n].kind || row.version !== other.evaluations[n].version);
      })) throw new ApiError(502);
    return baseline;
  } catch (error) {
    if (error instanceof ApiError && [403, 404].includes(error.status)) return "unavailable" as const;
    throw error;
  }
}

function ReviewResults({ result, load }: { result: Result; load: (selection: Selection) => void }) {
  if (result.kind === "loading") return <p role="status">Loading evaluation results…</p>;
  if (result.kind === "error") return (
    <>
      <p role="alert" className="replay-notice error">{result.message}</p>
      <Button onClick={() => load(result.selection)}>Retry results</Button>
    </>
  );

  const { selection, run, baseline, cases, version } = result;
  const compared = baseline === "unavailable" ? null : baseline;
  const pending = run.state === "queued" || run.state === "running";
  const nextAfter = run.counts ? run.nextAfter
    : selection.after + cases.length < run.expectedCases ? selection.after + cases.length : null;
  return (
    <>
      <p>Dataset revision v{version} · {run.expectedCases} cases</p>
      <RunTotals run={run} title="Candidate run" />
      <div className="review-baseline">
        <h3>Baseline</h3>
        {run.baselineId ? <p>Frozen run <bdi>{run.baselineId}</bdi></p> : <p>No baseline linked to this run.</p>}
        {baseline === "unavailable" && <p role="status">Baseline unavailable for this project.</p>}
        {compared && <RunTotals run={compared} title="Baseline run" />}
      </div>
      <div className="replay-actions">
        <Button variant="outline" onClick={() => load(selection)}>Refresh results</Button>
        {run.baselineId && (
          <Button variant="outline" onClick={() => load({ ...selection, compare: !selection.compare })}>
            {selection.compare ? "Hide baseline comparison" : "Compare with baseline"}
          </Button>
        )}
      </div>
      <nav aria-label="Case pages" className="replay-actions">
        <Button variant="outline" disabled={selection.after === 0}
          onClick={() => load({ ...selection, after: Math.max(0, selection.after - evaluationPageSize) })}>Previous page</Button>
        <p role="status">Cases {selection.after + 1}–{selection.after + cases.length} of {run.expectedCases}</p>
        <Button variant="outline" disabled={nextAfter === null}
          onClick={() => { if (nextAfter !== null) load({ ...selection, after: nextAfter }); }}>Next page</Button>
      </nav>
      <div className="review-cases">
        {cases.map((datasetCase, index) => (
          <CaseComparison key={datasetCase.position} datasetCase={datasetCase} result={run.cases[index]}
            baseline={compared?.cases[index]} unscored={pending ? "Pending" : "Not evaluated"} />
        ))}
      </div>
    </>
  );
}

export function EvaluationReview({ access, projectId, projects, selectProject }: {
  access: ReviewAccess;
  projectId: string;
  projects: ProjectMembership[];
  selectProject: (projectId: string) => void;
}) {
  const [ids, setIds] = useState(emptyIds);
  const [message, setMessage] = useState("");
  const [result, setResult] = useState<Result | null>(null);
  const current = useRef<AbortController | null>(null);
  const resultsHeading = useRef<HTMLHeadingElement>(null);
  const focusResults = useCallback((heading: HTMLHeadingElement | null) => {
    resultsHeading.current = heading;
    heading?.focus();
  }, []);

  useEffect(() => () => current.current?.abort(), []);

  function clearResult() {
    current.current?.abort();
    current.current = null;
    setResult(null);
    setMessage("");
  }

  function load(selection: Selection) {
    if (!access.active()) return;
    current.current?.abort();
    const owner = new AbortController();
    current.current = owner;
    const signal = AbortSignal.any([owner.signal, access.signal]);
    const startedAt = Date.now();
    setResult({ kind: "loading", selection });
    resultsHeading.current?.focus();

    async function read() {
      const { target, after } = selection;
      try {
        const run = await readEvaluationPage(target, target.runId, after, signal);
        if (signal.aborted || !access.active()) return;
        const [revision, baseline] = await Promise.all([
          readDatasetRevision(target, signal), comparison(selection, run, signal),
        ]);
        if (revision.cases.length !== run.expectedCases) throw new ApiError(502);
        if (signal.aborted || !access.touch(startedAt)) return;
        setResult({
          kind: "ready", selection, run, baseline, version: revision.version,
          cases: revision.cases.slice(after, after + evaluationPageSize),
        });
      } catch (error) {
        if (signal.aborted) return;
        owner.abort();
        const status = error instanceof ApiError ? error.status : 0;
        if (status === 401) access.expire();
        else if (access.active()) {
          setResult({ kind: "error", selection, message: status === 403 || status === 404 ? scopeError : loadError });
        }
      }
    }
    void read();
  }

  function open({ datasetId, revisionId, runId }: EvaluationRun) {
    setMessage("");
    load({ target: { projectId, datasetId, revisionId, runId }, after: 0, compare: false });
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const { datasetId, revisionId, runId } = Object.fromEntries(
      fields.map(([name]) => [name, ids[name].trim().toLowerCase()]),
    );
    if (![datasetId, revisionId, runId].every(isEvaluationId)) {
      setMessage("Enter a UUID for each ID.");
      return;
    }
    setMessage("");
    load({ target: { projectId, datasetId, revisionId, runId }, after: 0, compare: false });
  }

  return (
    <div className="review-layout">
      <Card className="replay-card">
        <h2>Open a run</h2>
        <label className="project-field">
          Project
          <select className="state-select" aria-label="Project" value={projectId} onChange={(event) => {
            const id = event.target.value;
            if (access.active() && projects.some((project) => project.project_id === id)) {
              clearResult();
              setIds(emptyIds);
              selectProject(id);
            }
          }}>
            {projects.map(({ project_id, name }) => (
              <option key={project_id} value={project_id} dir="auto">{name}</option>
            ))}
          </select>
        </label>
        <RecentRuns key={projectId} access={access} projectId={projectId}
          selected={result?.selection.target.runId ?? null} onOpen={open} />
        <details className="review-manual">
          <summary>Open by ID</summary>
          <p>Use the IDs from your evaluation run to open its immutable dataset revision.</p>
          <form className="replay-form" onSubmit={submit}>
            <div className="review-ids">
              {fields.map(([name, label]) => (
                <label key={name}>{label}
                  <Input required maxLength={36} autoComplete="off" spellCheck={false} value={ids[name]} onChange={(event) => {
                    clearResult();
                    setIds({ ...ids, [name]: event.target.value });
                  }} />
                </label>
              ))}
            </div>
            {message && <p role="alert" className="replay-notice error">{message}</p>}
            <div><Button type="submit" disabled={result?.kind === "loading"}>Review run</Button></div>
          </form>
        </details>
      </Card>
      {result && (
        <Card className="replay-card" aria-labelledby="review-results">
          <h2 id="review-results" tabIndex={-1} ref={focusResults}>Run results</h2>
          <ReviewResults result={result} load={load} />
        </Card>
      )}
    </div>
  );
}
