# Components

The sample trace table used in route previews owns local search, outcome filters, pagination and a keyboard-accessible native dialog. Result states share the route previews and App Router boundaries. The shadcn/ui primitives live in `ui/` and use Tailwind theme tokens.

`PromptDiff` marks word-level changes between two prompts and `ReplayCompare` shows original and replay values side by side. Both render only React text, so markup, markdown and links in prompts or outputs stay literal.

`TraceTimeline`, `TraceGraph` and `SpanInspector` share the selected span in the authenticated trace explorer. Keep captured content as escaped text and preserve the distinctions between capture states.
