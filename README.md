# AI Lead Funnel for Frappe v15

This Frappe v15 app qualifies WhatsApp and telephone enquiries, schedules up to five sales attempts on distinct dates, and routes recognized patients to care. Open **AI Lead Funnel Operations** as a System Manager. The dashboard refreshes on demand. New installations are disabled, paused, in observation mode and restricted to approved pilot numbers.

**Deployment boundary.** This repository contains the Frappe app. The separate Livkit application runs the Calling Flow and the actual phone session. Configure [Calling Flows and signed callbacks](docs/CALLING-FLOWS.md) before activating the funnel. A successful HTTP response alone cannot establish that a human answered. No browser transfers or carrier calls are enabled by installing this app.

## Data and dependencies

| DocType | Purpose |
| --- | --- |
| AI Funnel Settings | Scoped channels, consent, timing, carrier limits, credentials, pilot gates and pause |
| AI Funnel Route | An approved business number, direction, LiveKit trunk, sales pipeline and optional agent pool in AI Funnel Settings |
| AI Lead Funnel | One record per CRM lead, current state, next date, screening evidence and prior human |
| AI Lead Attempt | One dated call record shared by AI and the human, with a unique customer and date key |
| AI Agent Reservation | An exclusive browser agent lock and a linked Vobiz call log |
| AI Funnel Event | Signed event deduplication, WhatsApp work, pending cancellations and manager audit |

The app uses CRM, ERPNext, WA Chat Hub, clinic invoice links, CRM deduplication, New Assignement System and Vobiz services. Patient lookup requires a compatible Healthcare installation and the clinic's Patient indexes. Care features also require the Patient Encounter workflow. The sales queue excludes recognized and ambiguous patient matches even when automated care is off. Confirm local metadata includes the CRM pipeline, platform, lead suppression, patient encounter and invoice fields used in this site. A new inbound lead uses CRM's configured status default. The app handles the missing optional CRM Rolling Response Time controller only for a defaulted new phone lead with no children. A full site metadata repair lies outside this app.

## Installation

From the bench directory, install the required apps and the clinic-specific fields first. Set SITE to the intended Frappe site name. On an existing installation, drain active calls and care sessions, back up the bench, update the app checkout to the approved revision and run only the migration and cache steps.

~~~sh
bench get-app --branch develop https://github.com/SRDevPortal/ai_lead_funnel.git
bench --site "$SITE" install-app ai_lead_funnel
bench --site "$SITE" migrate
bench --site "$SITE" clear-cache
~~~

Restart the affected web and worker processes through the site's normal service manager. Existing coordinator installations keep their selected route. A new site uses Calling Flow by default. Switch routes only after draining existing calls. Previous patient sessions should close before upgrade because department verification now covers the full session.

## Vobiz Transfer API for incoming calls

