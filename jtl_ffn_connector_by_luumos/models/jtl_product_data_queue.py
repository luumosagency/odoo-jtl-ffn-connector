# -*- coding: utf-8 -*-
import json
import logging
from odoo import api, fields, models

_logger = logging.getLogger(__name__)


class JTLProductDataQueue(models.Model):
    _name = 'luumos.jtl.product.data.queue'
    _description = 'JTL Product Data Queue'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'id desc'

    name = fields.Char()
    jtl_instance_id = fields.Many2one('luumos.jtl.connector', string='Instance')
    state = fields.Selection([('draft', 'Draft'), ('partially_completed', 'Partially Completed'),
                              ('completed', 'Completed'), ('failed', 'Failed')],
                             default='draft', store=True, tracking=True, compute='_compute_state')
    export_type = fields.Selection([('manual', 'Manual'), ('cron', 'Scheduled')],
                                   default='cron')
    jtl_product_queue_line_ids = fields.One2many('luumos.jtl.product.data.queue.line', 'jtl_product_queue_id', string='Products')
    total_record_count = fields.Integer(string="Total Records Count",
                                        compute="_compute_total_record_count")
    draft_state_count = fields.Integer(compute="_compute_total_record_count")
    fail_state_count = fields.Integer(compute="_compute_total_record_count")
    done_state_count = fields.Integer(compute="_compute_total_record_count")
    cancel_state_count = fields.Integer(compute="_compute_total_record_count")
    jtl_log_lines_ids = fields.One2many('luumos.jtl.log.lines', compute='_compute_jtl_log_lines_ids')

    @api.model_create_multi
    def create(self, vals):
        """ Overridden create to add sequence """
        for val in vals:
            val['name'] = self.env['ir.sequence'].next_by_code('jtl.product.queue.seq')
        return super(JTLProductDataQueue, self).create(vals)

    @api.depends('jtl_product_queue_line_ids.jtl_log_lines_ids')
    def _compute_jtl_log_lines_ids(self):
        """ Method to assign log lines """
        for rec in self:
            rec.jtl_log_lines_ids = rec.jtl_product_queue_line_ids.jtl_log_lines_ids

    @api.depends('jtl_product_queue_line_ids.state')
    def _compute_total_record_count(self):
        """ Method to compute records count in different stages """
        for rec in self:
            queue_lines = rec.jtl_product_queue_line_ids
            rec.total_record_count = len(queue_lines)
            rec.draft_state_count = len(queue_lines.filtered(lambda x: x.state == 'draft'))
            rec.done_state_count = len(queue_lines.filtered(lambda x: x.state == 'done'))
            rec.fail_state_count = len(queue_lines.filtered(lambda x: x.state == 'failed'))
            rec.cancel_state_count = len(queue_lines.filtered(lambda x: x.state == 'cancel'))

    @api.depends('jtl_product_queue_line_ids.state')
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

    def action_process_queue_manually(self):
        """ Manually process all active queue lines (excluding canceled ones) """
        lines = self.jtl_product_queue_line_ids.filtered(lambda rec: rec.state not in ['cancel', 'done'])
        lines.jtl_process_product_queue_lines(manual=True)

    def action_set_to_complete(self):
        """ Manually set the queue state to 'completed' """
        self.filtered(lambda rec: rec.state != 'draft').write({'state': 'completed'})

    def create_product_export_queue(self, product_ids, manual=False):
        """
        Create JTL product export queues and their corresponding queue lines in batches.
        This method divides the given list of product IDs into chunks of 100 and creates
        a new export queue for each chunk. It also creates corresponding queue lines for
        each product in the chunk.
        Args:
            product_ids (list): List of product.product record IDs to be exported.
            manual (bool): Flag indicating if the export was triggered manually or by a scheduled cron job.
        """
        instance = self.env['luumos.jtl.connector'].search([('active', '=', True)], limit=1)
        created_queues = self.env['luumos.jtl.product.data.queue']
        if instance:
            for chunk in [product_ids[i:i + 100] for i in range(0, len(product_ids), 100)]:
                queue = self.create({
                    'jtl_instance_id': instance.id,
                    'export_type': 'manual' if manual else 'cron'
                })
                created_queues |= queue
                queue_lines = [{
                    'jtl_product_id': product.id,
                    'jtl_instance_id': instance.id,
                    'jtl_product_queue_id': queue.id,
                    'jtl_type': 'export',
                } for product in self.env['product.product'].browse(chunk)]
                self.env['luumos.jtl.product.data.queue.line'].create(queue_lines)
        return created_queues


