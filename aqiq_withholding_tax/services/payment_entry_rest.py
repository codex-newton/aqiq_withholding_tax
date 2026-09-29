from __future__ import unicode_literals
from erpnext.accounts.doctype.payment_entry.payment_entry import PaymentEntry,get_orders_to_be_billed, split_invoices_based_on_payment_terms
from erpnext.accounts.utils import get_held_invoices


import json

import frappe
from frappe import ValidationError, _, scrub, throw
from frappe.utils import cint, comma_or, flt, getdate, nowdate
from six import iteritems, string_types

import erpnext
from erpnext.accounts.doctype.bank_account.bank_account import (
	get_bank_account_details,
	get_party_bank_account,
)
from erpnext.accounts.doctype.invoice_discounting.invoice_discounting import (
	get_party_account_based_on_invoice_discounting,
)
from erpnext.accounts.doctype.journal_entry.journal_entry import get_default_bank_cash_account
from erpnext.accounts.doctype.tax_withholding_category.tax_withholding_category import (
	get_party_tax_withholding_details,
)
from erpnext.accounts.general_ledger import make_gl_entries
from erpnext.accounts.party import get_party_account
from erpnext.accounts.utils import get_account_currency, get_balance_on, get_outstanding_invoices
from erpnext.controllers.accounts_controller import (
	AccountsController,
	get_supplier_block_status,
	validate_taxes_and_charges,
)

from erpnext.setup.utils import get_exchange_rate

from aqiq_withholding_tax.services.withholding import get_precision, get_tolerance

def payment_entry_on_submit(self, method):
    cost_center_dict = frappe._dict()
    for d in self.references:
        if self.party_type == "Customer":
            if d.reference_doctype == "Sales Invoice":
                if d.custom_vat_allocated:
                    create_jv(self, d, "VAT")
                if d.custom_tax_allocated:
                    create_jv(self, d, "Tax")
        elif self.party_type == "Supplier":
            if d.reference_doctype == "Purchase Invoice":
                if d.custom_vat_allocated:
                    create_jv(self, d, "VAT")
                if d.custom_tax_allocated:
                    create_jv(self, d, "Tax")
        ref_doc = frappe.get_doc(d.reference_doctype, d.reference_name)
        if d.reference_doctype not in ["Journal Entry", "Employee Advance"]:
            for i in ref_doc.get("items", []):
                cost_center = i.get("cost_center")
                if not cost_center:
                    cost_center = ref_doc.get("cost_center")
                if cost_center != self.cost_center:
                    total = ref_doc.get("rounded_total") or ref_doc.get("grand_total")
                    per_paying = flt(d.allocated_amount) / flt(total)
                    if cost_center_dict.get(cost_center):
                        cost_center_dict[cost_center] += (
                            flt(i.get("net_amount")) * per_paying
                        )
                    else:
                        cost_center_dict[cost_center] = (
                            flt(i.get("net_amount")) * per_paying
                        )
def _withholding_fields(jv_type):
    """(amount field, allocated field, account field) on Purchase Invoice Item."""
    if jv_type == "Tax":
        return (
            "custom_withholding_tax_amount",
            "custom_withholding_tax_amount_allocated",
            "custom_withholding_tax_account",
        )
    return (
        "custom_withholding_vat_amount",
        "custom_withholding_vat_amount_allocated",
        "custom_withholding_vat_account",
    )


