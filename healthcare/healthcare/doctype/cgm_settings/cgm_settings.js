frappe.ui.form.on("CGM Settings", {
	refresh(frm) {
		if (frm.is_new()) return;
		frm.add_custom_button(__("Sync from Wellscreen server"), () => {
			frappe.call({
				method: "healthcare.healthcare.cgm.sync_from_wellscreen",
				freeze: true,
				freeze_message: __("Copying CGM readings"),
				callback(r) {
					if (r.message) {
						frappe.msgprint({
							title: __("CGM sync"),
							message: frappe.utils.escape_html(JSON.stringify(r.message)),
							indicator: r.message.ok ? "green" : "orange",
						});
						frm.reload_doc();
					}
				},
			});
		});
	},
});
