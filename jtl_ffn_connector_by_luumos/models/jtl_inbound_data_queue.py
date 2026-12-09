# -*- coding: utf-8 -*-
import logging
from odoo import api, fields, models, Command

_logger = logging.getLogger(__name__)


class JTLInboundDataQueue(models.Model):
    _name = 'luumos.jtl.inbound.data.queue'
    _description = 'JTL Inbound Data Queue'
    _inherit = ['mail.thread', 'mail.activity.mixin']

    name = fields.Char()
    jtl_instance_id = fields.Many2one('luumos.jtl.connector', string='Instance')
    state = fields.Selection(
        [('draft', 'Draft'), ('partially_completed', 'Partially Completed'),
         ('completed', 'Completed'), ('failed', 'Failed')],
        default='draft', store=True, tracking=True, compute='_compute_state')
    sync_type = fields.Selection(
        [('manual', 'Manual'), ('cron', 'Scheduled')], default='cron')
    jtl_inbound_queue_line_ids = fields.One2many('luumos.jtl.inbound.data.queue.line',
                                               'jtl_inbound_queue_id',
                                               string='Inbound')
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
        """ Override the default create method to assign a sequence to each new queue record. """
        for val in vals:
            val['name'] = self.env['ir.sequence'].next_by_code('jtl.inbound.queue.seq')
        return super(JTLInboundDataQueue, self).create(vals)

    @api.depends('jtl_inbound_queue_line_ids.state')
    def _compute_total_record_count(self):
        """ Compute method to update the total count of records and their statuses """
        for rec in self:
            queue_lines = rec.jtl_inbound_queue_line_ids
            rec.total_record_count = len(queue_lines)
            rec.draft_state_count = len(
                queue_lines.filtered(lambda x: x.state == 'draft'))
            rec.done_state_count = len(queue_lines.filtered(lambda x: x.state == 'done'))
            rec.fail_state_count = len(
                queue_lines.filtered(lambda x: x.state == 'failed'))
            rec.cancel_state_count = len(
                queue_lines.filtered(lambda x: x.state == 'cancel'))

    @api.depends('jtl_inbound_queue_line_ids.state')
    def _compute_state(self):
        """ Compute method to determine the overall queue state """
        for rec in self:
            if rec.total_record_count == rec.done_state_count + rec.cancel_state_count:
                rec.state = 'completed'
            elif rec.draft_state_count == rec.total_record_count:
                rec.state = 'draft'
            elif rec.total_record_count == rec.fail_state_count:
                rec.state = 'failed'
            else:
                rec.state = 'partially_completed'

    @api.depends('jtl_inbound_queue_line_ids.jtl_log_lines_ids')
    def _compute_jtl_log_lines_ids(self):
        """ Method to assign log lines """
        for rec in self:
            rec.jtl_log_lines_ids = rec.jtl_inbound_queue_line_ids.jtl_log_lines_ids

    def action_process_queue_manually(self):
        """ Manually process all active queue lines (excluding canceled ones) """
        lines = self.jtl_inbound_queue_line_ids.filtered(lambda rec: rec.state not in ['cancel', 'done'])
        lines.jtl_process_inbound_queue_lines(manual=True)

    def action_set_to_complete(self):
        """ Manually set the queue state to 'completed' """
        self.filtered(lambda rec: rec.state != 'draft').write({'state': 'completed'})


