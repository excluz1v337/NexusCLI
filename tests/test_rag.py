"""Offline RAG integration tests using real SQLite/FTS5 and deterministic vectors."""
from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

import pytest

from nexuscli.rag import CHUNK_SIZE, TEXT_LIMIT, Index, _chunk, _vector


def _write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _embed(texts: list[str]) -> list[list[float]]:
    """Small deterministic, semantic fixture (not a production embedding)."""
    return [
        [1.0, 0.1] if any(word in t.casefold() for word in ("canine", "dog", "puppy"))
        else [0.1, 1.0]
        for t in texts
    ]


def _pdf(path: Path, content: str) -> None:
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
    })
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 10 100 Td ({content}) Tj ET".encode("ascii"))
    page.replace_contents(stream)
    writer.write(path)


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    root.mkdir()
    return root


@pytest.fixture
def require_vector(tmp_path: Path) -> None:
    """Distinguish installed wheels from a usable SQLite extension."""
    with Index(tmp_path / "vector-capability.db", _embed, "probe") as index:
        available = index.vector_available
    if not available:
        reason = "sqlite-vec cannot load in this Python/SQLite environment"
        if os.environ.get("NEXUS_REQUIRE_VECTOR") == "1":
            pytest.fail(reason)
        pytest.skip(reason)


def test_chunks_are_bounded_and_preserve_line_coordinates() -> None:
    source = "alpha\n" + "X" * (CHUNK_SIZE * 3) + "\nneedle\n"
    chunks = list(_chunk(source))
    assert len(chunks) >= 3
    assert all(0 < len(c.text) <= CHUNK_SIZE for c in chunks)
    assert chunks[0].start_line == 1
    assert chunks[-1].end_line == 3
    assert "needle" in chunks[-1].text
    assert all(a.end_line >= b.start_line for a, b in zip(chunks, chunks[1:]))


def test_incremental_fts_update_and_removal(tmp_path: Path, project: Path) -> None:
    file = _write(project, "app.py", "def luminous():\n    return 'original'\n")
    with Index(tmp_path / "idx.db") as index:
        first = index.scan(project)
        assert first["indexed"] == first["files"] == first["chunks"] == 1
        hits = index.search("luminous", root=project)
        assert len(hits) == 1
        assert hits[0]["path"] == str(file)
        assert hits[0]["start_line"] == 1 and hits[0]["end_line"] == 2
        assert hits[0]["search_mode"] == "lexical"
        second = index.scan(project)
        assert second["indexed"] == 0 and second["unchanged"] == 1
        file.write_text("changedtoken\n", encoding="utf-8")
        assert index.scan(project)["indexed"] == 1
        assert index.search("luminous", root=project) == []
        assert index.search("changedtoken", root=project)[0]["path"] == str(file)
        file.unlink()
        assert index.scan(project)["deleted"] == 1
        assert index.search("changedtoken") == []


