# -*- coding: utf-8 -*-
"""Deliveries: the Shopify edit window holds a delivery, a delivery Shopify
fulfilled never goes to JTL, and an order edit asks JTL to cancel once."""
from unittest.mock import patch

from odoo.tests import tagged

from .common import BridgeCase


class _Resp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.content = b'{}'
        self.text = ''
        self.ok = 200 <= status_code < 300
        self.reason = ''

    def json(self):
        return self._payload


@tagged('post_install', '-at_install', 'luumos_jtl_shopify_bridge')
class TestBridgeOutbounds(BridgeCase):

    def _open_delivery(self, order):
        order.action_confirm()
        delivery = order.picking_ids
        delivery.write({'luumos_jtl_sync': True, 'luumos_jtl_outbound_inbound_id': 'OUT-BRIDGE'})
        return delivery

    def test_edit_window_holds_the_delivery(self):
        delivery = self._open_delivery(self._order())
        Picking = type(delivery)
        with patch.object(Picking, '_luumos_shopify_order_edit_held', lambda p, **kw: True):
            self.assertTrue(delivery._luumos_jtl_outbound_held())
        with patch.object(Picking, '_luumos_shopify_order_edit_held', lambda p, **kw: False):
            self.assertFalse(delivery._luumos_jtl_outbound_held())
            delivery.luumos_jtl_outbound_hold = True
            self.assertTrue(delivery._luumos_jtl_outbound_held())

    def test_delivery_fulfilled_in_shopify_is_excluded(self):
        delivery = self._open_delivery(self._order())
        domain = [('id', '=', delivery.id)] + \
            self.env['stock.picking']._luumos_jtl_outbound_exclusion_domain()
        self.assertTrue(self.env['stock.picking'].search(domain))
        delivery.luumos_shopify_fulfillment_id = 'gid://shopify/Fulfillment/1'
        self.assertFalse(self.env['stock.picking'].search(domain))

    def test_3pl_hooks_drive_the_jtl_cancel(self):
        delivery = self._open_delivery(self._order())
        self.assertTrue(delivery._luumos_shopify_3pl_applies())
        context = delivery._luumos_shopify_3pl_skip_cancel_context()
        self.assertTrue(context.get('jtl_skip_outbound_cancel'))
        calls = []

        def fake_api(inst, endpoint, method='GET', payload=None, headers=None):
            calls.append((method, endpoint))
            if method == 'GET':
                cancelled = any(m == 'PUT' for m, _e in calls)
                return _Resp(200, {'outboundId': 'OUT-BRIDGE',
                                   'status': 'Canceled' if cancelled else 'Pending'})
            return _Resp(200, {})

        with patch.object(type(self.jtl), '_make_jtl_api_call', fake_api):
            self.assertEqual(delivery._luumos_shopify_3pl_cancel_blockers(), {})
            result = delivery._luumos_shopify_3pl_try_cancel(reason='edit')
        self.assertEqual(result, 'cancelled')
        self.assertEqual(len([c for c in calls if c[0] != 'GET']), 1)

    def test_line_change_under_the_skip_context_asks_jtl_nothing(self):
        """The connector drives the cancel during an order edit; the JTL
        connector's own release on a quantity change stays quiet."""
        order = self._order()
        delivery = self._open_delivery(order)
        line = order.order_line.filtered(lambda l: l.product_id == self.product)
        calls = []
        with patch.object(type(self.jtl), '_make_jtl_api_call',
                          lambda *a, **kw: calls.append(a) or _Resp(200, {})):
            line.with_context(**delivery._luumos_shopify_3pl_skip_cancel_context()).write(
                {'product_uom_qty': 2})
        self.assertFalse(calls)

    def test_delivery_of_another_channel_is_not_a_jtl_3pl_delivery_when_not_sent(self):
        order = self._order(shopify=False)
        order.action_confirm()
        self.assertFalse(order.picking_ids._luumos_shopify_3pl_applies())
