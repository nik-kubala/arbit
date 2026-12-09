# Production pins — reconciled 2026-12-09 (proxmox2, read-only)

Snapshot: 2026-12-09 ~15:26–15:30 CET. One reusable SSH master, source-only SHA-256 inventory
(`/tmp/surebet-reconcile-20261209/manifest-remote.tsv`, 7,947 lines), no remote writes, no restart,
no new bookmaker traffic. Local dirty root `/Users/nkubala/Projekty/surebet-scanner`
(`feat/tipsport-dashboard` @72cdd8e) untouched — verify: `git status --porcelain | sha256sum`
must still be `cf1c03cd0c0754a6a09c6fe9d502675c59db5afab0fcf1e2f287a59b4fb1b67b`.

## STOPPED collection — do not mistake for deployed truth

`surebet-server-collection-guard` (d92c2319) exited 1 at **15:24:08 CET**:
`STOP prevádzkového zberu: MemAvailable 7.92 GiB < 8 GiB` (approval absent).
systemd then stopped automat@prematch, browser@prematch, xvfb@prematch (15:24:09),
scanner (15:24:25), fortuna/tipos/gateway (15:24:30–33). **No recovery attempted here.**
Only two surebet PIDs remain live after 15:24: inspector + monitor (below).

## Running now (live PIDs + /proc environ)

| unit | PID | since | effective source |
|---|---|---|---|
| surebet-server-inspector | 1017118 | 2026-12-09 11:10:22 | **cf8aed4e0248** (`PYTHONPATH` + ExecStart agree; `/proc/1017118/environ` confirms) |
| surebet-server-monitor | 3789084 | 2026-12-03 19:03:12 | **current → 53342a86c523** (`PYTHONPATH=/opt/surebet-server/current`) |

Inspector bind overlay: `99-review-xlsx-084a7e03.conf` binds
`/opt/surebet-server/overlays/review-xlsx-084a7e03/review_xlsx.py` (sha256 `2f61f788…`, 20214 B)
over `releases/c476e06…/surebet/review_xlsx.py` — but the *running* cf8aed4 tree already contains
byte-identical `surebet/review_xlsx.py` (`2f61f788…`; cf8aed4 and 084a7e03 made the identical
1-line patch vs merge-base fbd41283). Overlay is a no-op for the running inspector; it matters
only for a reader who resolves the bind target path inside c476e06.

## Last-run (inactive) — configured ≠ running

All other units: `MainPID=0`, inactive/dead after the 15:24 guard stop. Their "last effective"
below = the revision that actually executed today (ExecStart timestamp + journal file paths +
drop-in mtime ≤ start), which for fortuna/tipos/gateway differs from today's configured
`PYTHONPATH` tail. A restart tomorrow would use the configured column, not last-run.

| unit | last-run start (today) | last-run effective source | configured now (systemd show) | note |
|---|---|---|---|---|
| gateway | 06:01:26, pid 525316 | interpreter 290a769d, `PYTHONPATH` **bd2dc7ed**, journal `/…/bd2dc7ed…/cdp_gateway/gateway.py`; **BindReadOnly overlay** diag88 `gateway.py` (`90eb45f8…` = clean 88d970fd file) over the 290a769d copy | PYTHONPATH bd2dc7ed, ExecStart 290a769d | executed gateway.py = diag88 bytes, srcdir bd2dc7ed |
| scanner | 05:59:54, pid 523714 | **28829c39** (ExecStart+PYTHONPATH+journal agree) | 28829c39 | clean |
| fortuna | 05:43:16, pid 506644 | interpreter **65d0a4ef** (surebet/-only tree d92c… venv), `PYTHONPATH` **c476e06** | PYTHONPATH c476e06, ExecStart 65d0a4ef | PYTHONPATH wins imports; 65d0 is its own venv, no surebet in site-packages, cwd has no package → executed = c476e06 |
| tipos | 05:44:23, pid 507307 | interpreter 4d406aaa, `PYTHONPATH` **c476e06** | PYTHONPATH c476e06, ExecStart 4d406aaa | executed = c476e06 |
| automat@prematch | 06:02:00, pid 526228 | WorkingDirectory/PYTHONPATH **97023a90**; **BindReadOnly overlay** diag88 `tipos.mjs` (`05a0558b…` = clean 88d970fd) over `releases/e5ae4804/…/tipos.mjs` | 97023a90 | executed tipos.mjs = diag88 bytes; rest of tools/ = 97023a90 |
| browser@prematch | 06:01:59, pid 526079 | **95ab32cb** `deploy/bin/surebet-browser` | 95ab32cb | script is text-only launcher (chromium profile); no extension load for prematch |
| collection-guard | 05:39:58, pid 505772 | **d92c2319** | d92c2319 | exited 1 at STOP (above) |
| monitor (running) | 2026-12-03 | current→53342a86 (+1 mutated file, below) | current | — |
| tipsport-receiver / bet365-receiver | never started today (ExecStart n/a) | — | current→53342a86 | disabled/inactive; ExecCondition pins b15871db only for the config check |
| automat@bet365, browser@tipsport-live/@bet365, xvfb others | — | — | current | inactive |

