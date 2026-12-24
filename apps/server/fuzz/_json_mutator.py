"""Mutate the structure of a JSON input, not only its bytes.

Byte mutations rarely swap one well formed value for another, so on their own they
seldom get past the first type check of a record. Half of the calls stay with
libFuzzer so that malformed encodings are still produced.
"""

import json
import random

import atheris

SCALARS = (None, True, False, 0, 1, -1, 2**31, 2**53, 1.5, "", "0", "a" * 129)


def _slots(value: object, found: list) -> list:
    """Collect every (container, key) position below a value."""
    if isinstance(value, dict):
        items = list(value.items())
    elif isinstance(value, list):
        items = list(enumerate(value))
    else:
        return found
    for key, child in items:
        found.append((value, key))
        _slots(child, found)
    return found


def mutate(data: bytes, max_size: int, seed: int) -> bytes:
    choice = random.Random(seed)  # noqa: S311 - mutation choices, not secrets
    if choice.randrange(2):
        return atheris.Mutate(data, max_size)
    try:
        document = json.loads(data)
        slots = _slots(document, [])
    except (ValueError, RecursionError):
        return atheris.Mutate(data, max_size)
    if not slots:
        return atheris.Mutate(data, max_size)
    container, key = choice.choice(slots)
    other, source = choice.choice(slots)
    kind = choice.randrange(5)
    if kind == 0:
        container[key] = choice.choice((*SCALARS, [], {}, [container[key]]))
    elif kind == 1:
        # Reuse a subtree or a value found elsewhere in the same document.
        container[key] = json.loads(json.dumps(other[source]))
    elif kind == 2:
        del container[key]
    elif isinstance(container, list):
        container.extend([container[key]] * choice.choice((1, 2, 33, 101)))
    elif kind == 3:
        container[str(source)] = container.pop(key)
    else:
        container[key] = {str(source): container[key]}
    result = json.dumps(document, separators=(",", ":")).encode()
    return result if len(result) <= max_size else atheris.Mutate(data, max_size)
