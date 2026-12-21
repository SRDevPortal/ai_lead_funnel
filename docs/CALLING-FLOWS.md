# Frappe and Livkit Calling Flows

## Deployment boundary

The app sends webhook requests to the published company workflow. It does not place calls itself. Use only one outbound route at a time. The legacy coordinator is retained for existing installations. Never run its original dial request and the Calling Flow for the same attempt.

**Activation prerequisite for Livkit 0.3.9.** Its default dispatcher checks for an explicit blocked result and can continue after an unavailable Before Call step. Its agent HTTP nodes treat a POST as a write that requires confirmation. A trusted server-side dispatcher must perform the permission check below immediately before each outbound carrier call. A generic Before Call POST node alone is insufficient. Keep the funnel paused until a controlled test proves that a timeout, malformed reply, incorrect tenant, changed pipeline, opt-out and explicit denial prevent any dial. Keep browser transfers disabled until inbound and outbound tests prove that the chosen Vobiz browser can take the call directly.

## 1. Configure Frappe

Open **AI Funnel Settings** as a System Manager. Keep Emergency pause and the pilot restriction enabled during setup. Set the company key to the exact Livkit tenant slug. Configure the business numbers, sales pipelines, intake channels, callback permission and service accounts. These are deployment choices. Do not embed them in a prompt.

| Setting | Purpose |
| --- | --- |
| Outbound delivery | Choose Calling Flow. Existing coordinator users may finish migration on Legacy coordinator. |
| Calling Flow live webhook | Paste the generated public HTTPS /api/company-workflows/{company}/{workflow}/live URL. Only port 443 is allowed. Private addresses, query strings and redirects are rejected. |
| Calling Flow bearer token | Workflow credential without the Bearer prefix. Frappe sends it in the Authorization header. |
| Signed event secret | A unique secret of at least 32 characters for the trusted callback signer. |
| Before Call verification key | Optional separate URL-safe key of at least 32 characters for the server-side preflight endpoint. Leave blank if using signed preflight events. |
| Dispatcher confirmation | Enable only after validating mandatory approval on the actual route. |
| Eligible agent pool | Select a New Assignement System Rule. Include eligible teams or users for the selected pipelines. |
| Browser transfer | Keep disabled until the carrier test passes. The reservation must outlast ringing. |

Use separate credentials for the three purposes. Rotate them with the paths paused and drained. **Check readiness** validates saved configuration without contacting Livkit or Vobiz. Failed authentication pauses delivery. Rate limits and definite pre-send failures receive bounded retries. A timeout after submission is uncertain and must not trigger a second dial.

### Multiple business numbers

After backing up and draining calls, migrate the Frappe site and restart its workers with the matching Livkit release. Installation keeps existing settings. A System Manager can configure **Approved phone routes** on the settings form. A blank table retains the single-number route. Once populated, the table is the complete list of allowed routes for this Livkit company. Changing it never redirects an already authorized attempt.

| Direction | Business DID | LiveKit trunk ID | Sales pipeline | Sales pool |
| --- | --- | --- | --- | --- |
| Inbound | +12025550124 | ST_in_example | Kidney | Default pool if blank |
| Inbound | +12025550125 | ST_in_example | Liver | Liver team |
| Outbound | +12025550124 | ST_out_example | Kidney | Default pool if blank |
| Outbound | +12025550125 | ST_out_example | Liver | Liver team |

Use actual LiveKit trunk IDs from Telephony. One inbound DID and trunk pair identifies one new-lead pipeline. Inbound rows also accept patient calls when care is enabled. The patient's department determines the care team independently of the new-lead pipeline. A sales-only site with approved routes can return a new enquiry after a negative patient lookup, without clinical access. Existing or uncertain patient matches remain excluded. Outbound rows can share a pipeline. Configure each eligible outbound choice in the live Calling Flow and include its exact trunk at Before Dial.

## 2. Start the workflow

Frappe sends an HTTP POST with JSON, a bearer credential and an Idempotency-Key equal to event_id. This fictional example shows the sales request.

