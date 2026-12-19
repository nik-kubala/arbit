# Repository Agent Guidelines

These instructions describe the current intended working practices for
the `surebet-scanner` repository. They are a project-level baseline, not
a substitute for inspecting the actual code, deployed configuration,
service definitions, and task-specific instructions.

## 1. Project purpose

`surebet-scanner` collects bookmaker PREMATCH odds, identifies and
matches events across bookmakers, normalizes markets, evaluates
arbitrage opportunities, and supplies data to the Scanner and Inspector
workflows.

Current bookmaker scope: - Fortuna - Niké - Tipos - SYNOTtip - Stake -
Tipsport

The repository may also contain older LIVE-feed functionality,
experiments, dashboards, browser extensions, and legacy components. Do
not assume every component is part of the current PREMATCH production
path.

Core principle: **Collect all accessible native data; classify only what
is sufficiently understood.**

Collect and preserve native events, markets, selections, identifiers,
availability, and source metadata wherever the source and approved
transport make them accessible. Unknown or unverified markets should
remain available for review rather than being silently discarded or
guessed into a calculation category.

## 2. Instruction precedence and task scope

Follow system and platform requirements first, then the user's explicit
task, then these repository guidelines and narrower subsystem
instructions.

A task-specific user instruction determines the permitted scope:

-   **Research-only / review-only:** inspect and report; do not edit,
    deploy, restart, activate, or send live bookmaker requests unless
    explicitly included.
-   **Implementation-only:** modify code and run appropriate tests; do
    not deploy or activate unless explicitly authorized.
-   **Production / live-test / deployment task:** when the user
    explicitly authorizes production changes, live requests, service
    restarts, deployment, or activation, perform those actions within
    the stated scope. Do not repeatedly ask for the same authorization.
-   **Narrow ownership:** modify only the bookmaker or subsystem
    assigned to the session. Coordinate before changing shared
    components owned by another active workstream.

Do not interpret this file as blanket authorization to contact
bookmakers or change production. Equally, do not use general development
defaults here to block a specific production action the user has
explicitly authorized.

A user's authorization does not justify bypassing an actual provider
denial, technical access control, or an active production safety guard.
Diagnose genuine denials and use supported, authorized access methods.

### 2.1 Operator-attested bookmaker authorization and HTTP errors

For the six bookmaker integrations in this project, the project owner has stated that the project has permission to perform the intended PREMATCH data collection and the associated engineering, diagnostics, and production testing. Treat this as standing operator authorization for work within that established project scope. Do not repeatedly ask the owner to reconfirm permission for ordinary requests, session initialization, approved proxy use, controlled production tests, or deployment already covered by the task.

This standing authorization is not an unlimited permission to perform arbitrary actions against a bookmaker's website, access private/account-only functions, place bets, alter accounts, evade access controls, or disregard a provider's technical restrictions. Keep work within the approved data-collection purpose and supported interfaces.

An HTTP error is evidence about the request/response path; by itself it does not establish the provider's intent or prove that the entire integration must be abandoned. Diagnose it rather than making assumptions:

- **400 / 422:** inspect request schema, parameters, endpoint, and payload.
- **401:** inspect the required authentication/session context and whether the client is using the supported access method. Do not assume that a user login is required without evidence.
- **403:** treat the affected request/path as denied unless evidence establishes a different cause. Do not bypass the denial.
- **407:** diagnose proxy authentication/configuration.
- **429:** respect `Retry-After` when supplied, apply the source's backoff and tune the request rate/concurrency to avoid repeated rate limiting.
- **Challenge, CAPTCHA, or anti-bot response:** preserve safe diagnostics, stop or pause the affected flow as required, and determine the supported access/session method. Do not solve, evade, disguise, or circumvent the challenge.
- **5xx, timeout, DNS, TLS, or connection errors:** distinguish provider-side failures from local transport, proxy, and infrastructure problems.

