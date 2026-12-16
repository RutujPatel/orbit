# Hosted ORBIT V0 pilot

Use one approved team, one project scope, and two review periods. An operator can run a live read-only sync or supply saved Jira and GitHub REST exports. The container serves prepared reviews over MCP and Markdown on a single persistent local volume. Use a fresh store with the current SHA-256 ledger format.

## 1. Prepare the operator directory and credentials

Run from the repository with Python 3.13. Replace the example organization, project, repository, and review window with approved values. The example hostname is reserved for documentation.

```bash
umask 077
export ORBIT_PILOT_DIR="$HOME/.orbit-pilot"
export ORBIT_PILOT_URL="https://orbit.example.com"
export ORBIT_PILOT_ORG="acme-org"
export ORBIT_PILOT_PROJECT="CORE"
export ORBIT_PILOT_REPO="acme/app"
export ORBIT_PILOT_REVIEW="2026-W12"
export ORBIT_PILOT_START="2026-03-16T00:00:00Z"
export ORBIT_PILOT_END="2026-03-23T00:00:00Z"
export ORBIT_PILOT_CUTOFF="2026-03-20T00:00:00Z"
mkdir -p "$ORBIT_PILOT_DIR"
export PYTHONPATH="$PWD/src"
python3 - <<'PY'
import json
import os
from pathlib import Path
import secrets

directory = Path(os.environ["ORBIT_PILOT_DIR"])
principal = {
    "principal_id": "pilot-reviewer",
    "organization_key": os.environ["ORBIT_PILOT_ORG"],
    "allowed_project_keys": [os.environ["ORBIT_PILOT_PROJECT"]],
    "token": secrets.token_urlsafe(32),
}
with (directory / "auth.env").open("x", encoding="utf-8") as file:
    file.write("ORBIT_AUTH_PRINCIPALS_JSON=" + json.dumps([principal], separators=(",", ":")) + "\n")
    file.write("ORBIT_ALLOWED_ORIGINS=" + os.environ["ORBIT_PILOT_URL"] + "\n")
PY
```

The exclusive create keeps an existing credential file intact. Add a separate record with a unique principal ID and freshly generated token for each authorized reviewer. Share only that reviewer's token through your approved secret channel. If the approved client sends a browser Origin, include its exact origin in the comma-separated allowlist. Native clients can omit Origin. Keep the environment file outside the repository and restrict host and Docker administrator access to it.

## 2. Review Jira statuses with the engineering manager

Save the approved consolidated exports as `jira.raw.json` and `github.raw.json` under the operator directory. Record fetch times, scope, page totals, and provider errors when gathering them. Reviewed Jira status and priority mappings go in `jira.status-map.json` and `jira.priority-map.json`.

```bash
python3 - <<'PY'
import json
import os
from pathlib import Path
from shadow_orbit.status_mapping import build_status_mapping

directory = Path(os.environ["ORBIT_PILOT_DIR"])
raw = json.loads((directory / "jira.raw.json").read_text())
issues = raw if isinstance(raw, list) else raw.get("issues", raw.get("values", []))
statuses = [
    (status["name"], (status.get("statusCategory") or {}).get("key"))
    for issue in issues
    if (status := (issue.get("fields") or {}).get("status")) and status.get("name")
]
review = build_status_mapping(statuses, derive_indeterminate=False)
(directory / "jira.mapping-review.json").write_text(json.dumps(review.to_dict(), indent=2) + "\n")
PY
```

Spend five minutes checking the status counts and deciding what each source status means in this workflow. Confirm which statuses actually mean Done or Blocked. Leave uncertain statuses unmapped and confirm which priorities count as high. Record the approved source-to-category mappings as JSON objects. Example status mapping `{"Open":"todo","In Progress":"in_progress","Done":"done"}`. Example priority mapping `{"High":"high","Medium":"ordinary"}`.

## 3. Export both fixtures at one cutoff

Use one UTC timestamp for both sources. The GitHub bundle accepts `pull_requests`, `commits_by_pr`, and `reviews_by_pr`. Use `owner/repo/number` keys for multiple repositories. A completed per-PR fetch can supply a list, including an explicit empty list. If a fetch is partial, wrap its `items` with the pagination or error indicators. Preserve top-level enumeration evidence such as `total_count` and `has_next_page`. A bare PR list supports inspection with partial coverage.