def create_jv(self, i, jv_type="VAT"):
    precision = get_precision()
    tol = get_tolerance(precision)
    si = frappe.get_doc(i.reference_doctype, i.reference_name)
    is_sales = i.reference_doctype == "Sales Invoice"
    item_doctype = "Sales Invoice Item" if is_sales else "Purchase Invoice Item"
    doc = frappe.new_doc("Journal Entry")
    tims = si
    doc.title = "Withholding " + jv_type
    # Withholding is recognised on the payment date, not the day of submission
    doc.posting_date = self.posting_date or frappe.utils.getdate()
    doc.company = si.company
    doc.payment_entry = self.name
    if frappe.get_meta("Journal Entry").has_field("custom_payment_entry"):
        doc.custom_payment_entry = self.name
    if frappe.get_meta("Journal Entry").has_field("custom_tims_cu_no"):
        doc.custom_tims_cu_no = tims.get("custom_tims_cu_no")
    doc.user_remark = "Withholding {0} on {1} {2} paid via Payment Entry {3}".format(
        jv_type, i.reference_doctype, i.reference_name, self.name
    )
    doc.accounts = []
    # account = si.items[0].custom_withholding_vat_account
    accounts_dict = {}
    item_allocations = {}

    amount_field, to_update_field, account_field = _withholding_fields(jv_type)
    amount_left = flt(i.custom_vat_allocated, precision)
    if jv_type == "Tax":
        amount_left = flt(i.custom_tax_allocated, precision)

    if amount_left <= tol:
        return

    # 1. Spread the amount over the items that still have withholding open
    last_allocated_item = last_account_item = None
    for d in si.get("items") or []:
        type_account = d.get(account_field)
        if not type_account:
            continue
        last_account_item = d
        already_allocated = flt(d.get(to_update_field), precision)
        rem = flt(flt(d.get(amount_field)) - already_allocated, precision)
        if rem <= tol or amount_left <= tol:
            continue
        take = min(rem, amount_left)
        accounts_dict[type_account] = flt(accounts_dict.get(type_account, 0) + take, precision)
        item_allocations[d.name] = flt(already_allocated + take, precision)
        amount_left = flt(amount_left - take, precision)
        last_allocated_item = d

    # 2. Rounding residual (e.g. items rounded to whole numbers on older
    #    invoices while the invoice total kept decimals): post it on the last
    #    withholding item so the FULL amount always reaches the ledger.
    if amount_left > tol:
        last_item = last_allocated_item or last_account_item
        if not last_item:
            frappe.throw(
                _("Cannot post Withholding {0} of {1} for {2} {3}: none of its items has a Withholding {0} Account.").format(
                    jv_type, frappe.bold(amount_left), i.reference_doctype, frappe.bold(i.reference_name)
                ),
                title=_("Missing Withholding Account"),
            )
        type_account = last_item.get(account_field)
        accounts_dict[type_account] = flt(accounts_dict.get(type_account, 0) + amount_left, precision)
        item_allocations[last_item.name] = flt(
            item_allocations.get(last_item.name, flt(last_item.get(to_update_field))) + amount_left,
            precision,
        )
        amount_left = 0

    for item_name, value in item_allocations.items():
        frappe.db.set_value(item_doctype, item_name, to_update_field, value)

    for key, val in accounts_dict.items():
        if flt(val, precision) <= tol:
            continue
        # Purchase: Dr supplier / Cr withholding account (we withheld, it is payable).
        # Sales:    Dr withholding account / Cr customer (customer withheld, it is claimable).
        party_row = {
            "account": si.debit_to if is_sales else si.credit_to,
            "party_type": "Customer" if is_sales else "Supplier",
            "party": si.customer if is_sales else si.supplier,
            "credit_in_account_currency" if is_sales else "debit_in_account_currency": val,
            "reference_type": i.reference_doctype,
            "reference_name": i.reference_name,
            "project": self.project,
            "cost_center": self.cost_center,
        }
        if not is_sales:
            party_row["custom_tims_cu_no"] = tims.get("custom_tims_cu_no")
        doc.append("accounts", party_row)

        doc.append(
            "accounts",
            {
                "account": key,
                "debit_in_account_currency" if is_sales else "credit_in_account_currency": val,
                "project": self.project,
                "cost_center": self.cost_center,
            },
        )

    if doc.accounts:
        doc.save(ignore_permissions=True)
        doc.submit()
        
        

