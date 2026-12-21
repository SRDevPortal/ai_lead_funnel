// Run against the two installed Frappe v15 console implementations without a site or a telephone.
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const hook = fs.readFileSync(path.join(__dirname, "../ai_lead_funnel/public/js/transfer_disposition.js"), "utf8");
const decision = "ai_lead_funnel.disposition.skip_unanswered";
const settled = () => new Promise(resolve => setImmediate(resolve));

class Request extends Promise {
    always(fn) { return this.finally(fn); }
}

function fixture(source, result, {ndr = false, call = {}} = {}) {
    const log = {name: "fixture", direction: "Incoming", status: "Cancelled",
        reference_doctype: "Patient", reference_name: "record", ...call};
    const seen = {requests: [], dialogs: 0, timers: 0, ndr: 0};
    const page = {};
    class Dialog {
        constructor() { this.$wrapper = {on() {}, find() { return {}; }}; }
        get_close_btn() { return {hide() {}}; }
        show() { seen.dialogs++; }
    }
    const frappe = {
        pages: {"vobiz-agent-console": page},
        ui: {make_app_page() {}, Dialog},
        utils: {escape_html: x => x},
        call(request) {
            const method = request.method || request;
            seen.requests.push(method);
            if (method === decision) {
                assert.equal(request.args.call_log, log.name);
                if (result instanceof Error) return Request.reject(result);
                return Request.resolve({message: result});
            }
            if (method.endsWith(".get_context")) return Request.resolve({message: {ndr}});
            if (method.endsWith(".get_reference_context")) return Request.resolve({message: {}});
            if (method.endsWith(".get_call_status")) return Request.resolve({message: log});
            throw Error("Unexpected RPC " + method);
        },
    };
    const context = vm.createContext({
        frappe, document: {addEventListener() {}}, __: value => value, $: () => ({find: () => ({hide() {}, css() {}})}),
        setTimeout: fn => queueMicrotask(fn),
        setInterval() { seen.timers++; },
    });
    // Leave the native entry point, NDR check, queue, status refresh, and
    // dialog creation in place. Skip the device/login constructor.
    vm.runInContext(source + "\n" + hook + "\n" + hook, context);
    vm.runInContext("const proto = VobizAgentConsole.prototype; VobizAgentConsole = function() { return Object.create(proto); };", context);
    const wrapper = {};
    page.on_page_load(wrapper);
    const agent = wrapper.vobiz_agent_console;
    agent.state = {patient_followup_status_options: ["Open", "Agent Not Available"]};
    agent.render_dispositions = () => {};
    agent.is_patient_queue = () => false;
    agent.show_ndr_outcome = () => seen.ndr++;
    return {agent, log, seen, checks: () => seen.requests.filter(x => x === decision).length};
}

for (const app of ["vobiz_click_to_call", "vobiz_system_call"]) {
    const source = fs.readFileSync(path.join(__dirname, "../..", app, app, app,
        "page/vobiz_agent_console/vobiz_agent_console.js"), "utf8");

    for (const reference_doctype of ["Patient", "CRM Lead"]) {
        test(app + " suppresses unanswered " + reference_doctype + " without a dialog or autosave", async () => {
            const {agent, log, seen, checks} = fixture(source, true, {call: {reference_doctype}});
            agent.maybe_prompt_workdesk_disposition(log);
            agent.maybe_prompt_workdesk_disposition(log);
            await settled();
            assert.equal(checks(), 1);
            assert.equal(seen.dialogs, 0);
            assert.equal(seen.timers, 0);
            assert.ok(!agent.saved_disposition_calls?.has(log.name));
            assert.ok(!agent.state.active_disposition_call_log);
            assert.ok(!seen.requests.some(x => x.includes("save_disposition")));
        });
    }

    test(app + " preserves the standard dialog on disabled, answered, malformed and failed decisions", async () => {
        for (const result of [false, null, "true", new Error("offline")]) {
            const {agent, log, seen, checks} = fixture(source, result);
            agent.maybe_prompt_workdesk_disposition(log);
            await settled();
            assert.equal(checks(), 1);
            assert.equal(seen.dialogs, 1);
            assert.equal(seen.timers, 1);
            assert.equal(agent.state.active_disposition_call_log, log.name);
        }
    });

    test(app + " leaves outbound, answered, NDR and auto dial paths alone", async () => {
        for (const call of [{direction: "Outgoing"}, {answer_time: "answered"}]) {
            const {agent, log, seen, checks} = fixture(source, true, {call});
            agent.maybe_prompt_workdesk_disposition(log);
            await settled();
            assert.equal(checks(), 0);
            assert.equal(seen.dialogs, 1);
        }
        const {agent, log, seen, checks} = fixture(source, true, {ndr: true});
        agent.maybe_prompt_workdesk_disposition(log);
        await settled();
        assert.equal(checks(), 0);
        assert.equal(seen.ndr, 1);
        agent.state.auto_dial = {current: {call_log: log.name}};
        agent.open_post_call_disposition_dialog(log, {}, null, {ndr_checked: true});
        await settled();
        assert.equal(checks(), 0);
    });

    test(app + " only cleans the skipped call and runs its continuation once", async () => {
        const {agent, log, checks} = fixture(source, true);
        agent.pending_post_call_dispositions = new Map([[log.name, {}], ["other", {}]]);
        agent.completed_call_contexts = new Map([[log.name, {}], ["other", {}]]);
        agent.disposition_opening_call = log.name;
        agent.state.active_disposition_call_log = "other";
        let done = 0, synced = 0;
        agent.sync_post_call_disposition = () => synced++;
        const show = () => agent.open_post_call_disposition_dialog(log, {}, () => done++, {ndr_checked: true});
        await Promise.all([show(), show()]);
        assert.equal(checks(), 1);
        assert.equal(done, 1);
        assert.equal(synced, 1);
        assert.equal(agent.disposition_opening_call, null);
        assert.equal(agent.state.active_disposition_call_log, "other");
        assert.deepEqual([...agent.pending_post_call_dispositions.keys()], ["other"]);
        assert.deepEqual([...agent.completed_call_contexts.keys()], ["other"]);
    });
}
