"""Report reader classification against the tracked web working tree."""
import subprocess
import sys
from pathlib import Path, PurePosixPath

# Running the report must not add cache files to the measured tree.
sys.dont_write_bytecode = True

from vitest_related_selection import SOURCE_SUFFIXES, select


def main():
    repo = Path(__file__).resolve().parents[2]
    inventory = subprocess.run(
        ["git", "ls-files", "-z", "--", "web/"], cwd=repo,
        check=True, capture_output=True, text=True, encoding="utf-8", timeout=30)
    sources = {path: (repo / path).read_text(encoding="utf-8")
               for path in inventory.stdout.split("\0") if path
               and PurePosixPath(path).suffix.lower() in SOURCE_SUFFIXES}
    decision = select("0" * 40, ["web/src/App.jsx"], sources)
    for key in ("reader_count", "reader_fixed_count", "reader_always_count"):
        print(f"{key}={decision[key]}")


if __name__ == "__main__":
    main()
