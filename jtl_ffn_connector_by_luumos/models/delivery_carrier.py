# -*- coding: utf-8 -*-
from odoo import fields, models


class DeliveryCarrier(models.Model):
    _inherit = 'delivery.carrier'

    luumos_jtl_shipping_method_id = fields.Char(string="JTL Shipping Method ID", copy=False)
    luumos_jtl_carrier_name = fields.Char(string='JTL Carrier Name', copy=False)