Drop-in mtimes confirm no tail drop-in changed after the morning starts except inspector/scanner
(inspector compact-history 11:09:49 < start 11:10:22; scanner arb-history 05:58:53 < 05:59:54;
gateway six-prematch 2026-12-08 15:18 < 06:01 start). Configured tail PYTHONPATHs
(gateway bd2dc7ed, fortuna/tipos c476e06, automat 97023a90) were therefore already in force at
last-run — ExecStart pins are stale interpreters, not stale code, for fortuna/tipos/gateway.

## Anomalies (actual bytes checked)

1. **current/53342a86 is mutated**: exactly one file differs from clean commit 53342a86 —
   `surebet/inspector/static/app.js` remote sha256 `d4b2705f…` (149745 B, mtime 2026-11-29 10:22)
   = clean **18da13ee** version. Every other text file matches its commit (cf. inventory diff:
   0 diffs for all pins except this). Monitor/receivers running from current therefore serve the
   18da13ee `app.js` if they read it (monitor does not); do not treat current as clean 53342a86.
2. **diag88 binds are old code**: `diagnostics/88d970fd…/gateway.py` (`90eb45f8…`) and
   `tipos.mjs` (`05a0558b…`) are byte-identical to clean commit **88d970fd**. At last-run they
   masked the 290a769d gateway copy / e5ae4804 tipos.mjs. They do *not* match bd2dc7ed/97023a90.
   Canonical tree intentionally excludes them (see below) — re-applying production today would
   need them back deliberately, not by accident.
3. **diagnostics/5b0c8dd…/cdp_source.py** (`f117231f…`) = clean 5b0c8dd
   `surebet/bookmakers/tipsport/cdp_source.py`, but **no unit binds it** (grep /etc/systemd empty).
   Dormant file; canonical uses cf8aed4/97023a90 versions (`e76b5155…` / `15041516…`).
4. **65d0a4ef release dir is surebet/-only** (no REVISION, venv→d92c2319): a partial overlay
   release used only as fortuna's interpreter. Its surebet subtree `dd434358…` exists in exactly
   one commit (65d0a4ef itself). Not a source pin for imports (PYTHONPATH c476e06 wins).
5. Remote inventory excluded (counted, not hashed): `.omp/**` (66 files/pin), `*.gz` fixtures,
   `surebet-scanner-affiliate-updated.zip`, venv/, __pycache__. `REVISION`+`pip-freeze.txt` are
   deploy-generated extras in every release dir (not in git). All inventoried text files of every
   pin match their git blobs exactly (0 diffs except current/app.js above).

## Ancestry (local git, all pins present as commits)

- 53342a86 ≺ d92c2319 ≺ {65d0a4ef, 95ab32cb, 290a769d} ≺ {4d406aaa, e5ae4804} ≺ c476e06f
- c476e06f ≺ 28829c39 ≺ cf8aed4e (inspector/scanner line); c476e06f ≺ 22868aed ≺ bd2dc7ed ≺ 97023a90 (automat/gateway line)
- cf8aed4e × 97023a90 **diverged at c476e06** (merge-base cf8aed4e,97023a90 = c476e06f);
  file sets disjoint (58 vs 24 files) → clean merge. **This is the canonical commit.**
- 084a7e03 (review-xlsx) diverged at fbd41283; its review_xlsx.py patch is byte-identical to cf8aed4's.
- Local HEAD 72cdd8e (feat/tipsport-dashboard) is unrelated dirty root — preserved untouched.

## Canonical reusable tree

