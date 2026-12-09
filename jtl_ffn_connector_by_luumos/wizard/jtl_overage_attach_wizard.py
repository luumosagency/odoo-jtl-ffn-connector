# -*- coding: utf-8 -*-
from odoo import api, fields, models, _
from odoo.exceptions import UserError


class JtlOverageAttachWizard(models.TransientModel):
    """Attach one over-received line of a JTL overage receipt to
    an open purchase order line (same supplier, same product)."""
    _name = 'luumos.jtl.overage.attach.wizard'
    _description = 'Attach JTL Overage to Purchase Order'

    move_id = fields.Many2one('stock.move', string='Overage Line', required=True,
                              readonly=True, ondelete='cascade')
    product_id = fields.Many2one(related='move_id.product_id')
    supplier_id = fields.Many2one(related='move_id.luumos_jtl_overage_supplier_id')
    quantity = fields.Float(related='move_id.quantity', string='Over-received')
    product_uom_id = fields.Many2one(related='move_id.product_uom')
    batch_id = fields.Many2one(related='move_id.luumos_jtl_overage_batch_id')
    candidate_line_ids = fields.Many2many(
        'purchase.order.line', compute='_compute_candidate_line_ids')
    purchase_line_id = fields.Many2one(
        'purchase.order.line', string='Purchase Order Line',
        compute='_compute_purchase_line_id', store=True, readonly=False, precompute=True,
        domain="[('id', 'in', candidate_line_ids)]")
    purchase_id = fields.Many2one(related='purchase_line_id.order_id', string='Purchase Order')
    line_product_qty = fields.Float(related='purchase_line_id.product_qty', string='Ordered')
    line_qty_received = fields.Float(related='purchase_line_id.qty_received', string='Received')
    line_qty_invoiced = fields.Float(related='purchase_line_id.qty_invoiced', string='Billed')
    create_bill = fields.Boolean(
        string='Create Draft Vendor Bill', compute='_compute_create_bill', store=True, readonly=False,
        help='Run the purchase order\'s standard Create Bill afterwards. The draft bill covers '
             'everything the order has left to bill, not only this overage; it is proposed when '
             'the order was not waiting for a bill before.')

    @api.depends('move_id')
    def _compute_candidate_line_ids(self):
        Line = self.env['purchase.order.line']
        for wizard in self:
            wizard.candidate_line_ids = (
                Line.search(wizard.move_id._jtl_overage_candidate_line_domain())
                if wizard.move_id else Line)

    @api.depends('move_id')
    def _compute_purchase_line_id(self):
        for wizard in self:
            wizard.purchase_line_id = (
                wizard.move_id._jtl_overage_default_line() if wizard.move_id else False)

    @api.depends('purchase_line_id')
    def _compute_create_bill(self):
        for wizard in self:
            order = wizard.purchase_line_id.order_id
            wizard.create_bill = bool(order) and order.invoice_status != 'to invoice'

    def action_confirm(self):
        self.ensure_one()
        if not self.purchase_line_id or self.purchase_line_id not in self.candidate_line_ids:
            raise UserError(_("Pick a confirmed purchase order line of %(supplier)s for %(product)s.",
                              supplier=self.supplier_id.display_name,
                              product=self.product_id.display_name))
        self.move_id._jtl_overage_attach(self.purchase_line_id)
        order = self.purchase_line_id.order_id
        if self.create_bill and order.invoice_status == 'to invoice':
            return order.action_create_invoice()
        return {'type': 'ir.actions.act_window_close'}
