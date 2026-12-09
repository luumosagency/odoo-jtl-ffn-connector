# -*- coding: utf-8 -*-
import base64
import logging
from odoo import _, api, fields, models

_logger = logging.getLogger(__name__)


class JTLOutboundDataQueue(models.Model):
    _name = 'luumos.jtl.outbound.data.queue'
    _description = 'JTL Outbound Data Queue'
    _inherit = ['mail.thread', 'mail.activity.mixin']

    name = fields.Char()
    jtl_instance_id = fields.Many2one('luumos.jtl.connector', string='Instance')
    state = fields.Selection(
        [('draft', 'Draft'), ('partially_completed', 'Partially Completed'),
         ('completed', 'Completed'), ('failed', 'Failed')],
        default='draft', store=True, tracking=True, compute='_compute_state')
    sync_type = fields.Selection(
        [('manual', 'Manual'), ('cron', 'Scheduled')], default='cron')
    jtl_outbound_queue_line_ids = fields.One2many('luumos.jtl.outbound.data.queue.line',
                                               'jtl_outbound_queue_id',
                                               string='Outbound')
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
            val['name'] = self.env['ir.sequence'].next_by_code('jtl.outbound.queue.seq')
        return super(JTLOutboundDataQueue, self).create(vals)

    @api.depends('jtl_outbound_queue_line_ids.state')
    def _compute_total_record_count(self):
        """ Method to compute records count in different stages """
        for rec in self:
            queue_lines = rec.jtl_outbound_queue_line_ids
            rec.total_record_count = len(queue_lines)
            rec.draft_state_count = len(
                queue_lines.filtered(lambda x: x.state == 'draft'))
            rec.done_state_count = len(queue_lines.filtered(lambda x: x.state == 'done'))
            rec.fail_state_count = len(
                queue_lines.filtered(lambda x: x.state == 'failed'))
            rec.cancel_state_count = len(
                queue_lines.filtered(lambda x: x.state == 'cancel'))

    @api.depends('jtl_outbound_queue_line_ids.state')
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

    @api.depends('jtl_outbound_queue_line_ids.jtl_log_lines_ids')
    def _compute_jtl_log_lines_ids(self):
        """ Method to assign log lines """
        for rec in self:
            rec.jtl_log_lines_ids = rec.jtl_outbound_queue_line_ids.jtl_log_lines_ids

    def action_process_queue_manually(self):
        """ Manually process all active queue lines (excluding canceled ones) """
        lines = self.jtl_outbound_queue_line_ids.filtered(lambda rec: rec.state not in ['cancel', 'done'])
        lines.jtl_process_outbound_queue_lines(manual=True)

    def action_set_to_complete(self):
        """ Manually set the queue state to 'completed' """
        self.filtered(lambda rec: rec.state != 'draft').write({'state': 'completed'})


