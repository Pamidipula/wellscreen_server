# Copyright (c) 2026, healthcare and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class CGMConnection(Document):
	def on_update(self):
		if not self.patient or not self.third_party_user_id:
			return
		from healthcare.healthcare.cgm import assign_patient_records

		assign_patient_records(self)
