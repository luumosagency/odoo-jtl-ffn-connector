# -*- coding: utf-8 -*-
from odoo import fields, models


class ResPartner(models.Model):
    _inherit = 'res.partner'

    luumos_jtl_inbound_handling = fields.Selection(
        [('1_to_1', '1:1 per picking (legacy)'),
         ('aggregated_nightly', 'Aggregated per supplier, nightly')],
        string='JTL Inbound Handling (Override)',
        help='Overrides the JTL connector default for this supplier. Leave '
             'blank to inherit the connector-wide setting. Use '
             'luumos.jtl.connector._get_effective_inbound_handling(partner) to '
             'resolve the effective mode.')
