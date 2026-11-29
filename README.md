# AnnaSetu

AnnaSetu coordinates food rescue from a donor report to recipient-confirmed delivery. A donor, rider, recipient and operator share one workflow identity. The signal extractor proposes fields, the supervisor owns state transitions, and a deterministic policy decides which proposals can be reserved. A versioned transaction commits assignments. A background worker sends offers and handles expiry.

## Live demo

[Open AnnaSetu v2](https://annasetuv2.onrender.com/)

### Rider-failure walkthrough

[![AnnaSetu walkthrough preview showing a rescue awaiting recipient confirmation](docs/demo/rider-failure-preview.png)](docs/demo/rider-failure.mp4)

[Watch or download the walkthrough (MP4)](docs/demo/rider-failure.mp4)

A rider fails before pickup on a simulated 45-meal rescue. The decision history shows the Recovery agent selecting a replacement within the original deadlines. The simulated rider advances automatically, and the total stays at zero until the recipient confirms receipt.

To try it yourself, leave **Simulate rider actions automatically** enabled and choose **Guided simulations → Rider failure**. When the rescue shows **Awaiting recipient confirmation**, click **Confirm receipt**.

## Start the complete demo

Use Python 3.12 and Node 22 or newer. From the extracted project root:

```sh
python -m venv .venv
# Activate with source .venv/bin/activate on Linux/macOS or .venv\Scripts\Activate.ps1 on PowerShell.
python -m pip install -r backend/requirements.txt
npm --prefix frontend run build
python -m uvicorn backend.main:app --port 8000
```

Open http://127.0.0.1:8000. The downloadable release includes a built frontend. An ordinary demo uses SQLite in var/rescues.sqlite3 and needs no AWS credentials. Sessions are private per browser tab. Each guided scenario opens a fresh sandbox, and “Return to intake workspace” restores your reports. Synthetic evidence is labeled by simulation mode. Meal counters start at zero.

Try a report of “45 vegetarian meals ready, pickup within 60 minutes”. Follow the accepted offer through pickup, transit and receipt. The missing-details scenario can resume on the same workflow. A report of 90 meals can exercise whole-batch capacity failure and a 70/20 split across the two demo recipients.

## Operational architecture

| Component | Responsibility |
| --- | --- |
| backend/rescue/signal.py | Bounded field extraction with explicit missing values. Optional read-only Bedrock Converse extraction. The deterministic fallback keeps intake available. |
| backend/rescue/workflow.py and tools/safety_tools.py | Eligibility, policy reasons, both route legs, deadlines, attempt lineage, custody and recipient capacity. |
| backend/rescue/split.py | Operator-requested all-or-nothing reservations for two or three separately tracked loads. Children share the original deadlines and surplus identity. |
| backend/rescue/store.py | SQLite WAL locally. In AWS, item-version conditions and TransactWriteItems commit the resource changes, event history, outbox and command receipt together. JSON payloads preserve fractional coordinates. Query prefixes are paginated. |
| backend/rescue/routing.py | Optional OSRM-compatible road matrix with quote validity, coordinates and handling allowances. Operators can supply route quotes during evidence review. |
| backend/rescue/worker.py | Durable offer queue, 45-second leases, bounded retries, dead dispatch state, offer expiry, custody holds and operator retry. Run continuously in the ASGI lifespan. |
| backend/main.py | Role-checked APIs, Cognito JWT verification, signed Meta webhook, participant onboarding, evidence, inventory, scoped inboxes and optional same-origin console hosting. |
| frontend | Dependency-free web console. PKCE sign-in, donor intake, role-specific actions, local-time deadlines, stale-data notices and per-rescue decision history. |
| infrastructure | AWS CDK staging stack, retained DynamoDB table and Cognito groups. See infrastructure/README.md. |
| experiments | Contention, browser acceptance, small-batch exact planning and chronological forecast evaluation. |

## Multi-agent execution

The supervisor coordinates an Intake agent, Planning agent and Recovery agent through the same rescue workflow. Intake extracts the donation draft. AnnaGuard filters candidate routes by availability, capacity and deadlines. Planning receives only eligible route metrics. If a rider fails before pickup, Recovery proposes a replacement against the original deadline. Neither proposal agent receives the donor's free text or can mutate records. The supervisor checks the proposal and commits the reservation transaction.

Decision history shows the intake, eligibility check, proposal and reservation. Proposal events label their execution as `model`, `rules`, or `fallback`. If no routes pass AnnaGuard, the supervisor skips the proposal call. A configured provider timeout, invalid response or out-of-list choice uses deterministic ranking.

### Run with Ollama

Start Ollama and pull a model on the machine that runs the FastAPI backend, then set `OLLAMA_MODEL` to its tag. The existing `OLLAMA_BASE_URL` defaults to `http://127.0.0.1:11434`. Intake, Planning, Recovery and the Supervisor’s demo split decision can use that model. Intake only calls it when the deterministic extractor leaves fields unresolved. Test a free-text intake, the Normal rescue scenario, and the Rider failure scenario. The latter shows both Planning and Recovery events on the same workflow.

For hosted Planning, Recovery and the Supervisor’s demo split decision, configure `RESCUE_AGENT_MODEL`, `RESCUE_AGENT_BASE_URL` (the HTTPS OpenAI-compatible API base including any version path) and `RESCUE_AGENT_API_KEY` as backend environment variables. This provider must support JSON object output. Intake uses its existing Ollama adapter or operational Bedrock adapter. Without provider configuration the demo runs the same workflow with rules. The health of a configured provider is visible per proposal in decision history.

## State and inventory guarantees

- A donor message has a stable idempotency key. A changed payload under the same key gets a conflict. Identical committed commands return their recorded outcome.
- An assignment owns a rider and recipient capacity. Cancellation before pickup releases both. Failure can create a replacement under the same rescue and the original absolute deadlines. A superseded plan cannot act on its replacement.
- A pickup timeout before custody releases the reservation. A failure or expiry after pickup creates a custody review. The operator records disposal or return with a reference. Confirmed delivery consumes recipient stock, releases the rider and increments confirmed meals once. An authorized inventory distribution command releases shelf capacity as the recipient distributes confirmed stock.
- Operational dispatch requires an evidence reference, absolute deadlines and an eligible route. A generic declaration of available food creates a review case. AnnaGuard checks operational constraints and the configured margin. A qualified pilot lead must define and validate the evidence checklist, handling allowances and category eligibility for local food handling.
- A worker can send more than once if a process dies after provider acceptance and before local acknowledgement. The signed HTTPS gateway receives a stable Idempotency-Key. Direct WhatsApp mode can repeat a notification under an ambiguous network response. All participant actions reference one current plan and use idempotent application commands.

## API use

Interactive API documentation is at /docs. Operational requests use a Cognito access token in the Authorization bearer header. Send Idempotency-Key on commands. Use the same key when retrying the same payload. Demo bearer tokens are returned by POST /api/demo/session only in demo mode.

| Task | Endpoint |
| --- | --- |
| Register/update pilot participant | PUT /api/participants/{vendor,rider,ngo}/{id} (substitute one kind) |
| Normalized donor report | POST /api/events/webhook/whatsapp |
| Meta verification or signed callback | GET or POST /api/provider/whatsapp |
| Operator snapshot or participant inbox | GET /api/network/ or /api/inbox |
| Inspect a rescue | GET /api/workflows/{id} |
| Supply missing quantity, category and pickup deadline | POST /api/workflows/{id}/clarify |
| Record evidence and evaluate quotes | POST /api/workflows/{id}/evidence |
| Reserve all parts of a split batch | POST /api/workflows/{id}/split |
| Accept, pick up, start transit, confirm receipt, cancel or report failure | POST /api/workflows/{id}/actions |
| Requeue a dead offer that is still valid | POST /api/plans/{id}/retry-dispatch |
| Record distribution of confirmed recipient stock | POST /api/recipients/{id}/distributed |

The recipient confirms receipt in operations mode. A donor can submit or clarify their own report. Riders see their assigned work. Operators can review, allocate and resolve custody exceptions. Participants sign in through the same console. Admins map the Cognito sub to the operational profile. The two historical judge aliases remain available in demo mode with authentication and a request key. Snapshot response shapes and authentication are version-two changes.

## External services

Set APP_MODE=operations for a real pilot. Configure RESCUE_STORE=dynamodb, DYNAMODB_TABLE_NAME and the standard AWS SDK region/role. Set COGNITO_ISSUER and COGNITO_CLIENT_ID. For hosted sign-in, set COGNITO_DOMAIN and CONSOLE_ORIGIN to the values registered with the PKCE client. See backend/.env.example. Export variables or pass an env file to the deployment. A configured Vercel build uses VITE_API_BASE=https://your-service.example/api and WEB_ORIGINS on the API includes the exact frontend origin.

The default dispatch driver posts a signed JSON offer to DISPATCH_URL. Verify the hex HMAC-SHA256 of the raw body using DISPATCH_SECRET and X-Rescue-Signature, deduplicate by Idempotency-Key, and return a success response only after durably accepting the offer. To use the direct Meta driver, set DISPATCH_DRIVER=whatsapp, WHATSAPP_PHONE_NUMBER_ID, WHATSAPP_ACCESS_TOKEN, WHATSAPP_GRAPH_VERSION and WHATSAPP_OFFER_TEMPLATE. Register the rider's WhatsApp number and approve a template accepting workflow ID, quantity, donor ID and recipient ID, in that order. Set WHATSAPP_LANGUAGE for its approved locale. Signed inbound donor text additionally uses WHATSAPP_APP_SECRET, WHATSAPP_VERIFY_TOKEN and a registered sender mapping. Provider acceptance and physical handoff are separate events.

ROUTING_URL selects an HTTPS OSRM-compatible routing deployment. Leave route fields blank during evidence review to request a fresh road matrix. Quote failure holds the rescue; manual, independently verified quotes are also supported. SIGNAL_MODEL_ID enables Bedrock for intake. Neither integration can override the deterministic reservation policy.

### Optional Ollama intake

Run Ollama where FastAPI can reach it, pull a model, and set `OLLAMA_MODEL` to the exact tag.
`OLLAMA_BASE_URL` defaults to `http://127.0.0.1:11434`. Set it to a reachable
Ollama service URL when the two run on different hosts. The Ollama endpoint
receives donor text for extraction. Configure access to suit that data.

The rules handle clear inputs first, including “34 full plate butter chicken, 60 minutes”.
Ollama can complete missing draft fields from free text using the intake JSON schema.
The workflow still asks for missing information. If the model fails, intake uses the rules.
A Render process cannot reach Ollama running at localhost on your laptop.

## Verification and release

```sh
python -m unittest discover -s tests -v
python -m experiments.contention
python -m experiments.planning
npm --prefix frontend test
```

For browser acceptance, build the frontend, install Playwright and its Chromium runtime, then run python experiments/browser.py. Set CHROMIUM_BIN to an existing Chromium executable if needed. The test starts the API on a free loopback port against a temporary SQLite database. GitHub Actions also includes DynamoDB Local, Docker, CDK tests and synthesis. The delivered verification results and outstanding staging work are in VALIDATION.md.

For an existing deployment, keep the v1 table intact. Run python -m backend.rescue.legacy OLD_TABLE to obtain a read-only reconciliation inventory. Migrate confirmed participants through the onboarding endpoint. Reconcile open assignments with the operator, including original deadlines and physical custody, before transferring responsibility. Historical exports remain separately identifiable. V1 fixtures must never count as confirmed pilot deliveries.

### Autonomous execution

In demo mode, leave **Simulate rider actions automatically** selected and submit a report. A backend worker reads durable work records and advances the assigned demo rider through acceptance, pickup and transit. At **Awaiting recipient confirmation**, click **Confirm receipt** to act as the assigned recipient. The workflow records delivery only after that action. Each transition passes through the same custody and deadline checks as a manual action. The worker takes one step per scan and survives browser closure. Restart recovery requires the same database. Uncheck the box to explore each transition manually.

Try **Guided simulations → Rider failure** with automation enabled. Read the decision history in chronological order from the bottom. Look for the original Planning proposal, the failure, Recovery's replacement, and the recipient acknowledgement after you confirm receipt. The trace labels model calls, rule decisions and model fallbacks. A safety block or missing facts pauses execution. A verified rescue waiting solely on rider or recipient capacity is reconsidered when participant availability changes. Capacity monitoring runs in operations mode too.

In operations mode the dispatch worker sends the offer, authenticated participants report custody events, and the assigned recipient acknowledges delivery. Synthetic participant actions are restricted to private demo sessions. `GET /api/agents` describes the responsibilities active in each mode.

Try **Batch exceeds rider capacity** to observe the Supervisor's tool choice. A verified 90-meal batch initially exceeds either rider's capacity. When two loads can fit, the Supervisor can ask Planning to reserve both or wait for a change. Its decision uses the configured planning provider. With rules it attempts the split. A failed split rolls back both reservations, and the original batch retains its deadlines. Open each child load and confirm its receipt separately. The original batch reaches delivered after both receipts. In operations mode splitting requires operator authorization.
