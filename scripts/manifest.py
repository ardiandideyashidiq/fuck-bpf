import logging
import shutil
import tempfile
from pathlib import Path

from scripts import MANIFEST_NAME, SCRIPT_DIR, reporting
from scripts.git_helpers import git, is_patch_applied

logger = logging.getLogger("fuck-bpf")

FAILED_PATCHES: list[str] = []
NOT_NEEDED_PATCHES: list[str] = []
SKIPPED_PATCHES: list[str] = []

# Patches that a series never got to (a sequence stopped at an earlier failure,
# or a choice picked another option). They were never applied and must be
# reported, otherwise a broken series looks like a clean run.
UNREACHED_PATCHES: list[str] = []

SERIES_STATS: dict[str, dict[str, int]] = {}
# Every patch the run actually considered, in order, with its outcome. The
# counts in SERIES_STATS cannot distinguish "already applied" from "never
# applied", which is exactly how patches went missing silently.
PATCH_OUTCOMES: dict[str, str] = {}


def reset_results() -> None:
    FAILED_PATCHES.clear()
    NOT_NEEDED_PATCHES.clear()
    SKIPPED_PATCHES.clear()
    UNREACHED_PATCHES.clear()
    SERIES_STATS.clear()
    PATCH_OUTCOMES.clear()


def record_patch_result(series_dir: str, status: str, patch_rel: str | None = None) -> None:
    if series_dir not in SERIES_STATS:
        SERIES_STATS[series_dir] = {"applied": 0, "skipped": 0, "failed": 0, "not_needed": 0}
    SERIES_STATS[series_dir][status] += 1
    if patch_rel is not None:
        PATCH_OUTCOMES[patch_rel] = status


def mark_failed(patch_rel: str) -> None:
    FAILED_PATCHES.append(patch_rel)


def mark_not_needed(patch_rel: str) -> None:
    NOT_NEEDED_PATCHES.append(patch_rel)


def mark_skipped(patch_rel: str) -> None:
    SKIPPED_PATCHES.append(patch_rel)


def mark_unreached(patch_rel: str) -> None:
    if patch_rel not in UNREACHED_PATCHES:
        UNREACHED_PATCHES.append(patch_rel)


def _patch_change_already_present(repo_dir: str, patch: Path) -> bool:
    """True only if every hunk's post-image is present *in context*.

    The previous check -- "all added lines occur somewhere in the file, or
    all removed lines are absent" -- misclassified stale patches as already
    applied whenever an added line happened to exist elsewhere in the file
    (e.g. the same kernel_config string in another vintf matrix block), so
    `git am` skipped them silently and the change was lost.

    Instead, reconstruct each hunk's post-image (context + added lines, in
    order) and require it as a contiguous run in the target file. That is
    weaker than `git apply --reverse --check` (already tried by the caller:
    it tolerates the removed lines being gone even if surrounding context
    has since drifted elsewhere in the hunk), but far stronger than a
    whole-file substring test. False negatives here just mean "needs
    regeneration", which is the safe failure mode.
    """
    try:
        text = patch.read_text()
    except OSError:
        return False
    current_file = None
    deleted: set[str] = set()
    hunks: dict[str, list[list[str]]] = {}
    current_hunk: list[str] | None = None
    for line in text.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 3 and parts[2].startswith("a/"):
                current_file = parts[2][2:]
            current_hunk = None
            continue
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target == "/dev/null" and current_file is not None:
                deleted.add(current_file)
                hunks.pop(current_file, None)
                current_file = None
                current_hunk = None
            elif target.startswith("b/"):
                current_file = target[2:]
                hunks.setdefault(current_file, [])
                current_hunk = None
            continue
        if current_file is None:
            continue
        if line.startswith("@@"):
            current_hunk = []
            hunks[current_file].append(current_hunk)
        elif current_hunk is not None and line.startswith(" "):
            current_hunk.append(line[1:])
        elif current_hunk is not None and line.startswith("+"):
            current_hunk.append(line[1:])
        elif line.startswith("\\"):
            continue
    for filepath, file_hunks in hunks.items():
        target = Path(repo_dir) / filepath
        if filepath in deleted:
            if target.exists():
                return False
            continue
        if not target.exists():
            return False
        try:
            content_lines = target.read_text().splitlines()
        except OSError:
            return False
        for hunk in file_hunks:
            if not hunk:
                continue
            width = len(hunk)
            if not any(content_lines[i : i + width] == hunk for i in range(len(content_lines) - width + 1)):
                return False
    return True


