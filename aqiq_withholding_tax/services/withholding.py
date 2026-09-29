"""
Shared withholding VAT / withholding tax calculations for Payment Entries.

Single source of truth used by:
  * the Payment Entry form script (via ``get_payment_entry_withholding``)
  * the Payment Entry ``validate`` hook (``payment_entry_validate``)
  * the legacy ``aqiq_withholding_tax.services.rest.get_withholding_tax`` API

Conventions
-----------
* ``allocated_amount`` on a Payment Entry Reference is the CASH part paid to /
  received from the party. The withholding part is settled separately by a
  Journal Entry created on submit (see ``payment_entry_rest.create_jv``).
* Every amount is rounded to the currency precision at each step so that the
  cash + withholding for an invoice always add up to its outstanding amount
  exactly, with no trailing decimals left behind.
"""

import json

import frappe
from frappe import _
from frappe.utils import cint, flt
from frappe.model.meta import get_field_precision

SUPPORTED_REFERENCE_DOCTYPES = ("Purchase Invoice", "Sales Invoice", "Sales Order")


# ---------------------------------------------------------------------------
# Precision helpers
# ---------------------------------------------------------------------------

def get_precision():
    """Currency precision used for all withholding amounts."""
    # the precision of the withholding fields themselves (2 decimals)
    try:
        df = frappe.get_meta("Payment Entry Reference").get_field("custom_vat_allocated")
        return cint(df.precision) if df and df.precision not in (None, "") else 2
    except Exception:
        return 2


def get_tolerance(precision=None):
    """Half of the smallest currency unit, e.g. 0.005 for 2 decimals."""
    precision = get_precision() if precision is None else precision
    return 0.5 / (10 ** precision)


# ---------------------------------------------------------------------------
# Reference (invoice / order) level figures
# ---------------------------------------------------------------------------

def get_reference_withholding(reference_doctype, reference_name, precision=None):
    """
    Withholding position of one invoice / order as it stands in the database.

    Returns a dict with:
      grand_total       rounded_total (or grand_total) of the document
      outstanding       amount still open on the document
      total_vat/tax     total withholding VAT / tax on the document
      remaining_vat/tax withholding not yet posted by a submitted Payment Entry
      cash_outstanding  outstanding minus remaining withholding (cash still due)
    """
    precision = get_precision() if precision is None else precision
    out = frappe._dict(
        grand_total=0.0,
        outstanding=0.0,
        total_vat=0.0,
        total_tax=0.0,
        remaining_vat=0.0,
        remaining_tax=0.0,
        cash_outstanding=0.0,
    )

    if reference_doctype not in SUPPORTED_REFERENCE_DOCTYPES or not reference_name:
        return out

    doc = frappe.get_doc(reference_doctype, reference_name)

    grand_total = flt(doc.get("rounded_total") or doc.get("grand_total"), precision)
    if reference_doctype == "Sales Order":
        outstanding = flt(grand_total - flt(doc.get("advance_paid")), precision)
    else:
        outstanding = flt(doc.get("outstanding_amount"), precision)

    total_vat = flt(doc.get("custom_total_withholding_vat_amount"), precision)
    total_tax = flt(doc.get("custom_total_withholding_tax_amount"), precision)

    if reference_doctype in ("Purchase Invoice", "Sales Invoice"):
        # Exact: what has actually been posted by withholding Journal Entries
        posted_vat = sum(flt(i.get("custom_withholding_vat_amount_allocated")) for i in doc.get("items") or [])
        posted_tax = sum(flt(i.get("custom_withholding_tax_amount_allocated")) for i in doc.get("items") or [])
        remaining_vat = flt(total_vat - posted_vat, precision)
        remaining_tax = flt(total_tax - posted_tax, precision)
    else:
        # No per-item tracking on Sales Orders: proportional to what is still open
        ratio = (outstanding / grand_total) if grand_total else 0
        remaining_vat = flt(total_vat * ratio, precision)
        remaining_tax = flt(total_tax * ratio, precision)

    # Nothing can be withheld on a settled / negative document, and never more
    # than what is still outstanding on it.
    open_amount = max(outstanding, 0.0)
    remaining_vat = flt(min(max(remaining_vat, 0.0), open_amount), precision)
    remaining_tax = flt(min(max(remaining_tax, 0.0), open_amount - remaining_vat), precision)

    out.update(
        grand_total=grand_total,
        outstanding=outstanding,
        total_vat=total_vat,
        total_tax=total_tax,
        remaining_vat=remaining_vat,
        remaining_tax=remaining_tax,
        cash_outstanding=flt(open_amount - remaining_vat - remaining_tax, precision),
    )
    return out


