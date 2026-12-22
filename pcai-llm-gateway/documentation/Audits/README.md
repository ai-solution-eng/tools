# Audit trail

Dated, zone-partitioned audit waves — what each wave found, what was fixed, and
the evidence. They are historical records: the current behaviour is
`FEATURES.md` + the code, not a finding in here.

| Wave | Report | Remediation |
|---|---|---|
| 2026-10-26 | [AUDIT-2026-10-26-relay.md](AUDIT-2026-10-26-relay.md) — relay correctness (reasoning keys, tool-call assembly, render index) | folded into the 10-29 wave |
| 2026-10-28 | [AUDIT-2026-10-28-quality.md](AUDIT-2026-10-28-quality.md) — "the models feel weaker" quality investigation | — |
| 2026-10-29 | [AUDIT-2026-10-29.md](AUDIT-2026-10-29.md) — full-repo wave | — |
| 2026-10-30 | [AUDIT-2026-10-30-r5-remediation.md](AUDIT-2026-10-30-r5-remediation.md) — R5 remediation record | same file |
| 2026-11-02 | [AUDIT-2026-11-02.md](AUDIT-2026-11-02.md) — wave 2 | — |
| 2026-11-10 | [AUDIT-2026-11-10.md](AUDIT-2026-11-10.md) — 8 P1 / 36 P2 / 47 P3 wave | [REMEDIATION-2026-11-10.md](REMEDIATION-2026-11-10.md) |
| 2026-12-10 | [AEGIS-SCAN-2026-12-10.md](AEGIS-SCAN-2026-12-10.md) — external AEGIS scan `scan_9f4545c5f621` triage: 21 findings → 3 code fixes + 1 dependency bump, 17 no-change | same file |
| 2026-12-15 | [AUDIT-2026-12-15.md](AUDIT-2026-12-15.md) — security/perf/features wave: 9 P1 (dominated by the new `/v1/responses` relay's missing ACL/billing/guardrail/pin/agent governance), ~55 P2, ~45 P3 | [REMEDIATION-2026-12-15.md](REMEDIATION-2026-12-15.md) |
| 2026-12-16 | [AEGIS-SCAN-2026-12-16.md](AEGIS-SCAN-2026-12-16.md) — external AEGIS scan `scan_651dd504f399` triage: 874 findings → no src change; 1 real item (live alaris creds in the intake archive — keys dead, packager fixed), rest recurring FP classes + ruleset noise | same file |
| 2026-12-21 | [AUDIT-2026-12-21.md](AUDIT-2026-12-21.md) — security/perf/features wave: 0 P0, 5 P1 (handback tool-screen DoS, Responses isError screen bypass, relay canonical JSONB rewrite, embedding-cache prune scan, retention-doc contract), 22 P2, ~40 P3; "retention/fewer writes" verdict: holds on G2 via overrides, mixed on writes | [REMEDIATION-2026-12-21.md](REMEDIATION-2026-12-21.md) — 9 implementers → 2 CV waves: 4 P1 closed (P1-3 partial), 20 P2 fixed, 2 deferred; conservative bounded-by-default retention (30/90/30/14/30 d + 7 d embedding; G2 aligned the same day); 6007 passed; released as 4.11.0 |

| 2026-12-22 | follow-up to [AUDIT-2026-12-21.md](AUDIT-2026-12-21.md) residual list (no new audit) | [REMEDIATION-2026-12-22.md](REMEDIATION-2026-12-22.md) — residual wave: append-only canonical store (P1-3 follow-up, concurrency tail-clear), client-channel screening + RELAY-3, anchor-at-tip (CORE-13/CORE-4), write cuts (P2-12 / P2-13 memo with own-spend fold / P3-8 + >2-min predicted-charge fallback), live-PG schema-gate tests, release hygiene (stamped docs, runtime-only lock, enforced 3.14.10 gate floor); 6 implementers + Lead + 2 CV waves (0 P1 / 0 P2 open); 6186 passed (re-verified on the released 4.11.1 tree); released as 4.11.1 and deployed to G2 (2/2 Ready) |

The original v1.5.1-era consolidated pair (`AUDIT.md` + `REMEDIATION.md`,
2026-09-28 / 2026-10-03) is archived at
[../history/audits-2026-09/](../history/audits-2026-09/) — it holds the only record
of the committed-token incident response.

Method note: every wave is read-only auditors on disjoint zones, then
direction-matched cross-validation of the fixes; see `CHANGELOG.md` for the
release each wave shipped in.