@frappe.whitelist()
def get_outstanding_reference_documents(args):

    if isinstance(args, string_types):
        args = json.loads(args)

    if args.get('party_type') == 'Member':
        return

    # confirm that Supplier is not blocked
    if args.get('party_type') == 'Supplier':
        supplier_status = get_supplier_block_status(args['party'])
        if supplier_status['on_hold']:
            if supplier_status['hold_type'] == 'All':
                return []
            elif supplier_status['hold_type'] == 'Payments':
                if not supplier_status['release_date'] or getdate(nowdate()) <= supplier_status['release_date']:
                    return []

    party_account_currency = get_account_currency(args.get("party_account"))
    company_currency = frappe.get_cached_value('Company',  args.get("company"),  "default_currency")

    # Get negative outstanding sales /purchase invoices
    negative_outstanding_invoices = []
    if args.get("party_type") not in ["Student", "Employee"] and not args.get("voucher_no"):
        negative_outstanding_invoices = get_negative_outstanding_invoices(args.get("party_type"), args.get("party"),
            args.get("party_account"), args.get("company"), party_account_currency, company_currency)

    # Get positive outstanding sales /purchase invoices/ Fees
    condition = ""
    if args.get("voucher_type") and args.get("voucher_no"):
        condition = " and voucher_type={0} and voucher_no={1}"\
            .format(frappe.db.escape(args["voucher_type"]), frappe.db.escape(args["voucher_no"]))

    # Add cost center condition
    if args.get("cost_center"):
        condition += " and cost_center='%s'" % args.get("cost_center")

    date_fields_dict = {
        'posting_date': ['from_posting_date', 'to_posting_date'],
        'due_date': ['from_due_date', 'to_due_date']
    }

    for fieldname, date_fields in date_fields_dict.items():
        if args.get(date_fields[0]) and args.get(date_fields[1]):
            condition += " and {0} between '{1}' and '{2}'".format(fieldname,
                args.get(date_fields[0]), args.get(date_fields[1]))

    if args.get("company"):
        condition += " and company = {0}".format(frappe.db.escape(args.get("company")))

    outstanding_invoices = get_outstanding_invoices(args.get("party_type"), args.get("party"),
        args.get("party_account"), filters=args, condition=condition)

    company=args.get("company")
    outstanding_invoices = split_invoices_based_on_payment_terms(outstanding_invoices,company)

    for d in outstanding_invoices:
        d["exchange_rate"] = 1
        if party_account_currency != company_currency:
            if d.voucher_type in ("Sales Invoice", "Purchase Invoice", "Expense Claim"):
                d["exchange_rate"] = frappe.db.get_value(d.voucher_type, d.voucher_no, "conversion_rate")
            elif d.voucher_type == "Journal Entry":
                d["exchange_rate"] = get_exchange_rate(
                    party_account_currency, company_currency, d.posting_date
                )
        if d.voucher_type in ("Purchase Invoice"):
            d["bill_no"] = frappe.db.get_value(d.voucher_type, d.voucher_no, "bill_no")

    # Get all SO / PO which are not fully billed or aginst which full advance not paid
    orders_to_be_billed = []
    if (args.get("party_type") != "Student"):
        orders_to_be_billed =  get_orders_to_be_billed(args.get("posting_date"),args.get("party_type"),
            args.get("party"), args.get("company"), party_account_currency, company_currency, filters=args)

    data = negative_outstanding_invoices + outstanding_invoices + orders_to_be_billed

    if not data:
        frappe.msgprint(_("No outstanding invoices found for the {0} {1} which qualify the filters you have specified.")
            .format(args.get("party_type").lower(), frappe.bold(args.get("party"))))

    return data


