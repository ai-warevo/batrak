"""The size limit of one chunk: what an embedding server accepts in a single input.

Layer 0 - stdlib only, no filesystem access.
"""

from __future__ import annotations

# llama.cpp refuses an input longer than its batch (`--ubatch-size`: 2048 tokens in the
# shipped setup) with "input is too large to process", and the indexer then skips the
# whole note. The nomic tokenizer needs up to 1.43 tokens per character for the densest
# text, so 1,200 characters stay below 1,750 tokens.
MAX_CHUNK_CHARS = 1_200


def split_section(
    lines: list[str], scannable: list[bool], max_chars: int = MAX_CHUNK_CHARS
) -> list[list[tuple[str, bool]]]:
    """Cut one section's lines into runs of at most `max_chars` characters each.

    A run ends before a paragraph that would not fit, so paragraphs stay whole wherever
    they can. A paragraph too long for a run of its own is cut between its lines, and a
    single line longer than `max_chars` is cut where the limit falls. The runs are
    contiguous slices of `lines`: nothing but line breaks is ever lost or reordered.
    `scannable` travels with its line (a cut piece keeps its flag).
    """
    runs: list[list[tuple[str, bool]]] = []
    run: list[tuple[str, bool]] = []
    paragraph = 0  # where the paragraph being filled begins inside `run`
    for line, ok in zip(lines, scannable, strict=True):
        # `max(len(line), 1)`: an empty line is still one unit.
        for start in range(0, max(len(line), 1), max_chars):
            piece = (line[start : start + max_chars], ok)
            if run and _size(run) + 1 + len(piece[0]) > max_chars:
                if not piece[0].strip():
                    runs.append(run)  # a blank line carries nothing: the run ends here
                    run, paragraph = [], 0
                    continue
                if paragraph and _size(run[paragraph:]) + 1 + len(piece[0]) <= max_chars:
                    runs.append(run[:paragraph])  # the finished paragraphs stay whole
                    run = run[paragraph:]
                else:
                    runs.append(run)  # the paragraph itself is longer than a run
                    run = []
                paragraph = 0
            if not piece[0].strip():
                paragraph = len(run) + 1  # what follows the blank line is a new paragraph
            run.append(piece)
    if run:
        runs.append(run)
    return runs


def _size(run: list[tuple[str, bool]]) -> int:
    return len("\n".join(text for text, _ in run))
