## Aqiq Withholding Tax

Withholding VAT and withholding tax for ERPNext purchases and payments.

### How it works

1. **Purchase Invoice / Purchase Order** – on save, each item's withholding VAT
   and tax are calculated from the item's *Withholding VAT* / *Withholding Tax*
   (Item Withholding) and the net amount. Amounts are rounded to the currency
   precision per item and the invoice totals are the sum of the rounded items,
   so they always match to the cent. Suppliers with *Withholding Exception = Yes*
   are skipped.

   **Sales Invoice** – same calculation for customers ticked as *Withholding
   Agent* (Customer > Tax tab), using the Item Withholding accounts set up with
   *Is For = Sales*. Returns (credit notes) carry no withholding. When the
   customer's payment is submitted the Journal Entry debits the withholding
   account and credits the customer against the invoice.

2. **Payment Entry** – each reference row shows:
   * *Tax / VAT Withholding* – total withholding on the invoice
   * *Actual Outstanding* – cash still payable after the withholding still open
   * *Tax / VAT Allocated* – withholding settled by this payment
   * *Final Total* – cash + withholding settled by this row

   The **Allocated Amount is the cash part**. Withholding is filled in
   automatically however the Payment Entry was created (from the invoice,
   *Get Outstanding Invoices*, typed rows, data import or API) and is
   re-checked on the server when saving:
   * paying all the cash due takes all remaining withholding (no leftover cents)
   * a part payment takes a proportional share
   * several rows for the same invoice (payment terms) share one balance
   * cash + withholding can never exceed what is outstanding on the invoice

   Tick **Override Withholding** on a row (or just type a withholding amount)
   to keep manual figures; they are validated against what is still open.

3. **On submit** a Journal Entry is posted per invoice and type ("Withholding
   VAT" / "Withholding Tax"), dated on the payment date, debiting the supplier
   against the invoice and crediting the withholding account(s). Its
   *Withholding Payment Entry* field links back to the payment.

4. **On cancel** of the Payment Entry its withholding Journal Entries are
   cancelled (reversing their GL postings), and the withholding they consumed
   is released on the invoice items, so the next payment withholds it again.
   Entries posted before the link field existed are matched by company,
   supplier, invoice, type, amount and posting time; the migration patch
   `link_withholding_journal_entries` links them up front.

#### License

mit