Version 0.6.0 adds **AI Funnel Settings → Direct browser transfers → Inbound transfer method**. Existing installations keep **SIP REFER**. To use the API, select **Vobiz Transfer API** here and on the matching inbound Livkit Human Transfer flow. This setting applies to every enabled inbound route on this site. Outbound routing is unchanged. For upgrade, testing and rollback, follow the [operator steps](docs/CALLING-FLOWS.md#vobiz-transfer-api).

## Inbound transfers only

For a Frappe site dedicated to one company, select **Inbound transfers only** under **AI Funnel Settings → Calling mode**. This mode uses the signed Livkit workspace and this site's patient records. It does not require an ERP Company lookup, care service account, reviewer, earlier encounter or outbound dispatcher. Shared sites should keep their existing calling mode with company-scoped care.

1. Keep **Emergency pause** on while configuring. Enter the Livkit workspace key and signed event secret. Keep the pilot list limited to the approved callers.
2. Enter the business number and inbound LiveKit trunk once. Leave the CRM pipeline empty for existing patients only. To also route new leads, choose the pipeline, lead platform, CRM creator and eligible pool. For several numbers, configure the inbound rows in **Approved phone routes** instead. Each row supplies its own sales pipeline.
3. Enable direct browser transfers. The receiving browser user needs Patient read access, a matching department, follow-up assignment, exact mapping pipeline, and an available registered browser in the Patient queue. Set the same browser destination in the published Livkit Human Transfer flow. Keep the phone number bound to the agent revision using that flow.
4. Save and run **Check readiness**. After approval, enable the funnel and turn off **Observe only** and **Emergency pause**. Verify a controlled call separately. Check the carrier result, human answer, AI exit and two-way audio.

Only a unique active patient can enter the patient transfer path. A shared or uncertain match cannot become a new lead. The app does not send follow-up calls, WhatsApp notices or clinical responses in this mode. Existing opt-outs and reservation cleanup still work. Incoming CRM calls finish on hold with no next attempt.

To roll back, pause, settle ongoing calls and review outstanding queued work before restoring the previous calling mode. The original outbound and clinical settings are retained. Restore the prior mode before reverting code or metadata.

## Browser transfer disposition

In **AI Funnel Settings → Direct browser transfers**, enable **Show disposition only for answered AI transfers** to suppress the Vobiz disposition popup when an AI reservation ends before a browser answer. The checkbox defaults to off. It applies to both patient care and sales. Livkit controls automatic transfer separately through the [signed handoff policy](docs/CALLING-FLOWS.md#5-transfer-ownership-and-patient-routing).

After migration and cache clearing, reload Desk in the receiving browser. AI Lead Funnel uses Frappe's `page_js` hook on the Vobiz Agent Console. A candidate incoming Patient or CRM Lead popup makes one local read-only check after the console checks delivery problems (NDR). No polling runs. The check uses the current site setting, the signed-in agent's own terminal call log and the AI reservation marker. A browser SDK answer, answer timestamp or billable conversation keeps the native popup. Other calls, unrecognized records and lookup errors keep Vobiz's usual behavior.

Disabling the checkbox restores normal handling at the next prompt. The setting does not change an open dialog, release a live call, save a disposition or erase call history. Vobiz still controls agent availability. Rerun the console compatibility tests when either Vobiz app changes.

## Scheduling

The Frappe scheduler runs a one-minute repair hook. For precise WhatsApp timing, run one timer for the site from its sites directory or adapt [the user service](ops/ai-lead-funnel@.service) to the bench path. Do not run two timers on one site. The file assumes the bench lives under the operator's home directory.

~~~sh
cd sites
../env/bin/python -B -m ai_lead_funnel.timer "$SITE"
~~~

The timer sleeps between local checks, 15 seconds while disabled or paused and one second when active. It runs repair approximately once per minute. Dispatch claims use a site Redis lock, a per-second counter, per-record locks and a unique number/date key. Repair can recover interrupted local work. Uncertain sends or transfers go to a manager. None of these checks needs an outbound HTTP health loop.

## Before enabling an isolated cohort

**Test numbers** are checked at live intake, before an outbound request, during final dial admission and before reservation or transfer. The pilot restriction defaults to on. Keep it on for the internal trial, and enter authorised numbers in full international format, one per line. An empty list blocks all live intake and dials by this app. A person removed from the list can still opt out. The check is local to the funnel. The upstream voice route and Hub can independently accept incoming traffic, so isolate the pilot DID and WhatsApp account as well.

**Phone lead creation** requires both role and record permissions. Use an account with Sales User and Team Leader roles, an active team led by the account and an explicit User Permission on the selected SR Lead Pipeline. Roles alone failed the clinic's record check. The readiness button checks an unassigned record in that pipeline without saving one. Use an approved account with the proper scope.

- Use dedicated existing SR Lead Pipeline names, one per line, and separate WhatsApp channel accounts. Direct calling also needs the inbound pipeline, SR Lead Platform and approved E.164 business DID. Choose a dedicated enabled service account for new phone leads with CRM Lead create rights and clinic permission to set mobile, pipeline and platform during insert. Guest and Administrator cannot be selected. No account or role is added automatically. Keep the default 60-second silence interval, 10 AM–8 PM IST follow-up window and five attempts unless an authorised manager decides otherwise.
- Set callback permissions for the eligible cohort. A source without permission cannot automatically place subsequent calls. The WhatsApp flow also accepts a validated explicit request. A direct inbound call itself does not require callback permission.
- Confirm WA Hub limited automatic replies and batching, the configured AI provider and final call notice. Disable overlapping legacy automatic calls for the selected channels. Confirm automatic assignment, default owners, manual dial lists and independent queues exclude managed leads. Use an isolated pool with relevant team and pipeline criteria. Do not disable unrelated rules globally.
- Select the published **Calling Flow** or the **Legacy coordinator**. Configure company, routing and credentials in **AI Funnel Settings**. Follow the [integration contract](docs/CALLING-FLOWS.md).
- For multiple numbers, use **AI Funnel Settings → Approved phone routes** with Calling Flow delivery. Each row identifies a business DID, direction, LiveKit trunk ID, sales pipeline and optional sales pool. The first row replaces the single-number settings for routing. Include all approved inbound and outbound routes. Keep the table empty for the existing single-number configuration.
- Select a default eligible pool or choose a sales pool per phone route. Each browser user needs an individual SIP login. Sales reservations require the exact CRM Lead `sr_lead_pipeline` in Vobiz User Mapping `pipeline`. Patient care uses the exact Patient `sr_medical_department` in that field plus existing patient and follow-up mapping rules. No lead ownership changes for patient calls.
- **Voice activity** separates reported transfers from confirmed human connections with completed assignment. Check the dashboard's **Needs attention** list and **AI Agent Reservation** for ownership that needs verification. A delayed browser answer can take a repair cycle to appear. A review task after the last attempt goes to the last eligible connected human, current owner or configured review user, with Administrator as the final fallback.
- Click **Check readiness** on the saved settings form or run `bench --site "$SITE" execute ai_lead_funnel.install.readiness` to see unresolved local requirements. The check does not test the network or prove carrier support. Use the saved company configuration when reviewing the existing live controls. Keep browser transfer disabled until internal evidence proves the registered route and continued conversation on failure.
- In shadow mode the app records prospective WhatsApp decisions. The existing Hub may still reply and classification may use its model provider. Shadow records are never automatically promoted to live. Start live enrolment on fresh, isolated leads.

## Intervention and rollback

Use Pause to block fresh work while settling active calls. Disable stops new intake. The final admission gate rejects new submissions during either condition. Review already queued carrier jobs and pending cancellations separately. An unused browser reservation can expire. Once transfer has started, a timeout cannot establish that the browser is idle.

A System Manager can pause one active lead or reconcile a verified outcome from its funnel form or dashboard. Record a carrier reference without customer details. Never mark a technical failure unless no customer dial occurred. Verify both legs ended before reconciling an uncertain transfer. A completed fifth attempt creates a review task. A later sale or invoice closes the outstanding review. Do not clear suppression or issue a sixth automated call.

For an authorised browser transfer, a local SDK hangup supplies a candidate browser identifier. The app can request its authenticated Vobiz CDR once after a settling delay. It checks the exact browser SIP destination, business number, UUID, transfer time, answer and end. An inconclusive record stays pending for verified reconciliation. The SIP identifier on the customer leg cannot release a human agent. The browser model and CDR fields still need an internal carrier test.

For rollback, pause ERP first, drain the isolated queue, reconcile active reservations and preserve both state stores. Stop only the affected site timer if needed. Leave the installed app disabled to retain evidence. The base ERP and voice services continue independently. Uninstalling DocTypes would remove audit data and is not part of this rollback.

## Verification

From the app checkout, run the offline suite with the bench interpreter. The Node.js tests load the two sibling Vobiz apps and exercise their actual console methods with simulated browser controls and responses.

~~~sh
../../env/bin/python -B -m unittest discover -s tests
node --test tests/transfer_disposition.test.js
~~~

A disabled, paused development site named localhost can also run the following transaction test from the bench directory. It creates synthetic rows and rolls back. The test uses an intercepted transport and does not dial a number.

~~~sh
bench --site localhost execute ai_lead_funnel.verify.run
~~~

Use an authorized test number and a registered browser agent for separate carrier validation. The offline suite cannot verify a real SIP transfer. Back up production data before any deployment. If a rollback is needed, pause intake, reconcile calls, restore the prior app revision and restore matching database metadata from the protected backup. Keep call evidence and opt-outs intact.
