# Consolidation P0 — evidence precision

Baseline: 36f3ed43dc23b097763152e3572a34e55189be18.

This branch groups regression corrections before any migration of external collectors.

- DNS and HTTP transport failures: same target, source system, compatible known context and a provisional five-minute window. Missing context reduces confidence; it does not prove identical endpoints.
- HTTP 5xx: a server response, distinct from a transport failure.
- CPU snapshots: no sustained-load claim.
- Repeated finding codes: disambiguate by supporting evidence identifiers. Existing unique codes retain their IDs.

The five-minute window is a provisional engineering assumption, not a measured incident-specific threshold. Existing stored assessments referencing repeated codes may require human review after reanalysis.

Acceptance: full existing CI plus new regression tests. No merge or repository deletion until acceptance and review. No live networking changes, no new dependencies.

Next: assess WATCH collector safety without enabling redirects, log sanitization licensing, and offline Windows event/log adapters. Do not copy INFIOS code before license clarification.

## P0-B collector adaptation

Pin HTTP and TLS to the first resolved address, preserve Host and SNI, disable ambient proxies, keep redirects disabled and avoid reading bodies. Public-only is opt-in; internal explicitly authorized targets remain supported. Query URLs are rejected to reduce accidental secret persistence. Error classes replace raw exception strings. DNS resolution still uses the OS resolver and is not governed by the socket timeout; this is not a hard total deadline. The first address may not represent all instances. Public-only is not a substitute for authorization or network isolation. Adapted from WATCH (MIT, Rafael Alba, source commit 1ba2e2ebe4dc0f82298e475c8c412d97f0660e01); OPSCORE retains its MIT notice.

## P0-C operational imports

POST /api/incidents/{incident_id}/operational-import accepts kind (application-log, windows-event, iis), target_reference, timezone-aware collected_at and content (JSON string). Application records accept status_code, raw or message; Windows records accept event_id, provider and log_name; IIS accepts services (name/status), sites and application_pools (state). Only signal counts, up to ten record positions per signal, total count and source SHA256 persist. No raw messages, host/user names or filenames are retained by this adapter. This is structured JSON only, not a native EVTX or arbitrary plaintext parser. Invalid input is rejected; no signal is not evidence of health. The 2 MiB/10000-record limits apply after request decoding. Operators must retain originals separately and use sanitized service metadata. Rule subset adapted from CustosOps, MIT, commit a76c540de8e0dbac845d8b4b32dfb1a6824e82c2. Full original license notice retained in docs/licenses/CustosOps.txt. No INFIOS source copied.

## P0-D first UI increment

The workbench exposes an explicit JSON file import form for the active incident. The operator supplies the service identifier and UTC collection time. Validation errors for this endpoint use a generic message to avoid returning raw request data. The full existing browser suite and dedicated import workflow still require verification; no production acceptance or merge is implied.

## Browser regression correction

Run 45879980518: Windows passed; Linux lint, type checking, tests, demo and import correlation passed. Browser proof failed because the substring label "Service ID" matched both the original and new import controls. Use exact label matching and extend the real browser proof with a synthetic application-log upload, privacy check and analysis assertions. The new run must pass before acceptance.

## Source-format compatibility increment

Support CustosOps original synthetic FastAPI text log, native PowerShell JSON event keys (Id, ProviderName, LogName), records arrays, and evidence envelopes. Add 404, slow request (2000 ms provisional threshold), possible sensitive markers and Windows Update signals. Text HTTP parsing is intentionally limited to quoted HTTP request lines; no arbitrary log format coverage, CSV or EVTX claim. Original synthetic source fixtures are retained under samples/imports/custosops, with the source MIT notice already included. These tests establish selected signal compatibility, not full equivalence or measured productivity.

Text input requires explicit `input_format: "text"` (the UI selects it for .log/.txt). JSON remains the default; malformed JSON must not silently fall back to text. NUL-containing text is rejected. This preserves the previous invalid-input privacy contract.

## SF-CR-02

Evidence append and conditional creation use a SQLite write transaction before reading the current JSON. JSON remains authoritative; historical revisions are never rewritten. Ordinary commit failure restores the previous JSON under the transaction lock. Abrupt interruption between JSON replacement and SQLite commit is not atomic; subsequent bundle writes reject a detected mismatch. Explicit snapshot replacement (including demo seed) retains its existing semantics. Analysis and assessment cross-store recovery is outside this package.

Skipped HTTP/TLS attempts are partial observations, not proof of connectivity failure. Public-only remains optional and does not replace deployment authorization. HTTP pinning preserves ASCII IDNA Host/SNI, TLS verification, no redirects and no response-body download. Ambient proxy and CA environment variables are deliberately ignored by HTTPX (`trust_env=False`); corporate deployments requiring those settings need a separately designed egress policy. No proxy feature or network capability is added.

Operational import identity v2 includes input format. The original source SHA256 remains unchanged; ambiguous legacy imports require operator review. Transport cap is 6 × 2 MiB + 64 KiB before decoding (to allow JSON escaping); the decoded content cap and record cap remain unchanged. Oversized transport returns generic 413, malformed imports retain generic 422. No raw content is persisted. Reanalysis may change IDs of repeated findings; stored assessments are not automatically rewritten.
