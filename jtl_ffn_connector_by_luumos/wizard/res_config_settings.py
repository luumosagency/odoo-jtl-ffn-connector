# -*- coding: utf-8 -*-
from odoo import fields, models


class ResConfigSettings(models.TransientModel):
   _inherit = 'res.config.settings'

   luumos_jtl_is_queue_delete = fields.Boolean(string='Delete Queue', config_parameter='jtl_ffn_connector_by_luumos.luumos_jtl_is_queue_delete')
   luumos_jtl_product_queue_dlt = fields.Integer(string='Product Queue Delete (Days)', config_parameter='jtl_ffn_connector_by_luumos.luumos_jtl_product_queue_dlt')
   luumos_jtl_stock_queue_dlt = fields.Integer(string='Stock Queue Delete (Days)', config_parameter='jtl_ffn_connector_by_luumos.luumos_jtl_stock_queue_dlt')
   luumos_jtl_outbound_queue_dlt = fields.Integer(string='Outbound Queue Delete (Days)', config_parameter='jtl_ffn_connector_by_luumos.luumos_jtl_outbound_queue_dlt')
   luumos_jtl_inbound_queue_dlt = fields.Integer(string='Inbound Queue Delete (Days)', config_parameter='jtl_ffn_connector_by_luumos.luumos_jtl_inbound_queue_dlt')
   luumos_jtl_is_logs_delete = fields.Boolean(string='Delete Logs', config_parameter='jtl_ffn_connector_by_luumos.luumos_jtl_is_logs_delete')
   luumos_jtl_logs_dlt = fields.Integer(string='Logs Delete (Days)', config_parameter='jtl_ffn_connector_by_luumos.luumos_jtl_logs_dlt')
   luumos_jtl_execution_log_dlt = fields.Integer(string='Execution Log Delete (Days)', config_parameter='jtl_ffn_connector_by_luumos.luumos_jtl_execution_log_dlt')
   luumos_jtl_po_cutoff_time = fields.Char(
       string='Purchase Order Cutoff (instance time zone)', default='17:30',
       config_parameter='jtl_ffn_connector_by_luumos.po_cutoff_time',
       help='HH:MM. Purchase orders of suppliers on aggregated nightly handling that are '
            'confirmed after this local time show a warning: they will not reach JTL '
            'tonight. Confirmation is never blocked.')

   # Where a Return to sender opens its task. No project: no task. No
   # stage: the project's first open stage.
   luumos_jtl_rts_project_id = fields.Many2one(
       'project.project', string='Return to Sender Project',
       config_parameter='jtl_ffn_connector_by_luumos.rts_project_id')
   luumos_jtl_rts_stage_id = fields.Many2one(
       'project.task.type', string='Return to Sender Stage',
       config_parameter='jtl_ffn_connector_by_luumos.rts_stage_id')
   luumos_jtl_rts_user_ids = fields.Many2many(
       'res.users',
       relation='res_config_settings_luumos_jtl_rts_user_rel',
       column1='res_id',
       column2='user_id',
       string='Return to Sender Assignees',
       help='Users assigned to every Return to sender task.',
   )

   luumos_jtl_discuss_alert_user_ids = fields.Many2many(
       'res.users',
       relation='res_config_settings_luumos_jtl_discuss_alert_user_rel',
       column1='res_id',
       column2='user_id',
       string='Discuss Alert Recipients',
       help='Users who will be subscribed to the JTL FFN Watcher channel and notified via Discuss on sync failures.',
   )

   def set_values(self):
       res = super().set_values()
       discuss_param = ','.join(str(uid) for uid in self.luumos_jtl_discuss_alert_user_ids.ids) if self.luumos_jtl_discuss_alert_user_ids else ''
       self.env['ir.config_parameter'].sudo().set_param('jtl_ffn_connector_by_luumos.discuss_alert_user_ids', discuss_param)
       self.env['ir.config_parameter'].sudo().set_param(
           'jtl_ffn_connector_by_luumos.rts_user_ids',
           ','.join(str(uid) for uid in self.luumos_jtl_rts_user_ids.ids))
       if self.luumos_jtl_discuss_alert_user_ids:
           self._jtl_sync_discuss_channel_members(self.luumos_jtl_discuss_alert_user_ids)
       return res

   def get_values(self):
       res = super().get_values()
       param = (self.env['ir.config_parameter'].sudo().get_param('jtl_ffn_connector_by_luumos.discuss_alert_user_ids') or '').strip()
       user_ids = [int(x) for x in param.split(',') if x.strip().isdigit()]
       res['luumos_jtl_discuss_alert_user_ids'] = [(6, 0, user_ids)]
       param = (self.env['ir.config_parameter'].sudo().get_param('jtl_ffn_connector_by_luumos.rts_user_ids') or '').strip()
       res['luumos_jtl_rts_user_ids'] = [(6, 0, [int(x) for x in param.split(',') if x.strip().isdigit()])]
       return res

   def _jtl_sync_discuss_channel_members(self, users):
       channel = self.env['discuss.channel'].sudo().search([('name', '=', 'JTL FFN Watcher')], limit=1)
       if not channel:
           channel = self.env['discuss.channel'].sudo().create({
               'name': 'JTL FFN Watcher',
               'channel_type': 'channel',
           })
       partner_ids = users.mapped('partner_id').ids
       existing_partner_ids = channel.channel_member_ids.mapped('partner_id').ids
       new_partner_ids = [pid for pid in partner_ids if pid not in existing_partner_ids]
       if new_partner_ids:
           channel.sudo().add_members(new_partner_ids)