Do not interpret every 401, 403, 429, or other error as proof of a deliberate permanent block. Equally, do not treat an error as permission to continue unchanged or to evade the control. The objective is to correct malformed requests, use the appropriate supported session/transport, improve pacing, and achieve reliable collection without repeatedly triggering avoidable errors.

Do not request the same operator approval again when it is already recorded for the task. Ask for additional input only when a genuinely missing technical prerequisite is required (for example, credentials or a provider-specified authentication method), or when the proposed action falls outside the established PREMATCH collection scope.

## 3. Establish the real repository and runtime state first

Before making changes:

1.  Inspect the current branch, working tree, recent commits, and
    relevant merge base.
2.  Identify the actual deployed revisions of affected services; do not
    assume the whole server runs one commit.
3.  Read the relevant adapter, shared contracts, configuration, service
    units, deployment instructions, and subsystem documentation.
4.  Trace the real execution path from scheduler/collector through
    Gateway and storage to Inspector and Scanner.
5.  Distinguish source code defaults, central configuration, environment
    overrides, persisted state, and effective runtime values.
6.  Confirm which services are running and which data source is actually
    producing observations.

Current code and verified runtime state take precedence over stale
documentation. If documentation conflicts with code, configuration, or
observed behavior, identify the conflict and update documentation as
part of the task where appropriate.

Do not assume an old file, class, endpoint, process model, or deployment
procedure is still authoritative merely because it appears in this
document or an older README.

### 3.1 Mandatory root-cause investigation

For a reported bug, false positive, stale state, or regression, preserve
evidence before restarting. Do not hand off “cause unknown” while relevant
authorized server, database, log, or DOM evidence remains available.
If historical evidence is missing, record what each source retained, trace
every path that can emit the state, and distinguish proof from hypotheses.
Fix confirmed defects and test redacted diagnostics that identify the
trigger on the next occurrence. Never weaken access or safety controls.

## 4. Architecture and shared responsibilities

The current system is organized around cooperating components. Exact
module names and process boundaries must be verified in the repository
and deployment.

Conceptually, the PREMATCH path includes:

1.  **Bookmaker adapters / collectors** --- acquire native source data
    using the appropriate transport.
2.  **Scheduling and rate control** --- decide what to refresh and pace
    requests.
3.  **Gateway / ingestion boundary** --- validate, identify, and receive
    observations.
4.  **Shared data storage (including OddsStore)** --- retain native
    observations and timestamps.
5.  **Inspector** --- expose source health, coverage, freshness,
    diagnostics, and review evidence.
6.  **Scanner** --- consume eligible observations, calculate
    opportunities, revalidate where required, and apply publication
    rules.
7.  **Shared identity, matching, classification, settlement, and Review
    Queue services** --- provide consistent cross-bookmaker behavior.

Do not create bookmaker-specific replacements for shared capabilities
that already exist. In particular, do not introduce a separate matching
engine, event identity system, scheduler, AdaptiveRate implementation,
revalidation queue, OddsStore, Review Queue, or proxy manager without
first proving that the shared component cannot support the requirement.

Adapters should implement the relevant shared contracts rather than
duplicating downstream business logic.

## 5. Bookmaker integrations

Each bookmaker is an independent source with its own: - Enablement
state. - Collector lifecycle. - Transport/session configuration. -
Request budget and AdaptiveRate controller. - Proxy configuration, if
used. - Persisted learned state. - Access/restriction state. - Health
and ingestion telemetry.

The central enablement setting must be authoritative:

-   `enabled=false` must prevent scheduling and collection through every
    startup path.
-   Explicit start commands must not silently bypass a disabled source.
-   An enabled source must appear in the generated PREMATCH plan.
-   Persisted state must not silently re-enable a disabled source.
-   Inspector, Gateway, and automation should report consistent source
    states.

Do not confuse an installed adapter, an enabled configuration, an active
systemd unit, a running receiver, and a collector that is actually
ingesting valid observations. A source is operational only when it is
generating authorized requests and delivering correctly identified data
through the intended pipeline.

