# -*- coding: utf-8 -*-
import json
import logging
from odoo import api, fields, models

_logger = logging.getLogger(__name__)

class JTLStockDataQueue(models.Model):
    _name = 'luumos.jtl.stock.data.queue'
    _description = 'JTL Stock Data Queue'
    _inherit = ['mail.thread', 'mail.activity.mixin']

    name = fields.Char()
    jtl_instance_id = fields.Many2one('luumos.jtl.connector', string='Instance')
    state = fields.Selection(
        [('draft', 'Draft'), ('partially_completed', 'Partially Completed'),
         ('completed', 'Completed'), ('failed', 'Failed')],
        default='draft', store=True, tracking=True, compute='_compute_state')
    sync_type = fields.Selection(
        [('manual', 'Manual'), ('cron', 'Scheduled')], default='cron')
    jtl_stock_queue_line_ids = fields.One2many('luumos.jtl.stock.data.queue.line',
                                                 'jtl_stock_queue_id',
                                                 string='Stock')
    # Safe high-water-mark advancement. This is the JTL delta
    # window's `toDate` (Odoo-local UTC) that produced this queue. The
    # instance-level luumos_jtl_last_stock_sync_date is now advanced to this value
    # only after ALL queue lines have been applied successfully (queue.state
    # == 'completed') AND no earlier-window queue is still un-completed.
    # Falsy on queues created by the manual complete-sync path (which does
    # not participate in the delta chain).
    delta_window_end = fields.Datetime(
        string='Delta Window End',
        help='For delta-cron-created queues, the toDate of the delta fetch that produced this queue. '
             'Used by luumos.jtl.connector._try_advance_stock_high_water_mark to advance the instance-level '
             'luumos_jtl_last_stock_sync_date only after this queue is fully applied.',
    )
    total_record_count = fields.Integer(string="Total Records Count",
                                        compute="_compute_total_record_count")
    draft_state_count = fields.Integer(compute="_compute_total_record_count")
    fail_state_count = fields.Integer(compute="_compute_total_record_count")
    done_state_count = fields.Integer(compute="_compute_total_record_count")
    cancel_state_count = fields.Integer(compute="_compute_total_record_count")
    jtl_log_lines_ids = fields.One2many('luumos.jtl.log.lines',
                                        compute='_compute_jtl_log_lines_ids')

    @api.model_create_multi
    def create(self, vals):
        """ Overridden create to add sequence """
        for val in vals:
            val['name'] = self.env['ir.sequence'].next_by_code('jtl.stock.queue.seq')
        return super(JTLStockDataQueue, self).create(vals)

    @api.depends('jtl_stock_queue_line_ids.state')
    def _compute_total_record_count(self):
        """ Method to compute records count in different stages """
        for rec in self:
            queue_lines = rec.jtl_stock_queue_line_ids
            rec.total_record_count = len(queue_lines)
            rec.draft_state_count = len(
                queue_lines.filtered(lambda x: x.state == 'draft'))
            rec.done_state_count = len(queue_lines.filtered(lambda x: x.state == 'done'))
            rec.fail_state_count = len(
                queue_lines.filtered(lambda x: x.state == 'failed'))
            rec.cancel_state_count = len(
                queue_lines.filtered(lambda x: x.state == 'cancel'))

    @api.depends('jtl_stock_queue_line_ids.state')
    def _compute_state(self):
        """ Method to set the status based on the record status count """
        for rec in self:
            if rec.total_record_count == rec.done_state_count + rec.cancel_state_count:
                rec.state = 'completed'
            elif rec.draft_state_count == rec.total_record_count:
                rec.state = 'draft'
            elif rec.total_record_count == rec.fail_state_count:
                rec.state = 'failed'
            else:
                rec.state = 'partially_completed'

    @api.depends('jtl_stock_queue_line_ids.jtl_log_lines_ids')
    def _compute_jtl_log_lines_ids(self):
        """ Method to assign log lines """
        for rec in self:
            rec.jtl_log_lines_ids = rec.jtl_stock_queue_line_ids.jtl_log_lines_ids

    def action_process_queue_manually(self):
        """ Manually process all active queue lines (excluding canceled ones) """
        lines = self.jtl_stock_queue_line_ids.filtered(lambda rec: rec.state not in ['cancel', 'done'])
        lines.jtl_process_stock_queue_lines(manual=True)

    def action_set_to_complete(self):
        """ Manually set the queue state to 'completed' """
        self.filtered(lambda rec: rec.state != 'draft').write({'state': 'completed'})


