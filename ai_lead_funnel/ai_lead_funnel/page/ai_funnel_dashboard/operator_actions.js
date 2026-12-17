// Shared, server-expanded controls for the Desk page and AI Lead Funnel form.
frappe.ai_funnel_actions = function (row, change, add) {
    if (row.shadow) return;
    if (!["Review", "Stopped"].includes(row.state)) {
        const prompt = row.paused ? __("Resume automation for this lead?")
            : __("Pause automation for this lead? This leaves any connected call in progress.");
        add(row.paused ? __("Resume") : __("Pause"), () =>
            frappe.confirm(prompt, () => change("api.pause_lead", {name: row.name, paused: row.paused ? 0 : 1})));
    }
    if (!row.current_attempt || ["Ended", "Technical", "Cancelled"].includes(row.attempt_status)
            || row.transfer_status === "Transferring") return;
    const human = ["Transferred", "Unknown"].includes(row.transfer_status);
    if (!human && (row.state !== "Unknown" || row.attempt_status !== "Unknown")) return;
    add(__("Reconcile"), () => {
        const outcomes = human
            ? (row.transfer_status === "Transferred" ? ["human_completed"] : ["human_completed", "transfer_failed"])
            : (row.answered_at || row.counted ? ["connected"] : ["connected", "no_answer", "busy", "rejected", "technical"]);
        const inputs = [
            {fieldtype: "Select", fieldname: "outcome", label: __("Confirmed outcome"),
                options: ["", ...outcomes].join("\n"), reqd: 1,
                description: human ? __("Check the carrier record and the CRM disposition. Both call legs must have ended.")
                    : __("Choose technical only if no customer dial occurred.")},
            {fieldtype: "Data", fieldname: "evidence", reqd: 1, label: __("Carrier evidence reference"),
                description: __("Use a carrier record ID of 5–140 characters. Leave out customer details.")},
        ];
        frappe.prompt(inputs, values => {
            const args = {name: row.name, attempt: row.current_attempt, outcome: values.outcome,
                evidence: (values.evidence || "").trim()};
            if (args.evidence.length < 5 || args.evidence.length > 140) {
                frappe.msgprint(__("Enter a valid carrier evidence reference."));
                return;
            }
            const question = human ? __("Confirm the call ended and release the browser reservation?")
                : __("Apply this verified result and recalculate the next eligible call?");
            frappe.confirm(question, () => change(human ? "dashboard.resolve_handoff" : "api.resolve_unknown", args));
        }, __("Reconcile completed call"), __("Review outcome"));
    });
};
