"""Smart, transactional, multi-strategy git patch application engine.

Applies mbox-formatted git patches cleanly even when upstream files have
shifted line numbers, minor whitespace drift, missing index blob SHAs,
or drifted outer context lines — while guaranteeing zero half-applied state
and full commit metadata preservation.
"""

from __future__ import annotations

import logging
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from scripts.git_helpers import git

logger = logging.getLogger("fuck-bpf")

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_PATCH_PREFIX_RE = re.compile(r"^\[PATCH[^\]]*\]\s*")
_AUTHOR_RE = re.compile(r".+<[^>]+>")


@dataclass(frozen=True)
class MboxMetadata:
    author: str | None = None
    date: str | None = None
    subject: str = ""
    body: str = ""

    def commit_message(self) -> str:
        subject = self.subject.strip()
        body = self.body.strip()
        if body:
            return f"{subject}\n\n{body}\n"
        return f"{subject}\n"


@dataclass
class Hunk:
    header: str
    lines: list[str] = field(default_factory=list)

    def post_image(self) -> list[str]:
        """Reconstruct contiguous post-image lines (context + added)."""
        out: list[str] = []
        for line in self.lines:
            if line.startswith((" ", "+")):
                out.append(line[1:])
        return out


@dataclass
class FileDiff:
    diff_header: str
    meta_lines: list[str] = field(default_factory=list)
    old_path: str | None = None
    new_path: str | None = None
    deleted: bool = False
    added: bool = False
    hunks: list[Hunk] = field(default_factory=list)

    @property
    def target_path(self) -> str | None:
        return self.new_path or self.old_path

    def render_single_hunk(self, hunk: Hunk) -> str:
        """Render a standalone unified diff containing only this hunk."""
        parts = [self.diff_header]
        parts.extend(self.meta_lines)
        parts.append(hunk.header)
        parts.extend(hunk.lines)
        return "\n".join(parts) + "\n"

    def render_full(self) -> str:
        """Render the complete unified diff for this single file."""
        parts = [self.diff_header]
        parts.extend(self.meta_lines)
        for hunk in self.hunks:
            parts.append(hunk.header)
            parts.extend(hunk.lines)
        return "\n".join(parts) + "\n"


@dataclass(frozen=True)
class ApplyOutcome:
    ok: bool
    strategy: str
    duplicate: bool = False
    detail: str = ""


def parse_mbox_metadata(text: str, fallback_subject: str = "Apply patch") -> MboxMetadata:
    """Parse From, Date, Subject (including folded lines), and commit body."""
    lines = text.splitlines()
    author: str | None = None
    date: str | None = None
    subject_parts: list[str] = []
    in_subject = False
    header_end = 0

    for idx, line in enumerate(lines):
        if idx == 0 and line.startswith("From "):
            continue
        if line == "":
            header_end = idx + 1
            break
        if in_subject and line[:1] in (" ", "\t"):
            subject_parts.append(line.strip())
            continue
        in_subject = False
        if line.startswith("From: "):
            author = line[6:].strip()
        elif line.startswith("Date: "):
            date = line[6:].strip()
        elif line.startswith("Subject: "):
            subject_parts.append(line[9:].strip())
            in_subject = True
    else:
        header_end = len(lines)

    raw_subject = " ".join(subject_parts)
    subject = _PATCH_PREFIX_RE.sub("", raw_subject).strip() or fallback_subject

    body_lines: list[str] = []
    for line in lines[header_end:]:
        if line == "---" or line.startswith("diff --git "):
            break
        body_lines.append(line)

    body = "\n".join(body_lines).strip()
    return MboxMetadata(author=author, date=date, subject=subject, body=body)


def parse_unified_diff(text: str) -> list[FileDiff]:
    """Parse all file diffs and hunks from a patch or mbox string."""
    files: list[FileDiff] = []
    current_file: FileDiff | None = None
    current_hunk: Hunk | None = None
    in_diff = False
    rem_old = 0
    rem_new = 0

    for line in text.splitlines():
        if line.startswith("diff --git "):
            current_file = FileDiff(diff_header=line)
            parts = line.split()
            if len(parts) >= 4:
                if parts[2].startswith("a/"):
                    current_file.old_path = parts[2][2:]
                if parts[3].startswith("b/"):
                    current_file.new_path = parts[3][2:]
            files.append(current_file)
            current_hunk = None
            in_diff = True
            rem_old = 0
            rem_new = 0
            continue

        if not in_diff or current_file is None:
            continue

        # Only treat "-- " as the mbox signature separator when not inside an
        # incomplete hunk (otherwise it is a removed line whose content is "- ").
        if line == "-- " and (current_hunk is None or (rem_old <= 0 and rem_new <= 0)):
            break

        hunk_match = _HUNK_HEADER_RE.match(line)
        if hunk_match:
            rem_old = int(hunk_match.group(2)) if hunk_match.group(2) is not None else 1
            rem_new = int(hunk_match.group(4)) if hunk_match.group(4) is not None else 1
            current_hunk = Hunk(header=line)
            current_file.hunks.append(current_hunk)
            continue

        if current_hunk is None:
            current_file.meta_lines.append(line)
            if line.startswith("new file mode "):
                current_file.added = True
            elif line.startswith("deleted file mode "):
                current_file.deleted = True
            elif line.startswith("--- "):
                src = line[4:].strip()
                if src == "/dev/null":
                    current_file.added = True
                elif src.startswith("a/"):
                    current_file.old_path = src[2:]
            elif line.startswith("+++ "):
                dst = line[4:].strip()
                if dst == "/dev/null":
                    current_file.deleted = True
                elif dst.startswith("b/"):
                    current_file.new_path = dst[2:]
        else:
            if line.startswith((" ", "+", "-", "\\")):
                current_hunk.lines.append(line)
                if line.startswith(" "):
                    rem_old -= 1
                    rem_new -= 1
                elif line.startswith("-"):
                    rem_old -= 1
                elif line.startswith("+"):
                    rem_new -= 1
            else:
                # Unexpected line outside hunk body ends this hunk cleanly.
                current_hunk = None

    return files