def allocate_withholding(allocated_amount, remaining_vat, remaining_tax, cash_outstanding, precision=None):
    """
    Withholding VAT and tax that go with a cash allocation.

    * Full settlement (cash >= cash still due): all remaining withholding is
      taken, so nothing is ever left behind because of rounding.
    * Partial settlement: pro-rata to the cash still due, rounded to precision.
    """
    precision = get_precision() if precision is None else precision
    tol = get_tolerance(precision)

    allocated = flt(allocated_amount, precision)
    remaining_vat = flt(remaining_vat, precision)
    remaining_tax = flt(remaining_tax, precision)
    cash_outstanding = flt(cash_outstanding, precision)

    if allocated <= tol or (remaining_vat + remaining_tax) <= tol:
        return 0.0, 0.0

    if cash_outstanding <= tol or allocated >= cash_outstanding - tol:
        return remaining_vat, remaining_tax

    ratio = allocated / cash_outstanding
    vat = flt(min(remaining_vat * ratio, remaining_vat), precision)
    tax = flt(min(remaining_tax * ratio, remaining_tax), precision)
    return vat, tax


# ---------------------------------------------------------------------------
# Payment Entry level calculation
# ---------------------------------------------------------------------------

def _row_key(row):
    return row.get("name") or str(row.get("idx"))


def calculate_payment_entry_withholding(references, precision=None):
    """
    Calculate withholding for every supported reference row.

    Rows for the same invoice (e.g. split by payment terms) share one running
    balance, so withholding is never counted twice.

    Rows flagged ``custom_manual_withholding`` keep the amounts typed by the
    user; they are only rounded and reported with the limits they must respect.

    Returns ``{row_key: result_dict}``.
    """
    precision = get_precision() if precision is None else precision
    state = {}
    results = {}

    for row in references or []:
        # rows arrive as Documents (save/submit) or plain dicts (form helper)
        row = frappe._dict(row if isinstance(row, dict) else row.as_dict())
        doctype, name = row.get("reference_doctype"), row.get("reference_name")
        if doctype not in SUPPORTED_REFERENCE_DOCTYPES or not name:
            continue

        key = (doctype, name)
        if key not in state:
            state[key] = get_reference_withholding(doctype, name, precision)
        st = state[key]

        allocated = flt(row.get("allocated_amount"), precision)
        has_withholding = (st.total_vat + st.total_tax) > 0
        # A "manual" row with no amounts entered (e.g. blanked by a broken
        # client-side calculation) falls back to the automatic figures.
        manual = cint(row.get("custom_manual_withholding")) and not (
            row.get("custom_vat_allocated") in (None, "") and row.get("custom_tax_allocated") in (None, "")
        )

        if manual:
            vat = flt(row.get("custom_vat_allocated"), precision)
            tax = flt(row.get("custom_tax_allocated"), precision)
        else:
            vat, tax = allocate_withholding(
                allocated, st.remaining_vat, st.remaining_tax, st.cash_outstanding, precision
            )

        results[_row_key(row)] = frappe._dict(
            name=row.get("name"),
            reference_doctype=doctype,
            reference_name=name,
            has_withholding=has_withholding,
            manual=manual,
            custom_vat_withholding=st.total_vat,
            custom_tax_withholding=st.total_tax,
            custom_actual_outstanding=st.cash_outstanding,
            custom_allocated=allocated,
            custom_vat_allocated=vat,
            custom_tax_allocated=tax,
            custom_final_total=flt(allocated + vat + tax, precision),
            # limits for this row (before it is applied)
            max_vat=st.remaining_vat,
            max_tax=st.remaining_tax,
            max_allocated=st.cash_outstanding if has_withholding else None,
            available_outstanding=flt(st.cash_outstanding + st.remaining_vat + st.remaining_tax, precision),
        )

        # running balance for the next row of the same invoice
        st.remaining_vat = flt(max(st.remaining_vat - vat, 0.0), precision)
        st.remaining_tax = flt(max(st.remaining_tax - tax, 0.0), precision)
        st.cash_outstanding = flt(max(st.cash_outstanding - allocated, 0.0), precision)

    return results


