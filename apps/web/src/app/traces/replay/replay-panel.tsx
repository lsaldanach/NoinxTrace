"use client";

import { useEffect, useId, useRef, useState, type FormEvent, type KeyboardEvent } from "react";

import { PromptDiff } from "@/components/PromptDiff";
import { ReplayCompare } from "@/components/ReplayCompare";
import { Button } from "@/components/ui/button";
import { Card, Input } from "@/components/ui/fields";
import { formatMinorUnits, replayUnavailableReason } from "@/lib/replay-view";
import {
  ApiError, confirmReplay, getReplayStatus, previewReplay, replayModelProblem, replayPromptByteLimit,
  replayPromptProblem, ReplayUnknown,
  type ProjectMembership, type ReplayEdits, type ReplayPreview, type ReplayStatus, type SpanSummary,
} from "@/lib/trace-api";

export type ReplayAccess = {
  projectId: string;
  traceId: string;
  role: ProjectMembership["role"];
  csrfToken: string;
  scopeSignal: AbortSignal;
  touch: (startedAt: number) => boolean;
  expire: () => void;
};

type Submitted = { provider: string; model: string; prompt: string };
type Settled = { preview: ReplayPreview; submitted: Submitted };
type Phase =
  | { kind: "edit" }
  | { kind: "previewing"; controller: AbortController }
  | ({ kind: "preview" } & Settled)
  | ({ kind: "confirming" } & Settled)
  | ({ kind: "unknown"; checking: boolean; note: string | null } & Settled)
  // `read` is true once the status came from GET, the only response that carries content.
  | ({ kind: "done"; status: ReplayStatus; read: boolean; checking: boolean; note: string | null } & Settled);
type Notice = { tone: "error" | "info"; text: string };

const inProgress = ["queued", "leased", "dispatching"];
const pollMs = 1_500;
const maxPolls = 20;

function failure(error: unknown, step: "preview" | "confirm" | "status"): string {
  const status = error instanceof ApiError ? error.status : 0;
  if (status === 400) return "The server rejected the request. Check the text and the provider and model labels.";
  if (status === 403 || status === 404) {
    return step === "status"
      ? "No record of this replay was found for you."
      : "Replay is unavailable for this span. Replay may be off for the project, the model may not be approved, or the source has no usable text.";
  }
  if (status === 409) {
    return "This preview can no longer be used. It may have expired, or the price or budget changed. Preview again to continue.";
  }
  if (status === 429) return "Too many replays are running. Wait a moment and try again.";
  if (status === 502) return "The server sent a response this page could not validate.";
  return "The service is unavailable. Try again later.";
}

function edits(access: ReplayAccess, span: SpanSummary, submitted: Submitted): ReplayEdits {
  return { trace_id: access.traceId, span_id: span.span_id, ...submitted };
}

