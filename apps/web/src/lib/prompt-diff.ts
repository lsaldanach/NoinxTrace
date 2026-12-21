export type DiffSegment = { kind: "same" | "removed" | "added"; text: string };

// Keep the comparison bounded: prompts hold at most a few thousand tokens.
const tableLimit = 1_000_000;

function tokens(value: string): string[] {
  // A word keeps its trailing whitespace, so spacing alone never anchors a match.
  return value.match(/^\s+|\S+\s*/g) ?? [];
}

function merge(segments: DiffSegment[]): DiffSegment[] {
  const merged: DiffSegment[] = [];
  for (const segment of segments) {
    if (!segment.text) continue;
    const last = merged.at(-1);
    if (last?.kind === segment.kind) last.text += segment.text;
    else merged.push({ ...segment });
  }
  return merged;
}

/** Word-level difference between two plain strings. Pure data: callers render it as text. */
export function diffText(before: string, after: string): DiffSegment[] {
  const a = tokens(before);
  const b = tokens(after);
  let start = 0;
  while (start < a.length && start < b.length && a[start] === b[start]) start++;
  let endA = a.length;
  let endB = b.length;
  while (endA > start && endB > start && a[endA - 1] === b[endB - 1]) {
    endA--;
    endB--;
  }
  const head: DiffSegment = { kind: "same", text: a.slice(0, start).join("") };
  const tail: DiffSegment = { kind: "same", text: a.slice(endA).join("") };
  const left = a.slice(start, endA);
  const right = b.slice(start, endB);
  const width = right.length + 1;
  if (!left.length || !right.length || (left.length + 1) * width > tableLimit) {
    return merge([
      head, { kind: "removed", text: left.join("") }, { kind: "added", text: right.join("") }, tail,
    ]);
  }
  // Longest common subsequence of the differing middle.
  const table = new Uint16Array((left.length + 1) * width);
  for (let i = left.length - 1; i >= 0; i--) {
    for (let j = right.length - 1; j >= 0; j--) {
      table[i * width + j] = left[i] === right[j]
        ? table[(i + 1) * width + j + 1] + 1
        : Math.max(table[(i + 1) * width + j], table[i * width + j + 1]);
    }
  }
  const middle: DiffSegment[] = [];
  let i = 0;
  let j = 0;
  while (i < left.length && j < right.length) {
    if (left[i] === right[j]) {
      middle.push({ kind: "same", text: left[i] });
      i++;
      j++;
    } else if (table[(i + 1) * width + j] >= table[i * width + j + 1]) {
      middle.push({ kind: "removed", text: left[i++] });
    } else {
      middle.push({ kind: "added", text: right[j++] });
    }
  }
  while (i < left.length) middle.push({ kind: "removed", text: left[i++] });
  while (j < right.length) middle.push({ kind: "added", text: right[j++] });
  return merge([head, ...middle, tail]);
}
