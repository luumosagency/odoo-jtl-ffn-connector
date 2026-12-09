# -*- coding: utf-8 -*-
"""Nightly inbound aggregation, reconcile step: read a sent batch back from
JTL and distribute what the fulfiller received over the batch pickings.

Covered here:
- Receipted in full: every picking validated with its own quantities;
- PartiallyReceipted: nothing touched, status pushed to the pickings so the
  stock reconcile treats the SKU as in-flight;
- Closed short: FIFO by scheduled_date, the short picking gets a backorder
  that is detached from the batch and re-announced the next night;
- Closed with nothing received: pickings untouched, detached, re-announced,
  one failed log line;
- a picking that gets nothing while earlier ones are filled is rolled over;
- overage (more than announced, or a SKU never announced) becomes one
  validated adjustment receipt, unknown jfskus only log;
- the configured overage operation type is honoured;
- the nightly run reconciles before it sends, an unreconciled previous
  batch blocks tonight's send, and the form button is idempotent.
"""
from datetime import date, datetime
from unittest.mock import patch

import pytz

from odoo import fields
from odoo.tests import TransactionCase, tagged


class _FakeResponse:
    def __init__(self, status_code, payload=None, text=''):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text
        self.content = b'x' if payload is not None else b''

    def json(self):
        return self._payload


JFA, JFB = 'JFA00000001', 'JFB00000001'


