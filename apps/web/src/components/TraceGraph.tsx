"use client";

import { Controls, MarkerType, Position, ReactFlow, type Edge, type Node } from "@xyflow/react";
import { useMemo } from "react";

import type { SpanSummary } from "@/lib/trace-api";

const fitOptions = { padding: 0.15, maxZoom: 1 };

function layout(spans: SpanSummary[]) {
  const ids = new Set(spans.map((span) => span.span_id));
  const parents = new Map<string, string>();
  for (const span of spans) {
    if (!span.parent_missing && span.parent_span_id && ids.has(span.parent_span_id)) {
      parents.set(span.span_id, span.parent_span_id);
    }
  }

  const depths = new Map<string, number>();
  const cycles = new Set<string>();
  // A span has at most one parent. Each walk stops at a root, a finished node,
  // or a repeated node in its own path. Every page node is assigned once.
  for (const span of spans) {
    let id: string | undefined = span.span_id;
    const path: string[] = [];
    const offsets = new Map<string, number>();
    while (id !== undefined && !depths.has(id) && !offsets.has(id)) {
      offsets.set(id, path.length);
      path.push(id);
      id = parents.get(id);
    }
    const cycleStart = id === undefined ? undefined : offsets.get(id);
    if (cycleStart !== undefined) {
      for (const member of path.splice(cycleStart)) {
        cycles.add(member);
        depths.set(member, 0);
      }
    }
    let depth = id === undefined ? -1 : depths.get(id)!;
    for (let index = path.length - 1; index >= 0; index--) depths.set(path[index], ++depth);
  }

  const rows = new Map<number, number>();
  const edges: Edge[] = [];
  const nodes: Node[] = spans.map((span) => {
    const id = span.span_id;
    const depth = depths.get(id)!;
    const row = rows.get(depth) ?? 0;
    rows.set(depth, row + 1);
    const parent = parents.get(id);
    let note: string | undefined;
    if (cycles.has(id)) note = "Cyclic parent link";
    else if (span.parent_missing) note = "Missing parent";
    else if (span.parent_span_id && !parent) note = "Parent on another page";

    if (parent && !cycles.has(id)) {
      edges.push({
        id, source: parent, target: id, markerEnd: { type: MarkerType.ArrowClosed },
      });
    }
    return {
      id, position: { x: depth * 236, y: row * 92 }, width: 182, height: 70,
      sourcePosition: Position.Right, targetPosition: Position.Left,
      data: { label: (
        <span className="trace-graph-label">
          <strong title={span.name}><bdi>{span.name}</bdi></strong>
          <span><bdi>{span.kind}</bdi> · {span.status}</span>
          {note && <span className="waterfall-note">{note}</span>}
        </span>
      ) },
    };
  });
  return { nodes, edges, cyclic: cycles.size > 0 };
}

export function TraceGraph({ spans, selectedId, onSelect, headingId }: {
  spans: SpanSummary[];
  selectedId: string;
  onSelect: (spanId: string) => void;
  headingId: string;
}) {
  const graph = useMemo(() => layout(spans), [spans]);
  const nodes = useMemo(() => graph.nodes.map((node) => ({
    ...node, selected: node.id === selectedId,
  })), [graph, selectedId]);

  return (
    <section className="trace-graph" aria-labelledby={headingId}>
      <h3 id={headingId}>Span dependencies</h3>
      <p className="waterfall-caption">Current page · Use the span waterfall for keyboard selection</p>
      {graph.cyclic && <p className="waterfall-note">Cyclic parent links are hidden.</p>}
      <div className="trace-graph-canvas">
        <ReactFlow nodes={nodes} edges={graph.edges} onNodeClick={(_, node) => onSelect(node.id)}
          fitView fitViewOptions={fitOptions} minZoom={0.01} maxZoom={2}
          nodesDraggable={false} nodesConnectable={false} nodesFocusable={false} edgesFocusable={false}
          edgesReconnectable={false} elementsSelectable={false} disableKeyboardA11y deleteKeyCode={null}
          zoomOnScroll={false} zoomOnDoubleClick={false}>
          <Controls showInteractive={false} fitViewOptions={fitOptions} />
        </ReactFlow>
      </div>
    </section>
  );
}
