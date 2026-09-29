import frappe
from frappe.utils import getdate, flt, cint, date_diff, nowdate, now

from aqiq_withholding_tax.services.withholding import (
    get_precision,
    get_reference_withholding,
)


@frappe.whitelist()
def get_total_tax_per(template):
    doc = frappe.get_doc("Item Tax Template", template)
    per = 0
    for d in doc.taxes:
        per += flt(d.tax_rate)
    return per

@frappe.whitelist()
def get_item_wh(name, date=None, company=None, is_for=None):
    date = getdate(date)
    # Parameterised query (values are no longer formatted into the SQL string)
    child = frappe.db.sql(
        """select p.name, a.account, c.start_date, c.end_date, c.percentage, p.type from `tabItem Withholding Detail` c
		inner join `tabItem Withholding` p on p.name = c.parent
		inner join `tabItem Withholding Account` a on p.name = a.parent
		where p.name = %(name)s and %(date)s between c.start_date and c.end_date and a.company = %(company)s
		and a.is_for = %(is_for)s
		order by
		c.idx limit 1""",
        {"name": name, "date": date, "company": company, "is_for": is_for},
        as_dict=1,
    )
    for d in child:
        return d

@frappe.whitelist()
def get_item_vat_and_tax(item_code, date=None, company=None, is_for="Sales"):
    custom_withholding_tax = custom_withholding_vat = None
    custom_withholding_tax = frappe.db.get_value("Item", item_code, "custom_withholding_tax")
    custom_withholding_vat = frappe.db.get_value("Item", item_code, "custom_withholding_vat")
    data = {"tax": {}, "vat": {}}
    data["tax"] = get_item_wh(custom_withholding_tax, date, company, is_for)
    data["vat"] = get_item_wh(custom_withholding_vat, date, company, is_for)
    return data

def purchase_common_validate(self,method):
    self.custom_total_withholding_tax_amount = self.custom_total_withholding_vat_amount = include = 0
    # Round every item amount to currency precision and build the totals from
    # the rounded item amounts, so item amounts always add up to the totals
    # exactly (the Journal Entry is posted per item).
    precision = cint(self.precision("grand_total")) or get_precision()
    custom_withholding_exception = frappe.db.get_value(
        "Supplier", self.supplier, "custom_withholding_exception"
    )
    date_val = self.get("posting_date") or self.get("transaction_date")

    if self.get("department"):
        company = frappe.db.get_value("Department", self.department, "company")
        if company != self.company:
            frappe.throw(
                "Department {} doesnot belong to company {}".format(
                    self.department, self.company
                )
            )

    if self.get("cost_center"):
        company = frappe.db.get_value("Cost Center", self.cost_center, "company")
        if company != self.company:
            frappe.throw(
                "Division {} doesnot belong to company {}".format(
                    self.cost_center, self.company
                )
            )

    if self.get("project"):
        company = frappe.db.get_value("Project", self.project, "company")
        if company != self.company:
            frappe.throw(
                "Project {} doesnot belong to company {}".format(
                    self.project, self.company
                )
            )

    for d in self.items:

        # if not d.get("cost_center"): d.cost_center = self.get("cost_center")
        if self.get("project"):
            d.project = self.get("project")
        if self.get("cost_center"):
            d.cost_center = self.get("cost_center")
        d.custom_total_tax_percentage = 0
        # Clear amounts first so stale values never survive when withholding no
        # longer applies (tax template removed, supplier marked as exception...)
        d.custom_withholding_tax_amount = 0
        d.custom_withholding_vat_amount = 0
        if d.item_tax_template:
            d.custom_total_tax_percentage = get_total_tax_per(d.item_tax_template)

            if custom_withholding_exception == "No" and d.item_tax_template:

                data = get_item_vat_and_tax(
                    d.item_code, date_val, self.company, "Purchase"
                )

                if data:
                    if data.get("tax"):

                        d.custom_withholding_tax = data.get("tax").get("name")
                        d.custom_withholding_tax_account = data.get("tax").get("account")
                        d.custom_withholding_tax_percentage = flt(
                            data.get("tax").get("percentage")
                        )
                        d.custom_withholding_tax_amount = flt(
                            flt(d.net_amount) * (flt(data.get("tax").get("percentage")) / 100),
                            precision,
                        )
                        self.custom_total_withholding_tax_amount += flt(
                            d.custom_withholding_tax_amount
                        )

                    if data.get("vat"):

                        d.custom_withholding_vat = data.get("vat").get("name")
                        d.custom_withholding_vat_account = data.get("vat").get("account")
                        d.custom_withholding_vat_percentage = flt(
                            data.get("vat").get("percentage")
                        )
                        d.custom_withholding_vat_amount = flt(
                            flt(d.net_amount) * (flt(data.get("vat").get("percentage")) / 100),
                            precision,
                        )
                        self.custom_total_withholding_vat_amount += flt(
                            d.custom_withholding_vat_amount
                        )

    self.custom_total_withholding_tax_amount = flt(self.custom_total_withholding_tax_amount, precision)
    self.custom_total_withholding_vat_amount = flt(self.custom_total_withholding_vat_amount, precision)


