# -*- coding: utf-8 -*-
import base64
import logging
import re
from datetime import timedelta

import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# JTL outbound statuses in which the fulfiller has not started picking. Only
# these may still be cancelled; Locked counts as too late.
JTL_OUTBOUND_CANCELLABLE = ('Preparation', 'Pending', 'Acknowledged')

class StockPicking(models.Model):
    _inherit = 'stock.picking'

    luumos_jtl_sync = fields.Boolean(string='Sync to JTL', copy=False, help='If the box is checked the Transfer is synced to JTL.')
    luumos_jtl_initial_sync = fields. Datetime(string='Initial Sync Date', copy=False, help='Shows the initial sync date to JTL of the Transfer.')
    luumos_jtl_last_sync_date = fields.Datetime(string='Last Sync Date', copy=False, help='Shows the last updated sync date to JTL of the Transfer.')
    luumos_jtl_validation_date = fields.Datetime(string='Validation Date', copy=False, help='Shows the date of validation of the Transfer through JTL Connector.')
    luumos_jtl_outbound_inbound_id = fields.Char(string='JTL id (outboundId/inboundId)', copy=False)
    luumos_jtl_shipping_status = fields.Char(string='JTL Shipping Status', copy=False)
    luumos_jtl_absorbed_return_ids = fields.Char(
        string='Absorbed JTL return ids', copy=False,
        help='Comma-delimited JTL returnId / merchantReturnNumber values this '
             'return also answers for. Written when a parcel arrives carrying '
             'another order\'s delivery slip and the goods belong to this '
             'already-announced return: the arrival is completed '
             'here instead of booked a second time, and this field is what '
             'stops the next sync tick from re-importing it.')
    luumos_jtl_sync_process = fields.Selection([('success', 'Success'), ('failed', 'Failed'), ('in_queue', 'In Queue')], string='Sync Process Status', tracking=True)
    luumos_jtl_inbound_batch_id = fields.Many2one(
        'luumos.jtl.inbound.batch', string='JTL Inbound Batch', copy=False, index=True, ondelete='set null',
        help='Nightly per-supplier JTL batch this picking was included in under the '
             'aggregated inbound handling mode. Blank for pickings handled via the '
             'legacy 1:1 flow.')
    luumos_jtl_inbound_overage = fields.Boolean(
        string='JTL Overage Adjustment', copy=False,
        help='Receipt created by the nightly batch reader for units '
             'JTL booked beyond what the batch pickings asked for. Vendor location '
             'to JTL stock, validated at once, no purchase order behind it, so no '
             'vendor bill is implied. Procurement reviews it (Phase 4).')
    luumos_jtl_pricelist_id = fields.Many2one('product.pricelist', string='Custom Pricelist', tracking=True,
                                          help="Pricelist used to set product prices for internal transfers while syncing with JTL. Falls back to sales price if not found.")
    luumos_jtl_return_tracking_ref = fields.Char(
        string='Return Label Tracking', copy=False,
        help='Tracking number of the return label the fulfiller packed with the parcel.')
    luumos_jtl_return_carrier_id = fields.Many2one(
        'delivery.carrier', string='Return Label Carrier', copy=False,
        help='Carrier of the return label the fulfiller packed with the parcel.')
    luumos_jtl_outbound_hold = fields.Boolean(
        string='Hold from JTL', copy=False, tracking=True,
        help='While set, this delivery is not sent to JTL, neither by the '
             'scheduled job nor by hand. Clear it to release the delivery.')

    def _luumos_jtl_outbound_held(self):
        """Extension point: True while this delivery must not go to JTL yet
        (an order the customer may still edit, an exchange waiting for the
        returned item, ...). Checked on every path that sends a delivery: the
        scheduled job, the manual sync and the queue at send time.
        Default: the delivery's own "Hold from JTL" box."""
        self.ensure_one()
        return bool(self.luumos_jtl_outbound_hold)

    def _luumos_jtl_ensure_carrier(self):
        """Extension point: called before a delivery without a shipping method
        is sent to JTL, to pick one (carrier rules, for example). Without one
        the outbound uses the instance's default JTL shipping method.
        Default: nothing."""
        return

    @api.model
    def _luumos_jtl_outbound_exclusion_domain(self):
        """Extension point: domain terms (on stock.picking) that keep
        deliveries out of the scheduled JTL export in the first place, for
        holds that can be expressed as a search (deliveries that were already
        fulfilled elsewhere, for example). ``_luumos_jtl_outbound_held`` is
        still checked on each delivery afterwards."""
        return [('luumos_jtl_outbound_hold', '=', False)]

    @api.model
    def _jtl_already_queued_outbound(self, pickings, instance):
        """Of `pickings`, the ones that already have an export queue line.

        A delivery can reach the outbound queue twice — an internal-sync
        mapping that matches in two consecutive states, or a cron tick landing
        on top of a manual "Sync To JTL" — and each pass used to create a
        second export line for the same picking, so the queue processed the
        same delivery twice.

        This guard lives on master (18.0.1.x) and was lost when the 18.0.2.x
        line was re-authored; without it a promotion silently reintroduces the
        duplicates. One search for the whole batch rather than master's
        per-picking `search_count` — same answer, no N+1.
        """
        if not pickings:
            return self.browse()
        # A done line belongs to an outbound JTL already has. When that
        # outbound is cancelled because the order changed, the delivery is
        # unlinked (`_jtl_resend_outbound`) and must be sendable again.
        lines = self.env['luumos.jtl.outbound.data.queue.line'].search([
            ('jtl_delivery_id', 'in', pickings.ids),
            ('jtl_instance_id', '=', instance.id),
            ('jtl_type', '=', 'export'),
            ('state', '!=', 'done'),
        ])
        return self.browse(lines.jtl_delivery_id.ids)

    def _jtl_already_queued_inbound(self, pickings, instance):
        """Of `pickings`, the ones with an open (draft/failed) inbound line.

        Without this, one picking could collect several open lines. Only open lines
        count: a picking whose line was cancelled may be queued again.
        """
        if not pickings:
            return self.browse()
        lines = self.env['luumos.jtl.inbound.data.queue.line'].search([
            ('jtl_delivery_id', 'in', pickings.ids),
            ('jtl_instance_id', '=', instance.id),
            ('state', 'in', ['draft', 'failed']),
        ])
        return self.browse(lines.jtl_delivery_id.ids)

    def action_sync_to_jtl(self):
        """ Syncs the transfer to JTL FFN """
        instance = self.env['luumos.jtl.connector'].search([('active', '=', True)], limit=1)
        if not instance:
            raise UserError(_("No active JTL connector found."))
        # Collect all internal mapping operation types for detection
        internal_op_types = instance.jtl_internal_sync_mapping_ids.mapped('jtl_operation_type_id')

        operation_types = set()
        for picking in self:
            if picking.picking_type_id in internal_op_types:
                operation_types.add('internal')
            elif picking.picking_type_id in instance.jtl_outbound_operation_types_ids:
                operation_types.add('outbound')
            elif picking.picking_type_id in instance.jtl_inbound_operation_types_ids:
                operation_types.add('inbound')
            elif picking.picking_type_id in instance.jtl_return_operation_types_ids:
                operation_types.add('return')

        if len(operation_types) > 1:
            raise UserError(
                "Please select transfers of the same operation type to sync together.")

        if not operation_types:
            raise UserError(_("None of the selected transfers uses an operation type set up on the JTL connector."))

        op_type = operation_types.pop()
        if op_type == 'internal':
            transfers = self.filtered(
                lambda p: not p.luumos_jtl_sync and not p.luumos_jtl_outbound_inbound_id
                and p.luumos_jtl_sync_process not in ['failed', 'success', 'in_queue']
            )
            if transfers:
                outbound_pickings = self.env['stock.picking']
                inbound_pickings = self.env['stock.picking']
                for picking in transfers:
                    mapping = instance.jtl_internal_sync_mapping_ids.filtered(
                        lambda m: m.jtl_operation_type_id == picking.picking_type_id
                        and m.jtl_trigger_status == picking.state
                        and (m.jtl_source_location_all or m.jtl_source_location_id == picking.location_id)
                        and (m.jtl_destination_location_all or m.jtl_destination_location_id == picking.location_dest_id)
                    )
                    if not mapping:
                        continue
                    mapping = mapping[0]
                    if mapping.jtl_sync_as == 'outbound':
                        outbound_pickings |= picking
                    else:
                        inbound_pickings |= picking
                to_queue = outbound_pickings - self._jtl_already_queued_outbound(
                    outbound_pickings, instance)
                if to_queue:
                    queue = self.env['luumos.jtl.outbound.data.queue'].create([{
                        'jtl_instance_id': instance.id,
                        'sync_type': 'manual',
                    }])
                    for picking in to_queue:
                        self.env['luumos.jtl.outbound.data.queue.line'].create([{
                            'jtl_instance_id': instance.id,
                            'jtl_outbound_queue_id': queue.id,
                            'jtl_delivery_id': picking.id,
                            'jtl_type': 'export',
                        }])
                    queue.jtl_outbound_queue_line_ids.jtl_process_outbound_queue_lines(manual=True)
                inbound_pickings -= self._jtl_already_queued_inbound(
                    inbound_pickings, instance)
                if inbound_pickings:
                    queue = self.env['luumos.jtl.inbound.data.queue'].create([{
                        'jtl_instance_id': instance.id,
                        'sync_type': 'manual',
                    }])
                    for picking in inbound_pickings:
                        self.env['luumos.jtl.inbound.data.queue.line'].create([{
                            'jtl_instance_id': instance.id,
                            'jtl_inbound_queue_id': queue.id,
                            'jtl_delivery_id': picking.id,
                            'jtl_type': 'export',
                        }])
                    queue.jtl_inbound_queue_line_ids.jtl_process_inbound_queue_lines(manual=True)

        elif op_type == 'outbound':
            transfers = self.filtered(
                lambda p: p.picking_type_id in instance.jtl_outbound_operation_types_ids
                and p.state == instance.jtl_outbound_trigger_status
                and not p.luumos_jtl_sync and not p.luumos_jtl_outbound_inbound_id
                and p.luumos_jtl_sync_process not in ['failed', 'success', 'in_queue']
                and not p._luumos_jtl_outbound_held()
            )
            if transfers:
                queue = self.env['luumos.jtl.outbound.data.queue'].create([{
                    'jtl_instance_id': instance.id,
                    'sync_type': 'manual',
                }])
                for picking in transfers:
                    self.env['luumos.jtl.outbound.data.queue.line'].create([{
                        'jtl_instance_id': instance.id,
                        'jtl_outbound_queue_id': queue.id,
                        'jtl_delivery_id': picking.id,
                        'jtl_type': 'export',
                    }])
                queue_lines = queue.jtl_outbound_queue_line_ids
                queue_lines.jtl_process_outbound_queue_lines(manual=True)

        elif op_type == 'inbound':
            transfers = self.filtered(
                lambda p: p.picking_type_id in instance.jtl_inbound_operation_types_ids
                and p.state == instance.jtl_inbound_trigger_status
                and not p.luumos_jtl_sync and not p.luumos_jtl_outbound_inbound_id
                and p.luumos_jtl_sync_process not in ['failed', 'success', 'in_queue']
            )
            transfers -= self._jtl_already_queued_inbound(transfers, instance)
            if transfers:
                queue = self.env['luumos.jtl.inbound.data.queue'].create([{
                    'jtl_instance_id': instance.id,
                    'sync_type': 'manual',
                }])
                for picking in transfers:
                    self.env['luumos.jtl.inbound.data.queue.line'].create([{
                        'jtl_instance_id': instance.id,
                        'jtl_inbound_queue_id': queue.id,
                        'jtl_delivery_id': picking.id,
                        'jtl_type': 'export',
                    }])
                queue_lines = queue.jtl_inbound_queue_line_ids
                queue_lines.jtl_process_inbound_queue_lines(manual=True)

        elif op_type == 'return':
            transfers = self.filtered(
                lambda p: p.picking_type_id in instance.jtl_return_operation_types_ids
                and p.state == instance.jtl_return_trigger_status
                and not p.luumos_jtl_sync and not p.luumos_jtl_outbound_inbound_id
            )
            if transfers:
                queue = self.env['luumos.jtl.return.data.queue'].create([{
                    'jtl_instance_id': instance.id,
                    'sync_type': 'manual',
                }])
                for picking in transfers:
                    self.env['luumos.jtl.return.data.queue.line'].create([{
                        'jtl_instance_id': instance.id,
                        'jtl_return_queue_id': queue.id,
                        'jtl_delivery_id': picking.id,
                        'jtl_type': 'export',
                    }])
                queue_lines = queue.jtl_return_queue_line_ids
                queue_lines.jtl_process_return_queue_lines(manual=True)

    # ------------------------------------------------------------------
    # Cancel the JTL outbound before Odoo cancels the delivery.
    # ------------------------------------------------------------------
    def _jtl_outbound_cancel_applies(self):
        self.ensure_one()
        return (self.picking_type_code == 'outgoing'
                and self.luumos_jtl_sync
                and bool(self.luumos_jtl_outbound_inbound_id)
                and self.state not in ('done', 'cancel'))

    def _jtl_live_outbound_status(self, instance):
        """(status, response): the outbound's status as JTL reports it now.
        status is None when JTL gave no usable answer."""
        response = instance._make_jtl_api_call(
            f'/api/v1/merchant/outbounds/{self.luumos_jtl_outbound_inbound_id}',
            method="GET")
        if response.status_code == 200 and response.content:
            return (response.json() or {}).get('status') or None, response
        return None, response

    def _jtl_cancel_note(self, message):
        self.message_post(body=message, message_type='comment',
                          subtype_xmlid='mail.mt_note')

    def _jtl_try_cancel_outbound(self, reason=None):
        """Cancel this delivery's JTL outbound if the fulfiller has not started on it.

        Returns 'cancelled' (JTL reports Canceled, Odoo may cancel too),
        'too_late' (picking started or JTL refused, use the return process),
        'not_synced' (nothing at JTL to cancel) or 'error' (JTL unreachable,
        try again later). Never raises.
        """
        self.ensure_one()
        if not self._jtl_outbound_cancel_applies():
            return 'not_synced'
        instance = self.env['luumos.jtl.connector'].search([('active', '=', True)], limit=1)
        if not instance:
            return 'error'
        outbound_id = self.luumos_jtl_outbound_inbound_id
        try:
            status, response = self._jtl_live_outbound_status(instance)
            if status is None:
                if response.status_code == 404:
                    self._jtl_cancel_note(_(
                        'JTL does not know outbound %s: nothing to cancel there.')
                        % outbound_id)
                    return 'not_synced'
                self._jtl_cancel_note(_(
                    'Could not read JTL outbound %(id)s before cancelling '
                    '(HTTP %(code)s). The delivery was not cancelled; try again later.')
                    % {'id': outbound_id, 'code': response.status_code})
                return 'error'
            if status == 'Canceled':
                self.luumos_jtl_shipping_status = status
                return 'cancelled'
            if status not in JTL_OUTBOUND_CANCELLABLE:
                self.luumos_jtl_shipping_status = status
                self._jtl_cancel_note(_(
                    'JTL outbound %(id)s is already %(status)s at the fulfiller, so it '
                    'cannot be cancelled. Use the return process.')
                    % {'id': outbound_id, 'status': status})
                return 'too_late'

            sale = self.sale_id
            put = instance._make_jtl_api_call(
                f'/api/v1/merchant/outbounds/{outbound_id}/status',
                method="PUT",
                payload={
                    'status': 'Canceled',
                    'cancelReason': reason or (
                        'Customer cancellation, Odoo %s' % (sale.name or self.name)),
                })
            if put.status_code == 401 or put.status_code >= 500:
                self._jtl_cancel_note(_(
                    'JTL did not answer the cancellation of outbound %(id)s '
                    '(HTTP %(code)s). The delivery was not cancelled; try again later.')
                    % {'id': outbound_id, 'code': put.status_code})
                return 'error'
            if put.status_code not in (200, 204):
                self.luumos_jtl_shipping_status = status
                self._jtl_cancel_note(_(
                    'JTL refused to cancel outbound %(id)s (HTTP %(code)s): '
                    '%(answer)s. Use the return process.')
                    % {'id': outbound_id, 'code': put.status_code,
                       'answer': (put.text or '').strip()[:500]})
                return 'too_late'

            after, response = self._jtl_live_outbound_status(instance)
            if after is None:
                self._jtl_cancel_note(_(
                    'JTL accepted the cancellation of outbound %(id)s but its '
                    'status could not be read back (HTTP %(code)s). The delivery '
                    'was not cancelled; try again later.')
                    % {'id': outbound_id, 'code': response.status_code})
                return 'error'
            self.luumos_jtl_shipping_status = after
            if after == 'Canceled':
                self._jtl_cancel_note(_(
                    'JTL outbound %(id)s cancelled at the fulfiller (was %(status)s).')
                    % {'id': outbound_id, 'status': status})
                return 'cancelled'
            self._jtl_cancel_note(_(
                'JTL accepted the cancellation of outbound %(id)s but still '
                'reports %(status)s. Use the return process.')
                % {'id': outbound_id, 'status': after})
            return 'too_late'
        except Exception as exc:  # noqa: BLE001 — the caller decides, never a crash
            _logger.exception("JTL outbound %s: cancellation failed", outbound_id)
            self._jtl_cancel_note(_(
                'Cancelling JTL outbound %(id)s failed: %(error)s. The delivery '
                'was not cancelled; try again later.')
                % {'id': outbound_id, 'error': exc})
            return 'error'

    def _jtl_outbound_cancel_blockers(self):
        """{picking: 'too_late'|'error'} for the deliveries JTL would not cancel
        right now. Read-only: run before the first PUT, so that a batch of
        deliveries is cancelled at JTL all or nothing."""
        instance = self.env['luumos.jtl.connector'].search([('active', '=', True)], limit=1)
        blockers = {}
        for picking in self.filtered(lambda p: p._jtl_outbound_cancel_applies()):
            if not instance:
                blockers[picking] = 'error'
                continue
            try:
                status, response = picking._jtl_live_outbound_status(instance)
            except Exception:  # noqa: BLE001 — unreachable is a blocker, not a crash
                _logger.exception("JTL outbound %s: status check failed",
                                  picking.luumos_jtl_outbound_inbound_id)
                blockers[picking] = 'error'
                continue
            if status is None:
                if response.status_code != 404:
                    blockers[picking] = 'error'
            elif status != 'Canceled' and status not in JTL_OUTBOUND_CANCELLABLE:
                picking.luumos_jtl_shipping_status = status
                blockers[picking] = 'too_late'
        return blockers

    @api.model
    def _jtl_blocked_message(self, blocked):
        lines = []
        for picking, result in blocked.items():
            if result == 'too_late':
                lines.append(_('%(name)s: already in picking at JTL (status %(status)s), '
                               'use the return process.')
                             % {'name': picking.name,
                                'status': picking.luumos_jtl_shipping_status or '?'})
            else:
                lines.append(_('%s: JTL could not be reached, try again later.')
                             % picking.name)
        return '\n'.join(lines)

    def _jtl_resend_outbound(self):
        """Unlink deliveries whose JTL outbound was just cancelled because the
        order changed, so the outbound cron sends them again with the lines
        that are left. A delivery with nothing left is not re-sent."""
        for picking in self:
            outbound_id = picking.luumos_jtl_outbound_inbound_id
            picking.write({
                'luumos_jtl_sync': False,
                'luumos_jtl_outbound_inbound_id': False,
                'luumos_jtl_sync_process': False,
                'luumos_jtl_shipping_status': False,
            })
            if picking.state == 'cancel':
                continue
            picking._jtl_cancel_note(_(
                'The order changed: JTL outbound %s was cancelled and the delivery '
                'is sent to JTL again with the remaining lines on the next '
                'outbound sync.') % outbound_id)

    def action_cancel(self):
        """A JTL-synced delivery is cancelled at JTL first.

        Interactive callers get a UserError when JTL is too late or
        unreachable. Automated callers pass a dict in the context key
        ``jtl_outbound_cancel_results``: they get {picking_id: result} back,
        and the deliveries JTL could not cancel stay open for the return
        process. ``jtl_skip_outbound_cancel`` skips the JTL call, for a cancel
        that JTL itself started.

        Several deliveries are checked at JTL before the first one is
        cancelled there, so a UserError never leaves an outbound cancelled at
        JTL while its delivery stays open in Odoo.
        """
        if self.env.context.get('jtl_skip_outbound_cancel'):
            return super().action_cancel()
        results = self.env.context.get('jtl_outbound_cancel_results')
        automated = isinstance(results, dict)
        applicable = self.filtered(lambda p: p._jtl_outbound_cancel_applies())
        blocked = {}
        if len(applicable) > 1:
            blocked = applicable._jtl_outbound_cancel_blockers()
            if blocked and not automated:
                raise UserError(self._jtl_blocked_message(blocked))
            for picking, result in blocked.items():
                results[picking.id] = result
        cancelled_at_jtl = False
        for picking in applicable - self.browse([p.id for p in blocked]):
            result = picking._jtl_try_cancel_outbound()
            if automated:
                results[picking.id] = result
            if result in ('too_late', 'error'):
                blocked[picking] = result
            elif result == 'cancelled':
                cancelled_at_jtl = True
        # Raising after JTL already cancelled one of them would roll that one
        # back in Odoo only; cancel what JTL cancelled and say what is left.
        if blocked and not automated and not cancelled_at_jtl:
            raise UserError(self._jtl_blocked_message(blocked))
        to_cancel = self - self.browse([p.id for p in blocked])
        res = True
        if to_cancel:
            res = super(StockPicking, to_cancel.with_context(
                jtl_skip_outbound_cancel=True)).action_cancel()
        if blocked and not automated:
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Not cancelled at JTL'),
                    'message': self._jtl_blocked_message(blocked),
                    'type': 'warning',
                    'sticky': True,
                },
            }
        return res

    def button_validate(self):
        """Validate, then raise the credit note for a JTL return.

        Validation is the moment the goods are provably back, and it covers
        both entry points: the importer's auto-validate when JTL reports the
        return `Arrived`, and a person validating the picking later.

        The helper only touches sale lines carrying THIS picking's
        `luumos_jtl_return_picking_id`, so this is a no-op for receipts, inbound
        transfers and returns that did not come from JTL.
        """
        res = super().button_validate()
        for picking in self.filtered(
                lambda p: p.state == 'done' and p.picking_type_code == 'incoming'):
            picking._jtl_create_return_credit_note()
        return res

    def _jtl_return_sale_order(self):
        """The sale order this return picking belongs to.

        ``sale_id`` is set on returns the connector books itself; returns
        created from the delivery (the Return wizard, the JTL importer's own
        copy) carry it only through the returned move.
        """
        self.ensure_one()
        if self.sale_id:
            return self.sale_id
        for move in self.move_ids:
            orig = move.origin_returned_move_id
            if orig and orig.sale_line_id and orig.sale_line_id.order_id:
                return orig.sale_line_id.order_id
        return self.env['sale.order']

    def _jtl_create_return_credit_note(self):
        """Create and post the credit note (out_refund) for this return picking.

        Finds all negative SO lines (product + service/discount) linked to this
        picking via luumos_jtl_return_picking_id, builds an out_refund from them and
        posts it. Skips silently if a credit note already exists for these
        lines (qty_to_invoice == 0 means already invoiced), which is what makes
        it safe to call on every validation, and skips orders that were never
        invoiced in Odoo at all (orders billed by a marketplace, for example).

        A return credited at 0.00 (the goods are covered by a free line, see
        ``sale.order.line._luumos_jtl_is_free_line``) still gets its 0.00
        credit note, so the order shows the goods as returned.

        For orders paid outside Odoo (``sale.order._luumos_jtl_is_marketplace_order``)
        the refund is registered on the payment journal of the invoice, or on
        the instance's external refund journal, and customer care is told to
        refund the customer on the marketplace.

        ``_luumos_jtl_after_return_credit_note`` runs once the credit note is
        posted, for sales channel connectors that refund on their side.
        """
        self.ensure_one()
        if self.picking_type_code != 'incoming' or self.state != 'done':
            return

        sale = self._jtl_return_sale_order()
        if not sale:
            return

        # Find all return SO lines linked to this picking (product + service/discount)
        # qty_to_invoice != 0 acts as duplicate guard: once invoiced it becomes 0
        return_lines = sale.order_line.filtered(
            lambda l: l.qty_to_invoice != 0
            and l.luumos_jtl_return_picking_id.id == self.id
        )
        if not return_lines:
            return

        # Orders billed by a marketplace are never invoiced in Odoo: Odoo only
        # carries stock and the negative line. A credit note there would
        # refund an invoice that does not exist, so a posted customer invoice
        # is the signal that there is something to credit.
        if not sale.invoice_ids.filtered(
            lambda m: m.move_type == 'out_invoice' and m.state == 'posted'
        ):
            _logger.info(
                "JTL return %s on %s: no posted customer invoice, skipping the "
                "credit note (stock + negative line only)",
                self.name, sale.name,
            )
            return

        # Build credit note using sale order invoice machinery
        invoice_vals = sale._prepare_invoice()
        invoice_vals['move_type'] = 'out_refund'
        # A sales channel connector may date the invoice on the order date
        # (some payment workflows do). Right for the original invoice, wrong
        # for a credit note raised weeks later: let Odoo date the credit note
        # on its own invoice_date.
        invoice_vals.pop('date', None)

        line_vals_list = []
        for line in return_lines:
            line_vals = line._prepare_invoice_line()
            # Negate qty_to_invoice: negative SO lines become positive on the refund,
            # positive service/fee lines become negative (deduction from refund)
            if 'quantity' in line_vals:
                line_vals['quantity'] = -line_vals['quantity']
            line_vals_list.append(fields.Command.create(line_vals))

        invoice_vals['invoice_line_ids'] = line_vals_list
        credit_note = self.env['account.move'].create(invoice_vals)
        credit_note.action_post()
        self.message_post(body=_(
            "JTL return credit note %s created and posted."
        ) % credit_note.name)
        if sale.currency_id.is_zero(credit_note.amount_total):
            self.message_post(body=_(
                "Credit note %s is 0.00: the returned goods are covered by a "
                "free line, so nothing is refunded."
            ) % credit_note.name)
        if sale._luumos_jtl_is_marketplace_order():
            self._jtl_register_marketplace_refund(sale, credit_note)
        self._luumos_jtl_after_return_credit_note(credit_note)

    def _luumos_jtl_after_return_credit_note(self, credit_note):
        """Extension point: runs after the credit note of a JTL return is
        posted (also for 0.00 notes and orders paid outside Odoo). Use it to
        report the return or refund to a sales channel. Default: nothing."""
        return

    def _jtl_marketplace_refund_journal(self, sale):
        """Journal a refund for an order paid outside Odoo is paid out on.

        The journal the customer's money came in on: the inbound payment
        reconciled against the order's posted customer invoice. The newest
        payment wins when there are several. Falls back to
        ``luumos.jtl.connector.jtl_external_refund_journal_id``; empty when neither
        is set, and the caller leaves the credit note open rather than guess.
        """
        invoices = sale.invoice_ids.filtered(
            lambda m: m.move_type == 'out_invoice' and m.state == 'posted')
        payments = (
            invoices.matched_payment_ids | invoices._get_reconciled_payments()
        ).filtered(
            lambda p: p.payment_type == 'inbound'
            and p.state in ('in_process', 'paid')
        ).sorted(
            key=lambda p: (p.date or fields.Date.today(), p.id), reverse=True)
        journal = payments[:1].journal_id
        if not journal:
            instance = self.env['luumos.jtl.connector'].search(
                [('active', '=', True)], limit=1)
            journal = instance.jtl_external_refund_journal_id
        return journal

    def _jtl_register_marketplace_refund(self, sale, credit_note):
        """Pay the credit note of a return on an order paid outside Odoo out of
        the journal the money came in on, and reconcile it.

        An ``account.payment`` created, posted and reconciled against the
        receivable line, for the credit note's residual (its full amount on a
        fresh note; a re-run pays nothing twice), dated today. Posts the log
        note customer care works from on the sale order.
        Returns the payment, empty when nothing could be registered.
        """
        self.ensure_one()
        Payment = self.env['account.payment']
        if credit_note.currency_id.is_zero(credit_note.amount_residual):
            return Payment
        journal = self._jtl_marketplace_refund_journal(sale)
        if not journal:
            _logger.warning(
                "JTL return %s on %s: marketplace order, no journal to register "
                "the refund of %s on (no reconciled invoice payment, no fallback "
                "journal on the JTL connector); credit note left open",
                self.name, sale.name, credit_note.name)
            sale.message_post(body=_(
                "Marketplace return: no marketplace journal could be resolved "
                "for credit note %s (the invoice carries no reconciled payment "
                "and the JTL connector has no fallback refund journal). The "
                "credit note stays open: register the refund payment by hand, "
                "then refund the customer on the marketplace."
            ) % credit_note.name)
            return Payment
        payment = Payment.create({
            'payment_type': 'outbound',
            'partner_type': 'customer',
            'partner_id': credit_note.commercial_partner_id.id,
            'amount': credit_note.amount_residual,
            'currency_id': credit_note.currency_id.id,
            'journal_id': journal.id,
            'date': fields.Date.context_today(self),
            'memo': credit_note.name,
        })
        payment.action_post()
        if not payment.move_id:
            # Odoo 18 books a journal entry for a payment only when its
            # payment method carries an outstanding account; without one there
            # is nothing to reconcile the credit note with, and saying
            # "registered" would be a lie.
            sale.message_post(body=_(
                "Marketplace return: refund payment %(payment)s registered on "
                "%(journal)s, but that journal's outbound payment method has no "
                "outstanding account, so no journal entry was created and "
                "credit note %(note)s could not be reconciled. Reconcile it by "
                "hand, then refund the customer on the marketplace."
            ) % {'payment': payment.display_name,
                 'journal': journal.display_name,
                 'note': credit_note.name})
            return payment
        receivable = (payment.move_id.line_ids + credit_note.line_ids).filtered(
            lambda l: l.account_id.account_type == 'asset_receivable'
            and l.parent_state == 'posted' and not l.reconciled)
        for account in receivable.account_id:
            receivable.filtered(
                lambda l, a=account: l.account_id == a).reconcile()
        credit_note.matched_payment_ids += payment
        sale.message_post(body=_(
            "Marketplace return: refund payment %(payment)s registered on "
            "%(journal)s; refund the customer on the marketplace."
        ) % {'payment': payment.display_name, 'journal': journal.display_name})
        return payment

    def action_jtl_ffn_order_ref_redirect(self):
        base_urls = {
            'outgoing': 'https://fulfillment.jtl-software.com/merchant/outbounds/',
            'internal': 'https://fulfillment.jtl-software.com/merchant/outbounds/',
            'incoming': 'https://fulfillment.jtl-software.com/merchant/inbounds/',
        }
        url_base = base_urls.get(self.picking_type_code)
        if not url_base:
            return {}
        return {
            'type': 'ir.actions.act_url',
            'url': f'{url_base}{self.luumos_jtl_outbound_inbound_id}',
            'target': 'new',
        }

    def _resolve_jtl_sync_type(self, instance):
        """Determine whether this picking was synced as 'outbound', 'inbound',
        or 'return' in JTL, or 'outbound'/'inbound' via an internal-transfer
        mapping."""
        self.ensure_one()
        if self.picking_type_id in instance.jtl_outbound_operation_types_ids:
            return 'outbound'
        if self.picking_type_id in instance.jtl_inbound_operation_types_ids:
            return 'inbound'
        # Return pickings also participate in JTL. Without this
        # branch the Fetch JTL Info gear-menu action silently no-ops on
        # returns — logs a warning, no user feedback.
        if self.picking_type_id in instance.jtl_return_operation_types_ids:
            return 'return'
        # Internal transfer — match mapping by operation type, locations, and sync direction
        mapping = instance.jtl_internal_sync_mapping_ids.filtered(
            lambda m: m.jtl_operation_type_id == self.picking_type_id
            and (m.jtl_source_location_all or m.jtl_source_location_id == self.location_id)
            and (m.jtl_destination_location_all or m.jtl_destination_location_id == self.location_dest_id)
        )
        if mapping:
            return mapping[0].jtl_sync_as
        return False

    def action_fetch_jtl_outbound_info(self):
        instance = self.env['luumos.jtl.connector'].search([('active', '=', True)], limit=1)
        for picking in self:
            jtl_id = picking.luumos_jtl_outbound_inbound_id
            if not jtl_id:
                continue
            sync_type = picking._resolve_jtl_sync_type(instance)
            if sync_type == 'outbound':
                picking._fetch_jtl_outbound_info(instance, jtl_id)
            elif sync_type == 'inbound':
                picking._fetch_jtl_inbound_info(instance, jtl_id)
            elif sync_type == 'return':
                picking._fetch_jtl_return_info(instance, jtl_id)
            else:
                _logger.warning("Picking %s: no JTL sync type mapping found, skipping fetch.", picking.name)

    def _jtl_return_label_vals(self, attributes):
        """Values for the return label JTL printed with the parcel, read from
        the outbound attributes ``ReturnLabelNumber`` / ``ReturnLabelCompany``.
        The carrier is matched by name against the shipping methods."""
        vals = {}
        for attribute in attributes or []:
            key = attribute.get("key") or ""
            value = attribute.get("value") or ""
            if not value or value == 'false':
                continue
            if key == "ReturnLabelNumber":
                vals['luumos_jtl_return_tracking_ref'] = value
            elif key == "ReturnLabelCompany":
                carrier = self.env['delivery.carrier'].search([('name', '=', value)], limit=1)
                if carrier:
                    vals['luumos_jtl_return_carrier_id'] = carrier.id
        return vals

    def _fetch_jtl_outbound_info(self, instance, outbound_id):
        """Fetch outbound info from JTL and update the picking."""
        outbound_response = instance._make_jtl_api_call(f'/api/v1/merchant/outbounds/{outbound_id}',
                                                        method="GET")
        if outbound_response.status_code == 401:
            _logger.error(f'Authentication failed: 401 Unauthorized while fetching outbound {outbound_id}')
            return
        if outbound_response.status_code != 200 or not outbound_response.content:
            return
        outbound_data = outbound_response.json()
        _logger.info(f"Outbound response: {outbound_data}")
        outbound_status = outbound_data.get("status", False)
        picking_vals = self._jtl_return_label_vals(outbound_data.get("attributes", []))
        if picking_vals:
            self.write(picking_vals)
        if outbound_status not in ["Shipped", "Completed"]:
            self.write({
                'luumos_jtl_shipping_status': outbound_status,
                'luumos_jtl_last_sync_date': fields.Datetime.now()
            })
        else:
            endpoint = f'/api/v1/merchant/outbounds/{outbound_id}/shipping-notifications'
            response = instance._make_jtl_api_call(endpoint, method="GET")
            _logger.info(f"Outbound shipping notification response: {response.json()}")
            if response.status_code == 200 and response.content:
                data_list = response.json()
                if isinstance(data_list, list):
                    for data in data_list:
                        now = fields.Datetime.now()
                        self.luumos_jtl_last_sync_date = now
                        if data.get("outboundStatus", False) == 'Shipped':
                            items = data.get("items", [])
                            # for item in items:
                            #     move_line = self.move_line_ids.filtered(
                            #         lambda rec: rec.product_id.luumos_jtl_external_id == item.get('jfsku', ''))
                            #     move_line.quantity = item.get('quantity', 0)
                            packages = data.get('packages', [])
                            for package in packages:
                                identifiers = package.get('identifier', [])
                                tracking_ids = [iden.get('value', False) for iden in identifiers if
                                                iden.get('identifierType') == 'TrackingId' and iden.get(
                                                    'value', False)] if identifiers else []
                                shipping_method_id = package.get('shippingMethodId', False)
                                weight = package.get('weight', 0)

                                carrier = self.env['delivery.carrier'].search([
                                    ('luumos_jtl_shipping_method_id', '=', shipping_method_id)
                                ], limit=1)

                                if not carrier:
                                    _logger.error(f'Missing Carrier for method ID {shipping_method_id}')
                                if tracking_ids:
                                    self.carrier_tracking_ref = ', '.join(tracking_ids)
                                if carrier:
                                    self.carrier_id = carrier.id
                                self.weight = weight
                            if self.state == 'assigned':
                                self.button_validate()
                                self.luumos_jtl_validation_date = now
                            else:
                                _logger.warning(f"Delivery {self.name} is shipped in JTL and not validated since the delivery is not in ready state!")
                            self.luumos_jtl_shipping_status = data.get("outboundStatus", False)

    def _fetch_jtl_inbound_info(self, instance, inbound_id):
        """Fetch inbound info from JTL and update the picking."""
        response = instance._make_jtl_api_call(f'/api/v1/merchant/inbounds/{inbound_id}',
                                               method="GET")
        if response.status_code == 401:
            _logger.error(f'Authentication failed: 401 Unauthorized while fetching inbound {inbound_id}')
            return
        if response.status_code != 200 or not response.content:
            _logger.error(f'Inbound fetch failed for {self.name}: {response.status_code}')
            return
        data = response.json()
        status = data.get('status')
        items = data.get('items', [])
        total_quantity = sum(item.get('quantity', 0) for item in items)
        total_quantity_open = sum(item.get('quantityOpen', 0) for item in items)

        if status == 'Receipted' and total_quantity_open == 0:
            self.write({
                'luumos_jtl_last_sync_date': fields.Datetime.now(),
                'luumos_jtl_validation_date': fields.Datetime.now(),
                'luumos_jtl_shipping_status': status,
            })
            if self.state not in ('done', 'cancel'):
                self.button_validate()
        elif status == 'Closed':
            if total_quantity_open > 0 and total_quantity_open < total_quantity:
                for item in items:
                    jfsku = item.get('jfsku')
                    received_qty = item.get('quantity', 0.0) - item.get('quantityOpen', 0.0)
                    self.move_ids.filtered(
                        lambda m: m.product_id.luumos_jtl_external_id == jfsku
                    ).write({'quantity': received_qty})
                if self.state not in ('done', 'cancel'):
                    self.with_context(skip_backorder=True, cancel_backorder=False).button_validate()
            elif total_quantity_open == total_quantity:
                _logger.warning(f'Inbound {inbound_id} closed by JTL without receiving any quantity for {self.name}')
                if self.state not in ('done', 'cancel'):
                    self.action_cancel()
            self.write({
                'luumos_jtl_last_sync_date': fields.Datetime.now(),
                'luumos_jtl_validation_date': fields.Datetime.now(),
                'luumos_jtl_shipping_status': status,
            })
        else:
            self.write({
                'luumos_jtl_last_sync_date': fields.Datetime.now(),
                'luumos_jtl_shipping_status': status,
            })

    def _fetch_jtl_return_info(self, instance, return_id):
        """Fetch return info from JTL and update the picking.
        Mirrors the single-picking scope of _fetch_jtl_outbound_info /
        _fetch_jtl_inbound_info. Same logic as the fetch_return_shipping_info
        cron (jtl_return_data_queue.py) but scoped to one picking, no mail
        digest. Called by action_fetch_jtl_outbound_info's dispatch when
        sync_type == 'return'."""
        response = instance._make_jtl_api_call(f'/api/v1/merchant/returns/{return_id}',
                                               method="GET")
        if response.status_code == 401:
            _logger.error(f'Authentication failed: 401 Unauthorized while fetching return {return_id}')
            return
        if response.status_code != 200 or not response.content:
            _logger.error(f'Return fetch failed for {self.name}: {response.status_code}')
            return
        data = response.json()
        return_state = data.get("state")
        now = fields.Datetime.now()
        vals = {
            'luumos_jtl_last_sync_date': now,
        }
        if return_state:
            vals['luumos_jtl_shipping_status'] = return_state
        # Auto-validate on Arrived — matches the fetch_return_shipping_info
        # cron behaviour (jtl_return_data_queue.py:276-280). Only 'arrived'
        # triggers validation; other states (Announced, Closed, etc.) just
        # update the tracking fields.
        if return_state and return_state.lower() == 'arrived':
            if self.state not in ('done', 'cancel'):
                self.button_validate()
            vals['luumos_jtl_validation_date'] = now
        self.write(vals)

    def action_download_jtl_return_label(self):
        """ Download JTL Return Label directly as PDF """
        instance = self.env['luumos.jtl.connector'].search([('active', '=', True)], limit=1)
        if not instance:
            _logger.error("No active JTL connector instance found.")

        try:
            outbound_id = self.luumos_jtl_outbound_inbound_id
            if not outbound_id:
                _logger.error(f"No JTL Outbound ID found for picking {self.name}")
                return

            outbound_response = instance._make_jtl_api_call(
                f'/api/v1/merchant/outbounds/{outbound_id}', method="GET"
            )

            if outbound_response.status_code == 401:
                _logger.error("Authentication failed with JTL. Please check your credentials.")
                return

            if outbound_response.status_code != 200 or not outbound_response.content:
                _logger.error(f"Failed to fetch outbound information for {outbound_id}")
                return

            outbound_data = outbound_response.json()

            merchant_doc_id = None
            attachments = outbound_data.get("attachments", [])
            for att in attachments:
                doc_id = att.get('merchantDocumentId', '')
                if doc_id and "Retourenlabel" in doc_id:
                    merchant_doc_id = doc_id
                    break

            if not merchant_doc_id:
                _logger.error(f"No Return Label found for this delivery: {self.name}.")
                return

            attachment_endpoint = f"/api/v1/merchant/outbounds/{outbound_id}/attachments/{merchant_doc_id}"
            response = instance._make_jtl_api_call(attachment_endpoint, method="GET")

            if response.status_code == 200 and response.content:
                response_data = response.json()
                base64_string = response_data.get("data")

                if not base64_string:
                    _logger.error("Attachment data not found in response.")
                pdf_content = base64.b64decode(base64_string)
                attachment = self.env['ir.attachment'].search([
                    ('name', '=', f"{merchant_doc_id}.pdf"),
                    ('type', '=', 'binary'),
                    ('mimetype', '=', 'application/pdf'),
                    ('res_model', '=', 'stock.picking'),
                    ('res_id', '=', self.id),
                ])
                if not attachment:
                    attachment = self.env['ir.attachment'].create([{
                        'name': f"{merchant_doc_id}.pdf",
                        'type': 'binary',
                        'datas': base64.b64encode(pdf_content),
                        'mimetype': 'application/pdf',
                        'res_model': 'stock.picking',
                        'res_id': self.id,
                        'public': False,
                    }])
                    _logger.info("Created PDF attachment for return label")

                return {
                    'type': 'ir.actions.act_url',
                    'url': '/web/content/%s?download=true' % attachment.id,
                    'target': 'self',
                }

            else:
                _logger.error(f"Failed to download return label. Status: {response.status_code}")
                return

        except Exception as e:
            _logger.error(f"Error downloading return label for delivery {self.name}: {str(e)}")

class StockMove(models.Model):
    _inherit = 'stock.move'

    luumos_jtl_internal_unit_price = fields.Float(string="Internal Transfer Price",
                                       help="Unit price used for internal transfers, based on the selected pricelist or fallback to sales price.")
