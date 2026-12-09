# -*- coding: utf-8 -*-
from odoo import fields, models


class StockWarehouse(models.Model):
    _inherit = 'stock.warehouse'

    luumos_jtl_warehouse_id = fields.Char(string='JTL Warehouse id', copy=False)