Branch `reconciliation/production-20261209`, worktree `/tmp/surebet-production-canonical-20261209`:
merge(cf8aed4e inspector-live, 97023a90 automat-last-run) → see commit message for hash.
Rationale: newest running inspector + newest last-run automat/gateway superset
(bd2dc7ed ⊂ 97023a90); scanner 28829c39 ⊂ cf8aed4e; fortuna/tipos effective c476e06 ⊂ both;
browser 95ab32cb ⊂ both; guard d92c2319 ⊂ both. Excluded on purpose: diag88 binds,
5b0c8dd dormant file, current's mutated app.js. Graphify/Opus should read this tree.

## Conflicting shared modules (distinct versions kept distinct)

183 paths differ across pins. Effective-source grouping (inspector / gateway / automat /
scanner / fortuna+tipos-PYTHONPATH / guard / current); canonical (=merged) winner in last column.
Full sha256 per pin×path: `/tmp/surebet-reconcile-20261209/conflicts.json` + `manifest-remote.tsv`.

- **canonical = inspector+scanner (cf8aed4/28829c3), gateway+automat older** (22 files):
  deploy/systemd/{inspector,scanner}.service, docs/arb-profile-comparison.md, surebet/arbitrage.py,
  surebet/bookmakers/synottip/tests_revalidation_replay.py, surebet/ingestion/runtime.py,
  surebet/ingestion/tests_shared_contracts.py, surebet/inspector/{__main__,arb,hub,revalidator}.py,
  surebet/inspector/static/app.css, surebet/inspector/tests_compare.py, surebet/main.py,
  surebet/publication_freshness_tests.py, surebet/review_queue.py, surebet/review_xlsx.py,
  surebet/telegram_calc.py, surebet/tests.py, surebet/tracker.py,
  surebet/wave1_matching_tests.py, surebet/wave2b_integration_tests.py.
- **canonical = gateway+automat (97023a9 line), inspector-line older** (15 files):
  docs/remote-server-deployment.md, surebet/bookmakers/stake/INTEGRATION.md,
  surebet/bookmakers/synottip/INTEGRATION.md, surebet/bookmakers/tipsport/cdp_source.py,
  surebet/bookmakers/tipsport/tests_cdp_source.py, surebet/cdp_gateway/{e2e,gateway,tests}.py,
  tools/bet365-cdp/{main,stake-lifecycle,stake}.mjs, tools/bet365-cdp/test-stake.mjs,
  tools/bet365-cdp/test-tipsport-{plan,schedule}.mjs, tools/bet365-cdp/test-tipsport.mjs.
- **canonical = automat only** (4+ files gateway older): surebet/bookmakers/tipsport/INTEGRATION.md,
  tools/bet365-cdp/test-tipsport-first-detail.mjs, tools/bet365-cdp/tipsport-plan.mjs, tools/bet365-cdp/tipsport.mjs.
- **canonical = inspector only** (9 files): docs/odds-inspector.md (+scanner/gateway/guard/current variants),
  surebet/inspector/{arb_history,server}.py, surebet/inspector/static/app.js
  (inspector `48575415…` vs scanner `0d43a9c5…` vs gateway/automat/fortuna `9e2441b3…` vs guard `2a3f540e…`
  vs current-clean `9d57cd02…` vs current-actual `d4b2705f…`[18da13ee]),
  surebet/inspector/test_arbview_browser_smoke.py, test_arbview_dom.mjs, tests.py, tests_arb_history.py, tests_arbview.py.
- **3-way docs**: docs/odds-inspector.md (5 versions), docs/remote-server-deployment.md (4),
  surebet/bookmaker_config.py + tipos/adapter etc. (guard older), deploy/bin/surebetctl (3).
- **guard-only older / current-only older**: remaining ~116 files — canonical (=inspector line)
  differs from guard(d92c2319) and/or current(53342a86) only; e.g. surebet/ingestion/{store,contract,adapter,wire}.py,
  surebet/identity.py, surebet/inspector/{confidence,quality,rates}.py, tools/bet365-cdp/{cdp,nike,plan,proxy}.mjs …
  (full list in conflicts.json). No path merged to a version belonging to no pin (merge-tree exit 0, no synthetic bytes).

No remote writes were made. Recovery (raising MemAvailable ≥8 GiB / removing STOP) is for the operator only.
