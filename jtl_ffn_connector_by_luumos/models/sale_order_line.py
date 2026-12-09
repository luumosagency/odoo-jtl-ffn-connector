# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import UserError


class SaleOrderLine(models.Model):
    _inherit = 'sale.order.line'

    # ------------------------------------------------------------------
    # The delivery is already at JTL (order edits)
    # ------------------------------------------------------------------
    @api.model
    def _jtl_ships_goods(self, product):
        return bool(product) and product.type == 'consu'

    def _jtl_release_outbounds(self, pickings):
        """Cancel the JTL outbounds of ``pickings`` before their content changes.

        Returns ``(cancelled, blocked)``. Raises UserError, and changes nothing
        at JTL, when no outbound could be cancelled: too late at the fulfiller or JTL
        unreachable. Several deliveries are checked at JTL before the first
        one is cancelled.
        """
        Picking = self.env['stock.picking']
        if len(pickings) > 1:
            blocked = pickings._jtl_outbound_cancel_blockers()
            if blocked:
                raise UserError(pickings._jtl_blocked_message(blocked))
        cancelled = Picking
        blocked = {}
        for picking in pickings:
            result = picking._jtl_try_cancel_outbound(reason=(
                'Order changed, Odoo %s: outbound is sent again with the '
                'current lines' % (picking.sale_id.name or picking.name)))
            if result in ('too_late', 'error'):
                blocked[picking] = result
            elif result == 'cancelled':
                cancelled |= picking
        if blocked and not cancelled:
            raise UserError(pickings._jtl_blocked_message(blocked))
        return cancelled, blocked

    def _jtl_after_release(self, cancelled, blocked):
        cancelled._jtl_resend_outbound()
        for picking in blocked:
            # Only after a status change between the check and the cancel:
            # this outbound still carries the old quantities at JTL.
            picking._jtl_cancel_note(_(
                'The order changed but JTL outbound %s could not be cancelled, '
                'so JTL still has the old quantities. Check it with the fulfiller.')
                % picking.luumos_jtl_outbound_inbound_id)

    def write(self, vals):
        """Changing the quantity of a line whose delivery is already at JTL
        cancels that JTL outbound first; the delivery is then sent again with
        the current lines. The fulfiller does not take item changes on an
        outbound reliably, a cancel plus a fresh outbound it does.

        Lower: the delivery is sent with what is left. Higher (an order edit
        adds units): Odoo adds them to the same open delivery, which JTL would
        otherwise never hear about.

        Too late at JTL (picking started) or JTL unreachable: the quantity is
        not changed and the user gets a UserError, like the Cancel button.
        """
        if 'product_uom_qty' not in vals or self.env.context.get('jtl_skip_outbound_cancel'):
            return super().write(vals)
        new_qty = vals['product_uom_qty']
        changing = self.filtered(lambda l: l.state == 'sale' and (
            new_qty < l.product_uom_qty
            or (new_qty > l.product_uom_qty and new_qty > 0
                and self._jtl_ships_goods(l.product_id))))
        pickings = (changing.move_ids.picking_id | changing.filtered(
            lambda l: new_qty > l.product_uom_qty
        ).order_id.picking_ids).filtered(lambda p: p._jtl_outbound_cancel_applies())
        if not pickings:
            return super().write(vals)
        cancelled, blocked = self._jtl_release_outbounds(pickings)
        res = super().write(vals)
        self._jtl_after_release(cancelled, blocked)
        return res

    @api.model_create_multi
    def create(self, vals_list):
        """A goods line added to a confirmed order joins its open delivery.
        When that delivery is already at JTL, its outbound is cancelled first
        and sent again with the new line; too late or JTL unreachable: the
        line is not added (UserError)."""
        if self.env.context.get('jtl_skip_outbound_cancel'):
            return super().create(vals_list)
        Product = self.env['product.product']
        order_ids = {
            vals['order_id'] for vals in vals_list
            if vals.get('order_id') and not vals.get('display_type')
            and (vals.get('product_uom_qty') or 0) > 0
            and self._jtl_ships_goods(Product.browse(vals.get('product_id') or []))
        }
        orders = self.env['sale.order'].browse(sorted(order_ids)).filtered(
            lambda o: o.state == 'sale')
        pickings = orders.picking_ids.filtered(lambda p: p._jtl_outbound_cancel_applies())
        if not pickings:
            return super().create(vals_list)
        cancelled, blocked = self._jtl_release_outbounds(pickings)
        lines = super().create(vals_list)
        self._jtl_after_release(cancelled, blocked)
        return lines
