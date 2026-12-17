// {% include "ai_lead_funnel/ai_lead_funnel/page/ai_funnel_dashboard/operator_actions.js" %}
frappe.ui.form.on("AI Lead Funnel", {
    refresh(frm) {
        if (frm.is_new() || !frappe.user.has_role("System Manager")) return;
        frm.add_custom_button(__("Dashboard"), () => frappe.set_route("ai-funnel-dashboard"));
        if (frm.doc.shadow) return;
        const row = {...frm.doc};
        const change = (method, args) => frappe.call({
            method: "ai_lead_funnel." + method, type: "POST", args, freeze: true,
        }).then(() => frm.reload_doc());
        const render = () => {
            if (frm.doc.name !== row.name || frm.doc.modified !== row.modified) return;
            frappe.ai_funnel_actions(row, change, (label, action) => frm.add_custom_button(label, action));
        };
        if (!row.current_attempt) return render();
        return frappe.db.get_value("AI Lead Attempt", row.current_attempt,
            ["funnel", "status", "transfer_status", "answered_at", "counted", "call_log"]
        ).then(result => {
            const attempt = result.message;
            if (!attempt || attempt.funnel !== row.name) return;
            Object.assign(row, {attempt_status: attempt.status, transfer_status: attempt.transfer_status,
                answered_at: attempt.answered_at, counted: attempt.counted});
            render();
        });
    },
});
