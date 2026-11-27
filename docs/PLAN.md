# Round Table Recall idea plan

Owner review · Snowden, Mission Winning LLC · 2026-11-27

## Summary

Build a local-first citation audit for small teams that review public research produced by LLM workflows. The first user is a developer reviewing research in Mission Winning's planning loop. They need to see which passages support an answer, when to abstain, and whether a model's past performance helps choose a better answer next time. Start with a bounded offline experiment and preserve the existing hackathon demo as a public example of persistent memory.

## Current state

- The public MIT-licensed Python 3.11+ project has a CLI, a loopback-only demo server, and a read-only GitHub Pages snapshot. `rtr/roundtable.py` runs three answer seats and a blind critic. `rtr/trust.py` calculates weights and routing changes. `rtr/memory.py` implements local JSONL, Walrus and mirrored backends. `rtr/sui.py` and `rtr/sui_grpc.py` read proof through Tatum. `rtr/adapters.py` already ingests council rankings. [README](../README.md) · [Public demo](https://snedz.github.io/round-table-recall/)
- Full history begins November 9. On November 9–10 the project added snapshots, probation and route demotion, removal of low-trust citations before grading, offline replay and a Walrus-only rebuild check. Default branch `master` was at `8bae003` (November 10, blog publication) at review time. The README, demo script, draft and published blog, and historical submission checklist document the prior research and intended reuse. No current `AGENTS.md`, separate spec or plan was present. [Commit history](https://github.com/Snedz/round-table-recall/commits/master/) · [Submission checklist at f1119ac](https://github.com/Snedz/round-table-recall/blob/f1119ac/SUBMIT_CHECKLIST.md) · [Published blog](https://snedz.github.io/round-table-recall/blog.html) · [Demo script](../DEMO_SCRIPT.md)
- Quick checks on November 27: `.venv/bin/python -m pytest -q` passed all 27 tests in 0.23 s. `python -m rtr replay` worked from the checkout. A wheel built successfully with `uv build --wheel` from a clean archived tree. Replay from the installed wheel outside the checkout raised `FileNotFoundError` because `preview/replay-run.txt` was absent. Live provider calls, Walrus writes and Tatum proof were outside the quick checks. [Tests](../tests/test_core.py) · [Packaging](../pyproject.toml) · [Replay implementation](../rtr/replay.py)
- The recorded demo shows a receipt matching 14 new writes (147 → 161 blobs). The recorded amnesia check rebuilt the same ledger from 126 recalled records and checked 126/126 blob references onchain. Today the critic grades answers and model-supplied citation URLs or domains without reading the supporting passage. The records establish recovery and observability. Answer accuracy and the effect of memory on that accuracy remain unmeasured. [Replay transcript](../preview/replay-run.txt) · [Amnesia log](../preview/amnesia.log) · [Current scoring loop](../rtr/roundtable.py)

## Research findings

- **Workflow to validate.** Snowden's published writeup describes a recurring planning loop where models draft and review each other's work, and the owner wants a record of which reviewers catch real problems. Start with the narrow case of verifying public factual claims before using them in a brief, benchmark or planning decision. Developers and evaluation engineers who maintain similar loops are the next audience to test. Repeated use, review-time savings and willingness to pay are hypotheses. [Project writeup](https://snedz.github.io/round-table-recall/blog.html)
- **Citation quality and judge bias.** ALCE evaluates correctness and citation quality separately with retrieved passages. On its ELI5 dataset, even the best evaluated systems lacked complete citation support roughly half the time. Zheng et al. describe LLM judge position, verbosity and self-enhancement biases. RTR already randomizes answer order, and a single critic's ratings still supply the feedback that changes its future picks. Use independent human labels, passage-level evidence and a fixed benchmark to measure the effect of that feedback. [ALCE paper](https://arxiv.org/abs/2305.14627) · [LLM-as-a-judge study](https://arxiv.org/abs/2306.05685)
- **Research products.** ChatGPT Deep Research produces cited reports from the web, selected sites and user-provided sources. Perplexity already offers cited search, Deep Research and a Model Council that synthesizes multiple answers and surfaces disagreement. Its pricing page shows Free, Pro at $17/month and Max at $167/month at annual billing rates. Standalone Model Council on web and iOS is a Max/Enterprise Max feature, and paid Computer plans offer it as a credit-consuming skill. The council format itself offers little differentiation. [ChatGPT Deep Research](https://help.openai.com/en/articles/10500283-deep-research-in-chatgpt) · [Perplexity pricing](https://www.perplexity.ai/hub/pricing) · [Perplexity Model Council](https://www.perplexity.ai/help-center/en/articles/13641704-what-is-model-council)
- **Evaluation alternatives.** Braintrust already offers stored, comparable agent evaluation runs, with Starter at $0 and Pro listed at $249/month. Inspect AI supports custom scorers and is usable locally. A manual source review in a spreadsheet is the pilot baseline for reviewer effort. The project-specific opportunity is a reproducible, claim-level report on how a persistent model track record affects selections, with the evidence and decisions available in local files. Launch the pilot as an open-source CLI with no hosted billing. [Braintrust experiments](https://www.braintrust.dev/docs/evaluate/run-evaluations) · [Braintrust pricing](https://www.braintrust.dev/pricing) · [Inspect scorers](https://inspect.aisi.org.uk/scorers.html)
- **Hackathon context.** Walrus × Tatum Total Recall ran October 20 to November 10, 2026, closing at 17:00 UTC. The Smart Agents for Real Life track emphasized memory that affects recurring workflows. Requirements included Walrus Memory writes on Mainnet, at least 10 stored memories, Tatum RPC where relevant, a published blog, a working demo with a 2–3 minute video, and a GitHub repo. The track offered $1,000 across three places and organizers have published the winners. The existing artifacts belong to the completed event. [Official rules](https://thewalrussessions.wal.app/tatum-total-recall/index.html) · [Track details](https://tatum.io/hackathon/total-recall) · [Published results](https://tatum.io/blog/total-recall-winners)
- **Platform and operating constraints.** Keep Milestone 1 on the Python CLI with local files. Underlying Walrus blob data is public, and Walrus Memory's Seal-encrypted blobs are accessible as ciphertext. Its managed relayer handles plaintext before encryption. The hackathon reported zero out-of-pocket cost with the managed relayer, while Walrus lists underlying storage at $0.023 per encoded GB-month plus Sui transactions, with fixed metadata overhead per blob. Tatum documents Sui GraphQL and gRPC, and its free plan has request and credit limits. OpenRouter free routes also have quota limits. Treat live costs, service terms and retention as variables for any later pilot. [Walrus Memory security model](https://docs.wal.app/walrus-memory/fundamentals/architecture/data-flow-security-model) · [Walrus storage costs](https://docs.wal.app/docs/system-overview/storage-costs) · [Tatum Sui interfaces](https://docs.tatum.io/reference/rpc-sui) · [Tatum pricing](https://tatum.io/pricing) · [OpenRouter limits](https://openrouter.ai/docs/api/reference/limits)

## Reuse candidates

GitHub metadata checked November 27, 2026. Activity is the default branch's latest commit date. The three licensed candidates have permissive licenses.

| GitHub repository | License | Stars | Last activity (UTC) | How to use it |
| --- | --- | ---: | --- | --- |
| [princeton-nlp/ALCE](https://github.com/princeton-nlp/ALCE) | MIT | 533 | [2024-10-09](https://github.com/princeton-nlp/ALCE/commit/246c476a4edfc564266b7346b6e29ef4861ae937) | Use its citation correctness and completeness definitions for the rubric. Build a small human-labeled public corpus for the initial pilot. Check upstream dataset and passage rights separately before importing any examples. |
| [UKGovernmentBEIS/inspect_ai](https://github.com/UKGovernmentBEIS/inspect_ai) | MIT | 3,354 | [2026-11-27](https://github.com/UKGovernmentBEIS/inspect_ai/commit/9cca7581ce1698b073275a2eff01dae498e20274) | If the pilot needs larger or repeated model sweeps, map each audit case to an Inspect sample and wrap claim verdicts in a custom scorer to compare and export run logs. Keep the initial replay in the existing Python test and CLI stack. |
| [MystenLabs/walrus-memory](https://github.com/MystenLabs/walrus-memory) | Apache-2.0 | 140 | [2026-11-26](https://github.com/MystenLabs/walrus-memory/commit/e0ab39c772f580d2a79aeb149d5b488c5b376b1f) | Retain the existing `memwal` SDK adapter behind `MemoryBackend`. For the optional portability demo, write a public audit manifest digest and aggregate scores and recover them through Walrus with Tatum proof. |
| [karpathy/llm-council](https://github.com/karpathy/llm-council) | No license verified | 27,045 | [2025-11-22](https://github.com/karpathy/llm-council/commit/92e1fccb1bdcf1bab7221aa9ed90f9dc72529131) | Reference only. Exercise RTR's existing council adapter with synthetic ranking fixtures if a reviewer pilot needs that input. Require licensing clearance for any upstream code reuse. |

## Options considered

| Direction | Advantage | Limitation |
| --- | --- | --- |
| Keep the current multi-model public research assistant | Fastest way to preserve and polish the working demo. | Competes with products that already provide cited answers and multi-model synthesis. The current judge feedback gives weak evidence of accuracy. |
| **Build a local-first citation audit (chosen)** | Gives the planning loop a concrete artifact to review and isolates whether evidence checks or memory weighting improve decisions. It reuses the runner, ledger and replay. | Preparing independent labels takes time and a small offline set only supports a directional finding. |
| Extract the trust ledger into the internal planning council | Closest to the recurring workflow described in the blog and the existing adapter gives it a starting point. | A receiving workflow, specific review labels and a ledger owner are still needed. Unvalidated reputation would carry over to higher-impact decisions. |
| Preserve the demo and pause | Keeps the public hackathon artifacts available with minimal maintenance. | Leaves the evidence and memory questions unanswered. Choose this if the owner cannot supply review time or a pilot workflow. |

## Final idea

Round Table Recall becomes a local citation audit for people reviewing public AI research drafts. It takes a question, candidate answers and a fixed bundle of cited passages, then produces a report with claim-level verdicts, supporting excerpts, provenance and abstentions. It replays the same inputs with and without remembered weights so the reviewer can see what changed and why. Walrus and Tatum remain an opt-in demonstration of portable storage and proof for approved public artifacts.

## Milestones

### Milestone 1 — Offline evidence audit and decision gate

**Deliverable.** A keyless CLI benchmark and replay artifact with a machine-readable JSON report and a human-readable Markdown report. Reuse the roundtable results, local JSONL memory, injectable chat seam and existing replay patterns. Keep the pilot in one public, low-stakes topic area, such as earth and space science. Limit evidence to curated passages with recorded URL, retrieval date, excerpt and content digest. Use original, openly licensed or public-domain passages cleared for fixture publication. Keep the benchmark runner offline.

1. Freeze 30 distinct questions, with 10 calibration cases and 20 held-out cases grouped to keep near-duplicate claims together. Store three fixed candidate answers and current critic outputs per question. Independently label both the citation support for each claim and whether each answer correctly and sufficiently addresses the question. Include irrelevant citations, missing evidence and answers with supported details that miss the question. A second reviewer spot-checks at least five held-out cases and disagreements get resolved before scoring.
2. Capture one separate passage-aware evaluator's claim verdicts and evidence references for those answers without exposing it to the gold labels, route identities or ledger. Freeze its outputs for the offline run. The gate requires support for every material claim and validates the referenced excerpts against their fixture passages. Missing or invalid evidence references count as insufficient.
3. Rank the same candidate answers under three modes: current critic score alone, evidence-gated critic score with neutral weights, and the same gate with model weights learned exclusively from verified calibration outcomes. Freeze the ranking and tie-break rules before the held-out run. Keep legacy critic-derived weights out of the verified ledger. Abstain when no candidate clears the gate and score the choices against the independent gold labels.
4. Export claim and passage identifiers, evidence status and rationale, the chosen answer or abstention, the model and critic route metadata, and the baseline-to-memory selection delta. Summarize claim verdict agreement, correct supported selections, unsupported selections, abstention, answered coverage, and paired wins and losses. Record reviewer time on five cases against manual source checking.

**Acceptance criteria**

- The 30-case benchmark runs twice with the same seed and identical report bytes from a clean wheel install outside the checkout, with networking disabled and no API keys. Existing pytest tests stay green and installed `rtr replay` works without the source tree. CI fixtures cover supported, contradicted and insufficient evidence, unavailable citations, abstention and isolation of the held-out labels from ledger updates and runtime verdicts.
- The report accounts for all 20 held-out questions across all modes and every verdict links to the corresponding passage or explains the evidence gap. The reviewer can reproduce the reported differences from the exported files.
- Continue to a recurring pilot only if the evidence-gated mode makes fewer unsupported selections than the critic-only baseline, answers at least 16 of 20 questions and makes at most one unsupported selection. Enable memory weighting in the pilot only if it adds at least two correct supported selections over the neutral evidence gate, with no increase in unsupported selections and at least the same answered coverage. If the evidence gate misses its bar, pause after documenting the result. If only memory misses its bar, keep neutral weights in the pilot. Treat both thresholds as pilot gates and report the complete counts.

### Later milestones

- **Milestone 2 — Two-user workflow pilot.** With the owner and a second reviewer, audit a weekly public research brief for three weeks. Compare reviewer time, evidence errors caught and follow-up work against their existing source check. Add a council import only if they repeatedly need it.
- **Milestone 3 — Optional portable proof.** If reviewers want independently recoverable receipts, add a public-only Walrus export scoped to a pilot account and namespace. Verify manifest digest, aggregate scores and recovery on a fresh machine and use Tatum to check the matching onchain objects. Establish storage duration, operating cost and ownership first.

## Risks

| Risk | Response |
| --- | --- |
| A critic may reinforce its own errors, and domain reputation can suppress valid citations. | Use independent gold labels, compare matched candidates and scope the ledger by workflow and data version. Give a supporting passage precedence over domain reputation. |
| A small curated corpus can inflate measured gains. | Split by related question groups, lock thresholds in advance, save failures and abstentions, then collect a second set through repeated use before making broader claims. |
| Packaging and fixtures can fail outside the source tree or become stale. | Ship cleared fixture assets, test installed replay, record provenance and version evidence when it changes. Keep arbitrary URL fetching outside the first milestone. |
| Provider churn, rate limits and managed-relayer access can change cost, latency or privacy. | Keep offline the default. If live proof proceeds, restrict it to approved public artifacts, account for retention and quotas, and use explicit opt-in. |
| Onchain ownership, integrity and factual correctness are separate properties. | Label the proof scope in every portable report and retain separate human-verifiable claim evidence. |

## Open decisions for the owner

- Who will serve as the second label reviewer and which existing weekly public research workflow will host the pilot?
- May Mission Winning publish the curated public fixtures and audit scores, or should the evaluation artifacts stay internal?
- Is public Walrus/Tatum proof a continuing objective? If so, who will own the pilot account, retention policy and operating budget?

## Recommendation

**Build Milestone 1 after owner review.** It puts the existing runner and ledger to work on a recurring review task and measures which parts improve selection. Use the offline results to decide whether to expand the pilot, leave memory weighting disabled, or pause with the hackathon demo preserved.
