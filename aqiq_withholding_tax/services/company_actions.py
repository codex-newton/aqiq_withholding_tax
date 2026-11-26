import frappe
from frappe import _

from aqiq_withholding_tax.services.item_tax_default import (
	append_tax_defaults,
	get_company_tax_defaults,
)


@frappe.whitelist()
def refetch_item_taxes(company):
	"""Queue a background job to fill tax defaults on Items that have none.

	Called from the "Refetch Item Taxes" button on the Company form.
	"""
	if not company:
		frappe.throw(_("Company is required."))

	if not frappe.db.exists("Company", company):
		frappe.throw(_("Company {0} not found.").format(company))

	frappe.enqueue(
		"aqiq_withholding_tax.services.company_actions.run_refetch_item_taxes",
		queue="long",
		timeout=3600,
		company=company,
		user=frappe.session.user,
	)

	return _(
		"Refetch queued. Items without taxes will get the company tax defaults in the background. "
		"Items that already have taxes are left as they are."
	)


def run_refetch_item_taxes(company, user=None):
	"""Background worker: fill the company's tax defaults on Items that have none.

	Items that already have tax rows keep them, so manual per-item edits are never lost.
	"""
	defaults = get_company_tax_defaults(company)
	if not defaults:
		_notify(user, _("Company {0} has no Item Tax Defaults to apply.").format(company))
		return

	with_taxes = set(
		frappe.get_all("Item Tax", filters={"parenttype": "Item"}, pluck="parent", distinct=True)
	)
	item_names = [name for name in frappe.get_all("Item", pluck="name") if name not in with_taxes]

	updated = 0
	for item_name in item_names:
		item = frappe.get_doc("Item", item_name)
		if item.get("taxes"):
			continue  # gained taxes since the list was read

		append_tax_defaults(item, defaults)
		item.save(ignore_permissions=True)
		updated += 1

		if updated % 200 == 0:
			frappe.db.commit()  # checkpoint long runs

	frappe.db.commit()
	_notify(
		user,
		_("Filled tax defaults on {0} item(s); {1} item(s) that already had taxes were skipped.").format(
			updated, len(with_taxes)
		),
	)


def _notify(user, message):
	"""Send a desk message to the user who started the job."""
	if not user:
		return
	frappe.publish_realtime(
		"msgprint",
		{"message": message, "title": _("Item Taxes"), "indicator": "green"},
		user=user,
	)
