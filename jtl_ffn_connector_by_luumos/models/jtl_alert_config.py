# -*- coding: utf-8 -*-
from odoo import api, fields, models


class JTLAlertConfig(models.Model):
    _name = 'luumos.jtl.alert.config'
    _description = 'JTL Alert Configuration'
    _order = 'sequence, id'
    _rec_name = 'name'

    sequence = fields.Integer(default=10)
    code = fields.Char(string='Code', required=True, copy=False, readonly=True)
    name = fields.Char(string='Alert', required=True, translate=True)
    description = fields.Char(string='Description')
    send_email = fields.Boolean(string='Send Email', default=True)
    send_discuss = fields.Boolean(string='Send Discuss', default=True)

    _sql_constraints = [
        ('jtl_alert_config_code_unique', 'unique(code)', 'Each alert code must be unique.'),
    ]

    @api.model
    def is_enabled(self, code, channel):
        """Return True if the given channel ('email' or 'discuss') is enabled for the alert code.

        If no config record exists for the code, defaults to True (fail-open).
        """
        if not code or channel not in ('email', 'discuss'):
            return True
        record = self.sudo().search([('code', '=', code)], limit=1)
        if not record:
            return True
        return record.send_email if channel == 'email' else record.send_discuss
