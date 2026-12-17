frappe.pages["ai-care-review"].on_page_load = function (wrapper) {
    const page = frappe.ui.make_app_page({parent: wrapper, title: __("Patient Care Review"), single_column: true});
    const root = $('<section class="alf-care"></section>').appendTo(page.main);
    const el = (tag, text, cls = "") => $("<" + tag + ">").addClass(cls).text(text ?? "");
    const block = cls => el("div", "", cls);
    const btn = (text, run, style = "default") =>
        el("button", text, "btn btn-sm btn-" + style).attr("type", "button").on("click", run);
    const link = (doctype, id, title) => btn(title || id, () => frappe.set_route("Form", doctype, id));
    const stamp = value => value ? frappe.datetime.str_to_user(value) : "—";
    const call = (method, args) => Promise.resolve(frappe.call({
        method: "ai_lead_funnel.care_review." + method, args, type: "POST",
    })).then(r => r.message);
    let kind = "repeat", index = 0, selected = null, generation = 0;

    function queue(next = kind, offset = index) {
        selected = null;
        kind = next;
        index = offset;
        return refresh();
    }

    function inbox(data) {
        const repeats = kind === "repeat";
        const tabs = block("alf-care-row").attr({"role": "group", "aria-label": __("Care queues")});
        for (const [key, title] of [["repeat", "Repeat treatment"], ["issue", "Care requests"]]) {
            tabs.append(btn(__(title), () => queue(key, 0), key === kind ? "primary" : "default")
                .attr("aria-pressed", key === kind));
        }
        root.append(tabs, el("p", __("High priority first, then promised callbacks and oldest requests. Refresh to see new work."), "text-muted"));
        const table = $('<table class="table"><thead><tr></tr></thead><tbody></tbody></table>');
        for (const label of ["Received", "Phone ending", repeats ? "Draft" : "Issue",
                repeats ? "Review" : "Preferred callback", "Actions"]) {
            table.find("thead tr").append(el("th", __(label)).attr("scope", "col"));
        }
        for (const row of data.rows) {
            const open = () => { selected = row.name; refresh(); };
            const actions = block("alf-care-row").append(
                btn(repeats ? __("Compare") : __("Contact details"), open, "primary"),
                link("ToDo", row.task, __("Task")));
            const status = repeats
                ? el("span", row.review_status === "Callback" ? __("Callback requested") : __("Pending"),
                    "indicator-pill " + (row.review_status === "Callback" ? "orange" : "blue"))
                : el("span", stamp(row.preferred_at));
            const received = el("td", stamp(row.creation));
            if (row.priority === "High") received.append(el("div").append(el("small", __("High priority"), "text-danger")));
            table.find("tbody").append(el("tr").append(received,
                el("td", row.suffix ? "•••• " + row.suffix : "—"),
                el("td").append(link(repeats ? "Patient Encounter" : "Issue", row.reference)),
                el("td").append(status), el("td").append(actions)));
        }
        if (data.rows.length) root.append(block("alf-care-scroll").append(table));
        else root.append(el("p", __("No open assignments on this page."), "alf-care-empty"));
        if (index || data.more) root.append(block("alf-care-row").append(
            btn(__("Previous"), () => queue(kind, index - 1)).prop("disabled", !index),
            el("span", __("Page {0}", [index + 1]), "text-muted"),
            btn(__("Next"), () => queue(kind, index + 1)).prop("disabled", !data.more)));
    }

    function medicine(row, other) {
        if (!row) return el("p", __("No matching row"), "text-muted");
        const fields = el("dl");
        for (const [key, label] of [["name", "Medicine"], ["form", "Form"], ["strength", "Strength"],
                ["unit", "Unit"], ["dosage", "Dosage"], ["interval", "Interval"], ["interval_uom", "Interval unit"],
                ["period", "Duration"], ["instruction", "Instruction"], ["comment", "Comment"]]) {
            const value = row[key] ?? "", previous = other?.[key] ?? "";
            if (value === "" && previous === "") continue;
            fields.append(el("dt", __(label)), el("dd", value === "" ? "—" : String(value),
                value !== previous ? "alf-care-diff" : ""));
        }
        return fields;
    }

    function comparison(data) {
        const original = data.source.regimen, repeat = data.draft.regimen;
        const table = $('<table class="table alf-care-compare"><thead><tr></tr></thead><tbody></tbody></table>');
        for (const [encounter, title] of [[data.source, "Original encounter"], [data.draft, "Repeat encounter"]]) {
            table.find("thead tr").append(el("th", "", "").attr("scope", "col").append(
                el("div", __(title)), el("small", stamp(encounter.date), "text-muted"),
                link("Patient Encounter", encounter.name)));
        }
        const rows = table.find("tbody");
        const heading = text => rows.append(el("tr").append(el("th", text).attr("colspan", 2)));
        if (!original || !repeat) {
            heading(__("The saved instructions could not be compared. Inspect both encounters directly."));
            return table;
        }
        for (const section of ["Ayurvedic", "Homeopathic", "Allopathic"]) {
            const a = original.medicines.filter(row => row.section === section);
            const b = repeat.medicines.filter(row => row.section === section);
            if (!a.length && !b.length) continue;
            heading(__(section));
            for (let i = 0; i < Math.max(a.length, b.length); i++) {
                rows.append(el("tr").append(el("td").append(medicine(a[i], b[i])),
                    el("td").append(medicine(b[i], a[i]))));
            }
        }
        heading(__("Patient instructions"));
        const cls = original.instructions === repeat.instructions ? "" : "alf-care-diff";
        rows.append(el("tr").append(el("td", original.instructions || "—", cls),
            el("td", repeat.instructions || "—", cls)));
        return table;
    }

    function decide(status, version, message) {
        const id = generation;
        frappe.confirm(__(message), async () => {
            if (generation !== id || !selected) return;
            const request = ++generation;
            root.find("button").prop("disabled", true);
            try {
                await call("decide", {session: selected, version, status});
                if (generation !== request) return;
                frappe.show_alert({message: __("Review updated"), indicator: "green"});
                queue(kind, 0);
            } catch {
                if (generation === request) refresh();
            }
        });
    }

    function detail(data) {
        const header = block("alf-care-row").append(btn(__("Back to queue"), () => queue()));
        if (data.patient) header.append(link("Patient", data.patient, __("Patient {0}", [data.patient])));
        if (data.task) header.append(link("ToDo", data.task, __("Open task")));
        root.append(header);
        if (kind === "issue") {
            root.append(el("p", data.number ? __("Callback number") : __("Open the patient record for verified contact details.")));
            if (data.number) root.append(el("h4", data.number));
            return;
        }
        if (data.address) root.append(el("p", __("Address given by the caller"), "text-muted"),
            el("p", data.address, "alf-care-address"));
        if (!data.source_current) root.append(el("p",
            __("The original approval or prescription has changed. Check the encounter history."), "alert alert-warning"));
        if (!data.editable) root.append(el("p",
            __("The repeat encounter is no longer a draft. Check its current status."), "alert alert-warning"));
        root.append(el("p", data.identical ? __("The saved medication rows and instructions match.")
            : __("Check both encounters. Differences are highlighted by row within each section."),
            data.identical ? "text-muted" : "alert alert-warning"), comparison(data));
        const actions = block("alf-care-row");
        actions.append(btn(__("Mark reviewed"), () => decide("Reviewed", data.version,
            "Finish this review and close its task? The encounter will remain unchanged."), "primary"));
        if (data.editable) actions.append(btn(__("Reject request"), () => decide("Rejected", data.version,
            "Record this rejection and close the task? The draft stays in the ERP. Follow the clinic process to retire it.")));
        if (!data.task_open) actions.append(el("span", __("Task closed separately. A review decision is still needed."), "text-muted"));
        else if (data.status !== "Callback") actions.append(btn(__("Request callback"), () => decide("Callback", data.version,
            "Flag your existing task for a high-priority callback? The task will stay assigned to you.")));
        else actions.append(el("span", __("Callback requested"), "indicator-pill orange"));
        root.append(el("p", __("These actions only update your task and review history. Approve or submit treatment separately in the encounter.")), actions);
    }

    async function refresh() {
        const id = ++generation;
        root.empty().attr("aria-busy", "true").append(el("p", __("Loading assignments…"), "text-muted"));
        try {
            const data = selected ? await call(kind === "repeat" ? "compare" : "callback", {session: selected})
                : await call("inbox", {kind, page: index});
            if (generation !== id) return;
            root.empty();
            selected ? detail(data) : inbox(data);
        } catch {
            if (generation !== id) return;
            root.empty().append(el("p", __("Could not load this request. Check your assignment and access.")),
                btn(__("Return to queue"), () => queue(kind, 0)));
        } finally {
            if (generation === id) root.removeAttr("aria-busy");
        }
    }

    // Desk caches pages. Remove private content and invalidate in-flight responses on navigation.
    $(wrapper).on("hide", () => { generation++; selected = null; root.empty(); });
    page.set_primary_action(__("Refresh"), refresh, "refresh");
    wrapper.refreshCareQueue = refresh;
};
frappe.pages["ai-care-review"].on_page_show = wrapper => wrapper.refreshCareQueue();
