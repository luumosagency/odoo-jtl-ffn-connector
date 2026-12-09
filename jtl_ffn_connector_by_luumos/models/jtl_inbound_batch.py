# -*- coding: utf-8 -*-
import logging

from markupsafe import Markup, escape as html_escape

from odoo import api, fields, models, _
from odoo.tools import float_compare, float_is_zero

_logger = logging.getLogger(__name__)


class JTLInboundBatch(models.Model):
    """One aggregated JTL inbound per supplier per night.

    As the fulfiller processes one open inbound per
    supplier, so the Phase 2 nightly writer collapses that supplier's open
    Odoo receipts into a single ``POST /api/v1/merchant/inbounds`` and links
    every included picking to a row of this model. Odoo pickings stay 1:1
    with their purchase orders so vendor billing (PO -> Receipt -> Bill
    3-way match) is untouched; aggregation happens on the JTL side only.
    """
    _name = 'luumos.jtl.inbound.batch'
    _description = 'JTL Inbound Batch (per-supplier aggregation)'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _rec_name = 'merchant_inbound_number'
    _order = 'night_date desc, supplier_id'

    supplier_id = fields.Many2one(
        'res.partner', string='Supplier', required=True, index=True,
        tracking=True,
        help='Vendor whose currently-open inbound pickings are aggregated '
             'into this batch.')
    jtl_instance_id = fields.Many2one(
        'luumos.jtl.connector', string='JTL Instance', required=True, index=True,
        ondelete='restrict',
        help='Which JTL connector this batch was announced to.')
    jtl_inbound_id = fields.Char(
        string='JTL Inbound ID', copy=False, tracking=True,
        help='The JTL-side inboundId returned by POST /inbounds. Empty '
             'until Phase 2 sends the batch.')
    merchant_inbound_number = fields.Char(
        string='Merchant Inbound Number', copy=False, required=True,
        help='Stable per-batch identifier sent as merchantInboundNumber '
             '(format: <supplier.ref>-YYYYMMDD).')
    night_date = fields.Date(
        string='Night Date', required=True, index=True,
        default=fields.Date.context_today, tracking=True,
        help='The batch date; matches the evening the aggregated inbound '
             'was sent to JTL.')
    picking_ids = fields.One2many(
        'stock.picking', 'luumos_jtl_inbound_batch_id',
        string='Pickings',
        help='Odoo receipts included in this batch. Each stays 1:1 with '
             'its own purchase order for vendor billing.')
    picking_count = fields.Integer(
        string='# Pickings', compute='_compute_picking_count')
    reconciled = fields.Boolean(
        string='Reconciled', default=False, copy=False, tracking=True,
        help='Set True once Phase 3 has distributed the JTL receipt data '
             'back to the batch pickings.')
    jtl_status = fields.Char(
        string='JTL Status', copy=False, tracking=True,
        help='Last status read from GET /inbounds/{id}: Preparation, Pending, '
             'PartiallyReceipted, Receipted or Closed. Refreshed by the nightly '
             'writer before it decides whether to send the next batch, and by '
             'the Refresh JTL Status button.')
    jtl_status_date = fields.Datetime(
        string='JTL Status Checked', copy=False,
        help='When jtl_status was last read from JTL.')
    reconciled_date = fields.Datetime(
        string='Reconciled On', copy=False, readonly=True,
        help='When the Phase 3 reader distributed the JTL receipt over the '
             'batch pickings.')
    overage_picking_id = fields.Many2one(
        'stock.picking', string='Overage Adjustment', copy=False, readonly=True,
        help='Validated receipt for units JTL booked beyond what the batch '
             'pickings asked for: vendor location to JTL stock, '
             'no purchase order behind it, so no vendor bill is implied. '
             'Procurement decides in the Phase 4 review whether it belongs '
             'to a purchase order.')

    _JTL_FINAL_STATUSES = ('Receipted', 'Closed')

    _sql_constraints = [
        ('unique_supplier_night_instance',
         'UNIQUE(supplier_id, night_date, jtl_instance_id)',
         'Only one JTL inbound batch per supplier per night per JTL instance.'),
    ]

    @api.depends('picking_ids')
    def _compute_picking_count(self):
        for batch in self:
            batch.picking_count = len(batch.picking_ids)

    def _fetch_jtl_inbound(self):
        """GET /inbounds/{id}. Stores the status on the batch and on its open
        pickings (so the stock reconcile's pending-inbound rule sees units JTL
        already booked) and returns the payload; None when JTL did not answer
        (the caller treats that as 'cannot verify')."""
        self.ensure_one()
        if not self.jtl_inbound_id:
            return None
        try:
            response = self.jtl_instance_id._make_jtl_api_call(
                f'/api/v1/merchant/inbounds/{self.jtl_inbound_id}', method='GET')
        except Exception:  # noqa: BLE001 — unreachable JTL = unverifiable
            return None
        if response.status_code != 200 or not getattr(response, 'content', True):
            return None
        try:
            data = response.json() or {}
        except (ValueError, AttributeError):
            return None
        status = data.get('status') or False
        self.write({'jtl_status': status, 'jtl_status_date': fields.Datetime.now()})
        if status:
            open_pickings = self.picking_ids.filtered(lambda p: p.state not in ('done', 'cancel'))
            if open_pickings:
                open_pickings.write({'luumos_jtl_shipping_status': status})
        return data

    def _fetch_jtl_status(self):
        """Status only; None when JTL did not answer."""
        data = self._fetch_jtl_inbound()
        if data is None:
            return None
        return data.get('status') or False

    def action_refresh_jtl_status(self):
        for batch in self:
            batch._fetch_jtl_status()
        return True

    # ------------------------------------------------------------------
    # Phase 3 reader: distribute the JTL receipt FIFO over the
    # batch pickings, book the overage, mark the batch reconciled.
    # ------------------------------------------------------------------
    def _reconcile_log(self, message):
        """A failed luumos.jtl.log.lines row on this batch (also pings the Discuss
        watcher)."""
        self.ensure_one()
        return self.env['luumos.jtl.log.lines'].create([{
            'jtl_instance_id': self.jtl_instance_id.id,
            'model_id': self.env['ir.model']._get_id('luumos.jtl.inbound.batch'),
            'res_id': self.id,
            'reference': self.merchant_inbound_number,
            'default_code': self.jtl_inbound_id,
            'message': message,
            'log_line_type': 'fail',
            'type': 'import',
            'jtl_sync_type': 'inbound',
        }])

    def _reconcile_from_jtl(self):
        """Read the inbound back from JTL and, once JTL is done with it
        (Receipted or Closed), distribute what was received over the batch
        pickings. Returns ``(outcome, detail, logs)`` with outcome one of
        ``reconciled`` / ``waiting`` / ``failed``."""
        self.ensure_one()
        Log = self.env['luumos.jtl.log.lines']
        if self.reconciled:
            return 'reconciled', 'already reconciled', Log
        if not self.jtl_inbound_id:
            return 'waiting', 'not sent to JTL yet', Log
        data = self._fetch_jtl_inbound()
        if data is None:
            return 'failed', f'JTL did not answer GET /inbounds/{self.jtl_inbound_id}', Log
        status = data.get('status') or ''
        if status not in self._JTL_FINAL_STATUSES:
            return 'waiting', f"JTL status {status or 'unknown'}", Log
        return self._distribute_jtl_receipt(data)

    @staticmethod
    def _jtl_received_per_jfsku(data):
        """received = quantity - quantityOpen per jfsku, never negative."""
        received = {}
        for item in data.get('items') or []:
            jfsku = (item.get('jfsku') or '').strip()
            if not jfsku:
                continue
            qty = float(item.get('quantity') or 0.0) - float(item.get('quantityOpen') or 0.0)
            received[jfsku] = received.get(jfsku, 0.0) + max(qty, 0.0)
        return received

    def _distribute_jtl_receipt(self, data):
        """FIFO by SKU over the batch pickings, oldest scheduled_date first.

        - A picking that receives at least one unit is validated with the
          received quantities; Odoo's backorder mechanic splits what is
          missing into a new picking, which is detached from the batch and
          re-enters the nightly pool.
        - A picking that receives nothing is left untouched and detached from
          the batch, so it is announced again in the next batch.
        - Units JTL booked beyond the batch demand (or for a SKU the batch
          never asked for) become one validated overage receipt.
        """
        self.ensure_one()
        Picking = self.env['stock.picking']
        Log = self.env['luumos.jtl.log.lines']
        prec = self.env['decimal.precision'].precision_get('Product Unit of Measure')
        status = data.get('status') or ''
        now = fields.Datetime.now()
        pickings = self.picking_ids.filtered(
            lambda p: not p.luumos_jtl_inbound_overage and p.state not in ('done', 'cancel')
        ).sorted(key=lambda p: (p.scheduled_date or now, p.id))
        received = self._jtl_received_per_jfsku(data)
        remaining = dict(received)
        expected = {}
        plan = []  # (picking, {move: take})
        for picking in pickings:
            moves = picking.move_ids.filtered(lambda m: m.state not in ('done', 'cancel')).sorted('id')
            picking_plan = {}
            for move in moves:
                jfsku = move.product_id.luumos_jtl_external_id or ''
                expected[jfsku] = expected.get(jfsku, 0.0) + move.product_uom_qty
                left = remaining.get(jfsku, 0.0) if jfsku else 0.0
                take = max(min(move.product_uom_qty, left), 0.0)
                picking_plan[move] = take
                if jfsku and take:
                    remaining[jfsku] = left - take
            plan.append((picking, picking_plan))
        validated = rolled = backorders = Picking
        for picking, picking_plan in plan:
            if float_is_zero(sum(picking_plan.values()), precision_digits=prec):
                rolled |= picking
                continue
            for move, take in picking_plan.items():
                move.write({'quantity': take, 'picked': bool(take)})
            picking.with_context(skip_backorder=True, cancel_backorder=False).button_validate()
            picking.write({
                'luumos_jtl_validation_date': now,
                'luumos_jtl_last_sync_date': now,
                'luumos_jtl_shipping_status': status,
            })
            validated |= picking
            backorders |= Picking.search([('backorder_id', '=', picking.id)])
        detached = rolled | backorders
        if detached:
            detached.write({
                'luumos_jtl_sync': False,
                'luumos_jtl_initial_sync': False,
                'luumos_jtl_last_sync_date': False,
                'luumos_jtl_validation_date': False,
                'luumos_jtl_outbound_inbound_id': False,
                'luumos_jtl_sync_process': False,
                'luumos_jtl_shipping_status': False,
                'luumos_jtl_inbound_batch_id': False,
            })
        overage = {k: v for k, v in remaining.items() if float_compare(v, 0.0, precision_digits=prec) > 0}
        overage_picking, logs = Picking, Log
        if overage:
            overage_picking, logs = self._create_overage_picking(overage, status)
        self.write({
            'reconciled': True,
            'reconciled_date': now,
            'overage_picking_id': overage_picking.id if overage_picking else False,
        })
        self._close_skip_activities()
        if pickings and not any(received.values()):
            logs |= self._reconcile_log(
                f"{self.merchant_inbound_number} is {status} at JTL without a single unit "
                f"received; {len(rolled)} picking(s) returned to the nightly pool.")
        self._post_reconcile_summary(status, expected, received, overage, validated, backorders, rolled, overage_picking)
        detail = (f"{len(validated)} picking(s) validated, {len(backorders)} backorder(s), "
                  f"{len(rolled)} rolled over, {len(overage)} overage SKU(s)")
        return 'reconciled', detail, logs

    def _close_skip_activities(self):
        """The To-Do the writer put on a blocking batch is done
        once the batch is reconciled."""
        summary = self.env['luumos.jtl.connector']._INBOUND_BATCH_SKIP_ACTIVITY_SUMMARY
        activities = self.env['mail.activity'].sudo().search([
            ('res_model', '=', self._name), ('res_id', 'in', self.ids), ('summary', '=', summary)])
        if activities:
            activities.action_feedback(feedback=_('Reconciled from JTL.'))

    def _create_overage_picking(self, overage, status):
        """One validated receipt (vendor location -> JTL stock) for the units
        JTL booked beyond the batch demand. Deliberately not a purchase order:
        nothing here implies a vendor bill. Returns (picking, logs)."""
        self.ensure_one()
        Picking = self.env['stock.picking']
        logs = self.env['luumos.jtl.log.lines']
        instance = self.jtl_instance_id
        supplier = self.supplier_id
        base = self.picking_ids.filtered(lambda p: not p.luumos_jtl_inbound_overage)[:1]
        picking_type = (instance.jtl_inbound_overage_picking_type_id
                        or base.picking_type_id
                        or instance.jtl_inbound_operation_types_ids[:1])
        if not picking_type:
            return Picking, self._reconcile_log(
                f"JTL booked more than announced on {self.merchant_inbound_number} "
                f"({', '.join(f'{k}: {v:g}' for k, v in overage.items())}) but no operation "
                f"type is available to book the overage on.")
        src = (supplier.property_stock_supplier
               or picking_type.default_location_src_id
               or self.env.ref('stock.stock_location_suppliers', raise_if_not_found=False))
        dest = instance.jtl_stock_location_id or picking_type.default_location_dest_id
        moves = []
        for jfsku, qty in overage.items():
            product = self.env['product.product'].search([('luumos_jtl_external_id', '=', jfsku)], limit=1)
            if not product:
                logs |= self._reconcile_log(
                    f"JTL booked {qty:g} unit(s) of unknown jfsku {jfsku} on "
                    f"{self.merchant_inbound_number}; no overage move created.")
                continue
            moves.append((0, 0, {
                'name': product.display_name,
                'product_id': product.id,
                'product_uom_qty': qty,
                'product_uom': product.uom_id.id,
                'location_id': src.id,
                'location_dest_id': dest.id,
                'luumos_jtl_overage_review': 'pending',
                'luumos_jtl_overage_supplier_id': supplier.id,
                'luumos_jtl_overage_batch_id': self.id,
            }))
        if not moves:
            return Picking, logs
        now = fields.Datetime.now()
        picking = Picking.create({
            'partner_id': supplier.id,
            'picking_type_id': picking_type.id,
            'location_id': src.id,
            'location_dest_id': dest.id,
            'origin': f"{self.merchant_inbound_number} overage",
            'luumos_jtl_inbound_batch_id': self.id,
            'luumos_jtl_inbound_overage': True,
            'luumos_jtl_sync': True,
            'luumos_jtl_sync_process': 'success',
            'luumos_jtl_initial_sync': now,
            'luumos_jtl_last_sync_date': now,
            'luumos_jtl_shipping_status': status,
            'move_ids': moves,
        })
        picking.action_confirm()
        for move in picking.move_ids:
            move.write({'quantity': move.product_uom_qty, 'picked': True})
        picking.with_context(skip_backorder=True).button_validate()
        picking.write({'luumos_jtl_validation_date': now})
        picking.message_post(body=Markup(_(
            "<p>Overage adjustment for JTL inbound <b>%(inbound)s</b> (%(number)s): units the fulfiller "
            "booked beyond the receipts of the batch. No purchase order behind this receipt; purchasing "
            "decides whether it belongs to one.</p>")) % {
                'inbound': self.jtl_inbound_id, 'number': self.merchant_inbound_number})
        return picking, logs

    def _post_reconcile_summary(self, status, expected, received, overage, validated, backorders, rolled, overage_picking):
        skus = sorted(set(expected) | set(received), key=lambda k: (k == '', k))
        rows = ''.join(
            f"<tr><td>{html_escape(sku or '(no jfsku)')}</td>"
            f"<td style='text-align:right'>{expected.get(sku, 0.0):g}</td>"
            f"<td style='text-align:right'>{received.get(sku, 0.0):g}</td>"
            f"<td style='text-align:right'>{overage.get(sku, 0.0):g}</td></tr>"
            for sku in skus)
        def names(recs):
            return ', '.join(recs.mapped('name')) or '—'
        self.message_post(body=Markup(_(
            "<p><b>Reconciled from JTL</b> — inbound %(inbound)s is <b>%(status)s</b>.</p>",
            inbound=html_escape(self.jtl_inbound_id or ''), status=html_escape(status)))
            + Markup("<table class='table table-sm' style='width:auto'><tr><th>jfsku</th><th>%s</th>"
                     "<th>%s</th><th>%s</th></tr>") % (_("Announced"), _("Received"), _("Overage"))
            + Markup(rows) + Markup("</table><ul>")
            + Markup("<li>%s</li>") % _("Validated: %(names)s", names=names(validated))
            + Markup("<li>%s</li>") % _("Backorders (back in the pool): %(names)s", names=names(backorders))
            + Markup("<li>%s</li>") % _("Nothing received, back in the pool: %(names)s", names=names(rolled))
            + Markup("<li>%s</li>") % _("Overage adjustment: %(names)s", names=names(overage_picking))
            + Markup("</ul>"))

    def action_reconcile_from_jtl(self):
        """Form button: run the reader now for this batch."""
        lines, ok = [], True
        for batch in self:
            outcome, detail, _logs = batch._reconcile_from_jtl()
            ok = ok and outcome == 'reconciled'
            lines.append(f"{batch.merchant_inbound_number}: {outcome} — {detail}")
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Reconcile from JTL'),
                'message': '\n'.join(lines),
                'type': 'success' if ok else 'warning',
                'sticky': False,
            },
        }

    def action_open_pickings(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': 'Pickings — %s' % (self.merchant_inbound_number or self.night_date),
            'res_model': 'stock.picking',
            'view_mode': 'list,form',
            'domain': [('luumos_jtl_inbound_batch_id', '=', self.id)],
        }