def sales_invoice_validate(self, method):
    """
    Withholding VAT / tax a customer will deduct when paying this invoice.

    Only for customers ticked as *Withholding Agent*. Rates and accounts come
    from the item's Item Withholding records with *Is For = Sales* (same
    accounts as purchases, set up per company). Item amounts are rounded to
    currency precision and the totals are the sum of the rounded items.
    """
    precision = cint(self.precision("grand_total")) or get_precision()
    is_agent = cint(frappe.db.get_value("Customer", self.customer, "custom_withholding_agent"))
    date_val = self.get("posting_date")

    total_tax = total_vat = 0.0
    for d in self.items:
        # clear first so stale values never survive (template removed, customer no longer an agent...)
        for prefix in ("custom_withholding_tax", "custom_withholding_vat"):
            d.set(prefix, None)
            d.set(prefix + "_account", None)
            d.set(prefix + "_percentage", 0)
            d.set(prefix + "_amount", 0)

        if not (is_agent and d.item_tax_template) or cint(self.get("is_return")):
            continue

        data = get_item_vat_and_tax(d.item_code, date_val, self.company, "Sales") or {}
        for key, prefix in (("tax", "custom_withholding_tax"), ("vat", "custom_withholding_vat")):
            row = data.get(key)
            if not row:
                continue
            amount = flt(flt(d.net_amount) * flt(row.get("percentage")) / 100, precision)
            d.set(prefix, row.get("name"))
            d.set(prefix + "_account", row.get("account"))
            d.set(prefix + "_percentage", flt(row.get("percentage")))
            d.set(prefix + "_amount", amount)
            if key == "tax":
                total_tax += amount
            else:
                total_vat += amount

    self.custom_total_withholding_tax_amount = flt(total_tax, precision)
    self.custom_total_withholding_vat_amount = flt(total_vat, precision)


@frappe.whitelist()
def get_withholding_tax(sales_invoice, voucher_type="Sales Invoice"):
    """
    Withholding figures for one invoice / order (used when a Payment Entry is
    made from the invoice). Same keys as before, now computed by the shared
    precision-safe logic, so partial payments and rounding are handled.
    """
    precision = get_precision()
    w = get_reference_withholding(voucher_type, sales_invoice, precision)

    d = frappe._dict()
    d.total = w.grand_total
    d.actual_total = flt(w.grand_total - w.total_vat - w.total_tax, precision)
    d.paid = flt(w.grand_total - w.outstanding, precision)
    # cash still to pay / receive after withholding
    d.outstanding_amount = w.cash_outstanding
    d.out_per = (w.cash_outstanding / d.actual_total) if d.actual_total else 0
    d.custom_vat_withholding = w.total_vat
    d.custom_tax_withholding = w.total_tax
    # withholding still to be posted on this document
    d.custom_vat_allocated = w.remaining_vat
    d.custom_tax_allocated = w.remaining_tax
    d.paid_amount = w.cash_outstanding
    d.custom_final_total = flt(d.paid_amount + d.custom_vat_allocated + d.custom_tax_allocated, precision)
    return d
