import json
import random
from dataclasses import FrozenInstanceError

import pytest

from rtr import trust
from rtr.llm import ProviderUnavailable, Route, Seat, extract_json
from rtr.memory import JsonlMemory, MirroredMemory, WalrusMemory, decode, encode
from rtr.roundtable import RoundTable, domain
from rtr.sui import blob_id_from_u256


def test_encode_roundtrip():
    rec = {"kind": "seat_score", "seat": "a", "score": 7}
    assert decode(encode(rec)) == rec
    assert decode("not ours") is None


def test_extract_json_takes_last_object():
    text = 'format {"answer": "..."} thinking... final:\n```json\n{"answer": "Canberra {ok}", "sources": []}\n```'
    assert extract_json(text)["answer"] == "Canberra {ok}"
    with pytest.raises(ValueError):
        extract_json("no json here")


def test_trust_prior_and_weights():
    recs = [{"kind": "seat_score", "seat": "good", "score": 10}] * 4 + \
           [{"kind": "seat_score", "seat": "bad", "score": 0}] * 4
    w = trust.seat_weights(recs, ["good", "bad", "new"])
    assert w["new"] == 1.0
    assert w["good"] > 1.5 and w["bad"] < 0.5


def test_audit_distrusted_thresholds_malformed_rows_and_sorting():
    ledger = [
        {"domain": "z.example", "ok": 4, "dead": 3, "ci_high": 0.2},
        {"domain": "b.example", "ok": 5, "dead": 2, "ci_high": 0.1},
        {"domain": "a.example", "ok": 5, "dead": 2, "ci_high": 0.1},
        {"domain": "boundary.example", "ok": 4, "dead": 2, "ci_high": 0.5},
        {"domain": "one-dead.example", "ok": 4, "dead": 1, "ci_high": 0.1},
        {"domain": "no-ci.example", "ok": 0, "dead": 2, "ci_high": None},
        {"domain": "missing.example", "ok": 0, "dead": 2},
        {"ok": 0, "dead": 2, "ci_high": 0.1},
        {"domain": "missing-ok.example", "dead": 2, "ci_high": 0.1},
        {"domain": "missing-dead.example", "ok": 0, "ci_high": 0.1},
        {"domain": "string-count.example", "ok": "4", "dead": 2, "ci_high": 0.1},
        {"domain": "bool-count.example", "ok": True, "dead": 2, "ci_high": 0.1},
        {"domain": "bool-dead-urls.example", "ok": 0, "dead": 3, "dead_urls": True, "ci_high": 0.1},
        {"domain": "string-dead-urls.example", "ok": 0, "dead": 3, "dead_urls": "3", "ci_high": 0.1},
        {"domain": "bool-ci.example", "ok": 0, "dead": 2, "ci_high": False},
        {"domain": "string-ci.example", "ok": 0, "dead": 2, "ci_high": "0.1"},
        {"domain": True, "ok": 0, "dead": 2, "ci_high": 0.1},
        {"domain": "fractional-count.example", "ok": 1.5, "dead": 2, "ci_high": 0.1},
        None,
    ]

    flags = trust.audit_distrusted(ledger)

    assert flags == [
        trust.AuditFlag("a.example", 5, 2, 2, 0.1),
        trust.AuditFlag("b.example", 5, 2, 2, 0.1),
        trust.AuditFlag("z.example", 4, 3, 3, 0.2),
    ]
    with pytest.raises(FrozenInstanceError):
        flags[0].domain = "changed.example"


def test_seat_failover_records_route():
    calls = []

    def chat(route, messages, max_tokens, timeout):
        calls.append(route.provider)
        if route.provider == "openrouter":
            raise ProviderUnavailable("429")
        return '{"answer": "ok answer here"}'

    seat = Seat("s", [Route("openrouter", "m1"), Route("nim", "m2")])
    reply = seat.ask([], chat=chat)
    assert reply.route.provider == "nim" and calls == ["openrouter", "nim"]


def test_validate_rejects_and_fails_over():
    def chat(route, messages, max_tokens, timeout):
        return "thinking only" if route.model == "m1" else '{"answer": "fine"}'

    seat = Seat("s", [Route("nim", "m1"), Route("nim", "m2")])
    assert seat.ask([], chat=chat, validate=extract_json).route.model == "m2"


