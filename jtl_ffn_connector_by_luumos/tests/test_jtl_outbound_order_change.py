# -*- coding: utf-8 -*-
"""Lowering an order line whose delivery is already at JTL
cancels the JTL outbound and sends the delivery again with what is left.
Several deliveries are checked at JTL before the first one is cancelled."""
import json
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged


class _Resp:
    def __init__(self, status, payload=None, text=None):
        self.status_code = status
        self._payload = payload
        self.content = json.dumps(payload).encode() if payload is not None else b''
        self.text = text if text is not None else self.content.decode()

    def json(self):
        return self._payload


@tagged('post_install', '-at_install')
class TestJtlOutboundOrderChange(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.wh = env.ref('stock.warehouse0')
        env['luumos.jtl.connector'].search([]).write({'active': False})
        cls.instance = env['luumos.jtl.connector'].create({'name': 'Test JTL T19352 change'})
        cls.Connector = type(cls.instance)
        cls.customer = env['res.partner'].create({'name': 'Customer T19352'})
        cls.shoe = env['product.product'].create({
            'name': 'Shoe T19352', 'type': 'consu', 'is_storable': True,
            'list_price': 100, 'luumos_jtl_external_id': 'JF-SHOE-T19352',
        })
        cls.bag = env['product.product'].create({
            'name': 'Bag T19352', 'type': 'consu', 'is_storable': True,
            'list_price': 20, 'luumos_jtl_external_id': 'JF-BAG-T19352',
        })
        for product in (cls.shoe, cls.bag):
            env['stock.quant']._update_available_quantity(
                product, cls.wh.lot_stock_id, 20)

    def _order(self, shoe_qty=2):
        order = self.env['sale.order'].create({
            'partner_id': self.customer.id,
            'warehouse_id': self.wh.id,
            'order_line': [
                (0, 0, {'product_id': self.shoe.id, 'product_uom_qty': shoe_qty}),
                (0, 0, {'product_id': self.bag.id, 'product_uom_qty': 1}),
            ],
        })
        order.action_confirm()
        picking = order.picking_ids
        self.assertEqual(len(picking), 1)
        picking.write({'luumos_jtl_sync': True, 'luumos_jtl_outbound_inbound_id': 'OUT-C19352',
                       'luumos_jtl_sync_process': 'success'})
        return order, picking

    def _jtl(self, statuses, put=None):
        statuses = list(statuses)
        calls = []

        def fake(conn, endpoint, method="GET", payload=None, headers=None):
            calls.append((method, endpoint, payload))
            if method == 'PUT':
                return put
            answer = statuses.pop(0)
            if isinstance(answer, int):
                return _Resp(answer, {'errorCode': {'code': 'X'}})
            return _Resp(200, {'status': answer})
        return patch.object(self.Connector, '_make_jtl_api_call', fake), calls

    def _line(self, order, product):
        return order.order_line.filtered(lambda l: l.product_id == product)

    # ------------------------------------------------------------------
    def test_lower_qty_cancels_and_resends(self):
        order, picking = self._order()
        done_line = self.env['luumos.jtl.outbound.data.queue.line'].create({
            'jtl_instance_id': self.instance.id,
            'jtl_delivery_id': picking.id,
            'jtl_type': 'export',
            'state': 'done',
        })
        patcher, calls = self._jtl(['Acknowledged', 'Canceled'], put=_Resp(204))
        with patcher:
            self._line(order, self.shoe).product_uom_qty = 1
        put = [c for c in calls if c[0] == 'PUT']
        self.assertEqual(len(put), 1)
        self.assertEqual(put[0][2]['status'], 'Canceled')
        self.assertIn(order.name, put[0][2]['cancelReason'])
        self.assertFalse(picking.luumos_jtl_outbound_inbound_id)
        self.assertFalse(picking.luumos_jtl_sync)
        self.assertFalse(picking.luumos_jtl_sync_process)
        self.assertNotEqual(picking.state, 'cancel')
        shoe_qty = sum(picking.move_ids.filtered(
            lambda m: m.product_id == self.shoe and m.state != 'cancel'
        ).mapped('product_uom_qty'))
        self.assertEqual(shoe_qty, 1)
        # the old done export line no longer stops the cron from re-queueing
        self.assertTrue(done_line.exists())
        self.assertFalse(self.env['stock.picking']._jtl_already_queued_outbound(
            picking, self.instance))
        self.assertIn('sent to JTL again', picking.message_ids[0].body)

    def test_lower_qty_too_late_is_refused(self):
        order, picking = self._order()
        patcher, calls = self._jtl(['Pickprocess'])
        with patcher, self.assertRaises(UserError):
            self._line(order, self.shoe).product_uom_qty = 1
        self.assertFalse([c for c in calls if c[0] == 'PUT'])
        self.assertEqual(self._line(order, self.shoe).product_uom_qty, 2)
        self.assertEqual(picking.luumos_jtl_outbound_inbound_id, 'OUT-C19352')

    def test_lower_qty_jtl_down_is_refused(self):
        order, picking = self._order()
        patcher, calls = self._jtl([503])
        with patcher, self.assertRaises(UserError):
            self._line(order, self.shoe).product_uom_qty = 1
        self.assertEqual(picking.luumos_jtl_outbound_inbound_id, 'OUT-C19352')

    def test_raise_qty_cancels_and_resends(self):
        """Order edits: the extra units join the open delivery, which JTL
        would otherwise never hear about."""
        order, picking = self._order()
        patcher, calls = self._jtl(['Acknowledged', 'Canceled'], put=_Resp(204))
        with patcher:
            self._line(order, self.shoe).product_uom_qty = 3
        self.assertEqual(len([c for c in calls if c[0] == 'PUT']), 1)
        self.assertFalse(picking.luumos_jtl_outbound_inbound_id)
        shoe_qty = sum(picking.move_ids.filtered(
            lambda m: m.product_id == self.shoe and m.state != 'cancel'
        ).mapped('product_uom_qty'))
        self.assertEqual(shoe_qty, 3)

    def test_raise_qty_too_late_is_refused(self):
        order, picking = self._order()
        patcher, calls = self._jtl(['Pickprocess'])
        with patcher, self.assertRaises(UserError):
            self._line(order, self.shoe).product_uom_qty = 3
        self.assertEqual(self._line(order, self.shoe).product_uom_qty, 2)
        self.assertEqual(picking.luumos_jtl_outbound_inbound_id, 'OUT-C19352')

    def test_added_line_cancels_and_resends(self):
        order, picking = self._order()
        belt = self.env['product.product'].create({
            'name': 'Belt T19352', 'type': 'consu', 'is_storable': True,
            'list_price': 10, 'luumos_jtl_external_id': 'JF-BELT-T19352'})
        patcher, calls = self._jtl(['Acknowledged', 'Canceled'], put=_Resp(204))
        with patcher:
            order.write({'order_line': [(0, 0, {
                'product_id': belt.id, 'product_uom_qty': 1})]})
        self.assertEqual(len([c for c in calls if c[0] == 'PUT']), 1)
        self.assertFalse(picking.luumos_jtl_outbound_inbound_id)
        self.assertIn(belt, order.picking_ids.move_ids.product_id)

    def test_added_line_too_late_is_refused(self):
        order, picking = self._order()
        patcher, calls = self._jtl(['Pickprocess'])
        with patcher, self.assertRaises(UserError):
            order.write({'order_line': [(0, 0, {
                'product_id': self.bag.id, 'product_uom_qty': 1})]})
        self.assertEqual(len(order.order_line), 2)
        self.assertEqual(picking.luumos_jtl_outbound_inbound_id, 'OUT-C19352')

    def test_service_line_and_unsynced_make_no_call(self):
        order, picking = self._order()
        fee = self.env['product.product'].create({
            'name': 'Fee T19352', 'type': 'service', 'list_price': 5})
        patcher, calls = self._jtl([])
        with patcher:
            order.write({'order_line': [(0, 0, {
                'product_id': fee.id, 'product_uom_qty': 1})]})
        self.assertFalse(calls)
        self.assertEqual(picking.luumos_jtl_outbound_inbound_id, 'OUT-C19352')

        order2, picking2 = self._order()
        picking2.write({'luumos_jtl_sync': False, 'luumos_jtl_outbound_inbound_id': False})
        patcher, calls = self._jtl([])
        with patcher:
            self._line(order2, self.shoe).product_uom_qty = 1
            self._line(order2, self.shoe).product_uom_qty = 4
        self.assertFalse(calls)

    def test_batch_cancel_checks_all_before_any_put(self):
        _o1, first = self._order()
        _o2, second = self._order()
        second.luumos_jtl_outbound_inbound_id = 'OUT-C19352-B'
        # precheck: first Pending, second Pickprocess -> stop before any PUT
        patcher, calls = self._jtl(['Pending', 'Pickprocess'])
        with patcher, self.assertRaises(UserError):
            (first | second).action_cancel()
        self.assertFalse([c for c in calls if c[0] == 'PUT'])

    def test_batch_cancel_automated_skips_the_blocked_one(self):
        _o1, first = self._order()
        _o2, second = self._order()
        second.luumos_jtl_outbound_inbound_id = 'OUT-C19352-B'
        results = {}
        # precheck (Pending, Pickprocess), then first: GET Pending, PUT, GET Canceled
        patcher, calls = self._jtl(['Pending', 'Pickprocess', 'Pending', 'Canceled'],
                                   put=_Resp(204))
        with patcher:
            (first | second).with_context(
                jtl_outbound_cancel_results=results).action_cancel()
        self.assertEqual(results, {first.id: 'cancelled', second.id: 'too_late'})
        self.assertEqual(first.state, 'cancel')
        self.assertNotEqual(second.state, 'cancel')