# JTL Inbound Data Queue Line
class JTLInboundDataQueueLine(models.Model):
    _name = 'luumos.jtl.inbound.data.queue.line'
    _description = 'JTL Inbound Data Queue Line'
    _rec_name = 'jtl_delivery_id'

    jtl_instance_id = fields.Many2one('luumos.jtl.connector', string='Instance')
    jtl_inbound_queue_id = fields.Many2one('luumos.jtl.inbound.data.queue',
                                         string='JTL FFN Inbound',
                                         ondelete='cascade')
    jtl_sku = fields.Char(string='SKU')
    jtl_inbound_data = fields.Text(string='Inbound Data')
    jtl_type = fields.Selection([('import', 'Import'), ('export', 'Export')],
                                string='Type')
    jtl_delivery_id = fields.Many2one('stock.picking', string='Delivery Order')
    state = fields.Selection([('draft', 'Draft'), ('failed', 'Failed'), ('done', 'Done'),
                              ('cancel', 'Cancelled')], default='draft')
    jtl_log_lines_ids = fields.One2many('luumos.jtl.log.lines', 'jtl_inbound_data_queue_line_id')

    def _prepare_inbound_payload(self, picking, jtl_instance):
        """
        Prepare the payload for an inbound shipment to be sent to the JTL API.
        :param picking: The stock picking record related to the inbound.
        :param jtl_instance: The active JTL instance.
        :return: Dictionary formatted payload for JTL API.
        """
        if not picking:
            return {}

        purchase = picking.purchase_id
        partner = picking.partner_id
        warehouse_jtl_id = jtl_instance.jtl_stock_warehouse_id.luumos_jtl_warehouse_id

        items = []
        # JTL rejects a zero-quantity item with a 400 and the whole inbound
        # with it; a zero line has nothing to receive.
        for move in picking.move_ids_without_package.filtered(
                lambda m: m.product_uom_qty > 0):
            product = move.product_id
            items.append({
                "merchantSku": product.default_code or "",
                "inboundItemId": str(move.id),
                "jfsku": product.luumos_jtl_external_id,
                "quantity": move.product_uom_qty,
                "supplierSku": product.barcode or "",
                "supplierProductName": product.name,
            })

        payload = {
            "items": items,
            "merchantInboundNumber": picking.name,
            "warehouseId": warehouse_jtl_id,
            "note": picking.note if picking.note else "",
            "purchaseOrderNumber": purchase.name if purchase else "",
            "externalInboundNumber": picking.origin,
            "supplier": {
                "merchantSupplierName": partner.name or "Unknown",
                "merchantSupplierNumber": partner.ref or picking.name
            }
        }
        return payload

    def _jtl_log_once(self, log_model, picking_model_id, message):
        """One fail log per line and message; returns the new log or empty."""
        self.ensure_one()
        picking = self.jtl_delivery_id
        vals = {
            'jtl_instance_id': self.jtl_instance_id.id,
            'model_id': picking_model_id,
            'res_id': picking.id if picking else 0,
            'reference': picking.name or '',
            'message': message,
            'log_line_type': 'fail',
            'type': self.jtl_type,
            'jtl_sync_type': 'inbound',
            'jtl_inbound_data_queue_line_id': self.id,
        }
        if log_model.search_count([(k, '=', v) for k, v in vals.items()]):
            return log_model
        return log_model.create([vals])

    def _jtl_mark_failed(self, log_model, picking_model_id, message):
        self.ensure_one()
        self.write({'state': 'failed'})
        if self.jtl_delivery_id:
            self.jtl_delivery_id.write({'luumos_jtl_sync_process': 'failed'})
        return self._jtl_log_once(log_model, picking_model_id, message)

    def _jtl_done_is_a_trigger(self):
        """True when this instance sends inbounds at 'done' (typically 'assigned')."""
        instance = self.jtl_instance_id
        return (instance.jtl_inbound_trigger_status == 'done'
                or any(m.jtl_sync_as == 'inbound' and m.jtl_trigger_status == 'done'
                       for m in instance.jtl_internal_sync_mapping_ids))

    def _jtl_close_if_nothing_to_send(self, log_model, picking_model_id):
        """Close a line whose picking must not (or need not) go to JTL.

        Deleted, cancelled or validated pickings used to be retried every run,
        and a second line for an already-synced picking re-posted it.
        Returns True when the line was closed.
        """
        self.ensure_one()
        picking = self.jtl_delivery_id
        if picking and picking.luumos_jtl_outbound_inbound_id:
            self.write({'state': 'done', 'jtl_sku': picking.luumos_jtl_outbound_inbound_id})
            return True
        if not picking:
            reason = 'Skipped: the transfer no longer exists.'
        elif picking.state == 'cancel':
            reason = 'Skipped: the transfer is cancelled.'
        elif picking.state == 'done' and not self._jtl_done_is_a_trigger():
            reason = 'Skipped: the transfer is already validated in Odoo.'
        else:
            return False
        self.write({'state': 'cancel'})
        self._jtl_log_once(log_model, picking_model_id, reason)
        return True

    @api.model
    def jtl_process_inbound_queue_lines(self, manual=False):
        """
        Processes draft inbound queue lines and sends them to JTL. Can be triggered manually or via cron.
        :param manual: Boolean to indicate if the process is manual or automated.
        """
        if manual:
            queue = self.mapped('jtl_inbound_queue_id')
            queue_lines = queue.jtl_inbound_queue_line_ids.filtered(lambda l: l.state in ['draft', 'failed'])
        else:
            # Drafts first, then failed lines by oldest attempt: a line that
            # fails every run moves to the back instead of holding one of the
            # 5 slots forever.
            queue_lines = self.search([('state', 'in', ['draft', 'failed'])],
                                      order='state asc, write_date asc, id asc',
                                      limit=150)
        if not queue_lines:
            _logger.info("No inbound queue lines to process.")
            return

        log_model = self.env['luumos.jtl.log.lines']
        picking_model_id = self.env.ref('stock.model_stock_picking').id
        failed_logs = self.env['luumos.jtl.log.lines']
        jtl_instance = self.env['luumos.jtl.connector'].search([('active', '=', True)], limit=1)
        if jtl_instance and not jtl_instance.jtl_stock_warehouse_id.luumos_jtl_warehouse_id:
            jtl_instance.sync_jtl_warehouses()

        # Lines that need no API call don't take one of the 5 slots.
        to_send = self.browse()
        for line in queue_lines:
            if len(to_send) >= 5:
                break
            if line._jtl_close_if_nothing_to_send(log_model, picking_model_id):
                continue
            to_send |= line

        for line in to_send:
            try:
                # A twin line earlier in this run may have just synced it.
                if line._jtl_close_if_nothing_to_send(log_model, picking_model_id):
                    continue
                picking = line.jtl_delivery_id

                missing_products = picking.move_ids_without_package.filtered(
                    lambda m: m.product_uom_qty > 0 and not m.product_id.luumos_jtl_external_id)
                if missing_products:
                    missing_names = ', '.join(
                        missing_products.mapped('product_id.name'))
                    line.write({'state': 'failed'})
                    picking.write({'luumos_jtl_sync_process': 'failed'})
                    existing_log = log_model.search([
                        ('jtl_instance_id', '=', line.jtl_instance_id.id),
                        ('model_id', '=', picking_model_id),
                        ('res_id', '=', picking.id),
                        ('reference', '=', picking.name),
                        ('message', '=', f'Product(s) not synced with JTL: {missing_names}'),
                        ('log_line_type', '=', 'fail'),
                        ('type', '=', line.jtl_type),
                        ('jtl_sync_type','=', 'inbound'),
                        ('jtl_inbound_data_queue_line_id', '=', line.id)
                    ])
                    if existing_log:
                        continue
                    log = log_model.create([{
                        'jtl_instance_id': line.jtl_instance_id.id,
                        'model_id': picking_model_id,
                        'res_id': picking.id,
                        'reference': picking.name,
                        'message': f'Product(s) not synced with JTL: {missing_names}',
                        'log_line_type': 'fail',
                        'type': line.jtl_type,
                        'jtl_sync_type': 'inbound',
                        'jtl_inbound_data_queue_line_id': line.id
                    }])
                    failed_logs |= log
                    continue

                endpoint = "/api/v1/merchant/inbounds"
                payload = self._prepare_inbound_payload(picking, line.jtl_instance_id)
                if not payload.get('items'):
                    line.write({'state': 'failed'})
                    picking.write({'luumos_jtl_sync_process': 'failed'})
                    skip_msg = 'Skipped: inbound has no line items to send.'
                    existing_log = log_model.search([
                        ('jtl_instance_id', '=', line.jtl_instance_id.id),
                        ('model_id', '=', picking_model_id),
                        ('res_id', '=', picking.id),
                        ('reference', '=', picking.name),
                        ('message', '=', skip_msg),
                        ('log_line_type', '=', 'fail'),
                        ('type', '=', line.jtl_type),
                        ('jtl_sync_type', '=', 'inbound'),
                        ('jtl_inbound_data_queue_line_id', '=', line.id),
                    ])
                    if existing_log:
                        continue
                    log = log_model.create([{
                        'jtl_instance_id': line.jtl_instance_id.id,
                        'model_id': picking_model_id,
                        'res_id': picking.id,
                        'reference': picking.name,
                        'message': skip_msg,
                        'log_line_type': 'fail',
                        'type': line.jtl_type,
                        'jtl_sync_type': 'inbound',
                        'jtl_inbound_data_queue_line_id': line.id,
                    }])
                    failed_logs |= log
                    continue

                merchant_inbound_number = picking.name
                existing_endpoint = (
                    f"/api/v1/merchant/inbounds?$filter=merchantInboundNumber "
                    f"eq '{merchant_inbound_number}'"
                )
                adopted = False
                try:
                    existing_response = line.jtl_instance_id._make_jtl_api_call(
                        existing_endpoint, method="GET")
                except Exception:
                    existing_response = None
                if (existing_response is not None
                        and existing_response.status_code == 200
                        and existing_response.content):
                    try:
                        existing_data = existing_response.json()
                    except (ValueError, AttributeError):
                        existing_data = None
                    for inbound in (existing_data or {}).get('items', []) or []:
                        if merchant_inbound_number == inbound.get('merchantInboundNumber', ''):
                            inbound_id = inbound.get('inboundId', '')
                            if not inbound_id:
                                continue
                            picking_vals = {
                                'luumos_jtl_sync': True,
                                'luumos_jtl_outbound_inbound_id': inbound_id,
                                'luumos_jtl_last_sync_date': fields.Datetime.now(),
                                'luumos_jtl_sync_process': 'success',
                            }
                            if not picking.luumos_jtl_initial_sync:
                                picking_vals.update({
                                    'luumos_jtl_initial_sync': fields.Datetime.now(),
                                })
                            picking.write(picking_vals)
                            line.write({
                                'state': 'done',
                                'jtl_sku': inbound_id,
                                'jtl_inbound_data': existing_data,
                            })
                            adopted = True
                            break
                if adopted:
                    continue

                response = line.jtl_instance_id._make_jtl_api_call(endpoint, method="POST", payload=payload)
                if response.status_code == 201:
                    inbound_id = response.json().get('inboundId')
                    picking_vals = {
                        'luumos_jtl_sync': True,
                        'luumos_jtl_outbound_inbound_id': inbound_id,
                        'luumos_jtl_last_sync_date': fields.Datetime.now(),
                        'luumos_jtl_sync_process': 'success',
                    }
                    if not picking.luumos_jtl_initial_sync:
                        picking_vals.update({
                            'luumos_jtl_initial_sync': fields.Datetime.now(),
                        })
                    picking.write(picking_vals)
                    line.write({
                        'state': 'done',
                        'jtl_sku': inbound_id,
                        'jtl_inbound_data': response.json()
                    })
                elif response.status_code == 400:
                    try:
                        res_data = response.json()
                    except ValueError:
                        res_data = {}
                    if not isinstance(res_data, dict):
                        res_data = {}
                    error_code = res_data.get('errorCode', '')
                    error_metadata = res_data.get('errorMetaData', '')
                    if not (isinstance(error_code, dict) and error_code.get('code') == 'Inbounds_DuplicateInbound'
                            and isinstance(error_metadata, dict)):
                        # Validation errors (zero quantity, unknown jfsku, ...)
                        # used to fall through with no state and no log: the
                        # line sat in Draft forever.
                        failed_logs |= line._jtl_mark_failed(
                            log_model, picking_model_id,
                            f'Failed with error: {response.status_code} - {response.text}')
                    elif error_code and error_metadata:
                        code = error_code.get('code', '')
                        merchant_inbound_number = error_metadata.get('MerchantInboundNumber', '')
                        if code and code == "Inbounds_DuplicateInbound":
                            inbound_response = jtl_instance._make_jtl_api_call(f"/api/v1/merchant/inbounds?$filter=merchantInboundNumber eq '{merchant_inbound_number}'", method="GET")
                            if inbound_response.status_code == 200 and inbound_response.content:
                                inbound_data = inbound_response.json()
                                for inbound in inbound_data.get('items', []):
                                    if merchant_inbound_number == inbound.get('merchantInboundNumber', ''):
                                        inbound_id = inbound.get('inboundId', '')
                                        picking_vals = {
                                            'luumos_jtl_sync': True,
                                            'luumos_jtl_outbound_inbound_id': inbound_id,
                                            'luumos_jtl_last_sync_date': fields.Datetime.now(),
                                            'luumos_jtl_sync_process': 'success',
                                        }
                                        if not picking.luumos_jtl_initial_sync:
                                            picking_vals.update({
                                                'luumos_jtl_initial_sync': fields.Datetime.now(),
                                            })
                                        picking.write(picking_vals)
                                        line.write({
                                            'state': 'done',
                                            'jtl_sku': inbound_id,
                                            'jtl_inbound_data': inbound_data
                                        })
                            else:
                                existing_log = log_model.search([
                                    ('jtl_instance_id', '=', line.jtl_instance_id.id),
                                    ('model_id', '=', picking_model_id),
                                    ('res_id', '=', picking.id if picking else 0),
                                    ('reference', '=', picking.name),
                                    ('message', '=', f'Failed fetch inbound data with transfer name: {response.status_code} - {response.text}'),
                                    ('log_line_type', '=', 'fail'),
                                    ('type', '=', line.jtl_type),
                                    ('jtl_sync_type', '=', 'inbound'),
                                    ('jtl_inbound_data_queue_line_id', '=', line.id)
                                ])
                                if existing_log:
                                    continue
                                log = log_model.create([{
                                    'jtl_instance_id': line.jtl_instance_id.id,
                                    'model_id': picking_model_id,
                                    'res_id': picking.id if picking else 0,
                                    'reference': picking.name,
                                    'message': f'Failed fetch inbound data with transfer name: {response.status_code} - {response.text}',
                                    'log_line_type': 'fail',
                                    'type': line.jtl_type,
                                    'jtl_sync_type': 'inbound',
                                    'jtl_inbound_data_queue_line_id': line.id
                                }])
                                failed_logs |= log
                        else:
                            line.write({'state': 'failed'})
                            picking.write({'luumos_jtl_sync_process': 'failed'})
                            existing_log = log_model.search([
                                ('jtl_instance_id', '=', line.jtl_instance_id.id),
                                ('model_id', '=', picking_model_id),
                                ('res_id', '=', picking.id if picking else 0),
                                ('reference', '=', picking.name),
                                ('message', '=', f'Failed with error: {response.status_code} - {response.text}'),
                                ('log_line_type', '=', 'fail'),
                                ('type', '=', line.jtl_type),
                                ('jtl_sync_type', '=', 'inbound'),
                                ('jtl_inbound_data_queue_line_id', '=', line.id)
                            ])
                            if existing_log:
                                continue
                            log = log_model.create([{
                                'jtl_instance_id': line.jtl_instance_id.id,
                                'model_id': picking_model_id,
                                'res_id': picking.id if picking else 0,
                                'reference': picking.name,
                                'message': f'Failed with error: {response.status_code} - {response.text}',
                                'log_line_type': 'fail',
                                'type': line.jtl_type,
                                'jtl_sync_type': 'inbound',
                                'jtl_inbound_data_queue_line_id': line.id
                            }])
                            failed_logs |= log
                else:
                    line.write({'state': 'failed'})
                    picking.write({'luumos_jtl_sync_process': 'failed'})
                    existing_log = log_model.search([
                        ('jtl_instance_id', '=', line.jtl_instance_id.id),
                        ('model_id','=', picking_model_id),
                        ('res_id', '=', picking.id if picking else 0),
                        ('reference', '=', picking.name),
                        ('message', '=', f'Failed: {response.status_code} - {response.text}'),
                        ('log_line_type','=', 'fail'),
                        ('type', '=', line.jtl_type),
                        ('jtl_sync_type', '=', 'inbound'),
                        ('jtl_inbound_data_queue_line_id', '=', line.id)
                    ])
                    if existing_log:
                        continue
                    log = log_model.create([{
                        'jtl_instance_id': line.jtl_instance_id.id,
                        'model_id': picking_model_id,
                        'res_id': picking.id if picking else 0,
                        'reference': picking.name,
                        'message': f'Failed: {response.status_code} - {response.text}',
                        'log_line_type': 'fail',
                        'type': line.jtl_type,
                        'jtl_sync_type': 'inbound',
                        'jtl_inbound_data_queue_line_id': line.id
                    }])
                    failed_logs |= log

            except Exception as e:
                existing_log = log_model.search([
                    ('jtl_instance_id', '=', line.jtl_instance_id.id),
                    ('model_id', '=', picking_model_id),
                    ('res_id', '=',  line.jtl_delivery_id.id if line.jtl_delivery_id else 0),
                    ('reference', '=', line.jtl_delivery_id.name),
                    ('message', '=', f'Exception during inbound sync: {str(e)}'),
                    ('log_line_type', '=', 'fail'),
                    ('type', '=', line.jtl_type),
                    ('jtl_sync_type', '=', 'inbound'),
                    ('jtl_inbound_data_queue_line_id', '=', line.id)
                ])
                if existing_log:
                    continue
                log = log_model.create([{
                    'jtl_instance_id': line.jtl_instance_id.id,
                    'model_id': picking_model_id,
                    'res_id': line.jtl_delivery_id.id if line.jtl_delivery_id else 0,
                    'reference': line.jtl_delivery_id.name,
                    'message': f'Exception during inbound sync: {str(e)}',
                    'log_line_type': 'fail',
                    'type': line.jtl_type,
                    'jtl_sync_type': 'inbound',
                    'jtl_inbound_data_queue_line_id': line.id
                }])
                failed_logs |= log

        if failed_logs:
            instance = queue_lines[0].jtl_instance_id if queue_lines else None
            if instance and instance.jtl_inbound_error_alerts_ids and self.env['luumos.jtl.alert.config'].is_enabled('inbound', 'email'):
                for user in instance.jtl_inbound_error_alerts_ids.filtered(lambda u: u.email):
                    table_rows = ""
                    for log in failed_logs:
                        table_rows += f"""
                                    <tr>
                                        <td>{log.jtl_inbound_data_queue_line_id.jtl_delivery_id.name or 'N/A'}</td>
                                        <td>{log.message or 'No message provided'}</td>
                                        <td>{log.type or 'N/A'}</td>
                                    </tr>
                                """
                    body = f"""
                                <p>Hi {user.name},</p>
                                <p>The following inbound syncs have failed:</p>
                                <table border="1" cellspacing="0" cellpadding="4">
                                    <thead>
                                        <tr>
                                            <th>Delivery Order</th>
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
                        'subject': f'{len(failed_logs)} Inbound Sync Failures in Instance {instance.name} of JTL FFN',
                        'body_html': body,
                        'email_to': user.email,
                        'auto_delete': True,
                    }]).send()

    @api.model
    @api.model
    @staticmethod
    def _is_inbound_not_found(response):
        """True iff the JTL 404 response body carries errorCode.code ==
        'Inbounds_InboundNotFound'. Narrow-scope: a transient / routing 404
        (non-JTL, missing errorCode, etc.) falls through to the existing
        retry-with-logging path instead of hitting the give-up branch."""
        try:
            body = response.json()
        except (ValueError, AttributeError):
            return False
        if not isinstance(body, dict):
            return False
        error_code = body.get('errorCode') or {}
        return error_code.get('code') == 'Inbounds_InboundNotFound'

    def _halt_inbound_poll(self, picking, inbound_id, log_model, picking_model_id, instance):
        """Give up on the inbound-status poll for this picking after JTL
        confirmed the inbound does not exist (mirror of the outbound poll halt).
        Mark the picking with a sentinel status so both
        filters in fetch_inbound_shipping_info skip it on future ticks, and
        emit a deduplicated fail log with the resume recipe. Returns the
        created luumos.jtl.log.lines record (empty recordset if dedup suppressed)."""
        picking.write({
            'luumos_jtl_shipping_status': 'NotFoundInJTL',
            'luumos_jtl_last_sync_date': fields.Datetime.now(),
        })
        msg = (
            f'JTL reports inbound {inbound_id} does not exist '
            f'(404 Inbounds_InboundNotFound). Halted inbound-status poll '
            f'for delivery {picking.name}. To retry: clear '
            f'luumos_jtl_outbound_inbound_id and luumos_jtl_shipping_status on the picking, '
            f'then re-run the inbound sync (Sync To JTL) to POST a fresh '
            f'inbound.'
        )
        existing_log = log_model.search([
            ('jtl_instance_id', '=', instance.id),
            ('model_id', '=', picking_model_id),
            ('default_code', '=', inbound_id),
            ('res_id', '=', picking.id),
            ('reference', '=', picking.name),
            ('message', '=', msg),
            ('log_line_type', '=', 'fail'),
            ('type', '=', 'import'),
            ('jtl_sync_type', '=', 'inbound'),
        ])
        if existing_log:
            return log_model.browse()
        return log_model.create([{
            'jtl_instance_id': instance.id,
            'model_id': picking_model_id,
            'default_code': inbound_id,
            'res_id': picking.id,
            'reference': picking.name,
            'message': msg,
            'log_line_type': 'fail',
            'type': 'import',
            'jtl_sync_type': 'inbound',
        }])

    def fetch_inbound_shipping_info(self):
        """
        Fetch and update shipping status for active inbound deliveries from JTL API.
        This method also attempts automatic validation of deliveries if conditions are met.
        """
        log_model = self.env['luumos.jtl.log.lines']
        picking_model_id = self.env.ref('stock.model_stock_picking').id
        failed_logs = self.env['luumos.jtl.log.lines']
        instance = self.env['luumos.jtl.connector'].search([('active', '=', True)], limit=1)
        # Include internal transfer operation types mapped as inbound
        internal_inbound_op_ids = instance.jtl_internal_sync_mapping_ids.filtered(
            lambda m: m.jtl_sync_as == 'inbound'
        ).mapped('jtl_operation_type_id').ids
        inbound_op_type_ids = list(set(instance.jtl_inbound_operation_types_ids.ids + internal_inbound_op_ids))
        inbound_id = ''
        try:
            pickings = self.env['stock.picking'].search([
                ('picking_type_id', 'in', inbound_op_type_ids),
                ('state', 'not in', ['done', 'cancel']),
                ('luumos_jtl_sync', '=', True),
                ('luumos_jtl_outbound_inbound_id', '!=', False),
                ('luumos_jtl_shipping_status', '=', False),
                ('luumos_jtl_last_sync_date', '=', False)
            ], limit=5)
            if len(pickings) < 5:
                additional_pickings = self.env['stock.picking'].search([
                    ('picking_type_id', 'in', inbound_op_type_ids),
                    ('state', 'not in', ['done', 'cancel']),
                    ('luumos_jtl_sync', '=', True),
                    ('luumos_jtl_outbound_inbound_id', '!=', False),
                    ('luumos_jtl_shipping_status', '!=', 'Closed'),
                    # Skip pickings whose inbound JTL has already
                    # confirmed does not exist (404 Inbounds_InboundNotFound).
                    # Without this exclusion the poll storm resumes every tick
                    # until someone manually clears luumos_jtl_outbound_inbound_id and
                    # luumos_jtl_shipping_status to re-post a fresh inbound.
                    ('luumos_jtl_shipping_status', '!=', 'NotFoundInJTL'),
                    ('id', 'not in', pickings.ids),
                    ('luumos_jtl_last_sync_date', '!=', False)
                ], limit=5 - len(pickings), order='luumos_jtl_last_sync_date asc')
                pickings += additional_pickings
            for picking in pickings:
                inbound_id = picking.luumos_jtl_outbound_inbound_id
                endpoint = f'/api/v1/merchant/inbounds/{inbound_id}'
                response = instance._make_jtl_api_call(endpoint, method="GET")
                if response.status_code == 404 and self._is_inbound_not_found(response):
                    failed_logs |= self._halt_inbound_poll(
                        picking, inbound_id, log_model, picking_model_id, instance)
                    continue
                if response.status_code == 401:
                    existing_log = log_model.search([
                        ('jtl_instance_id', '=', instance.id),
                        ('jtl_sync_type', '=', 'inbound'), ('type', '=', 'import'),
                        ('message', 'ilike', '401 Unauthorized'),
                        ('create_date', '>=', fields.Datetime.subtract(fields.Datetime.now(), hours=5))
                    ], limit=1)
                    if not existing_log:
                        log = log_model.create([{
                            'jtl_instance_id': instance.id,
                            'model_id': picking_model_id,
                            'default_code': inbound_id,
                            'res_id': picking.id,
                            'reference': picking.name,
                            'message': f'Authentication failed: 401 Unauthorized while fetching inbound {inbound_id}',
                            'log_line_type': 'fail',
                            'type': 'import',
                            'jtl_sync_type': 'inbound',
                        }])
                        failed_logs |= log
                    break
                if response.status_code != 200:
                    existing_log = log_model.search([('jtl_instance_id', '=', instance.id),
                                                     ('model_id', '=', picking_model_id),
                                                     ('default_code', '=', inbound_id),
                                                     ('res_id', '=', picking.id),
                                                     ('reference', '=', picking.name),
                                                     ('message', '=', f'Inbound Shipping update failed: {picking.name}- {response.status_code}: {response.text}'),
                                                     ('log_line_type', '=', 'fail'),
                                                     ('type', '=', 'import'),
                                                     ('jtl_sync_type', '=', 'inbound')], limit=1)
                    if not existing_log:
                        log_model.create([{
                            'jtl_instance_id': instance.id,
                            'model_id': picking_model_id,
                            'default_code': inbound_id,
                            'res_id': picking.id,
                            'reference': picking.name,
                            'message': f'Inbound Shipping update failed: {picking.name}- {response.status_code}: {response.text}',
                            'log_line_type': 'fail',
                            'type': 'import',
                            'jtl_sync_type': 'inbound',
                        }])
                        continue
                data = response.json()
                status = data.get('status')
                items = data.get('items', [])
                total_quantity = sum(item.get('quantity', 0) for item in items)
                total_quantity_open = sum(item.get('quantityOpen', 0) for item in items)
                try:
                    if status == 'Receipted' and total_quantity_open == 0:
                        picking.write({
                            'luumos_jtl_last_sync_date': fields.Datetime.now(),
                            'luumos_jtl_validation_date': fields.Datetime.now(),
                            'luumos_jtl_shipping_status': status
                        })
                        picking.button_validate()
                    elif status  == 'Closed':
                        if total_quantity_open > 0:
                            for item in items:
                                jfsku = item.get('jfsku')
                                received_qty = item.get('quantity', 0.0) - item.get('quantityOpen', 0.0)
                                picking.move_ids.filtered(
                                    lambda m: m.product_id.luumos_jtl_external_id == jfsku).write({
                                    'quantity': received_qty
                                })
                            picking.with_context(skip_backorder=True, cancel_backorder=False).button_validate()
                            backorder = self.env['stock.picking'].search([('backorder_id', '=', picking.id)])
                            if backorder:
                                backorder.write({
                                    'luumos_jtl_sync': False,
                                    'luumos_jtl_initial_sync': False,
                                    'luumos_jtl_last_sync_date': False,
                                    'luumos_jtl_validation_date': False,
                                    'luumos_jtl_outbound_inbound_id': False,
                                    'luumos_jtl_sync_process': False,
                                    'luumos_jtl_shipping_status': False,
                                })
                                self.env['luumos.jtl.inbound.data.queue'].create([{
                                    'jtl_instance_id': instance.id,
                                    'sync_type': 'cron',
                                    'jtl_inbound_queue_line_ids': [Command.create({
                                        'jtl_instance_id': instance.id,
                                        'jtl_delivery_id': backorder.id,
                                        'jtl_type': 'import',
                                    })],
                                }])
                        if total_quantity_open == total_quantity:
                            log_model.create([{
                                'jtl_instance_id': instance.id,
                                'model_id': picking_model_id,
                                'default_code': inbound_id,
                                'res_id': picking.id,
                                'reference': picking.name,
                                'message': f'Inbound closed by JTL without receiving any quantity for {picking.name}',
                                'log_line_type': 'fail',
                                'type': 'import',
                                'jtl_sync_type': 'inbound',
                            }])
                            picking.action_cancel()
                    picking.write({
                        'luumos_jtl_last_sync_date': fields.Datetime.now(),
                        'luumos_jtl_validation_date': fields.Datetime.now(),
                        'luumos_jtl_shipping_status': status
                    })
                except Exception as inner_exc:
                    log = log_model.create([{
                        'jtl_instance_id': instance.id,
                        'model_id': picking_model_id,
                        'default_code': inbound_id,
                        'res_id': picking.id,
                        'reference': picking.name,
                        'message': f'Failed to process inbound {inbound_id}: {str(inner_exc)}',
                        'log_line_type': 'fail',
                        'type': 'import',
                        'jtl_sync_type': 'inbound',
                    }])
                    failed_logs |= log
        except Exception as e:
            log = log_model.create([{
                'jtl_instance_id': instance.id,
                'model_id': picking_model_id,
                'default_code': inbound_id,
                'message': f'Exception during inbound shipping update: {str(e)}',
                'log_line_type': 'fail',
                'type': 'import',
                'jtl_sync_type': 'inbound',
            }])
            failed_logs |= log

        if failed_logs:
            body = "<p>The following inbound shipping logs failed:</p><table border='1' cellpadding='5' cellspacing='0'><tr><th>Delivery Order</th><th>Reason</th></tr>"
            for log in failed_logs:
                picking_name = self.env['stock.picking'].browse(log.res_id).name or 'N/A'
                body += f"<tr><td>{picking_name}</td><td>{log.message}</td></tr>"
            body += "</table>"

            recipients = instance.jtl_inbound_error_alerts_ids.filtered(
                lambda u: u.email).mapped('email')
            if recipients and self.env['luumos.jtl.alert.config'].is_enabled('inbound', 'email'):
                self.env['mail.mail'].create([{
                    'subject': 'JTL Inbound Shipping info: Sync Failures Detected',
                    'body_html': body,
                    'email_to': ','.join(recipients),
                }]).send()
