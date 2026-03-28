from __future__ import annotations

import re

import frappe
from frappe import _
from frappe.utils import add_days, parse_addr, split_emails, today
from frappe.utils.data import strip_html

from erpnext.crm.doctype.lead.lead import make_opportunity

REPLY_SPLIT_PATTERN = re.compile(
	r"(\nfrom:\s|\non .+ wrote:\s|\n-----original message-----|\n_{5,}|\n>+)",
	re.IGNORECASE | re.DOTALL,
)
NEGATIVE_REPLY_PATTERN = re.compile(
	r"\b(no|not|dont|don't|cannot|can't)\b.{0,25}\b(accept|agree|interested)\b|\bnot\s+interested\b",
	re.IGNORECASE,
)
INTEREST_REPLY_PATTERNS = [
	re.compile(r"\bi\s*['']?\s*m\s+interested\b", re.IGNORECASE),
	re.compile(r"\bi\s+am\s+interested\b", re.IGNORECASE),
	re.compile(r"\bi\s+agree\b", re.IGNORECASE),
	re.compile(r"\bi\s+accept\w*\b", re.IGNORECASE),
	re.compile(r"\binterested\b", re.IGNORECASE),
	re.compile(r"\byes\b.{0,25}\b(accept|agree|interested)\w*\b", re.IGNORECASE),
]
SUBJECT_PREFIX_PATTERN = re.compile(r"^\s*((re|fw|fwd)\s*:\s*)+", re.IGNORECASE)
REPLY_SUBJECT_PATTERN = re.compile(r"^\s*re\s*:", re.IGNORECASE)


def convert_interested_reply_to_opportunity(doc, method=None):
	if not _is_incoming_email(doc):
		return

	lead_name = _get_lead_from_reply(doc)
	if not lead_name:
		return

	if not _should_convert_lead_reply(doc):
		return

	try:
		result = _get_or_create_opportunity(lead_name)
		if result["created"]:
			frappe.get_doc("Lead", lead_name).add_comment(
				"Comment",
				text=_(
					"Opportunity {0} auto-created from lead reply email in Communication {1}."
				).format(result["opportunity"], doc.name),
			)
	except Exception:
		frappe.log_error(
			title="Lead Reply Custom Auto Convert Failed",
			message=frappe.get_traceback(),
		)


def normalize_received_reply(doc, method=None):
	if not _is_incoming_email(doc):
		return

	parent_communication = _get_parent_communication_name(doc)
	if not parent_communication or parent_communication == doc.name:
		return

	try:
		changes_made = False
		existing_reference = _get_existing_business_reference(doc)

		if not _has_timeline_link(doc, "Communication", parent_communication):
			doc.add_link("Communication", parent_communication)
			changes_made = True

		if existing_reference and not _has_timeline_link(doc, *existing_reference):
			doc.add_link(*existing_reference)
			changes_made = True

		parent_reference = _get_business_reference_from_communication(parent_communication)
		if parent_reference and not _has_timeline_link(doc, *parent_reference):
			doc.add_link(*parent_reference)
			changes_made = True

		if doc.reference_doctype != "Communication" or doc.reference_name != parent_communication:
			doc.reference_doctype = "Communication"
			doc.reference_name = parent_communication
			doc.reference_owner = None
			changes_made = True

		if doc.status != "Open":
			doc.status = "Open"
			changes_made = True

		if changes_made:
			doc.deduplicate_timeline_links()
			doc.save(ignore_permissions=True)
	except Exception:
		frappe.log_error(
			title="Lead Reply Custom Normalize Failed",
			message=frappe.get_traceback(),
		)


def backfill_reply_thread_links(limit: int = 200) -> dict:
	reply_names = frappe.get_all(
		"Communication",
		filters={
			"communication_type": "Communication",
			"communication_medium": "Email",
			"sent_or_received": "Received",
		},
		pluck="name",
		order_by="creation desc",
		limit=limit,
	)

	updated = 0
	for name in reply_names:
		doc = frappe.get_doc("Communication", name)
		before_state = _reply_state(doc)
		normalize_received_reply(doc)
		doc.reload()
		if _reply_state(doc) != before_state:
			updated += 1

	return {"checked": len(reply_names), "updated": updated}


