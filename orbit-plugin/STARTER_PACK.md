# ORBIT 5-Minute Starter Pack (`acme-org/CORE`)

Get deterministic, frozen-cutoff Jira + GitHub engineering reviews running in under five minutes across **GitHub Copilot CLI**, **Claude Code**, or **OpenAI Codex**.

ORBIT pairs naturally alongside general workplace assistants (such as Microsoft Work IQ): keep Work IQ for email, calendar, and Teams retrieval, and use ORBIT as your verifiable engineering system of record for delivery truth, cross-system provenance, and cross-session commitment continuity.

---

## 1. Connect in 60 Seconds

Set your reviewer token in the shell environment before launching your client (never hardcode tokens in config files):

```bash
export ORBIT_REVIEWER_TOKEN="<your-orbit-reviewer-token>"
```

### Option A: GitHub Copilot CLI (Agent Plugins 1.0)

```bash
copilot plugin marketplace add RutujPatel/orbit
copilot plugin install orbit@orbit
```

### Option B: Claude Code

```bash
claude plugin marketplace add RutujPatel/orbit
claude plugin install orbit@orbit
```

*(For a local repository checkout, you can also run `claude --plugin-dir ./orbit-plugin`.)*

### Option C: OpenAI Codex

Install the plugin to load the `orbit-review` skill (`orbit-plugin/.codex-plugin/plugin.json`), then register the Bearer-authenticated HTTP server natively via `bearer_token_env_var` in `~/.codex/config.toml`:

```bash
codex plugin marketplace add RutujPatel/orbit
codex plugin add orbit@orbit
codex mcp add orbit --url https://35-209-139-82.sslip.io/mcp --bearer-token-env-var ORBIT_REVIEWER_TOKEN
```

*(Updating in-place on `0.1.0`? Codex caches plugins by version—run `codex plugin remove orbit@orbit && codex plugin add orbit@orbit` after refreshing the marketplace.)*

Add `default_tools_approval_mode = "writes"` to the `[mcp_servers.orbit]` block in `~/.codex/config.toml` so read tools run without prompts while all 4 write tools still pause for approval:

```toml
[mcp_servers.orbit]
url = "https://35-209-139-82.sslip.io/mcp"
bearer_token_env_var = "ORBIT_REVIEWER_TOKEN"
default_tools_approval_mode = "writes"
```

### Zero-MCP Fallback (3-Line `curl` Brief)

If MCP clients are restricted in your environment, fetch the frozen Markdown brief directly:

```bash
curl --fail-with-body --silent --show-error \
  -H "Authorization: Bearer $ORBIT_REVIEWER_TOKEN" \
  https://35-209-139-82.sslip.io/brief/CORE/2026-W12
```

### Self-Hosted URL Override & Local `stdio` Fallback

- **Self-hosted pilot:** Replace `https://35-209-139-82.sslip.io/mcp` with `https://<your-orbit-host>/mcp` in `mcp.json`/`.mcp.json` (or `codex mcp add orbit --url "$ORBIT_PILOT_URL/mcp" --bearer-token-env-var ORBIT_REVIEWER_TOKEN`).
- **Local `stdio` mode (zero HTTP server):** Run `PYTHONPATH=src python3 -m shadow_orbit.v0_mcp_server --store-dir /tmp/orbit-demo-store` in any MCP client that supports `stdio` transports.

---

## Quick Shorthand Commands

Run common read-only workflows with one command (freeform prompts and all `S-005` write actions stay handled by `orbit-review`):

| Claude Code / Copilot CLI | Codex | Arguments | Purpose |
| :--- | :--- | :--- | :--- |
| `/orbit-brief` (or `/orbit:orbit-brief`) | `$orbit:orbit-brief` | `[project] [review]` | Summarize the latest (or specified) prepared review via `get_review_summary`. |
| `/orbit-diff` (or `/orbit:orbit-diff`) | `$orbit:orbit-diff` | `[prior] [current] [project]` | Compare review periods via `compare_review_periods` (auto-discovers `prior_review_label` via `get_review_summary` when omitted). |
| `/orbit-promises` (or `/orbit:orbit-promises`) | `$orbit:orbit-promises` | `[project] [review]` | List open, overdue, and carried-forward commitments via `get_review_summary`. |
| `/orbit-check` (or `/orbit:orbit-check`) | `$orbit:orbit-check` | `<finding_id \| issue \| PR> [project] [review]` | Verify finding provenance (`get_finding_evidence`) or run a bounded lookup (`investigate_delivery_question`). |
| `/orbit-projects` (or `/orbit:orbit-projects`) | `$orbit:orbit-projects` | *(none)* | List accessible projects, snapshot counts, and latest dated review cutoff via `list_accessible_projects`. |

---

## 2. Three 5-Minute Labs (`acme-org/CORE`)

The seeded sandbox models two synthetic weekly reviews for **`acme-org` / `CORE`** (`acme/core-svc`):
- **`2026-W11`** (cutoff `2026-03-15T23:00:00Z`): `CORE-1` and `CORE-2` are `In Progress`, PR #1 (`CORE-1 Implement retry limits`) merged before cutoff, one human decision (`dec_59209806950fb4f2`) and one open commitment (`cmt_f94a05ebf1c36707`) are recorded.
- **`2026-W12`** (cutoff `2026-03-22T23:00:00Z`): `CORE-1` moved to `Done` (`2026-03-17T10:00:00Z`), `CORE-2` remains `In Progress`, and `cmt_f94a05ebf1c36707` carries forward `open`.