def _fake_chat(route, messages, max_tokens, timeout):
    prompt = messages[-1]["content"]
    if "strict grader" in prompt:
        # Grade by content: the answer containing "Canberra" is right.
        blocks = prompt.split("Answer ")[1:]
        scores = {b[0]: (9 if "Canberra is" in b else 2) for b in blocks}
        return json.dumps({"scores": scores, "sources": {"wikipedia.org": 8}, "best": "A", "why": "x"})
    answer = "Canberra is the capital." if route.model == "good" else "Sydney is the capital."
    return json.dumps({"answer": answer, "sources": ["https://en.wikipedia.org/wiki/Canberra"]})


def test_round_table_learns_across_runs(tmp_path):
    seats = [Seat("good", [Route("nim", "good")]), Seat("bad", [Route("nim", "bad")])]
    critic = Seat("critic", [Route("nim", "critic")])
    mem = JsonlMemory(tmp_path / "m.jsonl")
    table = RoundTable(seats, critic, mem, chat=_fake_chat, rng=random.Random(1))
    r1 = table.run("What is the capital of Australia?")
    assert r1.weights_before == {"good": 1.0, "bad": 1.0}
    assert r1.winner == "good"
    r2 = table.run("What is the capital of Australia?")
    assert r2.weights_before["good"] > 1.0 > r2.weights_before["bad"]  # memory changed the next run
    kinds = [r["kind"] for r in mem.recall()]
    assert kinds.count("seat_score") == 4 and "source_score" in kinds and "run" in kinds


def test_audit_plan_note_and_effects_only_list_new_domains(tmp_path):
    records = [{"kind": "source_score", "domain": "shared.example", "score": 0, "ts": 1.0}]
    audit_ledger = [
        {"domain": "shared.example", "ok": 0, "dead": 3, "ci_high": 0.2},
        {"domain": "audit.example", "ok": 1, "dead": 2, "ci_high": 0.3},
    ]
    table = RoundTable(
        [Seat("s", [Route("nim", "good")])],
        Seat("critic", [Route("nim", "critic")]),
        JsonlMemory(tmp_path / "audit-test.jsonl"),
        audit_ledger=audit_ledger,
    )

    _, note, effects = table.plan(records)

    assert note.count("shared.example") == 1
    assert "shared.example (mean" in note
    assert "Citation audits found most links on these domains dead. Do NOT cite them: audit.example (2/3)." in note
    assert any("told every seat to avoid 1 low-trust domains: shared.example" == effect for effect in effects)
    assert any("told every seat to avoid 1 audit-flagged domains: audit.example" == effect for effect in effects)


def test_audit_flagged_sources_are_stripped_before_critic_prompt(tmp_path):
    critic_prompts = []

    def chat(route, messages, max_tokens, timeout):
        prompt = messages[-1]["content"]
        if route.model == "critic":
            critic_prompts.append(prompt)
            return '{"scores": {"A": 8}, "sources": {}, "best": "A", "why": "ok"}'
        return json.dumps({
            "answer": "A sufficiently long answer for this test.",
            "sources": ["https://audit.example/claim"],
        })

    memory = JsonlMemory(tmp_path / "audit-strip-test.jsonl")
    table = RoundTable(
        [Seat("s", [Route("nim", "answer")])],
        Seat("critic", [Route("nim", "critic")]),
        memory,
        chat=chat,
        rng=random.Random(0),
        audit_ledger=[{"domain": "audit.example", "ok": 0, "dead": 2, "ci_high": 0.2}],
    )

    result = table.run("A test question?")

    assert result.seats[0].sources == []
    assert "audit.example" not in critic_prompts[0]
    assert "Sources: none" in critic_prompts[0]
    assert any("low-trust sources cited anyway, removed before grading: s: audit.example" == effect
               for effect in result.effects)
    assert "audit.example" not in json.dumps(memory.recall())