def backfill_reply_statuses(limit: int = 200) -> dict:
	reply_names = frappe.get_all(
		"Communication",
		filters={
			"communication_type": "Communication",
			"communication_medium": "Email",
			"sent_or_received": "Received",
			"in_reply_to": ["is", "set"],
			"status": ["!=", "Open"],
		},
		pluck="name",
		order_by="creation desc",
		limit=limit,
		)

	updated = 0
	for name in reply_names:
		doc = frappe.get_doc("Communication", name)
		if not _get_parent_communication_name(doc):
			continue

		before_state = _reply_state(doc)
		normalize_received_reply(doc)
		doc.reload()
		if _reply_state(doc) != before_state:
			updated += 1

	return {"checked": len(reply_names), "updated": updated}


def backfill_received_replies(limit: int = 500) -> dict:
	reply_names = frappe.get_all(
		"Communication",
		filters={
			"communication_type": "Communication",
			"communication_medium": "Email",
			"sent_or_received": "Received",
		},
		pluck="name",
		order_by="creation desc",
		limit=limit,
	)

	updated = 0
	for name in reply_names:
		doc = frappe.get_doc("Communication", name)
		if not _get_parent_communication_name(doc):
			continue

		before_state = _reply_state(doc)
		normalize_received_reply(doc)
		doc.reload()
		if _reply_state(doc) != before_state:
			updated += 1

	return {"checked": len(reply_names), "updated": updated}


def normalize_received_reply_by_name(name: str) -> dict:
	doc = frappe.get_doc("Communication", name)
	before_state = _reply_state(doc)
	normalize_received_reply(doc)
	doc.reload()
	return {
		"name": name,
		"before": before_state,
		"after": _reply_state(doc),
	}


def process_received_reply_by_name(name: str) -> dict:
	doc = frappe.get_doc("Communication", name)
	normalize_received_reply(doc)
	doc.reload()

	lead_name = _get_lead_from_reply(doc)
	should_convert = bool(lead_name and _should_convert_lead_reply(doc))

	if should_convert:
		convert_interested_reply_to_opportunity(doc)

	party_name = None
	opportunity_name = None
	if lead_name:
		opportunity_name = frappe.db.get_value(
			"Opportunity",
			{"opportunity_from": "Lead", "party_name": lead_name, "status": ["!=", "Lost"]},
			"name",
		)
		party_name = lead_name

	return {
		"communication": name,
		"lead": party_name,
		"should_convert": should_convert,
		"opportunity": opportunity_name,
	}


def pull_and_process_lead_reply_emails(limit: int = 200) -> dict:
	pulled_accounts = []
	failed_accounts = []

	for account_name in frappe.get_all(
		"Email Account",
		filters={"enable_incoming": 1},
		pluck="name",
	):
		try:
			frappe.get_doc("Email Account", account_name).receive()
			pulled_accounts.append(account_name)
		except Exception:
			failed_accounts.append(account_name)
			frappe.log_error(
				title="Lead Reply Custom Scheduled Pull Failed",
				message=f"Email Account: {account_name}\n\n{frappe.get_traceback()}",
			)

	processed = 0
	converted = 0
	for communication_name in _get_recent_received_reply_names(limit=limit):
		doc = frappe.get_doc("Communication", communication_name)
		normalize_received_reply(doc)
		doc.reload()

		lead_name = _get_lead_from_reply(doc)
		if not lead_name:
			continue

		if not _should_convert_lead_reply(doc):
			continue

		existing_opportunity = frappe.db.get_value(
			"Opportunity",
			{
				"opportunity_from": "Lead",
				"party_name": lead_name,
				"status": ["!=", "Lost"],
			},
			"name",
		)
		convert_interested_reply_to_opportunity(doc)
		processed += 1

		if not existing_opportunity and frappe.db.get_value(
			"Opportunity",
			{
				"opportunity_from": "Lead",
				"party_name": lead_name,
				"status": ["!=", "Lost"],
			},
			"name",
		):
			converted += 1

	return {
		"pulled_accounts": pulled_accounts,
		"failed_accounts": failed_accounts,
		"processed_replies": processed,
		"converted_replies": converted,
	}