def get_outstanding_invoices(party_type, party, account, condition=None, filters=None):
    outstanding_invoices = []
    precision = frappe.get_precision("Sales Invoice", "outstanding_amount") or 2

    if account:
        root_type, account_type = frappe.get_cached_value("Account", account, ["root_type", "account_type"])
        party_account_type = "Receivable" if root_type == "Asset" else "Payable"
        party_account_type = account_type or party_account_type
    else:
        party_account_type = erpnext.get_party_account_type(party_type)

    if party_account_type == 'Receivable':
        dr_or_cr = "debit_in_account_currency - credit_in_account_currency"
        payment_dr_or_cr = "credit_in_account_currency - debit_in_account_currency"
    else:
        dr_or_cr = "credit_in_account_currency - debit_in_account_currency"
        payment_dr_or_cr = "debit_in_account_currency - credit_in_account_currency"

    held_invoices = get_held_invoices(party_type, party)

    invoice_list = frappe.db.sql("""
        select
            voucher_no, voucher_type, posting_date, due_date,
            ifnull(sum({dr_or_cr}), 0) as invoice_amount,
            account_currency as currency
        from
            `tabGL Entry`
        where
            party_type = %(party_type)s and party = %(party)s
            and account = %(account)s and {dr_or_cr} > 0
            and is_cancelled=0
            {condition}
            and ((voucher_type = 'Journal Entry'
                    and (against_voucher = '' or against_voucher is null))
                or (voucher_type not in ('Journal Entry', 'Payment Entry')))
        group by voucher_type, voucher_no
        order by posting_date, name""".format(
            dr_or_cr=dr_or_cr,
            condition=condition or ""
        ), {
            "party_type": party_type,
            "party": party,
            "account": account,
        }, as_dict=True)

    payment_entries = frappe.db.sql("""
        select against_voucher_type, against_voucher,
            ifnull(sum({payment_dr_or_cr}), 0) as payment_amount
        from `tabGL Entry`
        where party_type = %(party_type)s and party = %(party)s
            and account = %(account)s
            and {payment_dr_or_cr} > 0
            and against_voucher is not null and against_voucher != ''
            and is_cancelled=0
        group by against_voucher_type, against_voucher
    """.format(payment_dr_or_cr=payment_dr_or_cr), {
        "party_type": party_type,
        "party": party,
        "account": account
    }, as_dict=True)

    pe_map = frappe._dict()
    for d in payment_entries:
        pe_map.setdefault((d.against_voucher_type, d.against_voucher), d.payment_amount)

    for d in invoice_list:
        payment_amount = pe_map.get((d.voucher_type, d.voucher_no), 0)
        outstanding_amount = flt(d.invoice_amount - payment_amount, precision)
        vat_withholding = tax_withholding = 0
        if d.voucher_type in ("Sales Invoice","Purchase Invoice", "Sales Order"):
            vat_withholding, tax_withholding = frappe.db.get_value(d.voucher_type, d.voucher_no, ["custom_total_withholding_vat_amount", "custom_total_withholding_tax_amount"]) or [0,0]
        if outstanding_amount > 0.5 / (10**precision):
            if (filters and filters.get("outstanding_amt_greater_than") and
                not (outstanding_amount >= filters.get("outstanding_amt_greater_than") and
                outstanding_amount <= filters.get("outstanding_amt_less_than"))):
                continue

            # per_allocated = outstanding_amount*

            if not d.voucher_type == "Purchase Invoice" or d.voucher_no not in held_invoices:
                outstanding_invoices.append(
                    frappe._dict({
                        'voucher_no': d.voucher_no,
                        'voucher_type': d.voucher_type,
                        'posting_date': d.posting_date,
                        'invoice_amount': flt(d.invoice_amount),
                        'payment_amount': payment_amount,
                        'outstanding_amount': outstanding_amount,
                        'due_date': d.due_date,
                        'currency': d.currency,
                        'custom_vat_withholding': vat_withholding,
                        'custom_vat_allocated': vat_withholding,
                        'custom_tax_withholding': tax_withholding,
                        'custom_tax_allocated': tax_withholding,
                    })
                )

    outstanding_invoices = sorted(outstanding_invoices, key=lambda k: k['due_date'] or getdate(nowdate()))
    return outstanding_invoices
def payment_entry_on_cancel(self, method):
    # Cancel the withholding Journal Entries raised by this Payment Entry.
    # Deliberately NOT inside the try/except below: if this fails the cancel
    # must fail too, otherwise the invoice keeps a withholding credit with no
    # payment behind it.
    cancel_withholding_journal_entries(self)

    try:
        # Attempt to fetch data related to withholding records
        data = []
        if frappe.db.table_exists("Withholding Records"):
            data = frappe.db.sql(
                "select name from `tabWithholding Records` where payment_entry = %s", (self.name,)
            )
        
        # Check if data exists and handle deletion
        if data:
            for d in data:
                try:
                    frappe.delete_doc("Withholding Records", d[0])
                except frappe.exceptions.DoesNotExistError:
                    frappe.log_error(f"Record {d[0]} not found for deletion.")
                except Exception as e:
                    frappe.log_error(f"Error deleting withholding record {d[0]}: {str(e)}")
        
        # Attempt to update the PT cheque status
        try:
            update_pt_cheque_status(self)
        except Exception as e:
            frappe.log_error(f"Error updating PT cheque status for {self.name}: {str(e)}")

    except Exception as e:
        frappe.log_error(f"Error in payment_entry_on_cancel for {self.name}: {str(e)}")
	
def update_pt_cheque_status(self):
    if self.get("posted_dated_cheques"):
        status = "Pending"
        if self.docstatus == 0:
            status = "Payment Entry Created"
        elif self.docstatus == 1:
            status = "Payment Entry Submitted"
        elif self.docstatus == 2:
            status = "Pending"
        frappe.db.set_value(
            "Posted Dated Cheques", self.posted_dated_cheques, "status", status
        )
	    
