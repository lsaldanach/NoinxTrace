# Evaluation engines

[Repository map](../../../../docs/STRUCTURE.md) · [Dataset revisions](../../../../docs/CONTRACTS.md#dataset-revisions)

Call `app.evaluators.evaluate(settings, candidate, expected=...)` on authorized
case values. Each call runs locally and returns an immutable `EvaluationResult`
with `status` and `code`. Settings are a decoded dictionary with strict types,
a required integer `version` and a required `kind`. Version 1 forbids
extra fields.

```python
from app.evaluators import evaluate

result = evaluate(
    {"version": 1, "kind": "exact_match", "normalization": "nfc"},
    "Cafe\u0301",
    expected="Caf\u00e9",
)
assert result.status == "pass"
```

## Version 1 checks

### Exact match

`exact_match` compares a candidate with the dataset case's decoded
`expected_output`. Both sides accept JSON values. JSON null is a valid
reference. Arrays preserve order, object member order is irrelevant, and
booleans are distinct from numbers. Integer and fractional representations
of the same numeric value compare equal under Python's JSON number types.
Numbers must be finite and within the dataset's safe range of
±9,007,199,254,740,991.

Optional `normalization` is `none` (default) or `nfc`. NFC applies to string
values, including nested values. Object keys always compare exactly. All
strings preserve case, whitespace, and directional controls. Text rejects
NUL and unpaired surrogates. Each side allows eight levels of containers,
65,536 nodes (values and member names), and 64 KiB of combined UTF-8 text,
including member names. The text cap applies before and after normalization.

### JSON validity

`json_validity` accepts a string with one complete JSON document, including
a scalar. It allows up to 64 KiB of UTF-8 and 16 nested arrays or objects
(outermost container is depth one). It uses the ingestion decoder's
pre-decode nesting check, duplicate-key detection after escape decoding,
Unicode validation, and safe number range. It rejects NaN, infinities,
duplicate keys, a leading BOM, and decoded NUL or unpaired surrogates.
Escaped surrogate pairs that decode to a Unicode scalar are accepted.
Only JSON grammar whitespace is skipped during parsing. String and key
case, whitespace and normalization are preserved.

### Bounded regex

`bounded_regex` requires a string `pattern` and matches the entire candidate
string. Matching uses Unicode code points, preserves whitespace and
directional controls, and is case-sensitive with no normalization. Pattern
and candidate reject NUL and unpaired surrogates.

- Literals, concatenation, alternation (`|`), grouping (`(...)`), and empty
  patterns, groups or alternatives are supported. Groups only group
  expressions.
- Dot matches one code point other than LF. `^` and `$` match the absolute
  start and end. Classes include `[abc]`, `[a-z]` and `[^a-z]`, with ranges
  in code point order. Escape a literal hyphen, opening bracket or closing
  bracket inside a class.
- Escape metacharacters with a backslash. `\n`, `\r` and `\t` represent LF, CR
  and tab. The grammar excludes backreferences, lookaround, mode flags,
  shorthand classes and other escape forms.
- Quantifiers are `?`, `*`, `+`, `{m}` and `{m,n}`. Counted bounds use ASCII
  digits in 0–32. Unbounded-count operators run within the input and step
  caps. Each atom or group accepts at most one quantifier.

Limits are 512 pattern code points, 16 nested groups, 256 syntax nodes,
32 entries per character class, 512 AST expansion visits and 512 compiled
instructions. Candidate text is limited to 16 KiB UTF-8. The Thompson
automaton visits each instruction at most once per input position. It charges
one step per visited instruction plus one per range in a visited class,
with a total budget of 200,000 steps per match. The execution cost is
linear in input length for a fixed pattern, with memory proportional to
the compiled program. The budget is independent of wall-clock time.

## Outcomes

| Status | Code | Meaning |
| --- | --- | --- |
| `pass` | null | The check passed. |
| `fail` | null | The candidate did not match. |
| `fail` | `invalid_json` | The candidate is not strict JSON. |
| `error` | `invalid_settings` | Settings violate the required shape or types. |
| `error` | `unsupported_version` | The settings version is an unrecognized integer. |
| `error` | `missing_expected` | Exact match was called without a reference. |
| `error` | `invalid_expected` | The exact-match reference is outside the supported value types or Unicode and number rules. |
| `error` | `invalid_input` | The candidate is outside the evaluator's value types or applicable Unicode and number rules. |
| `error` | `input_limit_exceeded` | A candidate or reference exceeded a size, node or depth limit. |
| `error` | `invalid_pattern` | The pattern violates the regex grammar or Unicode rules. |
| `error` | `pattern_limit_exceeded` | The pattern exceeded a syntax or compilation limit. |
| `error` | `regex_budget_exhausted` | The matcher reached its step limit before deciding the result. |

The library reports only these status and code values. The caller owns the
authorized dataset read and must retain tombstoned cases as unavailable in
the denominator. The [regression runner](../evaluation/README.md) owns
off-event-loop scheduling, aggregate work limits, version provenance and
persistence.

## Judge rubrics

`app.evaluators.judge` holds the versioned rubrics, the request framing and the
strict verdict parser for the opt-in [model judge](../evaluation/README.md#model-judge).
It is pure and calls nothing. A published rubric version never changes. Add a
new number, and raise `JUDGE_VERSION` when the framing or the verdict schema
changes. `parse_verdict` accepts only one JSON object of at most 256 bytes with
exactly `verdict`, `score` and `uncertainty`.
