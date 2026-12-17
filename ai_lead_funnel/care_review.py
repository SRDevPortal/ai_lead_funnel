"""Assigned physicians can compare drafts and manage their own care tasks.

Session IDs identify requests. The caller never supplies a patient, encounter,
phone number, task, tenant or assignee. The care desk cannot prescribe or submit.
"""
from __future__ import annotations

from hashlib import sha256
import json

import frappe

from . import care_clinical
from .policy import is_number

SESSION = "AI Care Session"
ENCOUNTER = "Patient Encounter"
PAGE_SIZE = 20


def _require(allowed):
    if not allowed:
        frappe.throw("This care request is unavailable to your account.", frappe.PermissionError)


def _scope():
    user = frappe.session.user
    _require(user not in ("Guest", "Administrator") and "Physician" in frappe.get_roles(user))
    settings = frappe.get_single("AI Funnel Settings")
    # Pausing new calls must not interrupt staff work on existing requests.
    _require(settings.care_reviewer == user and user != settings.care_service_user
             and settings.company and settings.care_company
             and frappe.db.get_value("User", user, "enabled")
             and frappe.has_permission("Company", "read", doc=settings.care_company))
    return dict(company=settings.company, care_company=settings.care_company, reviewer=user)


def _visible(doctype, names):
    return set(frappe.get_list(doctype, filters={"name": ["in", names]},
                               pluck="name", limit_page_length=PAGE_SIZE))


def _patient_access(care):
    _require(care.patient and frappe.has_permission("Patient", "read", doc=care.patient))
    if frappe.get_meta("Patient").has_field("company"):
        _require(frappe.db.get_value("Patient", care.patient, "company") == care.care_company)


def _check_callback(care):
    from vobiz_click_to_call.services.safety import get_blocked_reason

    if not is_number(care.callback_number) or get_blocked_reason(
            care.callback_number, "Patient" if care.patient else None, care.patient):
        frappe.throw("A callback is blocked for this request.")


@frappe.whitelist(methods=["POST"])
def inbox(kind="repeat", page=0):
    """One bounded page of assigned work. No clinical fields or full numbers."""
    params = _scope()
    if kind not in ("repeat", "issue") or not str(page).isdigit() or int(page) > 100000:
        frappe.throw("Choose a care queue and a valid page.")
    if kind == "repeat":
        target, task, link = ENCOUNTER, "review_task", "draft_encounter"
        # Closing a ToDo manually must not hide a pending review forever.
        status = "AND t.status IN ('Open','Closed') AND c.review_status IN ('Pending', 'Callback')"
    else:
        target, task, link = "Issue", "callback_task", "issue"
        status = "AND t.status='Open' AND r.status NOT IN ('Resolved','Closed')"
    params.update(offset=int(page) * PAGE_SIZE, limit=PAGE_SIZE + 1, target=target)
    # Only fixed server-side identifiers enter the query. The join eliminates
    # stale assignments before pagination. Apply ERP document filters as well.
    rows = frappe.db.sql(f"""
        SELECT c.name, c.creation, c.preferred_at, c.review_status,
               RIGHT(c.callback_number,4) AS suffix, t.name AS task, t.priority, t.reference_name AS reference
        FROM `tabAI Care Session` c
        JOIN `tabToDo` t ON t.name=c.{task} AND t.reference_name=c.{link}
        JOIN `tab{target}` r ON r.name=t.reference_name AND r.company=c.care_company
        WHERE c.company=%(company)s AND c.care_company=%(care_company)s
          AND c.reviewer=%(reviewer)s AND t.allocated_to=%(reviewer)s
          AND t.reference_type=%(target)s {status}
        ORDER BY (t.priority='High') DESC, (c.preferred_at IS NULL), c.preferred_at, c.creation, c.name
        LIMIT %(limit)s OFFSET %(offset)s
    """, params, as_dict=True)
    more = len(rows) > PAGE_SIZE
    rows = rows[:PAGE_SIZE]
    if rows:
        tasks = _visible("ToDo", [r.task for r in rows])
        records = _visible(target, [r.reference for r in rows])
        rows = [r for r in rows if r.task in tasks and r.reference in records]
    return dict(rows=rows, more=more)