export function ReplayPanel({ access, span }: { access: ReplayAccess; span: SpanSummary }) {
  const id = useId();
  const { projectId, csrfToken, scopeSignal, touch, expire, traceId } = access;
  const [provider, setProvider] = useState(span.provider ?? "");
  const [model, setModel] = useState(span.model ?? "");
  const [draft, setDraft] = useState("");
  const [phase, setPhase] = useState<Phase>({ kind: "edit" });
  const [notice, setNotice] = useState<Notice | null>(null);
  const [expiredToken, setExpiredToken] = useState<string | null>(null);
  const running = useRef(0);
  const runs = useRef(0);
  const polls = useRef(0);
  const previousKind = useRef<Phase["kind"]>("edit");
  const textarea = useRef<HTMLTextAreaElement>(null);
  const previewHeading = useRef<HTMLHeadingElement>(null);
  const outcomeHeading = useRef<HTMLHeadingElement>(null);

  const reason = replayUnavailableReason(span, access.role);
  const textProblem = replayPromptProblem(draft);
  const modelProblem = replayModelProblem(provider.trim(), model.trim());
  const bytes = new TextEncoder().encode(draft).length;
  const locked = phase.kind !== "edit" && phase.kind !== "preview";
  const stale = phase.kind === "preview" && (phase.submitted.prompt !== draft
    || phase.submitted.provider !== provider.trim() || phase.submitted.model !== model.trim());
  const expired = phase.kind === "preview" && expiredToken === phase.preview.preview_token;

  useEffect(() => {
    if (phase.kind !== "preview") return;
    const { preview_token, expires_at } = phase.preview;
    const timer = setTimeout(() => setExpiredToken(preview_token),
      Math.min(2 ** 31 - 1, Math.max(0, expires_at * 1000 - Date.now())));
    return () => clearTimeout(timer);
  }, [phase]);

  useEffect(() => {
    const previous = previousKind.current;
    previousKind.current = phase.kind;
    if (previous === phase.kind) return;
    if (phase.kind === "preview") previewHeading.current?.focus();
    else if (phase.kind === "unknown" || phase.kind === "done") outcomeHeading.current?.focus();
    else if (phase.kind === "edit" && previous !== "edit") textarea.current?.focus();
  }, [phase.kind]);

  // Reading a replay's status is safe to repeat, so poll gently while the server works.
  useEffect(() => {
    if (phase.kind !== "done" || phase.checking || phase.note || polls.current >= maxPolls) return;
    const waiting = inProgress.includes(phase.status.state);
    // A confirmation returns a handle only. Fetch the content right away, then poll while running.
    if (!waiting && (phase.status.state !== "succeeded" || phase.read)) return;
    const timer = setTimeout(() => { polls.current++; void checkStatus(phase); }, phase.read ? pollMs : 0);
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [phase]);

  function begin() {
    const run = ++runs.current;
    running.current = run;
    return () => { if (running.current === run) running.current = 0; };
  }

  async function startPreview() {
    if (running.current || reason || textProblem || modelProblem || (phase.kind !== "edit" && phase.kind !== "preview")) return;
    const end = begin();
    const controller = new AbortController();
    const submitted: Submitted = { provider: provider.trim(), model: model.trim(), prompt: draft };
    setNotice(null);
    setPhase({ kind: "previewing", controller });
    const startedAt = Date.now();
    try {
      const preview = await previewReplay(projectId, csrfToken, edits(access, span, submitted),
        AbortSignal.any([scopeSignal, controller.signal]));
      if (controller.signal.aborted || !touch(startedAt)) return;
      setPhase({ kind: "preview", preview, submitted });
    } catch (error) {
      if (controller.signal.aborted || scopeSignal.aborted) return;
      if (error instanceof ApiError && error.status === 401) return expire();
      setPhase({ kind: "edit" });
      setNotice({ tone: "error", text: `${failure(error, "preview")} Nothing was sent to the model provider.` });
    } finally {
      end();
    }
  }

  function cancelPreview() {
    if (phase.kind !== "previewing") return;
    phase.controller.abort();
    running.current = 0;
    setPhase({ kind: "edit" });
    setNotice({ tone: "info", text: "Preview cancelled. Nothing was sent." });
  }

  function discardPreview() {
    if (phase.kind !== "preview") return;
    setPhase({ kind: "edit" });
    setNotice({ tone: "info", text: "Replay cancelled. Nothing was sent." });
  }

  async function confirm() {
    if (running.current || phase.kind !== "preview") return;
    const { preview, submitted } = phase;
    if (stale) return;
    if (expired || Date.now() >= preview.expires_at * 1000) {
      setExpiredToken(preview.preview_token);
      return;
    }
    const end = begin();
    polls.current = 0;
    setNotice(null);
    setPhase({ kind: "confirming", preview, submitted });
    const startedAt = Date.now();
    try {
      const status = await confirmReplay(projectId, csrfToken, edits(access, span, submitted), preview, scopeSignal);
      if (scopeSignal.aborted || !touch(startedAt)) return;
      setPhase({ kind: "done", preview, submitted, status, read: false, checking: false, note: null });
    } catch (error) {
      if (scopeSignal.aborted) return;
      if (error instanceof ReplayUnknown) {
        setPhase({ kind: "unknown", preview, submitted, checking: false, note: null });
      } else if (error instanceof ApiError && error.status === 401) {
        expire();
      } else if (error instanceof ApiError && error.status === 429) {
        setPhase({ kind: "preview", preview, submitted });
        setNotice({ tone: "error", text: `${failure(error, "confirm")} Nothing was sent. You can confirm again.` });
      } else if (error instanceof ApiError && error.status === 409) {
        // The server documents 409 as a rejection before any dispatch.
        setPhase({ kind: "edit" });
        setNotice({ tone: "error", text: `${failure(error, "confirm")} Nothing was sent to the model provider.` });
      } else {
        setPhase({ kind: "unknown", preview, submitted, checking: false, note: null });
      }
    } finally {
      end();
    }
  }

  async function checkStatus(current: Extract<Phase, { kind: "unknown" | "done" }>) {
    if (running.current) return;
    const end = begin();
    const { preview, submitted } = current;
    const known = current.kind === "done" ? current.status.replay_id : null;
    setPhase({ ...current, checking: true });
    const startedAt = Date.now();
    try {
      // Without a replay ID the only lookup is the identical confirmation. Its idempotency key makes
      // the server return the existing job instead of calling the provider again.
      const status = known
        ? await getReplayStatus(projectId, known, { spanId: span.span_id, traceId }, scopeSignal)
        : await confirmReplay(projectId, csrfToken, edits(access, span, submitted), preview, scopeSignal);
      if (scopeSignal.aborted || !touch(startedAt)) return;
      setPhase({ kind: "done", preview, submitted, status, read: known !== null, checking: false, note: null });
    } catch (error) {
      if (scopeSignal.aborted) return;
      if (error instanceof ApiError && error.status === 401) return expire();
      const note = known !== null && error instanceof ApiError && (error.status === 403 || error.status === 404)
        ? "The replay was accepted, but its content is no longer available to you. Treat it as sent and possibly charged."
        : known === null && error instanceof ApiError && error.status === 409
          ? "The server rejected the repeated confirmation and has no record of the first request. It most likely never arrived. Start a new replay if you still want it."
          : error instanceof ReplayUnknown
            ? "The outcome is still unknown."
            : `${failure(error, "status")} The outcome is still unknown.`;
      setPhase({ ...current, checking: false, note });
    } finally {
      end();
    }
  }

  function startNew() {
    if (running.current) return;
    polls.current = 0;
    setNotice(null);
    setPhase({ kind: "edit" });
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void startPreview();
  }

  function shortcut(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      void startPreview();
    }
  }

  const summary = (
    <dl className="replay-source">
      <div><dt>Span</dt><dd><bdi>{span.name}</bdi></dd></div>
      <div><dt>Original model</dt><dd><bdi>{span.provider ?? "Missing"}</bdi> / <bdi>{span.model ?? "Missing"}</bdi></dd></div>
      <div><dt>Input capture</dt><dd>{span.input?.state ?? "Not reported"}</dd></div>
    </dl>
  );

  if (reason) {
    return (
      <Card className="replay-card" aria-labelledby={`${id}-unavailable`}>
        <h2 id={`${id}-unavailable`}>Replay unavailable</h2>
        <p role="status">{reason}</p>
        {summary}
        <p className="waterfall-caption">The original span is unchanged.</p>
      </Card>
    );
  }

  const settled = phase.kind === "preview" || phase.kind === "confirming" || phase.kind === "unknown" || phase.kind === "done"
    ? phase : null;
  const preview = settled?.preview ?? null;
  const estimate = preview?.estimate;

  return (
    <div className="replay-layout">
      <Card className="replay-card" aria-labelledby={`${id}-edit`}>
        <h2 id={`${id}-edit`}>Edit the input</h2>
        {summary}
        <p className="waterfall-caption">
          Type the replacement text. The original span is never overwritten. After a preview you can review
          the destination, the changes and the estimated cost before anything is sent.
        </p>
        <form className="replay-form" onSubmit={submit}>
          <fieldset disabled={locked}>
            <legend className="sr-only">Replay inputs</legend>
            <label>Provider
              <Input value={provider} maxLength={64} autoComplete="off" spellCheck={false}
                onChange={(event) => setProvider(event.currentTarget.value)} />
            </label>
            <label>Model
              <Input value={model} maxLength={128} autoComplete="off" spellCheck={false}
                onChange={(event) => setModel(event.currentTarget.value)} />
            </label>
            <label>Replacement prompt
              <textarea ref={textarea} className="replay-textarea" dir="auto" rows={8} value={draft} maxLength={replayPromptByteLimit}
                aria-describedby={`${id}-count`} spellCheck={false}
                onChange={(event) => setDraft(event.currentTarget.value)} onKeyDown={shortcut} />
            </label>
            <p id={`${id}-count`} className="waterfall-caption">
              {bytes.toLocaleString("en-US")} / {replayPromptByteLimit.toLocaleString("en-US")} bytes
              {textProblem && draft ? ` · ${textProblem}` : ""} · Ctrl+Enter previews
            </p>
          </fieldset>
          {notice && <p role={notice.tone === "error" ? "alert" : "status"} className={`replay-notice ${notice.tone}`}>{notice.text}</p>}
          <div className="replay-actions">
            {phase.kind === "previewing" ? (
              <>
                <p role="status">Preparing preview…</p>
                <Button variant="outline" onClick={cancelPreview}>Cancel</Button>
              </>
            ) : (
              <Button type="submit" disabled={locked || Boolean(textProblem) || Boolean(modelProblem)}>
                {phase.kind === "preview" ? "Update preview" : "Preview replay"}
              </Button>
            )}
          </div>
        </form>
      </Card>

      {preview && estimate && (
        <Card className="replay-card replay-preview" aria-labelledby={`${id}-preview`}>
          <h2 id={`${id}-preview`} ref={previewHeading} tabIndex={-1}>Review before sending</h2>
          <dl>
            <div><dt>Destination</dt><dd><bdi>{preview.destination}</bdi></dd></div>
            <div><dt>Provider and model</dt><dd><bdi>{settled?.submitted.provider}</bdi> / <bdi>{settled?.submitted.model}</bdi></dd></div>
            <div><dt>Estimated cost</dt><dd>{estimate.currency} {estimate.amount}</dd></div>
            <div><dt>Reservation ceiling</dt><dd>{formatMinorUnits(estimate.currency, estimate.ceiling_minor_units)}</dd></div>
            <div><dt>Limits</dt><dd>{estimate.input_token_limit.toLocaleString("en-US")} input and {estimate.output_token_limit.toLocaleString("en-US")} output tokens</dd></div>
            <div><dt>Price version</dt><dd><bdi>{estimate.price_version}</bdi></dd></div>
            <div><dt>Preview valid until</dt><dd><time dateTime={new Date(preview.expires_at * 1000).toISOString()}>{new Date(preview.expires_at * 1000).toISOString().slice(0, 19).replace("T", " ")} UTC</time></dd></div>
          </dl>
          <PromptDiff id={`${id}-preview-diff`} before={preview.diff.before} after={preview.diff.after} />
          {phase.kind === "preview" && (
            <>
              <p>
                Confirming sends the sanitized replacement text above to <strong><bdi>{preview.destination}</bdi></strong>.
                Provider credentials and routing stay on the server.
              </p>
              {stale && <p role="alert" className="replay-notice error">The text or model changed after this preview. Update the preview before confirming.</p>}
              {expired && <p role="alert" className="replay-notice error">This preview expired. Update the preview to continue.</p>}
              <div className="replay-actions">
                <Button disabled={stale || expired} onClick={() => void confirm()}>Confirm and send</Button>
                <Button variant="outline" onClick={discardPreview}>Cancel replay</Button>
              </div>
            </>
          )}
          {phase.kind === "confirming" && <p role="status">Sending… Do not close this page.</p>}
        </Card>
      )}

      {phase.kind === "unknown" && (
        <Card className="replay-card replay-outcome" aria-labelledby={`${id}-outcome`}>
          <h2 id={`${id}-outcome`} ref={outcomeHeading} tabIndex={-1}>Outcome unknown</h2>
          <p role="alert">
            The request may have reached the server, and the model provider may have been called. Nothing was sent
            again automatically, and the original span is unchanged.
          </p>
          <p className="waterfall-caption">
            Check status repeats the same confirmation with the same idempotency key. If the first request arrived,
            the server returns its state without calling the provider a second time.
          </p>
          {phase.note && <p role="status">{phase.note}</p>}
          <div className="replay-actions">
            <Button disabled={phase.checking} onClick={() => void checkStatus(phase)}>{phase.checking ? "Checking…" : "Check status"}</Button>
            <Button variant="outline" disabled={phase.checking} onClick={startNew}>Start a new replay</Button>
          </div>
          <p className="waterfall-caption">A new replay is a separate request and can be charged again.</p>
        </Card>
      )}

      {phase.kind === "done" && (
        <Card className="replay-card replay-outcome" aria-labelledby={`${id}-outcome`}>
          <h2 id={`${id}-outcome`} ref={outcomeHeading} tabIndex={-1}>Replay {phase.status.state}</h2>
          {phase.status.state === "succeeded" ? (
            phase.status.result ? (
              <ReplayCompare id={`${id}-compare`} span={span} preview={phase.preview} status={phase.status}
                provider={phase.submitted.provider} model={phase.submitted.model} />
            ) : <p role="status">{phase.read ? "The replay finished but the server returned no content." : phase.note ? "The result content is not available." : "Loading the result…"}</p>
          ) : phase.status.state === "uncertain" ? (
            <p role="alert">
              The provider outcome is uncertain and the reserved budget stays held. Nothing was sent again.
              Do not start another replay hoping to fix this: it would be a separate request.
            </p>
          ) : inProgress.includes(phase.status.state) ? (
            <p role="status">The server is still working on this replay.</p>
          ) : (
            <p role="alert">This replay ended as {phase.status.state}. No result is available.</p>
          )}
          <p className="waterfall-caption">
            Reserved up to {formatMinorUnits(phase.status.currency, phase.status.ceiling_minor_units)}.
            {phase.status.actual_minor_units !== null && ` Settled ${formatMinorUnits(phase.status.currency, phase.status.actual_minor_units)}.`}
          </p>
          {phase.note && <p role="status">{phase.note}</p>}
          <div className="replay-actions">
            {phase.status.state !== "succeeded" && phase.status.state !== "failed" && phase.status.state !== "cancelled" && (
              <Button disabled={phase.checking} onClick={() => void checkStatus(phase)}>{phase.checking ? "Checking…" : "Check status"}</Button>
            )}
            <Button variant="outline" disabled={phase.checking} onClick={startNew}>Start a new replay</Button>
          </div>
        </Card>
      )}
    </div>
  );
}