def get_negative_outstanding_invoices(party_type, party, party_account,
    party_account_currency, company_currency, cost_center=None, condition=None):
    voucher_type = "Sales Invoice" if party_type == "Customer" else "Purchase Invoice"
    supplier_condition = ""
    if voucher_type == "Purchase Invoice":
        supplier_condition = " and (release_date is null or release_date <= CURDATE())"
    if party_account_currency == company_currency:
        grand_total_field = "base_grand_total"
        rounded_total_field = "base_rounded_total"
    else:
        grand_total_field = "grand_total"
        rounded_total_field = "rounded_total"

    return frappe.db.sql("""
        select
            "{voucher_type}" as voucher_type, name as voucher_no,
            if({rounded_total_field}, {rounded_total_field}, {grand_total_field}) as invoice_amount,
            outstanding_amount, posting_date,
            due_date, conversion_rate as exchange_rate
        from
            `tab{voucher_type}`
        where
            {party_type} = %s and {party_account} = %s and docstatus = 1 and
            outstanding_amount < 0
             {supplier_condition}
             {condition}
         order by
             posting_date, name
        """.format(**{
            "supplier_condition": supplier_condition or "",
            "condition": condition or "",
            "rounded_total_field": rounded_total_field,
            "grand_total_field": grand_total_field,
            "voucher_type": voucher_type,
            "party_type": scrub(party_type),
            "party_account": "debit_to" if party_type == "Customer" else "credit_to",
            "cost_center": cost_center
        }), (party, party_account), as_dict=True)


# ---------------------------------------------------------------------------
# Withholding Journal Entry cancellation
# ---------------------------------------------------------------------------

# Older withholding Journal Entries were posted without a link to their
# Payment Entry. They are matched on: same company, supplier and invoice, same
# title ("Withholding VAT" / "Withholding Tax"), same amount, and posted within
# this window of the Payment Entry's own ledger entries (both were created in
# the same submit).
LEGACY_MATCH_WINDOW_SECONDS = 600


def _has_payment_entry_link():
    return frappe.get_meta("Journal Entry").has_field("custom_payment_entry")


def _payment_entry_posted_at(payment_entry_name):
    """When the Payment Entry was submitted: creation of its first GL Entry."""
    res = frappe.db.sql(
        """select min(creation) from `tabGL Entry`
        where voucher_type = 'Payment Entry' and voucher_no = %s""",
        payment_entry_name,
    )
    return res[0][0] if res else None


def find_legacy_withholding_journal_entries(payment_entry):
    """Unlinked (pre-update) withholding Journal Entries that belong to this Payment Entry."""
    precision = get_precision()
    tol = get_tolerance(precision)
    posted_at = _payment_entry_posted_at(payment_entry.name)
    if not posted_at or payment_entry.get("party_type") != "Supplier":
        return []

    link_condition = "and ifnull(je.custom_payment_entry, '') = ''" if _has_payment_entry_link() else ""
    found = []
    for row in payment_entry.get("references") or []:
        if row.reference_doctype != "Purchase Invoice":
            continue
        for jv_type, field in (("VAT", "custom_vat_allocated"), ("Tax", "custom_tax_allocated")):
            amount = flt(row.get(field), precision)
            if amount <= tol:
                continue
            candidates = frappe.db.sql(
                """
                select je.name,
                    max(abs(timestampdiff(SECOND, %(posted_at)s, je.creation))) as gap,
                    sum(jea.debit_in_account_currency) as amount
                from `tabJournal Entry` je
                inner join `tabJournal Entry Account` jea on jea.parent = je.name
                where je.docstatus = 1
                    and je.company = %(company)s
                    and je.title = %(title)s
                    {link_condition}
                    and jea.party_type = 'Supplier' and jea.party = %(party)s
                    and jea.reference_type = 'Purchase Invoice'
                    and jea.reference_name = %(invoice)s
                    and abs(timestampdiff(SECOND, %(posted_at)s, je.creation)) <= %(window)s
                group by je.name
                order by gap asc
                """.format(link_condition=link_condition),
                {
                    "posted_at": posted_at,
                    "company": payment_entry.company,
                    "title": "Withholding " + jv_type,
                    "party": payment_entry.party,
                    "invoice": row.reference_name,
                    "window": LEGACY_MATCH_WINDOW_SECONDS,
                },
                as_dict=True,
            )
            candidates = [c for c in candidates if c.name not in found]
            # exact amount first; otherwise the closest in time that is not
            # larger (older entries were often posted a few cents short)
            exact = [c for c in candidates if abs(flt(c.amount, precision) - amount) <= tol]
            short = [c for c in candidates if flt(c.amount, precision) <= amount + tol]
            match = (exact or short or [None])[0]
            if match:
                found.append(match.name)
    return found


