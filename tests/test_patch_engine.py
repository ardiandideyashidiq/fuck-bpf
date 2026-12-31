import subprocess
from pathlib import Path

from scripts.git_helpers import repo_patch_ids
from scripts.patch_engine import (
    apply_patch_smart,
    is_patch_change_already_present,
    parse_mbox_metadata,
    parse_unified_diff,
)


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=path, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=path, capture_output=True, check=True)
    return path


def _commit(repo: Path, filename: str, content: str, msg: str = "init") -> None:
    (repo / filename).write_text(content)
    subprocess.run(["git", "add", filename], cwd=repo, capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=repo, capture_output=True, check=True)


def test_parse_mbox_metadata_folded_subject_and_body() -> None:
    text = (
        "From 1111111111111111111111111111111111111111 Mon Sep 17 00:00:00 2001\n"
        "From: Jane Doe <jane@example.com>\n"
        "Date: Mon, 1 Jan 2026 12:00:00 +0000\n"
        "Subject: [PATCH 2/5] BpfNetMaps: tolerate missing\n"
        " local network maps\n"
        "\n"
        "First paragraph of body.\n"
        "\n"
        "Signed-off-by: Jane Doe <jane@example.com>\n"
        "---\n"
        " foo.java | 2 +-\n"
    )
    meta = parse_mbox_metadata(text)
    assert meta.author == "Jane Doe <jane@example.com>"
    assert meta.date == "Mon, 1 Jan 2026 12:00:00 +0000"
    assert meta.subject == "BpfNetMaps: tolerate missing local network maps"
    assert "First paragraph of body." in meta.body
    assert "Signed-off-by: Jane Doe" in meta.body


def test_parse_unified_diff_stops_at_mbox_signature() -> None:
    text = (
        "Subject: [PATCH] demo\n\n---\n"
        "diff --git a/a.txt b/a.txt\n"
        "--- a/a.txt\n"
        "+++ b/a.txt\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
        "-- \n"
        "2.46.0\n"
    )
    files = parse_unified_diff(text)
    assert len(files) == 1
    assert files[0].target_path == "a.txt"
    assert len(files[0].hunks) == 1
    assert files[0].hunks[0].lines == ["-old", "+new"]


