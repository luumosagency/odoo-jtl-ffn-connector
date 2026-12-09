# -*- coding: utf-8 -*-
from odoo import models


class AccountMove(models.Model):
    _inherit = 'account.move'

    def _luumos_shopify_maybe_enqueue_close(self, trigger_source='hook'):
        """The credit note of an order paid outside Odoo is paid on the
        marketplace's journal by the JTL connector; Shopify never refunds
        it."""
        def outside(move):
            orders = move.line_ids.sale_line_ids.order_id
            return any(o._luumos_jtl_is_marketplace_order() for o in orders)
        own = self.filtered(lambda m: not outside(m))
        return super(AccountMove, own)._luumos_shopify_maybe_enqueue_close(
            trigger_source=trigger_source)