```bash
python3 - <<'PY'
import json
import os
from pathlib import Path
from shadow_orbit.jira_export import JiraExportConfig, export_jira_rest_with_report

directory = Path(os.environ["ORBIT_PILOT_DIR"])
def read(name):
    return json.loads((directory / name).read_text())

org = os.environ["ORBIT_PILOT_ORG"]
project = os.environ["ORBIT_PILOT_PROJECT"]
label = os.environ["ORBIT_PILOT_REVIEW"]
cutoff = os.environ["ORBIT_PILOT_CUTOFF"]
config = JiraExportConfig(
    organization_key=org, organization_name=org, team_key="core-eng", team_name="Core Eng",
    site_key="acme-jira", project_key=project, project_name=project, review_label=label,
    starts_at=os.environ["ORBIT_PILOT_START"], ends_at_exclusive=os.environ["ORBIT_PILOT_END"],
    review_cutoff_at=cutoff, source_cutoff_at=cutoff, timezone="UTC",
    explicit_status_mapping=read("jira.status-map.json"),
    priority_mapping=read("jira.priority-map.json"), derive_indeterminate=False,
)
result = export_jira_rest_with_report(read("jira.raw.json"), config)
(directory / f"jira-{label}.fixture.json").write_text(json.dumps(result.fixture, indent=2) + "\n")
(directory / f"jira-{label}.report.json").write_text(json.dumps({
    "scope_complete": result.fixture["source_completeness"]["scope_complete"],
    "reconciliation": result.reconciliation,
}, indent=2) + "\n")
PY

python3 -m shadow_orbit.github_export \
  --input "$ORBIT_PILOT_DIR/github.raw.json" \
  --output "$ORBIT_PILOT_DIR/github-$ORBIT_PILOT_REVIEW.fixture.json" \
  --report-output "$ORBIT_PILOT_DIR/github-$ORBIT_PILOT_REVIEW.report.json" \
  --repository "$ORBIT_PILOT_REPO" --source-instance-id acme-gh \
  --organization-key "$ORBIT_PILOT_ORG" --source-cutoff-at "$ORBIT_PILOT_CUTOFF"
```

Use `--exported-at` when the actual capture time is known. Review both reports before loading. The GitHub exporter uses dated merge and closure events to reconstruct state and withholds mutable PR fields when those fields were observed after the cutoff. Saved REST responses can leave historical edits, reopen cycles, and review dismissals unverified. Treat these as evidence gaps.

### Live read-only sync

Supply `ORBIT_JIRA_EMAIL`, `ORBIT_JIRA_API_TOKEN`, and, when using GitHub, `ORBIT_GITHUB_TOKEN` through the operator process environment. Set `ORBIT_PILOT_SITE` to the Jira Cloud subdomain. Validate access before collecting a review.

```bash
python3 scripts/sync_v0_review.py --validate-only \
  --site-key "$ORBIT_PILOT_SITE" --repository "$ORBIT_PILOT_REPO"

python3 scripts/sync_v0_review.py \
  --site-key "$ORBIT_PILOT_SITE" --repository "$ORBIT_PILOT_REPO" \
  --store-dir "$ORBIT_STORE_DIR" --organization-key "$ORBIT_PILOT_ORG" \
  --project-key "$ORBIT_PILOT_PROJECT" --review-label "$ORBIT_PILOT_REVIEW" \
  --starts-at "$ORBIT_PILOT_START" --ends-at-exclusive "$ORBIT_PILOT_END" \
  --status-map "$ORBIT_PILOT_DIR/jira.status-map.json" \
  --priority-map "$ORBIT_PILOT_DIR/jira.priority-map.json"
```

For a project spanning repositories, repeat `--github-repo` with the same scope on
validation and collection. For example, validate both repositories with:

```bash
python3 scripts/sync_v0_review.py --validate-only --site-key "$ORBIT_PILOT_SITE" \
  --github-repo acme/frontend --github-repo acme/backend
```