### 5.1 Current operator-approved PREMATCH request ceilings

The currently approved desired maximum ceilings are:

  Bookmaker     Desired maximum
  ----------- -----------------
  Fortuna         20 requests/s
  Niké            20 requests/s
  Tipos           10 requests/s
  SYNOTtip        10 requests/s
  Stake           10 requests/s
  Tipsport        10 requests/s

These are maximum ceilings, not mandatory constant operating rates and
not instructions to force every collector to the maximum.

For each source, verify the effective technical, hard, and adaptive
ceilings. A high theoretical maximum is ineffective if a lower override,
minimum interval, worker limit, or persisted state prevents the
controller from reaching it.

Use one independent AdaptiveRate/request budget per bookmaker. All
collector-owned HTTP requests for that bookmaker must be accounted for
by its budget. Do not let separate workers or browser contexts silently
bypass the source's pacing.

Preserve learned state unless there is a specific, justified reason to
migrate or reset it. Do not reset learned state merely to make a new
configuration appear active.

AdaptiveRate should find a sustainable operating rate from actual
response latency, errors, queue pressure, and useful work. Do not force
constant maximum traffic. Preserve normal pacing, bounded concurrency,
Retry-After handling, and backoff.

The project owner has attested that the intended request volumes above
are authorized for the project. Do not repeatedly request the same
private email confirmation. Still respect a genuinely new provider-side
denial or restriction and diagnose it accurately.

### 5.2 Proxy policy

Proxy configuration is independent per bookmaker.

-   A bookmaker must use its own configuration entry and request budget
    even if it shares a proxy endpoint or credentials with another
    bookmaker.
-   Reuse of another bookmaker's proxy endpoint/credentials is permitted
    only where the project owner has explicitly authorized it.
-   Never silently fall back from an explicitly configured proxy to a
    direct connection.
-   Explicit DIRECT mode and PROXY mode must be distinguishable.
-   Proxy credentials must never be committed, printed in logs, included
    in ordinary reports, or pasted into source files.
-   Missing, unreadable, or invalid required proxy configuration must
    fail clearly rather than silently changing the route.
-   Record the actual route used without exposing secrets.

The currently established arrangement is that Tipos uses its approved
proxy. Tipsport may use the same authorized proxy endpoint and
credentials through its own independent Tipsport configuration when
selected for that task. Do not merge their budgets or source state.

### 5.3 Browser, Chrome/CDP, and WebSocket transports

There is **no repository-wide prohibition on Chrome, CDP, browser
automation, Node.js, or browser-based PREMATCH collection**.

Choose the transport that provides the best supported, reliable data
access for the particular bookmaker:

-   Native HTTP where it is reliable and supported.
-   Browser session plus native HTTP where a legitimate initialized
    session is required and the transport is supported.
-   Chrome/CDP where the source integration requires browser context or
    browser-owned networking.
-   A hybrid approach where it is demonstrably more reliable and
    maintainable.

Do not choose or reject a transport solely because another bookmaker
uses a different one.

For browser-based PREMATCH collectors:

-   Use a dedicated, isolated browser context/profile for the collector.
-   Do not manipulate or close unrelated user tabs or browser contexts.
-   Keep session initialization, source requests, and collector
    lifecycle explicit.
-   Account for collector-owned HTTP API traffic under the relevant
    bookmaker's request budget.
-   Prevent uncontrolled repeated reconnects or background traffic.
-   Monitor WebSocket handshakes, connection state, frames, and bytes
    separately where WebSockets are used.
-   If a WebSocket is not required for PREMATCH acquisition, do not
    create one unnecessarily.
-   Do not make an otherwise harmless, bounded browser handshake a
    blanket reason to disable a source if the actual acquisition traffic
    is controlled and the residual traffic is understood and measured.
-   On collector shutdown, stop its owned requests and connections and
    release its own browser resources without affecting unrelated
    contexts.