# JTL Product Data Queue Line
class JTLProductDataQueueLine(models.Model):
    _name = 'luumos.jtl.product.data.queue.line'
    _description = 'JTL Product Data Queue Line'
    _rec_name = 'jtl_sku'

    jtl_instance_id = fields.Many2one('luumos.jtl.connector', string='Instance')
    jtl_product_queue_id = fields.Many2one('luumos.jtl.product.data.queue',
                                               string='Product Queue',
                                               ondelete='cascade')
    jtl_product_id = fields.Many2one('product.product', string='Product')
    jtl_sku = fields.Char(string='SKU')
    jtl_type = fields.Selection([('import', 'Import'), ('export', 'Export')],
                                string='Type')
    state = fields.Selection([('draft', 'Draft'), ('failed', 'Failed'), ('done', 'Done'),
                              ('cancel', 'Cancelled')], default='draft')
    jtl_log_lines_ids = fields.One2many('luumos.jtl.log.lines', 'jtl_product_data_queue_line_id')
    jtl_product_data = fields.Text(string='Product Data')

    @api.model
    def jtl_process_product_queue_lines(self, manual=False):
        """
        Process product data queue lines for JTL integration.
        This method performs the following actions:
        - For 'export' lines: Sends product data to JTL using POST (create) or PATCH (update).
        - For 'import' lines: Attempts to match local products by SKU and updates external ID.
        - Logs all results (failure) in `luumos.jtl.log.lines`.
        - Sends notification emails for any failed syncs.
        Args:
            manual (bool): If True, process only the current recordset (manual trigger).
                           If False, process all draft queue lines in draft/partially_completed queues.
        """
        log_model = self.env['luumos.jtl.log.lines']
        product_model_id = self.env.ref('product.model_product_product').id
        failed_logs = self.env['luumos.jtl.log.lines']
        if manual:
            queue = self.mapped('jtl_product_queue_id')
            lines = queue.jtl_product_queue_line_ids.filtered(lambda l: l.state in ['draft', 'failed'])
        else:
            lines = self.search([
                ('state', 'in', ['draft', 'failed']),
                ('jtl_product_queue_id.state', 'in', ['draft', 'partially_completed'])
            ], limit=500)
        def _create_log_entry(line, product, msg, log_type, sync_type, operation_type):
            log = log_model.create([{
                'jtl_instance_id': line.jtl_instance_id.id,
                'model_id': product_model_id,
                'default_code': product.default_code if product else '',
                'res_id': product.id if product else 0,
                'reference': product.name if product else "",
                'message': msg,
                'log_line_type': log_type,
                'jtl_sync_type': sync_type,
                'type': operation_type,
                'jtl_product_data_queue_line_id': line.id,
            }])
            if log_type == 'fail':
                nonlocal failed_logs
                failed_logs |= log

        for line in lines:
            if line.jtl_type == 'export':
                product = line.jtl_product_id
                try:
                    endpoint = "api/v1/merchant/products"
                    method = "POST" if not product.luumos_jtl_external_id else "PATCH"
                    if method == "PATCH":
                        endpoint += f"/{product.luumos_jtl_external_id}"

                    # Pre-check by merchantSku when we're about to POST without a
                    # known jfsku, to avoid a 400 Products_DuplicateProduct on
                    # products that already exist JTL-side (imported out-of-band,
                    # or previously synced with luumos_jtl_external_id cleared). On hit,
                    # capture the returned jfsku onto the product and switch to
                    # PATCH so we update instead of duplicate-POST.
                    if method == "POST" and product.default_code:
                        try:
                            merchant_sku_filter = product.default_code.replace("'", "''")
                            check_endpoint = (
                                "api/v1/merchant/products"
                                f"?$filter=merchantSku eq '{merchant_sku_filter}'"
                            )
                            check_response = line.jtl_instance_id._make_jtl_api_call(
                                check_endpoint, method="GET")
                            if check_response.status_code == 200 and check_response.content:
                                existing_items = check_response.json().get('items') or []
                                match = next(
                                    (it for it in existing_items
                                     if it.get('merchantSku') == product.default_code),
                                    None,
                                )
                                if match and match.get('jfsku'):
                                    product.luumos_jtl_external_id = match['jfsku']
                                    method = "PATCH"
                                    endpoint = (
                                        f"api/v1/merchant/products/{match['jfsku']}"
                                    )
                                    _logger.info(
                                        "JTL product pre-check hit: merchantSku=%s "
                                        "already exists as jfsku=%s; switching "
                                        "POST -> PATCH",
                                        product.default_code, match['jfsku'],
                                    )
                        except Exception as check_err:
                            _logger.warning(
                                "JTL product pre-check failed for merchantSku=%s: "
                                "%s; falling through to POST",
                                product.default_code, check_err,
                            )

                    payload = product._prepare_jtl_product_payload(line.jtl_instance_id.id, line)
                    response = line.jtl_instance_id._make_jtl_api_call(endpoint,
                                                                       method=method,
                                                                       payload=payload)
                    _logger.info(f'response for JTL product sync: {response.status_code}')
                    if response.status_code in [200, 201]:
                        res_data = response.json()
                        line.write({
                            'state': 'done',
                            'jtl_sku': res_data.get('merchantSku'),
                            'jtl_product_data': res_data
                        })
                        product.write({
                            'luumos_jtl_sync': True,
                            'luumos_jtl_last_sync_date': fields.Datetime.now(),
                        })
                        if not product.luumos_jtl_initial_sync:
                            product.write({
                                'luumos_jtl_initial_sync': fields.Datetime.now(),
                            })
                        if res_data.get('jfsku'):
                            product.luumos_jtl_external_id = res_data['jfsku']
                            # Upload image
                            try:
                                _logger.info(f"Starting product picture upload for product : [{product.default_code}]{product.name}")
                                product._upload_jtl_product_picture(res_data['jfsku'],
                                                                    line.jtl_instance_id, line)
                                _logger.info(f"Completed product picture upload for product : [{product.default_code}]{product.name}")
                            except Exception as img_err:
                                _create_log_entry(line, product,
                                                  f"Image Upload Error: {img_err}",
                                                  'fail', 'product', 'export')
                            try:
                                fulfiller_id = line.jtl_instance_id.jtl_fulfiller_id
                                if fulfiller_id:
                                    # JTL's fulfiller endpoint is
                                    # eventually consistent — a POST to
                                    # /products/{jfsku}/fulfillers immediately
                                    # after a successful product create can
                                    # 404 (fulfiller-index not caught up yet).
                                    # Pre-check with a GET on the product; if
                                    # not yet visible, skip the fulfiller POST
                                    # and log clearly. A later manual/re-sync
                                    # of this product can retry the grant.
                                    verify_endpoint = f"api/v1/merchant/products/{res_data['jfsku']}"
                                    verify_resp = line.jtl_instance_id._make_jtl_api_call(verify_endpoint, method="GET")
                                    if verify_resp.status_code != 200:
                                        _create_log_entry(line, product,
                                                          f"Fulfiller access grant skipped: product {res_data['jfsku']} not yet visible JTL-side "
                                                          f"(GET returned {verify_resp.status_code}). JTL fulfiller-index eventual consistency; "
                                                          f"retry by re-syncing this product (Sync To JTL from the product form).",
                                                          'fail', 'product', 'export')
                                    else:
                                        fulfiller_endpoint = f"api/v1/merchant/products/{res_data['jfsku']}/fulfillers"
                                        fulfiller_payload = {"fulfillerId": fulfiller_id}
                                        fulfiller_resp = line.jtl_instance_id._make_jtl_api_call(fulfiller_endpoint, method="POST", payload=fulfiller_payload)
                                        if fulfiller_resp.status_code not in [200, 201]:
                                            _create_log_entry(line, product,
                                                              f"Granting fulfiller access failed: {fulfiller_resp.status_code} - {fulfiller_resp.text}",
                                                              'fail', 'product', 'export')
                                else:
                                    _create_log_entry(line, product,
                                                      "No fulfiller ID configured on JTL instance",
                                                      'fail', 'product', 'export')
                            except Exception as e:
                                _create_log_entry(line, product,
                                                  f"Exception while granting fulfiller access: {str(e)}",
                                                  'fail', 'product', 'export')
                    elif response.status_code in [204]:
                        line.write({
                            'state': 'done',
                            'jtl_sku': product.default_code,
                        })
                        product.write({
                            'luumos_jtl_sync': True,
                            'luumos_jtl_last_sync_date': fields.Datetime.now(),
                        })
                        if not product.luumos_jtl_initial_sync:
                            product.write({
                                'luumos_jtl_initial_sync': fields.Datetime.now(),
                            })
                        if product.luumos_jtl_external_id:
                            try:
                                product._upload_jtl_product_picture(product.luumos_jtl_external_id,
                                                                    line.jtl_instance_id, line)
                            except Exception as img_err:
                                _create_log_entry(line, product,
                                                  f"Image Upload Error: {img_err}",
                                                  'fail', 'product', 'export')
                    else:
                        line.state = 'failed'
                        _create_log_entry(line, product,
                                          f"HTTP {response.status_code}: {response.text}",
                                          'fail', 'product', 'export')
                except Exception as e:
                    line.state = 'failed'
                    _create_log_entry(line, product, str(e), 'fail', 'product', 'export')

            elif line.jtl_type == 'import':
                try:
                    jtl_data = json.loads(line.jtl_product_data or '{}')
                    sku = jtl_data.get('merchantSku')
                    jfsku = jtl_data.get('jfsku')
                    product = self.env['product.product'].search([
                        ('default_code', '=', sku), ('luumos_jtl_sync', '=', False),
                        ('luumos_jtl_external_id', '=', False)
                    ], limit=1)
                    if product:
                        product.write({
                            'luumos_jtl_external_id': jfsku,
                            'luumos_jtl_sync': True,
                            'luumos_jtl_last_sync_date': fields.Datetime.now(),
                            'luumos_jtl_initial_sync': product.luumos_jtl_initial_sync or fields.Datetime.now()
                        })
                        line.write({
                            'jtl_product_id': product.id,
                            'state': 'done'
                        })
                    else:
                        line.state = 'failed'
                        _create_log_entry(line, None, f"No match found for product SKU: {sku}",
                                          'fail', 'product', 'import')
                except Exception as e:
                    line.state = 'failed'
                    _create_log_entry(line, None, f"Import processing failed: {str(e)}",
                                      'fail', 'product', 'import')

        if failed_logs:
            instance = lines[0].jtl_instance_id if lines else None
            if instance and instance.jtl_product_error_alerts_ids and self.env['luumos.jtl.alert.config'].is_enabled('product', 'email'):
                for user in instance.jtl_product_error_alerts_ids.filtered(lambda u: u.email):
                    table_rows = ""
                    for log in failed_logs:
                        table_rows += f"""
                            <tr>
                                <td>{log.jtl_product_data_queue_line_id.jtl_product_id.name or 'N/A'}</td>
                                <td>{log.message or 'No message provided'}</td>
                                <td>{log.type or 'N/A'}</td>
                            </tr>
                        """
                    body = f"""
                        <p>Hi {user.name},</p>
                        <p>The following product syncs have failed:</p>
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
                        'subject': f'{len(failed_logs)} Product Sync Failures in Instance {instance.name} of JTL FFN',
                        'body_html': body,
                        'email_to': user.email,
                        'auto_delete': True,
                    }]).send()
