"""Fixed, seeded synthetic inputs. The same seed always gives the same sequence."""

import random

SEED = 31
_VOCABULARY = 2000
# (name, share, messages, characters per message)
SIZES = (
    ("small", 0.70, 1, 256),
    ("medium", 0.25, 1, 4000),
    ("large", 0.05, 4, 4000),
)


def text(rng: random.Random, characters: int) -> str:
    """Space-separated synthetic words, common ones first, cut to ``characters``."""
    words: list[str] = []
    length = 0
    while length < characters:
        word = f"w{int(_VOCABULARY ** rng.random()) - 1:04d}"
        words.append(word)
        length += len(word) + 1
    return " ".join(words)[:characters]


def payloads(count: int, seed: int = SEED) -> list[tuple[str, list[str]]]:
    """``count`` pairs of size name and message texts in the fixed proportions."""
    rng = random.Random(seed)
    weights = [size[1] for size in SIZES]
    result = []
    for name, _, messages, characters in rng.choices(SIZES, weights, k=count):
        result.append((name, [text(rng, characters) for _ in range(messages)]))
    return result