def print_failures() -> int:
    if UNREACHED_PATCHES:
        reporting.blank()
        reporting.print_line("[bold red]Patches never applied (series stopped before reaching them):[/]")
        for p in UNREACHED_PATCHES:
            reporting.print_line(f"  ! {p}")
    if NOT_NEEDED_PATCHES:
        reporting.blank()
        reporting.print_line("[bold cyan]Patches not needed for this AOSP version:[/]")
        for p in NOT_NEEDED_PATCHES:
            reporting.print_line(f"  - {p}")
    if FAILED_PATCHES:
        reporting.blank()
        reporting.print_line("[bold yellow]Patches needing regeneration:[/]")
        for p in FAILED_PATCHES:
            reporting.print_line(f"  x {p}")
    return 0


def print_summary() -> None:
    if not SERIES_STATS:
        _print_skipped_listing()
        return
    reporting.blank()
    reporting.print_line("Patch Series Summary")
    t_a = t_s = t_n = t_f = 0
    for sdir, stats in sorted(SERIES_STATS.items()):
        a = stats.get("applied", 0)
        s = stats.get("skipped", 0)
        n = stats.get("not_needed", 0)
        f = stats.get("failed", 0)
        t_a += a
        t_s += s
        t_n += n
        t_f += f
        reporting.print_line(f"  {sdir}: {a} applied, {s} skipped, {n} not needed, {f} failed")
    reporting.print_line(f"  Total: {t_a} applied, {t_s} skipped, {t_n} not needed, {t_f} failed")
    _print_skipped_listing()


def _print_skipped_listing() -> None:
    """Name every skipped (already-present) patch, not just count it.

    A count alone cannot be checked against anything: a patch that silently
    failed to apply also lands in "skipped" when its change looks present, so
    the listing is the only way to see what was actually left out.
    """
    if not SKIPPED_PATCHES:
        return
    reporting.blank()
    reporting.print_line("Skipped (diff already present, no new commit):")
    for p in SKIPPED_PATCHES:
        reporting.print_line(f"  = {p}")


def unreached_for_series(series_dir: str, all_patches: list[str]) -> list[str]:
    """Patches in a series that produced no outcome this run."""
    return [f"{series_dir}/{p}" for p in all_patches if f"{series_dir}/{p}" not in PATCH_OUTCOMES]


def trim_manifest_line(line: str) -> str:
    return line.split("#")[0].strip()


def run_patch_on_repo(series_dir: str, repo_dir: str, patch_name: str, mode: str) -> bool:
    patch = SCRIPT_DIR / series_dir / patch_name
    patch_rel = f"{series_dir}/{patch_name}"

    if not patch.exists():
        mark_failed(patch_rel)
        if mode != "probe":
            record_patch_result(series_dir, "failed", patch_rel)
        return False

    if is_patch_applied(repo_dir, patch, series_dir):
        if mode != "probe":
            logger.info("Skipping duplicate patch: %s", patch_rel)
            mark_skipped(patch_rel)
            record_patch_result(series_dir, "skipped", patch_rel)
        return True

    head_before = git("rev-parse", "HEAD", cwd=Path(repo_dir), check=False).stdout.strip()
    result = git("am", "-3", str(patch), cwd=Path(repo_dir), check=False, capture=False)
    if result.returncode == 0:
        # git am exits 0 with "No changes -- Patch already applied" when the
        # 3-way merge resolves to the current content. Nothing was committed,
        # so this is a duplicate, not an apply: saying "Applied" claimed work
        # that never happened and hid that the patch is already in the tree.
        head_after = git("rev-parse", "HEAD", cwd=Path(repo_dir), check=False).stdout.strip()
        if head_after == head_before:
            if mode != "probe":
                logger.info("Skipping duplicate patch: %s", patch_rel)
                mark_skipped(patch_rel)
                record_patch_result(series_dir, "skipped", patch_rel)
            return True
        if mode == "apply":
            logger.info("Applied patch: %s", patch_rel)
        elif mode == "dry-run":
            logger.info("Would apply patch: %s", patch_rel)
        if mode != "probe":
            record_patch_result(series_dir, "applied", patch_rel)
        return True

    git("am", "--abort", cwd=Path(repo_dir), check=False, capture=False)
    if mode != "probe":
        check = git("apply", "--check", str(patch), cwd=Path(repo_dir), capture=True, check=False)
        not_needed = False
        if check.returncode != 0 and "already exists in working directory" in check.stderr:
            not_needed = True
        else:
            rev = git("apply", "--reverse", "--check", "-3", str(patch), cwd=Path(repo_dir), capture=True, check=False)
            if rev.returncode == 0:
                not_needed = True
            else:
                not_needed = _patch_change_already_present(repo_dir, patch)
        if not_needed:
            mark_not_needed(patch_rel)
            record_patch_result(series_dir, "not_needed", patch_rel)
            # Not needed is a normal outcome, not a break: carrying on is what
            # lets the rest of the series land. Reporting it stops the series
            # and marked every later patch as unreached.
            return True
        mark_failed(patch_rel)
        record_patch_result(series_dir, "failed", patch_rel)
    return False


