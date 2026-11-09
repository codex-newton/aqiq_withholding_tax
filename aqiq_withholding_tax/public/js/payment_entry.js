// Aqiq Withholding Tax — Payment Entry form
//
// Keeps withholding VAT / tax on every reference row in sync with the invoice,
// however the Payment Entry was started:
//   * "Payment" from the invoice
//   * a new Payment Entry + "Get Outstanding Invoices"
//   * reference rows typed in manually
//
// All figures come from the server (aqiq_withholding_tax.services.withholding),
// which is also re-applied on save, so the form and the ledger always agree.

frappe.provide("aqiq_withholding_tax");

(function () {
	const WHT_DOCTYPES = ["Purchase Invoice", "Sales Invoice", "Sales Order"];
	const CHILD = "Payment Entry Reference";
	const INFO_FIELDS = [
		"custom_vat_withholding",
		"custom_tax_withholding",
		"custom_actual_outstanding",
		"custom_allocated",
		"custom_final_total",
	];
	const AMOUNT_FIELDS = ["custom_vat_allocated", "custom_tax_allocated"];

	const wht = (aqiq_withholding_tax.payment_entry = {
		// Debounce: ERPNext fires several events in a row (allocation, totals...)
		schedule(frm, opts) {
			if (!frm || frm.doc.docstatus !== 0) return;
			frm.__wht_opts = Object.assign(frm.__wht_opts || {}, opts || {});
			clearTimeout(frm.__wht_timer);
			frm.__wht_timer = setTimeout(() => {
				const o = frm.__wht_opts || {};
				frm.__wht_opts = {};
				wht.sync(frm, o);
			}, 350);
		},

		rows(frm) {
			return (frm.doc.references || []).filter(
				(r) => WHT_DOCTYPES.includes(r.reference_doctype) && r.reference_name
			);
		},

		is_new_row(frm, row) {
			return (frm.__wht_seen || {})[row.name] !== row.reference_name;
		},

		same_currency(frm) {
			return (
				!frm.doc.paid_from_account_currency ||
				frm.doc.paid_from_account_currency === frm.doc.paid_to_account_currency
			);
		},

		async sync(frm, opts) {
			opts = opts || {};
			if (frm.doc.docstatus !== 0) return;
			if (frm.__wht_busy) {
				wht.schedule(frm, opts);
				return;
			}

			const rows = wht.rows(frm);
			if (!rows.length) {
				await wht.set_totals(frm, 2);
				return;
			}

			frm.__wht_busy = true;
			try {
				const new_rows = new Set(rows.filter((r) => wht.is_new_row(frm, r)).map((r) => r.name));
				const has_new = new_rows.size > 0;
				const reallocate = opts.reallocate || has_new;
				const total_before = flt(frm.doc.total_allocated_amount);

				const r = await frappe.call({
					method: "aqiq_withholding_tax.services.withholding.get_payment_entry_withholding",
					args: {
						references: rows.map((row) => ({
							name: row.name,
							idx: row.idx,
							reference_doctype: row.reference_doctype,
							reference_name: row.reference_name,
							allocated_amount: row.allocated_amount,
							outstanding_amount: row.outstanding_amount,
							custom_manual_withholding: row.custom_manual_withholding,
							custom_vat_allocated: row.custom_vat_allocated,
							custom_tax_allocated: row.custom_tax_allocated,
						})),
					},
				});
				const data = r && r.message;
				if (!data) return;

				const prec = cint(data.precision) || 2;
				frm.__wht_prec = prec;
				const by_name = {};
				(data.references || []).forEach((d) => (by_name[d.name] = d));

				frm.__wht_seen = frm.__wht_seen || {};
				rows.forEach((row) => (frm.__wht_seen[row.name] = row.reference_name));

				// 1. Cash allocated must leave room for the withholding
				const changes = wht.plan_allocations(frm, by_name, prec, reallocate, new_rows);
				if (changes.length) {
					for (const c of changes) {
						await frappe.model.set_value(CHILD, c.name, "allocated_amount", c.value);
					}
					// New invoice(s) with the paid amount defaulted to the gross
					// outstanding: pay only the cash part (as when paying from the invoice).
					const tol = 0.5 / Math.pow(10, prec);
					if (
						has_new &&
						wht.same_currency(frm) &&
						Math.abs(flt(frm.doc.paid_amount) - total_before) <= tol
					) {
						const total_after = (frm.doc.references || []).reduce(
							(s, row) => s + flt(row.allocated_amount),
							0
						);
						await frm.set_value("paid_amount", flt(total_after, prec));
					}
					// allocated_amount events trigger the next sync with the new figures
					wht.schedule(frm);
					return;
				}

				// 2. Withholding figures
				frm.__wht_applied = frm.__wht_applied || {};
				for (const row of rows) {
					const d = by_name[row.name];
					if (!d) continue;

					const values = {};
					INFO_FIELDS.forEach((f) => (values[f] = d[f]));
					// d.manual is the server's view: a "manual" row with nothing
					// valid entered is treated as automatic again
					if (!d.manual) {
						AMOUNT_FIELDS.forEach((f) => (values[f] = d[f]));
						if (cint(row.custom_manual_withholding)) values.custom_manual_withholding = 0;
					}
					frm.__wht_applied[row.name] = {
						custom_vat_allocated: flt(
							values.custom_vat_allocated ?? row.custom_vat_allocated,
							prec
						),
						custom_tax_allocated: flt(
							values.custom_tax_allocated ?? row.custom_tax_allocated,
							prec
						),
					};

					for (const [field, value] of Object.entries(values)) {
						if (!is_number(row[field]) || flt(row[field], prec) !== flt(value, prec)) {
							await frappe.model.set_value(CHILD, row.name, field, flt(value, prec));
						}
					}
				}
				await wht.set_totals(frm, prec);
			} finally {
				frm.__wht_busy = false;
			}
		},

		// Cap each withholding row at the cash still payable on its invoice.
		// When re-allocating (paid amount changed / new invoices) the excess is
		// moved to the next rows that still have room, instead of being lost.
		// Invoices picked manually (new rows) are filled from the amount still
		// unallocated, up to the cash due on them; if less is left, they take
		// what remains and the withholding is pro-rated on the next sync.
		plan_allocations(frm, by_name, prec, reallocate, new_rows) {
			const tol = 0.5 / Math.pow(10, prec);
			const refs = frm.doc.references || [];
			const alloc = {};
			let excess = 0;

			const cap_of = (row) => {
				const d = by_name[row.name];
				if (!d || cint(row.custom_manual_withholding)) return null;
				if (d.max_allocated === null || d.max_allocated === undefined) return null;
				return flt(d.max_allocated, prec);
			};

			refs.forEach((row) => {
				alloc[row.name] = flt(row.allocated_amount, prec);
				const cap = cap_of(row);
				if (cap !== null && alloc[row.name] > cap + tol) {
					excess += alloc[row.name] - cap;
					alloc[row.name] = cap;
				}
			});

			if (reallocate && excess > tol) {
				refs.forEach((row) => {
					if (excess <= tol) return;
					const cap = cap_of(row);
					const limit = cap !== null ? cap : flt(row.outstanding_amount, prec);
					if (limit <= 0) return;
					const room = flt(limit - alloc[row.name], prec);
					if (room > tol) {
						const add = Math.min(room, excess);
						alloc[row.name] = flt(alloc[row.name] + add, prec);
						excess = flt(excess - add, prec);
					}
				});
			}

			if (new_rows && new_rows.size) {
				const party_amount = flt(
					frm.doc.payment_type === "Receive" ? frm.doc.paid_amount : frm.doc.received_amount,
					prec
				);
				let pool = flt(
					party_amount - refs.reduce((s, row) => s + flt(alloc[row.name], prec), 0),
					prec
				);
				refs.forEach((row) => {
					if (pool <= tol || !new_rows.has(row.name) || cint(row.custom_manual_withholding)) return;
					const d = by_name[row.name];
					if (!d) return;
					const cap = cap_of(row);
					const limit = cap !== null ? cap : flt(d.available_outstanding, prec);
					const room = flt(limit - alloc[row.name], prec);
					if (room > tol) {
						const add = Math.min(room, pool);
						alloc[row.name] = flt(alloc[row.name] + add, prec);
						pool = flt(pool - add, prec);
					}
				});
			}

			return refs
				.filter((row) => Math.abs(alloc[row.name] - flt(row.allocated_amount, prec)) > tol)
				.map((row) => ({ name: row.name, value: alloc[row.name] }));
		},

		async set_totals(frm, prec) {
			let vat = 0;
			let tax = 0;
			wht.rows(frm).forEach((row) => {
				vat += flt(row.custom_vat_allocated);
				tax += flt(row.custom_tax_allocated);
			});
			vat = flt(vat, prec);
			tax = flt(tax, prec);
			if (flt(frm.doc.custom_total_withholding_vat, prec) !== vat) {
				await frm.set_value("custom_total_withholding_vat", vat);
			}
			if (flt(frm.doc.custom_total_withholding_tax, prec) !== tax) {
				await frm.set_value("custom_total_withholding_tax", tax);
			}
		},

		// A withholding amount typed by the user switches the row to manual,
		// so it is not overwritten on the next recalculation. Values that are
		// not numbers (e.g. NaN from another script) never count as manual.
		on_amount_edit(frm, cdt, cdn, field) {
			const row = locals[cdt][cdn];
			if (!is_number(row[field])) {
				wht.schedule(frm);
				return;
			}
			const applied = (frm.__wht_applied || {})[cdn];
			const prec = frm.__wht_prec || 2;
			if (applied && flt(applied[field], prec) === flt(row[field], prec)) return;
			if (!cint(row.custom_manual_withholding) && frappe.meta.has_field(CHILD, "custom_manual_withholding")) {
				frappe.model.set_value(cdt, cdn, "custom_manual_withholding", 1);
			}
			wht.schedule(frm);
		},
	});

	const is_number = (v) => v !== null && v !== undefined && v !== "" && Number.isFinite(Number(v));

	// Party list limited to the Payment Entry's company (unchanged behaviour)
	const set_party_query = function (frm) {
		frm.set_query("party", function () {
			return {
				filters: { company: frm.doc.company },
			};
		});
	};

	frappe.ui.form.on("Payment Entry", {
		refresh(frm) {
			set_party_query(frm);
			if (frm.doc.__islocal && frm.doc.docstatus === 0) {
				wht.schedule(frm);
			}
		},
		paid_amount(frm) {
			wht.schedule(frm, { reallocate: true });
		},
		received_amount(frm) {
			wht.schedule(frm, { reallocate: true });
		},
		total_allocated_amount(frm) {
			wht.schedule(frm);
		},
	});

	frappe.ui.form.on(CHILD, {
		reference_name(frm) {
			wht.schedule(frm);
		},
		allocated_amount(frm) {
			wht.schedule(frm);
		},
		references_remove(frm) {
			wht.schedule(frm);
		},
		custom_vat_allocated(frm, cdt, cdn) {
			wht.on_amount_edit(frm, cdt, cdn, "custom_vat_allocated");
		},
		custom_tax_allocated(frm, cdt, cdn) {
			wht.on_amount_edit(frm, cdt, cdn, "custom_tax_allocated");
		},
		custom_manual_withholding(frm) {
			wht.schedule(frm);
		},
	});
})();