def is_hunk_post_image_present(repo_dir: str, file_diff: FileDiff, hunk: Hunk) -> bool:
    """Return True if this hunk's post-image appears contiguously in target."""
    if file_diff.deleted:
        target_name = file_diff.old_path or file_diff.new_path
        if not target_name:
            return False
        return not (Path(repo_dir) / target_name).exists()

    target_name = file_diff.target_path
    if not target_name:
        return False

    target = Path(repo_dir) / target_name
    if not target.exists():
        return False

    post_lines = hunk.post_image()
    if not post_lines:
        # Delete-only hunk with zero context cannot be safely verified as
        # already present via substring search; let git apply decide instead.
        return False

    try:
        content_lines = target.read_text(errors="replace").splitlines()
    except OSError:
        return False

    width = len(post_lines)
    if width > len(content_lines):
        return False
    return any(content_lines[i : i + width] == post_lines for i in range(len(content_lines) - width + 1))


def is_patch_change_already_present(repo_dir: str, patch: Path) -> bool:
    """True only if every hunk's post-image is present *in context*.

    Reconstructs each hunk's post-image (context + added lines, in order) and
    requires it as a contiguous run in the target file. False negatives mean
    "needs regeneration", which is the safe failure mode.
    """
    try:
        text = patch.read_text(errors="replace")
    except OSError:
        return False

    files = parse_unified_diff(text)
    if not files:
        return True

    for fdiff in files:
        if fdiff.deleted:
            target_name = fdiff.old_path or fdiff.new_path
            if target_name and (Path(repo_dir) / target_name).exists():
                return False
            continue
        target_name = fdiff.target_path
        if not target_name or not (Path(repo_dir) / target_name).exists():
            return False
        if not fdiff.hunks:
            # Pure mode-change or rename without hunks cannot be verified by
            # post-image text matching alone.
            return False
        for hunk in fdiff.hunks:
            if not is_hunk_post_image_present(repo_dir, fdiff, hunk):
                return False
    return True


def _reset_staged_and_worktree(repo: Path) -> None:
    """Cleanly roll back any partial index/working-tree edits from git apply."""
    git("reset", "--hard", "HEAD", cwd=repo, check=False, capture=True)
    git("clean", "-fd", cwd=repo, check=False, capture=True)


def _has_staged_changes(repo: Path) -> bool:
    res = git("diff", "--cached", "--quiet", cwd=repo, check=False, capture=True)
    return res.returncode == 1


def _commit_staged(repo: Path, metadata: MboxMetadata) -> bool:
    cmd = ["git", "commit", "--no-verify", "-m", metadata.commit_message()]
    if metadata.author:
        if _AUTHOR_RE.fullmatch(metadata.author.strip()):
            cmd.extend(["--author", metadata.author.strip()])
        else:
            logger.debug("Skipping malformed mbox author header: %r", metadata.author)
    if metadata.date:
        cmd.extend(["--date", metadata.date])
    res = subprocess.run(cmd, cwd=str(repo), capture_output=True, text=True, check=False)
    if res.returncode != 0:
        logger.debug("git commit failed: %s", res.stderr.strip())
        return False
    return True


def _try_git_apply(repo: Path, args: list[str], patch_input: str | None = None, patch_path: Path | None = None) -> bool:
    cmd = ["git", "apply", "--index", "--recount", *args]
    if patch_path is not None:
        cmd.append(str(patch_path))
    res = subprocess.run(
        cmd,
        cwd=str(repo),
        input=patch_input,
        capture_output=True,
        text=True,
        check=False,
    )
    return res.returncode == 0


_APPLY_STRATEGIES: tuple[tuple[str, list[str]], ...] = (
    ("apply-exact", []),
    ("apply-whitespace", ["--ignore-space-change", "--ignore-whitespace"]),
    ("apply-context-2", ["-C2"]),
    ("apply-context-1", ["-C1"]),
    ("apply-context-1-ws", ["-C1", "--ignore-space-change", "--ignore-whitespace"]),
)