@tagged('post_install', '-at_install')
class TestInboundBatchReconcile(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.wh = env.ref('stock.warehouse0')
        cls.wh.luumos_jtl_warehouse_id = 'WH-JTL'
        cls.receipt_type = cls.wh.in_type_id
        cls.supplier_loc = env.ref('stock.stock_location_suppliers')
        cls.stock_loc = cls.wh.lot_stock_id
        env['luumos.jtl.connector'].search([]).write({'active': False})
        cls.instance = env['luumos.jtl.connector'].create({
            'name': 'Test JTL',
            'jtl_tz': 'Europe/Zurich',
            'jtl_stock_warehouse_id': cls.wh.id,
            'jtl_stock_location_id': cls.stock_loc.id,
            'jtl_inbound_operation_types_ids': [(6, 0, [cls.receipt_type.id])],
            'jtl_reconcile_exclude_picking_type_ids': [(6, 0, [cls.receipt_type.id])],
            'jtl_inbound_trigger_status': 'assigned',
            'inbound_sync_date': '2026-01-01 00:00:00',
        })
        cls.supplier_a = env['res.partner'].create({
            'name': 'Supplier A', 'ref': 'SUPA', 'is_company': True,
            'luumos_jtl_inbound_handling': 'aggregated_nightly',
        })
        cls.prod_a = env['product.product'].create({
            'name': 'Sparkle 38', 'default_code': 'SP-38', 'type': 'consu',
            'is_storable': True, 'luumos_jtl_external_id': JFA,
        })
        cls.prod_b = env['product.product'].create({
            'name': 'Sparkle 39', 'default_code': 'SP-39', 'type': 'consu',
            'is_storable': True, 'luumos_jtl_external_id': JFB,
        })
        cls.tonight = date(2026, 10, 16)
        cls.last_night = date(2026, 10, 15)

    # ---- helpers -------------------------------------------------------
    def _receipt(self, lines, scheduled=None, partner=None):
        partner = partner or self.supplier_a
        picking = self.env['stock.picking'].create({
            'partner_id': partner.id,
            'picking_type_id': self.receipt_type.id,
            'location_id': self.supplier_loc.id,
            'location_dest_id': self.stock_loc.id,
            'move_ids': [(0, 0, {
                'name': product.name,
                'product_id': product.id,
                'product_uom_qty': qty,
                'product_uom': product.uom_id.id,
                'location_id': self.supplier_loc.id,
                'location_dest_id': self.stock_loc.id,
            }) for product, qty in lines],
        })
        picking.action_confirm()
        if scheduled:
            picking.scheduled_date = scheduled
        self.assertEqual(picking.state, 'assigned')
        return picking

    def _sent_batch(self, pickings, inbound_id='IN-OLD', night=None):
        night = night or self.last_night
        now = fields.Datetime.now()
        batch = self.env['luumos.jtl.inbound.batch'].create({
            'supplier_id': self.supplier_a.id,
            'jtl_instance_id': self.instance.id,
            'merchant_inbound_number': f"SUPA-{night:%Y%m%d}",
            'night_date': night,
            'jtl_inbound_id': inbound_id,
        })
        pickings.write({
            'luumos_jtl_inbound_batch_id': batch.id,
            'luumos_jtl_sync': True,
            'luumos_jtl_sync_process': 'success',
            'luumos_jtl_last_sync_date': now,
            'luumos_jtl_initial_sync': now,
        })
        return batch

    @staticmethod
    def _jtl(status, items, inbound_id='IN-OLD'):
        return {'inboundId': inbound_id, 'status': status, 'items': [
            {'inboundItemId': str(i), 'jfsku': jfsku, 'quantity': qty, 'quantityOpen': open_qty}
            for i, (jfsku, qty, open_qty) in enumerate(items, 1)]}

    def _reconcile(self, batch, payload=None, response=None):
        response = response or _FakeResponse(200, payload)
        calls = []

        def fake(inst, endpoint, method="GET", payload=None, headers=None):
            calls.append((method, endpoint))
            return response

        with patch.object(type(self.instance), '_make_jtl_api_call', fake):
            result = batch._reconcile_from_jtl()
        return result, calls

    def _local(self, hour, minute=0, day=None):
        day = day or self.tonight
        return pytz.timezone('Europe/Zurich').localize(
            datetime(day.year, day.month, day.day, hour, minute))

    def _run(self, force=True, when=None, api=None):
        calls = []
        api = api or {}

        def fake_api(inst, endpoint, method="GET", payload=None, headers=None):
            calls.append((method, endpoint, payload))
            key = (method, endpoint.split('?')[0])
            handler = api.get(key) or api.get(method)
            if handler is None:
                return _FakeResponse(201, {'inboundId': 'IN-NEW', 'status': 'Preparation'})
            return handler(endpoint, payload) if callable(handler) else handler

        Connector = type(self.instance)
        with patch.object(Connector, '_make_jtl_api_call', fake_api), \
                patch.object(Connector, '_jtl_local_now', lambda s: when or self._local(21, 30)):
            summary = self.env['luumos.jtl.connector'].sync_jtl_supplier_inbound_batches(force=force)
        return summary, calls

    def _qty(self, product):
        return product.with_context(location=self.stock_loc.id).qty_available

    def _backorders(self, picking):
        return self.env['stock.picking'].search([('backorder_id', '=', picking.id)])

    def _done_qty(self, picking, product):
        return sum(picking.move_ids.filtered(
            lambda m: m.product_id == product and m.state == 'done').mapped('quantity'))

    # ---- tests ---------------------------------------------------------
    def test_receipted_in_full_validates_everything(self):
        p1 = self._receipt([(self.prod_a, 3), (self.prod_b, 1)])
        p2 = self._receipt([(self.prod_a, 2)])
        batch = self._sent_batch(p1 | p2)
        before_a, before_b = self._qty(self.prod_a), self._qty(self.prod_b)
        (outcome, detail, logs), calls = self._reconcile(
            batch, self._jtl('Receipted', [(JFA, 5, 0), (JFB, 1, 0)]))
        self.assertEqual(outcome, 'reconciled', detail)
        self.assertEqual(calls, [('GET', '/api/v1/merchant/inbounds/IN-OLD')])
        self.assertFalse(logs)
        self.assertEqual((p1.state, p2.state), ('done', 'done'))
        self.assertEqual(self._done_qty(p1, self.prod_a), 3)
        self.assertEqual(self._done_qty(p1, self.prod_b), 1)
        self.assertEqual(self._done_qty(p2, self.prod_a), 2)
        self.assertFalse(self._backorders(p1) | self._backorders(p2))
        self.assertTrue(batch.reconciled)
        self.assertTrue(batch.reconciled_date)
        self.assertFalse(batch.overage_picking_id)
        self.assertEqual(batch.jtl_status, 'Receipted')
        self.assertEqual(p1.luumos_jtl_shipping_status, 'Receipted')
        self.assertTrue(p1.luumos_jtl_validation_date)
        self.assertEqual(self._qty(self.prod_a), before_a + 5)
        self.assertEqual(self._qty(self.prod_b), before_b + 1)

    def test_partially_receipted_waits_and_marks_in_flight(self):
        p1 = self._receipt([(self.prod_a, 3)])
        batch = self._sent_batch(p1)
        (outcome, detail, logs), _ = self._reconcile(
            batch, self._jtl('PartiallyReceipted', [(JFA, 3, 2)]))
        self.assertEqual(outcome, 'waiting')
        self.assertIn('PartiallyReceipted', detail)
        self.assertFalse(batch.reconciled)
        self.assertEqual(p1.state, 'assigned')
        self.assertEqual(p1.luumos_jtl_shipping_status, 'PartiallyReceipted')
        self.assertEqual(batch.jtl_status, 'PartiallyReceipted')
        # the stock reconcile now treats the SKU as in-flight
        pending = self.env['luumos.jtl.connector']._reconcile_pending_inbound_product_ids(self.instance)
        self.assertIn(self.prod_a.id, pending)

    def test_closed_short_fifo_by_scheduled_date_then_backorder(self):
        late = self._receipt([(self.prod_a, 3)], scheduled='2026-10-12 08:00:00')
        early = self._receipt([(self.prod_a, 3)], scheduled='2026-10-10 08:00:00')
        batch = self._sent_batch(late | early)
        (outcome, detail, logs), _ = self._reconcile(batch, self._jtl('Closed', [(JFA, 6, 2)]))
        self.assertEqual(outcome, 'reconciled', detail)
        self.assertEqual(early.state, 'done')
        self.assertEqual(self._done_qty(early, self.prod_a), 3)
        self.assertEqual(late.state, 'done')
        self.assertEqual(self._done_qty(late, self.prod_a), 1)
        bo = self._backorders(late)
        self.assertEqual(len(bo), 1)
        self.assertEqual(bo.state, 'assigned')
        self.assertEqual(bo.move_ids.product_uom_qty, 2)
        self.assertFalse(bo.luumos_jtl_inbound_batch_id)
        self.assertFalse(bo.luumos_jtl_sync)
        self.assertFalse(bo.luumos_jtl_sync_process)
        self.assertFalse(bo.luumos_jtl_shipping_status)
        self.assertTrue(batch.reconciled)
        self.assertEqual(batch.picking_ids, late | early)
        self.assertFalse(logs)
        # tonight the writer announces the backorder again
        summary, calls = self._run()
        posts = [c for c in calls if c[0] == 'POST']
        self.assertEqual(len(posts), 1)
        self.assertEqual([(i['jfsku'], i['quantity']) for i in posts[0][2]['items']], [(JFA, 2)])
        self.assertTrue(bo.luumos_jtl_inbound_batch_id)
        self.assertNotEqual(bo.luumos_jtl_inbound_batch_id, batch)

    def test_closed_with_nothing_received_rolls_pickings_over(self):
        p1 = self._receipt([(self.prod_a, 3)])
        batch = self._sent_batch(p1)
        (outcome, detail, logs), _ = self._reconcile(batch, self._jtl('Closed', [(JFA, 3, 3)]))
        self.assertEqual(outcome, 'reconciled', detail)
        self.assertEqual(p1.state, 'assigned')
        self.assertEqual(p1.move_ids.quantity, 3)
        self.assertFalse(p1.luumos_jtl_inbound_batch_id)
        self.assertFalse(p1.luumos_jtl_sync)
        self.assertFalse(p1.luumos_jtl_sync_process)
        self.assertTrue(batch.reconciled)
        self.assertEqual(len(logs), 1)
        self.assertIn('without a single unit', logs.message)
        self.assertEqual(logs.res_id, batch.id)
        summary, calls = self._run()
        posts = [c for c in calls if c[0] == 'POST']
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][2]['items'][0]['quantity'], 3)
        self.assertTrue(p1.luumos_jtl_inbound_batch_id)

    def test_picking_that_gets_nothing_is_rolled_over(self):
        early = self._receipt([(self.prod_a, 3)], scheduled='2026-10-10 08:00:00')
        late = self._receipt([(self.prod_a, 3)], scheduled='2026-10-12 08:00:00')
        batch = self._sent_batch(early | late)
        (outcome, detail, logs), _ = self._reconcile(batch, self._jtl('Closed', [(JFA, 6, 3)]))
        self.assertEqual(outcome, 'reconciled', detail)
        self.assertEqual(early.state, 'done')
        self.assertEqual(late.state, 'assigned')
        self.assertEqual(late.move_ids.quantity, 3)
        self.assertFalse(self._backorders(late))
        self.assertFalse(late.luumos_jtl_inbound_batch_id)
        self.assertEqual(batch.picking_ids, early)
        self.assertFalse(logs)

    def test_mixed_sku_picking_backorders_the_missing_sku(self):
        p1 = self._receipt([(self.prod_a, 2), (self.prod_b, 2)])
        batch = self._sent_batch(p1)
        (outcome, detail, logs), _ = self._reconcile(
            batch, self._jtl('Closed', [(JFA, 2, 0), (JFB, 2, 2)]))
        self.assertEqual(outcome, 'reconciled', detail)
        self.assertEqual(p1.state, 'done')
        self.assertEqual(self._done_qty(p1, self.prod_a), 2)
        self.assertEqual(self._done_qty(p1, self.prod_b), 0)
        bo = self._backorders(p1)
        self.assertEqual(len(bo), 1)
        self.assertEqual(bo.move_ids.product_id, self.prod_b)
        self.assertEqual(bo.move_ids.product_uom_qty, 2)
        self.assertEqual(bo.state, 'assigned')
        self.assertFalse(bo.luumos_jtl_inbound_batch_id)

    def test_overage_books_a_validated_adjustment(self):
        p1 = self._receipt([(self.prod_a, 3)])
        batch = self._sent_batch(p1)
        before_a, before_b = self._qty(self.prod_a), self._qty(self.prod_b)
        (outcome, detail, logs), _ = self._reconcile(
            batch, self._jtl('Receipted', [(JFA, 5, 0), (JFB, 2, 0)]))
        self.assertEqual(outcome, 'reconciled', detail)
        self.assertFalse(logs)
        self.assertEqual(p1.state, 'done')
        self.assertEqual(self._done_qty(p1, self.prod_a), 3)
        ov = batch.overage_picking_id
        self.assertTrue(ov)
        self.assertEqual(ov.state, 'done')
        self.assertTrue(ov.luumos_jtl_inbound_overage)
        self.assertTrue(ov.luumos_jtl_sync)
        self.assertEqual(ov.luumos_jtl_inbound_batch_id, batch)
        self.assertEqual(ov.partner_id, self.supplier_a)
        self.assertEqual(ov.picking_type_id, self.receipt_type)
        self.assertEqual(ov.location_id, self.supplier_a.property_stock_supplier)
        self.assertEqual(ov.location_dest_id, self.stock_loc)
        self.assertIn('SUPA-20261015 overage', ov.origin)
        self.assertFalse(ov.purchase_id)
        self.assertEqual({(m.product_id, m.quantity) for m in ov.move_ids},
                         {(self.prod_a, 2), (self.prod_b, 2)})
        self.assertEqual(self._qty(self.prod_a), before_a + 5)
        self.assertEqual(self._qty(self.prod_b), before_b + 2)
        self.assertIn(ov, batch.picking_ids)

    def test_overage_of_unknown_jfsku_only_logs(self):
        p1 = self._receipt([(self.prod_a, 3)])
        batch = self._sent_batch(p1)
        (outcome, detail, logs), _ = self._reconcile(
            batch, self._jtl('Receipted', [(JFA, 3, 0), ('ZZZ99999999', 4, 0)]))
        self.assertEqual(outcome, 'reconciled', detail)
        self.assertTrue(batch.reconciled)
        self.assertFalse(batch.overage_picking_id)
        self.assertEqual(len(logs), 1)
        self.assertIn('ZZZ99999999', logs.message)
        self.assertEqual(logs.log_line_type, 'fail')

    def test_overage_operation_type_is_configurable(self):
        alt = self.env['stock.picking.type'].create({
            'name': 'JTL Overage', 'code': 'incoming', 'sequence_code': 'OVR',
            'warehouse_id': self.wh.id,
            'default_location_src_id': self.supplier_loc.id,
            'default_location_dest_id': self.stock_loc.id,
        })
        self.instance.jtl_inbound_overage_picking_type_id = alt
        p1 = self._receipt([(self.prod_a, 1)])
        batch = self._sent_batch(p1)
        (outcome, detail, logs), _ = self._reconcile(batch, self._jtl('Receipted', [(JFA, 3, 0)]))
        self.assertEqual(outcome, 'reconciled', detail)
        self.assertEqual(batch.overage_picking_id.picking_type_id, alt)
        self.assertEqual(batch.overage_picking_id.move_ids.quantity, 2)
        self.assertEqual(batch.overage_picking_id.state, 'done')

    def test_nightly_run_reconciles_before_sending(self):
        p1 = self._receipt([(self.prod_a, 3)])
        batch = self._sent_batch(p1)
        p2 = self._receipt([(self.prod_a, 2)])
        summary, calls = self._run(api={
            ('GET', '/api/v1/merchant/inbounds/IN-OLD'): _FakeResponse(200, self._jtl('Receipted', [(JFA, 3, 0)])),
        })
        self.assertEqual([c[0] for c in calls], ['GET', 'POST'])
        self.assertEqual(len(summary['reconciled']), 1)
        self.assertEqual(len(summary['sent']), 1)
        self.assertEqual(summary['skipped'], [])
        self.assertTrue(batch.reconciled)
        self.assertEqual(p1.state, 'done')
        self.assertTrue(p2.luumos_jtl_inbound_batch_id)
        self.assertNotEqual(p2.luumos_jtl_inbound_batch_id, batch)
        self.assertEqual(p2.luumos_jtl_inbound_batch_id.merchant_inbound_number, 'SUPA-20261016')

    def test_unreconciled_receipted_previous_batch_blocks_tonight(self):
        p1 = self._receipt([(self.prod_a, 3)])
        batch = self._sent_batch(p1)
        batch.write({'jtl_status': 'Receipted', 'jtl_status_date': fields.Datetime.now()})
        self._receipt([(self.prod_a, 2)])
        summary, calls = self._run(api={
            ('GET', '/api/v1/merchant/inbounds/IN-OLD'): _FakeResponse(500, None, 'down'),
        })
        self.assertEqual([c[0] for c in calls], ['GET'])
        self.assertEqual(len(summary['reconcile_failed']), 1)
        self.assertEqual(len(summary['skipped']), 1)
        self.assertIn('could not be reconciled', summary['skipped'][0][2])
        self.assertFalse(batch.reconciled)
        self.assertEqual(p1.state, 'assigned')

    def test_form_button_reconciles_once(self):
        p1 = self._receipt([(self.prod_a, 3)])
        batch = self._sent_batch(p1)
        calls = []

        def fake(inst, endpoint, method="GET", payload=None, headers=None):
            calls.append(endpoint)
            return _FakeResponse(200, self._jtl('Receipted', [(JFA, 3, 0)]))

        with patch.object(type(self.instance), '_make_jtl_api_call', fake):
            action = batch.action_reconcile_from_jtl()
            self.assertEqual(action['params']['type'], 'success')
            self.assertTrue(batch.reconciled)
            self.assertEqual(p1.state, 'done')
            action = batch.action_reconcile_from_jtl()
        self.assertEqual(len(calls), 1)
        self.assertEqual(action['params']['type'], 'success')
        self.assertIn('already reconciled', action['params']['message'])