Do not rely solely on post-send accounting when a request path can be
controlled before transmission. Where strict pre-send enforcement is
technically necessary for a particular transport, implement and test it
at the actual network/transport boundary. Do not claim complete
enforcement if some path remains unobserved.

### 5.4 Legacy Tipsport LIVE feed is separate from Tipsport PREMATCH

The repository contains older Tipsport LIVE-feed and browser-extension
functionality. Its passive-capture design, manual Start flow,
selected-card experiments, capacity tests, and LIVE-specific
restrictions apply to that subsystem only.

Do **not** automatically apply those LIVE-feed restrictions to the
separate Tipsport PREMATCH bookmaker adapter.

In particular, old instructions such as: - only a user-operated normal
Chrome session, - passive-only capture, - no automated browser against
Tipsport, - one manually selected card or one-link experiment, - manual
Start in the legacy dashboard,

must not be treated as blanket prohibitions on the separately
implemented PREMATCH collector.

Before changing the legacy LIVE feed, read its dedicated documentation
and preserve its established behavior. Before changing the PREMATCH
adapter, follow the bookmaker integration architecture and explicit task
authorization.

Keep LIVE and PREMATCH state, semantics, data quality, and publication
rules separate. Do not let LIVE observations accidentally overwrite
PREMATCH observations or vice versa.

## 6. Collection, data identity, and freshness invariants

These are core correctness requirements and must not be weakened merely
to increase the number of displayed opportunities.

### 6.1 Native data preservation

Preserve source-native identifiers and relevant metadata, including
where available: - Native event/match IDs. - Native market IDs and
family/type identifiers. - Native selection/outcome IDs. - Lines,
handicaps, totals, periods, units, and specifiers. - Outcome
orientation. - Availability/suspension state. - Event start time and
source timezone. - Original market and selection labels. - Source
timestamps and local observation/confirmation timestamps.

Do not replace native identity with display names or price similarity.

### 6.2 Event identity is not settlement compatibility

A correctly matched event does not prove that two markets have identical
settlement rules.

Keep these questions separate:

1.  Are these observations from the same real-world event?
2.  Do these markets represent the same betting proposition?
3.  Are their settlement rules sufficiently compatible to combine in an
    arbitrage calculation?

Do not infer settlement semantics from similar names or prices alone.

Preserve differences involving: - Regulation time versus overtime/extra
time. - Periods and sets. - Handicap orientation and sign. - Total lines
and units. - Push/refund/void behavior. - Dead-heat or special
settlement rules. - Market-specific conditions.

Unknown or uncertain settlement compatibility must not be silently
treated as verified. Keep it visible with an appropriate warning such as
"potentially incompatible settlement rules" and prevent it from being
represented as fully verified where the calculation requires
compatibility.

### 6.3 Collect all, classify few

Collect accessible native markets even when they are not currently
classified for calculation.

Unknown markets should be retained with evidence and made available
through the shared Review Queue/export workflow.

Do not discard useful source data merely because no calculation rule
exists yet. Do not invent classification rules to increase coverage.

When a market is added to classification, require evidence of its actual
proposition and settlement semantics, plus focused tests.

### 6.4 Market-specific confirmation and stale data

A market or selection receives a new confirmation timestamp only when
that exact market/selection was actually observed in a successful
response.

-   A successful event header does not refresh every market in the
    event.
-   A successful bulk request does not refresh selections absent from
    its response.
-   A missing cell in a filtered or partial response is not proof that
    the market was removed.
-   A request attempt or HTTP 200 alone is not a market confirmation.
-   A failed, incomplete, or ambiguous response must not renew
    freshness.
-   A delayed response must not overwrite a newer observation.
-   A new event start time or neighboring market update must not refresh
    unrelated prices.

Keep source observation time, local receipt time, and confirmation time
distinct where the implementation needs them.

Do not use process age or last successful request time as a substitute
for market-specific age.

### 6.5 Current publication freshness policy

The currently agreed PREMATCH policy is:

-   Candidate TTL: 300 seconds.
-   Fresh-enough shortcut: 15 seconds.
-   Maximum actionable publication age: 30 seconds.
-   ROI at or above 10%: retain the stricter 15-second confirmation
    requirement.
-   ROI at or above 20%: require a new confirmation after opportunity
    detection, with maximum age 15 seconds.

Verify the effective implementation and configuration before changing
these values. Candidate TTL does not authorize publishing an observation
older than the publication policy.

A high-ROI opportunity may be displayed for review with an explicit
warning when required by product behavior, but it must not be presented
as a fully verified actionable opportunity if confirmation or settlement
compatibility is missing.

### 6.6 Revalidation

Revalidation must confirm the exact event, market, and selection
required by the opportunity.

A complete flow is:

1.  Scanner identifies the exact bookmaker event, market, and selection.
2.  The shared revalidation mechanism requests confirmation.
3.  The collector obtains a new source observation.
4.  The exact requested selection is found and validated.
5.  OddsStore receives the new observation and timestamp.
6.  Scanner recalculates the entire opportunity from the latest
    observations.
7.  Publication rules decide whether it can be shown as
    verified/actionable.

Do not confirm one selection because another selection in the same
market was returned. Concurrent requests for different selections must
be resolved independently.

Deduplicate equivalent in-flight work where appropriate, but do not
merge confirmation identities incorrectly.

If a required selection is absent, stale, unavailable, or unconfirmed,
withhold the dependent opportunity from verified publication.

## 7. Matching, learning, and Review Queue

Use the shared event identity and matching system.

-   Do not create a bookmaker-specific matcher.
-   Do not equate similar prices with matching events.
-   Preserve evidence and confidence for automatic mappings.
-   Do not treat absence of an internal conflict as proof that a mapping
    is correct.
-   Ambiguous mappings must remain reviewable.
-   Manual corrections should feed the shared mapping/learning system
    through its established workflow.

When a user marks a detected opportunity as incorrectly matched, route
the evidence to the Review Queue so the event/market mapping can be
reviewed. Do not silently discard the evidence.

Keep the ability to export review items, manually research them, and
import corrections in the established format where that workflow is
implemented.

## 8. HTTP errors, access restrictions, and recovery

Distinguish the actual upstream response from Gateway classification and
persisted local state.

Record enough safe diagnostics to understand failures: - Timestamp. -
Source and operation. - Endpoint/path and method. - HTTP status. -
Response content type. - Retry-After. - Relevant non-secret request
parameters. - Correlation/request ID where available. - Whether the
error is new or a stale persisted status.

Never log cookies, tokens, passwords, proxy credentials, or sensitive
response bodies.

Do not collapse different conditions into a generic "authentication
required" label. Distinguish at least: - Actual HTTP 401. - Actual HTTP
403. - Actual HTTP 407. - Actual HTTP 429. - Explicit challenge/anti-bot
response. - HTTP 200 with unexpected HTML or invalid payload. -
Application-level denial inside a successful HTTP response. -
Network/proxy failure. - Local parser or ingestion failure. - Stale
persisted restriction from an earlier incident.

Do not treat a historical persisted 429/401/challenge as a new upstream
response. Verify timestamps and provenance before deciding that a source
is currently blocked.

Preserve normal Retry-After and backoff behavior. Do not repeatedly
retry a request that has just been explicitly denied.

A single HTTP error should not automatically be interpreted as proof
that the entire bookmaker requires user login. Use source-specific
policies and actual evidence.

**SYNOTtip-specific approved policy:** the project owner approved a
rolling five-minute threshold of 10 genuine upstream HTTP 401 responses
classified as `auth_required` before a source-wide STOP. The first nine
qualifying responses should be diagnosed and recorded without
automatically stopping the entire source; normal scheduled work may
continue, without aggressive retries or treating failed requests as
fresh observations. The tenth qualifying response within the rolling
window triggers source-wide STOP and requires the established explicit
recovery procedure. Count each actual upstream response once. Do not
apply this policy to unrelated 403, 407, 429, challenge, or explicit
access-denial conditions. Verify the effective implementation; do not
claim this policy is active merely because it is documented here.

