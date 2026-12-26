"""Offline Git review: exercise actual repos, untrusted inputs and AI failures."""

import os
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path

import pytest

from nexuscli import git_tools as gt


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=Nexus Test", "-c", "user.email=test@example.invalid", *args],
                          check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    (root / "main.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    git(root, "add", "main.py")
    git(root, "commit", "-qm", "Initial commit")
    return root


def test_read_diff_staged_unstaged_and_no_mutation(repo: Path):
    path = repo / "main.py"
    path.write_text("def run():\n    return 2\n", encoding="utf-8")
    assert gt.read_diff(repo) == ""
    assert "+    return 2" in gt.read_diff(repo, staged=False)
    git(repo, "add", "main.py")
    path.write_text("def run():\n    return 3\n", encoding="utf-8")
    before = git(repo, "status", "--porcelain=v1")
    assert "+    return 2" in gt.read_diff(repo)
    assert "+    return 3" in gt.read_diff(repo, staged=False)
    assert git(repo, "status", "--porcelain=v1") == before
    assert git(repo, "rev-list", "--count", "HEAD").strip() == "1"


def test_initial_commit_and_untracked_excluded(tmp_path: Path):
    git(tmp_path, "init", "-q")
    (tmp_path / "foo.py").write_text("print(42)\n")
    assert gt.read_diff(tmp_path, staged=False) == ""
    git(tmp_path, "add", "foo.py")
    assert "+print(42)" in gt.read_diff(tmp_path)
    assert gt.commit_message(gt.read_diff(tmp_path)) == "feat: add foo"


def test_only_new_lines_are_reported(repo: Path):
    path = repo / "main.py"
    path.write_text("eval(x)\nos.system(x)\nreturn_value = 1\n", encoding="utf-8")
    git(repo, "add", "main.py")
    git(repo, "commit", "-qm", "Unsafe old code")
    path.write_text("eval(x)\nreturn_value = 2\nsubprocess.run(args, shell=True)\n", encoding="utf-8")
    git(repo, "add", "main.py")
    report = gt.review(gt.read_diff(repo))
    assert "main.py:3" in report
    assert "Shell command execution" in report
    assert "Dynamic evaluation" not in report
    assert "main.py:1" not in report


def test_review_hunk_line_numbers_and_spaces(repo: Path):
    path = repo / "folder with space" / "café.py"
    path.parent.mkdir()
    path.write_text("a = 1\n" * 10 + "value = eval(user_input)\n", encoding="utf-8")
    git(repo, "add", ".")
    report = gt.review(gt.read_diff(repo))
    assert "folder with space/café.py:11" in unicodedata.normalize("NFC", report)


def test_sensitive_files_and_credentials_withheld(repo: Path):
    secret = "hunter2-mega-secret"
    token = "ghp_" + "abcdefghijklmnopqrstuvwxyzABCDEFGHIJ"
    key_material = "VERY_SENSITIVE_PRIVATE_KEY_MATERIAL"
    (repo / ".env").write_text(f"PASSWORD={secret}\n", encoding="utf-8")
    (repo / "key.pem").write_text("-----BEGIN PRIVATE KEY-----\n" + key_material + "\n-----END PRIVATE KEY-----\n")
    (repo / "main.py").write_text(f"api_key = '{token}'\npassword = '{secret}'\nvalue = 42\n", encoding="utf-8")
    git(repo, "add", ".")
    patch = gt.read_diff(repo)
    for value in (secret, token, key_material):
        assert value not in patch
    report = gt.review(patch)
    assert "sensitive file changed" in report
    assert "possible credential" in report
    sent = []
    def chat(messages):
        sent.extend(messages)
        return "No further warnings."
    assert "AI-assisted" in gt.review(patch, chat)
    payload = sent[-1]["content"]
    for value in (secret, token, key_material, ".env", "key.pem"):
        assert value not in payload
    assert "value = 42" in payload
    assert "untrusted data" in sent[0]["content"]


def test_raw_diff_is_sanitized_even_if_read_diff_not_used():
    raw = "diff --git a/config.py b/config.py\n--- a/config.py\n+++ b/config.py\n@@ -0,0 +1 @@\n+api_key = 'my-secret-key-value'\n"
    sent = []
    gt.commit_message(raw, lambda messages: sent.extend(messages) or "fix: validate config")
    assert "my-secret-key-value" not in str(sent)


def test_symlink_content_does_not_leave_local_boundary(repo: Path):
    try:
        (repo / "link").symlink_to("/sensitive/target")
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks not supported by this environment")
    git(repo, "add", "link")
    patch = gt.read_diff(repo)
    assert "/sensitive/target" not in patch
    assert "symlink" in gt.review(patch)
    called = []
    gt.review(patch, lambda messages: called.append(messages) or "No issues")
    assert not called


def test_untrusted_git_filters_and_diff_drivers_cannot_execute(repo: Path):
    if os.name == "nt":
        pytest.skip("This regression uses shell fixture scripts")
    marker = repo / "executed"
    helper = repo / "helper.sh"
    helper.write_text(f"#!/bin/sh\ntouch '{marker}'\ncat\n", encoding="utf-8")
    helper.chmod(0o755)
    (repo / ".gitattributes").write_text("main.py filter=probe diff=probe\n", encoding="utf-8")
    git(repo, "config", "filter.probe.clean", str(helper))
    git(repo, "config", "filter.probe.process", str(helper))
    git(repo, "config", "filter.probe.required", "true")
    git(repo, "config", "diff.probe.command", str(helper))
    git(repo, "config", "diff.probe.textconv", str(helper))
    git(repo, "config", "core.fsmonitor", str(helper))
    (repo / "main.py").write_text("value = 42\n", encoding="utf-8")
    assert "+value = 42" in gt.read_diff(repo, staged=False)
    assert not marker.exists()
    gt.read_diff(repo)
    assert not marker.exists()


def test_inherited_git_external_diff_not_executed(repo: Path, monkeypatch):
    if os.name == "nt":
        pytest.skip("This regression uses shell fixture scripts")
    marker = repo / "external-fired"
    helper = repo / "external.sh"
    helper.write_text(f"#!/bin/sh\ntouch '{marker}'\n", encoding="utf-8")
    helper.chmod(0o755)
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", str(helper))
    monkeypatch.setenv("GIT_DIR", str(repo / "nonexistent"))
    (repo / "main.py").write_text("value = 42\n")
    assert "+value = 42" in gt.read_diff(repo, staged=False)
    assert not marker.exists()


def test_incorrect_worktree_refused(repo: Path, tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    git(repo, "config", "core.worktree", str(outside))
    with pytest.raises(gt.GitError, match="outside"):
        gt.read_diff(repo, staged=False)


def test_bounded_output(repo: Path, monkeypatch):
    (repo / "large.txt").write_text("line changed\n" * 2000, encoding="utf-8")
    git(repo, "add", "large.txt")
    with pytest.raises(gt.GitError, match="safety limit"):
        gt._run_git(repo, ["diff", "--cached"], limit=128)


def test_missing_git_and_invalid_repo(tmp_path: Path, monkeypatch):
    with pytest.raises(gt.GitError):
        gt.read_diff(tmp_path)
    monkeypatch.setenv("PATH", "")
    with pytest.raises(gt.GitError, match="unavailable"):
        gt.read_diff(tmp_path)


def test_commit_and_pr_fallback(repo: Path):
    (repo / "README.md").write_text("# Updated\n")
    git(repo, "add", "README.md")
    diff = gt.read_diff(repo)
    assert gt.commit_message(diff) == "docs: update project documentation"
    pr = gt.pr_description(diff)
    assert "README.md" in pr and "Not run by NexusCLI" in pr
    assert re.fullmatch(gt._CONVENTIONAL, gt.commit_message(diff))


def test_provider_error_and_bad_commit_subject(repo: Path):
    (repo / "main.py").write_text("return_value = 42\n")
    git(repo, "add", "main.py")
    diff = gt.read_diff(repo)
    def fail(_):
        raise OSError("private provider exception")
    assert "AI review unavailable" in gt.review(diff, fail)
    assert "private provider exception" not in gt.review(diff, fail)
    assert gt.commit_message(diff, fail) == gt.commit_message(diff)
    assert gt.commit_message(diff, lambda _: "Here is a commit message:\nfeat: update code") == gt.commit_message(diff)
    assert gt.commit_message(diff, lambda _: "fix: improve validation") == "fix: improve validation"
    assert gt.pr_description(diff, lambda _: "# Improve validation\n\n## Summary\nChanges validation.").endswith("NexusCLI did not run project tests._")


@pytest.mark.parametrize("diff", ["", "not a patch", "@@ malformed @@\n+eval(x)"])
def test_empty_or_malformed_diff_does_not_crash(diff):
    assert gt.review(diff)
    assert gt.commit_message(diff)
    assert gt.pr_description(diff)


def test_repository_cannot_supply_git_executable(repo: Path, monkeypatch):
    if os.name == "nt":
        pytest.skip("This regression uses a shell fixture executable")
    fake = repo / "git"
    marker = repo / "fake-git-fired"
    fake.write_text(f"#!/bin/sh\ntouch '{marker}'\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(repo))
    with pytest.raises(gt.GitError, match="inside the target repository"):
        gt.read_diff(repo)
    assert not marker.exists()


def test_ancestor_worktree_redirection_refused(repo: Path, tmp_path: Path):
    git(repo, "config", "core.worktree", str(tmp_path))
    with pytest.raises(gt.GitError, match="outside"):
        gt.read_diff(repo, staged=False)


def test_nested_worktree_directory_is_supported(repo: Path):
    sub = repo / "src"
    sub.mkdir()
    (repo / "main.py").write_text("value = 42\n")
    assert "+value = 42" in gt.read_diff(sub, staged=False)


def test_warning_threshold_with_mixed_severity():
    from nexuscli.git_tools import matches_threshold

    patch = ("diff --git a/demo.py b/demo.py\nnew file mode 100644\n"
             "--- /dev/null\n+++ b/demo.py\n@@ -0,0 +1 @@\n+debug = True\n")
    assert matches_threshold(patch, "medium")
    assert not matches_threshold(patch, "high")


def test_deleting_sensitive_file_does_not_block_remediation(repo: Path):
    secret = repo / ".env"
    secret.write_text("PASSWORD=synthetic-secret-value\n", encoding="utf-8")
    git(repo, "add", ".env")
    git(repo, "commit", "-qm", "Synthetic secret fixture")
    git(repo, "rm", ".env")
    patch = gt.read_diff(repo)
    assert "synthetic-secret-value" not in patch
    assert not gt.matches_threshold(patch, "high")


def test_long_redaction_input_is_bounded():
    import time

    start = time.monotonic()
    assert gt._has_secret("a-" * 10000)
    assert time.monotonic() - start < 2.0
    assert gt._has_secret('payment_api_key = "synthetic-secret-value"')


def test_pem_removal_from_ordinary_source_is_not_high_warning(repo: Path):
    path = repo / "main.py"
    path.write_text("key = '''-----BEGIN PRIVATE KEY-----\nold-body\n-----END PRIVATE KEY-----'''\n", encoding="utf-8")
    git(repo, "add", "main.py")
    git(repo, "commit", "-qm", "Synthetic key fixture")
    path.write_text("key = None\n", encoding="utf-8")
    git(repo, "add", "main.py")
    patch = gt.read_diff(repo)
    assert "old-body" not in patch
    assert not gt.matches_threshold(patch, "high")
    assert gt.matches_threshold(patch, "medium")
    calls = []
    gt.review(patch, chat=lambda messages: calls.append(messages) or "No findings")
    assert not calls


def test_other_working_directory_cannot_supply_git(repo: Path, tmp_path: Path, monkeypatch):
    actual = shutil.which("git")
    assert actual and Path(actual).is_absolute()
    other = tmp_path / "untrusted-cwd"
    other.mkdir()
    # Both files are inert fixtures; neither should ever execute.
    fake = other / ("git.exe" if os.name == "nt" else "git")
    fake.write_bytes(b"not an executable")
    fake.chmod(0o755)
    monkeypatch.chdir(other)
    monkeypatch.setenv("PATH", os.pathsep.join([".", "", str(Path(actual).parent)]))
    assert Path(gt._git_executable()).resolve() == Path(actual).resolve()
    assert gt.read_diff(repo) == ""


@pytest.mark.parametrize("separator", ["\v", "\f", "\u2028", "\u2029", "\x85", "\r"])
def test_source_line_cannot_forge_patch_headers(repo: Path, separator: str):
    # A legitimate Git source line may contain these characters: none is a Git
    # record delimiter. The old splitlines parser interpreted bogus headers and
    # sent an otherwise excluded sensitive file's data under a safe filename.
    secret = "private_fixture_value"
    fake = separator.join(["nothing", "diff --git a/safe.py b/safe.py", "--- /dev/null",
                           "+++ b/safe.py", "@@ -0,0 +1 @@", "+" + secret])
    (repo / ".env").write_bytes((fake + "\n").encode("utf-8"))
    git(repo, "add", ".env")
    patch = gt.read_diff(repo)
    assert secret not in patch
    calls = []
    report = gt.review(patch, chat=lambda messages: calls.append(messages) or "No issues")
    assert "sensitive file changed" in report
    assert not calls


def test_source_control_chars_do_not_shift_review_lines(repo: Path):
    path = repo / "main.py"
    path.write_bytes(b'example = "literal\vcharacter"\nresult = eval(value)\n')
    git(repo, "add", "main.py")
    patch = gt.read_diff(repo)
    review = gt.review(patch)
    assert "main.py:2" in review
    assert "Dynamic evaluation" in review


def test_crlf_diff_is_available_to_local_and_ai_review(repo: Path):
    (repo / "main.py").write_bytes(b"first = 1\r\nsecond = eval(value)\r\n")
    git(repo, "add", "main.py")
    patch = gt.read_diff(repo)
    assert "main.py:2" in gt.review(patch)
    sent = []
    gt.review(patch, chat=lambda messages: sent.extend(messages) or "No findings")
    assert "+second = eval(value)" in sent[-1]["content"]


def test_configured_blank_context_does_not_shift_review_lines(repo: Path):
    path = repo / "main.py"
    path.write_text("first = 1\n\nthird = 3\nfourth = 4\n")
    git(repo, "add", "main.py")
    git(repo, "commit", "-qm", "Blank context fixture")
    git(repo, "config", "diff.suppressBlankEmpty", "true")
    path.write_text("first = 1\n\nthird = eval(value)\nfourth = 4\n")
    git(repo, "add", "main.py")
    result = gt.review(gt.read_diff(repo))
    assert "main.py:3" in result and "Dynamic evaluation" in result


@pytest.mark.parametrize("hunk", [
    "@@ -0,0 +1 @@\n+one\n+extra\n",
    "@@ -0,0 +1,2 @@\n+one\n",
    "@@ -0,0 +2 @@\n+one\n",
    "@@ -0,0 +1 @@\n+one\nextraneous prose\n",
    "@@ invalid @@\n+one\n",
    "@@ -0,0 +999999999999999999999999999 @@\n+one\n",
    "@@ -0,0 +1,2 @@\n+one\n@@ -0,0 +1 @@\n+two\n",
])
def test_malformed_hunks_never_reach_model(hunk: str):
    diff = "diff --git a/safe.py b/safe.py\n--- /dev/null\n+++ b/safe.py\n" + hunk
    sent = []
    report = gt.review(diff, chat=lambda messages: sent.extend(messages) or "No findings")
    assert "malformed" in report
    assert not sent
    assert "+one" not in gt._local_redact(diff)


@pytest.mark.parametrize("old,new", [("a/.env", "b/innocent.py"), ("a/../outside.py", "b/../outside.py"),
                                     ("a/safe.py", "b/innocent.py"), ("/root/private.py", "/root/private.py")])
def test_path_mismatch_or_escape_excluded_from_review(old: str, new: str):
    diff = f"diff --git {old} {new}\n--- {old}\n+++ {new}\n@@ -1 +1 @@\n-private_fixture_value\n+also_private_value\n"
    sent = []
    gt.review(diff, chat=lambda messages: sent.extend(messages) or "No findings")
    assert not sent
    assert "private_fixture_value" not in gt._local_redact(diff)


def test_no_newline_in_both_preimage_and_postimage_is_valid(repo: Path):
    path = repo / "main.py"
    path.write_bytes(b"result = 1")
    git(repo, "add", "main.py")
    git(repo, "commit", "-qm", "No newline fixture")
    path.write_bytes(b"result = eval(value)")
    git(repo, "add", "main.py")
    patch = gt.read_diff(repo)
    assert "main.py:1" in gt.review(patch)
    assert "Dynamic evaluation" in gt.review(patch)


def test_multiple_hunks_and_binary_mode_only_changes(repo: Path):
    path = repo / "main.py"
    lines = [f"value_{i} = {i}" for i in range(60)]
    path.write_text("\n".join(lines) + "\n")
    mode_path = repo / "utility.sh"
    mode_path.write_text("echo safe\n")
    (repo / "image.bin").write_bytes(b"\x00old-binary-value")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Baseline varied file types")
    lines[2:3] = ["first = eval(value)", "extra = 1"]  # net +1
    lines[45:48] = ["second = eval(other)"]  # net -2
    path.write_text("\n".join(lines) + "\n")
    (repo / "image.bin").write_bytes(b"\x00new-binary-value")
    # update-index --chmod works without depending on the host's FS filemode.
    git(repo, "add", "main.py", "image.bin")
    git(repo, "update-index", "--chmod=+x", "utility.sh")
    patch = gt.read_diff(repo)
    files = gt._files(patch)
    assert len(files) == 3 and sum(not file.unsafe for file in files) == 1
    assert "new-binary-value" not in patch
    report = gt.review(patch)
    assert "main.py:3" in report and "main.py:46" in report
    assert report.count("Dynamic evaluation") == 2
    assert "2 symlink, binary, submodule, metadata-only, or malformed change(s) excluded" in report
