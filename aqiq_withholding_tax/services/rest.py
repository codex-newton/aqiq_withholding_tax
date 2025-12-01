import frappe
from frappe.utils import getdate, flt, cint, date_diff, nowdate, now
        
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
    child = frappe.db.sql(
        """select p.name, a.account, c.start_date, c.end_date, c.percentage, p.type from `tabItem Withholding Detail` c 
		inner join `tabItem Withholding` p on p.name = c.parent 
		inner join `tabItem Withholding Account` a on p.name = a.parent
		where p.name = '{}' and '{}' between c.start_date and c.end_date and a.company = '{}' 
		and a.is_for = '{}'
		order by 
		c.idx limit 1""".format(
            name, date, company, is_for
        ),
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
        if d.item_tax_template:
            d.custom_total_tax_percentage = get_total_tax_per(d.item_tax_template)
            
            if custom_withholding_exception == "No" and d.custom_total_tax_percentage:
                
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
                        d.custom_withholding_tax_amount = flt(d.net_amount) * (
                            flt(data.get("tax").get("percentage")) / 100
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
                        d.custom_withholding_vat_amount = flt(d.net_amount) * (
                            flt(data.get("vat").get("percentage")) / 100
                        )
                        self.custom_total_withholding_vat_amount += flt(
                            d.custom_withholding_vat_amount
                        )
@frappe.whitelist()
def get_withholding_tax(sales_invoice, voucher_type="Sales Invoice"):
    d = frappe._dict()
    doc = frappe.get_doc(voucher_type, sales_invoice)
    d.total = doc.rounded_total or doc.grand_total
    d.actual_total = d.total - (
        doc.custom_total_withholding_vat_amount + doc.custom_total_withholding_tax_amount
    )
    out = 0
    if voucher_type == "Sales Order":
        out = d.total - doc.get("advance_paid")
    else:
        out = doc.get("outstanding_amount")
    d.paid = d.total - out
    d.outstanding_amount = d.actual_total - d.paid
    d.out_per = d.outstanding_amount / d.actual_total
    d.custom_vat_withholding = doc.custom_total_withholding_vat_amount
    d.custom_tax_withholding = doc.custom_total_withholding_tax_amount
    d.custom_vat_allocated = doc.custom_total_withholding_vat_amount * d.out_per
    d.custom_tax_allocated = doc.custom_total_withholding_tax_amount * d.out_per
    d.paid_amount = d.outstanding_amount
    d.custom_final_total = d.paid_amount + d.custom_vat_allocated + d.custom_tax_allocated
    return d
