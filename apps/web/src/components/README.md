# Components

The trace table owns local search, outcome filters, pagination, and a keyboard-accessible native dialog. Result states share the route previews and App Router boundaries. The shadcn/ui primitives live in `ui/` and use Tailwind theme tokens.

`PromptDiff` marks word-level changes between two prompts and `ReplayCompare` shows original and replay values side by side. Both render only React text, so markup, markdown and links in prompts or outputs stay literal.

Keep captured content as escaped text. Label dropped, truncated, missing and redacted values distinctly when adding the span inspector.