def cancel_withholding_journal_entries(payment_entry):
    """
    Cancel every submitted withholding Journal Entry raised by this Payment
    Entry, so cancelling the payment fully reverts the withholding:
      * entries linked through "Withholding Payment Entry" (posted by this app)
      * older entries posted before that link existed (matched, then linked)
    Cancelling each entry reverses its GL postings and releases the withholding
    on the invoice items (journal_entry_on_cancel).
    """
    names = []
    if _has_payment_entry_link():
        names = frappe.get_all(
            "Journal Entry",
            filters={"custom_payment_entry": payment_entry.name, "docstatus": 1},
            pluck="name",
        )
    legacy = [n for n in find_legacy_withholding_journal_entries(payment_entry) if n not in names]

    cancelled = []
    for name in names + legacy:
        jv = frappe.get_doc("Journal Entry", name)
        if name in legacy:
            if _has_payment_entry_link():
                jv.db_set("custom_payment_entry", payment_entry.name, update_modified=False)
            jv.flags.withholding_payment_entry = payment_entry.name
        jv.flags.ignore_permissions = True
        jv.cancel()
        cancelled.append(name)

    if cancelled:
        frappe.msgprint(
            _("Withholding Journal Entries cancelled: {0}").format(
                ", ".join(frappe.bold(n) for n in cancelled)
            ),
            alert=True,
            indicator="orange",
        )


def link_legacy_withholding_journal_entries(payment_entry_name):
    """Link older withholding Journal Entries to their (submitted) Payment Entry."""
    if not _has_payment_entry_link():
        return []
    pe = frappe.get_doc("Payment Entry", payment_entry_name)
    names = find_legacy_withholding_journal_entries(pe)
    for name in names:
        frappe.db.set_value("Journal Entry", name, "custom_payment_entry", pe.name, update_modified=False)
    return names


def journal_entry_on_cancel(self, method):
    """
    When a withholding Journal Entry is cancelled (from its Payment Entry or on
    its own, e.g. "Cancel All" on linked documents), release the withholding
    it had consumed on the Purchase Invoice items, so the next payment can
    withhold it again.
    """
    if not (self.get("custom_payment_entry") or self.flags.get("withholding_payment_entry")):
        return
    jv_type = "Tax" if (self.title or "").strip().endswith("Tax") else "VAT"
    reverse_withholding_allocation(self, jv_type)


def reverse_withholding_allocation(jv, jv_type="VAT"):
    precision = get_precision()
    tol = get_tolerance(precision)
    amount_field, allocated_field, account_field = _withholding_fields(jv_type)

    invoices = {
        (row.reference_type, row.reference_name)
        for row in jv.accounts
        if row.reference_type in ("Purchase Invoice", "Sales Invoice") and row.reference_name
    }
    # withholding account rows carry no reference: credit on purchases, debit on sales
    credits = {}
    for row in jv.accounts:
        amount = flt(row.credit_in_account_currency) + flt(row.debit_in_account_currency)
        if not row.reference_type and amount > 0:
            credits[row.account] = flt(credits.get(row.account, 0) + amount, precision)

    for invoice_doctype, invoice in invoices:
        item_doctype = invoice_doctype + " Item"
        items = frappe.get_all(
            item_doctype,
            filters={"parent": invoice, "parenttype": invoice_doctype},
            fields=["name", "idx", account_field, allocated_field],
            order_by="idx desc",
        )
        allocated = {d.name: flt(d.get(allocated_field), precision) for d in items}

        for account, amount in credits.items():
            # release from the same account first, last item first (reverse of posting order)
            for d in items:
                if amount <= tol:
                    break
                if d.get(account_field) != account or allocated[d.name] <= tol:
                    continue
                take = min(allocated[d.name], amount)
                allocated[d.name] = flt(allocated[d.name] - take, precision)
                amount = flt(amount - take, precision)
            # anything left (legacy data): release from any item of this type
            for d in items:
                if amount <= tol:
                    break
                if allocated[d.name] <= tol:
                    continue
                take = min(allocated[d.name], amount)
                allocated[d.name] = flt(allocated[d.name] - take, precision)
                amount = flt(amount - take, precision)

        for d in items:
            if abs(allocated[d.name] - flt(d.get(allocated_field), precision)) > tol:
                frappe.db.set_value(item_doctype, d.name, allocated_field, allocated[d.name])
