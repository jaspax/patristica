"""Restricted operations for the unattended omp coordinator."""

import json
import shlex
import subprocess
import sys
from fnmatch import fnmatchcase
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def permitted(kind, value):
    rules = json.loads((ROOT / ".claude/settings.json").read_text())["permissions"]

    def matches(rule):
        if not rule.startswith(kind + "("):
            return False
        pattern = rule[len(kind) + 1:-1]
        if pattern.endswith(":*"):
            return value == pattern[:-2] or value.startswith(pattern[:-2] + " ")
        return fnmatchcase(value, pattern)

    return not any(map(matches, rules["deny"])) and any(map(matches, rules["allow"]))


def checked_path(name, kind):
    path = (ROOT / name).resolve()
    if not permitted(kind, str(path.relative_to(ROOT))):
        raise PermissionError(name)
    return path


def run(args):
    if "command" not in args:
        path = checked_path(args["path"], "Edit" if "old" in args else "Write")
        text = args["text"]
        if "old" in args:
            source = path.read_text()
            if not args["old"] or source.count(args["old"]) != 1:
                raise ValueError("Expected one exact match")
            text = source.replace(args["old"], text)
        path.write_text(text)
        return 0

    # Never evaluate shell syntax. Support only the skill's log redirection.
    argv = shlex.split(args["command"])
    output = None
    if len(argv) >= 3 and argv[-2] == ">":
        output = checked_path(argv[-1], "Write")
        argv = argv[:-2]
    if (not permitted("Bash", " ".join(argv)) or argv[0] == "awk"
            or any(arg in {"--amend", "--force", "-f"} for arg in argv)
            and argv[:2] != ["git", "worktree"]):
        raise PermissionError("Command outside nightly policy")
    if argv[:7] == ["uv", "--directory", ".claude/worktrees/nightly-mt", "run",
                    "python", "-m", "scripts.machine_translate"] and argv[7:8] == ["translate"]:
        if "--model" not in argv or argv[argv.index("--model") + 1:] != ["local-sol"]:
            raise PermissionError("End translation commands with --model local-sol")
        # Until origin/master includes local-sol, use the launcher's translation
        # scripts with the worktree's patristica package, data and environment.
        worker = ROOT / argv[2] / "scripts/machine_translate.py"
        if "local-sol" not in worker.read_text():
            argv[5:7] = ["-c", "import runpy, scripts; "
                         "scripts.__path__.insert(0, '../../../scripts'); "
                         "runpy.run_module('scripts.machine_translate', run_name='__main__')"]
    if output:
        with output.open("w") as stream:
            return subprocess.call(argv, stdout=stream, cwd=ROOT)
    return subprocess.call(argv, cwd=ROOT)


if __name__ == "__main__":
    sys.exit(run(json.load(sys.stdin)))