Give the read-only credential access to each selected repository. ORBIT checks
all repositories before collecting any PRs or Jira issues. PR and child records
use repository-qualified identities, so PR #1 can occur in both repositories.
The sync output lists every configured repository, including empty ones, with
fetched PR, commit and review counts. Counts precede cutoff filtering.
An incomplete repository or child collection makes overall coverage `PARTIAL`.
With complete coverage, at least one accepted PR gives `OBSERVED`, and zero gives
`EMPTY`.

Run the sync where it can write to the same store the MCP server reads. For the container deployment, the store is `/var/lib/orbit` on the pilot volume. Give the sync process access to the mapping files. Omit `--repository` for Jira-only collection. For the second review, pass `--prior-review-label` with the first review label. Use `--save-fixtures-dir` to retain the generated fixtures in a restricted directory.

The live sync freezes a shared UTC cutoff after credential validation and writes the review directly to the store. The coverage status reports whether collection was partial. After a successful live sync, continue with the endpoint verification in Section 5.

## 4. Run the container behind HTTPS

Set the example Caddy hostname to the approved hostname, attach the template to the host's Caddy configuration, and validate and reload Caddy using the host's deployment workflow. The container publishes only to the host loopback address. Caddy terminates HTTPS and proxies the same endpoints. Keep one container replica and the named data volume across restarts. [Caddy reverse proxy reference](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)

```bash
docker build -t orbit-v0-pilot .
docker volume create orbit-v0-pilot-data
docker run -d --name orbit-v0-pilot \
  --publish 127.0.0.1:8080:8080 \
  --mount type=volume,source=orbit-v0-pilot-data,target=/var/lib/orbit \
  --env-file "$ORBIT_PILOT_DIR/auth.env" \
  orbit-v0-pilot
curl --fail-with-body --silent --show-error "$ORBIT_PILOT_URL/healthz"
```

The health response is `{"status":"ok","service":"orbit-v0-mcp"}`. Container health checks use the same endpoint on loopback.

## 5. Load a review and verify the endpoints

Copy only prepared fixture files into a temporary container directory as the container user. The ingester already reads Jira scope metadata. Pass GitHub coverage explicitly because the existing loader takes that value separately from the fixture.

```bash
orbit_ingest() (
  set -e
  input_dir=$(docker exec orbit-v0-pilot mktemp -d /tmp/orbit-input.XXXXXXXX)
  trap 'docker exec orbit-v0-pilot rm -rf -- "$input_dir"' EXIT
  for source in jira github; do
    docker exec -i orbit-v0-pilot tee "$input_dir/$source.json" >/dev/null \
      < "$ORBIT_PILOT_DIR/$source-$ORBIT_PILOT_REVIEW.fixture.json"
  done
  github_status=$(python3 - "$ORBIT_PILOT_DIR/github-$ORBIT_PILOT_REVIEW.report.json" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as file:
    report = json.load(file)
print("PARTIAL" if not report["scope_complete"] else
      "OBSERVED" if report["accepted_pr_count"] else "EMPTY")
PY
  )
  prior_args=()
  if [[ -n "${ORBIT_PILOT_PRIOR_REVIEW:-}" ]]; then
    docker exec -i orbit-v0-pilot tee "$input_dir/prior-jira.json" >/dev/null \
      < "$ORBIT_PILOT_DIR/jira-$ORBIT_PILOT_PRIOR_REVIEW.fixture.json"
    prior_args=(--prior-jira-fixture "$input_dir/prior-jira.json"
                --prior-review-label "$ORBIT_PILOT_PRIOR_REVIEW")
  fi
  body_args=()
  if [[ "${ORBIT_PILOT_SCAN_PR_BODIES:-0}" == 1 ]]; then
    body_args=(--include-pr-body-mentions)
  fi
  docker exec orbit-v0-pilot python3 /app/scripts/load_v0_snapshot.py \
    --store-dir /var/lib/orbit \
    --jira-fixture "$input_dir/jira.json" --github-fixture "$input_dir/github.json" \
    --github-status "$github_status" "${prior_args[@]}" "${body_args[@]}"
)
orbit_ingest
```

For a complete zero-PR export, `--github-status EMPTY` accepts the GitHub fixture
with `"repositories": []` and records `EMPTY` coverage. The export's source
cutoff must be present and at or before the Jira review cutoff.