def remove_non_frappe_email(doc, method=None):
	if not _is_incoming_email(doc):
		return

	if _is_frappe_related_email(doc):
		return

	try:
		frappe.delete_doc("Communication", doc.name, ignore_permissions=True, force=1)
	except Exception:
		frappe.log_error(
			title="Lead Reply Custom Remove Non Frappe Email Failed",
			message=frappe.get_traceback(),
		)


def delete_non_frappe_communications(limit: int = 10000) -> dict:
	names = frappe.get_all(
		"Communication",
		filters={
			"communication_type": "Communication",
			"communication_medium": "Email",
			"sent_or_received": "Received",
		},
		pluck="name",
		order_by="creation desc",
		limit=limit,
	)

	deleted = 0
	for name in names:
		doc = frappe.get_doc("Communication", name)
		if _is_frappe_related_email(doc):
			continue

		frappe.delete_doc("Communication", name, ignore_permissions=True, force=1)
		deleted += 1

	return {"checked": len(names), "deleted": deleted}


def get_communication_permission_query(user=None) -> str:
	return """(
		`tabCommunication`.sent_or_received = 'Sent'
		OR (`tabCommunication`.reference_doctype IS NOT NULL AND `tabCommunication`.reference_doctype != '')
		OR EXISTS (
			SELECT 1
			FROM `tabCommunication Link` cl
			WHERE cl.parent = `tabCommunication`.name
			AND cl.link_doctype != 'Contact'
		)
	)"""


def _is_incoming_email(doc) -> bool:
	return (
		doc.communication_type == "Communication"
		and doc.communication_medium == "Email"
		and doc.sent_or_received == "Received"
	)


def _is_frappe_related_email(doc) -> bool:
	if doc.sent_or_received == "Sent":
		return True

	return bool(_get_parent_communication_name(doc))


def _get_parent_communication_name(doc) -> str | None:
	if doc.reference_doctype == "Communication" and doc.reference_name:
		return _resolve_communication_name(doc.reference_name)

	if doc.in_reply_to:
		if communication_name := _resolve_communication_name(doc.in_reply_to):
			return communication_name

	return _match_parent_communication_by_subject_and_sender(doc)


def _match_parent_communication_by_subject_and_sender(doc) -> str | None:
	sender_email = parse_addr(doc.sender)[1].lower() if doc.sender else ""
	normalized_subject = _normalize_subject(doc.subject)
	if not sender_email or not normalized_subject:
		return None

	candidates = frappe.get_all(
		"Communication",
		fields=["name", "subject", "recipients", "cc", "bcc"],
		filters={
			"communication_type": "Communication",
			"communication_medium": "Email",
			"sent_or_received": "Sent",
			"creation": [">=", add_days(today(), -30)],
		},
		order_by="creation desc",
		limit=100,
	)

	for candidate in candidates:
		if _normalize_subject(candidate.subject) != normalized_subject:
			continue

		recipients = {
			email.lower()
			for field_value in (candidate.recipients, candidate.cc, candidate.bcc)
			for email in split_emails(field_value or "")
			if email
		}
		if sender_email in recipients:
			return candidate.name

	return None


def _normalize_subject(subject: str | None) -> str:
	if not subject:
		return ""

	return SUBJECT_PREFIX_PATTERN.sub("", subject).strip().lower()


def _reply_state(doc) -> tuple:
	return (
		doc.reference_doctype,
		doc.reference_name,
		doc.status,
		tuple(sorted((link.link_doctype, link.link_name) for link in doc.timeline_links or [])),
	)


def _has_timeline_link(doc, link_doctype: str, link_name: str) -> bool:
	return any(
		link.link_doctype == link_doctype and link.link_name == link_name
		for link in doc.timeline_links or []
	)


def _get_existing_business_reference(doc) -> tuple[str, str] | None:
	if (
		doc.reference_doctype
		and doc.reference_name
		and doc.reference_doctype != "Communication"
	):
		return doc.reference_doctype, doc.reference_name

	return None