def test_no_audit_ledger_matches_explicit_none_for_plan_and_run(monkeypatch):
    class Memory:
        name = "test"

        def recall(self, query="", limit=100):
            return []

        def remember(self, records):
            return []

    monkeypatch.setattr("rtr.roundtable.now", lambda: 100.0)
    seats_a = [Seat("good", [Route("nim", "good")]), Seat("bad", [Route("nim", "bad")])]
    seats_b = [Seat("good", [Route("nim", "good")]), Seat("bad", [Route("nim", "bad")])]
    table_default = RoundTable(seats_a, Seat("critic", [Route("nim", "critic")]), Memory(),
                               chat=_fake_chat, rng=random.Random(0))
    table_none = RoundTable(seats_b, Seat("critic", [Route("nim", "critic")]), Memory(),
                            chat=_fake_chat, rng=random.Random(0), audit_ledger=None)

    assert table_default.plan([]) == table_none.plan([])
    default_result = table_default.run("What is the capital of Australia?")
    none_result = table_none.run("What is the capital of Australia?")
    for result in (default_result, none_result):
        for seat in result.seats:
            seat.latency_s = 0.0
    assert default_result == none_result


def test_memory_writes_are_identical_with_and_without_audit_ledger(monkeypatch):
    class Memory:
        name = "test"

        def __init__(self):
            self.writes = []

        def recall(self, query="", limit=100):
            return []

        def remember(self, records):
            self.writes.extend(json.loads(json.dumps(records)))
            return []

    def chat(route, messages, max_tokens, timeout):
        if route.model == "critic":
            return '{"scores": {"A": 8}, "sources": {"normal.example": 9}, "best": "A", "why": "ok"}'
        return json.dumps({
            "answer": "A sufficiently long answer for this test.",
            "sources": ["https://normal.example/claim"],
        })

    monkeypatch.setattr("rtr.roundtable.now", lambda: 100.0)
    memory_without_audit, memory_with_audit = Memory(), Memory()
    RoundTable(
        [Seat("s", [Route("nim", "answer")])],
        Seat("critic", [Route("nim", "critic")]),
        memory_without_audit,
        chat=chat,
        rng=random.Random(0),
    ).run("A test question?")
    RoundTable(
        [Seat("s", [Route("nim", "answer")])],
        Seat("critic", [Route("nim", "critic")]),
        memory_with_audit,
        chat=chat,
        rng=random.Random(0),
        audit_ledger=[{"domain": "audit.example", "ok": 0, "dead": 2, "ci_high": 0.2}],
    ).run("A test question?")

    assert memory_with_audit.writes == memory_without_audit.writes
    assert "audit.example" not in json.dumps(memory_with_audit.writes)


def test_walrus_backend_with_sdk_mock(tmp_path):
    memwal = pytest.importorskip("memwal")
    client = memwal.MemWalMockSync.create(namespace="t")
    mem = MirroredMemory(WalrusMemory(client, "t", "testnet"), JsonlMemory(tmp_path / "mirror.jsonl"))
    receipts = mem.remember([{"kind": "seat_score", "seat": "a", "score": 6}])
    assert receipts and receipts[0].status == "done" and receipts[0].ref
    assert any(r.get("seat") == "a" for r in mem.recall())


def test_domain_and_blob_id():
    assert domain("https://www.britannica.com/x") == "britannica.com"
    assert domain("https://user:pw@www.Example.com:8443/x") == "example.com:8443"
    assert domain("https://www.Example.com:8443/x") == "example.com:8443"
    assert len(blob_id_from_u256(12345)) == 43


def test_critic_rejects_flat_source_scores():
    from rtr.roundtable import _check_critic
    with pytest.raises(ValueError, match="too flat"):
        _check_critic({"scores": {"A": 8}, "sources": {"a.com": 10, "b.com": 10}}, ["A"])
    _check_critic({"scores": {"A": 8}, "sources": {"a.com": 9, "b.com": 6}}, ["A"])  # spread ok


def test_calibrate_source_scores_spreads_flat():
    from rtr.roundtable import calibrate_source_scores
    flat = {"nasa.gov": 10.0, "random-blog.xyz": 10.0, "britannica.com": 10.0}
    out = calibrate_source_scores(flat)
    assert max(out.values()) - min(out.values()) >= 2
    assert out["nasa.gov"] > out["random-blog.xyz"]
    already = {"nasa.gov": 9.0, "blog.xyz": 3.0}
    assert calibrate_source_scores(already) == already