@frappe.whitelist()
def get_payment_entry_withholding(references):
    """Form helper: withholding figures for the Payment Entry reference rows."""
    frappe.has_permission("Payment Entry", "read", throw=True)

    if isinstance(references, str):
        references = json.loads(references)

    precision = get_precision()
    results = calculate_payment_entry_withholding(references, precision)
    rows = list(results.values())
    return {
        "precision": precision,
        "references": rows,
        "total_vat": flt(sum(r.custom_vat_allocated for r in rows), precision),
        "total_tax": flt(sum(r.custom_tax_allocated for r in rows), precision),
    }


# ---------------------------------------------------------------------------
# Payment Entry validate hook
# ---------------------------------------------------------------------------

def payment_entry_validate(doc, method=None):
    """
    Server-side source of truth, so withholding is correct however the Payment
    Entry was created: from the invoice, directly with "Get Outstanding
    Invoices", by typing references, by data import or through the API.
    """
    precision = get_precision()
    tol = get_tolerance(precision)
    results = calculate_payment_entry_withholding(doc.get("references"), precision)

    total_vat = total_tax = 0.0
    for row in doc.get("references") or []:
        res = results.get(_row_key(row))
        if not res:
            continue

        if res.manual:
            if res.custom_vat_allocated < 0 or res.custom_tax_allocated < 0:
                frappe.throw(
                    _("Row #{0}: Withholding amounts cannot be negative.").format(row.idx),
                    title=_("Invalid Withholding"),
                )
            if res.custom_vat_allocated > res.max_vat + tol:
                frappe.throw(
                    _("Row #{0}: Withholding VAT {1} is more than the {2} still to be withheld on {3} {4}.").format(
                        row.idx,
                        frappe.bold(res.custom_vat_allocated),
                        frappe.bold(res.max_vat),
                        row.reference_doctype,
                        frappe.bold(row.reference_name),
                    ),
                    title=_("Invalid Withholding"),
                )
            if res.custom_tax_allocated > res.max_tax + tol:
                frappe.throw(
                    _("Row #{0}: Withholding Tax {1} is more than the {2} still to be withheld on {3} {4}.").format(
                        row.idx,
                        frappe.bold(res.custom_tax_allocated),
                        frappe.bold(res.max_tax),
                        row.reference_doctype,
                        frappe.bold(row.reference_name),
                    ),
                    title=_("Invalid Withholding"),
                )

        row.custom_vat_withholding = res.custom_vat_withholding
        row.custom_tax_withholding = res.custom_tax_withholding
        row.custom_actual_outstanding = res.custom_actual_outstanding
        row.custom_vat_allocated = res.custom_vat_allocated
        row.custom_tax_allocated = res.custom_tax_allocated
        row.custom_allocated = res.custom_allocated
        row.custom_final_total = res.custom_final_total
        if cint(row.get("custom_manual_withholding")) and not res.manual:
            row.custom_manual_withholding = 0  # nothing entered: back to automatic

        withheld = res.custom_vat_allocated + res.custom_tax_allocated
        if withheld > tol and res.custom_final_total > res.available_outstanding + tol:
            frappe.throw(
                _(
                    "Row #{0}: Cash allocated {1} plus withholding {2} is more than the {3} outstanding on {4} {5}. "
                    "Reduce the Allocated Amount to {6} or less."
                ).format(
                    row.idx,
                    frappe.bold(res.custom_allocated),
                    frappe.bold(flt(withheld, precision)),
                    frappe.bold(res.available_outstanding),
                    row.reference_doctype,
                    frappe.bold(row.reference_name),
                    frappe.bold(flt(res.available_outstanding - withheld, precision)),
                ),
                title=_("Over Allocation"),
            )

        total_vat += res.custom_vat_allocated
        total_tax += res.custom_tax_allocated

    doc.custom_total_withholding_vat = flt(total_vat, precision)
    doc.custom_total_withholding_tax = flt(total_tax, precision)
