# gatehouse

Local AI code review using 8 concurrent LLM agents, called through [OpenRouter](https://openrouter.ai), Claude on Google Vertex AI, or EnMaaS (Red Hat's AI gateway). Inspired by [diffray](https://github.com/nicepkg/diffray)'s multi-agent architecture and anti-noise prompting.

## Install

```bash
uv tool install gatehouse-crunchtools
```

## Usage

```bash
# Review current branch vs main
gatehouse

# Review staged changes only
gatehouse --staged

# Review against a specific base
gatehouse --base develop

# Run specific agents only
gatehouse --agents bugs,security

# Use a different model
gatehouse --model google/gemini-3.8-flash

# Advisory mode (never exit non-zero)
gatehouse --advisory

# Write per-agent model, token and cost usage as JSON
gatehouse --usage-json usage.json

# Review the diff once per agent instead of three times (pre-0.21.0 behaviour)
gatehouse --samples 1

# Print what each agent reviews and rejects, without reviewing anything
gatehouse --print-criteria
```

Each agent logs one line to stderr with the model that served it, its token counts and cost, and whether a fallback model answered; a total line follows. `--usage-json` writes the same data as `{"agents": [...], "total": {...}}`: each agent record has `agent`, `model`, `prompt`, `completion`, `reasoning`, `cost` (USD) and `fallback`; the total has `calls`, the summed tokens and cost, and the `fallback` count.

## Agents

| Agent | Focus | Blocking |
|-------|-------|----------|
| Bug Hunter | Null safety, logic errors, edge cases, async bugs, resource leaks | Yes (high/critical) |
| Security Scan | Injection, auth bypass, hardcoded secrets, data exposure | Yes (always) |
| Performance Check | O(n^2), N+1 queries, memory leaks, blocking I/O | Yes (high/critical) |
| Test Coverage | Missing unit/integration tests, untested edge cases and APIs | Advisory only |
| Documentation | Missing/stale docstrings, undocumented public APIs | Yes (critical/high) |
| Constitution | Violations of project constitution/spec rules | Yes (critical/high) |
| Consistency Check | Naming patterns, API consistency, error handling patterns | Advisory only |
| General Review | Over-abstraction, unclear naming, hidden dependencies | Advisory only |

All 8 agents run concurrently, each over several samples (see Consensus). Findings below 80% confidence are filtered out of every sample, and so are findings whose quoted evidence is not in the diff. At most 5 LOW findings from advisory agents (all but Bug Hunter and Security Scan) are reported, the most confident first.

`gatehouse --print-criteria` prints, for every agent, what it reviews, what it leaves to others and what it rejects at each severity, then the rules all agents share, so an author or a coding agent can read them before committing. It is the same text the model is sent, as Markdown on stdout, and needs no API key, network or repository. `--agents bugs,docs` limits it to those agents.

## Consensus

An LLM asked the same question twice does not always answer the same way, which is why a single-sample review could raise a new HIGH on every run and block a commit forever. Each agent therefore reviews the diff several times, and the samples vote.

Votes are tallied additively — nothing penalizes anything else. The shipped defaults sample the five blocking agents three times each and the three advisory agents once:

| | Votes needed | Blocking agents (3 samples) | Advisory agents (1 sample) |
|---|---|---|---|
| Fail the run (`block`) | every sample agrees | 3 of 3 | never — they cannot block |
| Be reported (`report`) | a majority agrees | 2 of 3 | 1 of 1 |
| Shown under `--verbose` or `--report-votes 1` | fewer | 1 of 3 | — |

So for the agents that can stop a commit, a HIGH only one sample saw is not a blocked commit, a 2/3 HIGH is reported for a human to judge without stopping work, and a 3/3 HIGH fails the run.

A quorum to report costs recall: by default a real finding one sample in three saw never reaches you, and it is absent from the terminal, the posted review and `--consensus-json` alike. Two ways to get the tail back. **`--verbose` reports every finding one sample saw**, which is what it has always promised; **`--report-votes 1`** does the same without the raw model output, and `GATEHOUSE_REPORT_VOTES` does it in CI. The threshold is `--report-votes` when given, else `GATEHOUSE_REPORT_VOTES`, else 1 under `--verbose`, else the configured value — so `--verbose` alone reports the whole tail, and a threshold you passed explicitly is never overridden by it. With `--report-votes 2 --verbose`, findings below 2 stay unreported.

Neither can change a verdict in either direction: a finding with the votes to block is printed whatever the report threshold says, so lowering the threshold only lengthens the advisory tail and raising it only shortens it.

An advisory agent runs once by default, since a second opinion buys nothing where no opinion can block; give it `samples` in `gatehouse.toml` if you want its findings tallied too. Blocking votes count only the samples that called a finding critical or high: two MEDIUMs and one HIGH is three votes to report and one to block.

Findings from different samples are the same finding when the agent, category and file match and one's quoted evidence contains the other's — whitespace and line numbers take no part, so a reformatted or re-anchored quote still counts. Two findings from the *same* sample never merge: a sample that reported two findings found two things. A finding with nothing quotable stands alone with one vote and no blocking vote at all: unevidenced findings cannot add up to a unanimous one, and a claim with nothing to quote cannot fail a run even in a repository that configured one vote to block.

The agreement is printed with each finding (", agreed by 2 of 3 samples") and recorded in the hidden PR comment marker as `votes=2/3`.

An agent is unfinished only when fewer than a majority of its samples come back; a timeout is not a vote against a finding.

## How Agents See Changes

Since v0.3.0, agents do not receive raw unified diffs. Each hunk is rendered
as a structured view: a BEFORE block (the old code, removed lines marked
`[-]`) and an AFTER block (the new code with real file line numbers, added
lines marked `[+]`), plus instructions to judge the direction of a change.
Protections *added* by a change are treated as fixes, not findings;
protections *removed* by a change are flagged. Diffs that cannot be parsed
fall back to the raw unified format.

## Measuring it

A reviewer that is not repeatable is not worth leaving installed, so repeatability is measured rather than asserted:

```bash
gatehouse --consensus-json votes.json          # per-finding votes and thresholds
gatehouse --report-votes 1                     # report the 1-of-3 tail too, with its count
uv run python scripts/stability_eval.py        # review tests/corpus 3x, compare
uv run python scripts/stability_eval.py --samples 1   # the pre-consensus baseline
```

It prints three numbers, in order of what they are worth:

| | what it measures | at 0.22.0 |
|---|---|---|
| **verdict** | did every run agree on pass-or-fail | agreed every time — **this is the promise** |
| blocking set | which findings reached unanimity | 0.56 and 1.00 on two rounds; wobbles, floor 0.50 |
| reported set | everything shown, majority tier included | 0.25-0.40, against 0.22 before consensus; floor 0.20 |

The sets are compared by Jaccard index keyed on agent, category, file and quoted code, so prose and line numbers do not affect it. The eval exits 0 when every diff's runs agreed on pass-or-fail, 1 when any verdict flipped, and 2 when it could not run (no corpus, fewer than two runs, no API key). Only the verdict decides the exit; the set scores are measured against their floors and never fail it. The corpus in `tests/corpus` is 24 diffs, most of them real merged pull requests from public Crunchtools repos, some carrying bugs that a later PR fixed. No workflow runs it: it calls a live model, too slow and costly to gate a merge, and the fleet `ci.yml` gives no scheduled job a model key. Run it by hand before releasing a change to the prompt, the model or consensus, which is when repeatability can move.

What that means in practice: a tree that fails keeps failing and a tree that passes keeps passing, which is the part that costs you a build. *Which* findings a run shows you varies, and the ledger is what makes the ones you have judged stay judged.

## Exit Codes

| Code | Meaning |
|------|---------|
| 0 | No issues or advisory-only findings |
| 1 | Blocking findings detected (critical/high) |
| 2 | Usage error (missing API key, bad arguments), or an agent could not finish. Under `--advisory` a minority of unfinished agents is reported and exits 0; fewer than half finishing is no review, and exits 2. With `--comment`, a review that could not be posted (an API error, a timeout, no token or PR context) exits 2, `--advisory` or not |

## GitHub Actions

Crunchtools repositories run Gatehouse through the fleet `ci.yml` from [sdlc](https://github.com/crunchtools/sdlc): its `ai` job reviews the pull request's head with `--comment`, and its `gate` job (the required `sdlc / gate (pull_request_target)` check) holds the merge until a finished review of that head exists and every required inline finding has an answer it can verify: a reply that starts `fixed in <sha>` naming a commit on the PR, `not a bug: <reason>` with a reason of at least 20 characters, or `deferred: <issue URL>` naming an open issue. sdlc's `sdlc_jobs/ai.py` and `sdlc_jobs/gate.py` document the rest. The reusable `review.yml`, `triage.yml`, `retriage.yml` and `gourmand.yml` workflows, and the examples that called them, were removed in favour of it.

Before posting, gatehouse drops four kinds of finding, and the review summary counts each: a finding whose quoted evidence appears nowhere in the diff (or the styleguide and constitution the agents were given), a finding on a line outside the PR diff (GitHub would reject the whole review), a MEDIUM or LOW that repeats an answered thread by the same agent within 5 lines, and advisory LOWs beyond the 5 most confident. Every finding comment carries a hidden `<!-- gatehouse agent=… confidence=… -->` marker for tuning.

A workflow or action under the account that owns the repository is first-party: its owner owns the repository's secrets too, and only that account can move its tags. The agents are told the owner (from `GATEHOUSE_CONTEXT_REPO`, `GITHUB_REPOSITORY` or the `origin` remote) and do not flag the ref a first-party workflow is called at, `@v0` included, or the secrets passed to it. Third-party workflows are reviewed as before, and a call moved from a first-party owner to another one is still flagged.

## Versions

A release goes through the fleet `ci.yml`: a release pull request rolls the CHANGELOG's Unreleased section into the new version and moves the version in `pyproject.toml`, `src/gatehouse/__init__.py`, `Containerfile` and `uv.lock`; merging it tags `vX.Y.Z`, publishes to PyPI, and promotes the image to `quay.io/crunchtools/gatehouse:latest`, which sdlc's review runs.

## The finding ledger

A review that raises the same thing every run is a review nobody reads. `gatehouse-findings.toml`, committed at the repository root, records the findings you have already judged, and they are not raised again.

```toml
[[findings]]
agent = "bugs"
category = "bug"
file = "src/app.py"
evidence = "total = total / count"
status = "not-a-bug"
reason = "count is validated non-zero by the only caller, see the guard above"
```

Gatehouse never writes this file — the pre-commit hook mounts your repository read-only, and a reviewer holding a diff it did not write has no business writing to your tree. When it reports a finding it prints the entry ready to paste; you add the reason and commit it.

- `status` is `not-a-bug` or `deferred`, and a deferred entry's reason must link the issue tracking it. A reason must reach 20 characters, the same bar the triage check sets for a reply.
- There is **no `fixed`**. An entry applies while the code it quotes is still there; once that code is gone the entry is stale, and gatehouse prints it so you can delete it. A suppression cannot outlive the lines it covered and go on hiding the next defect in the same place.
- An entry matches a finding by agent, category, file and quoted evidence, by containment — so a judgement survives the next run quoting a little more or less of the same code. A finding with nothing quotable can never be matched, so it can never be silenced this way.
- An entry **added on a branch** is posted on its pull request as a finding a maintainer has to answer: silencing the gate is not a quiet change. Entries already on the base branch were answered when they merged.
- In CI the ledger is read from the pull request's head, since it describes that branch's own code — except from a fork, where the head copy is written by someone who does not own the repository. A fork's judgements are read from the base and take effect once a maintainer merges them.
- A malformed entry is named on stderr and ignored. A ledger can only ever make a review say less, so a typo in one must not stop the review that would have caught something.

## Configuration

Set `OPENROUTER_API_KEY`, or `OPENROUTER_API_KEY_FILE` pointing at a file that holds the key (the file wins when both are set). Either can live in `~/.config/mcp-env/gatehouse.env`. If `.gemini/styleguide.md` exists in the reviewed project, it is injected as context.

Set `GATEHOUSE_LLM_BASE_URL` (environment or the same env file) to send requests to an OpenAI-compatible proxy instead of `https://openrouter.ai/api/v1`; `/chat/completions` is appended, so give the base URL only (an `https` URL with a host, or `http` only when the host is loopback or a private address, not ending in `/chat/completions`). The zero-retention provider policy (`zdr`, `data_collection: deny`) is still sent on every request, but pointing this at a proxy moves responsibility for zero retention to that proxy's operator.

### Claude on Vertex AI

Set `GATEHOUSE_PROVIDER=vertex` to review with Claude on Google Vertex AI instead of OpenRouter; no OpenRouter key is needed then. The project is `ANTHROPIC_VERTEX_PROJECT_ID` and the region `CLOUD_ML_REGION` (default `global`), the same variables Claude Code reads. Credentials are Google's Application Default Credentials (`GOOGLE_APPLICATION_CREDENTIALS`, or `gcloud auth application-default login`), exchanged for an access token that lasts about an hour and is refreshed before it expires; nothing is written to disk, and a failed refresh is retried like a dropped connection. Gatehouse fetches a first token before any agent runs, so missing or refused credentials exit 2 at once. Replies are streamed: the 120-second read timeout applies to each wait for more of the reply, so a long review of a large diff can take several minutes, while a connection that goes silent is still dropped and retried.

The default Vertex model is `claude-sonnet-5`, at medium effort: the pre-push review is there to catch what the CI review would, and a reviewer that misses more costs a CI round. It is Sonnet 5 because that is the Sonnet the seats' Vertex project serves; `--model` picks another, such as `claude-sonnet-5-5` or the cheaper `claude-haiku-5-5` where a project serves them. The fallback model (see [Choosing the model](#choosing-the-model)) is `claude-opus-4-8`. The usage report prices tokens at Anthropic's list price for these four models and reports 0 for any other.

### EnMaaS (Red Hat's AI gateway)

Set `GATEHOUSE_PROVIDER=enmaas` to review through [EnMaaS](https://api.enmaas.devshift.net), which serves Luna 6 (the default, `gpt-6-luna`) alongside Claude and the rest of its catalogue from one key — so a seat needs neither a Vertex project nor an OpenRouter account. The key is read from a file: `ENMAAS_API_KEY_FILE`, or `~/.config/enmaas/api-key` by default (so no secret touches a command line or the environment), with `ENMAAS_API_KEY` as a fallback. `ENMAAS_BASE_URL` overrides the gateway URL. The key and the base URL are checked before any agent runs, so a missing key or a bad URL exits 2 at once.

EnMaaS speaks the OpenAI chat-completions API, so the reply is parsed as OpenRouter's is, but the request carries only the model and the messages: the gateway refuses OpenRouter's routing block and `gpt-6-luna` refuses any temperature but its default. There is no default fallback model; `GATEHOUSE_FALLBACK_MODEL` sets one.

### Choosing the model

The model is a runtime setting for every provider: `--model` wins, then `GATEHOUSE_MODEL` (environment or env file), then the provider's default. So switching models — including EnMaaS's whole catalogue — needs no new release.

A reply that puts a sentence before its JSON is still read: the findings come from its `json` code blocks, or else from the first array that starts a line. A reply that is no review — `null`, empty, prose with no findings array, or a refusal — is never taken as a clean one. Gatehouse logs why the model stopped and the first 200 characters of what it said, then asks the fallback model once (logged as `fallback=yes`), telling it to reply with only JSON when the first reply was not, before calling the review incomplete. `GATEHOUSE_FALLBACK_MODEL` (environment or env file) names that model; the defaults are `google/gemini-3.5-flash-lite` on OpenRouter and `claude-opus-4-8` on Vertex. Where there is none, the same model is asked again. These extra calls count toward the 40-call limit.

`GATEHOUSE_MAX_CONCURRENCY` caps how many model calls run at once (default 24). Lower it for a gateway that rejects too many concurrent requests — EnMaaS, for one, can 503 above a handful; a non-positive value is a usage error and exits 2.

### Consensus votes

The sample counts and thresholds live in `gatehouse.toml` at the reviewed repository's root. Every key is optional and overlays the shipped defaults:

```toml
[consensus]
samples = 3          # how many times each agent reviews the diff
block = "all"        # votes a critical/high from a blocking agent needs to fail the run
report = "majority"  # votes any finding needs to be shown

                     # Thresholds take "all", "majority" or an integer, resolved
                     # against each agent's own sample count. An integer no agent
                     # can reach is a config error here, not a clamp. The
                     # --report-votes override clamps instead, since one number
                     # on the command line has to hold for every agent at once.

[consensus.agents]
tests = 1            # per-agent overrides, by slug
consistency = 1
general = 1
```

`block` and `report` take `"all"`, `"majority"` (strictly more than half) or an integer, and resolve against each agent's own sample count: at 3 samples `"majority"` is 2, at 5 it is 3. An integer an agent could never reach would silence it, so that is a usage error (exit 2), not a clamp — the message names the agent. An advisory agent resolves no blocking threshold, since it cannot block what it finds.

`--samples N` overrides the count for every agent, then `GATEHOUSE_SAMPLES`, then the file. `--samples 1` restores the single-sample gate, with one deliberate difference from 0.20.0: a critical or high finding that quotes nothing still does not fail the run. A count must be 1-5 and a review may make at most 40 model calls; both are checked before any model is called.

`--report-votes N` overrides `report` for every agent, then `GATEHOUSE_REPORT_VOTES`, then `--verbose` (which means 1), then the file. It leaves `block` alone, so it cannot weaken the gate — which is why, unlike `gatehouse.toml`, it is read from the command line even in CI rather than from the base branch. Where an agent runs fewer than `N` samples the threshold clamps to that agent's own count instead of failing the run.

In CI the file is read from the **base** branch, like `.gatehouse-ignore` and the styleguide: a pull request cannot widen the gate that reviews it.

### Ignoring files

List paths that should never be reviewed in `.gatehouse-ignore` at the repo root, in gitignore syntax (`*`, `**`, trailing `/`, `!` negation). Their diff sections and file-listing entries are dropped before any agent sees them, so data files, fixtures, lockfiles and generated output stop costing tokens. A change is skipped only when every path it touches is ignored, so a rename out of an ignored directory is still reviewed, and so is any change to `.gatehouse-ignore` itself.

```gitignore
uv.lock
tests/fixtures/
*.fp
```

In CI the file is read from the base branch, like the styleguide and constitution: a pull request cannot widen it to hide its own changes. The posted review says how many files were skipped; when every changed file is ignored, gatehouse prints `No changes to review.`, exits 0, and under `--comment` posts a clean review of the head so triage sees one (otherwise it posts nothing).

### Oversize diffs

Before any model is called, a deleted file whose diff is over 64 KiB is cut down to its header and a note of how many lines it removed, since none of them reach the new tree; a smaller deletion is still sent whole, so a removed protection stays visible. If the diff is still over 1 MiB (`GATEHOUSE_MAX_DIFF_BYTES` to change it), gatehouse names the largest files, calls nothing and exits 2; under `--comment` it posts that as a review marked failed, so the `gate` triage holds the PR. Most agent samples carry the whole diff, so a diff no model can take is refused rather than paid for and rejected upstream.

### Large diffs

The Bug Hunter reads a diff over 128 KiB in parts, because a model handed all of it at once tends to answer in prose instead of findings. The diff is cut between files, then between hunks, then inside a hunk that is too big on its own; each part keeps its real line numbers and names the files in the other parts. A sample is one call per part and counts only if every part came back. The parts get larger rather than more numerous when they would not fit under the 40-call limit: six at most with the default samples. The other agents still read the whole diff.

### Model

The default model is `openai/gpt-6-luna`, with `google/gemini-3.5-flash-lite` as an automatic fallback when it is rate-limited or down. A burst of rate limits or timeouts is retried with backoff (45 s at most per call) on the default model, and the fallback is offered only on the last attempt; an error retrying won't fix, such as a diff too long for the default model, goes to the fallback at once. A rejected key (401/402/403) fails without one. Every request requires zero data retention and forbids training on prompts, so only providers that keep nothing may serve it. `--model` takes any OpenRouter slug; the fallback still applies.

Luna was chosen on a 33-diff replay of real crunchtools changes (see crunchtools RT #1505): it caught as many reintroduced bugs as `gemini-2.5-flash`, with far less noise on clean PRs, at about a sixth of the cost.

Upgrading from 0.8.x: gatehouse no longer reads `GEMINI_API_KEY`. Replace it with `OPENROUTER_API_KEY` in your env file and GitHub secrets.

### Constitution Discovery

The Constitution agent auto-discovers a project constitution in priority order:

1. `--constitution <path>` (explicit override)
2. `.specify/memory/constitution.md` (spec-kit)
3. `AGENTS.md` (cross-runtime standard)
4. `CLAUDE.md` (Anthropic project instructions)

If no constitution file is found, the agent is silently skipped.

## License

AGPL-3.0-or-later
