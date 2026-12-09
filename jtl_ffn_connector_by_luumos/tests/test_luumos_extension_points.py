# -*- coding: utf-8 -*-
"""The extension points have safe defaults, and the settings that replaced
hard-wired values (time zone, API host, return locations, the delivery hold)
do what they say."""
from datetime import datetime
from unittest.mock import patch

import pytz

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestLuumosExtensionPoints(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        env['luumos.jtl.connector'].search([]).write({'active': False})
        cls.wh = env.ref('stock.warehouse0')
        cls.instance = env['luumos.jtl.connector'].create({'name': 'Test JTL defaults'})
        cls.partner = env['res.partner'].create({'name': 'Defaults Customer'})
        cls.product = env['product.product'].create({
            'name': 'Defaults Product', 'type': 'consu', 'is_storable': True,
        })
        cls.order = env['sale.order'].create({
            'partner_id': cls.partner.id,
            'order_line': [(0, 0, {'product_id': cls.product.id, 'product_uom_qty': 1})],
        })

    # ---- defaults ----------------------------------------------------------
    def test_sale_order_hooks_default_to_plain_odoo(self):
        line = self.order.order_line
        self.assertEqual(self.order._luumos_jtl_adjacent_service_lines(list(self.order.order_line), line), [])
        self.assertFalse(self.order._luumos_jtl_is_marketplace_order())
        self.assertEqual(self.order._luumos_jtl_return_allocation(line, 2, {}), [(line, 2)])
        self.assertEqual(self.order._luumos_jtl_return_line_vals(line, 1), {})
        self.assertFalse(line._luumos_jtl_is_free_line())

    def test_product_hooks_default(self):
        self.assertEqual(self.product._luumos_jtl_product_identifiers(self.env['product.supplierinfo']), {})
        self.assertEqual(
            self.product._luumos_jtl_origin_country(self.instance),
            self.env.company.country_id.code or '')
        domain = self.env['product.product']._luumos_jtl_periodic_stock_domain()
        self.assertIn(('luumos_jtl_external_id', '!=', False), domain)

    def test_picking_hold_follows_the_checkbox(self):
        picking = self.env['stock.picking'].create({
            'picking_type_id': self.wh.out_type_id.id,
            'partner_id': self.partner.id,
        })
        self.assertFalse(picking._luumos_jtl_outbound_held())
        picking.luumos_jtl_outbound_hold = True
        self.assertTrue(picking._luumos_jtl_outbound_held())
        domain = self.env['stock.picking']._luumos_jtl_outbound_exclusion_domain()
        self.assertNotIn(picking, self.env['stock.picking'].search(
            [('id', '=', picking.id)] + domain))
        # the default hooks do nothing and return nothing
        self.assertFalse(picking._luumos_jtl_ensure_carrier())
        self.assertFalse(picking._luumos_jtl_after_return_credit_note(self.env['account.move']))

    def test_return_queue_hooks_default(self):
        Line = self.env['luumos.jtl.return.data.queue.line']
        self.assertEqual(Line._luumos_jtl_return_to_sender_task_vals(self.order, {}), {})
        patterns = Line._luumos_jtl_note_ref_patterns()
        self.assertTrue(patterns)
        refs = Line._extract_note_refs({'internalNote': self.order.name,
                                        'externalNote': '', 'contact': ''})
        self.assertIn(self.order.name, refs)

    # ---- settings ----------------------------------------------------------
    def test_local_now_follows_the_instance_time_zone(self):
        utc_noon = datetime(2026, 1, 15, 12, 0, 0)
        with patch('odoo.fields.Datetime.now', return_value=utc_noon):
            self.instance.jtl_tz = 'Asia/Tokyo'
            self.assertEqual(self.instance._jtl_local_now().hour, 21)
            self.instance.jtl_tz = 'UTC'
            self.assertEqual(self.instance._jtl_local_now().hour, 12)
        self.instance.jtl_tz = False
        self.assertEqual(self.instance._jtl_timezone(), pytz.utc)

    def test_api_calls_go_to_the_configured_host(self):
        self.instance.jtl_api_base_url = 'https://jtl-sandbox.example.com/'
        seen = []

        class _Resp:
            status_code = 200
            ok = True
            reason = 'OK'
            text = '{}'
            content = b'{}'

            def json(self):
                return {}

        class _Session:
            def get(self, url, headers=None):
                seen.append(url)
                return _Resp()

        Connector = type(self.instance)
        with patch.object(Connector, '_get_requests_session', lambda s: _Session()), \
                patch.object(Connector, '_jtl_get_access_token', lambda s: 'token'):
            self.instance._make_jtl_api_call('/api/v1/merchant/products')
        self.assertEqual(seen, ['https://jtl-sandbox.example.com/api/v1/merchant/products'])

    def test_return_destination_uses_the_configured_locations(self):
        stock = self.wh.lot_stock_id
        arrived = self.env['stock.location'].create(
            {'name': 'Returns arrived', 'usage': 'internal', 'location_id': stock.id})
        hold = self.env['stock.location'].create(
            {'name': 'Returns announced', 'usage': 'internal', 'location_id': stock.id})
        self.instance.write({
            'jtl_stock_location_id': stock.id,
            'jtl_return_arrived_location_id': arrived.id,
            'jtl_return_hold_location_id': hold.id,
        })
        self.assertEqual(self.instance._jtl_return_destination(True), arrived)
        self.assertEqual(self.instance._jtl_return_destination(False), hold)
        self.instance.jtl_return_arrived_location_id = False
        self.assertEqual(self.instance._jtl_return_destination(True), stock)

    def test_authorize_link_is_url_encoded_and_stores_a_state(self):
        self.instance.write({
            'jtl_client_id': 'client id&x',
            'jtl_client_secret': 'secret',
            'jtl_redirect_uri': 'https://odoo.example.com/cb?a=1',
        })
        action = self.instance.action_get_authorization()
        self.assertIn('client_id=client+id%26x', action['url'])
        self.assertIn('redirect_uri=https%3A%2F%2Fodoo.example.com%2Fcb%3Fa%3D1', action['url'])
        self.assertGreaterEqual(len(self.instance.jtl_state_secret), 16)