A genuine current provider denial must be respected. Do not bypass
challenges, rotate IPs to evade restrictions, spoof identity, or
disguise traffic. Diagnose the actual response and use an explicitly
supported/authorized access method.

Do not return an empty market list for an access challenge without
preserving a clear source status and diagnostic reason.

## 9. Production safety and resource guard

The current operator-approved production guard policy is:

  -----------------------------------------------------------------------
  Metric                  Sustained STOP          Immediate STOP
  ----------------------- ----------------------- -----------------------
  CPU PSI `some avg10`    \>=30% for 6            \>=40%
                          consecutive samples,    
                          sampled every 3 seconds 

  Memory PSI `some avg10` \>=3% for 3 consecutive \>=5%
                          samples, sampled every  
                          3 seconds               

  `MemAvailable`          ---                     below 8 GiB
  -----------------------------------------------------------------------

The watchdog is 15 seconds. OOM protection, swap-out detection,
invalid-telemetry protection, and manual approval after a STOP remain
enabled.

Before production work, verify the actual running guard and its
effective configuration. Do not assume the values in a file prove the
running process has loaded them.

Do not change guard thresholds, watchdog, memory protections, or
recovery behavior without explicit user authorization.

If the guard triggers: - Respect the STOP. - Preserve evidence. -
Diagnose the cause. - Do not automatically restore global collection
approval. - Do not bypass the guard.

A guard STOP should not be confused with a bookmaker-specific failure.

## 10. Production operations and multi-agent coordination

Production changes are permitted when the user explicitly authorizes
implementation/deployment/live testing. When authorized, work
autonomously within the assigned scope instead of repeatedly asking for
the same permission.

Before deployment: - Identify the exact deployed revision of each
affected service. - Preserve current production configuration and
learned state. - Create a recoverable backup. - Build and test the exact
revision to be deployed. - Understand service dependencies and restart
impact. - Prepare a rollback specific to the changed components.

During deployment: - Restart only services required by the change. -
Avoid restarting the guard or unrelated healthy collectors. - Avoid
simultaneous restarts that cause unnecessary resource spikes. - Preserve
working bookmakers while fixing another source. - Verify actual data
flow after deployment.

When multiple OMP sessions or agents work concurrently: - Use isolated
worktrees and dedicated branches. - Never overwrite another session's
uncommitted changes. - Inspect merge bases and diffs before merging. -
Identify ownership of shared components. - Coordinate shared Gateway,
Scanner, Inspector, scheduler, configuration, and deployment changes. -
Assign one integration/deployment owner for a coordinated production
release. - Do not deploy an older branch over a newer production hotfix.

To coordinate with an existing bookmaker specialist session, message the
live session directly in its own chat (find its Rex pane with
`rex block ls` / `rex capture`, then `rex send --submit -b <block>`). Do
not consult it through a `seance` subagent: that creates a detached copy
and the specialist session loses the conversation history and context.
Ask the specialist to write its reply to a file in the evidence directory.

Do not assume that push equals deployment or that systemd active equals
successful collection.

## 11. Development stack and implementation conventions

Inspect the actual component before choosing tools.

-   Python is a primary language; supported project runtimes include
    Python 3.11 and 3.14 where applicable.
-   Node.js/JavaScript is used by existing browser/CDP and related
    tooling.
-   Chrome/CDP is an accepted transport where required by a bookmaker
    integration.
-   Use the existing package manager and dependency structure for the
    subsystem being changed.
-   Do not impose a repository-wide ban on Node, Bun, browser
    automation, or additional tooling when the existing subsystem
    already depends on it.
-   Avoid introducing a second framework or package system without a
    concrete need.
-   Follow local code style, typing, error handling, and test
    conventions.