~~~json
{
  "event_id": "example-attempt-1",
  "attempt_id": "example-attempt-1",
  "lead_id": "example-lead",
  "company": "example",
  "customer_type": "new_lead",
  "source": "WhatsApp",
  "number": "+12025550123",
  "name": "Example customer",
  "language": "Hindi",
  "sr_lead_pipeline": "Kidney",
  "summary": "Requested a callback about treatment.",
  "level": 1,
  "consent_to_call": true
}
~~~

Configure Webhook, conditional routing and Start outbound call in the Livkit editor. Choose the approved department's agent revision, start stage, DID and trunk there. Pass the original attempt_id, lead_id, company and sr_lead_pipeline through to the dispatcher. Bind them to the actual outgoing number and DID. A missing route must stop the workflow. Keep summaries brief. Never send raw clinical records through a sales webhook.

- HTTP 202 with a recognized status and execution_id records the workflow only.
- HTTP 200 with status accepted or queued can return an execution_id, a real call_id or the nested call.request_id. Call IDs use the Livkit call_ prefix and a 32-character lowercase hex suffix. Execution IDs are 32 lowercase hex characters.
- An explicit blocked response without a call puts the lead on hold. Unknown submissions require reconciliation. Changing the route or pipeline never redirects a previously submitted attempt.

## 3. Authorize one call immediately before dialing

The trusted dispatcher sends a POST to /api/method/ai_lead_funnel.api.flow_preflight with the stored X-Funnel-Preflight-Key header and a JSON body. Use call details from the server, never model arguments.

~~~json
{
  "company": "example",
  "attempt_id": "example-attempt-1",
  "lead_id": "example-lead",
  "call_id": "call_11111111111111111111111111111111",
  "from_number": "+12025550124",
  "trunk": "ST_out_example",
  "number": "+12025550123",
  "sr_lead_pipeline": "Kidney"
}
~~~

Map `from_number` to `context.call.from_number` and `trunk` to `context.call.trunk_id`. A matching `did` can also identify the business number. For a routes table, Frappe requires the exact DID, trunk and pipeline at this step. It binds them once to the attempt. The execution_id is optional when the original HTTP reply is still pending. Alternatively sign this payload as an event with type preflight and a unique event_id. Frappe verifies current permission, identity, invoice, state, pipeline, route, day and window. Each attempt expires for dial authorization five minutes after it starts. Recheck permission every time, even for the same request.

Proceed only when the Frappe response has HTTP 200 and message.status equals ok and message.call_id, attempt_id, lead_id and sr_lead_pipeline match the request. Use the returned call_summary as data for this call. On any other result stop and report the pre-dial outcome. A reply received after cancellation cannot start another call. Once authorized, verify later cancellations with the carrier. The published workflow API has no general cancellation endpoint in the inspected release.

## 4. Report signed call events

Use POST /api/method/ai_lead_funnel.api.event with Content-Type application/json. X-Funnel-Timestamp is the current Unix timestamp in seconds. X-Funnel-Signature is lowercase hex HMAC-SHA256 over the ASCII timestamp, a dot and the exact raw request body, signed with the event secret. Use server time within five minutes. Do not log secrets, telephone numbers or request bodies.

Each event carries company, type and a unique event_id. For a sales call also include attempt_id and the bound call_id. Include the original execution_id when available. Preserve the body and event ID for delivery retries and generate a fresh timestamp and signature. A reply with message.status equal to retry means the workflow acknowledgement has not arrived. Retry delivery with a bounded delay. An event must never initiate a second dial.

| Event | Handling |
| --- | --- |
| flow_blocked | Definitive pre-authorization rejection. Supply the known execution or call ID. No attempt is counted. |
| dialed | Confirm the carrier actually received a dial for this call. |
| answered | Customer connected. Frappe records this attempt once. |
| reserve | Ask for one eligible human during a genuine conversation. Verify the lead before requesting the transfer. |
| transferring | Revalidate the reservation_id before issuing a direct transfer. |
| transferred, transfer_failed, transfer_unknown | Report the result with the same reservation_id. An uncertain outcome requires reconciliation. |
| provider_bound, human_ended | Link the verified human browser leg with reservation_id and provider_uuid. Keep the customer leg distinct. |
| callback | Include an agreed callback_at in the site's local time. |
| junk, opt_out | Supply the reason and brief evidence. An opt-out also blocks future sales calls. |
| ended | Include outcome and an optional short summary. Supported outcomes are connected, busy, rejected, no_answer, voicemail, technical and unknown. Confirm an actual dial via a prior event or dialed true. A technical failure requires dialed false and no previous evidence of a dial. |
| unknown | Keep uncertain work for reconciliation. Do not automatically redial. |

