import frappe

DEFAULTS_FIELD = "custom_aqiq_item_tax_defaults"


def get_company_tax_defaults(company):
	"""Return the company's Item Tax Default rows that have a template set."""
	if not company:
		return []
	company_doc = frappe.get_cached_doc("Company", company)
	return [r for r in (company_doc.get(DEFAULTS_FIELD) or []) if r.get("item_tax_template")]


def append_tax_defaults(item, defaults):
	"""Copy Item Tax Default rows into the Item's `taxes` table."""
	for row in defaults:
		item.append(
			"taxes",
			{
				"item_tax_template": row.item_tax_template,
				"tax_category": row.tax_category,
				"valid_from": row.valid_from,
				"minimum_net_rate": row.minimum_net_rate,
				"maximum_net_rate": row.maximum_net_rate,
			},
		)


def set_item_tax_defaults(doc, method=None):
	"""Fill a new Item's tax table from the default Company's Item Tax Defaults.

	Hooked on Item `before_insert`, so it only runs for new Items. Items that
	already come with tax rows (e.g. from a data import) are left untouched.
	"""
	if doc.get("taxes"):
		return

	company = frappe.defaults.get_global_default("company")
	append_tax_defaults(doc, get_company_tax_defaults(company))
