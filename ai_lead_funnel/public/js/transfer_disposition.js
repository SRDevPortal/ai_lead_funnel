// Frappe appends page_js to either installed Vobiz console. Keep the native
// disconnect handler, call release, NDR checks and ordinary dialog intact.
;(() => {
    const page = frappe.pages["vobiz-agent-console"];
    const load = page?.on_page_load;
    if (typeof load !== "function" || load.ai_funnel_installed) return;

    page.on_page_load = function (wrapper) {
        const result = load.apply(this, arguments);
        const consolePage = wrapper.vobiz_agent_console;
        const open = consolePage?.open_post_call_disposition_dialog;
        if (typeof open !== "function") return result;

        const pending = new Set();
        consolePage.open_post_call_disposition_dialog = function (call, row, onDone, options = {}) {
            // Both consoles return here after the existing NDR check. Subsequent
            // context/status refreshes carry the same options for this prompt.
            if (!options.ndr_checked || options.ai_funnel_checked || !call?.name
                || call.direction !== "Incoming" || !["Patient", "CRM Lead"].includes(call.reference_doctype)
                || call.answer_time || call.disposition || call.disposition_at
                || this.state?.active_disposition_call_log === call.name
                || this.state?.auto_dial?.current?.call_log === call.name) {
                return open.apply(this, arguments);
            }
            const name = call.name;
            if (pending.has(name)) return;
            pending.add(name);
            const proceed = () => open.call(this, call, row, onDone, {...options, ai_funnel_checked: true});
            return Promise.resolve().then(() => frappe.call({
                method: "ai_lead_funnel.disposition.skip_unanswered",
                args: {call_log: name},
                silent: true,
            })).then(response => {
                if (response?.message !== true) return proceed();
                // Release only this pending prompt. Never mark a disposition as
                // saved, close an open dialog, or clear a newer call's state.
                this.pending_post_call_dispositions?.delete(name);
                this.completed_call_contexts?.delete(name);
                if (this.disposition_opening_call === name) this.disposition_opening_call = null;
                if (onDone) onDone();
                this.sync_post_call_disposition?.();
            }, proceed).finally(() => pending.delete(name));
        };
        return result;
    };
    page.on_page_load.ai_funnel_installed = true;
})();
