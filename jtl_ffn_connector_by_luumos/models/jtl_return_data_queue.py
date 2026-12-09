# -*- coding: utf-8 -*-
import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from markupsafe import Markup

from odoo import _, api, fields, models

_logger = logging.getLogger(__name__)

# The fulfiller books a parcel the carrier could not deliver with this
# reason. Customer care has to contact the customer, so each such return
# opens one task.
JTL_RETURN_TO_SENDER_REASON = "RecipientCouldNotBeDetermined"

# JTL outbound id, e.g. AKV000EXAMPLE00. Always recognised in return notes.
_JTL_OUTBOUND_ID_PATTERN = r'\bAKV\d{3}[A-Z0-9]{6,14}\b'


def _parse_jtl_datetime(value):
    """JTL ISO-8601 timestamp (``2025-01-01T12:00:00.1234567Z`` or with an
    offset) → naive UTC datetime as Odoo stores it, or None."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    # .NET emits up to 7 fractional digits; Python < 3.11 wants exactly 3 or 6.
    text = re.sub(r'\.(\d+)', lambda m: '.' + m.group(1)[:6].ljust(6, '0'), text, count=1)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


class JTLReturnDataQueue(models.Model):
    _name = 'luumos.jtl.return.data.queue'
    _description = 'JTL Return Data Queue'
    _inherit = ['mail.thread', 'mail.activity.mixin']

    name = fields.Char()
    jtl_instance_id = fields.Many2one('luumos.jtl.connector', string='Instance')
    state = fields.Selection(
        [('draft', 'Draft'), ('partially_completed', 'Partially Completed'),
         ('completed', 'Completed'), ('failed', 'Failed')],
        default='draft', store=True, tracking=True, compute='_compute_state')
    sync_type = fields.Selection(
        [('manual', 'Manual'), ('cron', 'Scheduled')], default='cron')
    jtl_return_queue_line_ids = fields.One2many('luumos.jtl.return.data.queue.line',
                                                'jtl_return_queue_id',
                                                string='Return')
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
            val['name'] = self.env['ir.sequence'].next_by_code('jtl.return.queue.seq')
        return super(JTLReturnDataQueue, self).create(vals)

    @api.depends('jtl_return_queue_line_ids.state')
    def _compute_total_record_count(self):
        """ Method to compute records count in different stages """
        for rec in self:
            queue_lines = rec.jtl_return_queue_line_ids
            rec.total_record_count = len(queue_lines)
            rec.draft_state_count = len(
                queue_lines.filtered(lambda x: x.state == 'draft'))
            rec.done_state_count = len(queue_lines.filtered(lambda x: x.state == 'done'))
            rec.fail_state_count = len(
                queue_lines.filtered(lambda x: x.state == 'failed'))
            rec.cancel_state_count = len(
                queue_lines.filtered(lambda x: x.state == 'cancel'))

    @api.depends('jtl_return_queue_line_ids.state')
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

    @api.depends('jtl_return_queue_line_ids.jtl_log_lines_ids')
    def _compute_jtl_log_lines_ids(self):
        """ Method to assign log lines """
        for rec in self:
            rec.jtl_log_lines_ids = rec.jtl_return_queue_line_ids.jtl_log_lines_ids

    def action_process_queue_manually(self):
        """ Manually process all active queue lines (excluding canceled ones) """
        lines = self.jtl_return_queue_line_ids.filtered(lambda rec: rec.state not in ['done'])
        lines.jtl_process_return_queue_lines(manual=True)

    def action_set_to_complete(self):
        """ Manually set the queue state to 'completed' """
        self.filtered(lambda rec: rec.state != 'draft').write({'state': 'completed'})


# JTL Return Data Queue Line
class JTLReturnDataQueueLine(models.Model):
    _name = 'luumos.jtl.return.data.queue.line'
    _description = 'JTL Return Data Queue Line'
    _rec_name = 'jtl_delivery_id'

    jtl_instance_id = fields.Many2one('luumos.jtl.connector', string='Instance')
    jtl_return_queue_id = fields.Many2one('luumos.jtl.return.data.queue',
                                          string='JTL FFN Return',
                                          ondelete='cascade')
    jtl_sku = fields.Char(string='SKU')
    jtl_return_data = fields.Text(string='Return Data')
    jtl_type = fields.Selection([('import', 'Import'), ('export', 'Export')],
                                string='Type')
    jtl_delivery_id = fields.Many2one('stock.picking', string='Return Order')
    state = fields.Selection([('draft', 'Draft'), ('failed', 'Failed'), ('done', 'Done'),
                              ('cancel', 'Cancelled')], default='draft')
    jtl_log_lines_ids = fields.One2many('luumos.jtl.log.lines', 'jtl_return_data_queue_line_id')

    def _prepare_return_payload(self, picking, delivery, jtl_instance):
        """Prepare payload for JTL return sync based on stock.picking"""
        partner = picking.partner_id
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

        payload = {
            "warehouseId": jtl_instance.jtl_stock_warehouse_id.luumos_jtl_warehouse_id,
            "internalNote": picking.note or "",
            "externalNote": picking.origin or "",
            "merchantReturnNumber": picking.name,
            "customerAddress": {
                "salutation": partner.title and partner.title.name or "",
                "firstname": firstname if firstname else "",
                "lastname": lastname,
                "company": company_name if company_name else "",
                "street": partner.street or "",
                "city": partner.city or "",
                "zip": partner.zip or "",
                "country": partner.country_id.code or "",
                "email": partner.email or "",
                "phone": partner.phone or "",
                "extraLine": partner.street2 or "",
                "extraAddressLine": partner.street2 or "",
                "state": partner.state_id.name or "",
                "mobile": "",
            },
            "items": [],
            "contact": partner.name,
        }

        for move in picking.move_ids:
            delivery_move = delivery.move_ids.filtered(
                lambda m: m.product_id.id == move.product_id.id)[:1]
            payload["items"].append({
                "returnItemId": str(move.id),
                "jfsku": move.product_id.luumos_jtl_external_id,
                "outboundId": delivery.luumos_jtl_outbound_inbound_id,  # from delivery
                "outboundItemId": str(delivery_move.id),
                "quantity": move.product_uom_qty,
            })
        return payload

    @api.model
    def jtl_process_return_queue_lines(self, manual=False):
        if manual:
            queue = self.mapped('jtl_return_queue_id')
            queue_lines = queue.jtl_return_queue_line_ids.filtered(lambda l: l.state in ['draft', 'failed'])
        else:
            queue_lines = self.search([('state', 'in', ['draft', 'failed']),
                ('jtl_return_queue_id.state', 'in', ['draft', 'partially_completed'])
            ], limit=100)
        if not queue_lines:
            return

        log_model = self.env['luumos.jtl.log.lines']
        picking_model_id = self.env.ref('stock.model_stock_picking').id
        failed_logs = self.env['luumos.jtl.log.lines']
        picking_model = self.env['stock.picking']
        for line in queue_lines:
            try:
                picking = line.jtl_delivery_id

                # Auto-reconstruct return_id when the upstream create path (e.g.
                # a sales channel connector's direct-create
                # via env['stock.picking'].create({...})) left it empty. Look up
                # the JTL-synced outgoing picking on the same sale; if exactly one
                # exists, wire it in. Any other count → fall through to the guard
                # below (we never guess between candidates).
                if not picking.return_id:
                    candidates = picking_model.search([
                        ('sale_id', '=', picking.sale_id.id),
                        ('picking_type_id.code', '=', 'outgoing'),
                        ('luumos_jtl_outbound_inbound_id', '!=', False),
                    ]) if picking.sale_id else picking_model
                    if len(candidates) == 1:
                        picking.write({'return_id': candidates.id})
                        log_model.create([{
                            'jtl_instance_id': line.jtl_instance_id.id,
                            'model_id': picking_model_id,
                            'res_id': picking.id,
                            'reference': picking.name,
                            'message': (
                                f'Auto-linked return to delivery {candidates.name} '
                                f'based on sale order {picking.sale_id.name} — '
                                f'original create path did not set return_id.'
                            ),
                            'log_line_type': 'success',
                            'type': line.jtl_type,
                            'jtl_sync_type': 'return',
                            'jtl_return_data_queue_line_id': line.id,
                        }])
                    else:
                        sale_ref = picking.sale_id.name if picking.sale_id else 'n/a'
                        msg = (
                            f'No related delivery order linked to this return {picking.name} '
                            f'— auto-reconstruction from sale {sale_ref} found '
                            f'{len(candidates)} candidate outbounds (need exactly 1).'
                        )
                        line.write({'state': 'failed'})
                        picking.write({'luumos_jtl_sync_process': 'failed'})
                        existing = log_model.search([
                            ('jtl_instance_id', '=', line.jtl_instance_id.id),
                            ('model_id', '=', picking_model_id),
                            ('res_id', '=', picking.id),
                            ('reference', '=', picking.name),
                            ('message', '=', msg),
                            ('log_line_type', '=', 'fail'),
                            ('type', '=', line.jtl_type),
                            ('jtl_sync_type', '=', 'return'),
                            ('jtl_return_data_queue_line_id', '=', line.id),
                        ])
                        if not existing:
                            log = log_model.create([{
                                'jtl_instance_id': line.jtl_instance_id.id,
                                'model_id': picking_model_id,
                                'res_id': picking.id,
                                'reference': picking.name,
                                'message': msg,
                                'log_line_type': 'fail',
                                'type': line.jtl_type,
                                'jtl_sync_type': 'return',
                                'jtl_return_data_queue_line_id': line.id,
                            }])
                            failed_logs |= log
                        continue

                delivery = picking.return_id

                # Guard: linked delivery must itself be JTL-synced. Without an
                # outboundId to reference, JTL rejects with
                # Returns_OutboundForReturnItemNotFound (previously we would POST
                # `"outboundId": false`).
                if not delivery.luumos_jtl_outbound_inbound_id:
                    msg = (
                        f'Missing JTL Outbound ID for the delivery order {delivery.name} '
                        f'— sync that delivery to JTL before retrying this return.'
                    )
                    line.write({'state': 'failed'})
                    picking.write({'luumos_jtl_sync_process': 'failed'})
                    existing = log_model.search([
                        ('jtl_instance_id', '=', line.jtl_instance_id.id),
                        ('model_id', '=', picking_model_id),
                        ('res_id', '=', picking.id),
                        ('reference', '=', picking.name),
                        ('message', '=', msg),
                        ('log_line_type', '=', 'fail'),
                        ('type', '=', line.jtl_type),
                        ('jtl_sync_type', '=', 'return'),
                        ('jtl_return_data_queue_line_id', '=', line.id),
                    ])
                    if not existing:
                        log = log_model.create([{
                            'jtl_instance_id': line.jtl_instance_id.id,
                            'model_id': picking_model_id,
                            'res_id': picking.id,
                            'reference': picking.name,
                            'message': msg,
                            'log_line_type': 'fail',
                            'type': line.jtl_type,
                            'jtl_sync_type': 'return',
                            'jtl_return_data_queue_line_id': line.id,
                        }])
                        failed_logs |= log
                    continue

                # Guard: every product on the return must exist on the linked
                # delivery. A mismatch means the payload's outboundItemId lookup
                # in _prepare_return_payload would silently pick the wrong move
                # (or an empty one), and JTL would reject.
                valid_products = delivery.move_ids.mapped('product_id')
                invalid_moves = picking.move_ids.filtered(lambda m: m.product_id not in valid_products)
                if invalid_moves:
                    msg = f'{delivery.name} - This return contains products not in related delivery order'
                    line.write({'state': 'failed'})
                    picking.write({'luumos_jtl_sync_process': 'failed'})
                    existing = log_model.search([
                        ('jtl_instance_id', '=', line.jtl_instance_id.id),
                        ('model_id', '=', picking_model_id),
                        ('res_id', '=', picking.id),
                        ('reference', '=', picking.name),
                        ('message', '=', msg),
                        ('log_line_type', '=', 'fail'),
                        ('type', '=', line.jtl_type),
                        ('jtl_sync_type', '=', 'return'),
                        ('jtl_return_data_queue_line_id', '=', line.id),
                    ])
                    if not existing:
                        log = log_model.create([{
                            'jtl_instance_id': line.jtl_instance_id.id,
                            'model_id': picking_model_id,
                            'res_id': picking.id,
                            'reference': picking.name,
                            'message': msg,
                            'log_line_type': 'fail',
                            'type': line.jtl_type,
                            'jtl_sync_type': 'return',
                            'jtl_return_data_queue_line_id': line.id,
                        }])
                        failed_logs |= log
                    continue

                # Suspenders guard against leaked enqueues: the export
                # producer cron already filters by
                # jtl_return_operation_types_ids, but a return of another
                # operation type could still land in the queue and be shipped
                # to JTL. Re-check the picking's operation type against the
                # instance's configured return operation types right before
                # POSTing; a leaked enqueue never reaches the wire.
                allowed_types = line.jtl_instance_id.jtl_return_operation_types_ids
                if allowed_types and picking.picking_type_id not in allowed_types:
                    msg = (
                        f'Refusing to POST return for {picking.name}: '
                        f'picking_type_id {picking.picking_type_id.display_name} '
                        f'is not in the configured return operation types '
                        f'({", ".join(allowed_types.mapped("display_name")) or "empty"}). '
                        f'Enqueue leaked past the cron domain filter. '
                        f'If this is a legitimate export, add the operation type '
                        f'to the JTL instance config and retry.'
                    )
                    line.write({'state': 'failed'})
                    picking.write({'luumos_jtl_sync_process': 'failed'})
                    existing = log_model.search([
                        ('jtl_instance_id', '=', line.jtl_instance_id.id),
                        ('model_id', '=', picking_model_id),
                        ('res_id', '=', picking.id),
                        ('reference', '=', picking.name),
                        ('message', '=', msg),
                        ('log_line_type', '=', 'fail'),
                        ('type', '=', line.jtl_type),
                        ('jtl_sync_type', '=', 'return'),
                        ('jtl_return_data_queue_line_id', '=', line.id),
                    ])
                    if not existing:
                        log = log_model.create([{
                            'jtl_instance_id': line.jtl_instance_id.id,
                            'model_id': picking_model_id,
                            'res_id': picking.id,
                            'reference': picking.name,
                            'message': msg,
                            'log_line_type': 'fail',
                            'type': line.jtl_type,
                            'jtl_sync_type': 'return',
                            'jtl_return_data_queue_line_id': line.id,
                        }])
                        failed_logs |= log
                    continue

                payload = self._prepare_return_payload(picking, delivery, line.jtl_instance_id)
                endpoint = "/api/v1/merchant/returns"
                response = line.jtl_instance_id._make_jtl_api_call(endpoint, method="POST", payload=payload)
                if response.status_code == 201:
                    return_id = response.json().get('returnId')
                    picking.write({
                        'luumos_jtl_sync': True,
                        'luumos_jtl_outbound_inbound_id': return_id,
                        'luumos_jtl_last_sync_date': fields.Datetime.now(),
                        'luumos_jtl_sync_process': 'success',
                        'luumos_jtl_initial_sync': fields.Datetime.now(),
                    })
                    line.write({
                        'state': 'done',
                        'jtl_sku': return_id,
                        'jtl_return_data': response.json()
                    })
                else:
                    line.write({'state': 'failed'})
                    picking.write({'luumos_jtl_sync_process': 'failed', })
                    log = log_model.create([{
                        'jtl_instance_id': line.jtl_instance_id.id,
                        'model_id': picking_model_id,
                        'res_id': picking.id,
                        'reference': picking.name,
                        'message': f'JTL Return Sync error {response.status_code}: {response.text}',
                        'log_line_type': 'fail',
                        'type': 'export',
                        'jtl_sync_type': 'return',
                        'jtl_return_data_queue_line_id': line.id,
                    }])
                    failed_logs |= log
            except Exception as e:
                line.write({'state': 'failed'})
                log = log_model.create([{
                    'jtl_instance_id': line.jtl_instance_id.id,
                    'model_id': picking_model_id,
                    'res_id': line.jtl_delivery_id.id if line.jtl_delivery_id else 0,
                    'reference': line.jtl_delivery_id.name,
                    'message': f'Exception during return sync: {str(e)}',
                    'log_line_type': 'fail',
                    'type': line.jtl_type,
                    'jtl_sync_type': 'return',
                    'jtl_return_data_queue_line_id': line.id
                }])
                failed_logs |= log

    @api.model
    def fetch_return_shipping_info(self):
        instance = self.env['luumos.jtl.connector'].search([('active', '=', True)], limit=1)
        picking_model_id = self.env.ref('stock.model_stock_picking').id
        log_model = self.env['luumos.jtl.log.lines']
        failed_logs = self.env['luumos.jtl.log.lines']
        try:
            #   * `picking_type_id` uses `in`: Odoo `=` on a Many2one
            #     expects a single int, list semantics are undefined and the
            #     cron would silently match zero pickings.
            #   * No `luumos_jtl_shipping_status = False` filter. It only
            #     matches never-stamped pickings, so any return that had
            #     Fetch JTL Info clicked (which stamps status on
            #     every non-empty response) would exit the poll and never
            #     get auto-validated. The outer `state not in
            #     ('done','cancel')` gate naturally terminates polling
            #     once button_validate() flips the picking to done.
            #   * Explicit ordering + luumos_jtl_last_sync_date stamped on every
            #     200 response (see below). Avoids head-of-line blocking:
            #     without ordering, Odoo's default (`id desc`) pulled the
            #     same 5 pickings every tick; if those 5 returned a state
            #     other than 'arrived', nothing on them changed, so they
            #     stayed at the top of the sort forever and newer Arrived
            #     returns starved without ever being fetched. Sorting ascending by
            #     luumos_jtl_last_sync_date + stamping on every poll rotates
            #     stuck pickings to the back of the queue.
            #   * limit=50 to drain a backlog reasonably per
            #     5-min tick without hammering the API.
            pickings = self.env['stock.picking'].search([
                ('picking_type_id', 'in', instance.jtl_return_operation_types_ids.ids),
                ('state', 'not in', ['done', 'cancel']), ('luumos_jtl_sync', '=', True),
                ('luumos_jtl_outbound_inbound_id', '!=', False)
            ], limit=50, order='luumos_jtl_last_sync_date asc, id asc')
            for picking in pickings:
                return_id = picking.luumos_jtl_outbound_inbound_id
                endpoint = f'/api/v1/merchant/returns/{return_id}'
                response = instance._make_jtl_api_call(endpoint, method="GET")
                if response.status_code == 401:
                    existing_log = log_model.search([
                        ('jtl_instance_id', '=', instance.id),
                        ('jtl_sync_type', '=', 'return'), ('type', '=', 'import'),
                        ('message', 'ilike', '401 Unauthorized'),
                        ('create_date', '>=', fields.Datetime.subtract(fields.Datetime.now(), hours=5))
                    ], limit=1)
                    if not existing_log:
                        log = log_model.create([{
                            'jtl_instance_id': instance.id,
                            'model_id': picking_model_id,
                            'default_code': return_id,
                            'res_id': picking.id,
                            'reference': picking.name,
                            'message': f'Authentication failed: 401 Unauthorized while fetching return {return_id}',
                            'log_line_type': 'fail',
                            'type': 'import',
                            'jtl_sync_type': 'return',
                        }])
                        failed_logs |= log
                    break
                if response.status_code == 200:
                    data = response.json()
                    return_state = data.get("state")
                    # Stamp luumos_jtl_last_sync_date on EVERY 200
                    # response so the queue rotates. Without this stamp,
                    # non-arrived pickings (state Announced etc.) never
                    # updated their sort key and monopolized the top of
                    # the queue every 5-min tick, starving newer Arrived
                    # ones. See the corresponding order= clause in the
                    # search domain above.
                    picking.luumos_jtl_last_sync_date = fields.Datetime.now()
                    if return_state and return_state.lower() == "arrived":
                        if picking.state not in ["done", "cancel"]:
                            picking.button_validate()
                        picking.luumos_jtl_validation_date = fields.Datetime.now()
                        picking.luumos_jtl_shipping_status = return_state
                else:
                    # Stamp on non-2xx too so a persistently
                    # broken picking (404, 5xx) doesn't stay at the top of
                    # the sort forever and starve everyone else.
                    picking.luumos_jtl_last_sync_date = fields.Datetime.now()
                    error_msg = response.text
                    existing_log = log_model.search([
                        ('jtl_instance_id', '=', instance.id),
                        ('model_id', '=', picking_model_id),
                        ('default_code', '=', return_id),
                        ('type', '=', 'import'),
                        ('jtl_sync_type', '=', 'return'),
                        ('message', '=',
                         f'Return Shipping update failed: {picking.name}: {response.status_code} - {error_msg}'),
                        ('create_date', '>=', fields.Datetime.subtract(fields.Datetime.now(), hours=5))
                    ], limit=1)
                    if not existing_log:
                        log = log_model.create([{
                            'jtl_instance_id': instance.id,
                            'model_id': picking_model_id,
                            'default_code': return_id,
                            'res_id': picking.id,
                            'reference': picking.name,
                            'message': f'Return Shipping update failed: {picking.name}: {response.status_code} - {error_msg}',
                            'log_line_type': 'fail',
                            'type': 'import',
                            'jtl_sync_type': 'return',
                        }])
                        failed_logs |= log
        except Exception as e:
            log = log_model.create([{
                'jtl_instance_id': instance.id,
                'model_id': picking_model_id,
                'message': f'Exception during return shipping update: {str(e)}',
                'log_line_type': 'fail',
                'type': 'import',
                'jtl_sync_type': 'return',
            }])
            failed_logs |= log

        if failed_logs:
            body = "<p>The following return shipping logs failed:</p><table border='1' cellpadding='5' cellspacing='0'><tr><th>Return Order</th><th>Reason</th></tr>"
            for log in failed_logs:
                picking_name = self.env['stock.picking'].browse(log.res_id).name or 'N/A'
                body += f"<tr><td>{picking_name}</td><td>{log.message}</td></tr>"
            body += "</table>"

            recipients = instance.jtl_return_error_alerts_ids.filtered(lambda u: u.email).mapped('email')
            if recipients and self.env['luumos.jtl.alert.config'].is_enabled('return', 'email'):
                self.env['mail.mail'].create([{
                    'subject': 'JTL Return Shipping info: Sync Failures Detected',
                    'body_html': body,
                    'email_to': ','.join(recipients),
                }]).send()

    @api.model
    def _jtl_sequence_ref_pattern(self, sequence):
        """Regex for names a sequence hands out (``WH/OUT/00012``), or None
        when its prefix holds date placeholders or it has no prefix."""
        if not sequence or not sequence.prefix or '%(' in sequence.prefix:
            return None
        return r'\b%s\d{%d,}\b' % (re.escape(sequence.prefix), max(min(sequence.padding or 3, 8), 3))

    @api.model
    def _luumos_jtl_note_ref_patterns(self):
        """Extension point: regexes that find an order or delivery reference
        in the notes of a JTL return that came without an outbound link (the
        fulfiller writes what is on the parcel into the return's notes).

        Default: names of the sale order sequence, names of the instance's
        outbound operation types, and JTL outbound ids. A sales channel adds
        its own order names (``#1234``, for example).
        """
        patterns = []
        sale_seq = self.env['ir.sequence'].sudo().search([('code', '=', 'sale.order')])
        instance = self.env['luumos.jtl.connector'].search([('active', '=', True)], limit=1)
        for sequence in sale_seq | instance.jtl_outbound_operation_types_ids.sequence_id:
            pattern = self._jtl_sequence_ref_pattern(sequence)
            if pattern and pattern not in patterns:
                patterns.append(pattern)
        patterns.append(_JTL_OUTBOUND_ID_PATTERN)
        return patterns

    @api.model
    def _extract_note_refs(self, return_data):
        """Extract candidate order/picking refs from a JTL return's note fields."""
        haystack = ' '.join(filter(None, [
            return_data.get('internalNote'),
            return_data.get('externalNote'),
            return_data.get('contact'),
        ]))
        if not haystack:
            return []
        seen, out = set(), []
        for pattern in self._luumos_jtl_note_ref_patterns():
            for match in re.findall(pattern, haystack):
                if match not in seen:
                    seen.add(match)
                    out.append(match)
        return out

    def _resolve_sale_order_from_note(self, return_data):
        """Resolve a sale.order + outbound picking from a JTL return's note.

        Returns (sale_order, outbound_picking) or (False, False) on no match.
        """
        refs = self._extract_note_refs(return_data)
        if not refs:
            return False, False
        SO = self.env['sale.order']
        P = self.env['stock.picking']
        for ref in refs:
            so = SO.search([('name', '=', ref)], limit=1)
            if so:
                outbound = P.search([
                    ('sale_id', '=', so.id),
                    ('picking_type_id.code', '=', 'outgoing'),
                    ('state', '=', 'done'),
                ], limit=1, order='date_done desc')
                return so, outbound
            pick = P.search([('name', '=', ref)], limit=1)
            if pick and pick.sale_id:
                return pick.sale_id, pick
            pick = P.search([('luumos_jtl_outbound_inbound_id', '=', ref)], limit=1)
            if pick and pick.sale_id:
                return pick.sale_id, pick
        return False, False

    # ------------------------------------------------------------------
    # Helpers shared by the assigned and the note-matched
    # import branches
    # ------------------------------------------------------------------
    @api.model
    def _jtl_return_markers(self, return_data):
        """Both identifiers a JTL return can be stamped with in
        ``stock.picking.luumos_jtl_outbound_inbound_id``: the API ``returnId`` and
        the ``merchantReturnNumber`` (what staff sees in the
        JTL UI and what manual bridges were stamped with)."""
        return [m for m in (return_data.get('returnId'),
                            return_data.get('merchantReturnNumber')) if m]

    def _find_existing_return_picking(self, return_data):
        """Any incoming picking — of the fulfiller's return type or any other
        return type — in ANY state (cancelled included) that carries the
        JTL returnId OR the merchantReturnNumber.

        Matching the returnId only, on the instance's return type only,
        would book manual bridges stamped with the merchant return number a second time
        (e.g. WH/RET/00034), and re-create a picking of another return type
        for the same outbound (e.g. AKV000EXAMPLE00) every tick.
        """
        markers = self._jtl_return_markers(return_data)
        Picking = self.env['stock.picking']
        if not markers:
            return Picking
        hit = Picking.search([
            ('picking_type_code', '=', 'incoming'),
            ('luumos_jtl_outbound_inbound_id', 'in', markers),
        ], limit=1)
        if hit:
            return hit
        # A cross-order arrival is completed on the return that
        # was already announced for the other order, and records its markers
        # there — that picking's luumos_jtl_outbound_inbound_id still has to answer
        # for the announcement, so the absorbed ids live in their own field.
        for marker in markers:
            hit = Picking.search([
                ('picking_type_code', '=', 'incoming'),
                ('luumos_jtl_absorbed_return_ids', 'ilike', ',%s,' % marker),
            ], limit=1)
            if hit:
                return hit
        return Picking

    # ------------------------------------------------------------------
    # Items the fulfiller adds to a return after it was imported
    # ------------------------------------------------------------------
    def _jtl_existing_return_pickings(self, return_data):
        """Every incoming picking carrying this return's markers, stamped or
        absorbed, in any state. One JTL return can sit on several pickings
        (one per delivery the cascade placed it on)."""
        markers = self._jtl_return_markers(return_data)
        Picking = self.env['stock.picking']
        if not markers:
            return Picking
        pickings = Picking.search([
            ('picking_type_code', '=', 'incoming'),
            ('luumos_jtl_outbound_inbound_id', 'in', markers),
        ])
        for marker in markers:
            pickings |= Picking.search([
                ('picking_type_code', '=', 'incoming'),
                ('luumos_jtl_absorbed_return_ids', 'ilike', ',%s,' % marker),
            ])
        return pickings

    def _jtl_uncovered_return_items(self, return_data, pickings):
        """The JTL items (and quantities) no move on ``pickings`` accounts
        for, matched by product. Cancelled moves count as accounted for:
        a cancel is a decision, not a gap."""
        Product = self.env['product.product']
        booked = {}
        for move in pickings.move_ids:
            booked[move.product_id.id] = (
                booked.get(move.product_id.id, 0.0) + move.product_uom_qty)
        missing = []
        for item in return_data.get('items') or []:
            qty = float(item.get('quantity', 0.0) or 0.0)
            product = (Product.search([('luumos_jtl_external_id', '=', item['jfsku'])], limit=1)
                       if item.get('jfsku') else Product)
            if qty <= 0 or not product:
                # An unmapped jfsku was reported by the first import.
                continue
            take = min(qty, booked.get(product.id, 0.0))
            booked[product.id] = booked.get(product.id, 0.0) - take
            if qty - take > 1e-6:
                missing.append(dict(item, quantity=qty - take))
        return missing

    def _jtl_unreturned_qty(self, move):
        """Shipped quantity of a delivery move that no return has claimed
        yet, open returns included — stricter than
        :meth:`_jtl_remaining_return_qty`, so a top-up never doubles a
        return someone is still booking by hand."""
        claimed = sum(
            m.quantity if m.state == 'done' else m.product_uom_qty
            for m in self.env['stock.move'].search([
                ('origin_returned_move_id', '=', move.id),
                ('state', '!=', 'cancel'),
            ]))
        return max((move.quantity or move.product_uom_qty) - claimed, 0.0)

    def _jtl_return_topup_items(self, return_data, existing):
        """Items to book on top of an already imported return, or ``[]``.

        The fulfiller scans the items of one parcel one by one into the same JTL
        return, and the first scan already makes it "Arrived". A sync
        landing between two scans imported the first item only, and every
        later tick skipped the return because its id was stamped
        (e.g. a second item scanned 72 s after the first).

        Only a return JTL changed after we booked it qualifies: a picking
        customer care edited by hand while JTL stayed the same is left
        alone. No ``updatedAt``, no top-up.
        """
        updated = _parse_jtl_datetime(
            (return_data.get('modificationInfo') or {}).get('updatedAt'))
        if not updated:
            return []
        last_booked = max(p.luumos_jtl_initial_sync or p.create_date for p in existing)
        if updated <= last_booked:
            return []
        return self._jtl_uncovered_return_items(return_data, existing)

    def _jtl_topup_return(self, return_data, existing, items, instance, fail):
        """Book ``items`` on the delivery the JTL item names, and only
        there. No cross-order cascade: the parcel was placed when the return
        was first imported, and searching the customer's other orders again
        could land on a newer order of the same shoes.

        Returns ``(created pickings, failed logs)``.
        """
        Product = self.env['product.product']
        Picking = self.env['stock.picking']
        return_id = return_data.get('returnId')
        failed_logs = self.env['luumos.jtl.log.lines']
        claims = {}

        def claimed_on(move):
            return sum(qty for mv, qty, _item
                       in claims.get(move.picking_id, []) if mv == move)

        for item in items:
            qty = float(item.get('quantity', 0.0) or 0.0)
            product = Product.search([('luumos_jtl_external_id', '=', item['jfsku'])], limit=1)
            delivery = (Picking.search(
                [('luumos_jtl_outbound_inbound_id', '=', item['outboundId'])], limit=1)
                if item.get('outboundId') else Picking)
            moves = delivery.move_ids.filtered(
                lambda m: m.product_id == product and m.state == 'done')
            # The outbound item JTL names first: it is our delivery move id.
            moves = moves.sorted(
                lambda m: str(m.id) != str(item.get('outboundItemId') or ''))
            for move in moves:
                take = min(qty, self._jtl_unreturned_qty(move) - claimed_on(move))
                if take <= 0:
                    continue
                claims.setdefault(delivery, []).append((move, take, item))
                qty -= take
                if qty <= 0:
                    break
            if qty > 0:
                message = (
                    f'JTL Return {return_id}: {qty:g} × {product.display_name} '
                    f'was added in JTL after {", ".join(existing.mapped("name"))} '
                    f'was booked, and its own delivery has nothing left to '
                    f'return — check by hand.')
                # Re-fetched every tick while above the watermark: say it once.
                if not self.env['luumos.jtl.log.lines'].search_count(
                        [('message', '=', message)], limit=1):
                    failed_logs |= fail(message, res_id=existing[:1].id,
                                        reference=existing[:1].name)

        created = Picking
        how_suffix = (' — item(s) the fulfiller added to the return after %s was booked'
                      % ', '.join(existing.mapped('name')))
        for delivery, delivery_claims in claims.items():
            picking, logs = self._jtl_create_return_from_delivery(
                delivery, delivery_claims, return_data, instance,
                'from outbound %s%s' % (delivery.name, how_suffix), fail)
            failed_logs |= logs
            created |= picking
        return created, failed_logs

    @api.model
    def _jtl_is_marketplace_order(self, sale_order):
        """See ``sale.order._luumos_jtl_is_marketplace_order``."""
        return bool(sale_order) and sale_order._luumos_jtl_is_marketplace_order()

    def _jtl_schedule_marketplace_activity(self, sale_order, return_data,
                                           lines, return_picking, instance):
        """To-Do on the sale order for customer care when the return belongs
        to an order paid outside Odoo: the refund is done there and the
        customer must be told.
        """
        if not sale_order or not self._jtl_is_marketplace_order(sale_order):
            return False
        user = instance.jtl_return_activity_user_id or self.env.user
        merchant_ref = (return_data.get('merchantReturnNumber')
                        or return_data.get('returnId') or '')
        product_lines = lines.filtered(
            lambda l: l.product_id.type != 'service' and l.product_uom_qty < 0)
        gross = abs(sum(lines.mapped('price_total')))
        items_html = Markup('').join(
            Markup('<li>%s × %s</li>') % (
                ('%g' % abs(line.product_uom_qty)),
                line.product_id.display_name)
            for line in product_lines)
        note = Markup(_(
            '<p>JTL return <b>%(ref)s</b> arrived at the fulfiller for order '
            '<b>%(order)s</b>, which was paid outside Odoo.</p><ul>%(items)s</ul>'
            '<p>Gross amount of the returned lines: <b>%(amount)s %(currency)s</b>. '
            'Return: %(picking)s.</p>'
            '<p>Refund the customer where they paid and let them know.</p>'
        )) % {'ref': merchant_ref, 'order': sale_order.name, 'items': items_html,
              'amount': '%.2f' % gross, 'currency': sale_order.currency_id.name or '',
              'picking': return_picking.name if return_picking else '—'}
        return sale_order.activity_schedule(
            'mail.mail_activity_data_todo',
            summary=_('Return received: refund where the customer paid and '
                      'inform them'),
            note=note,
            user_id=user.id,
        )

    def _jtl_add_negative_lines_for_wizard_picking(self, sale_order, return_picking, reason=None):
        """Mirror the returned quantities as negative sale lines on the SO
        and attach the wizard-created return moves to them.

        The lines are created with ``skip_procurement`` so Odoo does not
        spawn a second return picking (it would, on a confirmed order —
        that is how the note-matcher gets its picking). Re-pointing
        ``stock.move.sale_line_id`` from the positive line to the negative
        one keeps the positive line at delivered = invoiced, and lets the
        negative line show delivered −qty once the return is validated
        (``to_refund`` is what ``_compute_qty_delivered`` keys on). The
        ``origin_returned_move_id`` chain from the wizard stays intact.

        Returns the created sale.order.line recordset (product + adjacent
        service/discount lines), empty when nothing could be mirrored.
        """
        SaleLine = self.env['sale.order.line']
        moves = return_picking.move_ids.filtered(
            lambda m: m.state != 'cancel' and m.product_uom_qty > 0)
        # The wizard chain names the exact line each returned unit shipped
        # on, which tells two lines of the same product apart (a paid one and
        # a free replacement, for example).
        pairs = [
            (move.product_id, move.product_uom_qty,
             move.origin_returned_move_id.sale_line_id[:1])
            for move in moves
        ]
        if not pairs:
            return SaleLine
        lines = sale_order.with_context(
            skip_procurement=True,
        )._jtl_create_return_order_lines(
            pairs, return_picking=return_picking, reason=reason)
        if not lines:
            return SaleLine
        product_lines = lines.filtered(
            lambda l: l.product_id.type != 'service' and l.product_uom_qty < 0)
        # One negative line per move, and the right one: two lines of the
        # same product can get negative lines at different prices, so
        # matching on the product alone would point both moves at the first
        # of them. `luumos_jtl_return_origin_line_id` carries the source line the
        # builder used, so it is the exact key; claimed lines are taken out
        # of the pool so two moves of the same product cannot land on one line.
        unclaimed = product_lines
        for move in moves:
            same_product = unclaimed.filtered(
                lambda l, m=move: l.product_id == m.product_id)
            source_line = move.origin_returned_move_id.sale_line_id[:1]
            line = same_product
            if source_line:
                line = same_product.filtered(
                    lambda l, s=source_line: l.luumos_jtl_return_origin_line_id == s
                ) or same_product
            line = line[:1]
            if line:
                move.write({'sale_line_id': line.id, 'to_refund': True})
                unclaimed -= line
        return lines

    @api.model
    def _jtl_post_import_chatter(self, sale_order, return_picking, return_data,
                                 lines, how):
        """Audit trail on the SO and on the return picking."""
        return_id = return_data.get('returnId')
        merchant_ref = return_data.get('merchantReturnNumber') or 'no merchant number'
        Message = self.env['mail.message']
        messages = [{
            'model': 'stock.picking',
            'res_id': return_picking.id,
            'message_type': 'comment',
            'subtype_id': self.env.ref('mail.mt_note').id,
            'body': Markup(
                'JTL return <b>%s</b> (%s) imported %s → %s.'
            ) % (return_id, merchant_ref, how, return_picking.location_dest_id.display_name),
        }]
        if sale_order:
            messages.append({
                'model': 'sale.order',
                'res_id': sale_order.id,
                'message_type': 'comment',
                'subtype_id': self.env.ref('mail.mt_note').id,
                'body': Markup(
                    'JTL return <b>%s</b> (%s) imported %s: return picking '
                    '<b>%s</b>, %s negative line(s) added. Next: Create '
                    'Invoice → credit note → refund.'
                ) % (return_id, merchant_ref, how, return_picking.name, len(lines)),
            })
        Message.create(messages)

    def _create_return_via_negative_sol(self, sale_order, outbound, return_data, instance):
        """Auto-add negative sale.order.line(s) mirroring the source lines,
        then reroute the spawned return picking to the fulfiller's return type and stamp
        JTL info. Auto-validates when JTL state == 'Arrived'.

        Returns the return stock.picking on success, else False.
        """
        return_id = return_data.get('returnId')
        is_arrived = return_data.get('state') == 'Arrived'
        items = return_data.get('items') or []
        if not items:
            return False

        # Replay dedup, SO-scoped and ilike: catches manual repairs that
        # stamped a marker with decoration (the global exact-match dedup in
        # _find_existing_return_picking runs before we get here).
        markers = self._jtl_return_markers(return_data)
        Picking = self.env['stock.picking']
        for marker in markers:
            hit = Picking.search([
                ('sale_id', '=', sale_order.id),
                ('luumos_jtl_outbound_inbound_id', 'ilike', marker),
            ], limit=1)
            if hit:
                _logger.info(
                    "JTL Return %s already bridged on SO %s (picking %s) — skipping.",
                    return_id, sale_order.name, hit.name,
                )
                return False

        Product = self.env['product.product']
        # When the return names its outbound, price from the line that
        # shipment actually carried — a free `[Replacement]`
        # line and the paid original share the product, so matching on the
        # product alone always picks the paid one. This branch is reached
        # from the note matcher, which may have resolved the order without
        # an outbound at all; there the product search below stands.
        outbound_moves = (
            outbound.move_ids.filtered(
                lambda m: m.state != 'cancel')
            if outbound else self.env['stock.move']
        )
        pairs = []
        for item in items:
            jfsku = item.get('jfsku')
            qty = float(item.get('quantity', 0.0) or 0.0)
            if qty <= 0 or not jfsku:
                continue
            product = Product.search([('luumos_jtl_external_id', '=', jfsku)], limit=1)
            if not product:
                _logger.warning(
                    "JTL Return %s: product jfsku %s not in Odoo",
                    return_id, jfsku,
                )
                continue
            if not sale_order.order_line.filtered(
                    lambda l: l.product_id.id == product.id and l.product_uom_qty > 0):
                _logger.warning(
                    "JTL Return %s: no positive SOL for product %s on SO %s",
                    return_id, product.display_name, sale_order.name,
                )
                continue
            source_line = outbound_moves.filtered(
                lambda m, p=product: m.product_id == p).sale_line_id[:1]
            pairs.append((product, qty, source_line))
        if not pairs:
            return False

        sale_order.invalidate_recordset(['picking_ids'])
        pre_picking_ids = set(sale_order.picking_ids.ids)
        # Mirrors price_unit + discount + tax + adjacent discount line, so
        # the credit note equals what the customer paid, not list. Odoo
        # spawns the return picking from the negative lines.
        reason = next((it.get('reason') for it in items if it.get('reason')), None)
        new_lines = sale_order._jtl_create_return_order_lines(pairs, reason=reason)
        if not new_lines:
            return False

        # Find the auto-spawned return picking.
        sale_order.invalidate_recordset(['picking_ids'])
        new_picks = sale_order.picking_ids.filtered(lambda p: p.id not in pre_picking_ids)
        if not new_picks:
            _logger.warning(
                "JTL Return %s: negative SOL added on SO %s but no return picking spawned",
                return_id, sale_order.name,
            )
            return False
        return_picking = new_picks.sorted('id')[-1]
        new_lines.write({'luumos_jtl_return_picking_id': return_picking.id})

        # Reroute to the JTL return operation regardless of the order's
        # warehouse. Destination: sellable stock when JTL already booked the
        # goods (Arrived), else the return holding location.
        return_pick_type = instance.jtl_return_operation_types_ids[:1]
        if not return_pick_type:
            _logger.error(
                "JTL Return %s: no return picking-type configured on JTL instance",
                return_id,
            )
            return False
        dest_loc_id = instance._jtl_return_destination(is_arrived, return_pick_type).id
        # Keep the customer source: a new operation type recomputes the
        # source from its own default, which receipts usually leave empty.
        src_loc_id = return_picking.location_id.id
        return_picking.write({
            'picking_type_id': return_pick_type.id,
            'location_id': src_loc_id,
            'location_dest_id': dest_loc_id,
            'origin': 'Return of {}'.format(sale_order.name),
            'luumos_jtl_sync': True,
            'luumos_jtl_outbound_inbound_id': return_id,
            'luumos_jtl_initial_sync': fields.Datetime.now(),
            'luumos_jtl_last_sync_date': fields.Datetime.now(),
        })
        return_picking.move_ids.write({'location_id': src_loc_id, 'location_dest_id': dest_loc_id})
        return_picking.move_line_ids.write({'location_id': src_loc_id, 'location_dest_id': dest_loc_id})

        self._jtl_post_import_chatter(
            sale_order, return_picking, return_data, new_lines,
            'via note match (no outbound link on the JTL side)')
        self._jtl_schedule_marketplace_activity(
            sale_order, return_data, new_lines, return_picking, instance)

        if is_arrived:
            return_picking.button_validate()
            return_picking.write({
                'luumos_jtl_shipping_status': 'Arrived',
                'luumos_jtl_sync_process': 'success',
                'luumos_jtl_validation_date': fields.Datetime.now(),
            })
        return return_picking

    @api.model
    def _jtl_next_page_endpoint(self, next_link, base_endpoint):
        """JTL ``nextPageLink`` → endpoint for ``_make_jtl_api_call``
        (same handling as the product/stock pagers)."""
        if not next_link:
            return False
        if next_link.startswith("http"):
            parsed = urlparse(next_link)
            return parsed.path + ("?" + parsed.query if parsed.query else "")
        if next_link.startswith("/api"):
            return next_link
        return f"{base_endpoint}{next_link}"

    # ------------------------------------------------------------------
    # Cross-order return matching
    #
    # JTL derives ``outboundId`` from the delivery slip the fulfiller scans out of
    # the parcel, so it names the *paper* that was in the box, not the
    # *shoe*. A customer with two orders who returns order A's item on
    # order B's slip therefore arrives with an outbound that does not carry
    # the returned jfsku at all, and a naive importer would drop the
    # whole arrival: no return picking, no negative SOL, no refund, while an
    # already-announced return sat Ready forever with the goods in the
    # warehouse.
    #
    # The wrong slip still belongs to the customer's OWN other order, so the
    # outbound identifies the right customer even when it names the wrong
    # order. That is what lets the cascade work with no extra field from
    # JTL: identity comes from our own data, keyed on
    # ``commercial_partner_id``.
    # ------------------------------------------------------------------

    @api.model
    def _jtl_remaining_return_qty(self, move):
        """How much of a done delivery move is still returnable: the shipped
        quantity minus everything a validated return already took back."""
        already = sum(self.env['stock.move'].search([
            ('origin_returned_move_id', '=', move.id),
            ('state', '=', 'done'),
        ]).mapped('quantity'))
        return max((move.quantity or move.product_uom_qty) - already, 0.0)

    @api.model
    def _jtl_commercial_partner_of(self, picking):
        """The commercial entity behind a picking's sale order. A sales channel
        may spawn a separate ``res.partner`` per order, but two orders of one customer
        share a parent — so this, not ``partner_id``, is the join key."""
        partner = picking.sale_id.partner_id
        return partner.commercial_partner_id or partner

    def _jtl_find_open_announced_returns(self, product, commercial_partner,
                                         exclude_picking_ids=()):
        """Cascade step 2: return pickings of this commercial entity that
        already expect ``product`` and are still waiting for the goods.

        These are the announcements (return app RMA → negative SOL → return
        picking) that an arrival should complete rather than duplicate.
        """
        Picking = self.env['stock.picking']
        if not product or not commercial_partner:
            return Picking
        candidates = Picking.search([
            ('picking_type_code', '=', 'incoming'),
            ('state', 'in', ('confirmed', 'waiting', 'assigned')),
            ('sale_id', '!=', False),
            ('sale_id.partner_id.commercial_partner_id', '=', commercial_partner.id),
            ('move_ids.product_id', '=', product.id),
        ])
        return candidates.filtered(lambda p: p.id not in exclude_picking_ids)

    def _jtl_find_foreign_delivery_moves(self, product, commercial_partner,
                                         exclude_picking_ids=()):
        """Cascade step 3: done delivery moves of ``product`` for this
        commercial entity that no validated return has taken back yet."""
        Move = self.env['stock.move']
        if not product or not commercial_partner:
            return Move
        moves = Move.search([
            ('product_id', '=', product.id),
            ('state', '=', 'done'),
            ('picking_id.picking_type_code', '=', 'outgoing'),
            ('picking_id.sale_id', '!=', False),
            ('picking_id.sale_id.partner_id.commercial_partner_id', '=',
             commercial_partner.id),
        ], order='date desc')
        return moves.filtered(
            lambda m: m.picking_id.id not in exclude_picking_ids
            and self._jtl_remaining_return_qty(m) > 0)

    def _jtl_resolve_return_items(self, return_data):
        """Place every returned item on the delivery move or the open
        announced return it belongs to.

        ``outboundId`` sits on ``ReturnItem`` in the JTL schema, so it is
        read per item here — the pre-17077 code took the first item's value
        and applied it to every item of the return.

        Returns ``(claims, attachments, problems, covered, own_picking_ids)``:

        * ``claims`` — ``{delivery picking: [(move, qty, item), …]}``, the
          moves to build return picking(s) from
        * ``attachments`` — ``[(announced return picking, product, qty), …]``
          to complete instead of creating anything
        * ``problems`` — one human-readable reason per item that could not be
          placed: nothing found, or two equally good candidates. Ambiguity is
          reported, never guessed: two identical jfskus on two orders of one
          customer cannot be told apart, because JTL carries no per-unit
          identifier (barcode/merchantSku/jfsku only).
        * ``covered`` — items a validated return already took back
        * ``own_picking_ids`` — the deliveries the slips actually named, so
          the caller can tell a cross-order match from an ordinary one
        """
        Product = self.env['product.product']
        Picking = self.env['stock.picking']
        claims, attachments, problems, covered = {}, [], [], []
        delivery_cache = {}
        own_picking_ids = set()
        commercial_partner = self.env['res.partner']
        items = return_data.get('items') or []

        def delivery_for(outbound_id):
            if outbound_id not in delivery_cache:
                delivery_cache[outbound_id] = Picking.search(
                    [('luumos_jtl_outbound_inbound_id', '=', outbound_id)], limit=1)
            return delivery_cache[outbound_id]

        def claimed_on(move):
            return sum(qty for mv, qty, _item
                       in claims.get(move.picking_id, []) if mv == move)

        # Pass 1 — the slip(s). Even a wrong slip is one of this customer's
        # own orders, so this is what gives us the customer to search.
        for item in items:
            outbound_id = item.get('outboundId')
            if not outbound_id:
                continue
            delivery = delivery_for(outbound_id)
            if delivery:
                own_picking_ids.add(delivery.id)
                if not commercial_partner:
                    commercial_partner = self._jtl_commercial_partner_of(delivery)

        # Pass 2 — place each item through the cascade.
        for item in items:
            jfsku = item.get('jfsku')
            qty = float(item.get('quantity', 0.0) or 0.0)
            if not jfsku or qty <= 0:
                continue
            product = Product.search([('luumos_jtl_external_id', '=', jfsku)], limit=1)
            if not product:
                problems.append('jfsku %s is not mapped to an Odoo product'
                                % jfsku)
                continue
            label = '%g × %s' % (qty, product.display_name)
            outbound_id = item.get('outboundId')
            delivery = delivery_for(outbound_id) if outbound_id else Picking

            # Step 1 — the outbound printed on the slip. The common case:
            # right slip, right shoe, nothing else to do.
            covered_here = False
            for move in delivery.move_ids:
                if move.product_id != product:
                    continue
                remaining = self._jtl_remaining_return_qty(move) - claimed_on(move)
                if remaining <= 0:
                    covered.append('%s on %s' % (label, delivery.name))
                    covered_here = True
                    continue
                take = min(qty, remaining)
                claims.setdefault(delivery, []).append((move, take, item))
                qty -= take
                if qty <= 0:
                    break
            if qty <= 0:
                continue

            # Step 2 — another order of the same customer already announced a
            # return of this product. Complete that one; its negative sale
            # line exists already, so validation is all that is missing.
            announced = self._jtl_find_open_announced_returns(
                product, commercial_partner,
                exclude_picking_ids=own_picking_ids)
            if len(announced) > 1:
                problems.append(
                    '%s matches %d open announced returns of the same '
                    'customer (%s) — refusing to guess'
                    % (label, len(announced), ', '.join(announced.mapped('name'))))
                continue
            if announced:
                attachments.append((announced, product, qty))
                continue

            # Step 3 — this customer was delivered the product on another
            # order and nothing has returned it yet.
            foreign = self._jtl_find_foreign_delivery_moves(
                product, commercial_partner,
                exclude_picking_ids=own_picking_ids)
            foreign_pickings = foreign.mapped('picking_id')
            if len(foreign_pickings) > 1:
                problems.append(
                    '%s matches deliveries of %d different orders of the same '
                    'customer (%s) — refusing to guess'
                    % (label, len(foreign_pickings),
                       ', '.join(foreign_pickings.mapped('name'))))
                continue
            for move in foreign:
                remaining = self._jtl_remaining_return_qty(move) - claimed_on(move)
                take = min(qty, remaining)
                if take <= 0:
                    continue
                claims.setdefault(move.picking_id, []).append((move, take, item))
                qty -= take
                if qty <= 0:
                    break
            if qty <= 0:
                continue

            # Step 4 — nothing left to place it on. Report, never guess.
            if covered_here:
                # A validated return already took this one back and no other
                # order of the customer has an open claim on it. Already
                # handled, not a problem to report.
                continue
            if not commercial_partner:
                problems.append(
                    '%g × %s — outbound %s is unknown in Odoo, so there is no '
                    'customer to search'
                    % (qty, product.display_name, outbound_id or '—'))
            else:
                problems.append(
                    '%g × %s was not delivered to %s on any order, and no open '
                    'announced return of theirs expects it'
                    % (qty, product.display_name, commercial_partner.display_name))
        return claims, attachments, problems, covered, own_picking_ids

    @api.model
    def _jtl_arrived_dest_location(self):
        """Where JTL books goods it has already received: the instance's
        "Returns Arrived In" location, else its stock location. False when
        neither is set, so the picking keeps the destination it was created
        with."""
        instance = self.env['luumos.jtl.connector'].search([('active', '=', True)], limit=1)
        return instance._jtl_return_destination(True).id or False

    @api.model
    def _jtl_merge_absorbed_markers(self, current, markers):
        """Comma-delimited marker list for ``luumos_jtl_absorbed_return_ids``, kept
        with leading and trailing commas so an ``ilike ',<marker>,'`` search
        cannot prefix-match a longer id."""
        existing = [m for m in (current or '').split(',') if m]
        for marker in markers:
            if marker not in existing:
                existing.append(marker)
        return ',%s,' % ','.join(existing) if existing else False

    def _jtl_attach_to_announced_return(self, announced, product, qty,
                                        return_data, instance, fail):
        """Cascade step 2 action: complete an already-announced return of
        another order of the same customer.

        Nothing is created — the negative sale line is already on that order,
        so validating the picking is what turns it into a creditable return.
        The arriving ``returnId`` is recorded in ``luumos_jtl_absorbed_return_ids``
        (not in ``luumos_jtl_outbound_inbound_id``, which still has to answer for
        the announcement) so the next sync tick dedups it.

        Returns ``(picking, failed_logs)``.
        """
        failed_logs = self.env['luumos.jtl.log.lines']
        return_id = return_data.get('returnId')
        merchant_ref = return_data.get('merchantReturnNumber') or 'no merchant number'
        is_arrived = return_data.get('state') == 'Arrived'
        move = announced.move_ids.filtered(
            lambda m: m.product_id == product
            and m.state not in ('done', 'cancel'))[:1]
        if not move:
            failed_logs |= fail(
                f'JTL Return {return_id}: announced return {announced.name} has '
                f'no open move for {product.display_name} to receive.',
                res_id=announced.id, reference=announced.name,
            )
            return self.env['stock.picking'], failed_logs

        announced.write({
            'luumos_jtl_absorbed_return_ids': self._jtl_merge_absorbed_markers(
                announced.luumos_jtl_absorbed_return_ids,
                self._jtl_return_markers(return_data)),
            'luumos_jtl_sync': True,
            'luumos_jtl_last_sync_date': fields.Datetime.now(),
        })
        self.env['mail.message'].create([{
            'model': 'stock.picking',
            'res_id': announced.id,
            'message_type': 'comment',
            'subtype_id': self.env.ref('mail.mt_note').id,
            'body': Markup(
                'JTL return <b>%s</b> (%s) arrived at the fulfiller carrying the '
                'delivery slip of another order of the same customer. The '
                'goods belong to this already-announced return, so it is '
                'completed here instead of booking a second one.'
            ) % (return_id, merchant_ref),
        }, {
            'model': 'sale.order',
            'res_id': announced.sale_id.id,
            'message_type': 'comment',
            'subtype_id': self.env.ref('mail.mt_note').id,
            'body': Markup(
                'JTL return <b>%s</b> (%s) matched to the announced return '
                '<b>%s</b> of this order: the parcel carried another order\'s '
                'delivery slip (%g × %s). Next: Create Invoice → credit note '
                '→ refund.'
            ) % (return_id, merchant_ref, announced.name, qty,
                 product.display_name),
        }] if announced.sale_id else [{
            'model': 'stock.picking',
            'res_id': announced.id,
            'message_type': 'comment',
            'subtype_id': self.env.ref('mail.mt_note').id,
            'body': Markup(
                'JTL return <b>%s</b> (%s) matched to this announced return; '
                'the parcel carried another order\'s delivery slip.'
            ) % (return_id, merchant_ref),
        }])

        if not is_arrived:
            _logger.info(
                "JTL Return %s matched to announced return %s (not yet Arrived "
                "— left Ready).", return_id, announced.name,
            )
            return announced, failed_logs

        # JTL has the goods: book them into the fulfiller's stock location, where they are.
        # The MOVE is what carries the destination — a picking's header
        # locations are read-only once it leaves draft — and it is set before
        # the quantity so move lines Odoo creates inherit it.
        take = min(qty, move.product_uom_qty)
        dest_loc_id = self._jtl_arrived_dest_location()
        if dest_loc_id:
            move.location_dest_id = dest_loc_id
            for ml in move.move_line_ids:
                ml.location_dest_id = dest_loc_id
        move.quantity = take
        result = announced.button_validate()
        if isinstance(result, dict) and result.get('res_model'):
            failed_logs |= fail(
                f'JTL Return {return_id}: validating announced return '
                f'{announced.name} opened the {result.get("res_model")} wizard '
                f'— left for customer care to confirm by hand.',
                res_id=announced.id, reference=announced.name,
            )
            return announced, failed_logs
        announced.write({
            'luumos_jtl_shipping_status': 'Arrived',
            'luumos_jtl_sync_process': 'success',
            'luumos_jtl_validation_date': fields.Datetime.now(),
        })
        _logger.info(
            "JTL Return %s completed the announced return %s (cross-order "
            "slip, %g × %s).",
            return_id, announced.name, take, product.display_name,
        )
        return announced, failed_logs

    def _jtl_return_picking_for_claims(self, delivery_order, claims):
        """Return picking of ``delivery_order`` for the claimed moves only,
        each with the claimed quantity, refunded on the order, confirmed."""
        claimed = {}
        for move, qty, _item in claims:
            claimed[move.id] = claimed.get(move.id, 0.0) + qty
        return_picking = delivery_order.sudo()._create_return()
        for return_move in return_picking.move_ids:
            qty = claimed.get(return_move.origin_returned_move_id.id)
            if qty:
                return_move.write({'product_uom_qty': qty, 'to_refund': True})
            else:
                return_move.unlink()
        return_picking.action_confirm()
        return_picking.action_assign()
        return return_picking

    def _jtl_create_return_from_delivery(self, delivery_order, claims,
                                         return_data, instance, how, fail):
        """One return picking out of one delivery and the moves the cascade
        claimed on it: wizard → return picking → negative sale line(s) →
        chatter, validated when JTL already booked the arrival.

        Returns ``(return_picking, failed_logs)``.
        """
        picking_model = self.env['stock.picking']
        failed_logs = self.env['luumos.jtl.log.lines']
        return_id = return_data.get('returnId')

        return_picking = self._jtl_return_picking_for_claims(delivery_order, claims)

        picking_vals = {
            'luumos_jtl_outbound_inbound_id': return_id,
            'origin': 'Return of ' + delivery_order.name,
            'luumos_jtl_sync': True,
            'luumos_jtl_initial_sync': fields.Datetime.now(),
            'luumos_jtl_last_sync_date': fields.Datetime.now(),
        }
        first_reason = (claims[0][2] or {}).get('reason', '') if claims else ''
        return_picking.write(picking_vals)

        # The negative sale line — the return picking alone is
        # unfinished (no credit note, no refund possible).
        sale_order = delivery_order.sale_id
        new_lines = self.env['sale.order.line']
        if sale_order:
            new_lines = self._jtl_add_negative_lines_for_wizard_picking(
                sale_order, return_picking, reason=first_reason or None)
            if not new_lines:
                failed_logs |= fail(
                    f'JTL Return {return_id}: return picking {return_picking.name} '
                    f'created but no negative sale line could be added on '
                    f'{sale_order.name} (no positive line for the returned product).',
                    res_id=return_picking.id, reference=return_picking.name,
                )
            self._jtl_post_import_chatter(
                sale_order, return_picking, return_data, new_lines, how)
            self._jtl_schedule_marketplace_activity(
                sale_order, return_data, new_lines, return_picking, instance)
        else:
            self._jtl_post_import_chatter(
                False, return_picking, return_data, new_lines,
                '%s (no sale order)' % how)

        if return_data.get("state") == "Arrived":
            return_picking.button_validate()
            return_picking.write({
                'luumos_jtl_shipping_status': 'Arrived',
                'luumos_jtl_sync_process': 'success',
                'luumos_jtl_validation_date': fields.Datetime.now(),
            })
        _logger.info(
            "JTL Return %s imported from outbound %s → picking %s "
            "(%s negative line(s))",
            return_id, delivery_order.name, return_picking.name, len(new_lines),
        )
        return return_picking, failed_logs

    def _import_jtl_return(self, return_data, instance):
        """Import ONE JTL return, then make sure a booked return that still
        owes its customer a credit note has someone looking at it.
        """
        status, failed_logs = self._import_jtl_return_inner(return_data, instance)
        self._jtl_flag_outstanding_credit_notes(return_data, instance)
        self._jtl_flag_return_to_sender(return_data)
        return status, failed_logs

    # ------------------------------------------------------------------
    # A parcel JTL books as "Return to sender" (the carrier could not
    # deliver it) opens one task, whatever the import made of it.
    # ------------------------------------------------------------------
    def _jtl_return_to_sender_config(self):
        """(project, stage, tag) from the settings. Without a stage the
        project's first open stage is used. No project set: no task.
        """
        params = self.env['ir.config_parameter'].sudo()
        Project = self.env['project.project'].sudo()
        Stage = self.env['project.task.type'].sudo()

        def _id(key):
            raw = (params.get_str(key) or '').strip()
            return int(raw) if raw.isdigit() else 0

        project = Project.browse(_id('jtl_ffn_connector_by_luumos.rts_project_id')).exists()
        if not project:
            return project, Stage, self.env['project.tags']
        stage = Stage.browse(_id('jtl_ffn_connector_by_luumos.rts_stage_id')).exists()
        if stage and project not in stage.project_ids:
            stage = Stage
        if not stage:
            stage = Stage.search([('project_ids', '=', project.id),
                                  ('fold', '=', False)],
                                 order='sequence asc, id asc', limit=1)
        tag = self.env.ref('jtl_ffn_connector_by_luumos.tag_return_to_sender',
                           raise_if_not_found=False) or self.env['project.tags']
        return project, stage, tag

    def _luumos_jtl_return_to_sender_task_vals(self, sale, return_data):
        """Extension point: extra values for the Return to sender task
        (``sale`` may be empty). Default: none."""
        return {}

    def _jtl_return_to_sender_users(self):
        raw = (self.env['ir.config_parameter'].sudo().get_str(
            'jtl_ffn_connector_by_luumos.rts_user_ids') or '').strip()
        return self.env['res.users'].sudo().browse(
            [int(x) for x in raw.split(',') if x.strip().isdigit()]).exists()

    def _jtl_flag_return_to_sender(self, return_data):
        """One task per JTL return with a Return to sender item. Runs after
        every import and replay; the JTL return id on the task keeps it to
        one. Never raises: the task is a hand-off, not part of the booking.
        """
        items = [item for item in return_data.get('items') or []
                 if item.get('reason') == JTL_RETURN_TO_SENDER_REASON]
        return_id = return_data.get('returnId')
        if not items or not return_id:
            return self.env['project.task']
        try:
            with self.env.cr.savepoint():
                return self._jtl_open_return_to_sender_task(return_data, items)
        except Exception:  # noqa: BLE001 — a hand-off must not undo a booking
            _logger.exception(
                "JTL Return %s: could not open the Return to sender task",
                return_id)
            return self.env['project.task']

    def _jtl_open_return_to_sender_task(self, return_data, items):
        Task = self.env['project.task'].sudo()
        return_id = return_data['returnId']
        existing = Task.with_context(active_test=False).search(
            [('luumos_jtl_return_id', '=', return_id)], limit=1)
        if existing:
            return existing
        project, stage, tag = self._jtl_return_to_sender_config()
        if not project:
            _logger.info(
                "JTL Return %s is a Return to sender, but no project is set "
                "for these tasks in the JTL settings: no task was opened.",
                return_id)
            return Task

        markers = self._jtl_return_markers(return_data)
        pickings = self.env['stock.picking'].search([
            ('picking_type_code', '=', 'incoming'),
            ('luumos_jtl_outbound_inbound_id', 'in', markers),
        ])
        sale = self.env['sale.order']
        for picking in pickings:
            sale = picking._jtl_return_sale_order()
            if sale:
                break
        if not sale:
            outbound_ids = [item['outboundId'] for item in items
                            if item.get('outboundId')]
            if outbound_ids:
                sale = self.env['stock.picking'].search([
                    ('luumos_jtl_outbound_inbound_id', 'in', outbound_ids),
                    ('picking_type_code', '=', 'outgoing'),
                ], limit=1).sale_id

        vals = {
            'name': 'Return to sender: %s' % (sale.name or return_id),
            'project_id': project.id,
            'luumos_jtl_return_id': return_id,
            'description': self._jtl_return_to_sender_description(
                return_data, items, pickings, sale),
            'partner_id': sale.partner_id.id or False,
        }
        if stage:
            vals['stage_id'] = stage.id
        if tag:
            vals['tag_ids'] = [(4, tag.id)]
        users = self._jtl_return_to_sender_users()
        if users:
            vals['user_ids'] = [(6, 0, users.ids)]
        vals.update(self._luumos_jtl_return_to_sender_task_vals(sale, return_data) or {})
        task = Task.create(vals)
        if 'sale_line_id' in task._fields and task.sale_line_id:
            # sale_timesheet guesses a billable line for any task with a
            # customer; a returned parcel is not billable work.
            task.sale_line_id = False
        return task

    def _jtl_return_to_sender_description(self, return_data, items, pickings, sale):
        Product = self.env['product.product']
        item_rows = Markup('').join(
            Markup('<li>%s × %s%s</li>') % (
                '%g' % (item.get('quantity') or 0),
                Product.search([('luumos_jtl_external_id', '=', item.get('jfsku'))],
                               limit=1).display_name or item.get('jfsku') or '',
                (' — %s' % item['reasonNote']) if item.get('reasonNote') else '',
            ) for item in items)
        partner = sale.partner_id
        rows = [
            ('JTL return', return_data.get('returnId') or ''),
            ('JTL return number', return_data.get('merchantReturnNumber') or ''),
            ('Return picking', ', '.join(pickings.mapped('name'))),
            ('Sales order', sale.name or ''),
            ('Customer', partner.display_name or ''),
            ('Email', partner.email or ''),
            ('Phone', partner.phone or ''),
            ('JTL note', ' / '.join(n for n in (
                return_data.get('internalNote'),
                return_data.get('externalNote'),
                return_data.get('contact')) if n)),
        ]
        table = Markup('').join(
            Markup('<tr><td><b>%s</b></td><td>%s</td></tr>') % (label, value)
            for label, value in rows if value)
        return Markup(
            '<p>The fulfiller booked this parcel as <b>Return to sender</b>: the '
            'carrier could not deliver it.</p>'
            '<table>%s</table>'
            '<p>Items:</p><ul>%s</ul>'
            '<p>Please contact the customer about a new delivery or a '
            'refund, and close this task once it is settled.</p>'
        ) % (table, item_rows)

    # ------------------------------------------------------------------
    # One return picking per return, and nobody left waiting
    # for a credit note.
    #
    # If another return app had already booked a return picking (Ready) for
    # the items when JTL received them, an importer that only recognises its
    # own markers would build a second return from the delivery, find
    # nothing left to negate ("0 negative line(s) added"), and no credit
    # note would follow.
    # ------------------------------------------------------------------
    JTL_CREDIT_NOTE_TODO_SUMMARY = 'JTL return booked: create the credit note'

    def _jtl_own_open_returns(self, sale_order):
        """Open return pickings of `sale_order` that no JTL return owns yet:
        what another return app, the Create Return wizard or a person announced."""
        return self.env['stock.picking'].search([
            ('sale_id', '=', sale_order.id),
            ('picking_type_code', '=', 'incoming'),
            ('state', 'in', ('confirmed', 'waiting', 'assigned')),
            ('luumos_jtl_outbound_inbound_id', '=', False),
        ], order='id')

    def _jtl_adopt_own_open_returns(self, return_data, instance, fail):
        """Hand the parcel to a return its own order already announced.

        A candidate is adopted only when this JTL return covers every open
        move of it — product and quantity. A partial match is left alone:
        validating it would book goods that have not arrived, and the
        normal cascade still places the items.

        Returns ``(adopted pickings, return_data without the adopted
        quantities, failed logs)``.
        """
        Picking = self.env['stock.picking']
        Product = self.env['product.product']
        failed_logs = self.env['luumos.jtl.log.lines']
        items = return_data.get('items') or []
        remaining = [float(item.get('quantity', 0.0) or 0.0) for item in items]
        products = [
            Product.search([('luumos_jtl_external_id', '=', item['jfsku'])], limit=1)
            if item.get('jfsku') else Product
            for item in items
        ]
        items_by_order = {}
        for idx, item in enumerate(items):
            outbound_id = item.get('outboundId')
            if not outbound_id or not products[idx] or remaining[idx] <= 0:
                continue
            delivery = Picking.search(
                [('luumos_jtl_outbound_inbound_id', '=', outbound_id)], limit=1)
            if delivery.sale_id:
                items_by_order.setdefault(delivery.sale_id, []).append(idx)

        adopted = Picking
        for sale_order, idxs in items_by_order.items():
            for candidate in self._jtl_own_open_returns(sale_order):
                moves = candidate.move_ids.filtered(
                    lambda m: m.state not in ('done', 'cancel'))
                if not moves:
                    continue
                needed = {}
                for move in moves:
                    needed[move.product_id.id] = (
                        needed.get(move.product_id.id, 0.0) + move.product_uom_qty)
                available = {}
                for idx in idxs:
                    available[products[idx].id] = (
                        available.get(products[idx].id, 0.0) + remaining[idx])
                if any(available.get(pid, 0.0) + 1e-6 < qty
                       for pid, qty in needed.items()):
                    continue
                # One savepoint per candidate: a validation hook that raises
                # must not leave the picking stamped as JTL's but unvalidated
                # — stamped, it is no longer a candidate on the replay.
                candidate_name = candidate.name
                try:
                    with self.env.cr.savepoint():
                        logs = self._jtl_adopt_open_return(
                            candidate, return_data, instance, fail)
                except Exception as exc:
                    _logger.exception(
                        "JTL return %s: adopting %s failed",
                        return_data.get('returnId'), candidate_name)
                    failed_logs |= fail(
                        f"JTL Return {return_data.get('returnId')}: could not "
                        f"book it on the open return {candidate_name} ({exc}).",
                        res_id=candidate.id, reference=candidate_name,
                    )
                    continue
                failed_logs |= logs
                for pid, qty in needed.items():
                    for idx in idxs:
                        if qty <= 0:
                            break
                        if products[idx].id != pid:
                            continue
                        take = min(qty, remaining[idx])
                        remaining[idx] -= take
                        qty -= take
                adopted |= candidate

        rest = dict(return_data, items=[
            dict(item, quantity=remaining[idx])
            for idx, item in enumerate(items)
            if remaining[idx] > 1e-6
        ])
        return adopted, rest, failed_logs

    def _jtl_adopt_open_return(self, picking, return_data, instance, fail):
        """Make an announced return the JTL return: the fulfiller's return type, the
        JTL markers, and validated when JTL already booked the arrival. Its
        own validation hook (return app or JTL) then raises the credit note,
        exactly as if it had been received by hand.

        Returns failed log lines.
        """
        failed_logs = self.env['luumos.jtl.log.lines']
        return_id = return_data.get('returnId')
        merchant_ref = return_data.get('merchantReturnNumber') or 'no merchant number'
        is_arrived = return_data.get('state') == 'Arrived'
        old_name = picking.name
        now = fields.Datetime.now()
        vals = {
            'luumos_jtl_outbound_inbound_id': return_id,
            'luumos_jtl_sync': True,
            'luumos_jtl_initial_sync': now,
            'luumos_jtl_last_sync_date': now,
        }
        return_types = instance.jtl_return_operation_types_ids
        if return_types and picking.picking_type_id not in return_types:
            # `stock.picking.write` renames the picking and resets both
            # locations to the new type's defaults on the picking and moves.
            vals['picking_type_id'] = return_types[:1].id
        picking.write(vals)
        if 'picking_type_id' in vals:
            open_moves = picking.move_ids.filtered(
                lambda m: m.state not in ('done', 'cancel'))
            open_moves.write({'picking_type_id': vals['picking_type_id']})
            # The moves take the new type's destination from the picking
            # write, their reserved move lines do not: realign them, or the
            # goods would be booked into the old warehouse on validation.
            for move in open_moves:
                move.move_line_ids.filtered(
                    lambda ml: ml.location_dest_id != move.location_dest_id
                ).write({'location_dest_id': move.location_dest_id.id})
        dest_loc_id = self._jtl_arrived_dest_location() if is_arrived else False
        if dest_loc_id:
            open_moves = picking.move_ids.filtered(
                lambda m: m.state not in ('done', 'cancel'))
            open_moves.write({'location_dest_id': dest_loc_id})
            open_moves.move_line_ids.write({'location_dest_id': dest_loc_id})

        renamed = '' if picking.name == old_name else ' (was %s)' % old_name
        messages = [{
            'model': 'stock.picking',
            'res_id': picking.id,
            'message_type': 'comment',
            'subtype_id': self.env.ref('mail.mt_note').id,
            'body': Markup(
                'JTL return <b>%s</b> (%s) received this announced return%s. '
                'No second return picking was created.'
            ) % (return_id, merchant_ref, renamed),
        }]
        if picking.sale_id:
            messages.append({
                'model': 'sale.order',
                'res_id': picking.sale_id.id,
                'message_type': 'comment',
                'subtype_id': self.env.ref('mail.mt_note').id,
                'body': Markup(
                    'JTL return <b>%s</b> (%s) matched the open return '
                    '<b>%s</b>%s of this order — booked on it.'
                ) % (return_id, merchant_ref, picking.name, renamed),
            })
        self.env['mail.message'].create(messages)

        if not is_arrived:
            return failed_logs
        result = picking.button_validate()
        if isinstance(result, dict) and result.get('res_model'):
            failed_logs |= fail(
                f'JTL Return {return_id}: validating {picking.name} opened the '
                f'{result.get("res_model")} wizard — left for customer care.',
                res_id=picking.id, reference=picking.name,
            )
            return failed_logs
        picking.write({
            'luumos_jtl_shipping_status': 'Arrived',
            'luumos_jtl_sync_process': 'success',
            'luumos_jtl_validation_date': fields.Datetime.now(),
        })
        return failed_logs

    def _jtl_flag_outstanding_credit_notes(self, return_data, instance):
        """One To-Do on the sale order while a booked JTL return still
        has no credit note. Runs after every import AND every replay, so a
        return that was booked but never credited is caught on the next
        sync. Never raises: this is a reminder, not part of the booking.
        """
        markers = self._jtl_return_markers(return_data)
        if not markers:
            return
        try:
            with self.env.cr.savepoint():
                Picking = self.env['stock.picking']
                pickings = Picking.search([
                    ('picking_type_code', '=', 'incoming'),
                    ('state', '=', 'done'),
                    ('luumos_jtl_outbound_inbound_id', 'in', markers),
                ])
                for marker in markers:
                    pickings |= Picking.search([
                        ('picking_type_code', '=', 'incoming'),
                        ('state', '=', 'done'),
                        ('luumos_jtl_absorbed_return_ids', 'ilike', ',%s,' % marker),
                    ])
                for picking in pickings:
                    self._jtl_schedule_credit_note_todo(picking, instance)
        except Exception:  # noqa: BLE001 — a reminder must not undo a booking
            _logger.exception(
                "JTL Return %s: credit-note reminder failed", markers[0])

    def _jtl_schedule_credit_note_todo(self, picking, instance):
        sale = picking._jtl_return_sale_order()
        if not sale:
            return False
        # Never invoiced in Odoo (billed by a marketplace, say): no credit
        # note is owed.
        if not sale.invoice_ids.filtered(
                lambda m: m.move_type == 'out_invoice' and m.state == 'posted'):
            return False
        open_lines = sale.order_line.filtered(
            lambda l: l.product_uom_qty < 0 and l.qty_to_invoice != 0)
        if not open_lines:
            return False
        summary = self.JTL_CREDIT_NOTE_TODO_SUMMARY
        if sale.activity_ids.filtered(lambda a: a.summary == summary):
            return False
        product_lines = open_lines.filtered(lambda l: l.product_id.type != 'service')
        items_html = Markup('').join(
            Markup('<li>%s × %s</li>') % (
                '%g' % abs(line.product_uom_qty), line.product_id.display_name)
            for line in product_lines)
        note = Markup(_(
            '<p>Return <b>%(picking)s</b> is booked, but no credit note covers:</p>'
            '<ul>%(items)s</ul>'
            '<p>Create the credit note for these lines.</p>'
        )) % {'picking': picking.name, 'items': items_html}
        user = (instance.jtl_return_activity_user_id
                or sale.user_id or self.env.user)
        return sale.activity_schedule(
            'mail.mail_activity_data_todo',
            summary=summary,
            note=note,
            user_id=user.id,
        )

    def _import_jtl_return_inner(self, return_data, instance):
        """Import ONE JTL return into Odoo.

        Returns ``(status, failed_logs)`` with status one of ``imported``
        (something was created), ``skipped`` (already in Odoo) or
        ``failed`` (nothing created; the log lines say why).
        """
        log_model = self.env['luumos.jtl.log.lines']
        failed_logs = log_model
        picking_model_id = self.env.ref('stock.model_stock_picking').id
        picking_model = self.env['stock.picking']
        move_model = self.env['stock.move']
        return_id = return_data.get("returnId")

        def fail(message, **extra):
            vals = {
                'jtl_instance_id': instance.id,
                'model_id': picking_model_id,
                'default_code': return_id,
                'message': message,
                'log_line_type': 'fail',
                'type': 'import',
                'jtl_sync_type': 'return',
            }
            vals.update(extra)
            return log_model.create([vals])

        existing = self._jtl_existing_return_pickings(return_data)
        if existing:
            items = self._jtl_return_topup_items(return_data, existing)
            if not items:
                return 'skipped', failed_logs
            created, logs = self._jtl_topup_return(
                return_data, existing, items, instance, fail)
            failed_logs |= logs
            return ('imported' if created else 'skipped'), failed_logs

        # ``outboundId`` is per item in the JTL schema; any one of them is
        # enough to tell whether the return is linked to a delivery at all.
        outbound_ids = [item['outboundId'] for item in return_data.get("items", [])
                        if item.get("outboundId")]
        outbound_id = outbound_ids[0] if outbound_ids else False

        # Unassigned returns: JTL has no outbound link on any item
        # (physical parcel arrived without an announced return).
        # Try to recover the source SO from the note fields
        # (convention: staff writes the order ref there),
        # then add negative SOL(s) mirroring the source lines so
        # discounts are preserved, and route the auto-spawned
        # return picking to the fulfiller's return type.
        if not outbound_id:
            matched_so, matched_out = self._resolve_sale_order_from_note(return_data)
            picking = False
            if matched_so:
                try:
                    picking = self._create_return_via_negative_sol(
                        matched_so, matched_out, return_data, instance,
                    )
                except Exception as note_exc:
                    _logger.exception(
                        "JTL Return %s: note-match auto-create failed",
                        return_id,
                    )
                    failed_logs |= fail(
                        f'Note-match auto-create raised for JTL Return {return_id} '
                        f'(SO {matched_so.name}): {note_exc}'
                    )
                    return 'failed', failed_logs
            if picking:
                _logger.info(
                    "JTL Return %s auto-matched to SO %s via note; picking %s",
                    return_id, matched_so.name, picking.name,
                )
                return 'imported', failed_logs
            # No usable match — log for morning triage; do NOT create an
            # orphan picking.
            if matched_so:
                msg = (
                    f'JTL Return {return_id} matched SO {matched_so.name} '
                    f'via note but no negative SOL could be added '
                    f'(product jfsku unknown, no positive source line, '
                    f'or already bridged on that order).'
                )
            else:
                msg = (
                    f'Unassigned JTL Return {return_id} — note did not match. '
                    f'internal={return_data.get("internalNote")!r} '
                    f'external={return_data.get("externalNote")!r} '
                    f'contact={return_data.get("contact")!r}'
                )
            failed_logs |= fail(msg)
            return 'failed', failed_logs

        if picking_model.search_count(
                [('luumos_jtl_outbound_inbound_id', 'in', outbound_ids)]):
            # An open return the order already announced takes
            # the parcel first; only what it does not cover goes on.
            created, return_data, logs = self._jtl_adopt_own_open_returns(
                return_data, instance, fail)
            failed_logs |= logs
            if created and not return_data.get('items'):
                return 'imported', failed_logs
            # The slip in the parcel may belong to a different
            # order of the same customer, so each item is placed on its own
            # through the cascade rather than assumed to sit on the outbound
            # JTL named.
            (claims, attachments, problems, covered,
             own_picking_ids) = self._jtl_resolve_return_items(return_data)
            for announced, product, qty in attachments:
                picking, logs = self._jtl_attach_to_announced_return(
                    announced, product, qty, return_data, instance, fail)
                failed_logs |= logs
                created |= picking
            for delivery_order, delivery_claims in claims.items():
                if delivery_order.id in own_picking_ids:
                    how = 'from outbound %s' % delivery_order.name
                else:
                    how = ('from %s — the parcel carried another order\'s '
                           'delivery slip' % delivery_order.name)
                picking, logs = self._jtl_create_return_from_delivery(
                    delivery_order, delivery_claims, return_data, instance,
                    how, fail)
                failed_logs |= logs
                created |= picking
            for problem in problems:
                failed_logs |= fail(
                    f'JTL Return {return_id}: {problem}.',
                    default_code=outbound_id,
                )
            if created:
                return 'imported', failed_logs
            if problems:
                return 'failed', failed_logs
            if covered:
                _logger.info(
                    "JTL Return %s: %s already covered by done return(s) — "
                    "skipping.", return_id, ', '.join(covered),
                )
                return 'skipped', failed_logs
            failed_logs |= fail(
                f'No matching products to return for outbound: {outbound_id}',
                default_code=outbound_id,
            )
            return 'failed', failed_logs

        # outboundId set but unknown in Odoo: book the goods on an
        # 'Unmatched Return' picking so stock is right; no sale order to
        # credit — surfaced by the morning triage.
        picking_type = instance.jtl_return_operation_types_ids[:1]
        if not picking_type:
            _logger.error("No picking type configured for unmatched returns")
            return 'failed', failed_logs
        all_products = []
        for item in return_data.get("items", []):
            product = self.env['product.product'].search([('luumos_jtl_external_id', '=', item.get("jfsku"))], limit=1)
            if not product:
                failed_logs |= fail(
                    f'Product with JTL JFSKU {item.get("jfsku")} not found for return {return_id}')
                return 'failed', failed_logs
            all_products.append((item, product))
        if not all_products:
            return 'failed', failed_logs
        unmatched_return = picking_model.create([{
            'picking_type_id': picking_type.id,
            'location_id': picking_type.default_location_src_id.id,
            'location_dest_id': picking_type.default_location_dest_id.id,
            'luumos_jtl_outbound_inbound_id': return_id,
            'origin': 'Unmatched Return',
            'luumos_jtl_sync': True,
            'luumos_jtl_initial_sync': fields.Datetime.now(),
            'luumos_jtl_last_sync_date': fields.Datetime.now(),
        }])
        move_model.create([{
            'product_id': product.id,
            'product_uom_qty': item.get("quantity", 0.0),
            'uom_id': product.uom_id.id,
            'picking_id': unmatched_return.id,
            'location_id': unmatched_return.location_id.id,
            'location_dest_id': unmatched_return.location_dest_id.id,
        } for item, product in all_products])
        if return_data.get("state") == "Arrived":
            unmatched_return.button_validate()
            unmatched_return.write({
                'luumos_jtl_shipping_status': 'Arrived',
                'luumos_jtl_sync_process': 'success',
                'luumos_jtl_validation_date': fields.Datetime.now(),
            })
        failed_logs |= fail(
            f'JTL Return {return_id}: outbound {outbound_id} unknown in Odoo — booked as '
            f'{unmatched_return.name} (Unmatched Return), no sale order to credit.',
            res_id=unmatched_return.id, reference=unmatched_return.name,
        )
        return 'imported', failed_logs

    def _jtl_return_report_row(self, return_data, status, logs, created):
        """One report row describing what the import did with this return.

        The backfill's chatter summary carries five counters
        only — a run over many returns says "1 failed" without saying which
        one, and the answer has to be reassembled from luumos.jtl.log.lines by
        hand. The rows collected here become the CSV attachment on the
        instance, the same shape of report
        ``action_reconcile_stock_dry_run`` writes for stock.

        Where the return landed is read back through
        :meth:`_find_existing_return_picking`, so an `imported` row names
        its new picking and a `skipped` row names the picking that already
        covered it.
        """
        items = return_data.get('items') or []
        picking = self._find_existing_return_picking(return_data)
        sale_order = picking.sale_id
        negative_lines = self.env['sale.order.line']
        if picking and sale_order:
            negative_lines = sale_order.order_line.filtered(
                lambda l: l.luumos_jtl_return_picking_id == picking)

        def _flat(value):
            return (value or '').replace('\n', ' ').replace('\r', ' ').strip()

        return {
            'returnId': return_data.get('returnId') or '',
            'merchantReturnNumber': return_data.get('merchantReturnNumber') or '',
            'createdAt': fields.Datetime.to_string(created) if created else '',
            'jtl_state': return_data.get('state') or '',
            'status': status,
            'jfskus': ' | '.join(i.get('jfsku') or '' for i in items),
            'quantity': sum(float(i.get('quantity') or 0.0) for i in items),
            'reasons': ' | '.join(_flat(i.get('reason')) for i in items),
            'internalNote': _flat(return_data.get('internalNote')),
            'externalNote': _flat(return_data.get('externalNote')),
            'odoo_picking': picking.name or '',
            'odoo_picking_state': picking.state or '',
            'odoo_sale_order': sale_order.name or '',
            'negative_lines': len(negative_lines),
            'log_messages': ' | '.join(_flat(log.message) for log in logs),
        }

    @api.model
    def _jtl_return_settle_cutoff(self):
        """Returns created or changed after this moment are not imported
        yet. ``jtl_ffn_connector_by_luumos.return_settle_minutes`` (default 10, 0 turns
        the wait off)."""
        raw = (self.env['ir.config_parameter'].sudo().get_str(
            'jtl_ffn_connector_by_luumos.return_settle_minutes') or '').strip()
        minutes = int(raw) if raw.isdigit() else 10
        if not minutes:
            return None
        return fields.Datetime.now() - timedelta(minutes=minutes)

    @api.model
    def _jtl_return_still_settling(self, return_data, cutoff):
        """True while JTL touched the return after ``cutoff``. The fulfiller scans
        the items of one parcel into the return one at a time, and the first
        scan already makes it "Arrived"."""
        if not cutoff:
            return False
        info = return_data.get('modificationInfo') or {}
        stamps = [_parse_jtl_datetime(info.get(key))
                  for key in ('createdAt', 'updatedAt')]
        return any(stamp and stamp > cutoff for stamp in stamps)

    def sync_return_from_jtl(self, since=None, max_pages=20):
        """JTL → Odoo return import (cron ``JTL: Fetch Return Sync``, and the
        instance's *Fetch Returns Since* button with ``since``).

        Pages the JTL return list newest-first (50 per page, following
        ``nextPageLink``) and stops at the first return created before the
        lower bound — ``since`` when given, else the instance's
        ``jtl_return_import_watermark``. Every return above the bound goes
        through :meth:`_import_jtl_return` in its own savepoint, so one bad
        return neither aborts the batch nor blocks the next tick. The
        watermark advances to the newest createdAt seen, but only when the
        walk completed (bound reached or list exhausted) — never after an
        API error or the ``max_pages`` cap, so nothing is skipped.

        It pages and keeps a watermark rather than fetching only the newest
        returns, so on batch days the older ones do not fall out of the
        window unseen.

        Returns a summary dict ``{fetched, pages, imported, skipped,
        failed, rows}``; ``rows`` is one report row per fetched return,
        which the instance's *Fetch Returns Since* button turns into a
        CSV attachment.
        """
        instance = self.env['luumos.jtl.connector'].search([('active', '=', True)], limit=1)
        if not instance:
            _logger.warning("No active JTL connector found.")
            return {}

        log_model = self.env['luumos.jtl.log.lines']
        failed_logs = log_model
        picking_model_id = self.env.ref('stock.model_stock_picking').id
        summary = {'fetched': 0, 'pages': 0, 'imported': 0, 'skipped': 0,
                   'failed': 0, 'held': 0, 'rows': []}
        settle_cutoff = self._jtl_return_settle_cutoff()
        oldest_held = None

        if since and not isinstance(since, datetime):
            since = fields.Datetime.to_datetime(since)
        lower_bound = since or instance.jtl_return_import_watermark or False
        newest_seen = instance.jtl_return_import_watermark or False
        instance.jtl_last_returns_sync = fields.Datetime.now()

        base_endpoint = "/api/v1/merchant/returns"
        endpoint = base_endpoint + "?$orderBy=modificationInfo/createdAt desc&$top=50"
        complete = False
        try:
            while endpoint and summary['pages'] < max_pages:
                response = instance._make_jtl_api_call(endpoint, method="GET")
                if response.status_code != 200:
                    failed_logs |= log_model.create([{
                        'jtl_instance_id': instance.id,
                        'model_id': picking_model_id,
                        'message': f'JTL to Odoo Return Sync Failed: {response.status_code} - {response.text}',
                        'log_line_type': 'fail',
                        'type': 'import',
                        'jtl_sync_type': 'return',
                    }])
                    break
                data = response.json()
                summary['pages'] += 1
                reached_bound = False
                for return_data in data.get("items", []):
                    created = _parse_jtl_datetime(
                        (return_data.get("modificationInfo") or {}).get("createdAt"))
                    if lower_bound and created and created < lower_bound:
                        reached_bound = True
                        break
                    if self._jtl_return_still_settling(return_data, settle_cutoff):
                        # The fulfiller may still be scanning this parcel.
                        # Left for the next tick; the watermark stays below it.
                        summary['held'] += 1
                        if created and (not oldest_held or created < oldest_held):
                            oldest_held = created
                        continue
                    summary['fetched'] += 1
                    if created and (not newest_seen or created > newest_seen):
                        newest_seen = created
                    return_id = return_data.get("returnId")
                    try:
                        with self.env.cr.savepoint():
                            status, logs = self._import_jtl_return(return_data, instance)
                    except Exception as exc:
                        _logger.exception("JTL Return %s: import raised, skipping", return_id)
                        status, logs = 'failed', log_model.create([{
                            'jtl_instance_id': instance.id,
                            'model_id': picking_model_id,
                            'default_code': return_id,
                            'message': f'Exception importing JTL Return {return_id}: {exc}',
                            'log_line_type': 'fail',
                            'type': 'import',
                            'jtl_sync_type': 'return',
                        }])
                    failed_logs |= logs
                    summary[status] += 1
                    try:
                        summary['rows'].append(self._jtl_return_report_row(
                            return_data, status, logs, created))
                    except Exception:
                        # A report row must never cost us an import run.
                        _logger.exception(
                            "JTL Return %s: report row failed, left out of the CSV",
                            return_id)
                if reached_bound or not lower_bound:
                    # No bound yet (first run): the newest page seeds the
                    # watermark; everything older is reachable through
                    # Fetch Returns Since.
                    complete = True
                    break
                endpoint = self._jtl_next_page_endpoint(data.get("nextPageLink"), base_endpoint)
                if not endpoint:
                    complete = True
            if not complete and endpoint:
                _logger.warning(
                    "JTL return import stopped after %s page(s) before reaching the "
                    "watermark %s — watermark not advanced, next run resumes.",
                    summary['pages'], lower_bound,
                )
            _logger.info("Return sync from JTL completed: %s", {
                k: v for k, v in summary.items() if k != 'rows'})
        except Exception as e:
            _logger.exception("Exception during JTL to Odoo Return Sync")
            failed_logs |= log_model.create([{
                'jtl_instance_id': instance.id,
                'model_id': picking_model_id,
                'message': f'Exception during JTL to Odoo Return Sync: {str(e)}',
                'log_line_type': 'fail',
                'type': 'import',
                'jtl_sync_type': 'return',
            }])

        if oldest_held and newest_seen and oldest_held < newest_seen:
            newest_seen = oldest_held
        if complete and newest_seen and newest_seen != instance.jtl_return_import_watermark:
            instance.jtl_return_import_watermark = newest_seen

        if failed_logs:
            body = "<p>The following JTL to Odoo Return Sync failed:</p><table border='1' cellpadding='5' cellspacing='0'><tr><th>Return Order</th><th>Reason</th></tr>"
            for log in failed_logs:
                picking_name = log.res_id and self.env['stock.picking'].browse(log.res_id).name or 'N/A'
                body += f"<tr><td>{picking_name}</td><td>{log.message}</td></tr>"
            body += "</table>"

            recipients = instance.jtl_return_error_alerts_ids.filtered(lambda u: u.email).mapped('email')
            if recipients and self.env['luumos.jtl.alert.config'].is_enabled('return', 'email'):
                self.env['mail.mail'].create([{
                    'subject': 'JTL to Odoo Return Sync Failed',
                    'body_html': body,
                    'email_to': ','.join(recipients),
                }]).send()
        return summary
