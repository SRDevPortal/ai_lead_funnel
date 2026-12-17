frappe.ui.form.on("AI Funnel Settings", {
    setup(frm) {
        frm.set_query("care_service_user", () => ({filters: {enabled: 1, user_type: "System User"}}));
        frm.set_query("care_reviewer", () => ({filters: {enabled: 1, user_type: "System User"}}));
    },
    refresh(frm) {
        if (!frappe.user.has_role("System Manager")) return;
        frm.add_custom_button(__("Dashboard"), () => frappe.set_route("ai-funnel-dashboard"));
        frm.add_custom_button(__("Check readiness"), async () => {
            if (frm.is_dirty()) {
                frappe.msgprint(__("Save the settings before checking readiness."));
                return;
            }
            const response = await frappe.call({
                method: "ai_lead_funnel.install.readiness",
                freeze: true,
                freeze_message: __("Checking local settings"),
            });
            const issues = response.message;
            if (!Array.isArray(issues)) {
                frappe.msgprint(__("Could not verify the saved configuration."));
                return;
            }
            const body = $("<div>");
            if (issues.length) {
                const list = $("<ul>").appendTo(body);
                for (const problem of issues) $("<li>").text(problem).appendTo(list);
            } else {
                $("<p>").text(__("Local configuration checks passed.")).appendTo(body);
            }
            $("<p>").text(__("This check only reads ERP settings. It does not contact Livkit or verify a live browser transfer.")).appendTo(body);
            frappe.msgprint({
                title: __("Live calling readiness"),
                message: body.html(),
                indicator: issues.length ? "orange" : "green",
            });
        });
    },
});
