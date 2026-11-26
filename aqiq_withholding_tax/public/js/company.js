// Company: "Refetch Item Taxes" button
frappe.ui.form.on("Company", {
	refresh(frm) {
		if (frm.is_new()) {
			return;
		}
		frm.add_custom_button(__("Refetch Item Taxes"), function () {
			frappe.confirm(
				__(
					"Fill tax defaults on Items that currently have none, using this company's Item Tax Defaults table? Items that already have taxes are skipped."
				),
				function () {
					frappe.call({
						method: "aqiq_withholding_tax.services.company_actions.refetch_item_taxes",
						args: { company: frm.doc.name },
						freeze: true,
						freeze_message: __("Queuing item tax refetch..."),
						callback: function (r) {
							frappe.msgprint(
								r.message ||
									__("Refetch started. Items will be updated in the background.")
							);
						},
					});
				}
			);
		});
	},
});
