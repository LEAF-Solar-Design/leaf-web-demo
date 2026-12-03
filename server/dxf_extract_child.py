"""Bound the upload intake parser's memory and lifetime in a separate process."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

# Isolated mode omits the script directory. Only this script's own directory
# is needed, never the scratch cwd or an inherited PYTHONPATH.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import dwg_convert


_DEFAULT_MEM = 1_610_612_736
_DEFAULT_TIMEOUT = 300.0
_DEFAULT_INTAKE_MAX = 134_217_728
_PARSE_ERROR = 2
_MEMORY_ERROR = 3
_INTERNAL_ERROR = 4


class ParseLimitError(Exception):
    """Structured parser failure for the upload marker."""

    def __init__(self, error_code: str, message: str, retryable: bool) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.retryable = retryable


def _positive_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return value if value > 0 else default


def _timeout_s() -> float:
    try:
        value = float(os.environ.get("LEAF_EXTRACT_PARSE_TIMEOUT_S", "300"))
    except ValueError:
        return _DEFAULT_TIMEOUT
    return value if math.isfinite(value) and value > 0 else _DEFAULT_TIMEOUT


def parse_file(path, *, source_name: str,
               include_model_entity_counts: bool = False) -> dict:
    """Read intake from a caged child; never parse drawing bytes in the caller."""
    mem = _positive_int("LEAF_EXTRACT_PARSE_MEM_BYTES", _DEFAULT_MEM)
    intake_max = _positive_int("LEAF_EXTRACT_INTAKE_MAX_BYTES", _DEFAULT_INTAKE_MAX)
    timeout = _timeout_s()
    caged = all(shutil.which(tool) for tool in ("prlimit", "setpriv"))
    if dwg_convert.cage_required() and not caged:
        raise ParseLimitError(
            "INTERNAL", "drawing reader is unavailable: its sandbox is not present", False)
    prefix = ([
        "prlimit", f"--as={mem}", f"--cpu={math.ceil(timeout + 1)}",
        "--core=0", "--nofile=64", f"--fsize={intake_max + 4096}",
        "--", "setpriv", "--no-new-privs", "--inh-caps=-all", "--",
    ] if caged else [])
    argv = prefix + [
        sys.executable, "-I", "-B", str(Path(__file__).resolve()),
        os.path.abspath(path), source_name, "1" if include_model_entity_counts else "0",
    ]

    def too_large(cap: int, kind: str) -> ParseLimitError:
        return ParseLimitError(
            "BAD_PARAMS", f"drawing is too large to read within the "
            f"{cap / (1024 * 1024):g} MiB {kind} cap", False)

    with tempfile.TemporaryDirectory(prefix="dxf-parse-") as scratch:
        out = Path(scratch) / "intake.json"
        try:
            proc = subprocess.Popen(
                argv, cwd=scratch, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env=dwg_convert.parser_child_env())
        except OSError as exc:
            raise ParseLimitError(
                "INTERNAL", "could not start the drawing reader", False) from exc
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise ParseLimitError(
                "TIMEOUT", f"drawing reader did not finish within its "
                f"{timeout:g} s budget", False) from None
        if proc.returncode == _MEMORY_ERROR or proc.returncode < 0:
            raise too_large(mem, "memory")
        try:
            if out.is_file() and out.stat().st_size > intake_max:
                raise too_large(intake_max, "intake")
            if proc.returncode == _PARSE_ERROR:
                import dxf_intake
                with (Path(scratch) / "parse-error.txt").open("rb") as fh:
                    message = fh.read(4096).decode("utf-8", errors="replace")
                raise dxf_intake.DxfParseError(message)
            if proc.returncode != 0:
                raise ParseLimitError(
                    "INTERNAL", "drawing reader failed", False)
            with out.open("rb") as fh:
                payload = fh.read(intake_max + 1)
            if len(payload) > intake_max:
                raise too_large(intake_max, "intake")
            intake = json.loads(payload)
            if not isinstance(intake, dict):
                raise ValueError("intake must be an object")
            return intake
        except (OSError, ValueError) as exc:
            # DxfParseError is a ValueError, and must retain its exact message.
            import dxf_intake
            if isinstance(exc, dxf_intake.DxfParseError):
                raise
            raise ParseLimitError(
                "INTERNAL", "drawing reader returned invalid intake", False) from exc


def _child_main() -> int:
    try:
        import dxf_intake
        try:
            intake = dxf_intake.parse_dxf_file(
                Path(sys.argv[1]), source_name=sys.argv[2],
                include_model_entity_counts=sys.argv[3] == "1")
        except dxf_intake.DxfParseError as exc:
            Path("parse-error.txt").write_bytes(str(exc).encode("utf-8")[:4096])
            return _PARSE_ERROR
        Path("intake.json").write_bytes(
            json.dumps(intake, separators=(",", ":")).encode("utf-8"))
        return 0
    except MemoryError:
        return _MEMORY_ERROR
    except Exception:
        return _INTERNAL_ERROR


if __name__ == "__main__":
    sys.exit(_child_main())
