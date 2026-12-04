#!/usr/bin/env python3
"""VOID pool compute job types (Ably migration, Increment 3).

The pool's compute kind is a CLOSED allow-list of three pure text
functions. There is no shell, no eval, no file or network access —
a compute job can only ever run one of these. Anything else is
refused with ComputeRefused and the exact refusal string below
(every member refuses identically, including job_type "shell").

Split/merge contract: a requester may split a text with
split_text() and fan the chunks out to several members; merging
the per-chunk results with merge_results() must reproduce
run_compute() on the whole text EXACTLY, for all three types.
That invariant is what makes a compute batch trustworthy, and the
__main__ self-test asserts it.

Pure stdlib. No I/O outside __main__.
"""

import hashlib
import re

TYPES = ("text-stats", "word-freq", "hash-lines")


class ComputeRefused(Exception):
    """Raised when a compute job_type is not in the allow-list."""


def _refusal(job_type):
    return ("compute refused: job_type %r not in allow-list "
            "(text-stats, word-freq, hash-lines)" % (job_type,))


def run_compute(job_type, text):
    """Run one allow-listed compute type over `text` -> dict.

    Raises ComputeRefused for any other job_type.
    """
    if job_type == "text-stats":
        lines = text.splitlines()
        return {
            "chars": len(text),
            "bytes": len(text.encode("utf-8")),
            "words": len(text.split()),
            "lines": len(lines),
            "nonempty_lines": sum(1 for ln in lines if ln.strip()),
        }
    if job_type == "word-freq":
        counts = {}
        for tok in re.findall(r"\w+", text.lower(), re.UNICODE):
            counts[tok] = counts.get(tok, 0) + 1
        return {
            "counts": counts,
            "distinct": len(counts),
            "total": sum(counts.values()),
        }
    if job_type == "hash-lines":
        lines = text.splitlines()
        return {
            "lines": len(lines),
            "sha256": [hashlib.sha256(ln.encode("utf-8")).hexdigest()
                       for ln in lines],
        }
    raise ComputeRefused(_refusal(job_type))


def _lines_keepends(text):
    """Split `text` into lines, each ending at (and including) a
    "\\n", plus a final partial line if the text does not end with
    one. Cuts happen ONLY immediately after a newline, so chunk
    boundaries never fall inside a line, a word, or a token."""
    if not text:
        return []
    parts = text.split("\n")
    lines = [p + "\n" for p in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def split_text(text, n):
    """Partition `text` into exactly `n` chunks -> [(index, chunk)].

    The concatenation of the chunks is EXACTLY `text`. Cuts are made
    only immediately after a "\\n"; lines are distributed as evenly
    as possible by character count. If `n` exceeds the line count,
    the extra chunks are "".
    """
    if n < 1:
        raise ValueError("split_text: n must be >= 1")
    lines = _lines_keepends(text)
    chunks = [""] * n
    if not lines:
        return list(enumerate(chunks))
    total = sum(len(ln) for ln in lines)
    target = total / float(n)
    idx = 0
    cur = 0
    for ln in lines:
        chunks[idx] += ln
        cur += len(ln)
        if cur >= target and idx < n - 1:
            idx += 1
            cur = 0
    return list(enumerate(chunks))


def merge_results(job_type, parts):
    """Merge per-part results -> the whole-text result.

    `parts` is a list of (part_index, result_dict); parts are
    combined in part-index order regardless of arrival order.

    INVARIANT: merge_results(t, [(i, run_compute(t, c))
    for i, c in split_text(text, n)]) == run_compute(t, text)
    for all three types and every n >= 1.
    """
    if job_type not in TYPES:
        raise ComputeRefused(_refusal(job_type))
    ordered = [res for _i, res in sorted(parts, key=lambda p: p[0])]
    if job_type == "text-stats":
        merged = {"chars": 0, "bytes": 0, "words": 0,
                  "lines": 0, "nonempty_lines": 0}
        for res in ordered:
            for field in merged:
                merged[field] += res[field]
        return merged
    if job_type == "word-freq":
        counts = {}
        for res in ordered:
            for tok, cnt in res["counts"].items():
                counts[tok] = counts.get(tok, 0) + cnt
        return {
            "counts": counts,
            "distinct": len(counts),
            "total": sum(counts.values()),
        }
    # hash-lines
    merged = {"lines": 0, "sha256": []}
    for res in ordered:
        merged["lines"] += res["lines"]
        merged["sha256"].extend(res["sha256"])
    return merged


if __name__ == "__main__":
    samples = [
        "",
        "hello world",
        "hello world\n",
        "one\ntwo\nthree",
        "one\ntwo\nthree\n",
        "\n\n\n",
        "a\n\nb\n\n\nc",
        "no newline at end and several words words words",
        "বাংলা লেখা এখানে\nদ্বিতীয় লাইন বাংলা\nতৃতীয় লাইন\n",
        "mixed English এবং বাংলা একই লাইনে\nsecond line 123 _under_score\n",
        "trailing spaces   \n\ttabs\t\n",
        "x" * 5000 + "\n" + "y" * 3 + "\n" + "z" * 2000,
    ]
    for text in samples:
        for job_type in TYPES:
            whole = run_compute(job_type, text)
            for n in (1, 2, 3, 4, 5, 8):
                chunks = split_text(text, n)
                assert len(chunks) == n, (job_type, n)
                assert "".join(c for _i, c in chunks) == text, \
                    (job_type, n, "concatenation drift")
                merged = merge_results(
                    job_type,
                    [(i, run_compute(job_type, c)) for i, c in chunks])
                assert merged == whole, (job_type, n, text[:40],
                                         merged, whole)
                # Arrival order must not matter.
                shuffled = merge_results(
                    job_type,
                    [(i, run_compute(job_type, c))
                     for i, c in reversed(chunks)])
                assert shuffled == whole, (job_type, n, "order matters")
    # Refusals: anything off the allow-list, "shell" included.
    for bad in ("shell", "exec", "", "TEXT-STATS", None):
        try:
            run_compute(bad, "x")
        except ComputeRefused as e:
            assert str(e) == (
                "compute refused: job_type %r not in allow-list "
                "(text-stats, word-freq, hash-lines)" % (bad,)), str(e)
        else:
            raise AssertionError("no refusal for %r" % (bad,))
        try:
            merge_results(bad, [])
        except ComputeRefused:
            pass
        else:
            raise AssertionError("no merge refusal for %r" % (bad,))
    print("PASS")
