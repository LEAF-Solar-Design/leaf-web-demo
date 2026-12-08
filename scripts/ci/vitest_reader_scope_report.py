"""Report reader classification against the tracked web working tree."""
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

# Running the report must not add cache files to the measured tree.
sys.dont_write_bytecode = True

from vitest_related_selection import SOURCE_SUFFIXES, is_test_path, select

VITEST_SPEC = re.compile(r"web/src/.*\.test\.(?:js|jsx)$")


def main():
    repo = Path(__file__).resolve().parents[2]
    inventory = subprocess.run(
        ["git", "ls-files", "-z"], cwd=repo,
        check=True, capture_output=True, text=True, encoding="utf-8", timeout=30)
    tracked = [path for path in inventory.stdout.split("\0") if path]
    sources = {path: (repo / path).read_text(encoding="utf-8") for path in tracked
               if path.startswith("web/") and PurePosixPath(path).suffix.lower() in SOURCE_SUFFIXES}
    decision = select("0" * 40, ["web/src/App.jsx"], sources, tracked=tracked)
    for key in ("reader_count", "reader_scoped_count", "reader_always_count"):
        print(f"{key}={decision[key]}")
    # A change no reader targets leaves exactly the always-on readers as inputs;
    # count the Vitest specs among them (each runs on every related PR).
    probe = "web/src/__reader_scope_probe__.js"
    unrelated = select("0" * 40, [probe], {**sources, probe: "export {}"},
                       tracked=[*tracked, probe])
    always_specs = [path for path in unrelated["inputs"]
                    if VITEST_SPEC.match("web/" + path) and is_test_path(path)]
    print(f"always_vitest_spec_count={len(always_specs)}")


if __name__ == "__main__":
    main()
