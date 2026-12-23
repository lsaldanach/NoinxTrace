const controls = /([\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069])/;

/** CSS labels the controls without replacing the original, selectable text. */
export function VisibleBidi({ text }: { text: string }) {
  return text.split(controls).map((part, index) => index % 2 === 0 ? part : (
    <bdi key={index} dir="ltr" className="bidi-control"
      data-codepoint={`⟨U+${part.charCodeAt(0).toString(16).toUpperCase().padStart(4, "0")}⟩`}>{part}</bdi>
  ));
}
