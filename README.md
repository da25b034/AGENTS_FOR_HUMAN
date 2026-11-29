# AnnaSetu
### A multi-agent system for time-critical food rescue

> **Project origin:** Good Neighbor Agents track, AWS Agents for Humans Hackathon

[Live demo](https://annasetuv2.onrender.com/) · [Watch the rider-failure walkthrough](docs/demo/rider-failure.mp4) · [GitHub Actions](https://github.com/da25b034/AGENTS_FOR_HUMAN/actions/workflows/verify.yml?query=branch%3Aannasetu-v2)

I built AnnaSetu to coordinate surplus food donations from a free-text donor report through recipient-confirmed delivery. My focus in v2 was the backend: how agents propose routes, how the system reserves shared capacity safely, and how it recovers when a rider drops out. I gave model-assisted agents bounded choices and put the authority to reserve capacity, enforce deadlines, and record delivery in the application.

- [The problem and users](#the-problem-and-users)
- [Guided demo](#guided-demo)
- [Technical architecture](#technical-architecture)
- [Agent workflow and decisions](#agent-workflow-and-decisions)
- [Workflow state and persistence](#workflow-state-and-persistence)
- [Running locally](#running-locally)
- [Deployment](#deployment)
- [Verification and limits](#verification-and-limits)

## The problem and users

A restaurant with 45 surplus meals has a limited window to identify a recipient, find a rider, and complete the handoff. A route can look feasible until another rescue reserves the same rider or fills the recipient’s remaining capacity. A rider dropping out creates a second problem: the replacement still has to work within the original deadlines.

| User | What I designed for them |
| --- | --- |
| **Donor** | Report food in natural language and supply missing quantity or pickup information when asked. |
| **Recipient / NGO** | Receive a compatible batch within available capacity and explicitly acknowledge the handoff. |
| **Rider** | Accept an offer, confirm pickup, start transit, or report a failure. |
| **Operator** | Review evidence and route estimates, manage participants, and resolve exceptions after pickup. |

## Guided demo

[![AnnaSetu waiting for recipient confirmation after a rider replacement](docs/demo/rider-failure-preview.png)](docs/demo/rider-failure.mp4)

I recorded this [24-second walkthrough](docs/demo/rider-failure.mp4) against a local v2 demo using rules-based proposals. It shows a pre-pickup failure, a replacement assignment, and the counter rising from **0 to 45 confirmed meals** after receipt confirmation.

Open the [live demo](https://annasetuv2.onrender.com/), leave **Simulate rider actions automatically** enabled, and choose a scenario under **Guided simulations**. Each scenario opens an isolated demo session. **Return to intake workspace** restores your tab’s original session.

| Scenario | What to watch |
| --- | --- |
| **Normal rescue** | The system assigns a rider and recipient. The simulated rider advances to transit. Click **Confirm receipt** when prompted. |
| **Rider failure** | The decision history shows Planning’s original assignment, the failure, and Recovery’s replacement. The original rescue ID and deadlines stay attached to the new plan. |
| **Batch exceeds rider capacity** | The Supervisor can try a two-load split or wait for capacity. Open each assigned load and confirm its receipt separately. |
| **Safety block** | The route exceeds the allowed window, so dispatch stays blocked. |
| **Missing details** | Add the requested information and continue the same rescue. |

For a free-text example, submit **“34 full plates of butter chicken, pickup within 60 minutes.”** Disable automatic rider actions to step through acceptance, pickup, and transit yourself.

## Technical architecture

| Layer | Implementation |
| --- | --- |
| Web console | Dependency-free JavaScript for report intake, guided simulations, participant actions, and decision history. The Docker image bundles the console with the API. |
| API and workflow | FastAPI receives commands and checks access. The Supervisor coordinates agent proposals, deterministic policy checks, and state transitions. |
| Model integration | Ollama can assist Intake, Planning, Recovery, and the Supervisor’s demo split decision. I also wired an OpenAI-compatible provider for route and split decisions and an optional Bedrock adapter for operational intake. |
| Persistence | A shared versioned Unit of Work over SQLite WAL and boto3/DynamoDB. Both adapters support scoped reads, prefix queries, and conditional commits. |
| Background execution | The worker handles simulated rider progression and capacity monitoring in demo mode. In operations it handles dispatch, retries, and expiry. |
| Infrastructure | Docker, GitHub Actions, and AWS CDK. The public demo runs on Render. The CDK stack defines separate AWS staging infrastructure. |

## Agent workflow and decisions

```mermaid
flowchart TD
    Report["Donor report or signed webhook"] --> Intake["Intake parses a structured draft"]
    Intake --> Details{"Required details present?"}
    Details -->|No| Clarify["Ask donor to clarify"] --> Details
    Details -->|Yes| Ready{"Deadlines current and evidence verified?"}
    Ready -->|No| Hold["Expire or request human review"]
    Ready -->|Yes| Guard["AnnaGuard checks candidate routes"]
    Guard --> Eligible{"Any eligible routes?"}
    Eligible -->|No| Block["Block unsafe routes or review capacity and quotes"]
    Eligible -->|Yes| Proposer["Planning or Recovery proposes a route"]
    Proposer --> Recheck{"Margin and quote still valid?"}
    Recheck -->|No| Review["Request human review"]
    Recheck -->|Yes| Commit["Commit rider and recipient reservation"]
    Commit --> Track["Track handoffs in the workflow"]
```

| Role | What I delegated | What the application enforces |
| --- | --- | --- |
| **Intake** | Extract servings, dietary category, and a pickup window. Rules parse clear input first, and Ollama can assist when details are unresolved. | Missing required quantity or pickup timing opens clarification. Operational dispatch also requires verified evidence and a delivery deadline. |
| **Planning** | Choose an initial rider–recipient pair from the eligible shortlist. | The shortlist contains eligible options only. The proposal must point to a supplied option. |
| **Recovery** | Choose a replacement after a pre-pickup failure, favoring quick pickup and deadline slack. | The old reservation is released, the failed rider is marked unavailable, and the replacement keeps the original deadlines. |
| **Supervisor** | Coordinate stages and, in demo mode, choose whether to attempt a feasible-sized split or wait for capacity. | The application owns state transitions. The demo can propose two loads. Operators can request two or three in operations. Every load must pass policy, and all reservations commit together or roll back. |
| **AnnaGuard** | Apply deterministic eligibility and time checks. | Rider availability and capacity, recipient capacity and dietary acceptance, verified evidence, fresh operational route estimates, and deadline margins determine eligibility. |

I compute slack for **both** legs. Pickup slack is time remaining until the pickup deadline minus the rider-to-donor estimate. Delivery slack is time remaining until the delivery deadline minus the combined pickup and delivery estimate. The smaller value controls dispatch. The current pilot policy requires at least ten minutes of slack. I recheck the selected route’s margin and quote freshness after the proposal, because a valid route can become stale while the model responds.

Decision history records the eligible candidate count, rejected criteria, the proposal source, and the reservation. Proposal labels mean:

| Label | Meaning |
| --- | --- |
| `model` | A configured provider returned a valid option. |
| `rules` | The workflow selected an option using deterministic ranking. |
| `fallback` | A configured provider failed or returned an invalid choice, so the workflow used deterministic ranking. |

## Workflow state and persistence

### Delivery and recovery

```mermaid
stateDiagram-v2
    [*] --> ASSIGNED: Reservation committed
    ASSIGNED --> ACCEPTED: Rider accepts
    ACCEPTED --> PICKED_UP: Rider confirms pickup
    PICKED_UP --> IN_TRANSIT: Rider starts transit
    IN_TRANSIT --> DELIVERED: Recipient confirms receipt
    ASSIGNED --> FAILED: Rider fails or offer expires
    ACCEPTED --> FAILED: Rider fails before pickup
    FAILED --> ASSIGNED: Recovery reserves a replacement
    FAILED --> HUMAN_REQUIRED: Attempt limit reached or capacity unavailable
    ASSIGNED --> EXPIRED: Deadline elapsed
    ACCEPTED --> EXPIRED: Deadline elapsed
    PICKED_UP --> CUSTODY_REVIEW: Failure or expiry
    IN_TRANSIT --> CUSTODY_REVIEW: Failure or expiry
```

The diagram shows the main transitions. A replacement is a new plan under the same rescue, and commands targeting a superseded plan are rejected. Automatic recovery allows up to three assignments. Recovery can also stop at expiry, a safety block, or human review. A stale route estimate can send an active pre-pickup rescue to review. In a split, each load has its own workflow and preserves the original deadlines. The parent reaches `DELIVERED` after all loads are confirmed. A batch with mixed final outcomes can be partially delivered.

In demo mode the worker can simulate the rider’s steps, then pauses for **Confirm receipt**. In operations mode the assigned recipient confirms delivery. A reservation alone does not change the delivered-meal total.

### Transaction boundary

```mermaid
sequenceDiagram
    participant C as API command
    participant U as Unit of Work
    participant D as SQLite or DynamoDB
    C->>U: Submit command and idempotency key
    U->>D: Read prior receipt and record versions
    alt Request already committed
        U-->>C: Return the recorded result
    else New request
        U->>D: Commit reservation, events, outbox and receipt
        alt Version conflict
            D-->>U: Reject the whole write set
            U->>D: Re-read and retry with bounded backoff
        else Commit succeeds
            D-->>U: Accept the complete write set
            U-->>C: Return the committed result
        end
    end
```

I use optimistic concurrency control so competing rescues cannot both commit against the same rider or recipient capacity version. DynamoDB uses conditional writes in `TransactWriteItems`. SQLite stores the same versioned records and commits them in one database transaction. A command receipt binds its idempotency key to the request payload. Replaying the same command returns its stored result, and reusing the key with a different payload returns a conflict.

I use the DynamoDB partition key (`PK`) to scope records to operations or a demo session. The sort key (`SK`) identifies the record and supports prefix lookups with cursor pagination.

| Sort key pattern | What I store or retrieve |
| --- | --- |
| `vendor/{id}`, `ngo/{id}`, `rider/{id}` | Participant profiles, eligibility, and reservable capacity. |
| `workflow/{id}`, `plan/{id}` | Rescue state, active plan, and linked assignment attempts. |
| `history/{workflow}/{timestamp}#...` | Chronological decisions and state changes for a rescue. |
| `inbox/{role}/{id}/{workflow}` | Work scoped to a participant’s role and identity. |
| `receipt/{hash}`, `pending/{plan}`, `send/{plan}` | Command replay results and the operational dispatch outbox. |

The operations worker claims dispatch work with a lease before sending it. I use a stable plan ID as the gateway idempotency key because a provider may receive a retry after sending a response the worker never received. The gateway must deduplicate those requests. Direct WhatsApp dispatch can repeat after an ambiguous provider response.

## Running locally

Use Python **3.12** and Node.js **22+**. From the repository root, run:

**PowerShell**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend/requirements.txt
npm --prefix frontend run build
$env:APP_MODE = "demo"
$env:RESCUE_STORE = "sqlite"
.\.venv\Scripts\python.exe -m uvicorn backend.main:app --port 8000
```

**macOS or Linux**

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r backend/requirements.txt
npm --prefix frontend run build
APP_MODE=demo RESCUE_STORE=sqlite .venv/bin/python -m uvicorn backend.main:app --port 8000
```

Open [localhost:8000](http://127.0.0.1:8000) or [interactive API docs](http://127.0.0.1:8000/docs). Demo mode uses `var/rescues.sqlite3` by default and runs without AWS credentials or Ollama. I use `/health` to check the service and `/ready` to verify access to the configured store.

### Optional model providers

| Provider | Setup |
| --- | --- |
| **Ollama** | Run it where FastAPI can reach it, pull a model, and set `OLLAMA_MODEL` to its tag. Set `OLLAMA_BASE_URL` if the endpoint differs from `http://127.0.0.1:11434`. Restart the API, run a scenario, and inspect the proposal labels. |
| **OpenAI-compatible API** | Set `RESCUE_AGENT_MODEL`, `RESCUE_AGENT_BASE_URL` (including the API version path), and `RESCUE_AGENT_API_KEY` on the backend. The provider must support JSON object responses. These settings serve Planning, Recovery, and the demo split decision. |
| **Amazon Bedrock** | Set `SIGNAL_MODEL_ID` and grant the runtime permission to invoke the selected model. I use this adapter for operational intake. |

A local Ollama endpoint on a laptop is reachable from a local API process. A hosted API needs an endpoint it can reach over the network. Keep provider keys in backend environment settings or a secret store.

### API entry points

| Task | Endpoint |
| --- | --- |
| Open a demo session | `POST /api/demo/session` |
| Submit a donor report | `POST /api/events/webhook/whatsapp` |
| Read the assigned work or inspect a rescue | `GET /api/inbox`, `GET /api/workflows/{id}` |
| Supply missing details or review evidence | `POST /api/workflows/{id}/clarify`, `POST /api/workflows/{id}/evidence` |
| Accept, pick up, start transit, report failure, or confirm receipt | `POST /api/workflows/{id}/actions` |

The demo session endpoint returns a bearer token. Operations mode uses Cognito access tokens and role-specific permissions. Send an `Idempotency-Key` with write commands and use the same key when retrying an identical request.

## Deployment

| Environment | How I configured it |
| --- | --- |
| **Public demo on Render** | The [Dockerfile](backend/Dockerfile) builds the console and serves it alongside the API and worker. The demo can be deployed with `APP_MODE=demo` and `RESCUE_STORE=sqlite`. |
| **AWS staging definition** | The [CDK stack](infrastructure/) defines ECS Fargate through ECS Express Mode, an ECR image asset, Cognito user groups, scoped IAM roles, and DynamoDB with point-in-time recovery, deletion protection, and TTL for demo records. It references a Secrets Manager secret for signing dispatch requests. |

The AWS stack is infrastructure I defined for staging. My public demo is hosted on Render. For Cognito onboarding, verified route estimates, dispatch prerequisites, and operational setup, see the [AWS staging guide](infrastructure/README.md) and [backend environment example](backend/.env.example).

## Verification and limits

| Check | What I verified |
| --- | --- |
| **Python regression suite** | 51 passed locally. The DynamoDB Local integration test was skipped in that run because it requires a separate service. The suite covers deadline-preserving reassignment, split rollback, custody review, and recipient-confirmed delivery. |
| **SQLite contention** | I submitted 240 competing requests across 10 independent rounds with 12 threads. Each round had capacity for one 45-meal rescue. Exactly one reservation committed per round and recipient capacity stayed consistent. |
| **DynamoDB Local** | A stale version rejected the entire write set. The integration test checks that an earlier item from the same transaction is never inserted. CI starts a separate DynamoDB Local service for this check. |
| **Browser and CI** | Playwright checks manual handoffs at 320, 390, 768, and 1440 pixels. It also checks that the automatic flow pauses for receipt and counts meals only after confirmation. [GitHub Actions run #11](https://github.com/da25b034/AGENTS_FOR_HUMAN/actions/runs/46284239125) passed the Python suite, browser checks, Docker build, CDK tests, and synthesis. |
| **Offline planner** | Across 200 fixed-seed synthetic batches, the exact small-batch solver matched 26,805 meals compared with 21,565 for arrival-order greedy, a 24.3% increase in modeled allocations. The solver improved meal count in 165 batches. Live assignment uses the eligible-route workflow described above. |

### Reproduce the checks

From the repository root, use the same Python environment as the local setup.

```bash
python -m unittest discover -s tests -v
python -m experiments.contention
python -m experiments.planning
npm --prefix frontend run build
python -m pip install playwright
python -m playwright install chromium
python experiments/browser.py
```

The contention and browser checks use isolated test stores. See the [verification workflow](.github/workflows/verify.yml) for DynamoDB Local and the full CI setup.

### Before an operational pilot

The live demo uses synthetic data and simulated rider actions. The allocation experiment measures modeled outcomes. I would validate the food-handling policy, evidence, and custody procedures with operators before real dispatch. Staging would also cover Cognito roles, signed provider callbacks and retry behavior, and concurrent load and backup restoration on managed DynamoDB. The [AWS staging guide](infrastructure/README.md) covers setup and v1 data reconciliation.

| Code | Responsibility |
| --- | --- |
| [`backend/main.py`](backend/main.py) | API, authentication, permissions, and worker startup. |
| [`backend/rescue/`](backend/rescue/) | Intake, agent proposals, workflow policy, worker, routing, and storage adapters. |
| [`backend/tools/safety_tools.py`](backend/tools/safety_tools.py) | Deterministic AnnaGuard policy. |
| [`frontend/`](frontend/) | Web console and build script. |
| [`tests/`](tests/) and [`experiments/`](experiments/) | Regression, integration, browser, and offline experiments. |
