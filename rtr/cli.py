"""Command line: ``python -m rtr {ask,replay,trust,proof,amnesia,snapshot,serve,audit,audit-ledger,audit-page}``."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from .audit import audit, audit_summary, domain_ledger, ledger_csv, render_audit_page
from . import config, trust
from .llm import default_seats
from .memory import JsonlMemory, MirroredMemory, WalrusMemory
from .questions import PUBLIC_QUESTIONS
from .render import history_text, proof_text, run_text, tracks_text
from .roundtable import RoundTable


def build_memory(backend: str):
    mirror = JsonlMemory(config.state_dir() / f"memory-{config.network()}.jsonl")
    if backend == "jsonl":
        return mirror
    return MirroredMemory(WalrusMemory.from_config(), mirror)


def build_table(backend: str, audit_ledger: list[dict] | None = None) -> RoundTable:
    seats, critic = default_seats()
    return RoundTable(seats, critic, build_memory(backend), audit_ledger=audit_ledger)


def _load_audit_ledger(path: str | None) -> tuple[list[dict] | None, int]:
    if path is None:
        return None, 0
    try:
        ledger = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as e:
        print(f"cannot read audit ledger {path}: {e}", file=sys.stderr)
        return None, 2
    except (json.JSONDecodeError, UnicodeError) as e:
        print(f"invalid audit ledger JSON in {path}: {e}", file=sys.stderr)
        return None, 2
    if not isinstance(ledger, list):
        print(f"invalid audit ledger {path}: expected a JSON list", file=sys.stderr)
        return None, 2
    return ledger, 0


def _log(text: str, log: Path | None) -> None:
    print(text, flush=True)
    if log:
        with log.open("a") as f:
            f.write(text + "\n")


def _blob_count() -> int | None:
    """Walrus Blob objects owned by the MemWal account owner, read via Tatum (None if unavailable)."""
    try:
        from .sui import TatumSui

        p = TatumSui().proof(config.get("MEMWAL_ACCOUNT_ID") or "")
        return None if p.errors else p.blob_count
    except Exception:  # noqa: BLE001
        return None


def cmd_ask(args) -> int:
    audit_ledger, error = _load_audit_ledger(args.audit_ledger)
    if error:
        return error
    table = build_table(args.memory, audit_ledger=audit_ledger)
    log = Path(args.log) if args.log else None
    qs = args.question or PUBLIC_QUESTIONS[: args.n]
    for q in qs:
        _log(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S %Z')} | network={config.network()} "
             f"| memory={table.memory.name} ===", log)
        before = _blob_count() if args.memory == "walrus" else None
        r = table.run(q)
        _log(run_text(r), log)
        if before is not None:
            writes = sum(1 for x in r.receipts if x.status == "done")
            after = _blob_count()
            if after is None:
                _log("TATUM RECEIPT: Blob count unavailable after the run", log)
            else:
                verdict = "matches" if after - before == writes else "DOES NOT match (relayer may still be settling)"
                _log(f"TATUM RECEIPT (Sui Mainnet via Tatum): Walrus Blob objects {before} -> {after} "
                     f"(+{after - before}); {writes} memory writes this run; {verdict}", log)
    return 0


def cmd_trust(args) -> int:
    audit_ledger, error = _load_audit_ledger(args.audit_ledger)
    if error:
        return error
    recs = build_memory(args.memory).recall(limit=100)
    snap = trust.latest_snapshot(recs)
    print(f"{len(recs)} memories recalled"
          + (f"; ledger snapshot from {time.strftime('%Y-%m-%d %H:%M %Z', time.localtime(float(snap['ts'])))}"
             f" covering {snap.get('runs', '?')} runs" if snap else "; no ledger snapshot yet"))
    print(tracks_text("SEATS", trust.seat_tracks(recs)))
    print(tracks_text("MODELS (route that actually answered)", trust.model_tracks(recs)))
    print(tracks_text("SOURCES", trust.source_tracks(recs)))
    print(history_text(trust.history(recs)))
    print("AUDIT-FLAGGED SOURCES")
    flags = trust.audit_distrusted(audit_ledger or [])
    if flags:
        for flag in flags:
            print(f"  {flag.domain}: {flag.dead}/{flag.ok + flag.dead} dead "
                  f"(CI high {flag.ci_high:.3f})")
    else:
        print("  (none)")
    return 0


def cmd_proof(args) -> int:
    from .sui import TatumSui

    account = config.get("MEMWAL_ACCOUNT_ID")
    if not account:
        print("MEMWAL_ACCOUNT_ID missing", file=sys.stderr)
        return 1
    p = TatumSui().proof(account)
    print(proof_text(p))
    try:
        from .sui_grpc import TatumSuiGrpc, cross_check

        for attempt in range(4):  # free Tatum plan: 3 requests/s, and the GraphQL paging above just used them
            time.sleep(1.5 * (attempt + 1))
            try:
                g = TatumSuiGrpc()
                info = g.service_info()
                _, msg = cross_check(p.account_version, p.account_digest, g.get_object(account))
                break
            except Exception as e:
                if "429" not in str(e) or attempt == 3:
                    raise
        print(f"CROSS-CHECK via Tatum Sui gRPC ({g.target}, chain={info.get('chain')}, "
              f"checkpoint {info.get('checkpointHeight')}): {msg}")
    except ImportError:
        print("CROSS-CHECK via Tatum Sui gRPC skipped (pip install grpcio grpcio-reflection protobuf)")
    except Exception as e:  # informational; the GraphQL proof above stands on its own  # noqa: BLE001
        print(f"CROSS-CHECK via Tatum Sui gRPC failed: {type(e).__name__}: {str(e)[:160]}")
    return 0


def cmd_amnesia(args) -> int:
    """Rebuild the ledger from Walrus alone, compare with the local mirror, check every blob via Tatum."""
    from .amnesia import amnesia_text, compare
    from .sui import TatumSui

    mirror_path = Path(args.mirror) if args.mirror else config.state_dir() / f"memory-{config.network()}.jsonl"
    if not mirror_path.exists():
        print(f"local mirror not found: {mirror_path} (pass --mirror)", file=sys.stderr)
        return 2
    t0 = time.time()
    recalled = WalrusMemory.from_config().recall(limit=100)  # Walrus only: no mirror fallback
    recall_s = time.time() - t0
    mirror = JsonlMemory(mirror_path).recall(limit=10**9)
    chain: set[str] | None = None
    note = ""
    account = config.get("MEMWAL_ACCOUNT_ID")
    if account:
        sui = TatumSui()
        p = sui.proof(account)
        if p.errors:
            note = "(Tatum read incomplete: " + "; ".join(p.errors)[:160] + ")"
        else:
            chain = {b["blob_id"] for b in p.blobs}
            note = "(Tatum GraphQL, " + ("no API key)" if sui.keyless else "API key)")
    else:
        note = "(MEMWAL_ACCOUNT_ID missing)"
    seats, _ = default_seats()
    a = compare(recalled, mirror, seats, chain, note)
    print(f"=== {time.strftime('%Y-%m-%d %H:%M:%S %Z')} | network={config.network()} | "
          f"read-only: recall + Tatum reads, no writes | Walrus recall took {recall_s:.1f}s ===")
    print(amnesia_text(a, config.network()))
    return 0 if a.ok else 1


def cmd_snapshot(args) -> int:
    from .web import render_static

    recs = build_memory(args.memory).recall(limit=100)
    last = Path(args.last_run).read_text().split("=== ")[-1] if args.last_run else "No run."
    last = "\n".join(l for l in last.splitlines()[1:] if not l.startswith("ask_exit"))
    proof = Path(args.proof).read_text().replace("DONE", "").strip() if args.proof else ""
    note = f"Snapshot taken {time.strftime('%Y-%m-%d %H:%M %Z')} from Walrus Memory ({config.network()})."
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    amnesia = Path(args.amnesia).read_text().strip() if args.amnesia else ""
    out.write_text(render_static(recs, last, proof, config.network(), note, amnesia))
    print(f"wrote {out}")
    return 0


def cmd_replay(args) -> int:
    from .replay import labeled_run, proof_snapshot

    path = Path(args.file) if args.file else None
    print(labeled_run(path))
    print()
    print(proof_snapshot())
    return 0


def cmd_serve(args) -> int:
    from .web import serve, serve_replay

    if args.replay:
        serve_replay(port=args.port)
        return 0
    serve(build_table(args.memory), port=args.port)
    return 0


def _reject_output_overwrite(output: str | Path, inputs: list[str | Path]) -> None:
    resolved_output = Path(output).resolve()
    if any(resolved_output == Path(input_path).resolve() for input_path in inputs):
        raise ValueError("--out must not overwrite an input file")


def cmd_audit(args) -> int:
    protected_inputs: list[str | Path] = list(args.files)
    if args.cache:
        protected_inputs.extend((args.cache, f"{args.cache}.texts"))
    _reject_output_overwrite(args.out, protected_inputs)
    rows = audit(args.files, cache=args.cache, offline=args.offline)
    output = Path(args.out)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
    )
    print(audit_summary(rows))
    return 0


def cmd_audit_ledger(args) -> int:
    if args.out:
        _reject_output_overwrite(args.out, [args.file])
    rows = [
        json.loads(line)
        for line in Path(args.file).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    ledger = domain_ledger(rows, min_n=args.min_n)
    if args.out and Path(args.out).suffix.lower() == ".csv":
        output = ledger_csv(ledger)
    elif args.out and Path(args.out).suffix.lower() == ".json":
        output = json.dumps(ledger, indent=2, ensure_ascii=False) + "\n"
    elif args.out:
        raise ValueError("--out must end in .csv or .json")
    else:
        output = json.dumps(ledger, indent=2, ensure_ascii=False) + "\n"
    if args.out:
        output_path = Path(args.out)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(output, encoding="utf-8")
    else:
        sys.stdout.write(output)
    return 0


def cmd_audit_page(args) -> int:
    _reject_output_overwrite(args.out, [args.file])
    ledger = json.loads(Path(args.file).read_text(encoding="utf-8"))
    page = render_audit_page(
        ledger,
        title=args.title,
        min_n=args.min_n,
        generated=args.generated,
    )
    output = Path(args.out)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(page, encoding="utf-8")
    return 0



def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="rtr", description="Round Table Recall")
    p.add_argument("--memory", choices=["walrus", "jsonl"], default="walrus")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("ask", help="run the round table on public questions")
    a.add_argument("question", nargs="*")
    a.add_argument("-n", type=int, default=1, help="number of built-in public questions when none given")
    a.add_argument("--log", help="append the transcript to this file")
    a.add_argument("--audit-ledger", help="local domain-ledger JSON from `audit-ledger --out x.json`")
    a.set_defaults(fn=cmd_ask)
    t = sub.add_parser("trust", help="show remembered track records")
    t.add_argument("--audit-ledger", help="local domain-ledger JSON from `audit-ledger --out x.json`")
    t.set_defaults(fn=cmd_trust)
    sub.add_parser("proof", help="read the MemWal account and blobs via Tatum").set_defaults(fn=cmd_proof)
    am = sub.add_parser("amnesia", help="forget the local copy: rebuild the ledger from Walrus, check blobs via Tatum")
    am.add_argument("--mirror", help="local mirror to compare against (default: the state dir's jsonl)")
    am.set_defaults(fn=cmd_amnesia)
    sn = sub.add_parser("snapshot", help="write a static read-only demo page")
    sn.add_argument("-o", "--out", default="docs/index.html")
    sn.add_argument("--last-run", help="ask log whose last run is shown")
    sn.add_argument("--proof", help="saved `rtr proof` output to embed")
    sn.add_argument("--amnesia", help="saved `rtr amnesia` output to embed")
    sn.set_defaults(fn=cmd_snapshot)
    rpl = sub.add_parser("replay", help="print a recorded Mainnet run (no model or Tatum call)")
    rpl.add_argument("--file", help="alternate recorded-run transcript")
    rpl.set_defaults(fn=cmd_replay)
    s = sub.add_parser("serve", help="minimal demo web page")
    s.add_argument("--port", type=int, default=8787)
    s.add_argument("--replay", action="store_true", help="serve the recorded Mainnet run; no keys, no live ask")
    s.set_defaults(fn=cmd_serve)
    au = sub.add_parser("audit", help="audit citations in local documents")
    au.add_argument("files", nargs="+")
    au.add_argument("--out", required=True, help="write audit rows as JSONL")
    au.add_argument("--cache", help="reuse URL checks and cached response text")
    au.add_argument("--offline", action="store_true", help="mark uncached URLs unchecked without fetching")
    au.set_defaults(fn=cmd_audit)
    al = sub.add_parser("audit-ledger", help="summarize audit rows by source domain")
    al.add_argument("file", help="audit JSONL input")
    al.add_argument("--out", help="write ledger as CSV or JSON based on extension")
    al.add_argument("--min-n", type=int, default=1)
    al.set_defaults(fn=cmd_audit_ledger)
    ap = sub.add_parser("audit-page", help="render a static source-reliability page from ledger JSON")
    ap.add_argument("file", help="domain-ledger JSON input")
    ap.add_argument("--out", required=True, help="write the static HTML page")
    ap.add_argument("--title", default="Round Table Recall source reliability")
    ap.add_argument("--min-n", type=int, default=5)
    ap.add_argument("--generated", help="include a generated-at timestamp")
    ap.set_defaults(fn=cmd_audit_page)
    args = p.parse_args(argv)
    return args.fn(args)
