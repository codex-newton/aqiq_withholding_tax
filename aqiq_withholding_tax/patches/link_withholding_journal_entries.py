import frappe

from aqiq_withholding_tax.services.payment_entry_rest import link_legacy_withholding_journal_entries


def execute():
    """
    Link withholding Journal Entries posted before the "Withholding Payment
    Entry" field existed to the Payment Entry that created them, so cancelling
    an older Payment Entry cancels its withholding Journal Entries as well.
    Entries that cannot be matched with certainty are left unlinked; they are
    matched again when their Payment Entry is cancelled.
    """
    # post_model_sync patches run before the app's customizations are synced,
    # so make sure the "Withholding Payment Entry" field exists first.
    if not frappe.get_meta("Journal Entry").has_field("custom_payment_entry"):
        from frappe.modules.utils import sync_customizations

        sync_customizations("aqiq_withholding_tax")
        frappe.clear_cache(doctype="Journal Entry")
    if not frappe.get_meta("Journal Entry").has_field("custom_payment_entry"):
        return

    payment_entries = frappe.db.sql_list(
        """
        select distinct pe.name
        from `tabPayment Entry` pe
        inner join `tabPayment Entry Reference` ref on ref.parent = pe.name
        where pe.docstatus = 1
            and pe.party_type = 'Supplier'
            and ref.reference_doctype = 'Purchase Invoice'
            and (ifnull(ref.custom_vat_allocated, 0) > 0 or ifnull(ref.custom_tax_allocated, 0) > 0)
        order by pe.posting_date, pe.creation
        """
    )
    linked = 0
    for name in payment_entries:
        linked += len(link_legacy_withholding_journal_entries(name))
    print(f"aqiq_withholding_tax: linked {linked} withholding Journal Entries to their Payment Entries")
