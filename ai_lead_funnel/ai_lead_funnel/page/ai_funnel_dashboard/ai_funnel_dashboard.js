// {% include "ai_lead_funnel/ai_lead_funnel/page/ai_funnel_dashboard/operator_actions.js" %}
frappe.pages["ai-funnel-dashboard"].on_page_load = function (wrapper) {
    const page = frappe.ui.make_app_page({
        parent: wrapper, title: __("AI Funnel Dashboard"), single_column: true,
    });
    const root = $('<section class="alf-dashboard" aria-live="polite"></section>').appendTo(page.main);
    const element = (tag, cls, value) => $("<" + tag + ">").addClass(cls).text(value == null ? "" : value);
    const button = (text, action, cls = "btn btn-default btn-sm") =>
        element("button", cls, text).attr("type", "button").on("click", action);
    const open = (dt, id) => frappe.set_route("Form", dt, id || dt);
    const number = value => Number(value || 0).toLocaleString();
    const stamp = value => value ? frappe.datetime.str_to_user(value) : "—";
    const call = (method, args) => Promise.resolve(frappe.call({method: "ai_lead_funnel." + method, args, type: "POST"}));
    const fields = {};
    let index = 0, selection = "all", selectionLabel = __("All leads"), generation = 0;
    const today = frappe.datetime.get_today();
    const filters = [
        ["from_date", "Enrolled from", "Date", null, frappe.datetime.add_days(today, -29)],
        ["to_date", "Enrolled through", "Date", null, today],
        ["source", "Source", "Select", "All sources\nWhatsApp\nPhone", "All sources"],
        ["mode", "Records", "Select", "Live\nShadow", "Live"],
        ["sr_lead_pipeline", "Lead pipeline", "Link", "SR Lead Pipeline"], ["origin_campaign", "Campaign", "Data"],
        ["previous_agent", "Last human agent", "Link", "User"], ["voice_revision", "Voice revision", "Data"],
    ];
    for (const [fieldname, label, fieldtype, options, value] of filters) {
        fields[fieldname] = page.add_field({
            fieldname, label: __(label), fieldtype, options, default: value,
            change: () => { if (wrapper.alfReady) { index = 0; refresh(); } },
        });
    }

    function select(group, label) {
        selection = group;
        selectionLabel = label;
        index = 0;
        refresh();
    }

    function change(method, args) {
        return call(method, args).then(() => {
            frappe.show_alert({message: __("Saved"), indicator: "green"});
            refresh();
        });
    }

    function halt(action) {
        const message = action === "pause"
            ? __("Pause new calls and transfers for the entire site? This leaves active calls connected.")
            : __("Disable the funnel for the entire site? Active calls stay connected. Re-enable it in Settings.");
        frappe.confirm(message, () => change("dashboard.halt", {action}));
    }

    function records(data) {
        const panel = element("section", "alf-panel alf-records");
        const head = element("div", "alf-row").append(element("h4", "", selectionLabel));
        if (selection !== "all") head.append(button(__("All leads"), () => select("all", __("All leads"))));
        panel.append(head);
        const table = $('<table class="table"><thead><tr></tr></thead><tbody></tbody></table>');
        for (const title of ["Lead", "Source", "Level", "State", "Last human", "Next call", "Actions"]) {
            table.find("thead tr").append(element("th", "", __(title)).attr("scope", "col"));
        }
        for (const row of data.rows) {
            const tr = $("<tr>").appendTo(table.find("tbody"));
            const actions = $("<td>").addClass("alf-actions");
            const lead = button(row.lead, () => open("CRM Lead", row.lead), "alf-link");
            const state = button(__(row.state), () => open("AI Lead Funnel", row.name), "alf-link");
            const reason = row.paused ? __("Paused") : row.stop_reason;
            tr.append($("<td>").append(lead), element("td", "", row.source), element("td", "", row.level),
                $("<td>").append(state, element("small", "text-muted", reason)), element("td", "", row.previous_agent || "—"),
                element("td", "", stamp(row.next_attempt)), actions);
            if (row.ownership_status && row.reservation_name) {
                actions.append(button(__("Owner") + " / " + __(row.ownership_status),
                    () => open("AI Agent Reservation", row.reservation_name)));
            }
            if (row.call_log) actions.append(button(__("Call log"), () => open("Vobiz Call Log", row.call_log)));
            if (fields.mode.get_value() === "Shadow") continue;
            frappe.ai_funnel_actions(row, change, (label, action) => actions.append(button(label, action)));
        }
        if (data.rows.length) panel.append(element("div", "alf-scroll").append(table));
        else panel.append(element("p", "alf-empty", __("No matching leads in this enrollment period.")));
        if (index || data.more) panel.append(element("div", "alf-pager").append(
            button(__("Previous"), () => { index--; refresh(); }).prop("disabled", !index),
            element("span", "text-muted", __("Page {0}", [index + 1])),
            button(__("Next"), () => { index++; refresh(); }).prop("disabled", !data.more)));
        return panel;
    }

    function bars(title, items, totals) {
        const block = element("section", "alf-panel").append(element("h4", "", title));
        for (const [key, label] of items) {
            const share = totals.all ? 100 * totals[key] / totals.all : 0;
            const line = button("", () => select(key, label), "alf-bar");
            line.attr("aria-pressed", key === selection ? "true" : "false");
            line.append(element("span", "", label), element("span", "alf-track").append(
                element("span", "").css("width", share + "%")), element("strong", "", number(totals[key])),
                element("span", "text-muted", Math.round(share) + "%"));
            block.append(line);
        }
        return block;
    }

    function render(data) {
        const t = data.totals, c = data.calls;
        const header = element("div", "alf-row alf-banner");
        const mode = {Live: "green", Paused: "orange", Disabled: "gray", Shadow: "blue"}[data.mode];
        header.append(element("div", "alf-actions").append(element("span", "indicator-pill " + mode, __(data.mode)),
            element("span", "text-muted", __("Enrolled in the selected period · Updated {0}", [stamp(data.at)]))),
            element("div", "alf-actions").append(
                button(__("Settings"), () => open("AI Funnel Settings")),
                button(__("Emergency pause"), () => halt("pause"), "btn btn-danger btn-sm")
                    .prop("disabled", ["Paused", "Disabled"].includes(data.mode))));
        const metrics = element("div", "alf-metrics");
        for (const [key, label] of [["all", "Enrolled"], ["Review", "Human review"], ["Unknown", "Unconfirmed"],
                ["junk", "Junk"], ["opt_out", "Do not call"], ["sales", "Sales stops"]]) {
            const tile = button("", () => select(key, __(label)), "alf-metric");
            tile.attr("aria-pressed", key === selection ? "true" : "false");
            metrics.append(tile.append(element("span", "text-muted", __(label)), element("strong", "", number(t[key]))));
        }
        const calls = element("section", "alf-panel").append(element("h4", "", __("Voice activity")));
        for (const [key, label] of [["attempted", "Counted attempts"], ["answered", "Customer answered"],
                ["transferred", "Transfer reported"], ["assigned", "Human connected and assigned"]]) {
            calls.append(element("div", "alf-stat").append(element("span", "", __(label)), element("strong", "", number(c[key]))));
        }
        calls.append(element("small", "text-muted", __("Answer rate · {0}", [
            c.attempted ? (100 * c.answered / c.attempted).toFixed(1) + "%" : "—"])));
        const sales = element("section", "alf-panel").append(element("h4", "", __("Submitted sales")));
        if (data.revenue && data.revenue.length) {
            for (const row of data.revenue) sales.append(element("div", "alf-stat").append(
                element("span", "", __("{0} invoices", [number(row.invoices)])),
                element("strong", "", row.currency + " " + Number(row.total).toLocaleString(undefined,
                    {minimumFractionDigits: 2, maximumFractionDigits: 2}))));
        } else sales.append(element("p", "text-muted", data.revenue ? __("No submitted invoices.") : __("Invoice access required.")));
        sales.append(element("small", "text-muted", __("Before tax. Drafts and returns excluded.")));
        const handoffs = bars(__("Sales stops"), [["ai_sales", __("No handoff")], ["human_sales", __("With human")]], t);
        handoffs.append(element("small", "text-muted", __("Converted, order placed or linked invoice, including drafts. Percent of enrolled leads.")));
        const states = ["Screening", "Queued", "Dispatching", "Connected", "Transferred", "Waiting", "Hold", "Unknown", "Review", "Stopped"];
        const levels = bars(__("Current or final level"), [1, 2, 3, 4, 5].map(i => ["level-" + i, __("Level {0}", [i])]), t);
        levels.append(element("div", "alf-actions alf-links").append(
            button(__("Needs attention"), () => select("attention", __("Needs attention"))),
            button(__("Paused leads"), () => select("paused", __("Paused leads")))));
        const care = element("div", "alf-row alf-panel");
        if (data.inbound_only) {
            care.append(element("strong", "", __("Inbound transfers only")),
                element("span", "text-muted", __("Outbound calls and clinical actions are off. Lead metrics exclude patient calls.")));
        } else {
            care.append(element("strong", "", __("Patient care settings")),
                element("span", "text-muted", data.care.enabled
                    ? __("Routing on · Dosage {0} · Repeat drafts {1}", [
                        data.care.playback ? __("on") : __("off"), data.care.repeats ? __("on") : __("off")])
                    : __("Routing off")));
        }
        if (frappe.user.has_role("Physician") && frappe.session.user !== "Administrator") {
            care.append(button(__("Patient Care Review"), () => frappe.set_route("ai-care-review")));
        }
        root.empty().append(header, care, metrics, element("div", "alf-three").append(calls, sales, handoffs),
            element("div", "alf-two").append(levels, bars(__("Lead states"), states.map(k => [k, __(k)]), t)),
            records(data));
    }

    function refresh() {
        const id = ++generation, filters = {};
        for (const key of Object.keys(fields)) filters[key] = fields[key].get_value() || "";
        if (filters.source === "All sources") filters.source = "All";
        root.attr("aria-busy", "true");
        return call("dashboard.snapshot", {filters: JSON.stringify(filters), group: selection, page: index})
            .then(r => { if (id === generation) render(r.message); })
            .catch(() => { if (id === generation) root.empty().append(
                element("p", "alf-empty", __("Unable to load the dashboard. Check the filters and refresh."))); })
            .finally(() => { if (id === generation) root.removeAttr("aria-busy"); });
    }

    page.set_primary_action(__("Refresh"), refresh, "refresh");
    page.add_inner_button(__("Lead outcomes"), () => frappe.set_route("List", "AI Lead Funnel", "Report", "AI Funnel Lead Outcomes"));
    page.add_inner_button(__("Call outcomes"), () => frappe.set_route("List", "AI Lead Attempt", "Report", "AI Funnel Call Outcomes"));
    page.add_menu_item(__("Disable automation"), () => halt("disable"));
    wrapper.alfRefresh = refresh;
    wrapper.alfReady = true;
};
frappe.pages["ai-funnel-dashboard"].on_page_show = wrapper => wrapper.alfRefresh();