def _request(session, *, issue=False, lock=False):
    filters = _scope()
    _require(isinstance(session, str) and 0 < len(session) <= 140)
    # Restrict the lookup before loading any patient or task reference.
    name = frappe.db.get_value(SESSION, dict(filters, name=session), "name", for_update=lock)
    _require(name and name == session)
    care = frappe.get_doc(SESSION, name, for_update=lock)
    _require(all(care.get(k) == v for k, v in filters.items()))
    if issue:
        task_name, target, reference = care.callback_task, "Issue", care.issue
    else:
        _require(care.review_status in ("Pending", "Callback"))
        task_name, target, reference = care.review_task, ENCOUNTER, care.draft_encounter
    _require(task_name and reference)
    task = frappe.get_doc("ToDo", task_name, for_update=lock)
    _require((task.status == "Open" or (not issue and task.status == "Closed")) and task.allocated_to == care.reviewer
             and task.reference_type == target and task.reference_name == reference
             and frappe.has_permission("ToDo", "write" if lock else "read", doc=task))
    return care, task


@frappe.whitelist(methods=["POST"])
def callback(session):
    care, _ = _request(session, issue=True)
    issue = frappe.get_doc("Issue", care.issue)
    _require(issue.company == care.care_company and issue.status not in ("Resolved", "Closed")
             and frappe.has_permission("Issue", "read", doc=issue))
    _check_callback(care)
    if care.patient:
        _require(issue.get("patient") == care.patient and issue.get("vobiz_patient") in ("", None, care.patient))
        _patient_access(care)
        return dict(patient=care.patient)
    _require(not issue.get("patient") and not issue.get("vobiz_patient"))
    return dict(number=care.callback_number)


def _comparison(session, lock=False):
    care, task = _request(session, lock=lock)
    _require(care.source_encounter and care.source_encounter != care.draft_encounter)
    _patient_access(care)
    source = frappe.get_doc(ENCOUNTER, care.source_encounter, for_update=lock)
    draft = frappe.get_doc(ENCOUNTER, care.draft_encounter, for_update=lock)
    for encounter in (source, draft):
        _require(encounter.patient == care.patient and encounter.company == care.care_company
                 and frappe.has_permission(ENCOUNTER, "read", doc=encounter))
    if lock:
        _require(frappe.has_permission(ENCOUNTER, "write", doc=draft))

    def summary(record):
        try:
            regimen = care_clinical.projection(record)
            digest = care_clinical.digest(record)
        except ValueError:
            regimen = digest = None
        return dict(name=record.name, date=record.encounter_date, regimen=regimen), digest

    original, original_hash = summary(source)
    repeat, draft_hash = summary(draft)
    current = bool(original_hash and original_hash == care.source_digest and care_clinical.approved(source))
    editable = draft.docstatus == 0 and draft.get("sr_encounter_status") == "Draft"
    # Sensitive values stay out of the write request. Reject a decision made on
    # an older comparison, even if the reviewer has another tab open.
    version = sha256(json.dumps([
        [(d.name, str(d.modified)) for d in (care, task, source, draft)],
        original_hash, draft_hash, current, editable, care.review_status, task.status,
    ]).encode()).hexdigest()
    return care, task, dict(
        patient=care.patient, address=care.customer_address, task=task.name, status=care.review_status,
        source=original, draft=repeat, version=version, source_current=current, editable=editable,
        identical=bool(original_hash and original_hash == draft_hash), task_open=task.status == "Open",
    )


@frappe.whitelist(methods=["POST"])
def compare(session):
    return _comparison(session)[2]


@frappe.whitelist(methods=["POST"])
def decide(session, status, version):
    """Only update the review trail and its existing assignment, in one transaction."""
    if status not in ("Reviewed", "Rejected", "Callback"):
        frappe.throw("Choose a review decision.")
    care, task, view = _comparison(session, lock=True)
    if view["version"] != version or care.review_status == status:
        frappe.throw("This request changed. Refresh and compare it again.")
    if status == "Callback":
        if task.status != "Open":
            frappe.throw("Reopen the assigned task before requesting a callback.")
        _check_callback(care)
        task.priority = "High"
        task.description = (task.description or "") + "<p>Patient callback requested by the reviewer.</p>"
    else:
        if status == "Rejected" and not view["editable"]:
            frappe.throw("This encounter has progressed. Check the encounter before closing this review.")
        task.status = "Closed"
    if view["task_open"]:
        task.save()
    frappe.db.set_value(SESSION, care.name, dict(
        review_status=status, reviewed_by=frappe.session.user, reviewed_at=frappe.utils.now_datetime(),
    ))
    return dict(status=status)
