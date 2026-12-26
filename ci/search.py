"""Evaluate the current and baseline rankers on identical synthetic responses."""

import json
import sys
from pathlib import Path

from soul_search.soulseek import rank

# Candidate order deliberately favours the wrong result in ambiguous cases.
CASES = [
    ("Artist - Song", ["Artist - Song (Remix).flac", "Artist - Song.mp3"], 1),
    ("Artist - Song", ["Artist/Other - Song.flac", "Artist - Song.flac"], 1),
    ("Artist - Song Live", ["Artist - Song.mp3", "Artist - Song Live.mp3"], 1),
    ("Song", ["Artist - Song.mp3", "Artist - Song.flac"], 1),
    ("Ежик", ["Ежик Live.flac", "Ёжик.mp3"], 1),
    ("Artist - D", ["Artist - D Remix.flac", "Artist - D.mp3"], 1),
    ("Unknown", ["Nothing.mp3"], None),
    ("/album Artist - Album", ["Artist - Album/01.mp3"], None),
    ("/album Album", ["Album/01.mp3", "Album/02.mp3"], 0),
]


def evaluate():
    scores = []
    for query, options, index in CASES:
        files = [{"filename": name, "size": 10} for name in options]
        expected = options[index] if index is not None else None
        results = rank(
            [{"username": "fixture", "files": files}],
            query.removeprefix("/album "),
            query.startswith("/album "),
        )
        top = results[0].file["filename"] if results else None
        scores.append({"query": query, "top": top, "expected": expected, "ok": top == expected})
    return scores


if __name__ == "__main__":
    scores = evaluate()
    if len(sys.argv) == 1:
        print(json.dumps(scores))
    else:
        baseline = json.loads(Path(sys.argv[1]).read_text())
        print("### Search evaluation\n\n| Query | Previous | Current | Expected |\n|---|---|---|---|")
        for before, after in zip(baseline, scores, strict=True):
            print(f"| {after['query']} | {before['top']} | {after['top']} | {after['expected']} |")
        print(f"\nPassed {sum(row['ok'] for row in scores)}/{len(scores)}")
        sys.exit(not all(row["ok"] for row in scores))