def test_tatum_query_retries_on_429(monkeypatch):
    from rtr import sui

    class R:
        def __init__(self, code, data=None):
            self.status_code = code
            self.headers = {}
            self._data = data

        def json(self):
            return self._data

    calls = []

    class S:
        def post(self, *a, **k):
            calls.append(1)
            return R(429) if len(calls) < 3 else R(200, {"data": {"ok": 1}})

    monkeypatch.setattr(sui.time, "sleep", lambda s: None)
    t = sui.TatumSui(network="mainnet", session=S(), retries=4, backoff=0)
    t.key = "test"
    assert t.query("{ ok }") == {"ok": 1}
    assert len(calls) == 3


def test_snapshot_keeps_history_past_recall_limit():
    old = [{"kind": "seat_score", "seat": "a", "route": "nim:x", "score": 9, "ts": float(i)} for i in range(150)]
    snap = trust.snapshot(old, ts=150.0, runs=150)
    newer = [{"kind": "seat_score", "seat": "a", "route": "nim:x", "score": 1, "ts": 151.0}]
    # recall only returns the snapshot plus the newest raw score; nothing older is needed
    t = trust.seat_tracks([snap] + newer + old[-5:])
    assert t["a"].n == 151
    assert abs(t["a"].mean - (9 * 150 + 1) / 151) < 1e-9
    assert trust.model_tracks([snap])["nim:x"].n == 150


def test_latest_snapshot_wins():
    s1 = trust.snapshot([{"kind": "seat_score", "seat": "a", "score": 2, "ts": 1.0}], ts=1.0)
    s2 = trust.snapshot([{"kind": "seat_score", "seat": "a", "score": 8, "ts": 1.0},
                         {"kind": "seat_score", "seat": "a", "score": 8, "ts": 2.0}], ts=2.0)
    assert trust.seat_tracks([s2, s1])["a"].n == 2


def test_memory_changes_routes_and_prompt(tmp_path):
    seen_prompts = []

    def chat(route, messages, max_tokens, timeout):
        seen_prompts.append((route.model, messages[0]["content"]))
        return _fake_chat(route, messages, max_tokens, timeout)

    mem = JsonlMemory(tmp_path / "m.jsonl")
    mem.remember([{"kind": "seat_score", "seat": "s", "route": "nim:bad", "score": 1, "ts": 1.0},
                  {"kind": "seat_score", "seat": "s", "route": "nim:bad", "score": 2, "ts": 2.0},
                  {"kind": "source_score", "domain": "seo-farm.xyz", "score": 1, "ts": 2.0}])
    seats = [Seat("s", [Route("nim", "bad"), Route("nim", "good")])]
    table = RoundTable(seats, Seat("critic", [Route("nim", "critic")]), mem, chat=chat, rng=random.Random(0))
    r = table.run("What is the capital of Australia?")
    assert r.seats[0].route == "nim:good"  # remembered-bad model was moved behind the good one
    answer_prompt = next(p for m, p in seen_prompts if m == "good")
    assert "seo-farm.xyz" in answer_prompt
    assert any("demoted model nim:bad" in e for e in r.effects)
    assert any("removed before grading: none" in e for e in r.effects)
    snaps = [x for x in mem.recall() if x["kind"] == "ledger"]
    assert snaps and snaps[-1]["tallies"]["seat"]["s"][1] == 3


def test_council_adapter_feeds_ledger():
    from rtr.adapters import council_records
    recs = council_records([("glm", 6), ("qwen", 3), ("gemma", 0)], n_rankers=2, question_id="q",
                           routes={"glm": "nim:z-ai/glm"}, ts=1.0)
    assert [r["score"] for r in recs] == [10.0, 5.0, 0.0]
    w = trust.seat_weights(recs, ["glm", "qwen", "gemma"])
    assert w["glm"] > w["qwen"] > w["gemma"]
    assert trust.model_tracks(recs)["nim:z-ai/glm"].n == 1


def test_history_is_the_learning_curve():
    recs = [{"kind": "run", "ts": 2.0, "winner": "a", "weights_before": {"a": 1.2}},
            {"kind": "run", "ts": 1.0, "winner": "b", "weights_before": {"a": 1.0}}]
    assert [w["a"] for _, _, w in trust.history(recs)] == [1.0, 1.2]


