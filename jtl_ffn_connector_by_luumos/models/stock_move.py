# -*- coding: utf-8 -*-
from markupsafe import Markup

from odoo import _, fields, models
from odoo.exceptions import UserError


class StockMove(models.Model):
    """Outbound pricing for the JTL FFN.

    This model owns the single definition of "what price did we send to JTL for
    this move", plus a snapshot of that answer taken at the moment the outbound
    payload is built. Documents that must agree with JTL (the invoice uploaded
    as an outbound attachment) read the snapshot rather than recomputing, so FX
    drift between sync date and print date cannot separate them.
    """
    _inherit = 'stock.move'

    # ------------------------------------------------------------------
    # Snapshot of the last outbound payload built for this move
    # ------------------------------------------------------------------
    luumos_jtl_sent_price = fields.Float(
        string='JTL Unit Price', digits='Product Price', readonly=True, copy=False,
        help="Net (tax-excluded) unit price last sent to JTL, in the JTL currency.")
    luumos_jtl_sent_vat = fields.Float(
        string='JTL VAT %', readonly=True, copy=False,
        help="VAT percentage last sent to JTL alongside the unit price.")
    luumos_jtl_sent_currency_id = fields.Many2one(
        'res.currency', string='JTL Currency', readonly=True, copy=False,
        help="Currency the outbound payload was denominated in.")
    luumos_jtl_sent_source_price = fields.Float(
        string='Order Unit Price', digits='Product Price', readonly=True, copy=False,
        help="The same net unit price expressed in the sale order's own currency.")
    luumos_jtl_sent_source_currency_id = fields.Many2one(
        'res.currency', string='Order Currency', readonly=True, copy=False)
    luumos_jtl_sent_rate = fields.Float(
        string='JTL FX Rate', digits=(16, 6), readonly=True, copy=False,
        help="Units of the order currency per one unit of the JTL currency, "
             "at the date the payload was built.")
    luumos_jtl_sent_date = fields.Date(
        string='JTL Price Date', readonly=True, copy=False,
        help="Date whose exchange rate was used to build the outbound payload.")

    # ------------------------------------------------------------------
    # Discount booked on its own order line
    # ------------------------------------------------------------------
    def _luumos_jtl_move_discount(self):
        """Discount that belongs to this move, scaled to the move's quantity.

        Some sales channels book an item's discount as a separate service
        line next to it; ``sale.order._luumos_jtl_adjacent_service_lines``
        names those lines. Their negative amounts are added up and scaled from
        the order line's quantity down to this move's, so a split delivery
        carries only its share. Both returned amounts are negative or zero. An
        Odoo discount in the line's ``discount`` field is already part of the
        line price and is not counted here.
        """
        self.ensure_one()
        discount = {'discount_tax_included': 0.0, 'discount_tax_excluded': 0.0}
        order_line = self.sale_line_id
        order = order_line.order_id
        if not order_line or not order or order_line.product_uom_qty <= 0:
            return discount
        lines = order._luumos_jtl_adjacent_service_lines(list(order.order_line), order_line)
        lines = [line for line in lines if line.price_subtotal < 0]
        if not lines:
            return discount
        share = self.product_uom_qty / order_line.product_uom_qty
        discount['discount_tax_included'] = sum(l.price_total for l in lines) * share
        discount['discount_tax_excluded'] = sum(l.price_subtotal for l in lines) * share
        return discount

    # ------------------------------------------------------------------
    # The price JTL receives
    # ------------------------------------------------------------------
    def _jtl_outbound_unit_price(self, source_currency, target_currency, date=None):
        """Net unit price for this move, as sent in ``items[].price``.

        Returns the converted price together with the order-currency figures it
        came from, so an invoice can show both without re-deriving either.
        """
        self.ensure_one()
        date = date or fields.Date.context_today(self)
        sale_line = self.sale_line_id
        if sale_line:
            # Sales delivery: net line price, less this move's share of a
            # discount booked on its own line. Both are tax-excluded; VAT
            # travels separately.
            source_price = (sale_line.price_subtotal / sale_line.product_uom_qty) \
                if sale_line.product_uom_qty else self.product_id.list_price
            move_discount = self._luumos_jtl_move_discount().get('discount_tax_excluded', 0.0)
            if move_discount and self.product_uom_qty:
                source_price += move_discount / self.product_uom_qty
            vat = max(sale_line.tax_ids.mapped('amount')) if sale_line.tax_ids else 0.0
        else:
            # Internal transfer: custom pricelist, falling back to the sales price.
            source_price = 0.0
            price_currency = False
            pricelist = self.picking_id.luumos_jtl_pricelist_id
            if pricelist:
                source_price = pricelist._get_product_price(
                    self.product_id, quantity=self.product_uom_qty)
                price_currency = pricelist.currency_id
            if not source_price:
                source_price = self.product_id.list_price
                price_currency = self.company_id.currency_id or self.env.company.currency_id
            vat = 0.0
            # An internal transfer has no sale line, so the caller has no order
            # currency to hand us. Name the currency the price is actually
            # denominated in rather than converting from nothing — previously
            # this reached _convert() on an empty recordset and raised.
            if not source_currency:
                source_currency = price_currency

        company = self.env.company
        if source_currency and target_currency:
            price = source_currency._convert(source_price, target_currency, company, date)
            # Units of the order currency per one unit of the JTL currency,
            # i.e. the figure printed as "1 EUR = 148.7500 ISK".
            rate = target_currency._convert(
                1.0, source_currency, company, date, round=False)
        else:
            price = source_price
            rate = 1.0
        if price < 0:
            price = 0.0
        return {
            'price': price,
            'vat': vat,
            'source_price': source_price,
            'source_currency': source_currency,
            'target_currency': target_currency,
            'rate': rate,
            'date': date,
        }

    def _jtl_store_outbound_price(self, priced):
        """Persist what ``_jtl_outbound_unit_price`` returned for this move.

        The price is stored at the same 2-decimal rounding the payload applies,
        so a document rendered from the snapshot reproduces ``items[].price``
        exactly rather than merely closely.
        """
        self.ensure_one()
        self.sudo().write({
            'luumos_jtl_sent_price': round(priced['price'], 2),
            'luumos_jtl_sent_vat': priced['vat'],
            'luumos_jtl_sent_currency_id': priced['target_currency'].id if priced['target_currency'] else False,
            'luumos_jtl_sent_source_price': priced['source_price'],
            'luumos_jtl_sent_source_currency_id': priced['source_currency'].id if priced['source_currency'] else False,
            'luumos_jtl_sent_rate': priced['rate'],
            'luumos_jtl_sent_date': priced['date'],
        })

    # ------------------------------------------------------------------
    # Vendor overage review (Phase 4 of the nightly inbound aggregation)
    # ------------------------------------------------------------------
    luumos_jtl_overage_review = fields.Selection(
        [('pending', 'To Review'),
         ('attached', 'Attached to PO'),
         ('kept', 'Kept as Adjustment')],
        string='Overage Review', copy=False, readonly=True, index='btree_not_null',
        help='Set on the lines of a JTL overage adjustment receipt: units the fulfiller booked '
             'at JTL beyond the nightly inbound batch. Procurement decides '
             'per line: attach the units to an open purchase order (billable '
             'over-shipment) or keep them as a no-bill inventory adjustment.')
    luumos_jtl_overage_supplier_id = fields.Many2one(
        'res.partner', string='Supplier', readonly=True, copy=False, index='btree_not_null',
        help='Supplier of the JTL overage receipt this line belongs to.')
    luumos_jtl_overage_batch_id = fields.Many2one(
        'luumos.jtl.inbound.batch', string='JTL Batch', readonly=True, copy=False,
        ondelete='set null', index='btree_not_null',
        help='Nightly inbound batch whose reconciliation booked this overage.')
    luumos_jtl_overage_purchase_line_id = fields.Many2one(
        'purchase.order.line', string='Attached PO Line', readonly=True, copy=False,
        ondelete='set null')
    luumos_jtl_overage_purchase_id = fields.Many2one(
        'purchase.order', related='luumos_jtl_overage_purchase_line_id.order_id',
        string='Attached PO', readonly=True)
    luumos_jtl_overage_reviewed_by_id = fields.Many2one(
        'res.users', string='Reviewed By', readonly=True, copy=False)
    luumos_jtl_overage_reviewed_date = fields.Datetime(
        string='Reviewed On', readonly=True, copy=False)

    def _jtl_overage_candidate_line_domain(self):
        """Open purchase order lines this overage line may be attached to:
        confirmed orders of the same supplier that order the same product."""
        self.ensure_one()
        supplier = (self.luumos_jtl_overage_supplier_id or self.picking_id.partner_id).commercial_partner_id
        return [
            ('order_id.state', '=', 'purchase'),
            ('order_id.partner_id.commercial_partner_id', '=', supplier.id),
            ('product_id', '=', self.product_id.id),
            ('display_type', '=', False),
        ]

    def _jtl_overage_default_line(self):
        """The purchase order line the batch pickings received this product
        on, when it is still open; otherwise the most recent candidate."""
        self.ensure_one()
        Line = self.env['purchase.order.line']
        candidates = Line.search(self._jtl_overage_candidate_line_domain(), order='id desc')
        if not candidates:
            return Line
        batch = self.luumos_jtl_overage_batch_id or self.picking_id.luumos_jtl_inbound_batch_id
        from_batch = batch.picking_ids.filtered(lambda p: not p.luumos_jtl_inbound_overage).move_ids.filtered(
            lambda m: m.product_id == self.product_id).purchase_line_id
        preferred = candidates.filtered(lambda l: l in from_batch)
        return (preferred or candidates)[:1]

    def _jtl_overage_check_pending(self):
        for move in self:
            if move.luumos_jtl_overage_review != 'pending':
                raise UserError(_("%s is not awaiting overage review.", move.display_name))

    def action_jtl_overage_attach_to_po(self):
        """Vendor Overage Review row button: open the attach wizard."""
        self.ensure_one()
        self._jtl_overage_check_pending()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Attach Overage to Purchase Order'),
            'res_model': 'luumos.jtl.overage.attach.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_move_id': self.id},
        }

    def action_jtl_overage_keep(self):
        """Vendor Overage Review row button: the units stay a no-bill
        inventory adjustment. Nothing moves; the decision is recorded."""
        self._jtl_overage_check_pending()
        now = fields.Datetime.now()
        self.sudo().write({
            'luumos_jtl_overage_review': 'kept',
            'luumos_jtl_overage_reviewed_by_id': self.env.user.id,
            'luumos_jtl_overage_reviewed_date': now,
        })
        for move in self:
            move.picking_id.message_post(body=Markup(
                "<p>Overage of <b>%s \u00d7 %s</b> kept as an inventory adjustment: no purchase "
                "order, no vendor bill (decided by %s).</p>"
            ) % (f"{move.quantity:g}", move.product_id.display_name, self.env.user.name))
        return True

    def _jtl_overage_attach(self, line):
        """Book this over-received line on an open purchase order line.

        The units are already in stock (the overage receipt is validated), so
        the move is linked to the purchase order line *first* and the ordered
        quantity is raised *afterwards*: purchase_stock then finds nothing
        left to receive and creates no new receipt move, while the received
        quantity and the quantity to bill both grow by the overage. Returns
        the pickings purchase_stock spawned anyway (only when the line still
        had ordered-but-never-received units and no open receipt)."""
        self.ensure_one()
        self._jtl_overage_check_pending()
        supplier = (self.luumos_jtl_overage_supplier_id or self.picking_id.partner_id).commercial_partner_id
        if (line.order_id.state != 'purchase' or line.product_id != self.product_id
                or line.order_id.partner_id.commercial_partner_id != supplier):
            raise UserError(_(
                "%(line)s is not an open purchase order line of %(supplier)s for %(product)s.",
                line=line.display_name, supplier=supplier.display_name,
                product=self.product_id.display_name))
        qty = self.product_uom._compute_quantity(self.quantity, line.product_uom_id)
        order = line.order_id
        pickings_before = order.picking_ids
        self.sudo().write({'purchase_line_id': line.id})
        line.write({'product_qty': line.product_qty + qty})
        self.sudo().write({
            'luumos_jtl_overage_review': 'attached',
            'luumos_jtl_overage_purchase_line_id': line.id,
            'luumos_jtl_overage_reviewed_by_id': self.env.user.id,
            'luumos_jtl_overage_reviewed_date': fields.Datetime.now(),
        })
        spawned = order.picking_ids - pickings_before - self.picking_id
        qty_label = f"{qty:g}"
        self.picking_id.message_post(body=Markup(
            "<p>Overage of <b>%s \u00d7 %s</b> attached to purchase order <b>%s</b>: ordered "
            "quantity raised by %s, billable as an over-shipment (decided by %s).</p>"
        ) % (qty_label, self.product_id.display_name, order.name, qty_label, self.env.user.name))
        note = Markup(
            "<p>Over-shipment booked from JTL overage receipt <b>%s</b>: +%s \u00d7 %s on this "
            "order. The units were already received; the ordered quantity was raised so the "
            "vendor bill covers them.</p>"
        ) % (self.picking_id.name, qty_label, self.product_id.display_name)
        if spawned:
            note += Markup("<p>Receipt %s was created for units of this line that were ordered "
                           "but never received.</p>") % ', '.join(spawned.mapped('name'))
        order.message_post(body=note)
        return spawned
