app_name = "ai_lead_funnel"
app_title = "AI Lead Funnel"
app_publisher = "Sriaas"
app_description = "Screening, calling and human handoff"
app_email = "webdevelopers@localhost.local"
app_license = "MIT"
before_install = "ai_lead_funnel.install.check_local_apps"
after_install = "ai_lead_funnel.install.setup"
after_migrate = "ai_lead_funnel.install.setup"
doctype_js = {"AI Lead Funnel":"ai_lead_funnel/page/ai_funnel_dashboard/lead_actions.js"}
page_js = {"vobiz-agent-console": "public/js/transfer_disposition.js"}
doc_events = {
    "CRM Lead": {
        "before_insert": "ai_lead_funnel.core.before_lead",
        "after_insert": "ai_lead_funnel.core.after_lead",
        "on_change": "ai_lead_funnel.core.changed",
    },
    "Chat Message": {"after_insert": "ai_lead_funnel.whatsapp.after_message"},
    "Vobiz Call Log": {"on_change": "ai_lead_funnel.agents.on_call_change"},
    "Sales Invoice": {"on_change": "ai_lead_funnel.core.changed"},
    "Patient Encounter": {"on_change": "ai_lead_funnel.core.changed"},
}
scheduler_events = {"cron":{"* * * * *":["ai_lead_funnel.dispatch.repair"]}}
permission_query_conditions = {"CRM Lead":"ai_lead_funnel.core.lead_permissions"}
