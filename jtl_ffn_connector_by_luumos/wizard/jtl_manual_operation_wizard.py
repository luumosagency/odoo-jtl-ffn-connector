# -*- coding: utf-8 -*-
"""Manual Operation wizard on the JTL instance.

Re-runs one JTL sync for records that were not imported or exported
properly. Import pastes ids (JTL id, jfsku, SKU or Odoo transfer name), export
picks Odoo records. Every handler reuses the connector's existing sync code,
so a manual run behaves exactly like the cron would.
"""
import logging
import re
from urllib.parse import quote

from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)

_JTL_SUPPORTED_DIRECTIONS = {
    'return': ('import', 'export'),
    'outbound': ('import', 'export'),
    'inbound': ('import', 'export'),
    'stock': ('import',),
    'product': ('import', 'export'),
}


class JtlManualOperationWizard(models.TransientModel):
    _name = 'luumos.jtl.manual.operation.wizard'
    _description = 'JTL Manual Operation'

    jtl_instance_id = fields.Many2one(
        'luumos.jtl.connector', string='JTL Instance', required=True,
        default=lambda self: self.env.context.get('active_id'))
    operation = fields.Selection([
        ('return', 'Return'),
        ('outbound', 'Outbound (Delivery)'),
        ('inbound', 'Inbound (Receipt)'),
        ('stock', 'Stock'),
        ('product', 'Product'),
    ], required=True, default='return')
    direction = fields.Selection([
        ('import', 'Import (JTL → Odoo)'),
        ('export', 'Export (Odoo → JTL)'),
    ], required=True, default='import')
    external_ids = fields.Text(
        string='IDs',
        help="One per line (or comma separated).\n"
             "Return: JTL returnId or merchantReturnNumber.\n"
             "Outbound / Inbound: JTL id or the Odoo transfer name.\n"
             "Stock / Product: jfsku or Odoo internal reference (SKU).")
    picking_ids = fields.Many2many('stock.picking', string='Transfers')
    product_ids = fields.Many2many('product.product', string='Products')
    result_summary = fields.Text(readonly=True)

    @api.onchange('operation')
    def _onchange_operation(self):
        if self.direction not in _JTL_SUPPORTED_DIRECTIONS[self.operation]:
            self.direction = _JTL_SUPPORTED_DIRECTIONS[self.operation][0]

    @api.constrains('operation', 'direction')
    def _check_direction(self):
        for wizard in self:
            if wizard.direction not in _JTL_SUPPORTED_DIRECTIONS[wizard.operation]:
                raise ValidationError(_(
                    "%(op)s cannot be run as %(dir)s.",
                    op=dict(self._fields['operation'].selection)[wizard.operation],
                    dir=dict(self._fields['direction'].selection)[wizard.direction]))

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _jtl_split_ids(text):
        seen = []
        for raw in re.split(r'[\n,;]+', text or ''):
            value = raw.strip()
            if value and value not in seen:
                seen.append(value)
        return seen

    def _jtl_get_json(self, endpoint):
        """GET a merchant endpoint; returns the JSON body or None."""
        response = self.jtl_instance_id._make_jtl_api_call(endpoint, method="GET")
        if response.status_code != 200 or not response.content:
            return None
        return response.json()

    def _jtl_find_one(self, resource, field_name, value):
        """First item of /<resource>?$filter=<field> eq '<value>'."""
        odata_filter = quote(f"{field_name} eq '{value}'", safe='')
        data = self._jtl_get_json(f"/api/v1/merchant/{resource}?$filter={odata_filter}&$top=2")
        for item in (data or {}).get('items', []) or []:
            if item.get(field_name) == value:
                return item
        return None

    def _jtl_find_picking(self, sync_type, value):
        """Odoo transfer of this JTL type by JTL id or by name."""
        Picking = self.env['stock.picking']
        picking = Picking.search([('luumos_jtl_outbound_inbound_id', '=', value)], limit=1)
        if not picking:
            picking = Picking.search([('name', '=', value)], limit=1)
        # Covers internal transfers synced through a mapping as well.
        if picking and picking._resolve_jtl_sync_type(self.jtl_instance_id) != sync_type:
            return Picking
        return picking

    def _jtl_find_product(self, value):
        Product = self.env['product.product'].with_context(active_test=False)
        product = Product.search([('luumos_jtl_external_id', '=', value)], limit=1)
        return product or Product.search([('default_code', '=', value)], limit=1)

    # ------------------------------------------------------------------
    # Import handlers — each returns (status, message) for one id
    # ------------------------------------------------------------------
    def _jtl_import_return(self, value):
        data = self._jtl_get_json(f'/api/v1/merchant/returns/{quote(value, safe="")}')
        if not data:
            data = self._jtl_find_one('returns', 'merchantReturnNumber', value)
        if not data:
            return 'failed', _("not found in JTL")
        line_model = self.env['luumos.jtl.return.data.queue.line']
        existing = line_model._find_existing_return_picking(data)
        if existing:
            if existing.state in ('done', 'cancel'):
                return 'skipped', _("already in Odoo as %s (%s)", existing.name, existing.state)
            existing._fetch_jtl_return_info(self.jtl_instance_id, data.get('returnId'))
            return 'updated', _("status refreshed on %s (JTL: %s, Odoo: %s)",
                                existing.name, data.get('state'), existing.state)
        status, failed_logs = line_model._import_jtl_return(data, self.jtl_instance_id)
        if status == 'failed':
            return 'failed', '; '.join(failed_logs.mapped('message')) or _("import failed")
        picking = line_model._find_existing_return_picking(data)
        return status, picking.name if picking else ''

    def _jtl_import_picking(self, sync_type, value):
        picking = self._jtl_find_picking(sync_type, value)
        if not picking:
            return 'failed', _("no %s transfer in Odoo for this id or name", sync_type)
        jtl_id = picking.luumos_jtl_outbound_inbound_id
        if not jtl_id:
            if sync_type == 'outbound':
                item = self._jtl_find_one('outbounds', 'merchantOutboundNumber', picking.name)
                jtl_id = item and item.get('outboundId')
            else:
                jtl_id = self.jtl_instance_id._lookup_jtl_inbound_id(picking.name)
            if not jtl_id:
                return 'failed', _("%s was never sent to JTL", picking.name)
            picking.luumos_jtl_outbound_inbound_id = jtl_id
        state_before = picking.state
        if sync_type == 'outbound':
            picking._fetch_jtl_outbound_info(self.jtl_instance_id, jtl_id)
        else:
            picking._fetch_jtl_inbound_info(self.jtl_instance_id, jtl_id)
        message = _("%s: JTL %s, Odoo %s → %s", picking.name,
                    picking.luumos_jtl_shipping_status or '-', state_before, picking.state)
        if picking.luumos_jtl_shipping_status in ('Shipped', 'Completed') and picking.state != 'done':
            return 'failed', message + _(" — shipped in JTL but not validated (transfer not Ready)")
        return 'updated', message

    def _jtl_import_outbound(self, value):
        return self._jtl_import_picking('outbound', value)

    def _jtl_import_inbound(self, value):
        return self._jtl_import_picking('inbound', value)

    def _jtl_import_stock(self, value):
        product = self._jtl_find_product(value)
        if not product:
            return 'failed', _("no product with this jfsku or SKU")
        if not product.luumos_jtl_external_id:
            return 'failed', _("%s has no jfsku — import the product first", product.display_name)
        before = product.with_context(location=self.jtl_instance_id.jtl_stock_location_id.id).qty_available
        product.action_sync_stock_jtl()
        product.invalidate_recordset(['qty_available'])
        after = product.with_context(location=self.jtl_instance_id.jtl_stock_location_id.id).qty_available
        return 'updated', _("%s: on hand %s → %s", product.display_name, before, after)

    def _jtl_import_product(self, value):
        product = self._jtl_find_product(value)
        data = self._jtl_get_json(f'/api/v1/merchant/products/{quote(value, safe="")}')
        if not data:
            sku = product.default_code if product else value
            data = self._jtl_find_one('products', 'merchantSku', sku)
        if not data or not data.get('jfsku'):
            return 'failed', _("not found in JTL")
        if not product:
            product = self._jtl_find_product(data.get('merchantSku') or '')
        if not product:
            return 'failed', _("jfsku %s has no Odoo product with SKU %s",
                               data['jfsku'], data.get('merchantSku'))
        if product.luumos_jtl_external_id == data['jfsku']:
            return 'skipped', _("%s already linked to %s", product.display_name, data['jfsku'])
        vals = {'luumos_jtl_external_id': data['jfsku'], 'luumos_jtl_sync': True,
                'luumos_jtl_last_sync_date': fields.Datetime.now()}
        if not product.luumos_jtl_initial_sync:
            vals['luumos_jtl_initial_sync'] = fields.Datetime.now()
        product.write(vals)
        return 'updated', _("%s linked to jfsku %s", product.display_name, data['jfsku'])

    # ------------------------------------------------------------------
    # Export handlers
    # ------------------------------------------------------------------
    def _jtl_export_pickings(self):
        results = []
        for picking in self.picking_ids:
            if picking._resolve_jtl_sync_type(self.jtl_instance_id) != self.operation:
                results.append((picking.name, 'failed', _("not a JTL %s transfer", self.operation)))
                continue
            try:
                with self.env.cr.savepoint():
                    picking.action_sync_to_jtl()
                    picking.invalidate_recordset()
                results.append((picking.name, 'exported',
                                picking.luumos_jtl_outbound_inbound_id or _("queued — check the queue log")))
            except (UserError, ValidationError) as error:
                results.append((picking.name, 'failed', str(error)))
        return results

    def _jtl_export_product(self):
        results = []
        for product in self.product_ids:
            try:
                with self.env.cr.savepoint():
                    product.action_sync_to_jtl()
                    product.invalidate_recordset()
                results.append((product.display_name, 'exported',
                                product.luumos_jtl_external_id or _("queued — check the queue log")))
            except (UserError, ValidationError) as error:
                results.append((product.display_name, 'failed', str(error)))
        return results

    # ------------------------------------------------------------------
    # Run
    # ------------------------------------------------------------------
    def action_execute(self):
        self.ensure_one()
        if self.direction == 'import':
            ids = self._jtl_split_ids(self.external_ids)
            if not ids:
                raise UserError(_("Enter at least one id."))
            handler = getattr(self, '_jtl_import_%s' % self.operation)
            results = []
            for value in ids:
                try:
                    with self.env.cr.savepoint():
                        status, message = handler(value)
                except Exception as error:  # noqa: BLE001 — one bad id never stops the batch
                    _logger.exception("JTL manual %s import failed for %s", self.operation, value)
                    status, message = 'failed', str(error)
                results.append((value, status, message))
        else:
            if self.operation == 'product':
                if not self.product_ids:
                    raise UserError(_("Select at least one product."))
                results = self._jtl_export_product()
            else:
                if not self.picking_ids:
                    raise UserError(_("Select at least one transfer."))
                results = self._jtl_export_pickings()
        return self._jtl_report(results)

    def _jtl_report(self, results):
        op_label = dict(self._fields['operation'].selection)[self.operation]
        counts = {}
        for _ref, status, _msg in results:
            counts[status] = counts.get(status, 0) + 1
        headline = _("Manual operation — %(op)s %(dir)s: %(counts)s",
                     op=op_label, dir=self.direction,
                     counts=', '.join(f'{n} {s}' for s, n in sorted(counts.items())))
        rows = Markup('').join(
            Markup('<li><b>%s</b> — %s: %s</li>') % (ref, status, msg or '')
            for ref, status, msg in results)
        self.jtl_instance_id.message_post(
            body=Markup('<p>%s</p><ul>%s</ul>') % (headline, rows))
        self.result_summary = '\n'.join(
            [headline] + [f'{ref} — {status}: {msg or ""}' for ref, status, msg in results])
        return {
            'type': 'ir.actions.act_window',
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }
