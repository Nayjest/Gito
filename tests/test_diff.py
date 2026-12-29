import logging
from pathlib import Path
from types import SimpleNamespace

import git
import pytest

from gito.constants import REFS_VALUE_ALL
from gito.core import MergeBaseError, get_diff, get_target_lines, provide_affected_code_blocks


def commit_file(repo, path, content, message):
    (Path(repo.working_tree_dir) / path).write_text(content, encoding="utf-8")
    repo.index.add([path])
    repo.index.commit(message)


@pytest.fixture
def diverged_repo(tmp_path):
    repo = git.Repo.init(tmp_path)
    with repo.config_writer() as config:
        config.set_value("user", "name", "Gito tests")
        config.set_value("user", "email", "gito-tests@example.invalid")
        config.set_value("core", "quotePath", True)

    commit_file(repo, "shared.txt", "initial\n", "Initial commit")
    repo.git.branch("-M", "main")
    repo.git.checkout("-b", "feature")
    commit_file(repo, "feature_only.txt", "feature\n", "Feature change")
    repo.git.checkout("main")
    commit_file(repo, "base_only.txt", "base\n", "Base change")
    return repo


def test_merge_base_diff_includes_only_feature_changes(diverged_repo):
    diff = get_diff(diverged_repo, what="feature", against="main")

    assert [patched_file.path for patched_file in diff] == ["feature_only.txt"]


def test_review_reads_added_file_from_other_branch(diverged_repo):
    diff = get_diff(diverged_repo, what="feature", against="main")
    lines = get_target_lines(
        diverged_repo, SimpleNamespace(max_code_tokens=1000), diff, what="feature"
    )

    assert lines == {"feature_only.txt": "1: feature\n"}


def test_review_context_and_affected_code_use_same_commit(diverged_repo):
    repo = diverged_repo
    repo.git.checkout("feature")
    commit_file(repo, "shared.txt", "reviewed\n", "Modify file")
    target = repo.head.commit.hexsha
    repo.git.checkout("main")
    (Path(repo.working_tree_dir) / "shared.txt").write_text("local\n", encoding="utf-8")

    diff = get_diff(repo, what=target, against="feature~1", use_merge_base=False)
    lines = get_target_lines(repo, SimpleNamespace(max_code_tokens=1000), diff, what=target)
    assert lines["shared.txt"] == "1: reviewed\n"

    span = {"start_line": 1, "end_line": 1}
    issues = {"shared.txt": [{"affected_lines": [span]}]}
    provide_affected_code_blocks(issues, repo, what=target)
    assert span["affected_code"] == "1: reviewed"
    assert repo.active_branch.name == "main"


@pytest.mark.parametrize("what", [None, "INDEX", REFS_VALUE_ALL])
def test_local_review_keeps_working_tree_context(diverged_repo, what):
    repo = diverged_repo
    (Path(repo.working_tree_dir) / "shared.txt").write_text("local\n", encoding="utf-8")
    diff = get_diff(repo, what=what, against="main")
    lines = get_target_lines(repo, SimpleNamespace(max_code_tokens=1000), diff, what=what)

    assert lines["shared.txt"] == "1: local\n"


def test_direct_diff_remains_an_explicit_opt_in(diverged_repo):
    diff = get_diff(diverged_repo, what="feature", against="main", use_merge_base=False)

    assert {patched_file.path for patched_file in diff} == {"feature_only.txt", "base_only.txt"}


def test_merge_base_diff_includes_staged_and_unstaged_worktree_changes(diverged_repo):
    diverged_repo.git.checkout("feature")
    staged_path = Path(diverged_repo.working_tree_dir) / "staged.txt"
    staged_path.write_text("staged\n", encoding="utf-8")
    diverged_repo.index.add(["staged.txt"])
    (Path(diverged_repo.working_tree_dir) / "feature_only.txt").write_text(
        "feature, modified\n", encoding="utf-8"
    )

    diff = get_diff(diverged_repo, against="main")

    assert {patched_file.path for patched_file in diff} == {"feature_only.txt", "staged.txt"}


def test_full_codebase_diff_uses_working_copy(diverged_repo):
    # A default branch on the remote must not be what gets reviewed
    diverged_repo.create_remote("origin", diverged_repo.working_tree_dir).fetch()
    diverged_repo.git.remote("set-head", "origin", "main")
    diverged_repo.git.checkout("feature")
    workdir = Path(diverged_repo.working_tree_dir)
    (workdir / "shared.txt").write_text("modified locally\n", encoding="utf-8")
    (workdir / "staged.txt").write_text("staged\n", encoding="utf-8")
    diverged_repo.index.add(["staged.txt"])
    (workdir / "untracked.txt").write_text("untracked\n", encoding="utf-8")

    diff = get_diff(diverged_repo, what=REFS_VALUE_ALL)

    files = {patched_file.path: patched_file for patched_file in diff}
    assert set(files) == {"shared.txt", "feature_only.txt", "staged.txt"}
    assert all(patched_file.is_added_file for patched_file in diff)
    assert "+modified locally" in str(files["shared.txt"])


def test_merged_feature_ref_uses_its_pre_merge_base(diverged_repo):
    diverged_repo.git.merge("feature", "--no-ff", "-m", "Merge feature")

    diff = get_diff(diverged_repo, what="feature", against="main")

    assert [patched_file.path for patched_file in diff] == ["feature_only.txt"]


def test_merge_base_failure_does_not_fall_back_to_direct_diff(diverged_repo):
    unrelated_sha = diverged_repo.git.commit_tree(
        diverged_repo.head.commit.tree.hexsha, m="Unrelated history"
    )
    diverged_repo.git.update_ref("refs/heads/unrelated", unrelated_sha)

    with pytest.raises(MergeBaseError, match="Cannot determine a merge base"):
        get_diff(diverged_repo, what="feature", against="unrelated")


def test_deleted_non_ascii_file_is_not_misclassified_as_binary(diverged_repo, caplog):
    commit_file(diverged_repo, "файл.json", "{}", "Add non-ASCII file")
    diverged_repo.git.checkout("-b", "delete-non-ascii")
    diverged_repo.git.rm("файл.json")
    diverged_repo.index.commit("Delete non-ASCII file")

    with caplog.at_level(logging.ERROR):
        diff = get_diff(diverged_repo, what="delete-non-ascii", against="main")

    assert [patched_file.path for patched_file in diff] == ["файл.json"]
    assert not caplog.records