def run_patch_sequence(series_dir: str, repo_dir: str, mode: str, *patch_names: str) -> bool:
    # Nothing is marked unreached here: a sequence is also how a choice option
    # is probed, and the option that loses must not report its patches as
    # dropped from a series that never ran them.
    for pn in patch_names:
        if not run_patch_on_repo(series_dir, repo_dir, pn, mode):
            return False
    return True


def probe_option(series_dir: str, repo_dir: str, *patch_names: str) -> bool:
    tmpdir = Path(tempfile.mkdtemp(prefix="fuck-bpf-option-"))
    try:
        git("worktree", "add", str(tmpdir), "HEAD", cwd=Path(repo_dir), capture=False)
        result = run_patch_sequence(series_dir, str(tmpdir), "probe", *patch_names)
        if not result:
            git("am", "--abort", cwd=tmpdir, check=False, capture=False)
        return result
    finally:
        git("worktree", "remove", "--force", str(tmpdir), cwd=Path(repo_dir), check=False, capture=False)
        if tmpdir.exists():
            shutil.rmtree(tmpdir, ignore_errors=True)


def run_patch_choice(series_dir: str, repo_dir: str, mode: str, choice_name: str, *options: str) -> bool:
    for opt_line in options:
        parts = opt_line.strip().split()
        opt_name = parts[0]
        opt_patches = parts[1:]
        if probe_option(series_dir, repo_dir, *opt_patches):
            logger.info("Selected patch option: %s %s %s", series_dir, choice_name, opt_name)
            for i, pn in enumerate(opt_patches):
                if not run_patch_on_repo(series_dir, repo_dir, pn, mode):
                    if mode == "apply":
                        for skipped_over in opt_patches[i + 1 :]:
                            mark_unreached(f"{series_dir}/{skipped_over}")
                    return False
            return True
    mark_failed(f"{series_dir}/{choice_name}")
    return False


def run_manifest_series(series_dir: str, repo_dir: str, mode: str) -> bool:
    manifest = SCRIPT_DIR / series_dir / MANIFEST_NAME
    if not manifest.exists():
        return False

    lines = manifest.read_text().splitlines()
    in_choice = False
    choice_name = ""
    options: list[str] = []
    i = 0
    while i < len(lines):
        line = trim_manifest_line(lines[i])
        i += 1
        if not line:
            continue

        keyword = line.split()[0] if line.split() else ""

        if in_choice:
            if keyword == "option":
                options.append(line[len("option ") :])
                continue
            if keyword == "endchoice":
                if not run_patch_choice(series_dir, repo_dir, mode, choice_name, *options):
                    return False
                in_choice = False
                choice_name = ""
                options = []
                continue
            logger.error("Invalid manifest line in choice %s: %s", manifest, line)
            return False

        if keyword == "patch":
            pn = line[len("patch ") :].strip()
            if not run_patch_on_repo(series_dir, repo_dir, pn, mode):
                return False
        elif keyword == "choice":
            in_choice = True
            choice_name = line[len("choice ") :].strip()
            options = []
        else:
            logger.error("Invalid manifest line in %s: %s", manifest, line)
            return False

    if in_choice:
        logger.error("Unclosed choice in %s: %s", manifest, choice_name)
        return False
    return True
