# -*- coding: utf-8 -*-
"""The inbound queue no longer sticks on a rejected transfer.

A 400 from JTL without errorMetaData (for example two zero-quantity moves)
must still be recorded, and must not leave a pile of open queue lines for
the same picking.
"""
import json
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged


class _Resp:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload
        self.content = json.dumps(payload).encode() if payload is not None else b''
        self.text = self.content.decode()

    def json(self):
        return self._payload


@tagged('post_install', '-at_install')
class TestJtlInboundQueueRobustness(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.wh = env.ref('stock.warehouse0')
        cls.wh.luumos_jtl_warehouse_id = 'WH-T18242'
        cls.stock = cls.wh.lot_stock_id
        cls.supplier_loc = env.ref('stock.stock_location_suppliers')
        env['luumos.jtl.connector'].search([]).write({'active': False})
        cls.instance = env['luumos.jtl.connector'].create({
            'name': 'Test JTL T18242',
            'jtl_stock_location_id': cls.stock.id,
            'jtl_stock_warehouse_id': cls.wh.id,
            'jtl_inbound_operation_types_ids': [(6, 0, [cls.wh.in_type_id.id])],
            'jtl_inbound_trigger_status': 'assigned',
        })
        cls.product = env['product.product'].create({
            'name': 'Inbound Shoe T18242',
            'type': 'consu',
            'is_storable': True,
            'default_code': 'T18242-A',
            'luumos_jtl_external_id': 'JF-T18242-A',
        })
        cls.product_b = env['product.product'].create({
            'name': 'Inbound Shoe T18242 B',
            'type': 'consu',
            'is_storable': True,
            'default_code': 'T18242-B',
            'luumos_jtl_external_id': 'JF-T18242-B',
        })
        cls.Connector = type(cls.instance)
        cls.Line = cls.env['luumos.jtl.inbound.data.queue.line']

    def _receipt(self, qtys=(4,)):
        products = [self.product, self.product_b]
        picking = self.env['stock.picking'].create({
            'picking_type_id': self.wh.in_type_id.id,
            'location_id': self.supplier_loc.id,
            'location_dest_id': self.stock.id,
            'move_ids': [(0, 0, {
                'name': products[i].name,
                'product_id': products[i].id,
                'product_uom_qty': qty,
                'product_uom': products[i].uom_id.id,
                'location_id': self.supplier_loc.id,
                'location_dest_id': self.stock.id,
            }) for i, qty in enumerate(qtys)],
        })
        picking.action_confirm()
        return picking

    def _line(self, picking):
        queue = self.env['luumos.jtl.inbound.data.queue'].create({
            'jtl_instance_id': self.instance.id, 'sync_type': 'cron'})
        return self.Line.create({
            'jtl_instance_id': self.instance.id,
            'jtl_inbound_queue_id': queue.id,
            'jtl_delivery_id': picking.id,
            'jtl_type': 'export',
        })

    def _run(self, post_response, posted=None):
        def fake(conn, endpoint, method="GET", payload=None, headers=None):
            if method == 'POST':
                if posted is not None:
                    posted.append(payload)
                return post_response(payload) if callable(post_response) else post_response
            return _Resp(200, {'items': []})
        with patch.object(self.Connector, '_make_jtl_api_call', fake):
            self.Line.jtl_process_inbound_queue_lines()

    def _messages(self, line):
        return line.jtl_log_lines_ids.mapped('message')

    def test_zero_quantity_moves_are_left_out(self):
        picking = self._receipt(qtys=(4, 0))
        line = self._line(picking)
        posted = []
        self._run(_Resp(201, {'inboundId': 'IN-1'}), posted)
        self.assertEqual(line.state, 'done')
        self.assertEqual([i['jfsku'] for i in posted[0]['items']], ['JF-T18242-A'])

    def test_validation_400_fails_with_jtl_message(self):
        line = self._line(self._receipt())
        self._run(_Resp(400, {'errorCode': {'code': 'Validation'}, 'message': 'quantity must be > 0'}))
        self.assertEqual(line.state, 'failed')
        self.assertEqual(line.jtl_delivery_id.luumos_jtl_sync_process, 'failed')
        self.assertTrue(any('quantity must be > 0' in m for m in self._messages(line)))

    def test_cancelled_picking_line_is_cancelled_without_a_call(self):
        picking = self._receipt()
        picking.action_cancel()
        line = self._line(picking)
        posted = []
        self._run(_Resp(201, {'inboundId': 'IN-X'}), posted)
        self.assertEqual(line.state, 'cancel')
        self.assertFalse(posted)

    def test_deleted_picking_line_is_cancelled(self):
        line = self._line(self._receipt())
        line.jtl_delivery_id = False
        self._run(_Resp(201, {'inboundId': 'IN-X'}))
        self.assertEqual(line.state, 'cancel')

    def test_second_line_for_a_synced_picking_closes_as_done(self):
        picking = self._receipt()
        first, second = self._line(picking), self._line(picking)
        posted = []
        self._run(_Resp(201, {'inboundId': 'IN-2'}), posted)
        self.assertEqual(len(posted), 1)
        self.assertEqual((first | second).mapped('state'), ['done', 'done'])

    def test_already_queued_picking_is_not_queued_again(self):
        picking = self._receipt()
        self._line(picking)
        self.assertEqual(picking._jtl_already_queued_inbound(picking, self.instance), picking)
        self.Line.search([('jtl_delivery_id', '=', picking.id)]).write({'state': 'cancel'})
        self.assertFalse(picking._jtl_already_queued_inbound(picking, self.instance))

    def test_failing_lines_do_not_block_the_slots(self):
        failing = self.Line
        for _ in range(5):
            failing |= self._line(self._receipt())
        failing.write({'state': 'failed'})
        fresh = self._line(self._receipt())
        self._run(lambda p: _Resp(201, {'inboundId': 'IN-' + p['merchantInboundNumber']}))
        self.assertEqual(fresh.state, 'done')

    def test_skipped_lines_do_not_take_a_slot(self):
        for _ in range(5):
            picking = self._receipt()
            picking.action_cancel()
            self._line(picking)
        good = self._line(self._receipt())
        self._run(_Resp(201, {'inboundId': 'IN-G'}))
        self.assertEqual(good.state, 'done')