Use `ORBIT_PILOT_SCAN_PR_BODIES=1 orbit_ingest` to pass `--include-pr-body-mentions` when the team approves analysis of PR body text. For review two, set `ORBIT_PILOT_PRIOR_REVIEW` to the first review's label, advance the window and cutoff, export both sources again, and repeat `orbit_ingest`. A new period gets a new label. Existing labels preserve their original evidence.

The commands below read the operator token directly into curl's header input. They keep credentials out of command arguments and terminal output.

```bash
orbit_curl() {
  python3 - "$ORBIT_PILOT_DIR/auth.env" <<'PY' | curl --fail-with-body --silent --show-error -H @- "$@"
import json
from pathlib import Path
import sys

record = next(line for line in Path(sys.argv[1]).read_text().splitlines()
              if line.startswith("ORBIT_AUTH_PRINCIPALS_JSON="))
principal = next(item for item in json.loads(record.partition("=")[2])
                 if item["principal_id"] == "pilot-reviewer")
print("Authorization: Bearer " + principal["token"])
PY
}

headers=$(mktemp "$ORBIT_PILOT_DIR/mcp-headers.XXXXXXXX")
orbit_curl -D "$headers" "$ORBIT_PILOT_URL/mcp" \
  -H 'Accept: application/json, text/event-stream' -H 'Content-Type: application/json' \
  --data '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}'
session=$(awk 'tolower($1)=="mcp-session-id:" {sub(/\r$/, "", $2); print $2}' "$headers")
rm -- "$headers"
orbit_curl "$ORBIT_PILOT_URL/mcp" \
  -H "Mcp-Session-Id: $session" -H 'MCP-Protocol-Version: 2025-11-25' \
  -H 'Accept: application/json, text/event-stream' -H 'Content-Type: application/json' \
  --data '{"jsonrpc":"2.0","method":"notifications/initialized"}'
orbit_curl "$ORBIT_PILOT_URL/mcp" \
  -H "Mcp-Session-Id: $session" -H 'MCP-Protocol-Version: 2025-11-25' \
  -H 'Accept: application/json, text/event-stream' -H 'Content-Type: application/json' \
  --data '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
orbit_curl -X DELETE -H "Mcp-Session-Id: $session" "$ORBIT_PILOT_URL/mcp"
unset session
orbit_curl "$ORBIT_PILOT_URL/brief/$ORBIT_PILOT_PROJECT/$ORBIT_PILOT_REVIEW"
```

Expect eight tools and a Markdown brief with the intended project and cutoff. Keep credentials and session headers out of terminal recordings.

## 6. Connect the reviewer and close the loop

For Codex, provide `ORBIT_REVIEWER_TOKEN` in the environment that launches the client, then register ORBIT.

```bash
codex mcp add orbit --url "$ORBIT_PILOT_URL/mcp" --bearer-token-env-var ORBIT_REVIEWER_TOKEN
```

Set `default_tools_approval_mode = "writes"` in the existing Codex server block. This lets the read tools run without prompts and asks for approval before invoking a write.

```toml
[mcp_servers.orbit]
url = "https://orbit.example.com/mcp"
bearer_token_env_var = "ORBIT_REVIEWER_TOKEN"
default_tools_approval_mode = "writes"
```

The demo seeder prints a write prompt for an exact finding. After approving it, ask for the review in a fresh session to verify the disposition and `approved_by`.