def test_apply_smart_handles_shifted_lines_without_index_blob(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    # Insert 10 extra lines above the target block so line numbers shift dramatically.
    prefix = "".join(f"extra {i}\n" for i in range(10))
    _commit(repo, "app.cpp", prefix + "alpha\nbeta\ngamma\ndelta\nepsilon\n")

    patch = tmp_path / "0001-shift.patch"
    patch.write_text(
        "From 0000000000000000000000000000000000000000 Mon Sep 17 00:00:00 2001\n"
        "From: Original Author <orig@example.com>\n"
        "Date: Fri, 2 Jan 2026 08:00:00 +0000\n"
        "Subject: [PATCH] update beta\n"
        "\n"
        "Detailed rationale.\n"
        "---\n"
        "diff --git a/app.cpp b/app.cpp\n"
        "index 1111111..2222222 100644\n"
        "--- a/app.cpp\n"
        "+++ b/app.cpp\n"
        "@@ -1,5 +1,5 @@\n"
        " alpha\n"
        "-beta\n"
        "+beta_fixed\n"
        " gamma\n"
        " delta\n"
        " epsilon\n"
        "-- \n"
        "2.46.0\n"
    )

    outcome = apply_patch_smart(str(repo), patch)
    assert outcome.ok is True
    assert outcome.duplicate is False
    assert "beta_fixed\n" in (repo / "app.cpp").read_text()

    log = subprocess.run(
        ["git", "log", "-1", "--format=%an <%ae>|%s"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()
    assert log == "Original Author <orig@example.com>|update beta"


def test_apply_smart_handles_drifted_outer_context_line(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _commit(
        repo,
        "cfg.cpp",
        "top_changed_upstream\nctx1\nctx2\ntarget_old\nctx3\nctx4\nbottom_changed_upstream\n",
    )

    patch = tmp_path / "0001-drift.patch"
    patch.write_text(
        "From 0000000000000000000000000000000000000000 Mon Sep 17 00:00:00 2001\n"
        "From: Drift Author <drift@example.com>\n"
        "Subject: [PATCH] patch with drifted outer context\n"
        "\n"
        "---\n"
        "diff --git a/cfg.cpp b/cfg.cpp\n"
        "--- a/cfg.cpp\n"
        "+++ b/cfg.cpp\n"
        "@@ -1,7 +1,7 @@\n"
        " top_original\n"
        " ctx1\n"
        " ctx2\n"
        "-target_old\n"
        "+target_new\n"
        " ctx3\n"
        " ctx4\n"
        " bottom_original\n"
        "-- \n"
        "2.46.0\n"
    )

    outcome = apply_patch_smart(str(repo), patch)
    assert outcome.ok is True
    assert outcome.duplicate is False
    assert outcome.strategy in {"apply-context-2", "apply-context-1", "apply-context-1-ws"}
    assert "target_new\n" in (repo / "cfg.cpp").read_text()
    assert "top_changed_upstream\n" in (repo / "cfg.cpp").read_text()


def test_apply_smart_handles_whitespace_drift(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _commit(repo, "ws.java", "class A {\n  int  x = 1;\n  int y = 2;\n}\n")

    patch = tmp_path / "0001-ws.patch"
    patch.write_text(
        "From 0000000000000000000000000000000000000000 Mon Sep 17 00:00:00 2001\n"
        "From: WS Author <ws@example.com>\n"
        "Subject: [PATCH] ws tolerant\n"
        "\n"
        "---\n"
        "diff --git a/ws.java b/ws.java\n"
        "--- a/ws.java\n"
        "+++ b/ws.java\n"
        "@@ -1,4 +1,4 @@\n"
        " class A {\n"
        "   int x = 1;\n"
        "-  int y = 2;\n"
        "+  int y = 42;\n"
        " }\n"
        "-- \n"
        "2.46.0\n"
    )

    outcome = apply_patch_smart(str(repo), patch)
    assert outcome.ok is True
    assert outcome.duplicate is False
    assert outcome.strategy == "apply-whitespace"
    assert "int y = 42;" in (repo / "ws.java").read_text()


def test_apply_smart_per_hunk_partial_apply(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    # Hunk 1 is already applied in repo; hunk 2 still needs applying.
    _commit(
        repo,
        "multi.cpp",
        "h1_a\nh1_new\nh1_b\n" + "".join(f"sep {i}\n" for i in range(10)) + "h2_a\nh2_old\nh2_b\n",
    )

    patch = tmp_path / "0001-multi.patch"
    patch.write_text(
        "From 0000000000000000000000000000000000000000 Mon Sep 17 00:00:00 2001\n"
        "From: Multi Author <multi@example.com>\n"
        "Subject: [PATCH] partial multi-hunk\n"
        "\n"
        "---\n"
        "diff --git a/multi.cpp b/multi.cpp\n"
        "--- a/multi.cpp\n"
        "+++ b/multi.cpp\n"
        "@@ -1,3 +1,3 @@\n"
        " h1_a\n"
        "-h1_old\n"
        "+h1_new\n"
        " h1_b\n"
        "@@ -14,3 +14,3 @@\n"
        " h2_a\n"
        "-h2_old\n"
        "+h2_new\n"
        " h2_b\n"
        "-- \n"
        "2.46.0\n"
    )

    outcome = apply_patch_smart(str(repo), patch)
    assert outcome.ok is True
    assert outcome.duplicate is False
    assert outcome.strategy == "per-hunk"
    content = (repo / "multi.cpp").read_text()
    assert "h1_new\n" in content
    assert "h2_new\n" in content
    assert "h2_old\n" not in content


def test_apply_smart_per_hunk_rolls_back_on_failure(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    original = "h1_a\nh1_old\nh1_b\n" + "".join(f"sep {i}\n" for i in range(10)) + "h2_a\nh2_totally_different\nh2_b\n"
    _commit(repo, "multi.cpp", original)

    patch = tmp_path / "0001-rollback.patch"
    patch.write_text(
        "From 0000000000000000000000000000000000000000 Mon Sep 17 00:00:00 2001\n"
        "From: Multi Author <multi@example.com>\n"
        "Subject: [PATCH] partial fail must rollback\n"
        "\n"
        "---\n"
        "diff --git a/multi.cpp b/multi.cpp\n"
        "--- a/multi.cpp\n"
        "+++ b/multi.cpp\n"
        "@@ -1,3 +1,3 @@\n"
        " h1_a\n"
        "-h1_old\n"
        "+h1_new\n"
        " h1_b\n"
        "@@ -14,3 +14,3 @@\n"
        " h2_a\n"
        "-h2_old\n"
        "+h2_new\n"
        " h2_b\n"
        "-- \n"
        "2.46.0\n"
    )

    outcome = apply_patch_smart(str(repo), patch)
    assert outcome.ok is False
    # File must be completely unchanged and worktree clean.
    assert (repo / "multi.cpp").read_text() == original
    status = subprocess.run(["git", "status", "--short"], cwd=repo, capture_output=True, text=True, check=True)
    assert status.stdout.strip() == ""


def test_repo_patch_ids_invalidates_on_new_commit(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path / "repo")
    monkeypatch.chdir(tmp_path)
    _commit(repo, "a.txt", "one\n", "c1")
    ids_v1 = repo_patch_ids("repo")
    assert len(ids_v1) == 1

    _commit(repo, "a.txt", "two\n", "c2")
    ids_v2 = repo_patch_ids("repo")
    assert len(ids_v2) == 2
    assert ids_v1.issubset(ids_v2)


def test_is_patch_change_already_present_deleted_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    patch = tmp_path / "0001-del.patch"
    patch.write_text(
        "Subject: [PATCH] delete old.txt\n\n---\n"
        "diff --git a/old.txt b/old.txt\n"
        "deleted file mode 100644\n"
        "--- a/old.txt\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-bye\n"
        "-- \n2.46.0\n"
    )
    assert is_patch_change_already_present(str(repo), patch) is True
    (repo / "old.txt").write_text("bye\n")
    assert is_patch_change_already_present(str(repo), patch) is False


def test_parse_unified_diff_preserves_removed_dash_space_line() -> None:
    patch_text = (
        "Subject: [PATCH] remove dashed line\n"
        "\n"
        "---\n"
        "diff --git a/doc.md b/doc.md\n"
        "--- a/doc.md\n"
        "+++ b/doc.md\n"
        "@@ -1,3 +1,2 @@\n"
        " keep\n"
        "-- \n"
        " end\n"
        "@@ -10,2 +9,2 @@\n"
        "-old\n"
        "+new\n"
        "-- \n"
        "2.46.0\n"
    )
    files = parse_unified_diff(patch_text)
    assert len(files) == 1
    assert len(files[0].hunks) == 2
    assert "-- " in files[0].hunks[0].lines
    assert "+new" in files[0].hunks[1].lines


def test_is_hunk_post_image_present_delete_only_returns_false(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("remove_me\nkeep\n")
    patch = tmp_path / "0001-del-only.patch"
    patch.write_text(
        "Subject: [PATCH] zero-context delete\n\n---\n"
        "diff --git a/a.txt b/a.txt\n"
        "--- a/a.txt\n"
        "+++ b/a.txt\n"
        "@@ -1,1 +0,0 @@\n"
        "-remove_me\n"
        "-- \n2.46.0\n"
    )
    assert is_patch_change_already_present(str(repo), patch) is False


def test_is_patch_change_already_present_no_hunks_returns_false(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "script.sh").write_text("#!/bin/sh\n")
    patch = tmp_path / "0001-chmod.patch"
    patch.write_text(
        "Subject: [PATCH] chmod +x\n\n---\n"
        "diff --git a/script.sh b/script.sh\n"
        "old mode 100644\n"
        "new mode 100755\n"
        "-- \n2.46.0\n"
    )
    assert is_patch_change_already_present(str(repo), patch) is False


def test_apply_smart_fallback_ignores_malformed_author(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _commit(repo, "file.txt", "before\nline2\nline3\nline4\n")
    patch = tmp_path / "0001-bad-author.patch"
    patch.write_text(
        "From: malformed-author-no-email\n"
        "Subject: [PATCH] shifted with bad author\n"
        "\n"
        "---\n"
        "diff --git a/file.txt b/file.txt\n"
        "--- a/file.txt\n"
        "+++ b/file.txt\n"
        "@@ -50,3 +50,3 @@\n"
        " before\n"
        "-line2\n"
        "+LINE2\n"
        " line3\n"
        "-- \n2.46.0\n"
    )
    outcome = apply_patch_smart(str(repo), patch)
    assert outcome.ok is True
    assert outcome.strategy == "apply-exact"
    assert "LINE2\n" in (repo / "file.txt").read_text()


def test_repo_patch_ids_handles_non_linear_reset(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path / "repo")
    monkeypatch.chdir(tmp_path)
    _commit(repo, "a.txt", "one\n", "c1")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    _commit(repo, "a.txt", "two\n", "c2")
    ids_branch1 = repo_patch_ids("repo")
    assert len(ids_branch1) == 2

    subprocess.run(["git", "reset", "--hard", base], cwd=repo, check=True, capture_output=True)
    _commit(repo, "b.txt", "alt\n", "c2-alt")
    ids_branch2 = repo_patch_ids("repo")
    assert len(ids_branch2) == 2
    assert ids_branch2 != ids_branch1