def test_root_isolation_and_persistence(tmp_path: Path, project: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    a = _write(project, "a.md", "sharedword first")
    b = _write(other, "b.md", "sharedword second")
    db = tmp_path / "idx.db"
    with Index(db) as index:
        index.scan(project)
        index.scan(other)
    with Index(db) as index:
        assert {x["path"] for x in index.search("sharedword")} == {str(a), str(b)}
        assert [x["path"] for x in index.search("sharedword", root=project)] == [str(a)]
        a.unlink()
        index.scan(project)
        assert [x["path"] for x in index.search("sharedword")] == [str(b)]


def test_secret_binary_and_ignored_documents(tmp_path: Path, project: Path) -> None:
    _write(project, "safe.py", "visibleword")
    for secret in (
        ".env", ".env.production", "private.pem", ".git/config", ".aws/creds.py",
        "nested/secrets.toml", "nested/service-account.json", "node_modules/lib.py",
        ".hidden/leak.py", "dist/generated.js", "build/code.py",
    ):
        _write(project, secret, "mustnotindex")
    _write(project, ".gitignore", "excluded/\n*.tmp.py\n")
    _write(project, "excluded/a.py", "mustnotindex")
    _write(project, "test.tmp.py", "mustnotindex")
    _write(project, "nested/.gitignore", "/local.py\n")
    _write(project, "nested/local.py", "mustnotindex")
    (project / "binary.txt").write_bytes(b"mustnotindex\0binary")
    with (project / "huge.py").open("wb") as stream:
        stream.truncate(TEXT_LIMIT + 1)
    with Index(tmp_path / "idx.db") as index:
        stats = index.scan(project)
        assert stats["indexed"] == 1
        assert stats["skipped"] >= 12
        assert index.search("mustnotindex") == []
        assert index.search("visibleword")


def test_gitignore_change_removes_previous_snippet(tmp_path: Path, project: Path) -> None:
    _write(project, "local.py", "retiredcontent")
    with Index(tmp_path / "idx.db") as index:
        index.scan(project)
        assert index.search("retiredcontent")
        _write(project, ".gitignore", "local.py\n")
        assert index.scan(project)["deleted"] == 1
        assert index.search("retiredcontent") == []


def test_external_symlinks_are_excluded(tmp_path: Path, project: Path) -> None:
    outside = _write(tmp_path, "outside.md", "outsideprivateword")
    try:
        (project / "outside_link.md").symlink_to(outside)
        (project / "outside_dir").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable on this machine")
    with Index(tmp_path / "idx.db") as index:
        index.scan(project)
        assert index.search("outsideprivateword") == []


def test_offline_pdf_extract_and_corruption_are_isolated(tmp_path: Path, project: Path) -> None:
    valid = project / "notes.pdf"
    _pdf(valid, "Unique manuscript textfield")
    (project / "broken.pdf").write_bytes(b"%PDF-1.7\ntruncated")
    _write(project, "README.md", "documentationtoken")
    with Index(tmp_path / "idx.db") as index:
        stats = index.scan(project)
        assert stats["indexed"] == 2 and stats["errors"] == 1
        hit = index.search("textfield")[0]
        assert hit["path"] == str(valid) and hit["page"] == 1
        assert "manuscript" in hit["text"]
        assert index.search("documentationtoken")


def test_invalid_changed_file_does_not_leave_stale_content(tmp_path: Path, project: Path) -> None:
    file = _write(project, "bad.md", "stalecontent")
    with Index(tmp_path / "idx.db") as index:
        index.scan(project)
        file.write_bytes(b"\xff\xff\xff")
        stats = index.scan(project)
        assert stats["errors"] == stats["deleted"] == 1
        assert index.search("stalecontent") == []


def test_safe_fts_queries_and_limits(tmp_path: Path, project: Path) -> None:
    _write(project, "a.py", "def unique_method():\n    print('value')")
    with Index(tmp_path / "idx.db") as index:
        index.scan(project)
        assert index.search('unique_method OR "**"; DROP TABLE files;')
        assert index.search("()@*:--") == []
        assert index.search('""') == []
        assert index.search("  ") == []
        with pytest.raises(ValueError):
            index.search("test", 0)
        with pytest.raises(ValueError):
            index.search("test", 101)
        assert index.scan(project)["unchanged"] == 1


def test_db_default_mode_is_private(tmp_path: Path) -> None:
    db = tmp_path / "newdir" / "idx.db"
    with Index(db):
        if os.name == "posix":
            assert stat.S_IMODE(db.stat().st_mode) == 0o600
            assert stat.S_IMODE(db.parent.stat().st_mode) == 0o700
    # Reopening an existing database must not modify its explicit permissions.
    if os.name == "posix":
        db.chmod(0o640)
        with Index(db):
            assert stat.S_IMODE(db.stat().st_mode) == 0o640


def test_real_hybrid_search_semantic_neighbors(tmp_path: Path, project: Path, require_vector: None) -> None:
    a = _write(project, "canine.md", "A canine companion.")
    _write(project, "vehicle.md", "A motor vehicle.")
    with Index(tmp_path / "idx.db", _embed, "fixture-v1") as index:
        assert index.vector_available
        stats = index.scan(project)
        assert stats["embedded"] == 2 and stats["embedding_errors"] == 0
        semantic = index.search("puppy", root=project)
        assert semantic[0]["path"] == str(a)
        assert semantic[0]["search_mode"] == "vector"
        hybrid = index.search("canine", root=project)
        assert hybrid[0]["path"] == str(a)
        assert hybrid[0]["search_mode"] == "hybrid"
        assert hybrid[0]["score"] > hybrid[1]["score"]
        assert index.scan(project)["embedded"] == 0


def test_lexical_fallback_when_vector_extension_unavailable(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def spy(texts: list[str]) -> list[list[float]]:
        calls.append(texts)
        return _embed(texts)

    monkeypatch.setattr(Index, "_load_vector", lambda _: False)
    _write(project, "doc.md", "canine")
    with Index(tmp_path / "idx.db", spy, "fixture-v1") as index:
        stats = index.scan(project)
        assert not stats["vector_available"] and stats["embedded"] == 0
        assert index.search("canine")[0]["search_mode"] == "lexical"
        assert not calls


def test_offline_embedding_circuit_and_recovery(tmp_path: Path, project: Path, require_vector: None) -> None:
    _write(project, "a.md", "canine")
    _write(project, "b.md", "transport")
    db = tmp_path / "idx.db"
    calls = []

    def offline(texts: list[str]) -> list[list[float]]:
        calls.append(texts)
        raise ConnectionError("OFFLINE_SECRET_ERROR")

    with Index(db, offline, "fixture-v1") as index:
        stats = index.scan(project)
        assert stats["indexed"] == 2
        assert stats["embedding_errors"] == 1
        assert len(calls) == 1
        assert "OFFLINE_SECRET_ERROR" not in repr(stats)
        assert index.search("canine")[0]["search_mode"] == "lexical"
        assert len(calls) == 1  # Empty semantic index never calls external embedder.
    with Index(db, _embed, "fixture-v1") as index:
        recovered = index.scan(project)
        assert recovered["unchanged"] == recovered["embedded"] == 2
        assert index.search("puppy")[0]["search_mode"] == "vector"
    with Index(db, offline, "fixture-v1") as index:
        assert index.search("canine")[0]["search_mode"] == "lexical"


def test_vectors_do_not_mix_models_or_dimensions(tmp_path: Path, project: Path, require_vector: None) -> None:
    _write(project, "a.md", "canine")
    _write(project, "b.md", "transport")
    db = tmp_path / "idx.db"
    with Index(db, _embed, "model-a") as index:
        index.scan(project)
    with Index(db, _embed, "model-b") as index:
        # Model B cannot use model A's embeddings.
        assert index.search("puppy") == []
        assert index.scan(project)["embedded"] == 2
        assert index.search("puppy")[0]["search_mode"] == "vector"
    with Index(db, lambda values: [[1.0, 2.0, 3.0] for _ in values], "model-a") as index:
        assert index.search("canine")[0]["search_mode"] == "lexical"
        _write(project, "new.md", "newword")
        stats = index.scan(project)
        assert stats["embedding_errors"] == 1
        assert index.search("newword")[0]["search_mode"] == "lexical"


@pytest.mark.parametrize("value", [[], [0.0, 0.0], [float("nan"), 1], [float("inf"), 1]])
def test_invalid_embeddings_rejected(value: list[float]) -> None:
    with pytest.raises(ValueError):
        _vector(value)


def test_wrong_batch_embedding_count_does_not_break_lexical(
    tmp_path: Path, project: Path, require_vector: None) -> None:
    _write(project, "file.md", "canine")
    with Index(tmp_path / "idx.db", lambda _: [], "broken-count") as index:
        stats = index.scan(project)
        assert stats["embedding_errors"] == 1
        assert index.search("canine")[0]["search_mode"] == "lexical"


def test_root_validation_does_not_remove_existing_index(tmp_path: Path, project: Path) -> None:
    file = _write(project, "a.py", "keepsafe")
    with Index(tmp_path / "idx.db") as index:
        index.scan(project)
        with pytest.raises(ValueError):
            index.scan(file)
        with pytest.raises(FileNotFoundError):
            index.scan(project / "missing")
        assert index.search("keepsafe")


def test_incompatible_db_schema_is_rejected(tmp_path: Path) -> None:
    db = tmp_path / "idx.db"
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA user_version=999")
    with pytest.raises(ValueError, match="unsupported index schema"):
        Index(db)


def test_close_is_idempotent(tmp_path: Path) -> None:
    index = Index(tmp_path / "idx.db")
    index.close()
    index.close()


def test_common_globstar_and_root_negation_rules(tmp_path: Path, project: Path) -> None:
    _write(project, ".gitignore", "**/private-config.toml\nfolder/**\n!folder/public.py\n")
    _write(project, "private-config.toml", "nevervisible")
    _write(project, "a/b/private-config.toml", "nevervisible")
    _write(project, "folder/private.py", "nevervisible")
    _write(project, "folder/public.py", "visiblepublic")
    with Index(tmp_path / "idx.db") as index:
        index.scan(project)
        assert not index.search("nevervisible")
        assert index.search("visiblepublic")


def test_hardlinked_external_file_is_excluded(tmp_path: Path, project: Path) -> None:
    outside = _write(tmp_path, "credentials.md", "linkedsecretword")
    try:
        os.link(outside, project / "innocent.md")
    except OSError:
        pytest.skip("hardlink creation unavailable on this machine")
    with Index(tmp_path / "idx.db") as index:
        index.scan(project)
        assert not index.search("linkedsecretword")


def test_obvious_literals_redacted_in_index_and_embeddings(tmp_path: Path, project: Path, require_vector: None) -> None:
    password = "mysecretpassword1234"
    api_token = "sk-proj-" + "A" * 24
    gh_token = "ghp_" + "Z" * 28
    key_body = "unmistakableprivatekeydata"
    _write(project, "config.py", f"""# importantconfig
password = "{password}"
api_key = '{api_token}'
github_token = '{gh_token}'
private_key = '''
-----BEGIN PRIVATE KEY-----
{key_body}
-----END PRIVATE KEY-----
'''
final_line = "retained"
""")
    received: list[str] = []

    def spy(texts: list[str]) -> list[list[float]]:
        received.extend(texts)
        return [[1.0, 0.1] for _ in texts]

    with Index(tmp_path / "idx.db", spy, "fixture-v1") as index:
        stats = index.scan(project)
        assert stats["embedded"] == 1
        assert "[REDACTED" in received[0]
        for secret in (password, api_token, gh_token, key_body):
            assert secret not in received[0]
        hit = index.search("importantconfig")[0]
        assert "final_line" in hit["text"]
        for secret in (password, api_token, gh_token, key_body):
            assert secret not in hit["text"]
        assert hit["end_line"] == 10


def test_unrelated_database_not_modified(tmp_path: Path) -> None:
    db = tmp_path / "unrelated.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE unrelated (value TEXT)")
        conn.execute("INSERT INTO unrelated VALUES ('preserve me')")
    before = db.read_bytes()
    with pytest.raises(ValueError, match="not a NexusCLI index"):
        Index(db)
    assert db.read_bytes() == before


def test_pdf_timeout_does_not_abort_scan(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from nexuscli import rag

    _pdf(project / "slow.pdf", "Slow document")
    _write(project, "valid.md", "safeaftertimeout")

    def timeout(*args: object, **kwargs: object) -> object:
        raise subprocess.TimeoutExpired("pdf-worker", rag.PDF_TIMEOUT)

    monkeypatch.setattr(rag.subprocess, "run", timeout)
    with Index(tmp_path / "idx.db") as index:
        stats = index.scan(project)
        assert stats["errors"] == 1
        assert "TimeoutError" in stats["warnings"][0]
        assert index.search("safeaftertimeout")


def test_pdf_worker_uses_isolated_python_without_api_key(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nexuscli import rag

    _pdf(project / "doc.pdf", "workerproof")
    monkeypatch.setenv("OPENAI_API_KEY", "neverpropagate")
    real_run = rag.subprocess.run
    observed: list[list[str]] = []

    def inspect(args: list[str], **kwargs: object) -> object:
        observed.append(args)
        assert "OPENAI_API_KEY" not in kwargs["env"]
        return real_run(args, **kwargs)

    monkeypatch.setattr(rag.subprocess, "run", inspect)
    with Index(tmp_path / "idx.db") as index:
        assert index.scan(project)["errors"] == 0
        assert index.search("workerproof")
    assert len(observed) == 1 and "-I" in observed[0]


def test_exact_identifier_wins_single_rank_tie(tmp_path: Path, project: Path, require_vector: None) -> None:
    for number in range(60):
        _write(project, f"a{number:02}.py", "unrelated semantic candidate")
    target = _write(project, "z.py", "uniquely_matched_identifier")

    def unhelpful_model(values: list[str]) -> list[list[float]]:
        return [[0.1, 1.0] if "uniquely_matched_identifier" == value.strip()
                else [1.0, 0.1] for value in values]

    with Index(tmp_path / "idx.db", unhelpful_model, "fixture-v1") as index:
        index.scan(project)
        assert index.search("uniquely_matched_identifier")[0]["path"] == str(target)


def test_known_token_in_semantic_query_is_redacted(tmp_path: Path, project: Path, require_vector: None) -> None:
    _write(project, "doc.md", "searchable")
    received: list[str] = []

    def spy(texts: list[str]) -> list[list[float]]:
        received.extend(texts)
        return [[1.0, 0.1] for _ in texts]

    token = "sk-proj-" + "Q" * 24
    with Index(tmp_path / "idx.db", spy, "fixture-v1") as index:
        index.scan(project)
        assert index.search(f"searchable {token}")
    assert token not in received[-1]
    assert "[REDACTED]" in received[-1]


def test_malformed_ignore_file_fails_closed_for_subtree(tmp_path: Path, project: Path) -> None:
    _write(project, "visible.py", "publicsearchtoken")
    _write(project, "subdir/private.py", "retiredprivatecontent")
    with Index(tmp_path / "idx.db") as index:
        index.scan(project)
        assert index.search("retiredprivatecontent")
        (project / "subdir/.gitignore").write_bytes(b"\xff\xfe\xff")
        _write(project, "subdir/new.py", "neverindexprivacy")
        result = index.scan(project)
        assert result["errors"] == 1
        assert result["deleted"] == 1
        assert index.search("retiredprivatecontent") == []
        assert index.search("neverindexprivacy") == []
        assert index.search("publicsearchtoken")


@pytest.mark.parametrize("data", [b"# " + b"x" * (64 * 1024), b"#\n" * 1025])
def test_over_limit_ignore_file_does_not_index_subtree(
    tmp_path: Path, project: Path, data: bytes,
) -> None:
    _write(project, "subdir/private.py", "mustremainexcluded")
    (project / "subdir/.gitignore").write_bytes(data)
    _write(project, "safe.py", "safecontent")
    with Index(tmp_path / "idx.db") as index:
        result = index.scan(project)
        assert result["errors"] == 1
        assert index.search("mustremainexcluded") == []
        assert index.search("safecontent")


def test_gitignore_escaped_space_and_literal_glob(tmp_path: Path, project: Path) -> None:
    _write(project, ".gitignore", "some\\ secret.py\nstar\\[.py\n")
    _write(project, "some secret.py", "secretwordone")
    _write(project, "star[.py", "secretwordtwo")
    _write(project, "starother.py", "publiccontent")
    with Index(tmp_path / "idx.db") as index:
        index.scan(project)
        assert not index.search("secretwordone OR secretwordtwo")
        assert index.search("publiccontent")


def test_unquoted_config_secret_and_bearer_are_redacted(tmp_path: Path, project: Path) -> None:
    value = "abcdefgh1234567890"
    bearer = "abc123def456ghi789jkl012"
    _write(project, "settings.yaml", f"importantconfig: yes\napi_key: {value}\nheader: Bearer {bearer}\n")
    with Index(tmp_path / "idx.db") as index:
        index.scan(project)
        hit = index.search("importantconfig")[0]
        assert value not in hit["text"]
        assert bearer not in hit["text"]
        assert hit["text"].count("[REDACTED]") == 2


def test_scan_lock_rejects_concurrent_writer_and_releases(
    tmp_path: Path, project: Path,
) -> None:
    db = tmp_path / "idx.db"
    _write(project, "a.py", "searchablecontent")
    with Index(db) as first, Index(db) as second:
        first.scan(project)
        with pytest.raises(RuntimeError, match="deliberate interruption"):
            with first._scan_lock():
                assert second.search("searchablecontent")
                with pytest.raises(RuntimeError, match="another index scan"):
                    second.scan(project)
                raise RuntimeError("deliberate interruption")
        assert second.scan(project)["unchanged"] == 1
        assert second.search("searchablecontent")
    lock_file = db.with_name(db.name + ".scan.lock")
    assert lock_file.exists()
    if os.name == "posix":
        assert stat.S_IMODE(lock_file.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="raw invalid UTF-8 POSIX names")
def test_undecodable_filename_does_not_abort_scan(tmp_path: Path, project: Path) -> None:
    bad_path = os.fsencode(project) + b"/bad-\xff.py"
    try:
        with open(bad_path, "wb") as stream:
            stream.write(b"neverindexbadname")
    except OSError as exc:
        # Some POSIX filesystems (notably macOS volumes) reject non-UTF-8
        # byte names rather than storing them.
        import errno
        if exc.errno not in (errno.EINVAL, errno.EILSEQ):
            raise
        pytest.skip("Filesystem rejects raw invalid UTF-8 filenames")
    _write(project, "safe.py", "safenamecontent")
    with Index(tmp_path / "idx.db") as index:
        result = index.scan(project)
        assert result["errors"] == 1
        assert "\\udcff" in result["warnings"][0]
        assert index.search("safenamecontent")
        assert not index.search("neverindexbadname")


def test_malformed_pdf_worker_chunk_rejected(tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from nexuscli import rag

    _pdf(project / "doc.pdf", "valid original content")
    _write(project, "safe.md", "safeworkercontent")

    def forged_worker(*args: object, **kwargs: object) -> object:
        kwargs["stdout"].write(b'[[["bad",1,2,"not an integer"]],false]')
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(rag.subprocess, "run", forged_worker)
    with Index(tmp_path / "idx.db") as index:
        result = index.scan(project)
        assert result["errors"] == 1
        assert index.search("safeworkercontent")
        assert not index.search("bad")


def test_gitignore_lf_records_keep_unicode_filename_separators(tmp_path: Path, project: Path) -> None:
    names = ["line\u2028break.py", "paragraph\u2029break.py", "next\u0085line.py"]
    (project / ".gitignore").write_bytes(("\r\n".join(names) + "\r\n").encode())
    for name in names:
        _write(project, name, "mustexcludeunicode")
    _write(project, "safe.py", "safeunicodecontent")
    with Index(tmp_path / "idx.db") as index:
        result = index.scan(project)
        assert not result["errors"]
        assert not index.search("mustexcludeunicode")
        assert index.search("safeunicodecontent")


def test_database_hardlink_rejected_without_modification(tmp_path: Path) -> None:
    db = tmp_path / "idx.db"
    with Index(db) as index:
        assert index.search("empty") == []
    before = db.read_bytes()
    alias = tmp_path / "alias.db"
    try:
        os.link(db, alias)
    except OSError:
        pytest.skip("hardlink creation unavailable on this machine")
    with pytest.raises(ValueError, match="singly-linked regular file"):
        Index(alias)
    assert db.read_bytes() == before


@pytest.mark.parametrize("value", ["123", [True, 1], ["9", 1], b"abc"])
def test_non_numeric_embedding_values_rejected(value: object) -> None:
    with pytest.raises(ValueError):
        _vector(value)


def test_embedding_batches_span_small_files_and_remain_bounded(
    tmp_path: Path, project: Path, require_vector: None,
) -> None:
    from nexuscli.rag import EMBED_BATCH

    count = EMBED_BATCH * 2 + 5
    for number in range(count):
        _write(project, f"doc-{number:03}.md", f"canine document {number}")
    batch_sizes: list[int] = []

    def spy(texts: list[str]) -> list[list[float]]:
        batch_sizes.append(len(texts))
        return _embed(texts)

    with Index(tmp_path / "idx.db", spy, "fixture-batch") as index:
        result = index.scan(project)
        assert result["embedded"] == result["indexed"] == count
        assert batch_sizes == [EMBED_BATCH, EMBED_BATCH, 5]
        assert index.scan(project)["embedded"] == 0
        assert batch_sizes == [EMBED_BATCH, EMBED_BATCH, 5]


def test_cross_file_embedding_partial_failure_recovers(
    tmp_path: Path, project: Path, require_vector: None,
) -> None:
    from nexuscli.rag import EMBED_BATCH

    count = EMBED_BATCH * 2 + 3
    for number in range(count):
        _write(project, f"doc-{number:03}.md", f"documentword{number:03} canine")
    calls = []

    def first_batch_only(texts: list[str]) -> list[list[float]]:
        calls.append(len(texts))
        if len(calls) > 1:
            raise ConnectionError("provider unavailable")
        return _embed(texts)

    db = tmp_path / "idx.db"
    with Index(db, first_batch_only, "fixture-batch") as index:
        initial = index.scan(project)
        assert initial["indexed"] == initial["chunks"] == count
        assert initial["embedded"] == EMBED_BATCH
        assert initial["embedding_errors"] == 1
        assert calls == [EMBED_BATCH, EMBED_BATCH]
    with Index(db) as index:
        assert index.search(f"documentword{count-1:03}")
    recovered_calls = []

    def restored(texts: list[str]) -> list[list[float]]:
        recovered_calls.append(len(texts))
        return _embed(texts)

    with Index(db, restored, "fixture-batch") as index:
        recovered = index.scan(project)
        assert recovered["unchanged"] == count
        assert recovered["embedded"] == count - EMBED_BATCH
        assert recovered["embedding_errors"] == 0
        assert recovered_calls == [EMBED_BATCH, 3]


def test_embedding_backfill_excludes_other_roots_and_stale_documents(
    tmp_path: Path, project: Path, require_vector: None,
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    _write(project, "kept.md", "visiblecanine")
    _write(project, "retired.md", "retiredprivacyword")
    _write(other, "private.md", "otherrootprivacyword")
    db = tmp_path / "idx.db"
    with Index(db) as index:
        index.scan(project)
        index.scan(other)
    _write(project, ".gitignore", "retired.md\n")
    received: list[str] = []

    def spy(texts: list[str]) -> list[list[float]]:
        received.extend(texts)
        return _embed(texts)

    with Index(db, spy, "batch-fixture") as index:
        result = index.scan(project)
        assert result["deleted"] == result["embedded"] == 1
        assert received == ["visiblecanine"]
        assert index.search("otherrootprivacyword", root=other)[0]["search_mode"] == "lexical"
        assert not index.search("retiredprivacyword", root=other)
