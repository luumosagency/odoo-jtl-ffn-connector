# -*- coding: utf-8 -*-
from odoo import _, fields, models


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    def _luumos_jtl_adjacent_service_lines(self, all_order_lines, order_line):
        """Extension point: service lines that belong to ``order_line`` and are
        credited with it, pro rata, when it comes back (a sales channel that
        books an item's discount as its own line, for example).

        ``all_order_lines`` is the order's lines as a list, in order. The
        default returns none: an Odoo discount sits in the line's ``discount``
        and is already part of the credited price.
        """
        return []

    def _luumos_jtl_is_marketplace_order(self):
        """Extension point: True when this order was paid outside Odoo (on a
        marketplace, for example). A JTL return on such an order schedules a
        To-Do for customer care, and its credit note is paid out on the
        journal the money came in on instead of being refunded by a sales
        channel. Default: never."""
        self.ensure_one()
        return False

    def _luumos_jtl_return_allocation(self, order_line, qty, consumed):
        """Extension point: which line(s) a return of ``qty`` units shipped on
        ``order_line`` is credited from, as a list of ``(line, qty)``.

        ``consumed`` maps line ids to quantities already allocated in the same
        return, so one unit is never credited twice. The default credits the
        line the goods shipped on. Override it when an order can hold a free
        replacement line that should take the return first.
        """
        return [(order_line, qty)]

    def _luumos_jtl_return_line_vals(self, credit_line, qty, is_service=False, reason=None):
        """Extension point: extra values for a negative return line.

        ``credit_line`` is the positive line the return is credited from,
        ``is_service`` tells a pro rata service line from the product line,
        ``reason`` is the return reason JTL reported (free text). The
        connector itself already writes ``luumos_jtl_return_origin_line_id`` and
        ``luumos_jtl_return_reason`` on product lines.
        """
        return {}

    def _jtl_post_reallocation_note(self, product, qty, shipped_line, credit_line, source=None):
        """Log on the order that a return was credited from another line than
        the one the goods shipped on."""
        self.ensure_one()
        body = _(
            "Return of %(qty)s × %(product)s%(source)s credited from line "
            "\"%(credit)s\" instead of \"%(shipped)s\".",
            qty=qty, product=product.display_name,
            source=(" (%s)" % source) if source else "",
            credit=credit_line.name, shipped=shipped_line.name,
        )
        self.message_post(body=body, subtype_xmlid='mail.mt_note')

    def _jtl_create_return_order_lines(self, product_qty_pairs, return_picking=None, reason=None):
        """Create negative SO lines for a JTL return.

        product_qty_pairs: list of (product.product, float) tuples, or
            (product.product, float, sale.order.line) when the caller knows
            which SO line the returned goods shipped from
        return_picking: optional stock.picking stamped on every created line
            (``luumos_jtl_return_picking_id``) so the credit note helper finds them
        reason: optional return reason reported by JTL
        Returns: created sale.order.line recordset

        Call with ``skip_procurement=True`` in the context when the return
        picking already exists; without it
        Odoo spawns the return picking from the negative lines.

        Copies price_unit and discount from the source SO line: the one the
        caller named, else the first positive line carrying that product.
        After each product line, appends adjacent service lines with
        proportionally-scaled prices.
        Quantity-aware across calls: a product can be
        returned in several JTL returns until the ordered quantity is
        fully negated; a request beyond that creates nothing.

        Each product line records the positive line it is credited from
        (``luumos_jtl_return_origin_line_id``) and the JTL return reason.

        The line the goods SHIPPED on and the line the return is CREDITED
        from can differ: ``_luumos_jtl_return_allocation`` decides, and a note
        is posted on the order whenever it picks another line.
        """
        self.ensure_one()
        all_order_lines = list(self.order_line)
        SaleLine = self.env['sale.order.line']
        max_seq = max((l.sequence for l in all_order_lines), default=10)

        # Quantity already negated per product by previous calls / manual lines
        negated_qty = {}
        for line in all_order_lines:
            if line.product_uom_qty < 0 and line.product_id.type != 'service':
                negated_qty[line.product_id.id] = (
                    negated_qty.get(line.product_id.id, 0.0) - line.product_uom_qty)

        return_picking_id = return_picking.id if return_picking else False
        all_vals = []
        # Quantity allocated per credit line within this call (line id ->
        # qty), so two items of one return are never credited from one unit.
        consumed = {}
        for pair in product_qty_pairs:
            product, quantity = pair[0], float(pair[1])
            source_line = pair[2] if len(pair) > 2 else None
            if quantity <= 0:
                continue

            # The line this return is priced from. Callers that know which
            # shipment came back name it: an order can carry the same product
            # on two lines at different prices, and the first positive line is
            # only the fallback for callers that have no shipment to read.
            candidates = [
                l for l in all_order_lines
                if l.product_id == product and l.product_uom_qty > 0
            ]
            order_line = candidates[0] if candidates else None
            if source_line and source_line in candidates:
                order_line = source_line
            if not order_line:
                continue
            ordered_qty = sum(c.product_uom_qty for c in candidates)
            already = negated_qty.get(product.id, 0.0)
            if already + quantity > ordered_qty + 1e-6:
                continue
            negated_qty[product.id] = already + quantity

            allocations = self._luumos_jtl_return_allocation(
                order_line, quantity, consumed)
            for credit_line, qty in allocations:
                if qty <= 0:
                    continue
                orig_qty = credit_line.product_uom_qty
                is_free = credit_line._luumos_jtl_is_free_line()
                if credit_line != order_line:
                    self._jtl_post_reallocation_note(
                        product, qty, order_line, credit_line,
                        source=return_picking.name if return_picking else None)

                # Product line: price, discount and taxes come from the credit
                # line; product and name say what came back.
                max_seq += 1
                product_vals = {
                    'product_id': product.id,
                    'order_id': self.id,
                    'company_id': self.company_id.id,
                    'product_uom_id': product.uom_id.id,
                    'price_unit': credit_line.price_unit,
                    'discount': credit_line.discount,
                    'product_uom_qty': -qty,
                    'tax_ids': credit_line.tax_ids.ids,
                    'analytic_distribution': credit_line.analytic_distribution,
                    'name': 'Return: {}'.format(order_line.name),
                    'sequence': max_seq,
                    'luumos_jtl_return_picking_id': return_picking_id,
                    'luumos_jtl_return_origin_line_id': credit_line.id,
                    'luumos_jtl_return_reason': reason or False,
                }
                product_vals.update(self._luumos_jtl_return_line_vals(
                    credit_line, qty, reason=reason))
                all_vals.append(product_vals)

                # Adjacent service lines (discount) — proportionally scaled
                # price. A free replacement line credits nothing and has no
                # discount of its own, so nothing is scaled off it.
                if is_free:
                    continue
                for svc_line in self._luumos_jtl_adjacent_service_lines(
                        all_order_lines, credit_line):
                    scaled_price = (
                        (svc_line.price_unit / orig_qty * qty)
                        if orig_qty != 0 else 0
                    )
                    max_seq += 1
                    service_vals = {
                        'name': 'Return: {}'.format(svc_line.name),
                        'product_id': svc_line.product_id.id,
                        'order_id': self.id,
                        'tax_ids': svc_line.tax_ids.ids,
                        'analytic_distribution': svc_line.analytic_distribution,
                        'product_uom_qty': -1,
                        'price_unit': scaled_price,
                        'sequence': max_seq,
                        'luumos_jtl_return_picking_id': return_picking_id,
                    }
                    service_vals.update(self._luumos_jtl_return_line_vals(
                        credit_line, qty, is_service=True, reason=reason))
                    all_vals.append(service_vals)

        if not all_vals:
            return SaleLine
        return SaleLine.create(all_vals)

class SaleOrderLine(models.Model):
    _inherit = 'sale.order.line'

    luumos_jtl_return_picking_id = fields.Many2one(
        'stock.picking',
        string='JTL Return Picking',
        copy=False,
        ondelete='set null',
        help='Return picking created by JTL return sync that generated this line.',
    )
    luumos_jtl_return_origin_line_id = fields.Many2one(
        'sale.order.line', string='Returned From Line', copy=False, index=True,
        ondelete='set null',
        help='Positive order line a JTL return line is credited from.')
    luumos_jtl_return_reason = fields.Char(
        string='JTL Return Reason', copy=False,
        help='Return reason the fulfiller reported for this return line.')

    def _luumos_jtl_is_free_line(self):
        """Extension point: True when this line was given away (a free
        replacement, say). A return credited from a free line refunds nothing
        and no service lines are scaled off it. Default: never."""
        return False
