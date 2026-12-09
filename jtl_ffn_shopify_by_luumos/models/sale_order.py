# -*- coding: utf-8 -*-
from odoo import models

# JTL ReturnReasonType -> Shopify ReturnReason. Reasons JTL may send that
# are not listed here go to Shopify as OTHER, with JTL's wording as the note.
JTL_TO_SHOPIFY_REASON_MAP = {
    'NoReason': 'UNKNOWN',
    'RecipientCouldNotBeDetermined': 'OTHER',
    'DoesNotMatchDescriptionOnWebsite': 'NOT_AS_DESCRIBED',
    'NotAsDescribed': 'NOT_AS_DESCRIBED',
    'OrderedByMistake': 'UNWANTED',
    'Defective': 'DEFECTIVE',
    'WrongItem': 'WRONG_ITEM',
    'TooLarge': 'SIZE_TOO_LARGE',
    'TooSmall': 'SIZE_TOO_SMALL',
    'Style': 'STYLE',
    'Color': 'COLOR',
    'Other': 'OTHER',
}


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    def _luumos_jtl_shopify_bound(self):
        self.ensure_one()
        return bool(self.luumos_shopify_instance_id)

    def _luumos_jtl_adjacent_service_lines(self, all_order_lines, order_line):
        """Shopify books an item's discount as the service line after it: the
        Shopify connector knows which lines belong to which item."""
        if self._luumos_jtl_shopify_bound():
            return self._luumos_shopify_adjacent_service_lines(all_order_lines, order_line)
        return super()._luumos_jtl_adjacent_service_lines(all_order_lines, order_line)

    def _luumos_jtl_return_line_vals(self, credit_line, qty, is_service=False, reason=None):
        """Give each returned product line what the Shopify connector needs
        to create the return in Shopify: the line it was sold on and the
        reason, mapped to Shopify's list."""
        vals = dict(super()._luumos_jtl_return_line_vals(
            credit_line, qty, is_service=is_service, reason=reason))
        if is_service or not self._luumos_jtl_shopify_bound():
            return vals
        vals['luumos_shopify_return_origin_line_id'] = credit_line.id
        if reason:
            vals['luumos_shopify_return_reason'] = JTL_TO_SHOPIFY_REASON_MAP.get(reason, 'OTHER')
            vals['luumos_shopify_return_note'] = reason
        return vals


class SaleOrderLine(models.Model):
    _inherit = 'sale.order.line'

    def _luumos_jtl_is_free_line(self):
        """A line added by the Shopify Replace Items wizard was given away."""
        return bool(self.luumos_shopify_is_replacement or super()._luumos_jtl_is_free_line())
