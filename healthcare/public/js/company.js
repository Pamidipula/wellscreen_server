frappe.ui.form.on("Company", {
	refresh: function (frm) {
		if (frm.is_new()) {
			return;
		}
		if (
			frappe.user.has_role("System Manager") ||
			frappe.user.has_role("Healthcare Super Admin")
		) {
			frm.add_custom_button(__("Assign Hospital User"), function () {
				const dialog = new frappe.ui.Dialog({
					title: __("Assign User to Hospital {0}", [frm.doc.name]),
					fields: [
						{
							fieldname: "user",
							label: __("User"),
							fieldtype: "Link",
							options: "User",
							reqd: 1,
						},
						{
							fieldname: "is_hospital_admin",
							label: __("Hospital Admin"),
							fieldtype: "Check",
							default: 0,
						},
					],
					primary_action_label: __("Assign"),
					primary_action: (values) => {
						frappe.call({
							method: "healthcare.healthcare.hospital.assign_user_to_hospital",
							args: {
								user: values.user,
								hospital: frm.doc.name,
								is_hospital_admin: values.is_hospital_admin,
							},
							freeze: true,
							callback: function () {
								frappe.show_alert({
									message: __("User assigned to {0}", [frm.doc.name]),
									indicator: "green",
								});
								dialog.hide();
							},
						});
					},
				});
				dialog.show();
			});
		}
	},
});
