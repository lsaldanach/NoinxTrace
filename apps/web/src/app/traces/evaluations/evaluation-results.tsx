import { VisibleBidi } from "@/components/VisibleBidi";
import type { CaseOutcome, DatasetCase, EvaluationPage } from "@/lib/evaluation-api";

const outcomeLabels: Record<CaseOutcome, string> = {
  pass: "Passed", fail: "Failed", skipped: "Skipped", error: "Errored",
};
const runLabels: Record<NonNullable<EvaluationPage["outcome"]>, string> = {
  passed: "Passed", regressed: "Regressed", infrastructure_error: "Infrastructure error", cancelled: "Cancelled",
};
const reasonLabels: Record<EvaluationPage["reasons"][number], string> = {
  incomplete: "Incomplete result", evaluator_error: "Evaluator error",
  regressed_cases: "Too many regressions", below_threshold: "Pass rate below threshold",
};
const availabilityLabels: Record<DatasetCase["availability"], string> = {
  synthetic: "Synthetic case",
  captured: "Redacted capture snapshot",
  withheld: "Captured values unavailable under the current content policy.",
  tombstoned: "Capture snapshot removed.",
};

export function RunTotals({ run, title }: { run: EvaluationPage; title: string }) {
  const { counts, expectedCases } = run;
  const verdict = run.outcome ? runLabels[run.outcome] : run.state === "queued" ? "Pending (queued)" : "Pending (running)";
  return (
    <section className="review-totals" aria-label={title}>
      <p><strong>{title}</strong> · {verdict}</p>
      {counts ? (
        <>
          <ul className="review-counts" aria-label={`${title} case counts`}>
            {(Object.keys(outcomeLabels) as CaseOutcome[]).map((status) => (
              <li key={status}>{outcomeLabels[status]} <strong>{counts[status]}/{expectedCases}</strong></li>
            ))}
            {run.baselineId && <li>Regressed <strong>{counts.regressed}/{expectedCases}</strong></li>}
          </ul>
          {run.reasons.length > 0 && <p>{run.reasons.map((reason) => reasonLabels[reason]).join(" · ")}</p>}
        </>
      ) : <p>0/{expectedCases} cases scored</p>}
      <p className="replay-notice info">Minimum pass rate {run.minPassBp / 100}% · Maximum regressions {run.maxRegressions}</p>
    </section>
  );
}

type CaseResult = EvaluationPage["cases"][number];

function Evaluations({ title, result, missing, compared }: {
  title: string; result?: CaseResult; missing: string; compared?: CaseResult;
}) {
  return (
    <section>
      <h4>{title}</h4>
      <p>{result ? outcomeLabels[result.outcome] : missing}</p>
      {result && (
        <ol className="review-evaluators">
          {result.evaluations.map((row, index) => {
            const prior = compared?.evaluations[index];
            const changed = prior && (prior.status !== row.status || prior.code !== row.code);
            return (
              <li key={index}>
                <bdi><VisibleBidi text={row.kind} /></bdi> v{row.version} · {outcomeLabels[row.status]}
                {row.code && <> · <bdi><VisibleBidi text={row.code} /></bdi></>}
                {changed && <strong> · Changed</strong>}
              </li>
            );
          })}
        </ol>
      )}
    </section>
  );
}

export function CaseComparison({ datasetCase, result, baseline, unscored }: {
  datasetCase: DatasetCase; result?: CaseResult; baseline?: CaseResult; unscored: string;
}) {
  const label = result ? outcomeLabels[result.outcome] : unscored;
  return (
    <details className="review-case">
      <summary>
        <strong>Case {datasetCase.position}</strong>{" "}
        <span className="review-case-status">
          {baseline ? <>{outcomeLabels[baseline.outcome]} → {label}</> : label}
          {result?.regressed && <strong> · Regression</strong>}
        </span>
      </summary>
      <div className="replay-columns">
        {baseline && <Evaluations title="Baseline" result={baseline} missing="Not evaluated" />}
        <Evaluations title="Candidate" result={result} missing={unscored} compared={baseline} />
      </div>
      <div className="review-values">
        <h4>Dataset values</h4>
        <p>{availabilityLabels[datasetCase.availability]}</p>
        {datasetCase.values && (
          <div className="replay-columns">
            <section>
              <h4>Input</h4>
              <pre className="replay-output" dir="auto" tabIndex={0} aria-label={`Case ${datasetCase.position} input`}><VisibleBidi text={datasetCase.values.input} /></pre>
            </section>
            <section>
              <h4>Expected output</h4>
              <pre className="replay-output" dir="auto" tabIndex={0} aria-label={`Case ${datasetCase.position} expected output`}><VisibleBidi text={datasetCase.values.expected} /></pre>
            </section>
          </div>
        )}
      </div>
    </details>
  );
}
