# -*- coding: utf-8 -*-
import csv
import io
import time
import xlsxwriter
import base64
import json
import logging
import requests
import psycopg2
import pytz
import secrets
from datetime import timedelta, datetime, timezone, time as dt_time
from markupsafe import Markup, escape as html_escape
from odoo.addons.base.models.res_partner import _tz_get
from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError
from requests.adapters import HTTPAdapter
from urllib.parse import parse_qs, urlencode, urlparse
from urllib3.util.retry import Retry

# Public JTL addresses
JTL_API_BASE_URL = 'https://ffn2.api.jtl-software.com'
JTL_OAUTH_AUTHORIZE_URL = 'https://oauth2.api.jtl-software.com/authorize'
JTL_OAUTH_TOKEN_URL = 'https://oauth2.api.jtl-software.com/token'

_logger = logging.getLogger(__name__)
transfer_state = [('draft', 'Draft'), ('waiting', 'Waiting Another Operation'),
                  ('confirmed', 'Waiting'), ('assigned', 'Ready'), ('done', 'Done'),
                  ('cancel', 'Cancelled')]


class JTLConnector(models.Model):
    _name = 'luumos.jtl.connector'
    _description = 'JTL Connector'
    # Chatter + activity support so
    # action_sweep_stale_stock, action_reconcile_stock_dry_run, and
    # action_reconcile_stock_apply can post their per-run summaries + CSV
    # attachments on the connector's chatter (they called self.message_post
    # which raised AttributeError without this mixin).
    _inherit = ['mail.thread', 'mail.activity.mixin']

    name = fields.Char(string='Instance Name', required=True)
    jtl_client_secret = fields.Char(string='Client Secret',
                                    help='The Client Secret you find in your in JTL FFN Customer Account.')
    jtl_client_id = fields.Char(string='Client id',
                                 help='The Client id you find in your in JTL FFN Customer Account.')
    jtl_redirect_uri = fields.Char(string='Redirect URI',
                                   help='The Redirect URI you find in your in JTL FFN Customer Account.')
    jtl_fulfiller_id = fields.Char("Fulfiller ID", help="FFN fulfiller ID for granting access")
    jtl_api_base_url = fields.Char(
        string='API Host', default=lambda self: JTL_API_BASE_URL, required=True,
        help='Base address of the JTL FFN Merchant API. Change it only to use '
             'a JTL test environment.')
    state = fields.Selection(
        [('draft', 'Draft'), ('connected', 'Connected')],
        string='Status', default='draft')
    # The OAuth tokens live in luumos.jtl.connector.token (see there why); these
    # fields only show them.
    jtl_access_token = fields.Char(string="Access Token", compute='_compute_jtl_tokens')
    jtl_refresh_token = fields.Char(string='Refresh Token', compute='_compute_jtl_tokens')
    jtl_token_date = fields.Datetime(string='Last Token Refresh Date', compute='_compute_jtl_tokens')
    jtl_token_expiry_date = fields.Datetime(string='Token Expiry Date', compute='_compute_jtl_tokens')
    jtl_token_last_error = fields.Char(string='Last Token Refresh Error', compute='_compute_jtl_tokens')
    jtl_state_secret = fields.Char(string='State Secret')
    active = fields.Boolean(string='Active', default=True)
    company_id = fields.Many2one('res.company', string='Company', default=lambda self: self.env.company)
    jtl_mail_alert_users_ids = fields.Many2many('res.users', string='Alert Users')
    jtl_last_error_email_sent = fields.Datetime(string='Last Error Email Sent', compute='_compute_jtl_tokens')

    # Product sync fields
    jtl_product_categories_ids = fields.Many2many('product.category',
                                                  string='Categories',
                                                  help='Choose which Product Categories should be synced to JTL.')
    jtl_product_pricelist_id = fields.Many2one('product.pricelist',
                                               string='Pricelist',
                                               help='Choose the Currency Pricelist for product price syncs from Odoo to JTL.')
    jtl_invoice_report_id = fields.Many2one('ir.actions.report',
                                            string='Outbound Invoice Report',
                                            domain=[('model', '=', 'stock.picking')],
                                            help='Report uploaded to JTL as the Invoice attachment of an '
                                                 'outbound. Leave empty to keep the pro-forma invoice.')
    jtl_delivery_report_id = fields.Many2one('ir.actions.report',
                                             string='Outbound Delivery Slip Report',
                                             domain=[('model', '=', 'stock.picking')],
                                             help='Report uploaded to JTL as the DeliveryNote attachment of an '
                                                  'outbound. Leave empty to keep the standard delivery slip.')
    jtl_product_error_alerts_ids = fields.Many2many('res.users',
                                                    'luumos_jtl_product_user_alert',
                                                    string='Product Error Alerts',
                                                    help='Define which user should be alerted if an sync error occurs for failed Product Syncs.')
    jtl_fetch_jfsku_product_ids = fields.Many2many('product.product', string='Products To Match', help='Products to match with JTL and fetch the JFSKU')
    last_product_next_page = fields.Char(string="Last Product Next Page URL (For Product Update)")
    last_product_next_page_jfsku = fields.Char(string="Last Product Next Page URL (For Fetch Product JFSKU)")

    # Stock sync fields
    jtl_stock_warehouse_id = fields.Many2one('stock.warehouse',
                                             string='Warehouse',
                                             help='Choose the warehouse to connect with JTL.')
    jtl_stock_available_loc_ids = fields.Many2many('stock.location',
                                                   compute='_compute_stock_locations')
    jtl_stock_location_id = fields.Many2one('stock.location',
                                            string='Stock Location',
                                            domain="[('id', 'in', jtl_stock_available_loc_ids)]",
                                            help='Choose the stock location to connect with JTL.')
    jtl_scrap_location_id = fields.Many2one('stock.location',
                                            string='Scrap Location',
                                            domain="[('id', 'in', jtl_stock_available_loc_ids)]",
                                            help='Choose the scrap location to connect with JTL.')
    jtl_stock_error_alerts_ids = fields.Many2many('res.users',
                                                  'luumos_jtl_stock_user_alert',
                                                  string='Stock Error Alerts',
                                                  help='Define which user should be alerted if an sync error occurs for failed Stock Syncs.')
    last_stock_next_page = fields.Char(string="Last Stock Next Page URL")
    jtl_internal_sync_date = fields.Datetime(
        string='Internal Sync Start Date',
        help='Only internal transfers created on or after this date will be considered for syncing.',
    )
    jtl_internal_error_alerts_ids = fields.Many2many(
        'res.users',
        'luumos_jtl_internal_user_alert',
        string='Internal Transfer Error Alerts',
        help='Define which user should be alerted if an sync error occurs for failed Internal Syncs.',
    )
    jtl_internal_sync_mapping_ids = fields.One2many(
        'luumos.jtl.internal.sync.mapping',
        'jtl_instance_id',
        string='Internal Sync Mappings',
    )
    inbound_handling = fields.Selection(
        [('1_to_1', '1:1 per picking (legacy)'),
         ('aggregated_nightly', 'Aggregated per supplier, nightly')],
        string='Default Inbound Handling', default='1_to_1', required=True,
        help='How incoming pickings become JTL inbounds. 1:1 = one JTL inbound '
             'per picking (real-time cron). Aggregated = one JTL inbound per '
             'supplier per night, close-and-recreate at the nightly run time. '
             'Individual suppliers can override this via '
             'res.partner.luumos_jtl_inbound_handling.')
    jtl_tz = fields.Selection(
        _tz_get, string='Time Zone', default=lambda self: self._default_jtl_tz(),
        help='Time zone of the fulfiller. The nightly inbound batch and the '
             'purchase order cutoff are read in this time zone.')
    jtl_inbound_batch_run_hour = fields.Float(
        string='Nightly Batch Run Time', default=21.0,
        help='Local time (see Time Zone) after which the nightly per-supplier '
             'inbound batch writer runs, once per calendar day (the cron ticks '
             'every 30 minutes and waits for this time). Fulfillers usually '
             'close their side in the evening, hence the 21:00 default.')
    jtl_inbound_batch_last_run_date = fields.Date(
        string='Nightly Batch Last Run', copy=False, readonly=True,
        help='Local calendar day of the last scheduled nightly batch run. '
             'The cron does not run twice on the same day; the manual button '
             'ignores this.')
    jtl_inbound_overage_picking_type_id = fields.Many2one(
        'stock.picking.type', string='Overage Adjustment Operation Type',
        domain="[('code', '=', 'incoming')]",
        help='Operation type of the validated receipt the nightly '
             'reader books for units JTL received beyond a batch. Empty = the '
             'operation type of the batch pickings themselves.')
    # Alert channel for the nightly batches (Phase 4)
    jtl_inbound_batch_digest_emails = fields.Char(
        string='Nightly Batch Digest Recipients',
        help='Comma-separated e-mail addresses, e.g. a mailing list, that receive the '
             'nightly inbound batch digest whenever a supplier is skipped or a batch '
             'fails. Sent in addition to the Inbound Alert Users and regardless of the '
             'inbound e-mail alert toggle.')
    jtl_inbound_batch_skip_activity = fields.Boolean(
        string='To-Do When a Batch Blocks',
        help='When tonight\'s send is skipped because the supplier\'s previous batch is '
             'still open at JTL (the fulfiller has not closed it), schedule one To-Do on that '
             'batch so it can be chased. Closed automatically once the batch is reconciled.')
    jtl_inbound_batch_activity_user_id = fields.Many2one(
        'res.users', string='To-Do Assignee',
        help='Assignee of the To-Do above. Empty = the first Inbound Alert User, '
             'else the administrator.')

    def _get_effective_inbound_handling(self, partner):
        """Resolve the effective inbound handling mode for a supplier.

        The partner's ``luumos_jtl_inbound_handling`` override wins over the
        connector's default; a blank override inherits. A contact without an
        override inherits its company's override, so a receipt
        addressed to a vendor contact follows the vendor's mode.
        """
        self.ensure_one()
        override = False
        if partner:
            override = (partner.luumos_jtl_inbound_handling
                        or partner.commercial_partner_id.luumos_jtl_inbound_handling)
        return override or self.inbound_handling

    # Outbound sync fields
    jtl_outbound_operation_types_ids = fields.Many2many('stock.picking.type',
                                                        'luumos_jtl_outbound_picking_types',
                                                        string='Outbound Operation Types',
                                                        domain="[('id', 'in', jtl_available_outbound_operation_ids)]",
                                                        tracking=True,
                                                        help='Select the Operation Types that should trigger a sync to JTL (e.g. Delivery Orders and Internal Transfers).')
    jtl_available_outbound_operation_ids = fields.Many2many('stock.picking.type',
                                                            compute='_compute_picking_types')
    jtl_outbound_trigger_status = fields.Selection(transfer_state,
                                                   string='Outbound Trigger Status',
                                                   help='Define when an order should be synced (e.g. at “Ready” stage or earlier).')
    luumos_jtl_shipping_method_id = fields.Many2one('delivery.carrier', string='Shipping Method', help='Define default shipping method for the outbound syncs.')
    jtl_outbound_sync_delay = fields.Float(string='Outbound Sync Delay', default=5,
                                           help='Delay the sync to JTL by a few minutes to allow for additional internal processes.')
    jtl_outbound_error_alerts_ids = fields.Many2many('res.users',
                                                     'luumos_jtl_outbound_user_alert',
                                                     string='Outbound Error Alerts',
                                                     help='Define which user should be alerted if an sync error occurs for failed Outbound Syncs.')
    outbound_sync_date = fields.Datetime(string='Outbound Sync Start Date',
                                     help='Only outbound records created on or after this date will be considered for syncing.')

    # Inbound sync fields
    jtl_inbound_operation_types_ids = fields.Many2many('stock.picking.type',
                                                       'luumos_jtl_inbound_picking_types',
                                                       string='Inbound Operation Types',
                                                       domain="[('id', 'in', jtl_available_inbound_operation_ids)]",
                                                       tracking=True,
                                                       help='Select the recipe order types that should trigger a sync to JTL (e.g. Receipts).')
    jtl_available_inbound_operation_ids = fields.Many2many(
        'stock.picking.type',
        compute='_compute_picking_types')
    jtl_inbound_trigger_status = fields.Selection(transfer_state,
                                                  string='Inbound Trigger Status',
                                                  help='Define when an order should be synced (e.g. at “Ready” stage or earlier).')
    jtl_inbound_sync_delay = fields.Float(string='Inbound Sync Delay', default=5,
                                          help='Delay the sync to JTL by a few minutes to allow for additional internal processes.')
    jtl_inbound_error_alerts_ids = fields.Many2many('res.users',
                                                    'luumos_jtl_inbound_user_alert',
                                                    string='Inbound Error Alerts',
                                                    help='Define which user should be alerted if an sync error occurs for failed Inbound Syncs.')
    inbound_sync_date = fields.Datetime(string='Inbound Sync Start Date',
                                     help='Only inbound records created on or after this date will be considered for syncing.')

    # Return sync fields
    jtl_return_operation_types_ids = fields.Many2many('stock.picking.type',
                                                      'luumos_jtl_return_picking_types',
                                                      string='Return Operation Types',
                                                      domain="[('id', 'in', jtl_available_return_operation_ids)]",
                                                      tracking=True,
                                                      help='Select the recipe order types that should trigger a sync to JTL (e.g. Returns).')
    jtl_available_return_operation_ids = fields.Many2many('stock.picking.type',
                                                          compute='_compute_picking_types')
    jtl_return_trigger_status = fields.Selection(transfer_state, string='Return Trigger Status',
                                                 help='Define when an order should be synced (e.g. at “Ready” stage or earlier).')
    jtl_return_sync_delay = fields.Float(string='Return Sync Delay',
                                         help='Delay the sync to JTL by a few minutes to allow for additional internal processes.')
    jtl_return_error_alerts_ids = fields.Many2many('res.users', 'luumos_jtl_return_user_alert',
                                                   string='Return Error Alerts',
                                                   help='Define which user should be alerted if an sync error occurs for failed Return Syncs.')
    return_sync_date = fields.Datetime(string='Return Sync Start Date',
                                        help='Only return records created on or after this date will be considered for syncing.')
    jtl_last_returns_sync = fields.Datetime(
        string='Last Sync From JTL',
        help='Timestamp of the last run of the JTL -> Odoo return import '
             '(cron or Fetch Returns Since), regardless of outcome.')
    # Incremental JTL -> Odoo return import
    jtl_return_import_watermark = fields.Datetime(
        string='Return Import Watermark',
        help='JTL createdAt of the newest return the JTL -> Odoo import has '
             'processed. Every run pages the JTL return list newest-first and '
             'stops at the first return created before this watermark, so a '
             'batch of arrivals larger than one page is never skipped. Empty: '
             'the next run processes the newest page only and starts the '
             'watermark. Lower it (or use Fetch Returns Since) to re-scan a '
             'window; returns already in Odoo are skipped by the dedup on '
             'returnId / merchantReturnNumber.')
    jtl_return_backfill_from = fields.Datetime(
        string='Fetch Returns Since',
        help='Lower bound (JTL createdAt) for the Fetch Returns Since button: '
             'pages the JTL return list back to this date and imports every '
             'return not yet in Odoo. The watermark only moves forward.')
    jtl_return_activity_user_id = fields.Many2one(
        'res.users', string='Paid-Outside-Odoo Return Assignee',
        help='Gets the To-Do activity on the sale order when an imported JTL '
             'return belongs to an order paid outside Odoo (a marketplace '
             'order, for example): the refund has to be done there and the '
             'customer informed. Empty = the user running the import.')
    jtl_external_refund_journal_id = fields.Many2one(
        'account.journal', string='External Refund Journal (fallback)',
        domain="[('type', 'in', ('bank', 'cash'))]",
        help='Journal the refund of a return on an order paid outside Odoo is '
             'registered on when the order\'s invoice carries no reconciled '
             'payment to take the journal from. Normally empty: the refund '
             'goes out on the journal the invoice was paid on. With neither, '
             'the credit note is left open and a note is logged on the sale '
             'order.')
    jtl_return_arrived_location_id = fields.Many2one(
        'stock.location', string='Returns Arrived In',
        domain="[('usage', '=', 'internal')]",
        help='Where a JTL return lands when JTL reports it as arrived (the '
             'fulfiller has already put the goods back into sellable stock). '
             'Empty = the stock location above.')
    jtl_return_hold_location_id = fields.Many2one(
        'stock.location', string='Returns Waiting In',
        domain="[('usage', '=', 'internal')]",
        help='Where a JTL return waits until the fulfiller has checked the '
             'goods. Empty = the default destination of the return operation '
             'type.')
    luumos_jtl_last_stock_sync_date = fields.Datetime(string="Last stock sync")
    jtl_last_stock_sync_attempt = fields.Datetime(string="Last stock sync attempt")
    # Feature A staleness sweep config
    jtl_stock_staleness_days = fields.Integer(
        string='Stock Staleness Threshold (days)', default=7,
        help='action_sweep_stale_stock re-pulls JTL stock for products whose '
             'product.luumos_jtl_last_stock_sync_date is NULL or older than this many days. '
             'Complements the delta cron: JTL\'s delta feed can silently miss a SKU '
             'change; the sweep is the safety net that keeps the tail fresh.',
    )
    jtl_stock_staleness_batch_size = fields.Integer(
        string='Stock Staleness Batch Size', default=100,
        help='Max products refreshed per action_sweep_stale_stock run. '
             'Bounds API load per tick; larger candidate sets carry over to the next run.',
    )
    # Feature B apply config
    jtl_stock_reconcile_auto_apply = fields.Boolean(
        string='Auto-apply Stock Reconciliation',
        default=False,
        help='If enabled, the weekly ir_cron_jtl_stock_reconcile_apply cron '
             'runs action_reconcile_stock_apply against this instance. '
             'When disabled (the default), the apply cron no-ops and corrections '
             'must be applied manually via the Reconcile Stock (Apply) '
             'button on the Stock Sync tab. Explicit-only by design.',
    )
    jtl_stock_reconcile_batch_size = fields.Integer(
        string='Stock Reconcile Batch Size', default=500,
        help='Max drift+stale SKUs corrected per action_reconcile_stock_apply '
             'run. Bounds writes per tick; larger drift sets carry over to '
             'the next run.',
    )
    # Pending-inbound exclusion (in-flight double-count guard)
    jtl_reconcile_exclude_picking_type_ids = fields.Many2many(
        'stock.picking.type',
        'luumos_jtl_reconcile_exclude_picking_type_rel',
        string='Reconcile: Exclude Pending Inbound Picking Types',
        help='Reconciliation (both report and apply) buckets a SKU as '
             '`pending_inbound` — and skips drift/apply — if the product has '
             'any open (state != done/cancel) stock.picking of these types '
             'heading to jtl_stock_location_id. Prevents double-counting '
             'when JTL already reflects the inbound but Odoo has not yet '
             'validated the picking. Populate with the '
             'internal transfer picking types whose '
             'location_dest_id is the JTL stock location. Empty = no filter (safe '
             'default; report will over-count drift until configured).',
    )
    # Narrow the pending-inbound window to "JTL has the units,
    # Odoo has not validated yet" using the cached JTL status on the picking.
    jtl_reconcile_pending_shipping_statuses = fields.Char(
        string='Reconcile: Pending Inbound JTL Statuses',
        default='Receipted,PartiallyReceipted,Closed,Shipped,Completed,Arrived',
        help='Comma-separated list of stock.picking.luumos_jtl_shipping_status values '
             'that mean JTL already holds the units. A SKU is only bucketed as '
             '`pending_inbound` when its open picking (see the exclude picking '
             'types above, heading to jtl_stock_location_id) carries one of '
             'these statuses. Pickings JTL is still expecting (e.g. `Pending`) '
             'no longer hide real drift. Matching is case-insensitive. Empty = '
             'no status check (the broader 18.0.1.7.4 behaviour).',
    )

    @api.model
    def default_get(self, fields_list):
        """ Override create to add the sequence number """
        res = super().default_get(fields_list)
        base_url = self.env['ir.config_parameter'].sudo().get_param('web.base.url')
        res['jtl_redirect_uri'] = f"{base_url}/luumos_jtl/oauth/callback"
        return res

    @api.onchange('jtl_outbound_sync_delay')
    def _onchnage_jtl_outbound_sync_delay(self):
        """ Change the outbound cron job delay time """
        if self.jtl_outbound_sync_delay != 0:
            record_id = self.env.ref('jtl_ffn_connector_by_luumos.ir_cron_jtl_outbound_sync').id
            cron = self.env['ir.cron'].sudo().browse(record_id)
            cron.interval_number =  self.jtl_outbound_sync_delay

    @api.onchange('jtl_inbound_sync_delay')
    def _onchnage_jtl_inbound_sync_delay(self):
        """ Change the inbound cron job delay time """
        if self.jtl_inbound_sync_delay != 0:
            record_id = self.env.ref('jtl_ffn_connector_by_luumos.ir_cron_jtl_inbound_sync').id
            cron = self.env['ir.cron'].sudo().browse(record_id)
            cron.interval_number = self.jtl_inbound_sync_delay

    @api.depends('jtl_stock_warehouse_id')
    def _compute_stock_locations(self):
        """ Method used to filter locations based on warehouse selection """
        for rec in self:
            domain = [('usage', '!=', 'view')]
            if rec.jtl_stock_warehouse_id:
                domain.append(('warehouse_id', '=', rec.jtl_stock_warehouse_id.id))
            rec.jtl_stock_available_loc_ids = self.env['stock.location'].search(
                domain).ids

    @api.depends('jtl_stock_warehouse_id')
    def _compute_picking_types(self):
        """ Method used to filter the picking types based on warehouse selection """
        picking_type = self.env['stock.picking.type']
        for rec in self:
            if rec.jtl_stock_warehouse_id:
                rec.jtl_available_outbound_operation_ids = picking_type.search([
                    ('warehouse_id', '=', rec.jtl_stock_warehouse_id.id),
                    ('code', 'in', ['outgoing', 'internal'])]).ids

                rec.jtl_available_inbound_operation_ids = picking_type.search([
                    ('warehouse_id', '=', rec.jtl_stock_warehouse_id.id),
                    ('code', '=', 'incoming')]).ids

                rec.jtl_available_return_operation_ids = picking_type.search([
                    ('warehouse_id', '=', rec.jtl_stock_warehouse_id.id),
                    ('code', '=', 'incoming')]).ids
            else:
                rec.jtl_available_outbound_operation_ids = picking_type.search([
                    ('code', 'in', ['outgoing', 'internal'])]).ids

                rec.jtl_available_inbound_operation_ids = picking_type.search([
                    ('code', '=', 'incoming')]).ids

                rec.jtl_available_return_operation_ids = picking_type.search([
                    ('code', '=', 'incoming')]).ids

    def action_get_authorization(self):
        """ Authenticate the connection between Odoo and JTL FFN and change state to connected """
        self.ensure_one()
        if not self.jtl_client_secret or not self.jtl_client_id or not self.jtl_redirect_uri:
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "type": "danger",
                    "title": "Error",
                    "message": "JTL FFN authentication parameters are not set. Please configure the required parameters.",
                    "sticky": True,
                }
            }
        try:
            scope = "ffn.merchant.read ffn.merchant.write"
            state = secrets.token_urlsafe(16)
            self.jtl_state_secret = state
            params = {
                "response_type": "code",
                "client_id": self.jtl_client_id,
                "redirect_uri": self.jtl_redirect_uri,
                "scope": scope,
                "state": state,
            }
            return {
                'type': 'ir.actions.act_url',
                'url': f"{JTL_OAUTH_AUTHORIZE_URL}?{urlencode(params)}",
                'target': 'self'
            }
        except Exception as e:
            _logger.exception("Error while constructing authorization URL")
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": "Error",
                    "message": f"An error occurred while constructing the JTL FFN authentication URL: {str(e)}",
                    "sticky": True,
                }
            }

    # ------------------------------------------------------------------
    # OAuth tokens
    # ------------------------------------------------------------------
    _JTL_TOKEN_URL = JTL_OAUTH_TOKEN_URL
    # First key of the per-connector advisory lock (second key: connector id).
    _JTL_TOKEN_LOCK_NAMESPACE = 731100
    # After JTL rejected the refresh token, wait this long before asking
    # again, so a dead token does not send every API call to the token URL.
    _JTL_TOKEN_RETRY_AFTER = timedelta(minutes=5)

    def _compute_jtl_tokens(self):
        ids = [rec._origin.id for rec in self if rec._origin.id]
        stores = self.env['luumos.jtl.connector.token'].sudo().search([('connector_id', 'in', ids)])
        by_connector = {store.connector_id.id: store for store in stores}
        for rec in self:
            store = by_connector.get(rec._origin.id)
            rec.jtl_access_token = store.access_token if store else False
            rec.jtl_refresh_token = store.refresh_token if store else False
            rec.jtl_token_date = store.token_date if store else False
            rec.jtl_token_expiry_date = store.expiry_date if store else False
            rec.jtl_token_last_error = store.last_error if store else False
            rec.jtl_last_error_email_sent = store.last_error_email_sent if store else False

    def _jtl_token_store(self):
        """The token row of this connector (sudo), created on first use."""
        self.ensure_one()
        Store = self.env['luumos.jtl.connector.token'].sudo()
        store = Store.search([('connector_id', '=', self.id)], limit=1)
        return store or Store.create({'connector_id': self.id})

    def _jtl_token_cache_key(self):
        return ('jtl_ffn_connector_by_luumos.access_token', self.id)

    def _jtl_store_new_tokens(self, tokens):
        """Save the tokens of a new authorization (OAuth callback)."""
        self.ensure_one()
        now = fields.Datetime.now()
        expires_in = int(tokens.get('expires_in') or 3600)
        expiry = now + timedelta(seconds=max(expires_in - 60, 60))
        self._jtl_token_store().write({
            'access_token': tokens.get('access_token'),
            'refresh_token': tokens.get('refresh_token'),
            'token_date': now,
            'expiry_date': expiry,
            'last_error': False,
            'last_error_date': False,
            'last_error_email_sent': False,
            'refresh_rejected': False,
        })
        self.env.cr.cache[self._jtl_token_cache_key()] = (tokens.get('access_token'), expiry)

    def _jtl_get_access_token(self):
        """A valid access token for an API call, refreshed when expired.

        :return: the access token, or False when it could not be refreshed.
        """
        self.ensure_one()
        token, expiry = self.env.cr.cache.get(self._jtl_token_cache_key(), (None, None))
        if not token:
            token, expiry = self.jtl_access_token, self.jtl_token_expiry_date
        if token and expiry and fields.Datetime.now() < expiry:
            return token
        return self._jtl_refresh_access_token()

    def _jtl_refresh_access_token(self, rejected_token=None, force=False):
        """Return a valid access token, refreshing it at JTL only when needed.

        :param rejected_token: access token JTL just answered 401 to; a
            stored token equal to it is not reused.
        :param force: refresh even if the stored token is still valid.
        :return: the access token, or False when the refresh failed.
        """
        return self._jtl_refresh_tokens_txn(rejected_token, force)[0]

    def _jtl_refresh_tokens_txn(self, rejected_token=None, force=False):
        """Refresh the tokens in their own transaction, one job at a time.

        JTL refresh tokens are single use. Two jobs refreshing at the same
        time sent the same refresh token: JTL refused the second and we
        mailed a false "re-authorize" alarm. Worse, when the job that did
        refresh rolled back later, the new refresh token was lost after JTL
        had already spent the old one, and the connector really needed a
        new authorization. So:

        - one job at a time refreshes (session advisory lock per connector);
        - after taking the lock it re-reads the tokens and reuses a token
          another job refreshed meanwhile instead of refreshing again;
        - it works in its own transaction and commits the new tokens right
          away, so no rollback of the calling job can lose them.

        The token is handed back to the caller (and kept in the cursor
        cache): the caller's transaction cannot see the new row yet.

        :return: (access token or False, expiry or False, error text or '')
        """
        self.ensure_one()
        key = (self._JTL_TOKEN_LOCK_NAMESPACE, self.id)
        try:
            with self.env.registry.cursor() as cr:
                cr.execute("SET LOCAL lock_timeout = '45s'")
                cr.execute("SELECT pg_advisory_lock(%s, %s)", key)
                try:
                    # New transaction: its snapshot sees what the job that
                    # held the lock before us committed.
                    cr.commit()
                    env = api.Environment(cr, self.env.uid, self.env.context)
                    connector = env['luumos.jtl.connector'].sudo().browse(self.id)
                    result = connector._jtl_refresh_tokens_locked(rejected_token, force)
                    cr.commit()
                except Exception:
                    cr.rollback()
                    raise
                finally:
                    cr.execute("SELECT pg_advisory_unlock(%s, %s)", key)
                    cr.commit()
        except psycopg2.errors.LockNotAvailable:
            _logger.warning("JTL token refresh for %s: another job held the token lock "
                            "for more than 45 seconds; this call goes without a refresh.", self.name)
            return False, False, 'Another job is refreshing the token.'
        token, expiry, _error = result
        key = self._jtl_token_cache_key()
        if token:
            self.env.cr.cache[key] = (token, expiry)
        elif rejected_token and self.env.cr.cache.get(key, (None,))[0] == rejected_token:
            self.env.cr.cache.pop(key)
        return result

    def _jtl_refresh_tokens_locked(self, rejected_token=None, force=False):
        """Body of _jtl_refresh_tokens_txn; runs under the lock."""
        store = self._jtl_token_store()
        now = fields.Datetime.now()
        if (not force and store.access_token and store.expiry_date
                and now < store.expiry_date and store.access_token != rejected_token):
            return store.access_token, store.expiry_date, ''
        if (not force and store.refresh_rejected and store.last_error_date
                and now - store.last_error_date < self._JTL_TOKEN_RETRY_AFTER):
            return False, False, store.last_error or ''
        if not store.refresh_token:
            error = "No refresh token stored. Please re-authorize the JTL instance."
            self._jtl_token_refresh_failed(store, error, rejected=True)
            return False, False, error

        status, tokens, error = self._jtl_post_refresh(store.refresh_token)
        if status in (400, 401):
            # Deploy of 18.0.3.0.0: a worker still on the old code may have
            # refreshed into the old luumos.jtl.connector column after the
            # migration copied it. Try that refresh token once.
            legacy = self._jtl_legacy_refresh_token()
            if legacy and legacy != store.refresh_token:
                legacy_status, legacy_tokens, legacy_error = self._jtl_post_refresh(legacy)
                if legacy_tokens:
                    status, tokens, error = legacy_status, legacy_tokens, legacy_error
        if tokens:
            expires_in = int(tokens.get('expires_in') or 3600)
            expiry = now + timedelta(seconds=max(expires_in - 60, 60))
            store.write({
                'access_token': tokens['access_token'],
                'refresh_token': tokens.get('refresh_token') or store.refresh_token,
                'token_date': now,
                'expiry_date': expiry,
                'last_error': False,
                'last_error_date': False,
                'last_error_email_sent': False,
                'refresh_rejected': False,
            })
            return tokens['access_token'], expiry, ''
        # 400/401: JTL refused the refresh token itself. We hold the lock and
        # sent the latest refresh token, so it is really dead. Other errors
        # (network, 5xx) are retried on the next call without a mail.
        self._jtl_token_refresh_failed(store, error, rejected=status in (400, 401))
        return False, False, error

    def _jtl_post_refresh(self, refresh_token):
        """POST the refresh grant to JTL and record it in the execution log.

        :return: (HTTP status or 0, token dict or None, error text or '')
        """
        credentials = base64.b64encode(
            f"{self.jtl_client_id}:{self.jtl_client_secret}".encode()).decode()
        start = time.monotonic()
        try:
            response = requests.post(self._JTL_TOKEN_URL, data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            }, headers={
                "Authorization": f"Basic {credentials}",
                "Content-Type": "application/x-www-form-urlencoded",
            }, timeout=30)
        except requests.exceptions.RequestException as e:
            error = f"Network error: {e}"
            self._jtl_log_token_call(0, start, error)
            return 0, None, error
        tokens = None
        if response.status_code == 200:
            try:
                data = response.json()
            except ValueError:
                data = None
            if isinstance(data, dict) and data.get('access_token'):
                tokens = data
        error = '' if tokens else self._jtl_token_error_text(response)
        self._jtl_log_token_call(response.status_code, start, error)
        return response.status_code, tokens, error

    @staticmethod
    def _jtl_token_error_text(response):
        """JTL's own error and description, e.g. 'HTTP 400 invalid_grant: ...'."""
        try:
            data = response.json()
        except ValueError:
            data = None
        if isinstance(data, dict) and (data.get('error') or data.get('error_description')):
            text = ': '.join(str(part) for part in (data.get('error'), data.get('error_description')) if part)
        elif response.status_code == 200:
            text = 'no access token in the response'
        else:
            text = (response.text or response.reason or '').strip()
        return f"HTTP {response.status_code} {text}".strip()

    def _jtl_log_token_call(self, status, start, message):
        # No response passed: the body holds the tokens.
        self.env['luumos.jtl.execution.log']._record_call(
            self, 'POST', self._JTL_TOKEN_URL, status,
            int((time.monotonic() - start) * 1000), message)

    def _jtl_legacy_refresh_token(self):
        """The refresh token in the pre-18.0.3.0.0 jtl_connector column, if any."""
        self.env.cr.execute("""
            SELECT 1 FROM information_schema.columns
             WHERE table_name = 'luumos_jtl_connector' AND column_name = 'jtl_refresh_token'
        """)
        if not self.env.cr.fetchone():
            return False
        self.env.cr.execute("SELECT jtl_refresh_token FROM luumos_jtl_connector WHERE id = %s", (self.id,))
        row = self.env.cr.fetchone()
        return row and row[0] or False

    def _jtl_token_refresh_failed(self, store, error, rejected):
        """Record a failed refresh; mail the alert users only when JTL
        refused the refresh token (re-authorization needed)."""
        store.write({
            'last_error': (error or '')[:255],
            'last_error_date': fields.Datetime.now(),
            'refresh_rejected': rejected,
        })
        _logger.error("JTL token refresh failed for %s: %s", self.name, error)
        self.env['luumos.jtl.log.lines'].create([{
            'jtl_instance_id': self.id,
            'message': f'The JTL token refresh failed: {error}',
            'log_line_type': 'fail',
            'type': 'import',
        }])
        if rejected:
            self._send_token_refresh_failure_email(store, error)

    def action_jtl_refresh_token(self):
        """Refresh Token button: refresh now and say how it went."""
        self.ensure_one()
        token, _expiry, error = self._jtl_refresh_tokens_txn(force=True)
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _("JTL token"),
                'message': _("Token refreshed.") if token else _("Token refresh failed: %s", error),
                'type': 'success' if token else 'danger',
                'sticky': not token,
                'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'},
            },
        }

    def _send_token_refresh_failure_email(self, store, error_details):
        """Mail the alert users that the connector needs a new authorization
        (at most once per 24 hours of the same outage)."""
        if not self.jtl_mail_alert_users_ids:
            return
        now = fields.Datetime.now()
        last_sent = store.last_error_email_sent
        if last_sent and (now - last_sent).total_seconds() < 86400:
            return
        if not self.env['luumos.jtl.alert.config'].is_enabled('token', 'email'):
            return
        recipients = self.jtl_mail_alert_users_ids.filtered(lambda u: u.email).mapped('email')
        if not recipients:
            return
        body = Markup(
            "<p>JTL refused the refresh token of instance <strong>%s</strong>.</p>"
            "<p><strong>Error from JTL:</strong> %s</p>"
            "<p>Please re-authorize the JTL instance: open the JTL Connector "
            "configuration and click \"Authorize\".</p>"
        ) % (self.name, error_details)
        try:
            self.env['mail.mail'].sudo().create({
                'subject': f'JTL token refresh failed for instance {self.name}',
                'body_html': body,
                'email_to': ','.join(recipients),
            }).send()
            store.last_error_email_sent = now
        except Exception as mail_error:
            _logger.error("Failed to send token refresh failure email: %s", mail_error)

    def action_get_fulfiller_id(self):
        """Fetch fulfiller_id(s) from JTL FFN and store/update in instance"""
        self.ensure_one()
        try:
            endpoint = "/api/v1/merchant/fulfillers"
            response = self._make_jtl_api_call(endpoint, method="GET")
            if response.status_code == 200:
                data = response.json()
                if data.get("items"):
                    fulfiller = data["items"][0]
                    fulfiller_id = fulfiller.get("userId")
                    self.write({"jtl_fulfiller_id": fulfiller_id})
            else:
                raise ValidationError(_(f"Failed to fetch fulfillers: {response.status_code} - {response.text}"))
        except Exception as e:
            raise ValidationError(_("Error while fetching fulfiller_id: %s", e))


    def action_jtl_customer_account(self):
        """ Redirect to JTL FFN OAuth area in Customer account """
        return {
            'type': 'ir.actions.act_url',
            'url': 'https://kundencenter.jtl-software.de/oauth',
            'target': 'new',
        }

    def _get_requests_session(self):
        """
        Returns a requests.Session with retry logic configured via urllib3 Retry.
        Call this method when you need to make API calls.
        """
        session = requests.Session()

        retry_strategy = Retry(
            total=4,                    # total retries (including connect/read)
            connect=3,                  # connection-related failures
            read=3,                     # read timeout failures
            redirect=3,                 # too many redirects
            status=3,                   # retry on these status codes
            backoff_factor=1,           # 1s → 2s → 4s → 8s sleep between retries
            allowed_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
            status_forcelist=[429, 500, 502, 503, 504],
        )

        adapter = HTTPAdapter(max_retries=retry_strategy)
        session.mount("http://", adapter)
        session.mount("https://", adapter)

        session.timeout = (10, 120)   # connect=10s, read=60s

        return session

    def _make_jtl_api_call(self, endpoint, method="GET", payload=None, headers=None):
        """
        Make authenticated API call to JTL FFN.
        Automatically refreshes token if expired.
        """
        self.ensure_one()
        session = self._get_requests_session()
        # A failed refresh still sends the call: JTL answers 401 and the
        # call shows in the execution log, as before.
        token = self._jtl_get_access_token() or ''

        if endpoint.startswith("http://") or endpoint.startswith("https://"):
            url = endpoint
        else:
            base = (self.jtl_api_base_url or JTL_API_BASE_URL).rstrip('/')
            url = f"{base}/{endpoint.lstrip('/')}"

        default_headers = {
            "Authorization": f"Bearer {token}",
        }
        if headers:
            default_headers.update(headers)
        elif payload is not None and method.upper() in ["POST", "PATCH", "PUT"]:
            if "Content-Type" not in default_headers:
                default_headers["Content-Type"] = "application/json"

        _start = time.monotonic()
        try:
            if method.upper() == "GET":
                response = session.get(url, headers=default_headers)
            elif method.upper() == "POST":
                response = session.post(url, json=payload, headers=default_headers)
            elif method.upper() == "PATCH":
                response = session.patch(url, json=payload, headers=default_headers)
            elif method.upper() == "PUT":
                response = session.put(url, json=payload, headers=default_headers)
            elif method.upper() == "DELETE":
                response = session.delete(url, headers=default_headers)
            else:
                raise UserError(_("Unsupported HTTP method: %s") % method)

            # Handle 401 Unauthorized - token might be invalid
            new_token = False
            if response.status_code == 401:
                # JTL rejected the token: get another one (or adopt the one
                # another job refreshed meanwhile) and retry once.
                new_token = self._jtl_refresh_access_token(rejected_token=token)
            if new_token and new_token != token:
                default_headers["Authorization"] = f"Bearer {new_token}"
                if method.upper() == "GET":
                    response = session.get(url, headers=default_headers)
                elif method.upper() == "POST":
                    response = session.post(url, json=payload, headers=default_headers)
                elif method.upper() == "PATCH":
                    response = session.patch(url, json=payload, headers=default_headers)
                elif method.upper() == "PUT":
                    response = session.put(url, json=payload, headers=default_headers)
                elif method.upper() == "DELETE":
                    response = session.delete(url, headers=default_headers)

            duration_ms = int((time.monotonic() - _start) * 1000)
            summary = '' if response.ok else (response.text or response.reason or '')
            self.env['luumos.jtl.execution.log']._record_call(
                self, method, url, response.status_code, duration_ms, summary,
                response=response,
            )
            return response

        except requests.exceptions.RequestException as e:
            duration_ms = int((time.monotonic() - _start) * 1000)
            self.env['luumos.jtl.execution.log']._record_call(
                self, method, url, 0, duration_ms, str(e)
            )
            _logger.error("JTL API call failed: %s", str(e))
            raise UserError(_("JTL API call failed. Reason: %s") % str(e))

    @api.model
    def sync_jtl_products_cron(self):
        """
        Cron job that runs every 3 hours to sync internal products to JTL.
        It filters active, storable products that haven’t been synced with JTL.
        Only adds products that are newly created or updated since the last sync.
        Adds these products to the export queue for JTL integration.
        """
        instance = self.search([('active', '=', True)], limit=1)
        if not instance:
            _logger.warning("No active JTL connector found.")
            return
        # Delta logic: find only newly created or modified products
        domain = [('active', '=', True), ('type', '=', 'consu'),
                  ('is_storable', '=', True),
                  ('luumos_jtl_auto_product_sync', '=', True),
                  '|', ('luumos_jtl_last_sync_date', '=', False), ('luumos_jtl_needs_sync', '=', True)]
        products = self.env['product.product'].search(domain)
        if products:
            self.env['luumos.jtl.product.data.queue'].create_product_export_queue(products.ids, manual=False)
            products.write({'luumos_jtl_needs_sync': False, 'luumos_jtl_last_sync_date': fields.Datetime.now()})

    @api.model
    def jtl_fetch_product_jfsku_cron(self, max_pages_per_run=10):
        instance = self.search([('active', '=', True)], limit=1)
        if not instance:
            _logger.warning("No active JTL connector instance found.")
            return
        if instance.jtl_fetch_jfsku_product_ids:
            try:
                product_model = self.env.ref('product.model_product_product').id
                base_endpoint = '/api/v1/merchant/products'
                endpoint = instance.last_product_next_page_jfsku or f"{base_endpoint}?$orderBy=modificationInfo/createdAt&$top=50&$skip=0"
                page_count = 0
                matched_ids = []
                updates = []
                while endpoint and page_count < max_pages_per_run:
                    response = instance._make_jtl_api_call(endpoint, method="GET")
                    if response.status_code not in (200, 201):
                        _logger.error("Failed to fetch products from JTL: %s", response.text)
                        break
                    data = response.json()
                    product_items = data.get('items', [])
                    if not product_items:
                        instance.last_product_next_page_jfsku = False
                        break
                    jtl_product_map = {item.get('merchantSku'): item.get('jfsku') for item in product_items if item.get('merchantSku') and item.get('jfsku')}
                    for product in instance.jtl_fetch_jfsku_product_ids:
                        jfsku = jtl_product_map.get(product.default_code)
                        if jfsku:
                            vals = {
                                'luumos_jtl_external_id': jfsku,
                                'luumos_jtl_sync': True,
                                'luumos_jtl_last_sync_date': fields.Datetime.now()
                            }
                            if not product.luumos_jtl_initial_sync:
                                vals['luumos_jtl_initial_sync'] = fields.Datetime.now()
                            updates.append((product, vals))
                            matched_ids.append(product.id)

                    next_link = data.get("nextPageLink")
                    if next_link:
                        if next_link.startswith("http"):
                            parsed = urlparse(next_link)
                            endpoint = parsed.path + ("?" + parsed.query if parsed.query else "")
                        elif next_link.startswith("/api"):
                            endpoint = next_link
                        else:
                            endpoint = f"{base_endpoint}{next_link}"
                    else:
                        endpoint = False
                    page_count += 1

                # Apply updates in batch
                for product, vals in updates:
                    product.write(vals)
                # Remove matched products in one go
                if matched_ids:
                    instance.write({'jtl_fetch_jfsku_product_ids': [(3, pid) for pid in matched_ids]})
                instance.last_product_next_page_jfsku = endpoint or False
                if instance.jtl_fetch_jfsku_product_ids and not instance.last_product_next_page_jfsku:
                    self.env['luumos.jtl.log.lines'].create([{
                        'jtl_instance_id': instance.id,
                        'model_id': product_model,
                        'default_code': instance.jtl_fetch_jfsku_product_ids.ids,
                        'reference': ", ".join(instance.jtl_fetch_jfsku_product_ids.mapped('name')),
                        'message': f'No Match found for the products: {instance.jtl_fetch_jfsku_product_ids.mapped("name")}',
                        'log_line_type': 'fail',
                        'jtl_sync_type': 'product',
                        'type': 'import',
                    }])
                    instance.jtl_fetch_jfsku_product_ids = [(5, 0, 0)]
            except Exception as e:
                _logger.exception("Error while retrieving jfsku from JTL: %s", str(e))


    @api.model
    def jtl_product_external_sync_cron(self, max_pages_per_run=10):
        """
        Cron job that syncs product data from JTL system.
        Makes an API call to JTL, fetches product data (in chunks),
        and creates queue lines for internal processing.
        Should be scheduled or run manually.
        -Resumes from last saved nextPageLink.
        -Processes only a limited number of pages per run.
        """
        instance = self.search([('active', '=', True)], limit=1)
        if not instance:
            _logger.warning("No active JTL connector instance found.")
            return

        try:
            base_endpoint = '/api/v1/merchant/products'
            endpoint = instance.last_product_next_page or f"{base_endpoint}?$orderBy=modificationInfo/createdAt&$top=50&$skip=0"
            page_count = 0
            while endpoint and page_count < max_pages_per_run:
                _logger.info("Fetching JTL products from: %s", endpoint)
                response = instance._make_jtl_api_call(endpoint, method="GET")
                if response.status_code not in (200, 201):
                    _logger.error("Failed to fetch products from JTL: %s", response.text)
                    break

                data = response.json()
                product_items = data.get('items', [])
                if not product_items:
                    instance.last_product_next_page = False
                    cron_job_id = self.env.ref('jtl_ffn_connector_by_luumos.ir_cron_odoo_jtl_product_external_sync').id
                    cron = self.env['ir.cron'].sudo().browse(cron_job_id)
                    cron.active = False
                    break

                chunk_size = 100
                total = len(product_items)
                for i in range(0, total, chunk_size):
                    chunk = product_items[i:i + chunk_size]
                    queue = self.env['luumos.jtl.product.data.queue'].create([{
                        'jtl_instance_id': instance.id,
                        'export_type': 'cron',
                    }])

                    line_vals = [(0, 0, {
                        'jtl_instance_id': instance.id,
                        'jtl_sku': item.get('merchantSku'),
                        'jtl_product_data': json.dumps(item),
                        'jtl_product_id': False,
                        'jtl_type': 'import',
                    }) for item in chunk]
                    queue.write({'jtl_product_queue_line_ids': line_vals})

                # Get next page link and handle both absolute/relative URLs
                next_link = data.get("nextPageLink")
                if next_link:
                    if next_link.startswith("http"):
                        parsed = urlparse(next_link)
                        endpoint = parsed.path + ("?" + parsed.query if parsed.query else "")
                    elif next_link.startswith("/api"):
                        endpoint = next_link
                    else:
                        endpoint = f"{base_endpoint}{next_link}"
                else:
                    endpoint = False
                page_count += 1
            instance.last_product_next_page = endpoint or False
        except Exception:
            _logger.exception("Exception occurred in JTL product sync cron.")

    @api.model
    def _jtl_parse_utc(self, value):
        """JTL ISO timestamp ('2025-01-15T08:06:35.773+00:00' or '...Z') as a
        naive UTC datetime, or None."""
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        except ValueError:
            return None
        if parsed.tzinfo:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed

    @api.model
    def _jtl_stock_change_timestamp(self, item):
        """When a JTL stock change happened. The stocks/updates feed carries it
        in modificationInfo; fulfillerTimestamp is the old field name and no
        longer sent, which made every delta item look undated and skipped."""
        info = item.get('modificationInfo') or {}
        return self._jtl_parse_utc(
            item.get('fulfillerTimestamp') or info.get('updatedAt') or info.get('createdAt'))

    @api.model
    def _jtl_latest_stock_change_per_sku(self, stock_items):
        """One stocks/updates page lists every change; only the newest per SKU
        (highest stockVersion, then time) says what the stock is now."""
        latest = {}
        for item in stock_items:
            change = item.get('stockChangeId') or {}
            jfsku = change.get('jfsku')
            if not jfsku:
                continue
            key = (change.get('stockVersion') or 0,
                   self._jtl_stock_change_timestamp(item) or datetime.min)
            if jfsku not in latest or key >= latest[jfsku][0]:
                latest[jfsku] = (key, item)
        return [item for _key, item in latest.values()]

    def _create_stock_queue_lines(self, stock_items, instance, sync_type, method_type, delta_window_end=None):
        """
        Creates stock queue records and corresponding queue lines from provided stock data.
        :param stock_items: List of stock dictionaries received from JTL.
        :param instance: JTL connector instance (recordset of luumos.jtl.connector).
        :param sync_type: 'cron' or 'manual' to differentiate sync context.
        :param method_type: 'update' or 'manual' to control filtering logic.
        :param delta_window_end: For delta-cron created queues, the toDate of the
            delta fetch. Stored on each created queue so
            _try_advance_stock_high_water_mark can advance the instance
            high-water mark only after these queues are fully applied.
        """
        product_obj = self.env['product.product']
        quant_obj = self.env['stock.quant']
        target_loc_id = instance.jtl_stock_location_id.id
        queue_lines_batch = []
        if method_type == 'update':
            stock_items = self._jtl_latest_stock_change_per_sku(stock_items)
            jtl_ids = [item.get('stockChangeId').get('jfsku') for item in stock_items if item.get('stockChangeId', {}) and item.get('stockChangeId', {}).get('jfsku', '')]
        else:
            jtl_ids = [item.get('jfsku') for item in stock_items if item.get('jfsku')]
        products = product_obj.search([('luumos_jtl_external_id', 'in', jtl_ids)])
        product_map = {p.luumos_jtl_external_id: p for p in products}
        for item in stock_items:
            sku = ''
            if method_type == 'update':
                stock_chane_id = item.get('stockChangeId', {})
                jtl_id = stock_chane_id.get('jfsku')
            else:
                sku = item.get('merchantSku')
                jtl_id = item.get('jfsku')
            product = product_map.get(jtl_id)
            if not product:
                continue

            if method_type == 'update':
                timestamp = self._jtl_stock_change_timestamp(item)
                if not timestamp or (product.luumos_jtl_last_stock_sync_date and
                        product.luumos_jtl_last_stock_sync_date >= timestamp):
                    continue

                stock_level = item.get('stockLevel')
                # Compare on-hand at the configured JTL stock
                # location, NOT `product.qty_available`. `qty_available` is
                # Odoo's on-hand *minus outgoing reservations*, but JTL
                # `stockLevel` is pure on-hand. An outstanding picking that
                # reserved 1 unit would make the previous comparison drop a
                # legitimate update, or mask a real drift that happens to
                # match the reservation delta. Read the quant directly for a
                # location-scoped on-hand read that's apples-to-apples with
                # JTL.
                if target_loc_id:
                    quant = quant_obj.search([
                        ('location_id', '=', target_loc_id),
                        ('product_id', '=', product.id),
                    ], limit=1)
                    odoo_on_hand = quant.quantity if quant else 0.0
                    if int(odoo_on_hand) == int(stock_level or 0):
                        continue
            _logger.info(f"Added product to queue line: {product.name}")
            queue_lines_batch.append({
                'sku': sku,
                'product_id': product.id,
                'stock_data': item
            })
        chunk_size = 100
        for i in range(0, len(queue_lines_batch), chunk_size):
            chunk = queue_lines_batch[i:i + chunk_size]
            queue_vals = {
                'jtl_instance_id': instance.id,
                'sync_type': sync_type,
            }
            if delta_window_end:
                queue_vals['delta_window_end'] = delta_window_end
            queue = self.env['luumos.jtl.stock.data.queue'].create([queue_vals])
            line_vals = [
                (0, 0, {
                    'jtl_instance_id': instance.id,
                    'jtl_sku': item['sku'],
                    'jtl_stock_data': json.dumps(item['stock_data']),
                    'jtl_product_id': item['product_id'],
                    'jtl_type': 'import',
                }) for item in chunk
            ]
            queue.write({'jtl_stock_queue_line_ids': line_vals})

    def _scrap_stock_sync(self, stock_items, instance, type=None):
        one_week_ago = datetime.now() - timedelta(days=7)
        for item in stock_items:
            if type == 'update':
                stock_chane_id = item.get('stockChangeId', {})
                jfsku = stock_chane_id.get('jfsku')
            else:
                jfsku = item.get('jfsku')
            blocked_qty = item.get("stockLevelBlocked", 0.0)
            if not blocked_qty or blocked_qty <= 0:
                continue

            product = self.env['product.product'].search([('luumos_jtl_external_id', '=', jfsku)], limit=1)
            if not product:
                _logger.warning("No product found for jfsku %s", jfsku)
                continue
            if product.luumos_jtl_last_scrap_stock_update and product.luumos_jtl_last_scrap_stock_update > one_week_ago:
                continue
            scrap_vals = {
                'product_id': product.id,
                'scrap_qty': blocked_qty,
                'company_id': self.env.user.company_id.id,
                'location_id': instance.jtl_stock_location_id.id,
                'scrap_location_id': instance.jtl_scrap_location_id.id,
                'origin': _('JTL Scrap Stock'),
            }
            scrap = self.env['stock.scrap'].create(scrap_vals)
            scrap.action_validate()
            product.luumos_jtl_last_scrap_stock_update = fields.Datetime.now()

    @api.model
    def cron_stock_update_sync(self, max_pages_per_run=10):
        """
        Cron job: fetch JTL stock changes (stocks/updates delta feed) and queue them.

        A window runs from the instance high-water mark (luumos_jtl_last_stock_sync_date)
        to now - 5 min, never further back than the configured lookback
        (ir.config_parameter jtl_ffn_connector_by_luumos.stock_delta_max_lookback_days,
        default 2); older drift is the weekly stock reconciliation's job. A window
        is paged through nextChunkUrl; the page link is kept on the instance so the
        next run resumes it. The page without nextChunkUrl ends the window and
        clears the link.
        """
        instance = self.search([('active', '=', True)], limit=1)
        if not instance:
            _logger.warning("No active JTL connector found.")
            return

        try:
            base_endpoint = '/api/v1/merchant/stocks/updates'
            to_date = datetime.utcnow() - timedelta(minutes=5)
            lookback_days = int(self.env['ir.config_parameter'].sudo().get_param(
                'jtl_ffn_connector_by_luumos.stock_delta_max_lookback_days', 2) or 2)
            oldest_from = to_date - timedelta(days=lookback_days)

            endpoint = instance.last_stock_next_page or False
            if endpoint:
                saved_to = self._jtl_stock_window_end_from_url(endpoint)
                if saved_to and saved_to < oldest_from:
                    _logger.warning(
                        "JTL stock delta: dropping saved page %s, its window ended "
                        "more than %s days ago", endpoint, lookback_days)
                    endpoint = False
            if not endpoint:
                from_date = max(instance.luumos_jtl_last_stock_sync_date or oldest_from, oldest_from)
                endpoint = "%s?fromDate=%s&toDate=%s" % (
                    base_endpoint,
                    from_date.strftime('%Y-%m-%dT%H:%M:%SZ'),
                    to_date.strftime('%Y-%m-%dT%H:%M:%SZ'))

            page_count = 0
            finished_window_end = False
            while endpoint and page_count < max_pages_per_run:
                _logger.info("Fetching JTL stock from: %s", endpoint)
                response = instance._make_jtl_api_call(endpoint, method="GET")
                if response.status_code not in (200, 201):
                    # Keep the page link: the next run retries the same page.
                    _logger.error("Failed to fetch stock from JTL: %s", response.text)
                    break

                data = response.json()
                window_end = (self._jtl_parse_utc(data.get('to'))
                              or self._jtl_stock_window_end_from_url(endpoint)
                              or to_date)
                stock_items = data.get("data") or []
                if stock_items:
                    # The queue carries the window's end so the
                    # high-water mark only moves once its lines are applied.
                    self._create_stock_queue_lines(
                        stock_items, instance, sync_type='cron', method_type='update',
                        delta_window_end=window_end,
                    )
                    self._scrap_stock_sync(stock_items, instance, type='update')

                next_link = data.get("nextChunkUrl") or ''
                page_count += 1
                if not next_link:
                    endpoint = False
                    finished_window_end = window_end
                elif next_link.startswith("http") or next_link.startswith("/api"):
                    endpoint = next_link
                else:
                    endpoint = f"{base_endpoint}{next_link}"

            instance.last_stock_next_page = endpoint or False
            if finished_window_end:
                instance._advance_stock_mark_if_nothing_pending(finished_window_end)
        except Exception:
            _logger.exception("Exception occurred in JTL stock sync cron.")

    @api.model
    def _jtl_stock_window_end_from_url(self, url):
        """toDate of a stocks/updates page link, as naive UTC, or None."""
        values = parse_qs(urlparse(url).query).get('toDate') or []
        return self._jtl_parse_utc(values[0]) if values else None

    def _advance_stock_mark_if_nothing_pending(self, window_end):
        """A fully fetched window that queued nothing (no changes, or every
        change already matches Odoo) has no queue to complete, so
        _try_advance_stock_high_water_mark never sees it. Move the mark to its
        end when no delta queue up to that end is still open."""
        self.ensure_one()
        open_queue = self.env['luumos.jtl.stock.data.queue'].search_count([
            ('jtl_instance_id', '=', self.id),
            ('state', '!=', 'completed'),
            ('delta_window_end', '!=', False),
            ('delta_window_end', '<=', window_end),
        ])
        if open_queue:
            return
        if not self.luumos_jtl_last_stock_sync_date or window_end > self.luumos_jtl_last_stock_sync_date:
            self.luumos_jtl_last_stock_sync_date = window_end

    def _try_advance_stock_high_water_mark(self):
        """Advance instance.luumos_jtl_last_stock_sync_date to
        the max delta_window_end across our completed queues, but only if no
        earlier-window queue is still un-completed. Called from
        luumos.jtl.stock.data.queue.line.jtl_process_stock_queue_lines after each
        processing tick, so the mark advances atomically with successful apply.

        Rationale — if we advance past a window that still contains
        un-applied lines, the next delta fetch queries JTL with a fromDate
        that's already past those SKUs' fulfillerTimestamps, and JTL never
        reports them again (silent hole). By holding the mark back until
        every earlier delta window is fully applied, failed queue lines
        continue to receive retries from jtl_process_stock_queue_lines' own
        state filter AND the mark stays honest about our real freshness.
        """
        for instance in self:
            queue_model = self.env['luumos.jtl.stock.data.queue']
            # Earliest un-completed queue with a delta_window_end — if any
            # exists, it caps how far we can advance. We never advance past
            # such a queue's window_end, so its associated SKUs stay
            # re-fetchable on the next delta fetch (fromDate <= this).
            earliest_blocker = queue_model.search([
                ('jtl_instance_id', '=', instance.id),
                ('state', '!=', 'completed'),
                ('delta_window_end', '!=', False),
            ], order='delta_window_end asc', limit=1)
            cap = earliest_blocker.delta_window_end if earliest_blocker else False

            # Candidate mark = latest completed-queue window_end that is
            # <= cap (or unbounded if no blocker exists).
            done_domain = [
                ('jtl_instance_id', '=', instance.id),
                ('state', '=', 'completed'),
                ('delta_window_end', '!=', False),
            ]
            if cap:
                done_domain.append(('delta_window_end', '<', cap))
            candidate = queue_model.search(done_domain, order='delta_window_end desc', limit=1)
            if not candidate:
                continue
            new_mark = candidate.delta_window_end
            current = instance.luumos_jtl_last_stock_sync_date
            if new_mark and (not current or new_mark > current):
                instance.luumos_jtl_last_stock_sync_date = new_mark
                _logger.info(
                    "Advanced instance.luumos_jtl_last_stock_sync_date "
                    "to %s (from queue %s)", new_mark, candidate.name,
                )

    @api.model
    def action_sweep_stale_stock(self, batch_size=None):
        """Feature A: re-pull JTL stock for products whose
        product.luumos_jtl_last_stock_sync_date is NULL or older than the configured
        threshold, bounded batch, enqueue via the existing queue path.

        Complements the delta cron (which can silently miss SKUs when JTL's
        delta feed drops events or when a queue-line apply fails). The
        product-level luumos_jtl_last_stock_sync_date is only set on successful apply
        (models/jtl_stock_data_queue.py:163) so it's a trustworthy staleness
        signal. This sweep is the safety net for the tail.

        Never advances instance.luumos_jtl_last_stock_sync_date — the delta chain
        stays in charge of that. Never touches lines that are
        already enqueued for the same SKU (idempotent).
        """
        instance = self.search([('active', '=', True)], limit=1)
        if not instance:
            _logger.warning("Staleness sweep: no active JTL connector found.")
            return

        threshold_days = instance.jtl_stock_staleness_days or 7
        limit = batch_size or instance.jtl_stock_staleness_batch_size or 100
        product_obj = self.env['product.product']

        # Candidate selection: NULL luumos_jtl_last_stock_sync_date FIRST (max
        # staleness — never synced), then oldest by date. Odoo's ORM doesn't
        # give us NULLS FIRST on an ASC sort (PostgreSQL default is
        # NULLS LAST), so we do two bounded searches and merge.
        never_synced = product_obj.search([
            ('luumos_jtl_external_id', '!=', False),
            ('luumos_jtl_last_stock_sync_date', '=', False),
        ], limit=limit)
        remaining = limit - len(never_synced)
        if remaining > 0:
            cutoff = fields.Datetime.now() - timedelta(days=threshold_days)
            oldest = product_obj.search([
                ('luumos_jtl_external_id', '!=', False),
                ('luumos_jtl_last_stock_sync_date', '<', cutoff),
            ], order='luumos_jtl_last_stock_sync_date asc', limit=remaining)
            candidates = never_synced | oldest
        else:
            candidates = never_synced

        if not candidates:
            _logger.info("Staleness sweep: no candidates (threshold=%d days).", threshold_days)
            return

        # Idempotency: skip SKUs already in an unresolved queue-line so we
        # don't stack duplicate work.
        line_model = self.env['luumos.jtl.stock.data.queue.line']
        already_enqueued = line_model.search([
            ('jtl_product_id', 'in', candidates.ids),
            ('state', 'in', ['draft', 'failed']),
            ('jtl_stock_queue_id.state', 'in', ['draft', 'partially_completed']),
        ]).mapped('jtl_product_id.id')
        candidates = candidates.filtered(lambda p: p.id not in set(already_enqueued))

        if not candidates:
            _logger.info(
                "Staleness sweep: all %d stale candidates already enqueued — nothing to do.",
                len(already_enqueued),
            )
            return

        # Fetch per-SKU (JTL OData $filter). Rate-limit aware: any 429
        # aborts the rest of this run and picks up on the next tick.
        fetched_items = []
        rate_limited = False
        api_failed = 0
        not_found = 0
        for product in candidates:
            jfsku = (product.luumos_jtl_external_id or '').replace("'", "''")  # OData escape
            if not jfsku:
                continue
            endpoint = f"/api/v1/merchant/stocks?$filter=jfsku eq '{jfsku}'"
            try:
                resp = instance._make_jtl_api_call(endpoint, method="GET")
            except Exception:
                _logger.exception("Staleness sweep: exception fetching jfsku %s", jfsku)
                api_failed += 1
                continue
            if resp.status_code == 429:
                _logger.warning("Staleness sweep: JTL 429 rate-limited — backing off, retry next tick.")
                rate_limited = True
                break
            if resp.status_code not in (200, 201):
                _logger.warning(
                    "Staleness sweep: JTL returned %s for jfsku %s: %s",
                    resp.status_code, jfsku, (resp.text or '')[:200],
                )
                api_failed += 1
                continue
            items = (resp.json() or {}).get("items", [])
            if items:
                fetched_items.extend(items)
            else:
                not_found += 1

        # Enqueue via the existing path. method_type='manual' takes the
        # non-'update' branch of _create_stock_queue_lines which skips the
        # delta-side filters — correct for a full-snapshot per-SKU refresh.
        # sync_type='cron' since this is a scheduled sweep.
        # No delta_window_end — this queue isn't part of the delta chain
        # and must not participate in high-water-mark advancement.
        enqueued = 0
        if fetched_items:
            self._create_stock_queue_lines(
                fetched_items, instance, sync_type='cron', method_type='manual',
            )
            enqueued = len(fetched_items)

        summary = (
            f"Staleness sweep: threshold={threshold_days}d, "
            f"batch={limit}, candidates={len(candidates)}, enqueued={enqueued}, "
            f"not_found={not_found}, api_failed={api_failed}, "
            f"rate_limited={'yes' if rate_limited else 'no'}."
        )
        _logger.info(summary)
        instance.message_post(body=Markup(f"<p>{summary}</p>"))

    @api.model
    def action_manual_complete_stock_sync(self, max_pages_per_run=20):
        """
        Manual trigger to completely sync all stock data from JTL.
        Bypasses delta filtering and loads full dataset into queue.
        """
        instance = self.search([('active', '=', True)], limit=1)
        if not instance:
            _logger.warning("No active JTL connector found.")
            return

        try:
            base_endpoint = '/api/v1/merchant/stocks'
            endpoint = instance.last_stock_next_page or f"{base_endpoint}?$orderBy=modificationInfo/createdAt&$top=50&$skip=0"
            page_count = 0

            while endpoint and page_count < max_pages_per_run:
                _logger.info("Manually fetching JTL stock from: %s", endpoint)
                response = instance._make_jtl_api_call(endpoint, method="GET")

                if response.status_code not in (200, 201):
                    _logger.error("Manual stock sync failed from JTL: %s", response.text)
                    break

                data = response.json()
                stock_items = data.get("items", [])
                if stock_items:
                    self._create_stock_queue_lines(stock_items, instance, sync_type='manual', method_type='manual')
                else:
                    _logger.info("No more stock items found.")
                    instance.last_stock_next_page = False
                    break
                # Handle next page link
                next_link = data.get("nextPageLink")
                if next_link:
                    if next_link.startswith("http"):
                        endpoint = next_link
                    elif next_link.startswith("/api"):
                        endpoint = next_link
                    else:
                        endpoint = f"{base_endpoint}{next_link}"
                else:
                    endpoint = False
                page_count += 1
            instance.last_stock_next_page = endpoint or False
        except Exception:
            _logger.exception("Exception occurred in manual complete stock sync.")

    def _reconcile_fetch_full_jtl_stock(self, instance, max_pages=200):
        """Pull the full JTL stock snapshot into a dict
        keyed by jfsku. Returns {jfsku: {'stockLevel': ..., 'stockLevelReserved': ...,
        'merchantSku': ...}}. Uses the same paged /api/v1/merchant/stocks endpoint
        as action_manual_complete_stock_sync ($select is not
        reliable on this endpoint — pull full items). Never mutates state; safe to
        call repeatedly for report vs apply."""
        by_jfsku = {}
        endpoint = f"/api/v1/merchant/stocks?$orderBy=modificationInfo/createdAt&$top=100&$skip=0"
        base_endpoint = '/api/v1/merchant/stocks'
        pages = 0
        while endpoint and pages < max_pages:
            resp = instance._make_jtl_api_call(endpoint, method="GET")
            if resp.status_code not in (200, 201):
                _logger.error("Reconcile fetch failed on page %d: %s - %s",
                              pages, resp.status_code, (resp.text or '')[:200])
                break
            data = resp.json() or {}
            for item in data.get("items", []):
                jfsku = item.get("jfsku")
                if not jfsku:
                    continue
                by_jfsku[jfsku] = {
                    'stockLevel': item.get('stockLevel') or 0,
                    'stockLevelReserved': item.get('stockLevelReserved') or 0,
                    'merchantSku': item.get('merchantSku') or '',
                }
            next_link = data.get("nextPageLink")
            if not next_link:
                endpoint = False
            elif next_link.startswith("http") or next_link.startswith("/api"):
                endpoint = next_link
            else:
                endpoint = f"{base_endpoint}{next_link}"
            pages += 1
        return by_jfsku

    def _reconcile_fetch_odoo_stock(self, instance):
        """Read Odoo location-scoped quants for every
        product with a luumos_jtl_external_id set. Returns {jfsku: {'product_id': id,
        'product_name': ..., 'default_code': ..., 'quantity': on-hand,
        'reserved_quantity': reserved, 'last_sync': datetime, 'standard_price': ...}}.
        Hard-scoped to instance.jtl_stock_location_id (the JTL stock
        location); its child locations are excluded because we compare/write on
        that location exactly. Never touches other warehouses' locations."""
        loc_id = instance.jtl_stock_location_id.id
        if not loc_id:
            raise UserError(_("Cannot reconcile — jtl_stock_location_id is not configured on the JTL Connector instance."))
        products = self.env['product.product'].search([('luumos_jtl_external_id', '!=', False)])
        by_jfsku = {}
        for product in products:
            quant = self.env['stock.quant'].search([
                ('location_id', '=', loc_id),
                ('product_id', '=', product.id),
            ], limit=1)
            by_jfsku[product.luumos_jtl_external_id] = {
                'product_id': product.id,
                'product_name': product.display_name,
                'default_code': product.default_code or '',
                'quantity': quant.quantity if quant else 0.0,
                'reserved_quantity': quant.reserved_quantity if quant else 0.0,
                'last_sync': product.luumos_jtl_last_stock_sync_date,
                'standard_price': product.standard_price or 0.0,
            }
        return by_jfsku

    @staticmethod
    def _reconcile_pending_shipping_status_set(instance):
        """Parse ``jtl_reconcile_pending_shipping_statuses`` into
        a set of lower-cased tokens. Empty set = no status discriminator."""
        raw = instance.jtl_reconcile_pending_shipping_statuses or ''
        return {tok.strip().lower() for tok in raw.split(',') if tok.strip()}

    def _reconcile_pending_inbound_product_ids(self, instance):
        """Return the set of product.product ids that
        have any open (state not in done/cancel) stock.picking whose
        picking_type_id is in instance.jtl_reconcile_exclude_picking_type_ids
        AND whose location_dest_id == instance.jtl_stock_location_id
        AND whose cached ``luumos_jtl_shipping_status`` is one of
        instance.jtl_reconcile_pending_shipping_statuses — i.e. JTL already
        holds the units. A receipt JTL is still expecting (`Pending`) is not
        in-flight: its drift is real and stays visible.

        These SKUs are in-flight — JTL already reflects the received/moved
        units, but Odoo has not yet validated the picking, so
        `delta = jtl - odoo > 0` looks like drift when it isn't. Feature B
        apply MUST NOT write to them or units would be double-counted once
        the pending picking validates. See _reconcile_build_diff for the
        bucketing.

        Returns empty set if no exclusion picking types are configured —
        backward-compatible (report will over-count drift until the
        config is populated, but never crashes)."""
        exclude_type_ids = instance.jtl_reconcile_exclude_picking_type_ids.ids
        if not exclude_type_ids:
            return set()
        loc_id = instance.jtl_stock_location_id.id
        if not loc_id:
            return set()
        pending = self.env['stock.picking'].search([
            ('state', 'not in', ('done', 'cancel')),
            ('picking_type_id', 'in', exclude_type_ids),
            ('location_dest_id', '=', loc_id),
        ])
        status_set = self._reconcile_pending_shipping_status_set(instance)
        if status_set:
            pending = pending.filtered(
                lambda p: (p.luumos_jtl_shipping_status or '').strip().lower() in status_set)
        return set(pending.move_ids_without_package.mapped('product_id').ids)

    def _reconcile_build_diff(self, jtl_by_jfsku, odoo_by_jfsku, staleness_days,
                              pending_inbound_product_ids=None):
        """Pure diff logic — no I/O. Returns
        (rows, totals) where rows is a list of dicts (one per SKU) and
        totals is a dict with count-per-bucket + net delta / units short /
        over / value at risk (cost price, company currency). Split out from action_reconcile_stock_dry_run so
        Feature B apply can reuse the same diff without
        re-fetching.

        If pending_inbound_product_ids is a non-empty set,
        SKUs whose Odoo product.id is in it are bucketed as
        `pending_inbound` instead of drift/stale/ok. They contribute to
        the CSV (so the count is visible) but NOT to net_delta /
        units_short / units_over / value_at_risk — measuring drift is
        meaningless while inventory is in-flight."""
        cutoff = fields.Datetime.now() - timedelta(days=staleness_days or 7)
        if pending_inbound_product_ids is None:
            pending_inbound_product_ids = set()
        rows = []
        totals = {
            'count_ok': 0, 'count_drift': 0, 'count_stale': 0,
            'count_jtl_not_in_odoo': 0, 'count_pending_inbound': 0,
            'net_delta': 0.0, 'units_short': 0.0, 'units_over': 0.0,
            'value_at_risk': 0.0,
        }
        # union of jfskus, sorted so the CSV is stable across runs
        all_jfskus = sorted(set(jtl_by_jfsku) | set(odoo_by_jfsku))
        for jfsku in all_jfskus:
            jtl = jtl_by_jfsku.get(jfsku)
            odoo = odoo_by_jfsku.get(jfsku)
            if jtl and not odoo:
                # jfsku in JTL, no matching Odoo product
                totals['count_jtl_not_in_odoo'] += 1
                rows.append({
                    'jfsku': jfsku,
                    'merchantSku': jtl['merchantSku'],
                    'product_name': '',
                    'jtl_stockLevel': jtl['stockLevel'],
                    'jtl_stockLevelReserved': jtl['stockLevelReserved'],
                    'jtl_available': jtl['stockLevel'] - jtl['stockLevelReserved'],
                    'odoo_quantity': '',
                    'odoo_reserved': '',
                    'odoo_available': '',
                    'delta': '',
                    'last_sync_date': '',
                    'bucket': 'jtl_not_in_odoo',
                    'standard_price': '',
                    'value_at_risk': '',
                })
                continue
            if not jtl:
                # Product exists in Odoo with luumos_jtl_external_id but JTL doesn't
                # have this jfsku — silently skip (this is an Odoo-side data
                # cleanup problem, not a stock drift problem).
                continue
            jtl_available = (jtl['stockLevel'] or 0) - (jtl['stockLevelReserved'] or 0)
            odoo_available = (odoo['quantity'] or 0.0) - (odoo['reserved_quantity'] or 0.0)
            delta = jtl_available - odoo_available
            # The pending_inbound bucket takes precedence over the
            # drift/stale/ok classification. If the SKU has any open
            # inbound picking to jtl_stock_location_id via an excluded
            # picking type, we cannot reliably measure drift — JTL already
            # reflects the received units, Odoo hasn't validated yet.
            # Bucketed, shown in CSV, but skipped by totals and apply.
            if odoo['product_id'] in pending_inbound_product_ids:
                bucket = 'pending_inbound'
                totals['count_pending_inbound'] += 1
            # Bucketing: drift + stale are refinements
            # of "mismatch". ok = no mismatch.
            elif int(jtl_available) == int(odoo_available):
                bucket = 'ok'
                totals['count_ok'] += 1
            else:
                is_stale = not odoo['last_sync'] or odoo['last_sync'] < cutoff
                bucket = 'stale' if is_stale else 'drift'
                if bucket == 'stale':
                    totals['count_stale'] += 1
                else:
                    totals['count_drift'] += 1
                totals['net_delta'] += delta
                if delta > 0:
                    totals['units_short'] += delta
                else:
                    totals['units_over'] += -delta
                totals['value_at_risk'] += abs(delta) * (odoo['standard_price'] or 0.0)
            rows.append({
                'jfsku': jfsku,
                'merchantSku': jtl['merchantSku'],
                'product_name': odoo['product_name'],
                'jtl_stockLevel': jtl['stockLevel'],
                'jtl_stockLevelReserved': jtl['stockLevelReserved'],
                'jtl_available': jtl_available,
                'odoo_quantity': odoo['quantity'],
                'odoo_reserved': odoo['reserved_quantity'],
                'odoo_available': odoo_available,
                'delta': delta,
                'last_sync_date': (odoo['last_sync'].strftime('%Y-%m-%d %H:%M:%S')
                                    if odoo['last_sync'] else ''),
                'bucket': bucket,
                'standard_price': odoo['standard_price'],
                'value_at_risk': abs(delta) * (odoo['standard_price'] or 0.0)
                                if bucket in ('drift', 'stale') else '',
            })
        # Sort: drifts+stales first (by |delta| desc — actionable),
        # then pending_inbound (informational, excluded from apply),
        # then jtl_not_in_odoo, then ok (spot-check tail).
        def _sort_key(r):
            bucket_pri = {'stale': 0, 'drift': 1, 'pending_inbound': 2,
                          'jtl_not_in_odoo': 3, 'ok': 4}
            delta_abs = abs(r['delta']) if isinstance(r.get('delta'), (int, float)) else 0
            return (bucket_pri.get(r['bucket'], 5), -delta_abs)
        rows.sort(key=_sort_key)
        return rows, totals

    def action_reconcile_stock_dry_run(self):
        """Feature B (report half): fetch full JTL stock,
        diff against Odoo location-18 (jtl_stock_location_id) quants, emit
        a per-SKU CSV attachment + chatter summary on the connector. NO
        writes.

        Also exposed as scheduled action ir_cron_jtl_stock_reconcile_dry_run
        (weekly, active=False by default) so the drift can be trended over
        time.

        The apply half reuses the same diff to write corrections via
        inventory adjustment.
        """
        self.ensure_one() if self else None
        instance = self if self else self.search([('active', '=', True)], limit=1)
        if not instance:
            _logger.warning("Reconcile dry-run: no active JTL connector found.")
            return
        if len(instance) > 1:
            instance = instance[0]

        _logger.info("Reconcile dry-run starting for instance %s", instance.name)
        jtl_by_jfsku = self._reconcile_fetch_full_jtl_stock(instance)
        odoo_by_jfsku = self._reconcile_fetch_odoo_stock(instance)
        pending_inbound_product_ids = self._reconcile_pending_inbound_product_ids(instance)
        rows, totals = self._reconcile_build_diff(
            jtl_by_jfsku, odoo_by_jfsku,
            staleness_days=instance.jtl_stock_staleness_days,
            pending_inbound_product_ids=pending_inbound_product_ids,
        )

        # Build CSV
        csv_buf = io.StringIO()
        cols = [
            'jfsku', 'merchantSku', 'product_name',
            'jtl_stockLevel', 'jtl_stockLevelReserved', 'jtl_available',
            'odoo_quantity', 'odoo_reserved', 'odoo_available',
            'delta', 'last_sync_date', 'bucket', 'standard_price', 'value_at_risk',
        ]
        writer = csv.DictWriter(csv_buf, fieldnames=cols, extrasaction='ignore')
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
        csv_bytes = csv_buf.getvalue().encode('utf-8')

        stamp = fields.Datetime.now().strftime('%Y-%m-%d_%H%M')
        attachment_name = f"jtl_stock_reconcile_{stamp}.csv"
        attachment = self.env['ir.attachment'].create({
            'name': attachment_name,
            'type': 'binary',
            'datas': base64.b64encode(csv_bytes),
            'res_model': 'luumos.jtl.connector',
            'res_id': instance.id,
            'mimetype': 'text/csv',
        })

        # Chatter summary — compact HTML, totals + top-10 |delta| SKUs
        top10 = [r for r in rows if r['bucket'] in ('stale', 'drift')][:10]
        top10_html = ''.join(
            f"<tr><td>{r['jfsku']}</td><td>{r['merchantSku']}</td>"
            f"<td>{r['jtl_available']}</td><td>{r['odoo_available']}</td>"
            f"<td>{r['delta']:+g}</td><td>{r['bucket']}</td></tr>"
            for r in top10
        )
        currency = instance.env.company.currency_id.name
        summary = (
            f"<h4>JTL↔Odoo Stock Reconciliation — dry-run</h4>"
            f"<p><b>Scanned:</b> JTL {len(jtl_by_jfsku)} SKUs · Odoo (with jfsku) {len(odoo_by_jfsku)} SKUs</p>"
            f"<ul>"
            f"<li><b>ok:</b> {totals['count_ok']}</li>"
            f"<li><b>drift</b> (mismatch, product fresh &lt; {instance.jtl_stock_staleness_days or 7}d): {totals['count_drift']}</li>"
            f"<li><b>stale</b> (mismatch, product stale ≥ {instance.jtl_stock_staleness_days or 7}d): {totals['count_stale']}</li>"
            f"<li><b>pending_inbound</b> (in-flight to jtl_stock_location with JTL status in [{instance.jtl_reconcile_pending_shipping_statuses or 'any'}] — excluded from drift/apply): {totals['count_pending_inbound']}</li>"
            f"<li><b>jtl_not_in_odoo:</b> {totals['count_jtl_not_in_odoo']}</li>"
            f"</ul>"
            f"<p><b>Net delta (JTL − Odoo):</b> {totals['net_delta']:+.0f} · "
            f"<b>Units short (Odoo &lt; JTL):</b> {totals['units_short']:.0f} · "
            f"<b>Units over (Odoo &gt; JTL):</b> {totals['units_over']:.0f} · "
            f"<b>Value at risk ({currency}):</b> {totals['value_at_risk']:.2f}</p>"
        )
        if top10:
            summary += (
                f"<p><b>Top-10 |delta| (drift + stale):</b></p>"
                f"<table border='1' cellpadding='4'>"
                f"<tr><th>jfsku</th><th>merchantSku</th><th>JTL avail</th>"
                f"<th>Odoo avail</th><th>Δ</th><th>bucket</th></tr>"
                f"{top10_html}</table>"
            )
        summary += f"<p><i>Full report attached: {attachment_name}</i></p>"

        instance.message_post(
            body=Markup(summary),
            attachment_ids=[attachment.id],
        )
        _logger.info(
            "Reconcile dry-run complete: ok=%d drift=%d stale=%d jtl_not_in_odoo=%d "
            "net_delta=%+.0f units_short=%.0f units_over=%.0f value at risk=%.2f — attachment id=%d",
            totals['count_ok'], totals['count_drift'], totals['count_stale'],
            totals['count_jtl_not_in_odoo'], totals['net_delta'],
            totals['units_short'], totals['units_over'], totals['value_at_risk'],
            attachment.id,
        )
        return {
            'type': 'ir.actions.act_url',
            'url': f'/web/content/{attachment.id}?download=true',
            'target': 'new',
        }

    def action_reconcile_stock_apply(self, dry_run=False):
        """Feature B (apply half): re-run the reconciliation
        diff (identical to the dry-run) then WRITE corrections for
        the drift + stale buckets via inventory adjustment through the
        module's shared _jtl_apply_stock_quant helper (same helper the
        normal queue processor uses — no divergence in write semantics).

        Hard-scoped to instance.jtl_stock_location_id — never touches other
        locations. Apply target is on-hand = JTL stockLevel; Odoo
        re-derives available by subtracting its own reservations.

        Explicit-only: triggered by the manual
        button on the connector form, OR by the weekly cron which no-ops
        unless jtl_stock_reconcile_auto_apply is True on the instance.

        Passing dry_run=True delegates to action_reconcile_stock_dry_run
        so this method is safe to wire as a single entrypoint for both
        preview + write.
        """
        if dry_run:
            return self.action_reconcile_stock_dry_run()

        instance = self if self else self.search([('active', '=', True)], limit=1)
        if not instance:
            _logger.warning("Reconcile apply: no active JTL connector found.")
            return
        if len(instance) > 1:
            instance = instance[0]

        loc_id = instance.jtl_stock_location_id.id
        if not loc_id:
            raise UserError(_("Cannot apply reconcile — jtl_stock_location_id is not configured on the JTL Connector instance."))

        _logger.info("Reconcile apply starting for instance %s", instance.name)
        jtl_by_jfsku = self._reconcile_fetch_full_jtl_stock(instance)
        odoo_by_jfsku = self._reconcile_fetch_odoo_stock(instance)
        pending_inbound_product_ids = self._reconcile_pending_inbound_product_ids(instance)
        rows, totals = self._reconcile_build_diff(
            jtl_by_jfsku, odoo_by_jfsku,
            staleness_days=instance.jtl_stock_staleness_days,
            pending_inbound_product_ids=pending_inbound_product_ids,
        )

        # Only touch drift + stale (both are "mismatch, actionable").
        # Never touch jtl_not_in_odoo (that's a human decision — see the
        # dry-run report). Never touch ok (idempotent no-op).
        write_candidates = [r for r in rows if r['bucket'] in ('drift', 'stale')]
        batch_size = instance.jtl_stock_reconcile_batch_size or 500
        write_candidates = write_candidates[:batch_size]

        line_model = self.env['luumos.jtl.stock.data.queue.line']
        reason = f"JTL reconcile {fields.Date.today().isoformat()}"
        attempted = 0
        applied = 0
        did_not_take = 0
        errors = 0
        write_rows = []
        product_model = self.env['product.product']

        for r in write_candidates:
            attempted += 1
            odoo_data = odoo_by_jfsku.get(r['jfsku'])
            if not odoo_data:
                # Shouldn't happen (drift/stale bucket implies odoo side present)
                errors += 1
                write_rows.append({**r, 'applied': 'error', 'odoo_after': '',
                                    'note': 'odoo product missing during apply'})
                continue
            product = product_model.browse(odoo_data['product_id'])
            if not product.exists():
                errors += 1
                write_rows.append({**r, 'applied': 'error', 'odoo_after': '',
                                    'note': 'product deleted between diff and apply'})
                continue
            target_on_hand = r['jtl_stockLevel'] or 0
            # The helper keeps on-hand at the JTL-synced reserve;
            # verify against that effective target.
            target_on_hand = max(target_on_hand, line_model._jtl_synced_reserved_qty(product, loc_id))
            # Explicit commit/rollback per row. A savepoint
            # approach doesn't work because `action_apply_inventory`
            # internally triggers stock.move creation / _action_done cascade
            # that manipulates the transaction (savepoint gets destroyed
            # from inside the `with` block — RELEASE SAVEPOINT then fails,
            # transaction stays poisoned, next iteration's product.exists()
            # raises InFailedSqlTransaction). Reliable fix: each row is its
            # own mini-transaction. commit() after a successful write
            # persists it; rollback() in the except block clears any poison
            # from a failed write before the next iteration's SELECT runs.
            try:
                quant = line_model._jtl_apply_stock_quant(
                    product, target_on_hand, loc_id, reason=reason,
                )
                # Re-read the quant to verify the write took.
                quant.invalidate_recordset()
                after_qty = quant.quantity
                if int(after_qty) == int(target_on_hand):
                    applied += 1
                    product.luumos_jtl_last_stock_sync_date = fields.Datetime.now()
                    write_rows.append({**r, 'applied': 'yes',
                                        'odoo_after': after_qty, 'note': ''})
                else:
                    did_not_take += 1
                    write_rows.append({**r, 'applied': 'no',
                                        'odoo_after': after_qty,
                                        'note': f'Quant re-read {after_qty} != target {target_on_hand}'})
                # Persist this row's write (or the state flag on the
                # did_not_take branch) before the next iteration, so an
                # exception on any later row can't roll it back.
                self.env.cr.commit()
            except Exception as e:
                errors += 1
                _logger.exception("Reconcile apply failed for jfsku %s", r['jfsku'])
                # Clear the poisoned transaction so the next iteration's
                # SELECT (product.exists) doesn't raise InFailedSqlTransaction.
                self.env.cr.rollback()
                write_rows.append({**r, 'applied': 'error', 'odoo_after': '',
                                    'note': str(e)[:200]})

        # CSV — same base columns as dry-run + applied / odoo_after / note
        csv_buf = io.StringIO()
        cols = [
            'jfsku', 'merchantSku', 'product_name',
            'jtl_stockLevel', 'jtl_stockLevelReserved', 'jtl_available',
            'odoo_quantity', 'odoo_reserved', 'odoo_available',
            'delta', 'last_sync_date', 'bucket', 'standard_price', 'value_at_risk',
            'applied', 'odoo_after', 'note',
        ]
        writer = csv.DictWriter(csv_buf, fieldnames=cols, extrasaction='ignore')
        writer.writeheader()
        for row in write_rows:
            writer.writerow(row)
        csv_bytes = csv_buf.getvalue().encode('utf-8')

        stamp = fields.Datetime.now().strftime('%Y-%m-%d_%H%M')
        attachment_name = f"jtl_stock_reconcile_APPLY_{stamp}.csv"
        attachment = self.env['ir.attachment'].create({
            'name': attachment_name,
            'type': 'binary',
            'datas': base64.b64encode(csv_bytes),
            'res_model': 'luumos.jtl.connector',
            'res_id': instance.id,
            'mimetype': 'text/csv',
        })

        top10 = write_rows[:10]
        top10_html = ''.join(
            f"<tr><td>{r['jfsku']}</td><td>{r.get('applied','?')}</td>"
            f"<td>{r.get('jtl_stockLevel','')}</td><td>{r.get('odoo_quantity','')}</td>"
            f"<td>{r.get('odoo_after','')}</td><td>{r.get('note','')[:80]}</td></tr>"
            for r in top10
        )
        summary = (
            f"<h4>JTL↔Odoo Stock Reconciliation — <b>APPLY</b></h4>"
            f"<p><b>Attempted:</b> {attempted} · <b>Applied:</b> {applied} · "
            f"<b>Did not take:</b> {did_not_take} · <b>Errors:</b> {errors}</p>"
            f"<p><b>Batch cap:</b> {batch_size} · "
            f"<b>Total drift+stale before batch:</b> "
            f"{totals['count_drift'] + totals['count_stale']}</p>"
        )
        if top10:
            summary += (
                f"<p><b>Top-10 writes:</b></p>"
                f"<table border='1' cellpadding='4'>"
                f"<tr><th>jfsku</th><th>applied</th><th>JTL target</th>"
                f"<th>Odoo before</th><th>Odoo after</th><th>note</th></tr>"
                f"{top10_html}</table>"
            )
        summary += f"<p><i>Full apply report attached: {attachment_name}</i></p>"

        instance.message_post(
            body=Markup(summary),
            attachment_ids=[attachment.id],
        )
        _logger.info(
            "Reconcile apply complete: attempted=%d applied=%d did_not_take=%d errors=%d "
            "(batch cap %d of %d drift+stale) — attachment id=%d",
            attempted, applied, did_not_take, errors, batch_size,
            totals['count_drift'] + totals['count_stale'], attachment.id,
        )
        return {
            'type': 'ir.actions.act_url',
            'url': f'/web/content/{attachment.id}?download=true',
            'target': 'new',
        }

    @api.model
    def _cron_reconcile_stock_apply(self):
        """Cron entry — no-ops unless jtl_stock_reconcile_auto_apply
        is True on the instance. Explicit-only default,
        so writes have to be enabled intentionally."""
        for instance in self.search([('active', '=', True), ('jtl_stock_reconcile_auto_apply', '=', True)]):
            try:
                instance.action_reconcile_stock_apply()
            except Exception:
                _logger.exception("Cron reconcile apply failed for instance %s", instance.name)

    def sync_jtl_warehouses(self):
        """
        Syncs warehouse data from JTL.
        Fetches the first JTL warehouse and links it with the configured stock warehouse.
        Logs errors if the JTL warehouse is already linked elsewhere or if API fails.
        """
        log_model = self.env['luumos.jtl.log.lines']
        warehouse_model_id = self.env.ref('stock.model_stock_warehouse').id
        endpoint = '/api/v1/merchant/warehouses'
        try:
            response = self._make_jtl_api_call(endpoint, method="GET")
            if response.status_code == 200:
                jtl_warehouses = response.json().get('items', [])
                if jtl_warehouses:
                    jtl_warehouse = jtl_warehouses[0].get("warehouseId")
                    existing = self.env['stock.warehouse'].search([
                        ('luumos_jtl_warehouse_id', '=', jtl_warehouse)])
                    if existing:
                        existing_log = log_model.search([
                            ('jtl_instance_id', '=', self.id),
                            ('model_id', '=', warehouse_model_id),
                            ('res_id', '=', self.jtl_stock_warehouse_id.luumos_jtl_warehouse_id),
                            ('default_code', '=' ,jtl_warehouse),
                            ('message', '=', f'The JTL warehouse ID is already linked to another warehouse: {existing.name}'),
                            ('log_line_type', '=', 'fail'),
                            ('type', '=', 'import'),
                            ('jtl_sync_type','=', 'warehouse')
                        ])
                        if not existing_log:
                            log_model.create([{
                                'jtl_instance_id': self.id,
                                'model_id': warehouse_model_id,
                                'res_id': self.jtl_stock_warehouse_id.luumos_jtl_warehouse_id,
                                'default_code': jtl_warehouse,
                                'message': f'The JTL warehouse ID is already linked to another warehouse: {existing.name}',
                                'log_line_type': 'fail',
                                'type': 'import',
                                'jtl_sync_type': 'warehouse',
                            }])
                    else:
                        self.jtl_stock_warehouse_id.luumos_jtl_warehouse_id = jtl_warehouse
            else:
                log_model.create([{
                    'jtl_instance_id': self.id,
                    'model_id': warehouse_model_id,
                    'res_id': self.jtl_stock_warehouse_id.luumos_jtl_warehouse_id,
                    'message': f"Warehouse fetch failed: {response.status_code} - {response.text}",
                    'log_line_type': 'fail',
                    'type': 'import',
                    'jtl_sync_type': 'warehouse',
                }])
        except Exception as e:
            log_model.create([{
                'jtl_instance_id': self.id,
                'model_id': warehouse_model_id,
                'res_id': self.jtl_stock_warehouse_id.luumos_jtl_warehouse_id.id,
                'message': f'Exception during warehouse sync: {str(e)}',
                'log_line_type': 'fail',
                'type': 'import',
                'jtl_sync_type': 'warehouse',
            }])

    def action_fetch_jtl_shipping_method(self):
        """
        Fetches shipping methods from JTL and syncs them to Odoo delivery carriers.
        Creates new delivery.carrier records or updates existing ones based on JTL data.
        Logs failures if sync fails.
        """
        log_model = self.env['luumos.jtl.log.lines']
        carrier_model_id = self.env.ref('delivery.model_delivery_carrier').id
        endpoint = '/api/v1/merchant/shippingmethods'
        try:
            response = self._make_jtl_api_call(endpoint, method="GET")
            if response.status_code == 200:
                items = response.json().get('items', [])
                for method in items:
                    luumos_jtl_shipping_method_id = method.get("shippingMethodId")
                    name = method.get("name", "Unnamed Method")
                    carrier = method.get("carrierName", "")
                    existing_carrier = self.env['delivery.carrier'].search([
                        '&','|',
                        ('luumos_jtl_shipping_method_id', '=', luumos_jtl_shipping_method_id), ('luumos_jtl_carrier_name', '=', carrier),
                        ('name', '=ilike', name)
                    ], limit=1)

                    if existing_carrier:
                        existing_carrier.write({
                            'luumos_jtl_shipping_method_id': luumos_jtl_shipping_method_id,
                            'luumos_jtl_carrier_name': carrier,
                        })
                    else:
                        self.env['delivery.carrier'].create([{
                            'name': name,
                            'luumos_jtl_shipping_method_id': luumos_jtl_shipping_method_id,
                            'delivery_type': 'fixed',
                            'luumos_jtl_carrier_name': carrier,
                            'product_id': self.env.ref('delivery.product_product_delivery').id
                        }])
            else:
                log_model.create([{
                    'jtl_instance_id': self.id,
                    'model_id': carrier_model_id,
                    'message': f"Shipping Method fetch failed: {response.status_code} - {response.text}",
                    'log_line_type': 'fail',
                    'type': 'import',
                    'jtl_sync_type': 'shipping',
                }])
        except Exception as e:
            log_model.create([{
                'jtl_instance_id': self.id,
                'model_id': carrier_model_id,
                'message': f'Exception during shipping method sync: {str(e)}',
                'log_line_type': 'fail',
                'type': 'import',
                'jtl_sync_type': 'shipping',
            }])

    @api.model
    def sync_jtl_outbound_cron(self):
        """
        Cron job to sync outbound deliveries (stock pickings) to JTL.
        Runs every 5 minutes. Picks un-synced records based on configured picking types and trigger status,
        adds them to outbound queue for export to JTL.
        """
        instance = self.search([('active', '=', True)], limit=1)
        if not instance:
            _logger.warning("No active JTL connector found.")
            return

        picking_types = instance.jtl_outbound_operation_types_ids
        trigger_status = instance.jtl_outbound_trigger_status
        date = instance.outbound_sync_date
        domain = [
            ('picking_type_id', 'in', picking_types.ids),
            ('state', '=', trigger_status), ('luumos_jtl_sync', '=', False),
            ('luumos_jtl_outbound_inbound_id', '=', False),
            ('luumos_jtl_sync_process', 'not in', ['failed', 'success', 'in_queue']),
            ('create_date', '>=', date)
        ]
        # Holds that can be searched for (deliveries fulfilled elsewhere,
        # manual holds, ...) never reach the queue at all.
        domain += self.env['stock.picking']._luumos_jtl_outbound_exclusion_domain()
        pickings = self.env['stock.picking'].search(domain)
        pickings = pickings.filtered(lambda p: p.products_availability_state == 'available')
        # Holds that need a look at each delivery (an order still open for
        # edits, ...): the next run after the hold ends sends it.
        pickings = pickings.filtered(lambda p: not p._luumos_jtl_outbound_held())
        chunks = [pickings[i:i + 50] for i in range(0, len(pickings), 50)]

        for chunk in chunks:
            # Never stack a second export line on a delivery that is already
            # queued for this instance — see
            # stock.picking._jtl_already_queued_outbound. The chunk is still
            # marked `in_queue` either way: a skipped picking genuinely is.
            to_queue = chunk - self.env['stock.picking']._jtl_already_queued_outbound(
                chunk, instance)
            if to_queue:
                queue = self.env['luumos.jtl.outbound.data.queue'].create([{
                    'jtl_instance_id': instance.id,
                    'sync_type': 'cron',
                }])
                for picking in to_queue:
                    self.env['luumos.jtl.outbound.data.queue.line'].create([{
                        'jtl_instance_id': instance.id,
                        'jtl_outbound_queue_id': queue.id,
                        'jtl_delivery_id': picking.id,
                        'jtl_type': 'export',
                    }])
            chunk.write({
                'luumos_jtl_sync_process': 'in_queue'
            })

    @api.model
    def sync_jtl_inbound_cron(self):
        """
        Cron job to sync inbound deliveries (stock receipts) from JTL.
        Runs every 3 minutes. Picks un-synced records based on configured picking types and trigger status,
        adds them to inbound queue for import from JTL.
        """
        instance = self.search([('active', '=', True)], limit=1)
        if not instance:
            _logger.warning("No active JTL connector found.")
            return

        picking_types = instance.jtl_inbound_operation_types_ids
        trigger_status = instance.jtl_inbound_trigger_status
        date = instance.inbound_sync_date
        domain = [
            ('picking_type_id', 'in', picking_types.ids),
            ('state', '=', trigger_status), ('luumos_jtl_sync', '=', False),
            ('luumos_jtl_outbound_inbound_id', '=', False),
            ('luumos_jtl_sync_process', 'not in', ['failed', 'success', 'in_queue']), ('create_date', '>=', date)
        ]
        pickings = self.env['stock.picking'].search(domain)
        # Suppliers on nightly aggregation are served by
        # sync_jtl_supplier_inbound_batches; their receipts stay in that pool.
        pickings = pickings.filtered(lambda p: not instance._picking_uses_nightly_batches(p))
        pickings -= pickings._jtl_already_queued_inbound(pickings, instance)
        chunks = [pickings[i:i + 50] for i in range(0, len(pickings), 50)]

        for chunk in chunks:
            queue = self.env['luumos.jtl.inbound.data.queue'].create([{
                'jtl_instance_id': instance.id,
                'sync_type': 'cron',
            }])
            for picking in chunk:
                self.env['luumos.jtl.inbound.data.queue.line'].create([{
                    'jtl_instance_id': instance.id,
                    'jtl_inbound_queue_id': queue.id,
                    'jtl_delivery_id': picking.id,
                    'jtl_type': 'export',
                }])
            chunk.write({
                'luumos_jtl_sync_process': 'in_queue'
            })

    # ------------------------------------------------------------------
    # Nightly per-supplier inbound batches (Phase 2 writer)
    # ------------------------------------------------------------------
    _INBOUND_FINAL_STATUSES = ('Receipted', 'Closed')
    _INBOUND_BATCH_SUMMARY_KEYS = ('reconciled', 'waiting', 'reconcile_failed', 'sent', 'skipped', 'failed')

    _INBOUND_BATCH_SKIP_ACTIVITY_SUMMARY = 'JTL inbound batch still open at JTL: chase the fulfiller'
    PO_CUTOFF_PARAM = 'jtl_ffn_connector_by_luumos.po_cutoff_time'
    PO_CUTOFF_DEFAULT = dt_time(17, 30)

    def _jtl_po_cutoff_time(self):
        """The fulfiller's purchase order cutoff as a local time (see
        ``jtl_tz``), from the config parameter (HH:MM), default 17:30."""
        raw = (self.env['ir.config_parameter'].sudo().get_param(self.PO_CUTOFF_PARAM) or '').strip()
        try:
            hour, minute = (int(part) for part in raw.split(':')[:2])
            return dt_time(hour, minute)
        except (ValueError, TypeError):
            return self.PO_CUTOFF_DEFAULT

    def _inbound_batch_digest_recipients(self):
        """Digest mailing list (always) plus the inbound alert users (when the
        inbound e-mail alert is enabled), de-duplicated."""
        self.ensure_one()
        raw = (self.jtl_inbound_batch_digest_emails or '').replace(';', ',')
        emails = [part.strip() for part in raw.split(',') if part.strip()]
        if self.env['luumos.jtl.alert.config'].is_enabled('inbound', 'email'):
            emails += self.jtl_inbound_error_alerts_ids.filtered(lambda u: u.email).mapped('email')
        recipients, seen = [], set()
        for email in emails:
            if email.lower() not in seen:
                seen.add(email.lower())
                recipients.append(email)
        return recipients

    def _schedule_inbound_batch_skip_activity(self, batch, detail):
        """One To-Do on the batch that blocks tonight's send;
        never a second one while the first is open."""
        self.ensure_one()
        Activity = self.env['mail.activity'].sudo()
        if not self.jtl_inbound_batch_skip_activity or not batch:
            return Activity
        summary = self._INBOUND_BATCH_SKIP_ACTIVITY_SUMMARY
        existing = Activity.search([
            ('res_model', '=', 'luumos.jtl.inbound.batch'), ('res_id', '=', batch.id),
            ('summary', '=', summary)], limit=1)
        if existing:
            return existing
        user = (self.jtl_inbound_batch_activity_user_id
                or self.jtl_inbound_error_alerts_ids[:1]
                or self.env.ref('base.user_admin', raise_if_not_found=False)
                or self.env.user)
        return batch.activity_schedule(
            'mail.mail_activity_data_todo',
            date_deadline=fields.Date.context_today(self),
            summary=summary,
            note=Markup('<p>%s</p>') % detail,
            user_id=user.id)

    @api.model
    def _jtl_return_destination(self, is_arrived, picking_type=None):
        """Destination location for a JTL return picking (may be empty)."""
        if not self:
            return self.env['stock.location']
        self.ensure_one()
        picking_type = picking_type or self.jtl_return_operation_types_ids[:1]
        if is_arrived:
            return (self.jtl_return_arrived_location_id or self.jtl_stock_location_id
                    or picking_type.default_location_dest_id)
        return self.jtl_return_hold_location_id or picking_type.default_location_dest_id

    @api.model
    def _default_jtl_tz(self):
        return self.env.company.partner_id.tz or self.env.user.tz or 'UTC'

    def _jtl_timezone(self):
        """The instance's time zone as a pytz zone (UTC when unset)."""
        try:
            return pytz.timezone((self[:1].jtl_tz if self else None) or 'UTC')
        except pytz.UnknownTimeZoneError:
            return pytz.utc

    def _jtl_local_now(self):
        """Current time in the instance's time zone (tz-aware). Split out so
        tests pin it."""
        return fields.Datetime.now().replace(tzinfo=pytz.utc).astimezone(
            self._jtl_timezone())

    def _picking_uses_nightly_batches(self, picking):
        """True when the picking's supplier is on aggregated nightly handling.
        Pickings without a partner always stay on the 1:1 flow."""
        self.ensure_one()
        if not picking.partner_id:
            return False
        return self._get_effective_inbound_handling(picking.partner_id) == 'aggregated_nightly'

    @api.model
    def sync_jtl_supplier_inbound_batches(self, force=False):
        """Cron entry (every 30 minutes). Runs the nightly writer once per
        local calendar day once ``jtl_inbound_batch_run_hour`` has passed.
        ``force`` skips the time gate and does not stamp the day (manual
        button); a forced run never blocks the scheduled one."""
        instance = self.search([('active', '=', True)], limit=1)
        if not instance:
            _logger.warning("No active JTL connector found.")
            return {}
        return instance._run_supplier_inbound_batches(force=force)

    def _run_supplier_inbound_batches(self, force=False):
        self.ensure_one()
        local_now = self._jtl_local_now()
        night_date = local_now.date()
        if not force:
            run_hour = self.jtl_inbound_batch_run_hour or 21.0
            if local_now.hour + local_now.minute / 60.0 < run_hour:
                return {'skipped': 'before_run_hour'}
            if self.jtl_inbound_batch_last_run_date == night_date:
                return {'skipped': 'already_ran_today'}
        summary = self._new_inbound_batch_summary(night_date)
        logs = self._reconcile_supplier_inbound_batches(summary)
        logs |= self._send_supplier_inbound_batches(night_date, summary)
        self._notify_inbound_batch_failures(logs, night_date)
        self._post_inbound_batch_summary(summary)
        if not force:
            self.jtl_inbound_batch_last_run_date = night_date
        return summary

    def _new_inbound_batch_summary(self, night_date):
        summary = {key: [] for key in self._INBOUND_BATCH_SUMMARY_KEYS}
        summary['night_date'] = night_date
        return summary

    def _reconcile_supplier_inbound_batches(self, summary):
        """Before tonight's batches go out, read every sent and
        not yet reconciled batch back from JTL and distribute what was
        received (see luumos.jtl.inbound.batch._reconcile_from_jtl). One savepoint
        per batch. Returns the failed log lines."""
        self.ensure_one()
        logs = self.env['luumos.jtl.log.lines']
        batches = self.env['luumos.jtl.inbound.batch'].search([
            ('jtl_instance_id', '=', self.id),
            ('reconciled', '=', False),
            ('jtl_inbound_id', '!=', False),
        ], order='night_date, id')
        for batch in batches:
            try:
                with self.env.cr.savepoint():
                    outcome, detail, batch_logs = batch._reconcile_from_jtl()
            except Exception as exc:  # noqa: BLE001 — isolate per batch
                _logger.exception("Reconciling JTL inbound batch %s failed", batch.merchant_inbound_number)
                batch_logs = batch._reconcile_log(
                    f"Reconciling {batch.merchant_inbound_number} from JTL raised: {exc}")
                outcome, detail = 'failed', str(exc)
            key = 'reconcile_failed' if outcome == 'failed' else outcome
            summary[key].append((batch.supplier_id.display_name, batch.merchant_inbound_number, detail))
            logs |= batch_logs
        return logs

    def _inbound_batch_pool_domain(self):
        """Open receipts that have never reached JTL: same gates as the 1:1
        cron plus "not yet in a batch"."""
        self.ensure_one()
        domain = [
            ('picking_type_id', 'in', self.jtl_inbound_operation_types_ids.ids),
            ('state', '=', self.jtl_inbound_trigger_status),
            ('luumos_jtl_sync', '=', False),
            ('luumos_jtl_outbound_inbound_id', '=', False),
            ('luumos_jtl_inbound_batch_id', '=', False),
            ('luumos_jtl_sync_process', 'not in', ['failed', 'success', 'in_queue']),
        ]
        if self.inbound_sync_date:
            domain.append(('create_date', '>=', self.inbound_sync_date))
        return domain

    @staticmethod
    def _inbound_batch_supplier_number(supplier):
        return (supplier.ref or '').strip() or f"P{supplier.id}"

    def _inbound_batch_merchant_number(self, supplier, night_date):
        """``<supplier.ref>-YYYYMMDD``; a vendor without a reference falls back
        to ``P<partner id>`` so the number stays unique and stable."""
        return f"{self._inbound_batch_supplier_number(supplier)}-{night_date.strftime('%Y%m%d')}"

    def _prepare_supplier_inbound_batch_payload(self, supplier, pickings, merchant_number):
        """One item per SKU, quantity summed across every picking of the
        batch. ``inboundItemId`` is the oldest contributing stock.move id,
        which keeps a real back-reference; Phase 3 distributes receipts FIFO
        by SKU across the batch pickings, not by item id."""
        self.ensure_one()
        moves = pickings.move_ids_without_package.filtered(
            lambda m: m.state not in ('done', 'cancel') and m.product_uom_qty > 0
        ).sorted(key=lambda m: (m.picking_id.create_date or fields.Datetime.now(), m.picking_id.id, m.id))
        per_product = {}
        for move in moves:
            entry = per_product.setdefault(move.product_id, {'quantity': 0.0, 'item_id': str(move.id)})
            entry['quantity'] += move.product_uom_qty
        items = []
        for product, entry in per_product.items():
            items.append({
                "merchantSku": product.default_code or "",
                "inboundItemId": entry['item_id'],
                "jfsku": product.luumos_jtl_external_id,
                "quantity": entry['quantity'],
                "supplierSku": product.barcode or "",
                "supplierProductName": product.name,
            })
        purchase_names = [name for name in pickings.mapped('purchase_id.name') if name]
        return {
            "items": items,
            "merchantInboundNumber": merchant_number,
            "warehouseId": self.jtl_stock_warehouse_id.luumos_jtl_warehouse_id,
            "note": ', '.join(pickings.mapped('name'))[:4096],
            "purchaseOrderNumber": ', '.join(purchase_names),
            "externalInboundNumber": merchant_number,
            "supplier": {
                "merchantSupplierName": supplier.name or "Unknown",
                "merchantSupplierNumber": self._inbound_batch_supplier_number(supplier),
            },
        }

    def _inbound_batch_log(self, supplier, merchant_number, message, res_model='res.partner', res_id=None):
        """A failed luumos.jtl.log.lines row (which also pings the Discuss watcher)."""
        return self.env['luumos.jtl.log.lines'].create([{
            'jtl_instance_id': self.id,
            'model_id': self.env['ir.model']._get_id(res_model),
            'res_id': res_id or supplier.id,
            'reference': merchant_number,
            'message': message,
            'log_line_type': 'fail',
            'type': 'export',
            'jtl_sync_type': 'inbound',
        }])

    def _lookup_jtl_inbound_id(self, merchant_number):
        endpoint = f"/api/v1/merchant/inbounds?$filter=merchantInboundNumber eq '{merchant_number}'"
        try:
            response = self._make_jtl_api_call(endpoint, method="GET")
        except Exception:  # noqa: BLE001 — a failed lookup is just "not found"
            return None
        if response.status_code != 200 or not getattr(response, 'content', True):
            return None
        try:
            data = response.json() or {}
        except (ValueError, AttributeError):
            return None
        for inbound in data.get('items', []) or []:
            if inbound.get('merchantInboundNumber') == merchant_number and inbound.get('inboundId'):
                return inbound['inboundId']
        return None

    def _previous_open_inbound_batch(self, supplier, night_date):
        """(batch, status) when the supplier's most recent earlier batch is
        not reconciled yet; (empty, None) otherwise. Policy: if the fulfiller has not closed last night's inbound, skip the
        supplier tonight and alert, never stack a second open inbound.
        Phase 3 reconciles Receipted/Closed batches right before this
        gate, so whatever is still unreconciled here blocks: JTL has not
        finished it, JTL could not be asked, or the distribution failed and a
        human has to look."""
        Batch = self.env['luumos.jtl.inbound.batch']
        previous = Batch.search([
            ('supplier_id', '=', supplier.id),
            ('jtl_instance_id', '=', self.id),
            ('night_date', '<', night_date),
            ('jtl_inbound_id', '!=', False),
            ('reconciled', '=', False),
        ], order='night_date desc, id desc', limit=1)
        if not previous:
            return Batch, None
        status = previous.jtl_status
        checked = previous.jtl_status_date
        if not checked or (fields.Datetime.now() - checked).total_seconds() > 3600:
            status = previous._fetch_jtl_status()
        return previous, status

    def _send_supplier_inbound_batches(self, night_date, summary=None):
        """Group tonight's pool by supplier and send one inbound per supplier
        on aggregated handling. Each supplier runs in its own savepoint so a
        failure never sinks the others. Fills ``summary`` and returns the
        failed log lines."""
        self.ensure_one()
        Picking = self.env['stock.picking']
        if summary is None:
            summary = self._new_inbound_batch_summary(night_date)
        if not self.jtl_stock_warehouse_id.luumos_jtl_warehouse_id:
            self.sync_jtl_warehouses()
        pool = Picking.search(self._inbound_batch_pool_domain(), order='create_date, id')
        by_supplier = {}
        for picking in pool:
            if not self._picking_uses_nightly_batches(picking):
                continue
            supplier = picking.partner_id.commercial_partner_id
            by_supplier[supplier] = by_supplier.get(supplier, Picking) | picking
        failed_logs = self.env['luumos.jtl.log.lines']
        for supplier, pickings in by_supplier.items():
            merchant_number = self._inbound_batch_merchant_number(supplier, night_date)
            try:
                with self.env.cr.savepoint():
                    outcome, detail, logs = self._send_one_supplier_inbound_batch(
                        supplier, pickings, night_date, merchant_number)
            except Exception as exc:  # noqa: BLE001 — isolate per supplier
                _logger.exception("Nightly inbound batch failed for %s", supplier.display_name)
                logs = self._inbound_batch_log(
                    supplier, merchant_number,
                    f"Nightly inbound batch for {supplier.display_name} raised: {exc}")
                outcome, detail = 'failed', str(exc)
            summary[outcome].append((supplier.display_name, merchant_number, detail))
            failed_logs |= logs
        return failed_logs

    def _send_one_supplier_inbound_batch(self, supplier, pickings, night_date, merchant_number):
        """Returns (outcome, detail, logs) with outcome in sent/skipped/failed."""
        Batch = self.env['luumos.jtl.inbound.batch']
        logs = self.env['luumos.jtl.log.lines']
        existing = Batch.search([
            ('supplier_id', '=', supplier.id),
            ('jtl_instance_id', '=', self.id),
            ('night_date', '=', night_date),
        ], limit=1)
        if existing and existing.jtl_inbound_id:
            return 'skipped', f"already sent tonight as {existing.jtl_inbound_id}", logs
        blocking, status = self._previous_open_inbound_batch(supplier, night_date)
        if blocking:
            if status in self._INBOUND_FINAL_STATUSES:
                detail = (f"previous batch {blocking.merchant_inbound_number} is {status} at JTL "
                          f"but could not be reconciled; nothing sent tonight")
            else:
                detail = (f"previous batch {blocking.merchant_inbound_number} is still "
                          f"{status or 'unverifiable'} at JTL; nothing sent tonight")
            logs |= self._inbound_batch_log(
                supplier, merchant_number,
                f"Skipped nightly inbound batch for {supplier.display_name}: {detail}",
                res_model='luumos.jtl.inbound.batch', res_id=blocking.id)
            self._schedule_inbound_batch_skip_activity(blocking, detail)
            return 'skipped', detail, logs
        ready = self.env['stock.picking']
        for picking in pickings:
            missing = picking.move_ids_without_package.filtered(lambda m: not m.product_id.luumos_jtl_external_id)
            if missing:
                names = ', '.join(missing.mapped('product_id.name'))
                logs |= self._inbound_batch_log(
                    supplier, merchant_number,
                    f"{picking.name} left out of the nightly inbound batch: product(s) not synced with JTL: {names}",
                    res_model='stock.picking', res_id=picking.id)
                continue
            ready |= picking
        if not ready:
            return 'skipped', 'no sendable pickings', logs
        payload = self._prepare_supplier_inbound_batch_payload(supplier, ready, merchant_number)
        if not payload['items']:
            return 'skipped', 'no line items', logs
        response = self._make_jtl_api_call("/api/v1/merchant/inbounds", method="POST", payload=payload)
        data, inbound_id = {}, None
        if response.status_code == 201:
            try:
                data = response.json() or {}
            except (ValueError, AttributeError):
                data = {}
            inbound_id = data.get('inboundId')
        elif response.status_code == 400:
            try:
                error = response.json() or {}
            except (ValueError, AttributeError):
                error = {}
            if (error.get('errorCode') or {}).get('code') == 'Inbounds_DuplicateInbound':
                inbound_id = self._lookup_jtl_inbound_id(merchant_number)
        if not inbound_id:
            detail = f"POST /inbounds failed: {response.status_code} - {getattr(response, 'text', '')}"
            logs |= self._inbound_batch_log(
                supplier, merchant_number,
                f"Nightly inbound batch for {supplier.display_name} not sent: {detail}")
            return 'failed', detail, logs
        now = fields.Datetime.now()
        vals = {
            'supplier_id': supplier.id,
            'jtl_instance_id': self.id,
            'merchant_inbound_number': merchant_number,
            'night_date': night_date,
            'jtl_inbound_id': inbound_id,
            'jtl_status': data.get('status') or False,
            'jtl_status_date': now if data.get('status') else False,
        }
        if existing:
            existing.write(vals)
            batch = existing
        else:
            batch = Batch.create(vals)
        ready.write({
            'luumos_jtl_inbound_batch_id': batch.id,
            'luumos_jtl_sync': True,
            'luumos_jtl_sync_process': 'success',
            'luumos_jtl_last_sync_date': now,
        })
        ready.filtered(lambda p: not p.luumos_jtl_initial_sync).write({'luumos_jtl_initial_sync': now})
        units = sum(item['quantity'] for item in payload['items'])
        batch.message_post(body=Markup(_(
            "<p>Sent to JTL as <b>%(inbound)s</b>: %(pickings)s receipt(s), %(skus)s SKU(s), %(units)s units.</p>"
        )) % {'inbound': inbound_id, 'pickings': len(ready), 'skus': len(payload['items']), 'units': f"{units:g}"})
        return 'sent', f"{inbound_id}: {len(ready)} picking(s), {len(payload['items'])} SKU(s)", logs

    def _notify_inbound_batch_failures(self, failed_logs, night_date):
        """E-mail digest of tonight's skips and failures to the digest list and
        the inbound alert users. Returns the mail.mail sent."""
        Mail = self.env['mail.mail']
        if not failed_logs:
            return Mail
        recipients = self._inbound_batch_digest_recipients()
        if not recipients:
            return Mail
        rows = ''.join(
            f"<tr><td>{html_escape(log.reference or '')}</td><td>{html_escape(log.message or '')}</td></tr>"
            for log in failed_logs)
        body = (f"<p>Nightly JTL inbound batches for {night_date}: the following suppliers "
                f"were skipped or failed.</p>"
                f"<table border='1' cellpadding='5' cellspacing='0'>"
                f"<tr><th>Batch</th><th>Reason</th></tr>{rows}</table>")
        mail = Mail.create([{
            'subject': f'JTL Nightly Inbound Batches {night_date}: suppliers skipped or failed',
            'body_html': body,
            'email_to': ','.join(recipients),
        }])
        mail.send()
        return mail

    def _post_inbound_batch_summary(self, summary):
        keys = self._INBOUND_BATCH_SUMMARY_KEYS
        if not any(summary.get(key) for key in keys):
            return
        def rows(entries, label):
            return ''.join(
                f"<li><b>{label}</b> {html_escape(name)} — <code>{html_escape(number)}</code>: {html_escape(detail)}</li>"
                for name, number, detail in entries)
        counts = ' · '.join(f"{key.replace('_', ' ').capitalize()} {len(summary.get(key) or [])}" for key in keys)
        self.message_post(body=Markup(
            f"<p><b>Nightly JTL inbound batches — {summary['night_date']}</b></p>"
            f"<p>{counts}</p>"
            f"<ul>{''.join(rows(summary.get(key) or [], key.replace('_', ' ')) for key in keys)}</ul>"))

    def action_send_supplier_inbound_batches_now(self):
        """Stock Sync / Inbound tab button: run the writer now, ignoring the
        21:00 gate. Suppliers already sent tonight are skipped."""
        self.ensure_one()
        summary = self._run_supplier_inbound_batches(force=True)
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Nightly inbound batches'),
                'message': _('Reconciled %(rec)s, sent %(sent)s, skipped %(skipped)s, failed %(failed)s. Details are in the chatter.',
                             rec=len(summary.get('reconciled', [])),
                             sent=len(summary.get('sent', [])),
                             skipped=len(summary.get('skipped', [])),
                             failed=len(summary.get('failed', [])) + len(summary.get('reconcile_failed', []))),
                'type': 'warning' if (summary.get('failed') or summary.get('reconcile_failed')) else 'success',
                'sticky': False,
            },
        }

    @api.model
    def sync_jtl_return_cron(self):
        instance = self.search([('active', '=', True)], limit=1)
        if not instance:
            _logger.warning("No active JTL connector found.")
            return
        log_model = self.env['luumos.jtl.log.lines']
        failed_logs = self.env['luumos.jtl.log.lines']
        picking_model_id = self.env.ref('stock.model_stock_picking').id
        picking_types = instance.jtl_return_operation_types_ids
        trigger_status = instance.jtl_return_trigger_status
        date = instance.return_sync_date
        domain = [
            ('picking_type_id', 'in', picking_types.ids),
            ('state', '=', trigger_status), ('luumos_jtl_sync', '=', False),
            ('luumos_jtl_outbound_inbound_id', '=', False),
            ('luumos_jtl_sync_process', 'not in', ['failed', 'in_queue', 'success']),
            ('create_date', '>=', date)
        ]
        pickings = self.env['stock.picking'].search(domain)
        chunks = [pickings[i:i + 50] for i in range(0, len(pickings), 50)]

        for chunk in chunks:
            queue = self.env['luumos.jtl.return.data.queue'].create([{
                'jtl_instance_id': instance.id,
                'sync_type': 'cron',
            }])
            for picking in chunk:
                # Pre-flight checks (missing return_id / missing outboundId on
                # linked delivery / product-not-on-delivery) previously lived
                # here, but they're now the queue-line-level guard in
                # luumos.jtl.return.data.queue.line.jtl_process_return_queue_lines so
                # both the cron and the manual (stock.picking.action_sync_to_jtl)
                # entry points share one source of truth. Auto-reconstruct of
                # return_id from sale_id → JTL-synced outbound also lives there,
                # and enqueueing here unconditionally lets those
                # returns recover instead of being pre-emptively failed.
                if picking.move_ids_without_package:
                    self.env['luumos.jtl.return.data.queue.line'].create([{
                        'jtl_instance_id': instance.id,
                        'jtl_return_queue_id': queue.id,
                        'jtl_delivery_id': picking.id,
                        'jtl_type': 'export',
                    }])
                    picking.luumos_jtl_sync_process = 'in_queue'

        if failed_logs:
            if instance and instance.jtl_return_error_alerts_ids and self.env['luumos.jtl.alert.config'].is_enabled('return', 'email'):
                for user in instance.jtl_return_error_alerts_ids.filtered(lambda u: u.email):
                    table_rows = ""
                    for log in failed_logs:
                        table_rows += f"""
                                    <tr>
                                        <td>{log.reference or 'N/A'}</td>
                                        <td>{log.message or 'No message provided'}</td>
                                        <td>{log.type or 'N/A'}</td>
                                    </tr>
                                """
                    body = f"""
                                <p>Hi {user.name},</p>
                                <p>The following return syncs have failed:</p>
                                <table border="1" cellspacing="0" cellpadding="4">
                                    <thead>
                                        <tr>
                                            <th>Return Order</th>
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
                        'subject': f'{len(failed_logs)} Return Sync Failures in Instance {instance.name} of JTL FFN',
                        'body_html': body,
                        'email_to': user.email,
                        'auto_delete': True,
                    }]).send()

    def _enqueue_internal_as_outbound(self, instance, pickings):
        if not pickings:
            return
        chunks = [pickings[i:i + 50] for i in range(0, len(pickings), 50)]
        for chunk in chunks:
            queue = self.env['luumos.jtl.outbound.data.queue'].create([{
                'jtl_instance_id': instance.id,
                'sync_type': 'cron',
            }])
            for picking in chunk:
                self.env['luumos.jtl.outbound.data.queue.line'].create([{
                    'jtl_instance_id': instance.id,
                    'jtl_outbound_queue_id': queue.id,
                    'jtl_delivery_id': picking.id,
                    'jtl_type': 'export',
                }])
            chunk.write({'luumos_jtl_sync_process': 'in_queue'})

    def _enqueue_internal_as_inbound(self, instance, pickings):
        pickings -= pickings._jtl_already_queued_inbound(pickings, instance)
        if not pickings:
            return
        chunks = [pickings[i:i + 50] for i in range(0, len(pickings), 50)]
        for chunk in chunks:
            queue = self.env['luumos.jtl.inbound.data.queue'].create([{
                'jtl_instance_id': instance.id,
                'sync_type': 'cron',
            }])
            for picking in chunk:
                self.env['luumos.jtl.inbound.data.queue.line'].create([{
                    'jtl_instance_id': instance.id,
                    'jtl_inbound_queue_id': queue.id,
                    'jtl_delivery_id': picking.id,
                    'jtl_type': 'export',
                }])
            chunk.write({'luumos_jtl_sync_process': 'in_queue'})

    @api.model
    def sync_jtl_internal_cron(self):
        """
        Cron job to sync internal transfers based on internal sync mappings.
        Depending on mapping settings, routes internal transfers to outbound or inbound queues.
        """
        instance = self.search([('active', '=', True)], limit=1)
        if not instance:
            _logger.warning("No active JTL connector found.")
            return

        _logger.info("JTL Internal Sync: using instance %s (id=%s)", instance.name, instance.id)

        mappings = instance.jtl_internal_sync_mapping_ids
        if not mappings:
            _logger.warning("JTL Internal Sync: no mappings found on instance %s", instance.name)
            return

        picking_model = self.env['stock.picking']
        now = fields.Datetime.now()
        processed_ids = set()

        for mapping in mappings:
            if not mapping.jtl_operation_type_id or not mapping.jtl_trigger_status:
                continue

            delay_minutes = mapping.jtl_sync_delay or 0
            cutoff = now - timedelta(minutes=delay_minutes) if delay_minutes else now
            domain = [
                ('picking_type_id', '=', mapping.jtl_operation_type_id.id),
                ('state', '=', mapping.jtl_trigger_status),
                ('luumos_jtl_sync', '=', False),
                ('luumos_jtl_outbound_inbound_id', '=', False),
                ('luumos_jtl_sync_process', 'not in', ['failed', 'success', 'in_queue']),
                ('create_date', '<=', cutoff),
            ]
            if instance.jtl_internal_sync_date:
                domain.append(('create_date', '>=', instance.jtl_internal_sync_date))
            if not mapping.jtl_source_location_all:
                domain.append(('location_id', '=', mapping.jtl_source_location_id.id))
            if not mapping.jtl_destination_location_all:
                domain.append(('location_dest_id', '=', mapping.jtl_destination_location_id.id))

            _logger.info("JTL Internal Sync: mapping id=%s sync_as=%s domain=%s", mapping.id, mapping.jtl_sync_as, domain)

            pickings = picking_model.search(domain)
            _logger.info("JTL Internal Sync: found %s picking(s) after domain search: %s", len(pickings), pickings.mapped('name'))

            if processed_ids:
                pickings = pickings.filtered(lambda p: p.id not in processed_ids)
            if not pickings:
                _logger.info("JTL Internal Sync: no pickings to process for mapping id=%s", mapping.id)
                continue

            if mapping.jtl_sync_as == 'outbound':
                self._enqueue_internal_as_outbound(instance, pickings)
            else:
                self._enqueue_internal_as_inbound(instance, pickings)

            processed_ids.update(pickings.ids)

    # @api.model
    # def sync_jtl_dq_ag_outbound_cron(self):
    #     instance = self.search([('active', '=', True)], limit=1)
    #     # if not instance:
    #     #     _logger.warning("No active JTL connector found.")
    #     #     return
    #     log_model = self.env['luumos.jtl.log.lines']
    #     picking_model_id = self.env.ref('stock.model_stock_picking').id
    #     failed_logs = self.env['luumos.jtl.log.lines']
    #     picking_type = self.env.ref('stock.picking_type_out').id
    #     date = instance.outbound_sync_date
    #     domain = [
    #         ('picking_type_id', '=', picking_type),
    #         ('state', '=', 'done'), ('luumos_jtl_sync', '=', False),
    #         ('create_date', '>=', date)
    #     ]
    #     pickings = self.env['stock.picking'].search(domain)
    #     for picking in pickings:
    #         partner = picking.partner_id
    #         if not partner.name or not partner.country_id:
    #             log = log_model.create([{
    #                 'jtl_instance_id': instance.id,
    #                 'model_id': picking_model_id,
    #                 'res_id': picking.id if picking else 0,
    #                 'reference': picking.name,
    #                 'message': f'No contact or country',
    #                 'log_line_type': 'fail',
    #                 'type': 'export',
    #                 'jtl_sync_type': 'outbound',
    #             }])
    #             failed_logs |= log
    #             continue
    #
    #         missing_products = picking.move_ids_without_package.filtered(
    #             lambda m: not m.product_id.luumos_jtl_external_id)


    def action_print_jtl_outbounds(self):
        """
        Fetches outbound orders from JTL and generates an Excel report.
        The report includes outbound metadata and product details such as quantity and price.
        The file is saved as an attachment and made available for download.
        Returns:
            dict: An action to trigger the download of the generated Excel file.
        """
        endpoint = '/api/v1/merchant/outbounds?$orderBy=modificationInfo/createdAt desc'
        response = self._make_jtl_api_call(endpoint, method="GET")
        if response.status_code != 200:
            raise UserError(_(
                "JTL did not return the outbounds (HTTP %(status)s):\n%(body)s",
                status=response.status_code, body=response.text))
        json_data = response.json()
        outbounds = json_data.get('items', [])
        output = io.BytesIO()
        workbook = xlsxwriter.Workbook(output, {'in_memory': True})
        worksheet = workbook.add_worksheet("JTL Outbounds")
        header_bold = workbook.add_format({'bold': True})

        headers = [
            "Outbound ID", "Merchant Outbound No", "Status", "Created At",
            "Shipping Name", "Street", "City", "Zip", "Country",
            "Product JFSKU", "Product Name", "Quantity", "Open Quantity", "Price"
        ]

        col_widths = [len(header) for header in headers]
        for col, header in enumerate(headers):
            worksheet.write(0, col, header, header_bold)

        row = 1
        for outbound in outbounds:
            outbound_info = {
                'outbound_id': outbound.get('outboundId', ''),
                'merchant_no': outbound.get('merchantOutboundNumber', ''),
                'status': outbound.get('status', ''),
                'created_at': outbound.get('modificationInfo', {}).get('createdAt', ''),
            }

            address = outbound.get('shippingAddress', {})
            shipping_name = f"{address.get('firstname', '')} {address.get('lastname', '')}".strip()
            street = address.get('street', '')
            city = address.get('city', '')
            zip_code = address.get('zip', '')
            country = address.get('country', '')

            for i, item in enumerate(outbound.get('items', [])):
                values = [
                    outbound_info['outbound_id'] if i == 0 else '',
                    outbound_info['merchant_no'] if i == 0 else '',
                    outbound_info['status'] if i == 0 else '',
                    outbound_info['created_at'] if i == 0 else '',
                    shipping_name if i == 0 else '',
                    street if i == 0 else '',
                    city if i == 0 else '',
                    zip_code if i == 0 else '',
                    country if i == 0 else '',
                    item.get('jfsku', ''),
                    item.get('name', ''),
                    item.get('quantity', ''),
                    item.get('quantityOpen', ''),
                    item.get('price', '')
                ]

                for col, value in enumerate(values):
                    text = str(value)
                    worksheet.write(row, col, text)
                    if len(text) > col_widths[col]:
                        col_widths[col] = len(text)
                row += 1

        for i, width in enumerate(col_widths):
            worksheet.set_column(i, i, width + 2)

        workbook.close()
        output.seek(0)

        attachment = self.env['ir.attachment'].create([{
            'name': 'JTL_Outbounds.xlsx',
            'type': 'binary',
            'datas': base64.b64encode(output.read()),
            'res_model': self._name,
            'res_id': self.id,
            'mimetype': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        }])
        return {
            'type': 'ir.actions.act_url',
            'url': f'/web/content/{attachment.id}?download=true',
            'target': 'self',
        }

    def action_backfill_jtl_returns(self):
        """Manual backfill of the JTL -> Odoo return import.

        Pages the JTL return list newest-first back to
        ``jtl_return_backfill_from`` and imports every return that is not
        yet in Odoo — same code path and same dedup as the cron. Posts a
        summary in the instance chatter together with a per-return CSV
        report (same shape as the stock reconcile dry-run) and offers that
        CSV for download, so a run over dozens of returns says which one
        was imported, which was already there and which failed.
        """
        self.ensure_one()
        if not self.jtl_return_backfill_from:
            raise UserError(_('Set "Fetch Returns Since" first.'))
        summary = self.env['luumos.jtl.return.data.queue.line'].sync_return_from_jtl(
            since=self.jtl_return_backfill_from)
        summary = summary or {}
        attachment = self._jtl_return_report_attachment(summary.get('rows') or [])
        body = Markup(_(
            '<p>JTL return import since <b>%(since)s</b>: %(fetched)s return(s) fetched over '
            '%(pages)s page(s) — %(imported)s imported, %(skipped)s already in Odoo, %(failed)s failed '
            '(see JTL log lines).</p>'
        )) % {
            'since': fields.Datetime.to_string(self.jtl_return_backfill_from),
            'fetched': summary.get('fetched', 0), 'pages': summary.get('pages', 0),
            'imported': summary.get('imported', 0), 'skipped': summary.get('skipped', 0),
            'failed': summary.get('failed', 0),
        }
        body += Markup(_('<p><i>Full report attached: %(name)s</i></p>')) % {'name': attachment.name}
        self.message_post(body=body, attachment_ids=[attachment.id])
        _logger.info(
            "JTL return backfill since %s complete: fetched=%d pages=%d "
            "imported=%d skipped=%d failed=%d — attachment id=%d",
            fields.Datetime.to_string(self.jtl_return_backfill_from),
            summary.get('fetched', 0), summary.get('pages', 0),
            summary.get('imported', 0), summary.get('skipped', 0),
            summary.get('failed', 0), attachment.id,
        )
        return {
            'type': 'ir.actions.act_url',
            'url': f'/web/content/{attachment.id}?download=true',
            'target': 'new',
        }

    def _jtl_return_report_attachment(self, rows):
        """CSV of what the return import did, one line per fetched return.

        Mirrors ``action_reconcile_stock_dry_run``: an ir.attachment on
        this instance, referenced from the chatter message and handed back
        as a download action.
        """
        cols = [
            'returnId', 'merchantReturnNumber', 'createdAt', 'jtl_state',
            'status', 'jfskus', 'quantity', 'reasons', 'internalNote',
            'externalNote', 'odoo_picking', 'odoo_picking_state',
            'odoo_sale_order', 'negative_lines', 'log_messages',
        ]
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=cols, extrasaction='ignore')
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
        stamp = fields.Datetime.now().strftime('%Y-%m-%d_%H%M')
        attachment_name = f"jtl_return_import_{stamp}.csv"
        return self.env['ir.attachment'].create([{
            'name': attachment_name,
            'type': 'binary',
            'datas': base64.b64encode(buf.getvalue().encode('utf-8')),
            'res_model': 'luumos.jtl.connector',
            'res_id': self.id,
            'mimetype': 'text/csv',
        }])

    def action_print_jtl_returns(self):
        """
        Fetches return orders from JTL and generates an Excel report.
        The report includes return metadata and product details such as quantity, reason, and condition.
        The file is saved as an attachment and made available for download.
        Returns:
            dict: An action to trigger the download of the generated Excel file.
        """
        endpoint = '/api/v1/merchant/returns?$orderBy=modificationInfo/createdAt desc'
        response = self._make_jtl_api_call(endpoint, method="GET")
        if response.status_code != 200:
            raise UserError(_(
                "JTL did not return the returns (HTTP %(status)s):\n%(body)s",
                status=response.status_code, body=response.text))
        json_data = response.json()
        returns = json_data.get('items', [])

        output = io.BytesIO()
        workbook = xlsxwriter.Workbook(output, {'in_memory': True})
        worksheet = workbook.add_worksheet("JTL Returns")
        header_bold = workbook.add_format({'bold': True})

        headers = [
            "Return ID", "Merchant Return No", "Fulfiller Return No", "Status",
            "Created At",
            "Customer Name", "Street", "City", "Zip", "Country", "Email", "Phone",
            "Return Item ID", "Product JFSKU", "Merchant SKU", "Product Name",
            "Outbound ID", "Quantity", "Reason", "Reason Note", "Condition",
            "Condition Note", "Item State"
        ]

        col_widths = [len(header) for header in headers]
        for col, header in enumerate(headers):
            worksheet.write(0, col, header, header_bold)

        row = 1
        for ret in returns:
            return_info = {
                'return_id': ret.get('returnId', ''),
                'merchant_no': ret.get('merchantReturnNumber', ''),
                'fulfiller_no': ret.get('fulfillerReturnNumber', ''),
                'state': ret.get('state', ''),
                'created_at': ret.get('modificationInfo', {}).get('createdAt', ''),
            }

            address = ret.get('customerAddress', {})
            customer_name = f"{address.get('firstname', '')} {address.get('lastname', '')}".strip()
            street = address.get('street', '')
            city = address.get('city', '')
            zip_code = address.get('zip', '')
            country = address.get('country', '')
            email = address.get('email', '')
            phone = address.get('phone', '')

            for i, item in enumerate(ret.get('items', [])):
                values = [
                    return_info['return_id'] if i == 0 else '',
                    return_info['merchant_no'] if i == 0 else '',
                    return_info['fulfiller_no'] if i == 0 else '',
                    return_info['state'] if i == 0 else '',
                    return_info['created_at'] if i == 0 else '',
                    customer_name if i == 0 else '',
                    street if i == 0 else '',
                    city if i == 0 else '',
                    zip_code if i == 0 else '',
                    country if i == 0 else '',
                    email if i == 0 else '',
                    phone if i == 0 else '',
                    item.get('returnItemId', ''),
                    item.get('jfsku', ''),
                    item.get('merchantSku', ''),
                    item.get('name', ''),
                    item.get('outboundId', ''),
                    item.get('quantity', ''),
                    item.get('reason', ''),
                    item.get('reasonNote', ''),
                    item.get('condition', ''),
                    item.get('conditionNote', ''),
                    item.get('state', ''),
                ]

                for col, value in enumerate(values):
                    text = str(value)
                    worksheet.write(row, col, text)
                    if len(text) > col_widths[col]:
                        col_widths[col] = len(text)
                row += 1

        for i, width in enumerate(col_widths):
            worksheet.set_column(i, i, width + 2)

        workbook.close()
        output.seek(0)

        attachment = self.env['ir.attachment'].create([{
            'name': 'JTL_Returns.xlsx',
            'type': 'binary',
            'datas': base64.b64encode(output.read()),
            'res_model': self._name,
            'res_id': self.id,
            'mimetype': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        }])
        return {
            'type': 'ir.actions.act_url',
            'url': f'/web/content/{attachment.id}?download=true',
            'target': 'self',
        }

    @api.model
    def auto_dlt_queues_logs(self):
        """
        Scheduled action that runs daily.
        Automatically deletes completed JTL queues and log lines older than configured days.
        """
        def delete_old_records(model_name, days_param, log_prefix, state_filter=True, limit=100):
            try:
                days = int(self.env['ir.config_parameter'].sudo().get_param(days_param, default='0'))
                if not days:
                    return
                domain = [('create_date', '<', datetime.now() - timedelta(days=days))]
                if state_filter:
                    domain.append(('state', '=', 'completed'))
                records = self.env[model_name].sudo().search(domain, limit=limit, order='create_date asc')
                if records:
                    records.unlink()
            except Exception as e:
                _logger.error("Failed to delete %s: %s", log_prefix, e)

        # Delete Queues
        if self.env['ir.config_parameter'].sudo().get_param(
                'jtl_ffn_connector_by_luumos.luumos_jtl_is_queue_delete'):
            delete_old_records('luumos.jtl.product.data.queue',
                               'jtl_ffn_connector_by_luumos.luumos_jtl_product_queue_dlt',
                               'JTL product queues')
            delete_old_records('luumos.jtl.stock.data.queue',
                               'jtl_ffn_connector_by_luumos.luumos_jtl_stock_queue_dlt',
                               'JTL stock queues')
            delete_old_records('luumos.jtl.outbound.data.queue',
                               'jtl_ffn_connector_by_luumos.luumos_jtl_outbound_queue_dlt',
                               'JTL outbound queues')
            delete_old_records('luumos.jtl.inbound.data.queue',
                               'jtl_ffn_connector_by_luumos.luumos_jtl_inbound_queue_dlt',
                               'JTL inbound queues')
        # Delete Logs
        if self.env['ir.config_parameter'].sudo().get_param(
                'jtl_ffn_connector_by_luumos.luumos_jtl_is_logs_delete'):
            delete_old_records('luumos.jtl.log.lines', 'jtl_ffn_connector_by_luumos.luumos_jtl_logs_dlt',
                               'JTL log lines', state_filter=False, limit=200)
            delete_old_records('luumos.jtl.execution.log', 'jtl_ffn_connector_by_luumos.luumos_jtl_execution_log_dlt',
                               'JTL execution log', state_filter=False, limit=500)