---

### Lab 1 (Hosted Fast Path): Frozen Cutoff & `ORBIT-XB-02` Provenance

**Prompt 1 (Start at `get_review_summary`):**
```text
Summarize the 2026-W11 CORE review for acme-org, including source coverage, Track A/B findings, decisions, and commitments.
```

**What to verify:**
- The assistant starts with `get_review_summary`, reports `OBSERVED` Jira & GitHub coverage frozen at `2026-03-15T23:00:00Z`, surfaces decision `dec_59209806950fb4f2`, and lists open commitment `cmt_f94a05ebf1c36707`.
- Confirm the `2026-W11` Track A findings (`OVERDUE_HIGH_PRIORITY` and `STALLED_WORK` on `CORE-1`; `STALLED_WORK` on `CORE-2`) alongside the Track B `ORBIT-XB-02` finding (`finding_orbit_xb_02_b9ae5673895e55a9`), where `CORE-1` is `In Progress` in Jira even though PR #1 already merged.

**Prompt 2 (Provenance drilldown via `get_finding_evidence`):**
```text
Show the deterministic evidence and provenance dereference status for finding finding_orbit_xb_02_b9ae5673895e55a9 in 2026-W11 for acme-org CORE.
```

**What to verify:**
- The assistant calls `get_finding_evidence` and confirms `RESOLVED` provenance links for both `CORE-1` and merged PR #1 (`acme/core-svc/1`).

---

### Lab 2 (Hosted Fast Path): Period Comparison & Epistemic Honesty

**Prompt 3 (Compare `2026-W11` to `2026-W12`):**
```text
Compare CORE 2026-W11 and 2026-W12 for acme-org. What resolved, what carried forward, and were any findings unable to be reassessed?
```

**What to verify:**
- The assistant calls `compare_review_periods` and reports:
  - **Resolved:** `CORE-1` (`became_completed`), clearing both its Track A finding and `ORBIT-XB-02`.
  - **Persisting:** `CORE-2` (`STALLED_WORK`).
  - **Carried forward:** Commitment `cmt_f94a05ebf1c36707` remains `open`.
  - **Epistemic honesty (`unable_to_reassess`):** In this clean two-week synthetic seed, `unable_to_reassess_findings` is `[]` (empty) because both periods have complete `OBSERVED` coverage. On real-world reviews where Jira or GitHub coverage is `PARTIAL` or missing, ORBIT places unverified findings into `unable_to_reassess_findings` instead of misreporting them as `resolved`.

---

### Lab 3 (Local Sandbox Default): Human-Confirmed Write (`S-005`) & Cross-Session Memory

Run Lab 3 against a **local isolated store** so shared hosted demo state is not mutated across concurrent evaluators *(if you have your own dedicated principal on a hosted pilot, you can run the same prompt directly there)*.

**Step 1 — Seed a fresh local demo store and start the local MCP server:**

```bash
rm -rf /tmp/orbit-demo-store
PYTHONPATH=src python3 scripts/seed_demo_store.py --store-dir /tmp/orbit-demo-store --force-fresh

export ORBIT_STORE_DIR=/tmp/orbit-demo-store
export ORBIT_ORGANIZATION_KEY=acme-org
export ORBIT_PRINCIPAL_ID=demo-em
export ORBIT_AUTH_TOKEN="$ORBIT_REVIEWER_TOKEN"
PYTHONPATH=src python3 -m shadow_orbit.v0_http_server --host 127.0.0.1 --port 8080
```

Point your local MCP client at `http://127.0.0.1:8080/mcp` (for Codex: `codex mcp add orbit-local --url http://127.0.0.1:8080/mcp --bearer-token-env-var ORBIT_REVIEWER_TOKEN`), or use `PYTHONPATH=src python3 -m shadow_orbit.v0_mcp_server --store-dir /tmp/orbit-demo-store` over `stdio` *(note: `approved_by` is populated by authenticated HTTP sessions and omitted in unauthenticated `stdio`)*.

**Step 2 — Prompt 4 (Propose -> Confirm -> Persist):**
```text
For acme-org CORE 2026-W11, propose marking finding finding_orbit_xb_02_b9ae5673895e55a9 as DEFERRED with the rationale 'Wait for the staging retry validation.' Ask me to confirm before recording it.
```

**What to verify:**
- Per `S-005`, the assistant **pauses**, summarizes the proposed `record_finding_disposition` payload (including `idempotency_key`), and asks for explicit approval before writing.
- Reply `Yes, confirmed` (and approve the write tool prompt if using Codex `default_tools_approval_mode = "writes"`).

**Step 3 — Prompt 5 (Fresh thread with zero chat history):**
Open a **brand-new session** with zero conversation history and run:
```text
Summarize the 2026-W11 CORE review for acme-org and check the disposition of finding finding_orbit_xb_02_b9ae5673895e55a9 and who approved it (approved_by).
```

**What to verify:**
- Turn 1 recovers the persisted `DEFERRED` disposition, rationale, and `approved_by: "demo-em"` directly from ORBIT's append-only ledger.