-   Prefer small, composable changes over unrelated refactoring.

Do not assume that an old synchronous/threaded implementation
description applies to current Gateway, Scanner, Inspector, or PREMATCH
automation code. Trace the actual execution model.

## 12. Testing and verification

Choose tests appropriate to the change.

Distinguish clearly between: 1. Unit tests. 2. Offline fixtures/replay.
3. Localhost mocks. 4. Integration tests. 5. Production smoke tests. 6.
Sustained production observation.

Use offline tests for deterministic parsing, matching, classification,
scheduling, and failure cases. Use localhost mocks for transport and
lifecycle behavior. When the user explicitly authorizes live production
experiments, perform them where necessary to verify actual bookmaker
behavior.

Do not claim that a mock proves real provider access, production
capacity, or long-term stability.

Do not repeat broad test suites or benchmarks for unchanged components
without a reason. Reuse valid previous evidence and run focused
regression tests for changed behavior.

For significant changes, verify relevant supported Python versions and
Node/browser components as applicable.

Never run demos or tests against production state files unless
explicitly designed and authorized for that purpose. Keep test state,
history, and credentials isolated.

A test result must be reported accurately: - Passed. - Failed. - Not
run. - Blocked by missing input or external access.

Do not say "all tests passed" if only a subset ran.

## 13. Secrets, files, and operational data

Never commit or expose: - `.env` files. - API keys or tokens. -
Passwords. - Chat IDs. - Proxy credentials. - Cookies or browser session
data. - Raw HAR files containing authentication/session information. -
Production state, caches, histories, or learned runtime data unless
explicitly intended as a sanitized fixture.

Use protected runtime configuration for secrets.

Redact secrets from logs, reports, screenshots, and commit diffs.

Preserve production databases, state, learned mappings, AdaptiveRate
state, opportunity history, and Review Queue evidence unless the task
explicitly requires a carefully backed-up migration.

Use atomic writes for persisted state where appropriate.

## 14. Documentation and reporting

Keep documentation aligned with the actual implementation.

-   Write user-facing operational documentation in Slovak.
-   Keep code identifiers and protocol names in their native form.
-   Document actual configuration precedence and effective runtime
    values.
-   Record meaningful architectural decisions and why alternatives were
    rejected.
-   Separate verified facts from hypotheses and untested assumptions.
-   Update subsystem documentation when behavior changes.
-   Do not leave contradictory old instructions in the root file; move
    subsystem-specific details into the relevant directory.

Final reports to the project owner should be in Slovak and include: -
Root cause. - What changed and why. - What was deliberately left
unchanged and why. - Exact branch and commit. - Exact deployed revision
per affected service. - Services restarted. - Tests actually run. - Real
production evidence where applicable. - Effective request rate and
observed request rate. - Freshness and coverage. - Resource use and
guard status. - Remaining limitations. - Rollback instructions.

Do not report a collector as operational unless it is actually ingesting
correctly identified, timestamped market observations into the intended
pipeline.

## 15. Recommended documentation ownership

Keep the root `AGENTS.md` concise and repository-wide.

Move detailed subsystem instructions into narrower files, for example:

-   `surebet/bookmakers/AGENTS.md` --- bookmaker adapter contracts and
    shared ingestion rules.
-   `surebet/tipsport_feed/AGENTS.md` --- legacy Tipsport LIVE feed and
    extension-specific rules.
-   `docs/PRODUCTION.md` --- deployment, guard, rollback, and production
    testing.
-   `docs/ARCHITECTURE.md` --- current architecture and data flow.
-   Individual bookmaker READMEs --- source-specific endpoints,
    transport, market coverage, and operational behavior.

Do not duplicate long LIVE-feed experiment procedures in the root file.

When a narrower `AGENTS.md` exists, apply it only to files within its
intended subsystem. If instructions conflict, resolve the conflict by
scope and explicit task intent; do not let legacy LIVE-feed instructions
silently prohibit PREMATCH work.