def _get_business_reference_from_communication(communication_name: str) -> tuple[str, str] | None:
	reference = frappe.db.get_value(
		"Communication",
		communication_name,
		["reference_doctype", "reference_name"],
		as_dict=True,
	)
	if (
		reference
		and reference.reference_doctype
		and reference.reference_name
		and reference.reference_doctype != "Communication"
	):
		return reference.reference_doctype, reference.reference_name

	return None


def _get_lead_from_reply(doc) -> str | None:
	if doc.reference_doctype == "Communication" and doc.reference_name:
		if lead_name := _get_lead_from_communication(doc.reference_name):
			return lead_name

	if doc.in_reply_to:
		if doc.reference_doctype == "Lead" and doc.reference_name:
			return doc.reference_name
		return _get_lead_from_communication(doc.in_reply_to)

	return None


def _resolve_communication_name(communication_key: str | None) -> str | None:
	if not communication_key:
		return None

	if frappe.db.exists("Communication", communication_key):
		return communication_key

	return frappe.db.get_value("Communication", {"message_id": communication_key}, "name")


def _get_lead_from_communication(communication_key: str) -> str | None:
	communication_name = _resolve_communication_name(communication_key)
	if not communication_name:
		return None

	reference = frappe.db.get_value(
		"Communication", communication_name, ["reference_doctype", "reference_name"], as_dict=True
	)
	if reference and reference.reference_doctype == "Lead" and reference.reference_name:
		return reference.reference_name

	return frappe.db.get_value(
		"Communication Link", {"parent": communication_name, "link_doctype": "Lead"}, "link_name"
	)


def _is_interested_reply(content: str | None) -> bool:
	if not content:
		return False

	text = strip_html(content)
	text = REPLY_SPLIT_PATTERN.split(text)[0].strip()
	text = re.sub(r"\s+", " ", text).strip()
	if not text:
		return False

	if NEGATIVE_REPLY_PATTERN.search(text):
		return False

	return any(pattern.search(text) for pattern in INTEREST_REPLY_PATTERNS)


def _should_convert_lead_reply(doc) -> bool:
	parent_communication = _get_parent_communication_name(doc)
	if not parent_communication:
		return False

	if not _is_reply_subject(doc.subject):
		return False

	return _is_interested_reply(doc.text_content or doc.content)


def _is_reply_subject(subject: str | None) -> bool:
	if not subject:
		return False

	return bool(REPLY_SUBJECT_PATTERN.search(subject))


def _get_recent_received_reply_names(limit: int = 200) -> list[str]:
	return frappe.get_all(
		"Communication",
		filters={
			"communication_type": "Communication",
			"communication_medium": "Email",
			"sent_or_received": "Received",
			"creation": [">=", add_days(today(), -7)],
		},
		pluck="name",
		order_by="creation desc",
		limit=limit,
	)


def _get_or_create_opportunity(lead_name: str) -> dict:
	existing_opportunity = frappe.db.get_value(
		"Opportunity",
		{"opportunity_from": "Lead", "party_name": lead_name, "status": ["!=", "Lost"]},
		"name",
	)
	if existing_opportunity:
		return {"opportunity": existing_opportunity, "created": False}

	opportunity = make_opportunity(lead_name)
	if not opportunity.company:
		opportunity.company = _get_default_company(lead_name)
	if not opportunity.transaction_date:
		opportunity.transaction_date = today()
	if not opportunity.currency:
		opportunity.currency = frappe.get_cached_value("Company", opportunity.company, "default_currency")
	if not opportunity.opportunity_type:
		opportunity.opportunity_type = frappe.db.get_value(
			"Opportunity Type", {"name": "Sales"}, "name"
		) or frappe.db.get_value("Opportunity Type", {}, "name")

	opportunity.flags.ignore_permissions = True
	opportunity.insert(ignore_permissions=True)
	return {"opportunity": opportunity.name, "created": True}


def _get_default_company(lead_name: str) -> str:
	lead_company = frappe.db.get_value("Lead", lead_name, "company")
	if lead_company:
		return lead_company

	default_company = frappe.defaults.get_global_default("company")
	if default_company:
		return default_company

	company = frappe.db.get_value("Company", {}, "name")
	if not company:
		frappe.throw(_("No Company found. Please complete setup first."))

	return company