def test_grpc_cross_check():
    from rtr.sui_grpc import cross_check
    assert cross_check("7", "abc", {"version": "7", "digest": "abc"})[0]
    ok, msg = cross_check("7", "abc", {"version": "8", "digest": "abc"})
    assert not ok and "DO NOT match" in msg


def test_low_weight_seat_goes_on_probation(tmp_path):
    mem = JsonlMemory(tmp_path / "m.jsonl")
    mem.remember([{"kind": "seat_score", "seat": "s", "route": "nim:x", "score": 0, "ts": float(i)} for i in range(4)])
    seats = [Seat("s", [Route("nim", "bad"), Route("nim", "good")])]
    table = RoundTable(seats, Seat("critic", [Route("nim", "critic")]), mem, chat=_fake_chat, rng=random.Random(0))
    r = table.run("What is the capital of Australia?")
    assert r.seats[0].route == "nim:good"
    assert any("on probation" in e for e in r.effects)


def test_snapshot_carries_learning_curve():
    runs = [{"kind": "run", "ts": float(i), "winner": "a", "weights_before": {"a": 1 + i / 10}} for i in range(3)]
    snap = trust.snapshot(runs, ts=3.0)
    later = {"kind": "run", "ts": 4.0, "winner": "a", "weights_before": {"a": 1.4}}
    # old run memories no longer recalled: the curve still comes back from the snapshot
    assert [round(w["a"], 2) for _, _, w in trust.history([snap, later])] == [1.0, 1.1, 1.2, 1.4]


def test_low_trust_sources_are_removed_before_grading(tmp_path):
    def chat(route, messages, max_tokens, timeout):
        if route.model == "critic":
            return _fake_chat(route, messages, max_tokens, timeout)
        return '{"answer": "Canberra is the capital.", "sources": ["https://seo-farm.xyz/a", "https://www.britannica.com/x"]}'

    mem = JsonlMemory(tmp_path / "m.jsonl")
    mem.remember([{"kind": "source_score", "domain": "seo-farm.xyz", "score": 1, "ts": 1.0}])
    table = RoundTable([Seat("s", [Route("nim", "good")])], Seat("critic", [Route("nim", "critic")]), mem,
                       chat=chat, rng=random.Random(0))
    r = table.run("What is the capital of Australia?")
    assert r.seats[0].sources == ["https://www.britannica.com/x"]
    assert any("s: seo-farm.xyz" in e for e in r.effects)


def test_replay_of_recorded_mainnet_run():
    from rtr.replay import labeled_run, proof_snapshot

    text = labeled_run()
    assert "REPLAY OF A REAL MAINNET RUN" in text
    assert "MEMORY CHANGED THIS RUN" in text
    assert "147 -> 161" in text
    assert "Do we lose most of our body heat through our heads?" in text
    proof = proof_snapshot()
    assert "161" in proof
    assert "gRPC" in proof
    assert "DONE" not in proof


def test_replay_page_has_no_live_form():
    from rtr.web import replay_page

    page = replay_page()
    assert "Replay mode" in page
    assert "147 -&gt; 161" in page
    assert "<form" not in page
    assert "REPLAY OF A REAL MAINNET RUN" in page


def _ledger_world():
    """A mirror of every write, and what Walrus recall returns: the newest snapshot plus newer raw scores."""
    old = [{"kind": "seat_score", "seat": s, "route": f"nim:{s}", "score": sc, "ts": float(i), "_blob_id": f"b{i:042d}"}
           for i, (s, sc) in enumerate([("good", 9), ("bad", 2)] * 30)]
    old += [{"kind": "source_score", "domain": "seo-farm.xyz", "score": 1, "ts": 61.0, "_blob_id": "s" * 43}]
    snap = dict(trust.snapshot(old, ts=62.0, runs=30), _blob_id="L" * 43)
    newer = [{"kind": "seat_score", "seat": "good", "route": "nim:good", "score": 8, "ts": 63.0, "_blob_id": "n" * 43}]
    mirror = old + [snap] + newer
    recalled = [snap] + newer + old[-3:]  # most old raw scores are no longer recalled
    return mirror, recalled


def test_amnesia_rebuilds_same_ledger_from_walrus_alone():
    from rtr.amnesia import amnesia_text, compare

    mirror, recalled = _ledger_world()
    seats = [Seat("good", [Route("nim", "good"), Route("nim", "alt")]), Seat("bad", [Route("nim", "bad"), Route("nim", "alt")])]
    chain = {r["_blob_id"] for r in mirror}
    a = compare(recalled, mirror, seats, chain, "(test)")
    assert a.same_ledger and a.all_onchain and a.ok, a.diffs
    assert a.found_onchain == a.with_blob_id == len(recalled)
    assert any("on probation" in e for e in a.effects)  # the rebuilt ledger still changes the next run
    assert any("seo-farm.xyz" in e for e in a.effects)
    text = amnesia_text(a)
    assert "RESULT: PASS" in text and "0, identical" in text


def test_amnesia_flags_lost_memory_and_missing_blob():
    from rtr.amnesia import compare

    mirror, recalled = _ledger_world()
    seats = [Seat("good", [Route("nim", "good")]), Seat("bad", [Route("nim", "bad")])]
    lossy = [r for r in recalled if r.get("kind") != "ledger"]  # snapshot lost: the old record is forgotten
    a = compare(lossy, mirror, seats, {r["_blob_id"] for r in mirror})
    assert not a.same_ledger and not a.ok
    b = compare(recalled, mirror, seats, {"n" * 43})  # Tatum cannot find most recalled blobs
    assert b.same_ledger and not b.all_onchain and len(b.missing) == len(recalled) - 1


def test_tatum_proof_works_without_api_key(monkeypatch):
    from rtr import sui

    monkeypatch.setenv("RTR_TATUM_KEYLESS", "1")
    sent = []

    class Resp:
        status_code, headers = 200, {}

        def __init__(self, data):
            self._d = data

        def json(self):
            return {"data": self._d}

    class S:
        def post(self, url, json, headers, timeout):
            sent.append(headers)
            q = json["query"]
            if "checkpoint" in q:
                return Resp({"checkpoint": {"sequenceNumber": 7}})
            if "object(address" in q:
                return Resp({"object": {"version": 1, "digest": "d", "asMoveObject": {"contents": {
                    "type": {"repr": "0x1::account::MemWalAccount"},
                    "json": {"owner": "0xowner", "active": True, "delegate_keys": [1]}}}}})
            return Resp({"address": {"objects": {"nodes": [{"address": "0xb", "contents": {
                "type": {"repr": "0x2::blob::Blob"}, "json": {"blob_id": "12345", "size": 9}}}],
                "pageInfo": {"hasNextPage": False, "endCursor": None}}}})

    t = sui.TatumSui(network="mainnet", session=S())
    p = t.proof("0xacc")
    assert t.keyless and not p.errors and p.blob_count == 1
    assert all("x-api-key" not in h for h in sent)
    assert "anonymous" in p.rpc


def test_blob_ids_link_to_walruscan():
    from rtr.replay import link_blobs, run_transcript
    from rtr.web import linkify

    bid = "pGiD_Lrwu_Fc0NVoiE1pSI-n123Nr6ydp3Kzl-dJSJY"
    assert link_blobs(f"  done blob={bid} job=x").endswith("https://walruscan.com/mainnet/blob/" + bid)
    assert "https://walruscan.com/mainnet/blob/" in run_transcript()
    pkg = "0x" + "ab" * 32
    html_ = linkify(f"blob={bid}  https://walruscan.com/mainnet/blob/{bid} type {pkg}::account::X")
    assert f'href="https://walruscan.com/mainnet/blob/{bid}"' in html_
    assert f'href="https://suiscan.xyz/mainnet/object/{pkg}"' in html_
    assert html_.count("walruscan.com") == 1  # the plain URL is folded into the link


def test_static_page_embeds_amnesia_and_links():
    from rtr.web import render_static

    bid = "pGiD_Lrwu_Fc0NVoiE1pSI-n123Nr6ydp3Kzl-dJSJY"
    page = render_static([], f"done blob={bid}", "", "mainnet", "note", "RESULT: PASS")
    assert "Amnesia test" in page and "RESULT: PASS" in page
    assert f'href="https://walruscan.com/mainnet/blob/{bid}"' in page and "<form" not in page
