import json
from types import SimpleNamespace

import pytest

from rtr import cli
from rtr.llm import Route, Seat


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (None, "cannot read audit ledger"),
        ("{invalid", "invalid audit ledger JSON"),
        ("{}", "expected a JSON list"),
    ],
)
def test_ask_rejects_missing_or_invalid_audit_ledger(tmp_path, capsys, monkeypatch, content, message):
    path = tmp_path / "audit-ledger.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(cli, "build_table", lambda *args, **kwargs: pytest.fail("table should not be built"))

    code = cli.main(["--memory", "jsonl", "ask", "Question?", "--audit-ledger", str(path)])

    assert code == 2
    assert message in capsys.readouterr().err


def test_ask_loads_audit_ledger_and_passes_it_to_the_table(tmp_path, monkeypatch):
    ledger = [{"domain": "audit.example", "ok": 0, "dead": 2, "ci_high": 0.2}]
    path = tmp_path / "audit-ledger.json"
    path.write_text(json.dumps(ledger), encoding="utf-8")
    received = {}

    def build_table(backend, audit_ledger=None):
        received["backend"] = backend
        received["audit_ledger"] = audit_ledger
        return SimpleNamespace(memory=SimpleNamespace(name="test"))

    monkeypatch.setattr(cli, "build_table", build_table)

    assert cli.main([
        "--memory", "jsonl", "ask", "-n", "0", "--audit-ledger", str(path),
    ]) == 0
    assert received == {"backend": "jsonl", "audit_ledger": ledger}


def test_trust_prints_audit_flagged_sources(tmp_path, monkeypatch, capsys):
    path = tmp_path / "audit-ledger.json"
    path.write_text(json.dumps([
        {"domain": "audit.example", "ok": 0, "dead": 2, "ci_high": 0.2},
    ]), encoding="utf-8")

    class Memory:
        def recall(self, limit=100):
            return []

    monkeypatch.setattr(cli, "build_memory", lambda backend: Memory())

    assert cli.main(["--memory", "jsonl", "trust", "--audit-ledger", str(path)]) == 0
    output = capsys.readouterr().out
    assert "AUDIT-FLAGGED SOURCES" in output
    assert "audit.example: 2/2 dead (CI high 0.200)" in output


def test_build_table_passes_audit_ledger_to_round_table(monkeypatch):
    seats = [Seat("seat", [Route("nim", "answer")])]
    critic = Seat("critic", [Route("nim", "critic")])
    ledger = [{"domain": "audit.example", "ok": 0, "dead": 2, "ci_high": 0.2}]
    monkeypatch.setattr(cli, "default_seats", lambda: (seats, critic))
    monkeypatch.setattr(cli, "build_memory", lambda backend: SimpleNamespace(name=backend))

    table = cli.build_table("jsonl", ledger)

    assert table.audit_flags[0].domain == "audit.example"
