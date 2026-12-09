# -*- coding: utf-8 -*-
import pytz

from odoo import api, fields, models, _


class PurchaseOrder(models.Model):
    """Soft warning around the fulfiller's purchase order cutoff.

    With nightly inbound batches, an order confirmed after the cutoff (config
    parameter ``jtl_ffn_connector_by_luumos.po_cutoff_time``, default 17:30,
    in the instance's time zone) is not in tonight's batch. The banner says
    so; confirmation is never blocked."""
    _inherit = 'purchase.order'

    luumos_jtl_cutoff_warning = fields.Char(
        compute='_compute_jtl_cutoff_warning', string='JTL Cutoff Warning')

    @api.depends('state', 'date_approve', 'partner_id',
                 'picking_ids.state', 'picking_ids.luumos_jtl_inbound_batch_id', 'picking_ids.luumos_jtl_sync')
    def _compute_jtl_cutoff_warning(self):
        self.luumos_jtl_cutoff_warning = False
        instance = self.env['luumos.jtl.connector'].sudo().search([], limit=1)
        if not instance:
            return
        cutoff = instance._jtl_po_cutoff_time()
        now = instance._jtl_local_now()
        local_tz = instance._jtl_timezone()
        label = cutoff.strftime('%H:%M')
        for order in self:
            if order.state == 'cancel':
                continue
            if instance._get_effective_inbound_handling(order.partner_id) != 'aggregated_nightly':
                continue
            if order.state in ('draft', 'sent'):
                if now.time() > cutoff:
                    order.luumos_jtl_cutoff_warning = _(
                        "It is past today's %(cutoff)s cutoff (%(tz)s): an order confirmed now "
                        "won't reach JTL tonight and ships to the fulfiller tomorrow evening.",
                        cutoff=label, tz=local_tz.zone)
            elif order.state in ('purchase', 'done') and order.date_approve:
                approved = order.date_approve.replace(tzinfo=pytz.utc).astimezone(local_tz)
                open_receipts = order.picking_ids.filtered(
                    lambda p: p.state not in ('done', 'cancel')
                    and p.picking_type_id.code == 'incoming'
                    and not p.luumos_jtl_inbound_batch_id and not p.luumos_jtl_sync)
                if approved.date() == now.date() and approved.time() > cutoff and open_receipts:
                    order.luumos_jtl_cutoff_warning = _(
                        "Confirmed after today's %s cutoff: this order won't reach JTL tonight "
                        "and ships to the fulfiller tomorrow evening.", label)