# JTL Outbound Data Queue Line
class JTLOutboundDataQueueLine(models.Model):
    _name = 'luumos.jtl.outbound.data.queue.line'
    _description = 'JTL Outbound Data Queue Line'
    _rec_name = 'jtl_delivery_id'

    jtl_instance_id = fields.Many2one('luumos.jtl.connector', string='Instance')
    jtl_outbound_queue_id = fields.Many2one('luumos.jtl.outbound.data.queue',
                                         string='JTL FFN Outbound',
                                         ondelete='cascade')
    jtl_sku = fields.Char(string='SKU')
    jtl_outbound_data = fields.Text(string='Outbound Data')
    jtl_type = fields.Selection([('import', 'Import'), ('export', 'Export')],
                                string='Type')
    jtl_delivery_id = fields.Many2one('stock.picking', string='Delivery Order')
    state = fields.Selection([('draft', 'Draft'), ('failed', 'Failed'), ('done', 'Done'),
                              ('cancel', 'Cancelled')], default='draft')
    jtl_log_lines_ids = fields.One2many('luumos.jtl.log.lines', 'jtl_outbound_data_queue_line_id')


    def _jtl_log_address_failure(self, jtl_instance, line, picking, message):
        """At most one fail log line per delivery and message a day.

        The outbound cron retries every 2 minutes, which would write thousands
        of identical "No lastname" lines for one delivery. The queue line is
        replaced on retries, so the check goes by delivery, not queue line.
        """
        Log = self.env['luumos.jtl.log.lines']
        model_id = self.env.ref('stock.model_stock_picking').id
        if Log.search_count([
            ('create_date', '>=', fields.Datetime.subtract(fields.Datetime.now(), days=1)),
            ('res_id', '=', picking.id),
            ('model_id', '=', model_id),
            ('message', '=', message),
            ('log_line_type', '=', 'fail'),
        ], limit=1):
            return False
        return Log.create([{
            'jtl_instance_id': jtl_instance.id,
            'model_id': model_id,
            'message': message,
            'log_line_type': 'fail',
            'type': line.jtl_type,
            'reference': picking.name,
            'res_id': picking.id,
            'jtl_sync_type': 'outbound',
            'jtl_outbound_data_queue_line_id': line.id,
        }])

    def _prepare_outbound_payload(self, picking, jtl_instance, line):
        """
        Prepare the payload for an outbound shipment to be sent to the JTL API.
        :param picking: The stock picking record related to the inbound.
        :param jtl_instance: The active JTL instance.
        :return: Dictionary formatted payload for JTL API.
        """
        _logger.info(f"Started payload preparation for delivery: {picking.name}")
        partner = picking.partner_id
        source_currency = picking.sale_id.pricelist_id.currency_id
        if not source_currency:
            source_currency = picking.move_ids_without_package.sale_line_id.mapped('currency_id')
            if source_currency:
                source_currency = source_currency[0]
        if not source_currency and picking.picking_type_code != 'internal':
            _logger.error(f"Failed to prepare payload since cannot find source currency!")
            existing_log = self.env['luumos.jtl.log.lines'].search([
                ('jtl_instance_id', '=', jtl_instance.id),
                ('model_id', '=', self.env.ref('stock.model_stock_picking').id),
                ('message', '=','Cannot find source currency from the delivery or the move lines!'),
                ('log_line_type', '=', 'fail'),
                ('type', '=', line.jtl_type),
                ('reference', '=', picking.name),
                ('res_id', '=', picking.id),
                ('jtl_sync_type', '=', 'outbound'),
                ('jtl_outbound_data_queue_line_id', '=', line.id)
            ])
            if not existing_log:
                self.env['luumos.jtl.log.lines'].create([{
                    'jtl_instance_id': jtl_instance.id,
                    'model_id': self.env.ref('stock.model_stock_picking').id,
                    'message': 'Cannot find source currency from the delivery or the move lines!',
                    'log_line_type': 'fail',
                    'type': line.jtl_type,
                    'reference': picking.name,
                    'res_id': picking.id,
                    'jtl_sync_type': 'outbound',
                    'jtl_outbound_data_queue_line_id': line.id
                }])
            return False
        target_currency = jtl_instance.jtl_product_pricelist_id.currency_id
        currency_name = target_currency.name

        if partner.company_type == 'company':
            company_name = partner.name
            lastname = partner.name
            firstname = False
        elif partner.company_type == 'person' and partner.parent_id:
            name_parts = partner.name.split(' ', 1)
            firstname = name_parts[0]
            lastname = name_parts[1] if len(name_parts) > 1 else False
            company_name = partner.parent_id.display_name
        else:
            name_parts = partner.name.split(' ', 1)
            firstname = name_parts[0]
            lastname = name_parts[1] if len(name_parts) > 1 else False
            company_name = False

        missing = []
        if not lastname:
            missing.append('No lastname found for the shipping address')
        if not (partner.city or '').strip():
            missing.append('No city found for the shipping address')
        if missing:
            _logger.error("Failed to prepare payload for delivery %s: %s",
                          picking.name, '; '.join(missing))
            for message in missing:
                self._jtl_log_address_failure(jtl_instance, line, picking, message)
            return False

        shipping_address = {
            "salutation": partner.title.name if partner.title else "",
            "firstname": firstname if firstname else "",
            "lastname": lastname,
            "company": company_name if company_name else "",
            "street": partner.street or "",
            "city": partner.city or "",
            "zip": partner.zip or "",
            "country": partner.country_id.code if partner.country_id else "",
            "email": partner.email or "",
            "phone": partner.phone or "",
            "extraLine": partner.street2 or "",
            "extraAddressLine": partner.street2 or "",
            "state": partner.state_id.name if partner.state_id else "",
            "mobile": partner.mobile or "",
        }

        # Items
        _logger.info(f"Started preparing items for outbound sync!")
        items = []
        for i, move in enumerate(picking.move_ids_without_package):
            if not move.product_uom_qty or move.product_uom_qty <= 0:
                continue
            product = move.product_id
            # One definition of the outbound price, on stock.move. The invoice
            # uploaded as an outbound attachment reads the snapshot stored here,
            # so the PDF and the payload can never disagree.
            priced = move._jtl_outbound_unit_price(
                source_currency, target_currency, fields.Date.context_today(self))
            move._jtl_store_outbound_price(priced)
            price = move.luumos_jtl_sent_price
            vat = priced['vat']
            items.append({
                "OutboundItemId": str(move.id),
                "jfsku": product.luumos_jtl_external_id,
                "itemType": "Product",
                "merchantSku": product.default_code,
                "quantity": move.product_uom_qty,
                "price": round(price, 2),
                "vat": vat,
            })
            _logger.info(f"Item added to outbound sync: {product.name}-{product.default_code}")
        warehouse = jtl_instance.jtl_stock_warehouse_id
        if not picking.carrier_id:
            picking._luumos_jtl_ensure_carrier()
        # Final payload
        payload = {
            "externalNumber": picking.origin,
            "merchantOutboundNumber": picking.name,
            "CreatedAd": picking.scheduled_date.isoformat() if picking.scheduled_date else None,
            "warehouseId": warehouse.luumos_jtl_warehouse_id,
            "currency": currency_name,
            "internalNote": picking.note or "",
            "shippingMethodId": picking.carrier_id.luumos_jtl_shipping_method_id or
                                jtl_instance.luumos_jtl_shipping_method_id.luumos_jtl_shipping_method_id,
            "shippingAddress": shipping_address,
            "items": items,
        }
        _logger.info(f"Completed preparation of payload for delivery: {picking.name}")
        return payload

    def _jtl_release_unready_lines(self, jtl_instance):
        """Cancel draft/failed lines whose delivery is no longer in the
        outbound trigger status and was never sent to JTL.

        - Waiting / draft delivery: line cancelled, delivery's
          luumos_jtl_sync_process cleared, so the outbound cron queues it fresh once
          it is Ready again. Cancelled, not failed: a failed line is retried
          and would send next to the fresh one.
        - Done delivery: line cancelled and a note on the delivery, the fulfiller
          never got it.
        - Cancelled delivery: line cancelled.
        """
        trigger = jtl_instance.jtl_outbound_trigger_status
        lines = self.filtered(
            lambda l: l.state in ('draft', 'failed')
            and l.jtl_delivery_id
            and l.jtl_delivery_id.state != trigger
            and not l.jtl_delivery_id.luumos_jtl_outbound_inbound_id)
        if not lines:
            return self.browse()
        log_model = self.env['luumos.jtl.log.lines']
        picking_model_id = self.env.ref('stock.model_stock_picking').id
        for line in lines:
            picking = line.jtl_delivery_id
            state_label = dict(picking._fields['state']._description_selection(self.env)).get(
                picking.state, picking.state)
            if picking.state == 'done':
                message = _("Validated in Odoo before it was sent to JTL: nothing "
                            "was sent to the fulfiller. Queue line %(queue)s cancelled.",
                            queue=line.jtl_outbound_queue_id.name)
                picking.message_post(body=message)
            elif picking.state == 'cancel':
                message = _("Cancelled before it was sent to JTL. Queue line %(queue)s cancelled.",
                            queue=line.jtl_outbound_queue_id.name)
            else:
                message = _("No longer Ready (now %(state)s) before it was sent to JTL. Queue "
                            "line %(queue)s cancelled; the delivery is queued again once it "
                            "is Ready.", state=state_label, queue=line.jtl_outbound_queue_id.name)
                if picking.luumos_jtl_sync_process == 'in_queue':
                    picking.luumos_jtl_sync_process = False
            line.state = 'cancel'
            log_model.create([{
                'jtl_instance_id': line.jtl_instance_id.id or jtl_instance.id,
                'model_id': picking_model_id,
                'res_id': picking.id,
                'reference': picking.name,
                'message': message,
                'log_line_type': 'success',
                'type': line.jtl_type,
                'jtl_sync_type': 'outbound',
                'jtl_outbound_data_queue_line_id': line.id,
            }])
            _logger.info("JTL outbound: %s %s", picking.name, message)
        return lines

    @api.model
    def jtl_process_outbound_queue_lines(self, manual=False):
        """
        Processes draft outbound queue lines and sends them to JTL. Can be triggered manually or via cron.
        :param manual: Boolean to indicate if the process is manual or automated.
        """
        jtl_instance = self.env['luumos.jtl.connector'].search([('active', '=', True)], limit=1)
        if not jtl_instance:
            _logger.warning(f"Skipping JTL outbound queue process due to no instance found!")
            return
        # A line only sends while its delivery is in the trigger status. A
        # delivery that left it (Ready -> Waiting, or validated / cancelled in
        # Odoo before JTL got it) would keep its line in draft for good and
        # the delivery 'in_queue', so the outbound cron never picks it again.
        if manual:
            self._jtl_release_unready_lines(jtl_instance)
        else:
            self.search([('state', 'in', ['draft', 'failed'])])._jtl_release_unready_lines(jtl_instance)
        if manual:
            queue = self.mapped('jtl_outbound_queue_id')
            # A queue line can outlive the decision that created it: the
            # delivery may have been put on hold after the line was queued.
            # Re-check at send time, not only at sweep time.
            queue_lines = queue.jtl_outbound_queue_line_ids.filtered(lambda l: l.state in ['draft', 'failed']
                                       and l.jtl_delivery_id.state == jtl_instance.jtl_outbound_trigger_status
                                       and not l.jtl_delivery_id._luumos_jtl_outbound_held())
        else:
            domain = [('state', 'in', ['draft', 'failed']),
                      ('jtl_delivery_id.state', '=', jtl_instance.jtl_outbound_trigger_status)]
            candidates = self.search(domain, order='write_date asc')
            Picking = self.env['stock.picking']
            sendable = Picking.search(
                [('id', 'in', candidates.jtl_delivery_id.ids)]
                + Picking._luumos_jtl_outbound_exclusion_domain())
            queue_lines = candidates.filtered(
                lambda l: l.jtl_delivery_id in sendable
                and not l.jtl_delivery_id._luumos_jtl_outbound_held())[:5]
        log_model = self.env['luumos.jtl.log.lines']
        picking_model_id = self.env.ref('stock.model_stock_picking').id
        failed_logs = self.env['luumos.jtl.log.lines']
        if not queue_lines:
            for rec in self.filtered(lambda l: l.state != 'cancel'):
                delivery = rec.jtl_delivery_id
                existing_log = log_model.search([
                    ('jtl_instance_id', '=', rec.jtl_instance_id.id),
                    ('model_id', '=', picking_model_id),
                    ('res_id', '=', delivery.id if delivery else 0),
                    ('reference', '=', delivery.name if delivery else ''),
                    ('message', '=', 'Mismatch in trigger status and delivery state'),
                    ('log_line_type', '=', 'fail'),
                    ('type', '=', rec.jtl_type),
                    ('jtl_sync_type', '=', 'outbound'),
                    ('jtl_outbound_data_queue_line_id', '=', rec.id),
                ])
                if existing_log:
                    continue
                log_model.create([{
                    'jtl_instance_id': rec.jtl_instance_id.id,
                    'model_id': picking_model_id,
                    'res_id': delivery.id if delivery else 0,
                    'reference': delivery.name if delivery else '',
                    'message': 'Mismatch in trigger status and delivery state',
                    'log_line_type': 'fail',
                    'type': rec.jtl_type,
                    'jtl_sync_type': 'outbound',
                    'jtl_outbound_data_queue_line_id': rec.id
                }])
            return

        if jtl_instance and not jtl_instance.jtl_stock_warehouse_id.luumos_jtl_warehouse_id:
            jtl_instance.sync_jtl_warehouses()

        for line in queue_lines[:5]:
            try:
                picking = line.jtl_delivery_id
                _logger.info(f"Outbound sync process started for delivery: {picking.name}")
                partner = picking.partner_id

                if not partner.name  or not partner.country_id:
                    line.write({'state': 'failed'})
                    _logger.error(f"Failed to process outbound queue line of delivery {picking.name}: No Contact or Country")
                    existing_log = log_model.search([
                        ('jtl_instance_id', '=', line.jtl_instance_id.id),
                        ('model_id', '=', picking_model_id),
                        ('res_id', '=', picking.id if picking else 0),
                        ('reference', '=', picking.name if picking else ''),
                        ('message','=', 'No contact or country'),
                        ('log_line_type', '=', 'fail'),
                        ('type', '=', line.jtl_type),
                        ('jtl_sync_type', '=', 'outbound'),
                        ('jtl_outbound_data_queue_line_id', '=', line.id),
                    ])
                    if existing_log:
                        continue
                    log = log_model.create([{
                        'jtl_instance_id': line.jtl_instance_id.id,
                        'model_id': picking_model_id,
                        'res_id': picking.id if picking else 0,
                        'reference': picking.name if picking else '',
                        'message': f'No contact or country',
                        'log_line_type': 'fail',
                        'type': line.jtl_type,
                        'jtl_sync_type': 'outbound',
                        'jtl_outbound_data_queue_line_id': line.id
                    }])
                    failed_logs |= log
                    continue

                missing_products = picking.move_ids_without_package.filtered(
                    lambda m: not m.product_id.luumos_jtl_external_id)
                if missing_products:
                    missing_names = ', '.join(
                        missing_products.mapped('product_id.name'))
                    line.write({'state': 'failed'})
                    picking.write({'luumos_jtl_sync_process': 'failed'})
                    _logger.error(f"Failed to process outbound queue line of delivery {picking.name}: Missing products - {missing_products}")
                    existing_log = log_model.search([
                        ('jtl_instance_id','=',line.jtl_instance_id.id),
                        ('model_id', '=', picking_model_id),
                        ('res_id', '=', picking.id),
                        ('reference', '=', picking.name),
                        ('message', '=', f'product(s) not synced with JTL {missing_names}'),
                        ('log_line_type' ,'=', 'fail'),
                        ('type', '=', line.jtl_type),
                        ('jtl_sync_type', '=', 'outbound'),
                        ('jtl_outbound_data_queue_line_id', '=', line.id),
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
                        'jtl_sync_type': 'outbound',
                        'jtl_outbound_data_queue_line_id': line.id
                    }])
                    failed_logs |= log
                    continue

                payload = self._prepare_outbound_payload(picking, line.jtl_instance_id, line)
                if not payload:
                    line.write({'state': 'failed'})
                    picking.write({'luumos_jtl_sync_process': 'failed'})
                    _logger.error(
                        f"Failed to process outbound queue line of delivery {picking.name}: No Contact or Country")
                    continue
                jtl_carrier_id = payload.get('shippingMethodId', False)
                if not jtl_carrier_id:
                    existing_log = log_model.search([
                        ('jtl_instance_id', '=', line.jtl_instance_id.id),
                        ('model_id', '=', picking_model_id),
                        ('res_id', '=', picking.id),
                        ('reference', '=', picking.name),
                        ('message', '=', 'Cannot find shipping method id from delivery or instance!'),
                        ('log_line_type', '=', 'fail'),
                        ('type', '=', line.jtl_type),
                        ('jtl_sync_type', '=', 'outbound'),
                        ('jtl_outbound_data_queue_line_id', '=', line.id),
                    ])
                    if existing_log:
                        continue
                    log = log_model.create([{
                        'jtl_instance_id': line.jtl_instance_id.id,
                        'model_id': picking_model_id,
                        'res_id': picking.id,
                        'reference': picking.name,
                        'message': 'Cannot find shipping method id from delivery or instance!',
                        'log_line_type': 'fail',
                        'type': line.jtl_type,
                        'jtl_sync_type': 'outbound',
                        'jtl_outbound_data_queue_line_id': line.id
                    }])
                    failed_logs |= log
                    continue
                if picking.luumos_jtl_outbound_inbound_id:
                    _logger.info(f"Delivery is already synced, Started outbound update process for delivery {picking.name}")
                    outbound_id = picking.luumos_jtl_outbound_inbound_id
                    endpoint = f"api/v1/merchant/outbounds/{outbound_id}"
                    response = line.jtl_instance_id._make_jtl_api_call(endpoint, method="PATCH", payload=payload)
                    _logger.info(f"Response for outbound update: {response.status_code}")
                    outbound_data = response.status_code
                    if response.status_code != 204:
                        if response.content:
                            outbound_data = response.json()
                    picking.write({
                        'luumos_jtl_sync': True,
                        'luumos_jtl_last_sync_date': fields.Datetime.now(),
                        'luumos_jtl_sync_process': 'success',
                    })
                    line.write({
                        'state': 'done',
                        'jtl_sku': outbound_id,
                        'jtl_outbound_data': outbound_data
                    })
                else:
                    force_false = False
                    endpoint = "api/v1/merchant/outbounds"
                    response = line.jtl_instance_id._make_jtl_api_call(endpoint, method="POST", payload=payload)
                    _logger.info(f"Response for outbound sync: {response.status_code}")
                    if response.status_code == 201 and response.content:
                        outbound_id = response.json().get('outboundId', False)
                        if outbound_id:
                            picking.write({
                                'luumos_jtl_sync': True,
                                'luumos_jtl_outbound_inbound_id': outbound_id,
                                'luumos_jtl_last_sync_date': fields.Datetime.now(),
                                'luumos_jtl_sync_process': 'success',
                            })
                            if not picking.luumos_jtl_initial_sync:
                                picking.write({
                                    'luumos_jtl_initial_sync': fields.Datetime.now(),
                                })
                            line.write({
                                'state': 'done',
                                'jtl_sku': outbound_id,
                                'jtl_outbound_data': response.json()
                            })
                            line._upload_outbound_attachments(picking, outbound_id, line.jtl_instance_id, line.id)
                            _logger.info(f"Completed outbound sync process for delivery: {picking.name}")
                    elif response.status_code == 400 and response.content:
                        res = response.json()
                        _logger.info(f"Outbound sync response with status code 400: {res}")
                        errorCode = res.get('errorCode', {})
                        if errorCode:
                            errorMetaData = res.get('errorMetaData', {})
                            code = errorCode.get('code', '')
                            if errorMetaData and code:
                                OutboundId = errorMetaData.get('OutboundId', '')
                                if code == 'Outbounds_NotCanceledOutboundExists' and OutboundId:
                                    _logger.info(f"Starting outbound update since delivery already already synced")
                                    outbound_id = OutboundId
                                    endpoint = f"api/v1/merchant/outbounds/{outbound_id}"
                                    response = line.jtl_instance_id._make_jtl_api_call(endpoint, method="GET")
                                    _logger.info(f"Response for outbound update: {response.json()}")
                                    if response.status_code == 200 and response.content:
                                        picking.write({
                                            'luumos_jtl_sync': True,
                                            'luumos_jtl_last_sync_date': fields.Datetime.now(),
                                            'luumos_jtl_sync_process': 'success',
                                            'luumos_jtl_outbound_inbound_id': outbound_id,
                                        })
                                        if not picking.luumos_jtl_initial_sync:
                                            picking.write({
                                                'luumos_jtl_initial_sync': fields.Datetime.now(),
                                            })
                                        line.write({
                                            'state': 'done',
                                            'jtl_sku': outbound_id,
                                            'jtl_outbound_data': response.json()
                                        })
                                        _logger.info(f"Completed outbound sync process for delivery: {picking.name}")
                            if code == 'Stocks_NotEnoughStock':
                                error_metadata = res.get('errorMetaData', {}) or {}
                                jfsku = error_metadata.get('Jfsku')
                                warehouse_id = error_metadata.get('WarehouseId')
                                products = picking.move_ids_without_package.product_id
                                if jfsku:
                                    products = products.filtered(lambda p: p.luumos_jtl_external_id == jfsku) or products
                                skip_process = picking.picking_type_code == 'internal' and len(products) > 1
                                products.action_sync_stock_jtl(skip_process=skip_process)
                                # Back off from the retry storm: cancel the queue
                                # line so the scheduler filter (state in
                                # ['draft','failed']) stops re-POSTing this
                                # outbound every tick. Odoo -> JTL stock has been
                                # pushed above; an operator reconciles the shortfall
                                # (or waits for the next stock sync) and resets
                                # the line to Draft to retry.
                                line.write({'state': 'cancel'})
                                picking.write({'luumos_jtl_sync_process': False})
                                reconcile_msg = (
                                    "Halted retries after JTL Stocks_NotEnoughStock — "
                                    "reconcile stock manually (or wait for the "
                                    "stock sync to catch up JTL-side) and reset "
                                    "this queue line to Draft to retry. "
                                    f"Jfsku={jfsku or '?'}, WarehouseId={warehouse_id or '?'}."
                                )
                                existing_log = log_model.search([
                                    ('jtl_instance_id', '=', line.jtl_instance_id.id),
                                    ('model_id', '=', picking_model_id),
                                    ('res_id', '=', picking.id if picking else 0),
                                    ('reference', '=', picking.name if picking else ''),
                                    ('message', '=', reconcile_msg),
                                    ('log_line_type', '=', 'fail'),
                                    ('type', '=', line.jtl_type),
                                    ('jtl_sync_type', '=', 'outbound'),
                                    ('jtl_outbound_data_queue_line_id', '=', line.id),
                                ])
                                if not existing_log:
                                    log = log_model.create([{
                                        'jtl_instance_id': line.jtl_instance_id.id,
                                        'model_id': picking_model_id,
                                        'res_id': picking.id if picking else 0,
                                        'reference': picking.name if picking else '',
                                        'message': reconcile_msg,
                                        'log_line_type': 'fail',
                                        'type': line.jtl_type,
                                        'jtl_sync_type': 'outbound',
                                        'jtl_outbound_data_queue_line_id': line.id,
                                    }])
                                    failed_logs |= log
                                force_false = True
                    if line.state not in ('done', 'cancel'):
                        line.write({'state': 'failed'})
                        picking.write({'luumos_jtl_sync_process': False if force_false else 'failed'})
                        existing_log = log_model.search([
                            ('jtl_instance_id', '=', line.jtl_instance_id.id),
                            ('model_id', '=', picking_model_id),
                            ('res_id', '=', picking.id if picking else 0),
                            ('reference', '=', picking.name if picking else ''),
                            ('message', '=', f'Failed: {response.status_code} - {response.text}'),
                            ('log_line_type', '=', 'fail'),
                            ('type', '=', line.jtl_type),
                            ('jtl_sync_type', '=', 'outbound'),
                            ('jtl_outbound_data_queue_line_id', '=', line.id),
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
                            'jtl_sync_type': 'outbound',
                            'jtl_outbound_data_queue_line_id': line.id
                        }])
                        failed_logs |= log
                        if response.status_code == 401:
                            picking.luumos_jtl_sync_process = False

            except Exception as e:
                existing_log = log_model.search([
                    ('jtl_instance_id', '=', line.jtl_instance_id.id),
                    ('model_id', '=', picking_model_id),
                    ('res_id', '=', line.jtl_delivery_id.id if line.jtl_delivery_id else 0),
                    ('reference', '=', line.jtl_delivery_id.name),
                    ('message', '=', f'Exception during outbound sync: {str(e)}'),
                    ('log_line_type', '=', 'fail'),
                    ('type', '=', line.jtl_type),
                    ('jtl_sync_type', '=', 'outbound'),
                    ('jtl_outbound_data_queue_line_id', '=', line.id),
                ])
                if existing_log:
                    continue
                log = log_model.create([{
                    'jtl_instance_id': line.jtl_instance_id.id,
                    'model_id': picking_model_id,
                    'res_id': line.jtl_delivery_id.id if line.jtl_delivery_id else 0,
                    'reference': line.jtl_delivery_id.name,
                    'message': f'Exception during outbound sync: {str(e)}',
                    'log_line_type': 'fail',
                    'type': line.jtl_type,
                    'jtl_sync_type': 'outbound',
                    'jtl_outbound_data_queue_line_id': line.id
                }])
                failed_logs |= log

        if failed_logs:
            instance = queue_lines[0].jtl_instance_id if queue_lines else None
            if instance and instance.jtl_outbound_error_alerts_ids and self.env['luumos.jtl.alert.config'].is_enabled('outbound', 'email'):
                for user in instance.jtl_outbound_error_alerts_ids.filtered(lambda u: u.email):
                    table_rows = ""
                    for log in failed_logs:
                        table_rows += f"""
                                    <tr>
                                        <td>{log.jtl_outbound_data_queue_line_id.jtl_delivery_id.name or 'N/A'}</td>
                                        <td>{log.message or 'No message provided'}</td>
                                        <td>{log.type or 'N/A'}</td>
                                    </tr>
                                """
                    body = f"""
                                <p>Hi {user.name},</p>
                                <p>The following outbound syncs have failed:</p>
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
                        'subject': f'{len(failed_logs)} Outbound Sync Failures in Instance {instance.name} of JTL FFN',
                        'body_html': body,
                        'email_to': user.email,
                        'auto_delete': True,
                    }]).send()

    def _upload_outbound_attachments(self, picking, outbound_id, instance, line):
        """
        Upload outbound attachments (Delivery Note, Proforma Invoice) to JTL for a given delivery.
        :param picking: Record of stock.picking representing the outbound delivery.
        :param outbound_id: External JTL ID for the outbound delivery.
        :param instance: JTL connector instance used to make the API call.
        """
        report_ref = self.env['ir.actions.report']
        model_id = self.env.ref('stock.model_stock_picking').id
        log_model = self.env['luumos.jtl.log.lines']
        name_clean = picking.name.replace('/', '_')
        reports = [
            {
                # Configurable so the delivery slip can be swapped without a
                # code change (e.g. the combined Return & Delivery slip).
                'report_name': (instance.jtl_delivery_report_id.report_name
                                or 'stock.action_report_delivery'),
                'document_id': f'DeliverySlip_{name_clean}',
                'document_type': 'DeliveryNote',
            },
            {
                # Optional: no invoice document is sent unless a report is set
                # on the instance (for example a pro-forma invoice for customs).
                'report_name': instance.jtl_invoice_report_id.report_name,
                'document_id': f'ProFormaInvoice_{name_clean}',
                'document_type': 'Invoice',
            },
        ]
        for report in reports:
            if not report['report_name']:
                continue
            try:
                pdf_content, _ = report_ref._render_qweb_pdf(report['report_name'],
                                                             [picking.id])
                encoded_pdf = base64.b64encode(pdf_content).decode('utf-8')
                payload = {
                    "data": encoded_pdf,
                    "merchantDocumentId": report['document_id'],
                    "documentType": report['document_type']
                }
                endpoint = f"api/v1/merchant/outbounds/{outbound_id}/attachments"
                response = instance._make_jtl_api_call(endpoint, method="POST",
                                                       payload=payload)
                if response.status_code != 201:
                    existing_log = log_model.search([
                        ('jtl_instance_id', '=', instance.id),
                        ('model_id', '=', model_id),
                        ('res_id', '=', picking.id),
                        ('reference','=', picking.name),
                        ('default_code', '=', outbound_id),
                        ('message','=', f"Failed to upload {report['document_id']}. Status {response.status_code} - {response.text}"),
                        ('log_line_type', '=', 'fail'),
                        ('type','=', 'export'),
                        ('jtl_sync_type','=', 'outbound'),
                        ('jtl_outbound_data_queue_line_id','=', line)
                    ])
                    if not existing_log:
                        log_model.create([{
                            'jtl_instance_id': instance.id,
                            'model_id': model_id,
                            'res_id': picking.id,
                            'reference': picking.name,
                            'default_code': outbound_id,
                            'message': f"Failed to upload {report['document_id']}. Status {response.status_code} - {response.text}",
                            'log_line_type': 'fail',
                            'type': 'export',
                            'jtl_sync_type': 'outbound',
                            'jtl_outbound_data_queue_line_id': line
                        }])
            except Exception as e:
                existing_log = log_model.search([
                    ('jtl_instance_id', '=', instance.id),
                    ('model_id', '=', model_id),
                    ('res_id', '=', picking.id),
                    ('reference', '=', picking.name),
                    ('default_code', '=', outbound_id),
                    ('message', '=', f"Exception during {report['document_id']} upload: {str(e)}"),
                    ('log_line_type', '=', 'fail'),
                    ('type', '=', 'export'),
                    ('jtl_sync_type', '=', 'outbound'),
                    ('jtl_outbound_data_queue_line_id', '=', line)
                ])
                if not existing_log:
                    log_model.create([{
                        'jtl_instance_id': instance.id,
                        'model_id': model_id,
                        'res_id': picking.id,
                        'reference': picking.name,
                        'default_code': outbound_id,
                        'message': f"Exception during {report['document_id']} upload: {str(e)}",
                        'log_line_type': 'fail',
                        'type': 'export',
                        'jtl_sync_type': 'outbound',
                        'jtl_outbound_data_queue_line_id': line
                    }])

    @api.model
    @staticmethod
    def _is_outbound_not_found(response):
        """True iff the JTL 404 response body carries errorCode.code ==
        'Outbounds_OutboundNotFound'. Narrow-scope: a transient / routing 404
        (non-JTL, missing errorCode, etc.) falls through to the existing
        retry-with-logging path instead of hitting the give-up branch."""
        try:
            body = response.json()
        except (ValueError, AttributeError):
            return False
        if not isinstance(body, dict):
            return False
        error_code = body.get('errorCode') or {}
        return error_code.get('code') == 'Outbounds_OutboundNotFound'

    def _halt_outbound_poll(self, picking, outbound_id, log_model, picking_model_id, instance):
        """Give up on the shipping-notification poll for this picking after
        JTL confirmed the outbound does not exist. Mark the
        picking with a sentinel status so both filters in
        fetch_outbound_shipping_info skip it on future ticks, and emit a
        deduplicated fail log with the resume recipe. Returns the created
        luumos.jtl.log.lines record (empty recordset if dedup suppressed it)."""
        picking.write({
            'luumos_jtl_shipping_status': 'NotFoundInJTL',
            'luumos_jtl_last_sync_date': fields.Datetime.now(),
        })
        msg = (
            f'JTL reports outbound {outbound_id} does not exist '
            f'(404 Outbounds_OutboundNotFound). Halted shipping-notification poll '
            f'for delivery {picking.name}. To retry: clear luumos_jtl_outbound_inbound_id '
            f'and luumos_jtl_shipping_status on the picking, then re-run the outbound sync '
            f'(Sync To JTL) to POST a fresh outbound.'
        )
        existing_log = log_model.search([
            ('jtl_instance_id', '=', instance.id),
            ('model_id', '=', picking_model_id),
            ('default_code', '=', outbound_id),
            ('res_id', '=', picking.id),
            ('reference', '=', picking.name),
            ('message', '=', msg),
            ('log_line_type', '=', 'fail'),
            ('type', '=', 'import'),
            ('jtl_sync_type', '=', 'outbound'),
        ])
        if existing_log:
            return log_model.browse()
        return log_model.create([{
            'jtl_instance_id': instance.id,
            'model_id': picking_model_id,
            'default_code': outbound_id,
            'res_id': picking.id,
            'reference': picking.name,
            'message': msg,
            'log_line_type': 'fail',
            'type': 'import',
            'jtl_sync_type': 'outbound',
        }])

    def fetch_outbound_shipping_info(self):
        """
        Fetch outbound shipping notifications from JTL and update delivery orders.
        - Updates tracking IDs, carrier, weight, and shipping status.
        - If shipped, it auto-validates the delivery order.
        - Logs and emails any errors encountered during the sync.
        """
        log_model = self.env['luumos.jtl.log.lines']
        picking_model_id = self.env.ref('stock.model_stock_picking').id
        failed_logs = self.env['luumos.jtl.log.lines']
        instance = self.env['luumos.jtl.connector'].search([('active', '=', True)], limit=1)
        # Include internal transfer operation types mapped as outbound
        internal_outbound_op_ids = instance.jtl_internal_sync_mapping_ids.filtered(
            lambda m: m.jtl_sync_as == 'outbound'
        ).mapped('jtl_operation_type_id').ids
        outbound_op_type_ids = list(set(instance.jtl_outbound_operation_types_ids.ids + internal_outbound_op_ids))
        pickings = self.env['stock.picking'].search([
            ('picking_type_id', 'in', outbound_op_type_ids),
            ('state', 'not in', ['done', 'cancel']),
            ('luumos_jtl_sync', '=', True),
            ('luumos_jtl_shipping_status', '=', False),
            ('luumos_jtl_outbound_inbound_id', '!=', False),
            ('luumos_jtl_last_sync_date', '=', False)
        ], limit=5)
        if len(pickings) < 5:
            additional_pickings = self.env['stock.picking'].search([
                ('picking_type_id', 'in', outbound_op_type_ids),
                ('state', 'not in', ['done', 'cancel']),
                ('luumos_jtl_sync', '=', True),
                ('luumos_jtl_shipping_status', '!=', "Shipped"),
                # Skip pickings whose outbound JTL has already
                # confirmed does not exist (404 Outbounds_OutboundNotFound).
                # Without this exclusion the poll storm resumes every tick
                # until someone manually clears luumos_jtl_outbound_inbound_id and
                # luumos_jtl_shipping_status to re-post a fresh outbound.
                ('luumos_jtl_shipping_status', '!=', 'NotFoundInJTL'),
                ('luumos_jtl_outbound_inbound_id', '!=', False),
                ('id', 'not in', pickings.ids),
                ('luumos_jtl_last_sync_date', '!=', False)
            ], limit=5 - len(pickings), order='luumos_jtl_last_sync_date asc')
            pickings += additional_pickings
        for picking in pickings:
            outbound_id = picking.luumos_jtl_outbound_inbound_id
            if outbound_id:
                try:
                    outbound_response = instance._make_jtl_api_call(f'/api/v1/merchant/outbounds/{outbound_id}', method="GET")
                    if outbound_response.status_code == 404 and self._is_outbound_not_found(outbound_response):
                        failed_logs |= self._halt_outbound_poll(
                            picking, outbound_id, log_model, picking_model_id, instance)
                        continue
                    if outbound_response.status_code == 401:
                        existing_log = log_model.search([
                            ('jtl_instance_id', '=', instance.id),
                            ('jtl_sync_type', '=', 'outbound'), ('type', '=', 'import'),
                            ('message', 'ilike', '401 Unauthorized'),
                            ('create_date', '>=', fields.Datetime.subtract(fields.Datetime.now(), hours=5))
                        ], limit=1)
                        if not existing_log:
                            log = log_model.create([{
                                'jtl_instance_id': instance.id,
                                'model_id': picking_model_id,
                                'default_code': outbound_id,
                                'res_id': picking.id,
                                'reference': picking.name,
                                'message': f'Authentication failed: 401 Unauthorized while fetching outbound {outbound_id}',
                                'log_line_type': 'fail',
                                'type': 'import',
                                'jtl_sync_type': 'outbound',
                            }])
                            failed_logs |= log
                        continue
                    if outbound_response.status_code == 200 and outbound_response.content:
                        outbound_data = outbound_response.json()
                        outbound_status = outbound_data.get("status", False)
                        attributes = outbound_data.get("attributes", [])
                        picking_vals = picking._jtl_return_label_vals(attributes)
                        if picking_vals:
                            picking.write(picking_vals)
                        if outbound_status not in ["Shipped", "Completed"]:
                            picking.write({
                                'luumos_jtl_shipping_status': outbound_status,
                                'luumos_jtl_last_sync_date': fields.Datetime.now()
                            })
                            continue
                except Exception as e:
                    existing_log = log_model.search([
                        ('jtl_instance_id', '=', instance.id),
                        ('model_id', '=', picking_model_id),
                        ('default_code', '=', outbound_id),
                        ('res_id', '=', picking.id),
                        ('reference', '=', picking.name),
                        ('message', '=', f'Failed to fetch shipping info for delivery {picking.name}: {e}'),
                        ('log_line_type', '=', 'fail'),
                        ('type', '=', 'import'),
                        ('jtl_sync_type', '=', 'outbound'),
                    ])
                    if not existing_log:
                        log = log_model.create([{
                            'jtl_instance_id': instance.id,
                            'model_id': picking_model_id,
                            'default_code': outbound_id,
                            'res_id': picking.id,
                            'reference': picking.name,
                            'message': f'Failed to fetch shipping info for delivery {picking.name}: {e}',
                            'log_line_type': 'fail',
                            'type': 'import',
                            'jtl_sync_type': 'outbound',
                        }])
                        failed_logs |= log
                try:
                    endpoint = f'/api/v1/merchant/outbounds/{outbound_id}/shipping-notifications'
                    response = instance._make_jtl_api_call(endpoint, method="GET")
                    if response.status_code == 404 and self._is_outbound_not_found(response):
                        failed_logs |= self._halt_outbound_poll(
                            picking, outbound_id, log_model, picking_model_id, instance)
                        continue
                    if response.status_code == 200 and response.content:
                        _logger.info(f"Fetched shipping notification from JTL for delivery: {picking.name}")
                        data_list = response.json()
                        _logger.info(f"Shipping notification info: {data_list}")
                        if isinstance(data_list, list):
                            for data in data_list:
                                now = fields.Datetime.now()
                                picking.luumos_jtl_last_sync_date = now
                                if data.get("outboundStatus", False) == 'Shipped':
                                    items = data.get("items", [])
                                    # for item in items:
                                    #     move_line = picking.move_line_ids.filtered(lambda rec: rec.product_id.luumos_jtl_external_id == item.get('jfsku', ''))
                                    #     move_line.quantity = item.get('quantity', 0)
                                    #     _logger.info(f"Updated quantity in move line for item: {item}")
                                    # Get shipping info
                                    packages = data.get('packages', [])
                                    for package in packages:
                                        identifiers = package.get('identifier', [])
                                        tracking_ids = [iden.get('value', False) for iden in identifiers if
                                                        iden.get('identifierType') == 'TrackingId' and iden.get('value', False)] if identifiers else []
                                        _logger.info(f"Extracted tracking ids from package: {tracking_ids}")
                                        shipping_method_id = package.get('shippingMethodId', False)
                                        weight = package.get('weight', 0)

                                        carrier = self.env['delivery.carrier'].search([
                                            ('luumos_jtl_shipping_method_id', '=', shipping_method_id)
                                        ], limit=1)

                                        if not carrier:
                                            existing_log = log_model.search([
                                                ('jtl_instance_id', '=', instance.id),
                                                ('model_id', '=', picking_model_id),
                                                ('default_code', '=', outbound_id),
                                                ('res_id', '=', picking.id),
                                                ('reference', '=', picking.name),
                                                ('message', '=', f'Missing Carrier for method ID {shipping_method_id}'),
                                                ('log_line_type', '=', 'fail'),
                                                ('type', '=', 'import'),
                                                ('jtl_sync_type', '=', 'outbound'),
                                            ])

                                            if not existing_log:

                                                log = log_model.create([{
                                                    'jtl_instance_id': instance.id,
                                                    'model_id': picking_model_id,
                                                    'default_code': outbound_id,
                                                    'res_id': picking.id,
                                                    'reference': picking.name,
                                                    'message': f'Missing Carrier for method ID {shipping_method_id}',
                                                    'log_line_type': 'fail',
                                                    'type': 'import',
                                                    'jtl_sync_type': 'outbound',
                                                }])
                                                failed_logs |= log

                                        if tracking_ids:
                                            picking.carrier_tracking_ref = ', '.join(tracking_ids)
                                            _logger.info("Updated tracking details in delivery")

                                        if carrier:
                                            picking.carrier_id = carrier.id
                                            _logger.info("Updated carrier in delivery")

                                        picking.weight = weight
                                        _logger.info("Updated weight in delivery")
                                    if picking.state == 'assigned':
                                        picking.button_validate()
                                        picking.luumos_jtl_validation_date = now
                                        _logger.info("Validated the delivery")

                                    picking.luumos_jtl_shipping_status = data.get("outboundStatus", False)
                                    _logger.info("Updated shipping status in delivery")

                    else:
                        error_msg = response.text
                        existing_log = log_model.search([
                            ('jtl_instance_id', '=', instance.id),
                            ('model_id', '=', picking_model_id),
                            ('default_code', '=', outbound_id),
                            ('type', '=', 'import'),
                            ('jtl_sync_type', '=', 'outbound'),
                            ('message', '=', f'Outbound Shipping update failed: {picking.name}: {response.status_code} - {error_msg}'),
                            ('create_date', '>=', fields.Datetime.subtract(fields.Datetime.now(), hours=5))
                        ], limit=1)
                        if not existing_log:
                            log = log_model.create([{
                                'jtl_instance_id': instance.id,
                                'model_id': picking_model_id,
                                'default_code': outbound_id,
                                'res_id': picking.id,
                                'reference': picking.name,
                                'message': f'Outbound Shipping update failed: {picking.name}: {response.status_code} - {error_msg}',
                                'log_line_type': 'fail',
                                'type': 'import',
                                'jtl_sync_type': 'outbound',
                            }])
                            failed_logs |= log
                except Exception as e:
                    existing_log = log_model.search([
                        ('jtl_instance_id', '=', instance.id),
                        ('model_id', '=', picking_model_id),
                        ('default_code', '=', outbound_id),
                        ('res_id', '=', picking.id),
                        ('reference', '=', picking.name),
                        ('type', '=', 'import'),
                        ('log_line_type', '=', 'fail'),
                        ('jtl_sync_type', '=', 'outbound'),
                        ('message', '=',
                         f'Failed to fetch shipping notification for delivery {picking.name}: {e}'),
                        ('create_date', '>=', fields.Datetime.subtract(fields.Datetime.now(), hours=5))
                    ], limit=1)
                    if not existing_log:
                        log = log_model.create([{
                            'jtl_instance_id': instance.id,
                            'model_id': picking_model_id,
                            'default_code': outbound_id,
                            'res_id': picking.id,
                            'reference': picking.name,
                            'message': f'Failed to fetch shipping notification for delivery {picking.name}: {e}',
                            'log_line_type': 'fail',
                            'type': 'import',
                            'jtl_sync_type': 'outbound',
                        }])
                        failed_logs |= log
            else:
                existing_log = log_model.search([
                    ('jtl_instance_id', '=', instance.id),
                    ('model_id', '=', picking_model_id),
                    ('res_id', '=', picking.id),
                    ('reference', '=', picking.name),
                    ('message', '=', f'Missing Outbound ID in delivery: {picking.name}'),
                    ('log_line_type', '=' 'fail'),
                    ('type', '=', 'import'),
                    ('jtl_sync_type', '=' 'outbound'),
                ])
                if not existing_log:
                    log = log_model.create([{
                        'jtl_instance_id': instance.id,
                        'model_id': picking_model_id,
                        'res_id': picking.id,
                        'reference': picking.name,
                        'message': f'Missing Outbound ID in delivery: {picking.name}',
                        'log_line_type': 'fail',
                        'type': 'import',
                        'jtl_sync_type': 'outbound',
                    }])
                    failed_logs |= log

        if failed_logs:
            body = "<p>The following outbound shipping logs failed:</p><table border='1' cellpadding='5' cellspacing='0'><tr><th>Delivery Order</th><th>Reason</th></tr>"
            for log in failed_logs:
                picking_name = self.env['stock.picking'].browse(log.res_id).name or 'N/A'
                body += f"<tr><td>{picking_name}</td><td>{log.message}</td></tr>"
            body += "</table>"

            recipients = instance.jtl_outbound_error_alerts_ids.filtered(
                lambda u: u.email).mapped('email')
            if recipients and self.env['luumos.jtl.alert.config'].is_enabled('outbound', 'email'):
                self.env['mail.mail'].create([{
                    'subject': 'JTL Outbound Shipping info: Sync Failures Detected',
                    'body_html': body,
                    'email_to': ','.join(recipients),
                }]).send()