def _try_per_hunk(repo: Path, files: list[FileDiff]) -> tuple[bool, int, int]:
    """Attempt to apply each hunk individually with progressive tolerance.

    Returns (success, applied_count, already_present_count).
    Rolls back completely if any hunk fails.
    """
    applied = 0
    already = 0
    total_hunks = sum(len(f.hunks) for f in files)
    if total_hunks == 0:
        return False, 0, 0

    for fdiff in files:
        # Splitting a newly-added or deleted file into individual hunks emits
        # duplicate `new file mode` / `deleted file mode` headers that fail
        # after the first hunk; handle those files as a single unit.
        if fdiff.added or fdiff.deleted:
            all_present = (
                all(is_hunk_post_image_present(str(repo), fdiff, h) for h in fdiff.hunks) if fdiff.hunks else False
            )
            if fdiff.deleted and fdiff.old_path and not (repo / fdiff.old_path).exists():
                already += max(len(fdiff.hunks), 1)
                continue
            if all_present and fdiff.hunks:
                already += len(fdiff.hunks)
                continue
            file_patch = fdiff.render_full()
            file_ok = False
            for _name, flags in _APPLY_STRATEGIES:
                if _try_git_apply(repo, flags, patch_input=file_patch):
                    file_ok = True
                    applied += max(len(fdiff.hunks), 1)
                    break
            if not file_ok:
                _reset_staged_and_worktree(repo)
                return False, 0, 0
            continue

        for hunk in fdiff.hunks:
            if is_hunk_post_image_present(str(repo), fdiff, hunk):
                already += 1
                continue

            hunk_patch = fdiff.render_single_hunk(hunk)
            hunk_ok = False
            for _name, flags in _APPLY_STRATEGIES:
                if _try_git_apply(repo, flags, patch_input=hunk_patch):
                    hunk_ok = True
                    applied += 1
                    break

            if not hunk_ok:
                _reset_staged_and_worktree(repo)
                return False, 0, 0

    return True, applied, already


def apply_patch_smart(repo_dir: str, patch: Path) -> ApplyOutcome:
    """Apply a patch using a clean, transactional multi-strategy ladder.

    Strategies (strictest first):
      1. am-3way            — native `git am -3` (true 3-way merge when blobs exist)
      2. apply-exact        — `git apply --index --recount` (handles line shifts)
      3. apply-whitespace   — ignores whitespace / tab-space drift
      4. apply-context-2    — tolerates 1 drifted outer context line
      5. apply-context-1    — tolerates 2 drifted outer context lines
      6. apply-context-1-ws — reduced context + whitespace tolerance
      7. per-hunk           — skips already-present hunks, applies remaining ones
                              with full rollback if any single hunk fails.
    """
    repo = Path(repo_dir)
    head_before = git("rev-parse", "HEAD", cwd=repo, check=False).stdout.strip()

    # 1. Preferred native path: git am -3 (preserves exact commit info + 3-way merge).
    am_res = git("am", "-3", str(patch), cwd=repo, check=False, capture=True)
    if am_res.returncode == 0:
        head_after = git("rev-parse", "HEAD", cwd=repo, check=False).stdout.strip()
        if head_after == head_before:
            return ApplyOutcome(ok=True, strategy="am-3way", duplicate=True)
        return ApplyOutcome(ok=True, strategy="am-3way")

    git("am", "--abort", cwd=repo, check=False, capture=True)

    # Read once for metadata + fallback parsing.
    try:
        patch_text = patch.read_text(errors="replace")
    except OSError as exc:
        return ApplyOutcome(ok=False, strategy="none", detail=str(exc))

    metadata = parse_mbox_metadata(patch_text, fallback_subject=patch.stem)

    # 2..6. Whole-patch progressive fallback ladder.
    for strategy_name, flags in _APPLY_STRATEGIES:
        if _try_git_apply(repo, flags, patch_path=patch):
            if not _has_staged_changes(repo):
                return ApplyOutcome(ok=True, strategy=strategy_name, duplicate=True)
            if _commit_staged(repo, metadata):
                return ApplyOutcome(ok=True, strategy=strategy_name)
            _reset_staged_and_worktree(repo)
            return ApplyOutcome(ok=False, strategy=strategy_name, detail="failed to commit staged changes")

    # 7. Per-hunk fallback for partially applied or mixed-drift patches.
    files = parse_unified_diff(patch_text)
    if sum(len(f.hunks) for f in files) > 1:
        ok, applied_count, already_count = _try_per_hunk(repo, files)
        if ok:
            if applied_count == 0 or not _has_staged_changes(repo):
                _reset_staged_and_worktree(repo)
                return ApplyOutcome(
                    ok=True,
                    strategy="per-hunk",
                    duplicate=True,
                    detail=f"{already_count} already present",
                )
            if _commit_staged(repo, metadata):
                return ApplyOutcome(
                    ok=True,
                    strategy="per-hunk",
                    detail=f"{applied_count} applied, {already_count} already present",
                )
            _reset_staged_and_worktree(repo)
            return ApplyOutcome(ok=False, strategy="per-hunk", detail="failed to commit staged changes")

    return ApplyOutcome(ok=False, strategy="none", detail=am_res.stderr.strip() or "all apply strategies failed")