# JTL Stock Data Queue Line
class JTLStockDataQueueLine(models.Model):
    _name = 'luumos.jtl.stock.data.queue.line'
    _description = 'JTL Stock Data Queue Line'
    _rec_name = 'jtl_sku'

    jtl_instance_id = fields.Many2one('luumos.jtl.connector', string='Instance')
    jtl_stock_queue_id = fields.Many2one('luumos.jtl.stock.data.queue',
                                               string='JTL FFN Stock',
                                               ondelete='cascade')
    jtl_sku = fields.Char(string='SKU')
    jtl_stock_data = fields.Text(string='Stock Data')
    jtl_type = fields.Selection([('import', 'Import'), ('export', 'Export')], string='Type')
    jtl_product_id = fields.Many2one('product.product', string='Product')
    state = fields.Selection([('draft', 'Draft'), ('failed', 'Failed'), ('done', 'Done'),
                              ('cancel', 'Cancelled')], default='draft')
    jtl_log_lines_ids = fields.One2many('luumos.jtl.log.lines', 'jtl_stock_data_queue_line_id')

    def _jtl_synced_reserved_qty(self, product, location_id):
        """Quantity reserved at exactly `location_id` by open
        pickings already handed to JTL (`luumos_jtl_outbound_inbound_id` set). The
        stock import uses it as the floor for on-hand."""
        lines = self.env['stock.move.line'].search([
            ('product_id', '=', product.id),
            ('location_id', '=', location_id),
            ('state', 'not in', ['done', 'cancel']),
            ('picking_id.luumos_jtl_outbound_inbound_id', '!=', False),
            ('picking_id.state', 'not in', ['done', 'cancel']),
        ])
        return sum(lines.mapped('quantity_product_uom'))

    def _jtl_apply_stock_quant(self, product, new_qty, location_id, reason="JTL Stock Update"):
        """Shared inventory-adjustment helper. Find or create
        the stock.quant for (product, location_id), set inventory_quantity
        to new_qty, apply via action_apply_inventory with a traceable
        `inventory_name` reason. Returns the updated quant.

        Extracted from jtl_process_stock_queue_lines so the reconcile-apply
        method and the normal queue processor write through
        the exact same mechanism — no divergence in write semantics between
        the two entry points. Callers own exception handling (the helper
        does not catch — lets errors propagate to the caller's per-record
        try/except so logs stay per-record)."""
        if not location_id:
            raise ValidationError(_("JTL stock location not configured on the instance."))
        # Never set on-hand below what open JTL-synced pickings
        # still hold reserved here — JTL has already counted those units out.
        floor = self._jtl_synced_reserved_qty(product, location_id)
        if new_qty is not None and floor > new_qty:
            _logger.info(
                "JTL: stock import kept on-hand of %s at %s (JTL reported %s; "
                "reserved by JTL-synced pickings)",
                product.display_name, floor, new_qty)
            new_qty = floor
        quant_obj = self.env['stock.quant']
        product = product.with_context(inventory_mode=True)
        quant = quant_obj.search([
            ('location_id', '=', location_id),
            ('product_id', '=', product.id),
        ], limit=1)
        if quant:
            quant.inventory_quantity = new_qty
        else:
            quant = quant_obj.create([{
                'product_id': product.id,
                'inventory_quantity': new_qty,
                'location_id': location_id,
                'inventory_quantity_set': True,
                'in_date': fields.Datetime.now(),
            }])
        quant.with_context(inventory_name=reason).action_apply_inventory()
        return quant

    @api.model
    def jtl_process_stock_queue_lines(self, manual=False):
        """
        Process stock data queue lines from JTL.
        For each draft stock queue line:
        - Reads the `stockLevel` from `jtl_stock_data`.
        - Applies the quantity to the specified stock location using inventory adjustment.
        - Logs any exceptions to `luumos.jtl.log.lines`.
        - Sends email alerts for failures to designated users.
        Args:
            manual (bool): If True, process the current recordset only (manual run).
                           If False, fetch and process all eligible queue lines.
        """
        if manual:
            queue = self.mapped('jtl_stock_queue_id')
            queue_lines = queue.jtl_stock_queue_line_ids.filtered(lambda l: l.state in ['draft', 'failed'])
        else:
            queue_lines = self.search([('state', 'in', ['draft', 'failed']),
                ('jtl_stock_queue_id.state', 'in', ['draft', 'partially_completed'])
            ], limit=300)
        if not queue_lines:
            return

        log_model = self.env['luumos.jtl.log.lines']
        quant_obj = self.env['stock.quant']
        product_model_id = self.env.ref('product.model_product_product').id
        failed_logs = self.env['luumos.jtl.log.lines']

        for line in queue_lines:
            try:
                _logger.warning(f"JTL stock import process started for product: {line.jtl_product_id.name}")
                stock_data = json.loads(line.jtl_stock_data or '{}')
                _logger.warning(f"JTL stock data: {stock_data}")
                new_qty = stock_data.get('stockLevel')
                _logger.warning(f"JTL new quantity: {new_qty}")
                location_id = line.jtl_instance_id.jtl_stock_location_id.id
                if not location_id:
                    _logger.warning(f"Stock Location is not set for instance '{line.jtl_instance_id.name}'.")
                    continue
                # Shared inventory-adjustment helper — identical
                # write semantics as the reconcile-apply method.
                jtl_update_reason = self._context.get('jtl_update_reason', "JTL Stock Update")
                _logger.warning(f"JTL starting inventory apply product: {line.jtl_product_id.name}")
                self._jtl_apply_stock_quant(line.jtl_product_id, new_qty, location_id, reason=jtl_update_reason)
                _logger.warning(f"JTL Completed inventory apply for product: {line.jtl_product_id.name}")
                line.state = 'done'
                line.jtl_product_id.luumos_jtl_last_stock_sync_date = fields.Datetime.now()
                _logger.warning(f"Updated last stock sync date on product: {line.jtl_product_id.name}")
                _logger.warning(f"JTL stock import process completed for product: {line.jtl_product_id.name}")
            except Exception as e:
                line.write({'state': 'failed'})
                log = log_model.create([{
                    'jtl_instance_id': line.jtl_instance_id.id,
                    'model_id': product_model_id,
                    'res_id': line.jtl_product_id.id if line.jtl_product_id else 0,
                    'reference': line.jtl_product_id.name,
                    'default_code': line.jtl_sku,
                    'message': f'Exception during stock sync: {str(e)}',
                    'log_line_type': 'fail',
                    'type': line.jtl_type,
                    'jtl_sync_type': 'stock',
                    'jtl_stock_data_queue_line_id': line.id
                }])
                failed_logs |= log

        # After processing this batch, ask each touched instance
        # to advance its high-water mark based on which of its queues are now
        # fully completed. This is where the mark advances atomically with
        # successful apply — the old unconditional advance in
        # cron_stock_update_sync would strand any lines that later failed.
        for instance in queue_lines.mapped('jtl_instance_id'):
            instance._try_advance_stock_high_water_mark()

        if failed_logs:
            instance = queue_lines[0].jtl_instance_id if queue_lines else None
            if instance and instance.jtl_stock_error_alerts_ids and self.env['luumos.jtl.alert.config'].is_enabled('stock', 'email'):
                for user in instance.jtl_stock_error_alerts_ids.filtered(lambda u: u.email):
                    table_rows = ""
                    for log in failed_logs:
                        table_rows += f"""
                                    <tr>
                                        <td>{log.jtl_stock_data_queue_line_id.jtl_product_id.name or 'N/A'}</td>
                                        <td>{log.message or 'No message provided'}</td>
                                        <td>{log.type or 'N/A'}</td>
                                    </tr>
                                """
                    body = f"""
                                <p>Hi {user.name},</p>
                                <p>The following stock syncs have failed:</p>
                                <table border="1" cellspacing="0" cellpadding="4">
                                    <thead>
                                        <tr>
                                            <th>Product Name</th>
                                            <th>Reason</th>
                                            <th>Log Type</th>
                                        </tr>
                                    </thead>
                                    <tbody>
                                        {table_rows}
                                    </tbody>
                                </table>
                                <p>Regards,<br/>Odoo System</p>
                            """

                    self.env['mail.mail'].create([{
                        'subject': f'{len(failed_logs)} Stock Sync Failures in Instance {instance.name} of JTL FFN',
                        'body_html': body,
                        'email_to': user.email,
                        'auto_delete': True,
                    }]).send()
