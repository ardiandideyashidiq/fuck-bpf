import os
import shutil
import sys
import tempfile
from pathlib import Path

# Allow `python3 scripts/validate.py ...` (as used by pre-commit): when run
# as a plain script, sys.path[0] is this directory, not the repo root, so
# the `scripts` package would not be importable.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import SCRIPT_DIR, reporting
from scripts.core import run_series_steps
from scripts.git_helpers import git


def main() -> int:
    source_root = os.environ.get("FUCK_BPF_SOURCE_ROOT", "")
    if not source_root and len(sys.argv) > 1:
        source_root = sys.argv[1]

    if not source_root:
        reporting.print_line("[bold red]Usage:[/] scripts/validate.py <synced-source-root>")
        return 1

    source_root = os.path.abspath(source_root)
    if not os.path.isdir(source_root):
        reporting.print_line(f"[bold red]Synced source root not found:[/] {source_root}")
        return 1

    exit_code = 0
    for patch_dir in sorted(set(p.parent for p in SCRIPT_DIR.rglob("*.patch"))):
        series_dir = patch_dir.relative_to(SCRIPT_DIR).as_posix()
        series_path = os.path.join(source_root, series_dir)

        if not os.path.isdir(series_path):
            reporting.print_line(f"[bold red]Series missing source repo:[/] {series_dir}")
            exit_code = 1
            continue

        tmpdir = tempfile.mkdtemp(prefix="fuck-bpf-validate-")
        try:
            git("worktree", "add", "--detach", tmpdir, "HEAD", cwd=Path(series_path))
            series_ok = run_series_steps(series_dir, tmpdir, "dry-run")
            if series_ok:
                reporting.print_line(f"[bold green]\u2713[/] Series applies cleanly: {series_dir}")
            else:
                reporting.print_line(f"[bold red]\u2717[/] Series failed: {series_dir}")
                git("am", "--abort", cwd=Path(tmpdir), check=False)
                exit_code = 1
        finally:
            git("worktree", "remove", "--force", tmpdir, cwd=Path(series_path), check=False)
            shutil.rmtree(tmpdir, ignore_errors=True)

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
