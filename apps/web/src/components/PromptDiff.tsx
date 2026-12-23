import { useMemo } from "react";

import { VisibleBidi } from "@/components/VisibleBidi";
import { diffText } from "@/lib/prompt-diff";

/**
 * Word-level changes between two prompts. Every value is a React text child, so markup, markdown
 * and links in captured or edited text stay literal and are never fetched.
 */
export function PromptDiff({ before, after, id }: { before: string; after: string; id: string }) {
  const segments = useMemo(() => diffText(before, after), [before, after]);
  const changed = segments.some((segment) => segment.kind !== "same");

  return (
    <figure className="prompt-diff" aria-labelledby={`${id}-title`}>
      <figcaption id={`${id}-title`}>Prompt changes</figcaption>
      {changed ? (
        <pre className="prompt-diff-body" dir="auto" tabIndex={0} aria-label="Prompt changes, text with removed and added words marked">
          {segments.map((segment, index) => segment.kind === "same" ? (
            <span key={index}><VisibleBidi text={segment.text} /></span>
          ) : segment.kind === "removed" ? (
            <del key={index}><span className="sr-only">[removed: </span><VisibleBidi text={segment.text} /><span className="sr-only">]</span></del>
          ) : (
            <ins key={index}><span className="sr-only">[added: </span><VisibleBidi text={segment.text} /><span className="sr-only">]</span></ins>
          ))}
        </pre>
      ) : <p className="waterfall-caption">No changes from the original text.</p>}
      <details className="prompt-diff-sides">
        <summary>Show both versions in full</summary>
        <div className="prompt-diff-columns">
          <section aria-labelledby={`${id}-before`}>
            <h5 id={`${id}-before`}>Original (sanitized)</h5>
            <pre dir="auto" tabIndex={0}><VisibleBidi text={before} /></pre>
          </section>
          <section aria-labelledby={`${id}-after`}>
            <h5 id={`${id}-after`}>Replacement (sanitized)</h5>
            <pre dir="auto" tabIndex={0}><VisibleBidi text={after} /></pre>
          </section>
        </div>
      </details>
    </figure>
  );
}
