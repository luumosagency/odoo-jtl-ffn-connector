# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class JTLLogLines(models.Model):
    _name = 'luumos.jtl.log.lines'
    _description = 'JTL Log Lines'
    _rec_name = 'message'
    _order = 'id desc'
    _inherit = ['mail.thread', 'mail.activity.mixin']

    jtl_instance_id = fields.Many2one('luumos.jtl.connector', string='JTL FFN Instance')
    model_id = fields.Many2one('ir.model', string='Model')
    default_code = fields.Char(string='SKU')
    res_id = fields.Integer(string='Record ID')
    message = fields.Text(string='Message')
    log_line_type = fields.Selection([('success', 'Success'), ('fail', 'Fail')], default='fail')
    type = fields.Selection([('import', 'Import'), ('export', 'Export')], string='Type')
    reference = fields.Char(string='Reference')
    jtl_sync_type = fields.Selection([('product', 'Product Sync'),
                                      ('stock', 'Stock Sync'), ('inbound', 'Inbound Sync'),
                                      ('outbound', 'Outbound Sync'), ('warehouse', 'Warehouse Sync'),
                                      ('return', 'Return'), ('shipping', 'Shipping Method')], string='Sync Type')
    jtl_product_data_queue_line_id = fields.Many2one('luumos.jtl.product.data.queue.line', string='JTL Product Queue Line')
    jtl_stock_data_queue_line_id = fields.Many2one('luumos.jtl.stock.data.queue.line', string='JTL Stock Queue Line')
    jtl_outbound_data_queue_line_id = fields.Many2one('luumos.jtl.outbound.data.queue.line', string='JTL Outbound Queue Line')
    jtl_inbound_data_queue_line_id = fields.Many2one('luumos.jtl.inbound.data.queue.line', string='JTL Inbound Queue Line')
    jtl_return_data_queue_line_id = fields.Many2one('luumos.jtl.return.data.queue.line', string='JTL Return Queue Line')

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        for record in records:
            if record.log_line_type == 'fail':
                record._send_discuss_alert()
        return records

    def _jtl_alert_code(self):
        """Map jtl_sync_type to an alert config code. 'shipping' and 'warehouse' fall through to None (no toggle)."""
        self.ensure_one()
        mapping = {
            'product': 'product',
            'stock': 'stock',
            'outbound': 'outbound',
            'inbound': 'inbound',
            'return': 'return',
        }
        return mapping.get(self.jtl_sync_type)

    def _send_discuss_alert(self):
        """Post a notification to the JTL FFN Watcher Discuss channel for failed log entries."""
        self.ensure_one()
        code = self._jtl_alert_code()
        if code and not self.env['luumos.jtl.alert.config'].is_enabled(code, 'discuss'):
            return

        params = self.env['ir.config_parameter'].sudo()
        user_ids_param = (params.get_param('jtl_ffn_connector_by_luumos.discuss_alert_user_ids') or '').strip()
        if not user_ids_param:
            return

        channel = self.env['discuss.channel'].sudo().search([('name', '=', 'JTL FFN Watcher')], limit=1)
        if not channel:
            return

        sync_type_label = dict(self._fields['jtl_sync_type'].selection).get(self.jtl_sync_type, self.jtl_sync_type or '—')
        operation_label = dict(self._fields['type'].selection).get(self.type, self.type or '—')
        body = (
            f"🔴 <b>JTL FFN — Sync Failure</b><br/>"
            f"<b>Sync Type:</b> {sync_type_label}<br/>"
            f"<b>Operation:</b> {operation_label}<br/>"
            f"<b>Reference:</b> {self.reference or '—'}<br/>"
            f"<b>SKU:</b> {self.default_code or '—'}<br/>"
            f"<b>Message:</b> {self.message or '—'}"
        )
        channel.sudo().message_post(
            body=body,
            message_type='comment',
            subtype_xmlid='mail.mt_comment',
        )

    def open_record(self):
        """Method to open the record related to the log."""
        self.ensure_one()
        try:
            return {
                'name': _(self.reference or ''),
                'type': 'ir.actions.act_window',
                'view_mode': 'form',
                'res_model': self.model_id.model,
                'res_id': self.res_id,
                'target': 'current',
            }
        except Exception as e:
            raise ValidationError(_("Cannot find the record behind this log line."))