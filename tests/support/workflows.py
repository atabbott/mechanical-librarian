"""Read a workflow's steps, and the commands each one runs, from its text."""

from __future__ import annotations


def workflow_steps(source: str) -> tuple[tuple[str, str], ...]:
    """Pair each `- name:` step with its own body, stopping at the next job.

    A step's body ends at the next step or at the next top-level job key, so a
    step never inherits the following job's header and cannot be credited with
    a command it does not run.
    """

    steps: list[tuple[str, list[str]]] = []
    collecting = False
    for line in source.splitlines():
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())
        if stripped and indent <= 2 and not stripped.startswith("- "):
            collecting = False
            continue
        if stripped.startswith("- name: "):
            steps.append((stripped.removeprefix("- name: "), []))
            collecting = True
            continue
        if collecting:
            steps[-1][1].append(line)
    return tuple((name, "\n".join(body)) for name, body in steps)


def step_commands(body: str) -> tuple[str, ...]:
    """Every shell command one step runs, honouring the YAML block style.

    The style decides what a command is, so it cannot be guessed. A literal
    `|` block runs one command per line, while a folded `>` or `>-` block is a
    single command spread over several lines -- reading a folded block by line
    would report `python3` as a command of its own and demand a table row for
    it.
    """

    lines = body.splitlines()
    for position, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith("run:"):
            continue
        inline = stripped.removeprefix("run:").strip()
        indent = len(line) - len(line.lstrip())
        block: list[str] = []
        for following in lines[position + 1 :]:
            if not following.strip():
                continue
            if len(following) - len(following.lstrip()) <= indent:
                break
            block.append(following.strip())
        if inline not in {"|", "|-", "|+", ">", ">-", ">+"}:
            return (inline,)
        return (" ".join(block),) if inline.startswith(">") else tuple(block)
    return ()
