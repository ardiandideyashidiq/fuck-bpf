import subprocess
from functools import cache
from pathlib import Path

from scripts import SCRIPT_DIR

_PATCH_FILE_ID_CACHE: dict[tuple[str, int, int], str | None] = {}
_REPO_PATCH_IDS_CACHE: dict[tuple[str, int], tuple[str, frozenset[str]]] = {}


def git(
    *args: str,
    cwd: Path | None = None,
    check: bool = True,
    capture: bool = True,
    input_text: str | None = None,
) -> subprocess.CompletedProcess:
    cmd = ["git"] + list(args)
    kwargs: dict = {}
    if cwd:
        kwargs["cwd"] = str(cwd)
    if capture:
        kwargs["capture_output"] = True
        kwargs["text"] = True
    if input_text is not None:
        kwargs["input"] = input_text
    result = subprocess.run(cmd, **kwargs)
    if check and result.returncode != 0:
        err = result.stderr.strip() if result.stderr else "unknown error"
        raise RuntimeError(f"git {' '.join(args)} failed: {err}")
    return result


def patch_id_for_file(patch: Path) -> str | None:
    try:
        st = patch.stat()
    except OSError:
        return None
    cache_key = (str(patch), st.st_mtime_ns, st.st_size)
    if cache_key in _PATCH_FILE_ID_CACHE:
        return _PATCH_FILE_ID_CACHE[cache_key]

    try:
        text = patch.read_text(errors="replace")
    except OSError:
        _PATCH_FILE_ID_CACHE[cache_key] = None
        return None

    result = git("patch-id", "--stable", cwd=Path.cwd(), capture=True, check=False, input_text=text)
    if result.returncode != 0:
        _PATCH_FILE_ID_CACHE[cache_key] = None
        return None
    pid = result.stdout.strip().split()[0] if result.stdout.strip() else None
    _PATCH_FILE_ID_CACHE[cache_key] = pid
    return pid


def _head_sha(repo_dir: str) -> str | None:
    result = git("rev-parse", "HEAD", cwd=Path.cwd() / repo_dir, capture=True, check=False)
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _compute_patch_ids(repo_path: Path, log_args: list[str]) -> frozenset[str]:
    log_proc = subprocess.run(
        ["git", "log", *log_args, "-p", "--format=commit %H"],
        cwd=repo_path,
        capture_output=True,
        check=False,
    )
    if log_proc.returncode != 0 or not log_proc.stdout:
        return frozenset()

    pid_proc = subprocess.run(
        ["git", "patch-id", "--stable"],
        cwd=repo_path,
        input=log_proc.stdout,
        capture_output=True,
        check=False,
    )
    if pid_proc.returncode != 0:
        return frozenset()

    return frozenset(
        parts[0] for line in pid_proc.stdout.decode(errors="replace").splitlines() if (parts := line.split())
    )


def repo_patch_ids(repo_dir: str, max_count: int = 200) -> frozenset[str]:
    """Batch-compute stable patch-ids for the last `max_count` commits.

    Runs a single `git log -p` piped into a single `git patch-id --stable`
    process instead of spawning two subprocesses per commit. When HEAD advances
    linearly (e.g. after applying a patch in the same series), only the new
    commits in `prev_head..HEAD` are hashed and merged into the cache.
    """
    repo_path = Path.cwd() / repo_dir
    if not repo_path.is_dir():
        return frozenset()
    head = _head_sha(repo_dir)
    if not head:
        return frozenset()

    cache_key = (str(repo_path.resolve()), max_count)
    cached = _REPO_PATCH_IDS_CACHE.get(cache_key)
    if cached is not None:
        prev_head, prev_ids = cached
        if prev_head == head:
            return prev_ids
        is_anc = git("merge-base", "--is-ancestor", prev_head, head, cwd=repo_path, capture=True, check=False)
        if is_anc.returncode == 0:
            delta_ids = _compute_patch_ids(repo_path, [f"{prev_head}..{head}"])
            merged = prev_ids | delta_ids
            _REPO_PATCH_IDS_CACHE[cache_key] = (head, merged)
            return merged

    ids = _compute_patch_ids(repo_path, [f"-n{max_count}", head])
    _REPO_PATCH_IDS_CACHE[cache_key] = (head, ids)
    return ids


@cache
def patch_id_for_commit(repo_dir: str, commit: str) -> str | None:
    cmd = ["git", "show", "--format=", commit]
    result = subprocess.run(cmd, cwd=Path.cwd() / repo_dir, capture_output=True, check=False)
    if result.returncode != 0:
        return None
    pid = subprocess.run(
        ["git", "patch-id", "--stable"],
        cwd=Path.cwd(),
        capture_output=True,
        input=result.stdout,
        check=False,
    )
    if pid.returncode != 0:
        return None
    return pid.stdout.decode(errors="replace").strip().split()[0] if pid.stdout.strip() else None


def is_patch_in_commit(repo_dir: str, patch: Path, commit: str) -> bool:
    commit_pid = patch_id_for_commit(repo_dir, commit)
    patch_pid = patch_id_for_file(patch)
    return bool(commit_pid and patch_pid and commit_pid == patch_pid)


def is_series_patch_in_repo(repo_dir: str, series_dir: str, commit: str) -> bool:
    for patch in sorted((SCRIPT_DIR / series_dir).glob("*.patch")):
        if is_patch_in_commit(repo_dir, patch, commit):
            return True
    return False


def is_patch_applied(repo_dir: str, patch: Path, series_dir: str) -> bool:
    repo_path = Path.cwd() / repo_dir
    result = git("apply", "--reverse", "--check", str(patch), cwd=repo_path, capture=True, check=False)
    if result.returncode == 0:
        return True
    patch_pid = patch_id_for_file(patch)
    if not patch_pid:
        return False
    # Fast batched lookup against the last 200 commits.
    return patch_pid in repo_patch_ids(repo_dir, max_count=200)
