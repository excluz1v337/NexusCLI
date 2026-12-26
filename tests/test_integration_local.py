"""End-to-end socket-level local provider, SQLite index, retrieval and answer."""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from typer.testing import CliRunner

from nexuscli.cli import app
from nexuscli.provider import BASE_URLS
from nexuscli.rag import Index


@pytest.mark.parametrize("force_lexical", [False, True])
def test_local_http_provider_rag_and_answer(tmp_path, monkeypatch, force_lexical):
    if force_lexical:
        monkeypatch.setattr(Index, "_load_vector", lambda _: False)
    calls: list[tuple[str, dict]] = []

    class LocalModel(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return None

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, data))
            if self.path == "/v1/embeddings":
                result = {"data": [
                    {"index": i, "embedding": [1.0, 0.1] if "saturn" in text.lower() else [0.1, 1.0]}
                    for i, text in enumerate(data["input"])
                ]}
            elif self.path == "/v1/chat/completions":
                result = {"choices": [{"message": {"content": "The Saturn scheduler handles jobs [1]."}}]}
            else:
                self.send_error(404)
                return
            body = json.dumps(result).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), LocalModel)
    except OSError as exc:
        pytest.skip(f"Local loopback sockets unavailable: {type(exc).__name__}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setitem(BASE_URLS, "ollama", f"http://127.0.0.1:{server.server_port}/v1")
        monkeypatch.setenv("NEXUS_HOME", str(tmp_path / "state"))
        project = tmp_path / "project"
        project.mkdir()
        (project / "scheduler.md").write_text("The Saturn scheduler handles deferred jobs.", encoding="utf-8")
        (project / "storage.md").write_text("A storage engine holds documents.", encoding="utf-8")
        (project / ".env").write_text("PRIVATE_VALUE=synthetic-secret", encoding="utf-8")
        runner = CliRunner()
        prefix = ["--provider", "ollama", "--embedding-model", "test-embed"]
        indexed = runner.invoke(app, [*prefix, "index", str(project), "--json"])
        assert indexed.exit_code == 0, indexed.output
        stats = json.loads(indexed.stdout)
        vector = stats["vector_available"]
        if not force_lexical and os.environ.get("NEXUS_REQUIRE_VECTOR") == "1":
            assert vector, "sqlite-vec cannot load in the required vector CI environment"
        assert stats["embedded"] == (2 if vector else 0)
        if force_lexical:
            assert not vector
        found = runner.invoke(app, [*prefix, "search", "Saturn", "--json"])
        assert found.exit_code == 0
        results = json.loads(found.stdout)
        assert results[0]["path"].endswith("scheduler.md")
        assert results[0]["search_mode"] == ("hybrid" if vector else "lexical")
        answer = runner.invoke(app, [*prefix, "ask", "Saturn"])
        assert answer.exit_code == 0, answer.output
        assert "Saturn scheduler handles jobs" in answer.stdout
        assert any(path.endswith("/chat/completions") for path, _ in calls)
        assert any(path.endswith("/embeddings") for path, _ in calls) is vector
        assert "synthetic-secret" not in repr(calls)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
