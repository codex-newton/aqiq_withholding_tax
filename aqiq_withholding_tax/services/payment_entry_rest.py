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

def payment_entry_on_submit(self, method):
    cost_center_dict = frappe._dict()
    for d in self.references:
        if self.party_type == "Customer":
            if d.custom_vat_allocated and d.reference_doctype == "Sales Invoice":
                # doc = frappe.new_doc("Withholding Records")
                # doc.customer = self.party
                # doc.sales_invoice = d.reference_name
                # doc.custom_withholding_amount = d.custom_vat_allocated
                # doc.payment_entry = self.name
                # doc.posting_date = self.posting_date
                # doc.save(ignore_permissions=True)
                pass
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
def create_jv(self, i, jv_type="VAT"):
    si = frappe.get_doc(i.reference_doctype, i.reference_name)
    doc = frappe.new_doc("Journal Entry")
    tims=frappe.get_doc("Purchase Invoice",i.reference_name)
    doc.title = "Withholding " + jv_type
    doc.posting_date = frappe.utils.getdate()
    doc.company = si.company
    doc.payment_entry = self.name
    doc.accounts = []
    # account = si.items[0].custom_withholding_vat_account
    accounts_dict = {}
    allocated = 0
    remaining = 0
    amount_left = flt(i.custom_vat_allocated)
    if jv_type == "Tax":
        amount_left = flt(i.custom_tax_allocated)
    for d in si.items:
        rem = flt(d.custom_withholding_vat_amount) - flt(d.custom_withholding_vat_amount_allocated)
        type_account = d.custom_withholding_vat_account
        to_update_field = "custom_withholding_vat_amount_allocated"
        already_allocated = flt(d.custom_withholding_vat_amount_allocated)
        if jv_type == "Tax":
            rem = flt(d.custom_withholding_tax_amount) - flt(
                d.custom_withholding_tax_amount_allocated
            )
            type_account = d.custom_withholding_tax_account
            to_update_field = "custom_withholding_tax_amount_allocated"
            already_allocated = flt(d.custom_withholding_tax_amount_allocated)
        if type_account and rem > 0:
            # allocated += rem
            if rem >= amount_left:
                rem = amount_left
            if accounts_dict.get(type_account):
                accounts_dict[type_account] += rem
            else:
                accounts_dict[type_account] = rem
            amount_left -= rem
            frappe.db.set_value(
                "Purchase Invoice Item",
                d.name,
                to_update_field,
                already_allocated + rem,
            )
    for key, val in accounts_dict.items():
        doc.append(
            "accounts",
            {
                "account": si.credit_to,
                "party_type": "Supplier",
                "party": si.supplier,
                "debit_in_account_currency": val,
                "reference_type": i.reference_doctype,
                "reference_name": i.reference_name,
                "custom_tims_cu_no":tims.custom_tims_cu_no,
                "project": self.project,
                "cost_center": self.cost_center,
            },
        )

        doc.append(
            "accounts",
            {
                "account": key,
                "credit_in_account_currency": val,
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
    try:
        # Attempt to fetch data related to withholding records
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
    if self.posted_dated_cheques:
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