Use reliable event delivery. A queued webhook is not an attempt. The lead advances once for a confirmed dial outcome and at most once per local date. The first attempt can occur on receipt. Follow-ups use the configured window, promised callback priority and oldest due order. Stop for a sale, a linked invoice, junk, opt-out or human review. Never create level six.

## 5. Transfer, ownership and patient routing

The signed `inbound` event includes `did` and `trunk`. With Approved phone routes, signed sales events `answered`, `reserve` and `transferring` include the bound `did`, `trunk` and lowercase `direction` (`inbound` or `outbound`). All care events carry the same inbound DID, trunk, room, SIP call and number. For both `reserve` and `care_reserve`, Livkit sends `allowed_endpoint_hashes` containing 1 to 250 lowercase SHA-256 hex digests of exact UTF-8 browser SIP URIs for the selected route. Frappe filters the eligible pool before taking browser locks, then checks the locked mapping again. This keeps other teams and shared browser logins out of the reservation. The matching response carries `pipeline`, `endpoint`, `reservation_id` and `ring_seconds`. The new routing table requires the endpoint hashes. Older single-number callers can omit them while upgrading.

### Transfer authorization

Install AI Lead Funnel 0.5.0 and migrate the site before enabling automatic transfer on the matching published Livkit Human Transfer flow. Keep existing flows in confirmation mode during rollout. The trusted Livkit signer sends exactly one of these fields with the active reservation and the usual signed `care_transferring` envelope.

| Handoff policy | Signed field |
| --- | --- |
| Ask the caller | `"confirmed": true` |
| Automatically transfer after the announcement | `"authorization": "automatic"` |

Both forms recheck the same caller, care session, authorized browser and unexpired reservation. The browser call log records the basis as `ai_funnel_transfer_authorization`. The automatic field applies solely to care transfer initiation. It cannot authorize clinical actions or opt-outs. Ordinary sales transfer events remain unchanged.

To roll back, restore the confirmation flow and its agent binding, drain pending transfers, disable the optional disposition filter and only then revert the ERP release. Preserve existing logs and reservations during reconciliation.

The Browser Softphone currently checks that the incoming browser leg presents the business DID as caller ID. Confirm that behavior on each carrier route. If the carrier presents the customer's number instead, the browser rejects the call. A carrier acknowledgement alone never creates a human answer. A patient handoff without a matching SDK answer waits for local reconciliation and moves to Unknown if evidence remains missing. An ambiguous result must be reconciled before any new transfer.

A CRM Lead requires an exact, nonblank match between sr_lead_pipeline and the Vobiz User Mapping pipeline. The previous agent is preferred only while eligible. Reservation and ringing preserve the owner. A successful transfer notice must also match an authenticated browser answer or independently verified provider evidence for the same reserved user, call and endpoint. The app rechecks lead eligibility and updates lead_owner through the assignment service. A late browser event may take one repair cycle. Failed ownership updates appear under Needs attention.

For direct incoming telephone calls, resolve the caller before choosing the voice agent. A trusted care coordinator sends the signed care_route event for the authorized inbound route. A verified existing patient receives customer_type existing_patient and sr_medical_department. Keep that session in care mode, including family enquiries. An uncertain match stays neutral. Only a verified sales enquiry may proceed through signed inbound lead handling. A successful sales response contains customer_type new_lead and sr_lead_pipeline. Both routes can select the same department agent with different approved context. Clinical questions and repeat requests remain subject to care permissions, approved prescriptions, spoken consent and clinician review.
