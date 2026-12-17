from frappe.model.document import Document


class AIFunnelSettings(Document):
    def validate(self):
        from ai_lead_funnel.install import validate_settings
        validate_settings(self)
