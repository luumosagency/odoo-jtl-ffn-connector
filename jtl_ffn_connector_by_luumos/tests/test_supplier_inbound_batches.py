# -*- coding: utf-8 -*-
"""Nightly inbound aggregation: one JTL inbound per supplier per night
instead of one per receipt.

Covered here:
- suppliers on the default 1:1 handling are untouched (the 1:1 cron still
  queues them, the nightly writer ignores them);
- an aggregated supplier gets exactly one POST with per-SKU quantities summed
  across all of tonight's receipts, the pickings are linked to the batch and
  the 1:1 cron leaves them alone;
- the "previous night still open at JTL" gate (Preparation/Pending or an
  unverifiable GET) skips the supplier and raises a failed log line;
- the local time gate and the once-per-day stamp, plus the manual force run;
- a receipt carrying a product without a jfsku is left out with its own log;
- a duplicate 400 adopts the existing JTL inbound; an already-sent night is
  not resent; a vendor contact is grouped under its company.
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


@tagged('post_install', '-at_install')
class TestSupplierInboundBatches(TransactionCase):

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
            'jtl_inbound_trigger_status': 'assigned',
            'inbound_sync_date': '2026-01-01 00:00:00',
        })
        cls.supplier_a = env['res.partner'].create({
            'name': 'Supplier A', 'ref': 'SUPA', 'is_company': True,
            'luumos_jtl_inbound_handling': 'aggregated_nightly',
        })
        cls.supplier_a_contact = env['res.partner'].create({
            'name': 'Anna at A', 'parent_id': cls.supplier_a.id, 'type': 'contact',
        })
        cls.supplier_b = env['res.partner'].create({
            'name': 'Supplier B', 'ref': 'SUPB', 'is_company': True,
        })
        cls.prod1 = env['product.product'].create({
            'name': 'Sparkle 38', 'default_code': 'SP-38', 'type': 'consu',
            'is_storable': True, 'luumos_jtl_external_id': 'JFSKU000001',
        })
        cls.prod2 = env['product.product'].create({
            'name': 'Sparkle 39', 'default_code': 'SP-39', 'type': 'consu',
            'is_storable': True, 'luumos_jtl_external_id': 'JFSKU000002',
        })
        cls.prod_unsynced = env['product.product'].create({
            'name': 'No jfsku', 'default_code': 'NOJF', 'type': 'consu',
            'is_storable': True,
        })
        cls.tonight = date(2026, 10, 16)

    # ---- helpers -------------------------------------------------------
    def _receipt(self, partner, lines):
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
        self.assertEqual(picking.state, 'assigned')
        return picking

    def _local(self, hour, minute=0, day=None):
        day = day or self.tonight
        return pytz.timezone('Europe/Zurich').localize(
            datetime(day.year, day.month, day.day, hour, minute))

    def _run(self, force=False, when=None, api=None):
        """Run the writer with the clock pinned and the JTL API faked.
        Returns (summary, calls)."""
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

    def _posts(self, calls):
        return [c for c in calls if c[0] == 'POST']

    def _batches(self, supplier=None):
        domain = [('jtl_instance_id', '=', self.instance.id)]
        if supplier:
            domain.append(('supplier_id', '=', supplier.id))
        return self.env['luumos.jtl.inbound.batch'].search(domain)

    # ---- handling mode resolution ---------------------------------------
    def test_default_mode_is_one_to_one_everywhere(self):
        self.assertEqual(self.instance.inbound_handling, '1_to_1')
        self.assertEqual(self.instance._get_effective_inbound_handling(self.supplier_b), '1_to_1')
        self.assertEqual(self.instance._get_effective_inbound_handling(self.supplier_a), 'aggregated_nightly')
        # a contact inherits its company's override
        self.assertEqual(self.instance._get_effective_inbound_handling(self.supplier_a_contact),
                         'aggregated_nightly')

    def test_one_to_one_supplier_untouched_by_writer(self):
        p = self._receipt(self.supplier_b, [(self.prod1, 3)])
        summary, calls = self._run()
        self.assertEqual(self._posts(calls), [])
        self.assertFalse(p.luumos_jtl_sync)
        self.assertFalse(p.luumos_jtl_inbound_batch_id)
        self.assertFalse(self._batches())
        # and the 1:1 cron still queues it
        self.env['luumos.jtl.connector'].sync_jtl_inbound_cron()
        self.assertEqual(p.luumos_jtl_sync_process, 'in_queue')

    # ---- the happy path --------------------------------------------------
    def test_aggregated_supplier_gets_one_batch_with_summed_lines(self):
        p1 = self._receipt(self.supplier_a, [(self.prod1, 3), (self.prod2, 1)])
        p2 = self._receipt(self.supplier_a_contact, [(self.prod1, 2)])
        summary, calls = self._run()
        posts = self._posts(calls)
        self.assertEqual(len(posts), 1)
        payload = posts[0][2]
        self.assertEqual(payload['merchantInboundNumber'], 'SUPA-20261016')
        self.assertEqual(payload['externalInboundNumber'], 'SUPA-20261016')
        self.assertEqual(payload['warehouseId'], 'WH-JTL')
        self.assertEqual(payload['supplier'], {
            'merchantSupplierName': 'Supplier A', 'merchantSupplierNumber': 'SUPA'})
        by_sku = {item['merchantSku']: item for item in payload['items']}
        self.assertEqual(set(by_sku), {'SP-38', 'SP-39'})
        self.assertEqual(by_sku['SP-38']['quantity'], 5)
        self.assertEqual(by_sku['SP-38']['jfsku'], 'JFSKU000001')
        self.assertEqual(by_sku['SP-38']['inboundItemId'],
                         str(p1.move_ids.filtered(lambda m: m.product_id == self.prod1).id))
        self.assertEqual(by_sku['SP-39']['quantity'], 1)
        self.assertIn(p1.name, payload['note'])
        self.assertIn(p2.name, payload['note'])
        batch = self._batches(self.supplier_a)
        self.assertEqual(len(batch), 1)
        self.assertEqual(batch.jtl_inbound_id, 'IN-NEW')
        self.assertEqual(batch.jtl_status, 'Preparation')
        self.assertEqual(batch.night_date, self.tonight)
        self.assertEqual(batch.picking_ids, p1 | p2)
        for p in (p1, p2):
            self.assertTrue(p.luumos_jtl_sync)
            self.assertEqual(p.luumos_jtl_sync_process, 'success')
            self.assertTrue(p.luumos_jtl_initial_sync)
        self.assertEqual(len(summary['sent']), 1)
        self.assertEqual(self.instance.jtl_inbound_batch_last_run_date, self.tonight)
        # the 1:1 cron does not touch them before or after
        p3 = self._receipt(self.supplier_a, [(self.prod2, 4)])
        self.env['luumos.jtl.connector'].sync_jtl_inbound_cron()
        self.assertFalse(p3.luumos_jtl_sync_process)
        self.assertFalse(self.env['luumos.jtl.inbound.data.queue.line'].search(
            [('jtl_delivery_id', 'in', (p1 | p2 | p3).ids)]))

    def test_already_sent_tonight_is_not_resent(self):
        self._receipt(self.supplier_a, [(self.prod1, 1)])
        self._run(force=True)
        self._receipt(self.supplier_a, [(self.prod2, 1)])
        summary, calls = self._run(force=True)
        self.assertEqual(self._posts(calls), [])
        self.assertEqual(len(summary['skipped']), 1)
        self.assertIn('already sent tonight', summary['skipped'][0][2])

    # ---- the previous-night gate ----------------------------------------
    def _previous_batch(self, inbound_id='IN-OLD'):
        return self.env['luumos.jtl.inbound.batch'].create({
            'supplier_id': self.supplier_a.id,
            'jtl_instance_id': self.instance.id,
            'merchant_inbound_number': 'SUPA-20261015',
            'night_date': date(2026, 10, 15),
            'jtl_inbound_id': inbound_id,
        })

    def test_previous_batch_still_pending_skips_and_logs(self):
        old = self._previous_batch()
        p = self._receipt(self.supplier_a, [(self.prod1, 2)])
        logs_before = self.env['luumos.jtl.log.lines'].search_count([])
        summary, calls = self._run(api={
            ('GET', '/api/v1/merchant/inbounds/IN-OLD'): _FakeResponse(200, {'inboundId': 'IN-OLD', 'status': 'Pending'}),
        })
        self.assertEqual(self._posts(calls), [])
        self.assertEqual(old.jtl_status, 'Pending')
        self.assertTrue(old.jtl_status_date)
        self.assertFalse(p.luumos_jtl_sync)
        self.assertEqual(len(summary['skipped']), 1)
        log = self.env['luumos.jtl.log.lines'].search([], order='id desc', limit=1)
        self.assertEqual(self.env['luumos.jtl.log.lines'].search_count([]), logs_before + 1)
        self.assertEqual(log.log_line_type, 'fail')
        self.assertEqual(log.jtl_sync_type, 'inbound')
        self.assertIn('SUPA-20261015', log.message)
        self.assertIn('Pending', log.message)

    def test_previous_batch_closed_lets_tonight_through(self):
        old = self._previous_batch()
        self._receipt(self.supplier_a, [(self.prod1, 2)])
        summary, calls = self._run(api={
            ('GET', '/api/v1/merchant/inbounds/IN-OLD'): _FakeResponse(200, {'inboundId': 'IN-OLD', 'status': 'Closed'}),
        })
        self.assertEqual(len(self._posts(calls)), 1)
        self.assertEqual(old.jtl_status, 'Closed')
        self.assertEqual(len(summary['sent']), 1)

    def test_previous_batch_unverifiable_skips(self):
        self._previous_batch()
        self._receipt(self.supplier_a, [(self.prod1, 2)])
        summary, calls = self._run(api={
            ('GET', '/api/v1/merchant/inbounds/IN-OLD'): _FakeResponse(500, None, 'boom'),
        })
        self.assertEqual(self._posts(calls), [])
        self.assertIn('unverifiable', summary['skipped'][0][2])

    def test_reconciled_previous_batch_does_not_block(self):
        self._previous_batch().write({'reconciled': True})
        self._receipt(self.supplier_a, [(self.prod1, 2)])
        summary, calls = self._run()
        self.assertEqual([c[0] for c in calls], ['POST'])

    # ---- time gate ------------------------------------------------------
    def test_time_gate_before_run_hour_skips(self):
        self._receipt(self.supplier_a, [(self.prod1, 2)])
        summary, calls = self._run(when=self._local(20, 59))
        self.assertEqual(summary, {'skipped': 'before_run_hour'})
        self.assertEqual(calls, [])
        self.assertFalse(self.instance.jtl_inbound_batch_last_run_date)

    def test_time_gate_once_per_day_and_force(self):
        self._receipt(self.supplier_a, [(self.prod1, 2)])
        summary, calls = self._run(when=self._local(21, 0))
        self.assertEqual(len(summary['sent']), 1)
        self.assertEqual(self.instance.jtl_inbound_batch_last_run_date, self.tonight)
        summary, calls = self._run(when=self._local(23, 0))
        self.assertEqual(summary, {'skipped': 'already_ran_today'})
        self.assertEqual(calls, [])
        # force runs anyway and does not move the stamp
        self.instance.jtl_inbound_batch_last_run_date = date(2026, 10, 15)
        summary, calls = self._run(force=True, when=self._local(9, 0))
        self.assertIn('skipped', summary)
        self.assertIsInstance(summary['skipped'], list)
        self.assertEqual(self.instance.jtl_inbound_batch_last_run_date, date(2026, 10, 15))

    def test_custom_run_hour(self):
        self.instance.jtl_inbound_batch_run_hour = 22.5
        self._receipt(self.supplier_a, [(self.prod1, 2)])
        summary, _ = self._run(when=self._local(22, 15))
        self.assertEqual(summary, {'skipped': 'before_run_hour'})
        summary, _ = self._run(when=self._local(22, 30))
        self.assertEqual(len(summary['sent']), 1)

    # ---- edge cases -----------------------------------------------------
    def test_unsynced_product_picking_is_left_out_with_log(self):
        good = self._receipt(self.supplier_a, [(self.prod1, 2)])
        bad = self._receipt(self.supplier_a, [(self.prod_unsynced, 1), (self.prod1, 9)])
        summary, calls = self._run()
        posts = self._posts(calls)
        self.assertEqual(len(posts), 1)
        self.assertEqual([i['quantity'] for i in posts[0][2]['items']], [2])
        self.assertTrue(good.luumos_jtl_inbound_batch_id)
        self.assertFalse(bad.luumos_jtl_inbound_batch_id)
        self.assertFalse(bad.luumos_jtl_sync)
        log = self.env['luumos.jtl.log.lines'].search([('res_id', '=', bad.id), ('model_id.model', '=', 'stock.picking')], limit=1)
        self.assertTrue(log)
        self.assertIn('No jfsku', log.message)

    def test_duplicate_400_adopts_existing_inbound(self):
        self._receipt(self.supplier_a, [(self.prod1, 2)])
        summary, calls = self._run(api={
            'POST': _FakeResponse(400, {'errorCode': {'code': 'Inbounds_DuplicateInbound'},
                                        'errorMetaData': {'MerchantInboundNumber': 'SUPA-20261016'}}),
            ('GET', '/api/v1/merchant/inbounds'): _FakeResponse(200, {'items': [
                {'inboundId': 'IN-DUP', 'merchantInboundNumber': 'SUPA-20261016', 'status': 'Pending'}]}),
        })
        batch = self._batches(self.supplier_a)
        self.assertEqual(batch.jtl_inbound_id, 'IN-DUP')
        self.assertEqual(len(summary['sent']), 1)

    def test_post_failure_logs_and_leaves_pickings_open(self):
        p = self._receipt(self.supplier_a, [(self.prod1, 2)])
        summary, calls = self._run(api={'POST': _FakeResponse(500, None, 'server down')})
        self.assertEqual(len(summary['failed']), 1)
        self.assertFalse(p.luumos_jtl_sync)
        self.assertFalse(p.luumos_jtl_inbound_batch_id)
        self.assertFalse(self._batches(self.supplier_a).filtered('jtl_inbound_id'))
        self.assertTrue(self.env['luumos.jtl.log.lines'].search([
            ('reference', '=', 'SUPA-20261016'), ('log_line_type', '=', 'fail')]))
        # a retry later tonight sends it
        summary, calls = self._run(force=True)
        self.assertEqual(len(summary['sent']), 1)
        self.assertTrue(p.luumos_jtl_inbound_batch_id)

    def test_supplier_without_ref_uses_partner_id(self):
        self.supplier_a.ref = False
        self._receipt(self.supplier_a, [(self.prod1, 2)])
        summary, calls = self._run()
        payload = self._posts(calls)[0][2]
        self.assertEqual(payload['merchantInboundNumber'], f'P{self.supplier_a.id}-20261016')
        self.assertEqual(payload['supplier']['merchantSupplierNumber'], f'P{self.supplier_a.id}')

    def test_batch_refresh_button(self):
        batch = self._previous_batch('IN-X')
        Connector = type(self.instance)
        with patch.object(Connector, '_make_jtl_api_call',
                          lambda *a, **k: _FakeResponse(200, {'status': 'Receipted'})):
            batch.action_refresh_jtl_status()
        self.assertEqual(batch.jtl_status, 'Receipted')