For an approved VS Code Copilot client, use its personal MCP configuration and supply `ORBIT_REVIEWER_TOKEN` through the environment of the process that runs Copilot. Restart the client after updating its environment. The native Copilot user configuration supports an HTTP server and environment references in headers. [VS Code MCP configuration](https://code.visualstudio.com/docs/agents/reference/mcp-configuration#environment-variable-references)

```json
{
  "mcpServers": {
    "orbit": {
      "type": "http",
      "url": "https://orbit.example.com/mcp",
      "headers": {"Authorization": "Bearer ${ORBIT_REVIEWER_TOKEN}"}
    }
  }
}
```

In a fresh chat, specify the authorized project key and ask for the prepared review, supporting evidence, and open commitments. Have the reviewer confirm each proposed write. Next week, use a fresh chat to retrieve the decisions and compare periods. Where MCP access is pending IT approval, retrieve the frozen `/brief/CORE/2026-W12` with authenticated curl and share it only through the approved channel.

Keep exports, fixtures, credentials, and generated briefs out of Git. Back up the data volume according to the pilot retention policy and handle undigested legacy ledgers through an explicitly verified migration. Rotate credentials by replacing the principal configuration and restarting the container against the same volume. Keep Stage 3 OAuth 2.1 gated on demonstrated ChatGPT or Claude Web demand.

## 7. Measure pilot usage

To opt in, add `ORBIT_USAGE_LOG_PATH=/var/lib/orbit/usage.jsonl` to the container's
`auth.env` before starting it in section 4. The HTTP server also accepts
`--usage-log-path`. The parent directory must exist and be writable by the
container user. Each HTTP response carries an `X-Request-Id` for correlation,
including when logging is disabled.

The Class C log records the route category, authenticated operational IDs,
advertised method and tool, outcome and elapsed milliseconds. Sessions are
represented by the first 12 hexadecimal digits of their SHA-256 hash. A tool
failure such as `CONFIRMATION_REQUIRED` counts as an error even with HTTP 200.
Public health checks count toward request totals. Only authenticated requests
with recorded principal IDs count toward active days. Use short, non-secret
operational identifiers for principals, tenants, projects and review labels.
Restrict the log and its backups to pilot operators under the pilot retention policy.

```bash
docker exec orbit-v0-pilot python3 /app/scripts/orbit_usage_report.py
docker exec orbit-v0-pilot python3 /app/scripts/orbit_usage_report.py --log-path /var/lib/orbit/usage.jsonl --format json
```

The report groups each principal's active UTC dates by organization. A repeat
principal was active on at least two distinct days. The p50 and p95 are
nearest-rank HTTP latencies through response preparation, including health
checks. Sync outcomes, skips and dry runs have separate counts. A log write
failure emits a redacted stderr warning and allows the operation to finish.

## 8. Schedule the next review

Save this non-secret configuration on the host as `/etc/orbit/schedule.json`.
Add the following read-only bind mount to the section 4 container invocation:
`--mount type=bind,source=/etc/orbit/schedule.json,target=/etc/orbit/schedule.json,readonly`.
The image includes both scripts. The scheduled process uses the same persistent
store as the server.

```json
{
  "site_key": "acme",
  "organization_key": "acme-org",
  "project_key": "CORE",
  "github_repositories": ["acme/frontend", "acme/backend"],
  "store_dir": "/var/lib/orbit",
  "state_dir": "/var/lib/orbit/scheduled",
  "cadence": "weekly"
}
```

For a single repository, the existing `"repository": "acme/app"` setting and
`"github_repository": "acme/app"` are supported. Use just one repository setting.
Case variants and duplicates within the array count once. For Jira-only runs
omit all repository settings. To use reviewed mapping rules, add
`status_mapping` and `priority_mapping` as JSON objects with the same contents
as the mapping files in section 2. Put `ORBIT_JIRA_EMAIL`, `ORBIT_JIRA_API_TOKEN`,
and (for GitHub) `ORBIT_GITHUB_TOKEN` in a host-side, owner-readable
`/etc/orbit/sync.env`. Docker passes these variables only to the sync process.
The container's usage-log setting also applies to that process.

```bash
docker exec orbit-v0-pilot python3 /app/scripts/run_scheduled_sync.py --config /etc/orbit/schedule.json --dry-run
docker exec --env-file /etc/orbit/sync.env orbit-v0-pilot python3 /app/scripts/run_scheduled_sync.py --config /etc/orbit/schedule.json
```

A dry run previews the label without opening the store or contacting a provider.
Weekly windows start Monday at 00:00 UTC and use the ISO week-year. Daily windows
start at 00:00 UTC and use the calendar date. Schedule collection at the desired
review cutoff within the window. Override the config with `--cadence daily` or
set an explicit `--review-label` for an additional review.

Use one persistent state directory per schedule. The runner holds a nonblocking
lock there, saves source fixtures under `fixtures/<organization>/<project>/`,
and chains the latest dated snapshot. Before the next collection it verifies the
saved Jira export against the prior snapshot, recovering a missing export from
the snapshot. The ingestion engine uses those same verified prior Jira records
for deltas and loads commitments from the ledger. Treat the fixtures as source
data with the same access controls as the store.

Each invocation prints one JSON result. `success`, `skipped_locked`,
`skipped_existing` and `dry_run` exit 0. A failed run exits 1. Check source
coverage on successful runs for `PARTIAL`. Normally a repeat invocation skips
provider calls. `--force` attempts collection again subject to immutable
snapshot and fixture checks. A changed capture requires a fresh label.

Use the cron or systemd example on the Docker host. [Scheduler examples](../../deploy/orbit-sync.cron.example)

## 9. Enable MCP OAuth 2.1 browser sign-in (optional)

OAuth 2.1 is disabled by default so static-token (`orb_v1.` / `ORBIT_AUTH_PRINCIPALS_JSON`) deployments stay unchanged. To let MCP clients sign in via browser instead of copying static tokens:

1. Set `ORBIT_OAUTH_ISSUER="https://orbit.example.com"` (or pass `--oauth-issuer`) in the server environment. HTTPS is required outside loopback hosts (`localhost`, `127.0.0.1`, `::1`). Keep `ORBIT_ALLOWED_ORIGINS` unchanged for `/mcp` and `/admin/*`; `/oauth/authorize` and `/oauth/logout` enforce same-origin checks against the configured issuer plus CSRF tokens. `deploy/Caddyfile.example` already proxies `/.well-known/*` and `/oauth/*` with `HSTS`, `nosniff`, `X-Frame-Options: DENY`, and `Referrer-Policy: no-referrer`.
2. Set a browser login password (12–256 printable characters, interactive prompt or `--password-stdin`; no `--password` argv flag) for each authorized member. Setting or resetting a password immediately revokes that member's browser sessions and active OAuth grants while leaving headless `orb_v1.` tokens intact:

```bash
python3 scripts/orbit_users.py --store-dir "$ORBIT_PILOT_DIR/store" \
  set-password --org "$ORBIT_PILOT_ORG" --principal-id alice
```

3. Clients supporting RFC 7591 Dynamic Client Registration register automatically at `POST /oauth/register` (rate-limited at 10/hr/IP, capped at 256 dynamic clients, zero outbound CIMD fetches). To pre-register a client outside the DCR cap, or revoke a member's OAuth grants during incident response:

```bash
python3 scripts/orbit_users.py --store-dir "$ORBIT_PILOT_DIR/store" \
  register-client --client-name "Desktop Client" --redirect-uri "http://127.0.0.1/callback"

python3 scripts/orbit_users.py --store-dir "$ORBIT_PILOT_DIR/store" \
  revoke-grants --org "$ORBIT_PILOT_ORG" --principal-id alice
```

## 10. Web Executive Workspace (`/app`) and MCP Apps (`ui://`)

When `ORBIT_OAUTH_ISSUER` is configured (section 9), the server also exposes the zero-dependency **Web Executive Workspace** at `<issuer>/app` (with sign-in at `<issuer>/app/login`, reusing the same `__Host-orbit_session` cookie and `LocalAuthStore` passwords—no Bearer tokens in browser storage). When `ORBIT_OAUTH_ISSUER` is unset, all `/app` and `/app/api/*` routes return `404`.

- **Views:** Projects & latest brief, Period Diff, Finding Evidence drawer, two-step `S-005` human-confirmed Decisions/Commitments/Dispositions (`review_manager` / `org_admin`; hidden in UI and rejected `403` server-side for `viewer`), and Team & Project Sharing (`org_admin` only; one-time created/rotated `orb_v1.` tokens appear only in an ephemeral copy modal).
- **MCP Apps inline cards (SEP-1865):** Both `stdio` and HTTP `/mcp` advertise `resources/list` and `resources/read` for 3 strictly static, zero-network read-only templates (`ui://orbit/brief`, `ui://orbit/diff`, `ui://orbit/evidence`, MIME `text/html;profile=mcp-app`), linked via `_meta.ui.resourceUri` on `get_review_summary`, `compare_review_periods`, and `get_finding_evidence`. CLI/TUI hosts keep receiving the existing JSON/Markdown tool payloads unchanged. *(The `orbit-plugin/` package remains at version `0.2.0` pending a dedicated `0.3.0` release cut.)*
