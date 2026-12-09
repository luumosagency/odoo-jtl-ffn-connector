# -*- coding: utf-8 -*-
from odoo import api, models

SHOPIFY_ORDER_NAME_PATTERN = r'#\d{3,10}\b'


class LuumosJtlReturnDataQueueLine(models.Model):
    _inherit = 'luumos.jtl.return.data.queue.line'

    @api.model
    def _luumos_jtl_note_ref_patterns(self):
        """Shopify order names (#1042) are what customers write on a parcel
        they send back without the delivery slip."""
        patterns = super()._luumos_jtl_note_ref_patterns()
        if SHOPIFY_ORDER_NAME_PATTERN not in patterns:
            patterns = patterns + [SHOPIFY_ORDER_NAME_PATTERN]
        return patterns
