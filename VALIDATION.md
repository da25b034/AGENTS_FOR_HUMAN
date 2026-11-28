# AnnaSetu v2 verification

The release was built from the uploaded repository snapshot. These results are from isolated local executions. No registration, migration, dispatch, or deployment was performed against the live project.

| Check | Observed result |
| --- | --- |
| Python suite | 35 passed, one skipped. The skipped test explicitly requires DynamoDB Local. SQLite transaction rollback, two concurrent intake patterns, custody handling, deadline preservation, split reservation rollback, recipient-only confirmation, role claims, webhook replay and dispatch retry are covered. |
| Four-width console exercise | A local Chromium-based Qt WebEngine loaded the built frontend from the running FastAPI server. At 320, 390, 768 and 1440 CSS pixels, it submitted a donor report, accepted and completed a rescue, ran all four guided scenarios, cancelled a blocked rescue, and restored the original session with the delivered total intact. No horizontal viewport overflow was observed in the checked state. The repository includes a Playwright equivalent for CI. |
| Contention run | 240 independent reports in ten rounds with 12 client threads, 24 reports per round. Each round had one recipient able to accept exactly one of the 45-meal batches. Exactly ten reservations committed across the ten rounds. One local run measured 24.0 ms median and 57.3 ms p95 command latency. This measures the SQLite command path, including local persistence, and excludes provider latency. |
| Shadow planner | For 200 fixed-seed synthetic batches (1,200 offers), arrival-order greedy matched 21,565 meals and the exact small-batch solver matched 26,805. The exact method improved meal count in 165 batches. This is a 24.3% increase in modeled allocations; field delivery, safety outcomes and benefit under real arrival times were not measured. |
| Release build | Frontend syntax check and dependency-free build succeeded. The archive includes source, built frontend, regression suite, experiment scripts, CI configuration and infrastructure source. |

## What requires staging

1. Run the included DynamoDB Local integration case and load-test the managed table under concurrent workers. Verify recovery and retry behavior during process termination and gateway acknowledgement loss.
2. Run Docker build, CDK compilation, stack synthesis and a deployment to a staging account. Verify the regional ECS Express networking prerequisites, runtime secret resolution, Cognito hosted callback and four real participant roles. The included CI workflow defines these build checks; no hosted CI run or AWS deployment was observed here.
3. Register an approved Meta template and test actual inbound and outbound messages, provider acknowledgement, delayed/duplicate callbacks and the recipient handoff. Use current account-specific Bedrock model access and route endpoints. Local provider and route contract tests used fixtures.
4. Validate the policy with the pilot operator, including eligibility, evidence provenance, absolute pickup and delivery limits, handling time, allergies, language ambiguity, return/disposal procedures, and contact consent. There is no field-validated food-safety certification in this release.
5. Establish alert recipients, dispatch backlog and deadline alarms, load budgets, retention rules, and a restore drill. Continuous custody and time-sensitive acceptance require a continuously running service. Demo sessions intentionally use synthetic evidence; never treat their metrics as pilot deliveries.
6. Exercise browser sign-in, token expiry, accessibility with assistive technology and real mobile devices. The local browser runs covered the demo flows; a manual accessibility conformance assessment and operational OAuth login are outstanding.
7. Run planning and forecasting replay against real timestamped, consented pilot data. The forecast tool compares historical baselines and refuses an undersized sample. The exact batch matcher is an offline experiment. Live allocation uses deterministic single-workflow ranking and operator-requested splits; the first feasible greedy partition can miss alternative simultaneous splits.
8. Reconcile historical v1 participant identities, deadlines, custody and inventory before enabling v2 writes. This is a new storage schema and API contract. The read-only inventory command is designed to help with this reconciliation.

## Reproduction

From the project root, run the commands in README.md. The contention and planning experiments use a temporary data store or generated inputs. Run browser acceptance only against the local sandbox it creates. Review infrastructure/README.md before staging.
