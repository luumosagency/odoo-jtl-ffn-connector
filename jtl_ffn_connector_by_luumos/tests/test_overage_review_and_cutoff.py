# -*- coding: utf-8 -*-
"""Nightly inbound aggregation, procurement tooling around the overage
receipts.

- Vendor Overage Review rows (one per over-received SKU) and the two
  decisions: attach to an open purchase order (billable over-shipment, no
  new receipt) or keep as a no-bill adjustment;
- the purchase order cutoff soft warning (config parameter, 17:30 local time);
- the nightly digest mailing list and the optional To-Do on a blocking batch.
"""
from datetime import date, datetime
from unittest.mock import patch

import pytz

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged


class _FakeResponse:
    def __init__(self, status_code, payload=None, text=''):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text
        self.content = b'x' if payload is not None else b''

    def json(self):
        return self._payload


JFA, JFB = 'JFP40000001', 'JFP40000002'


@tagged('post_install', '-at_install')
class TestOverageReviewAndCutoff(TransactionCase):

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
            'name': 'Test JTL P4',
            'jtl_tz': 'Europe/Zurich',
            'jtl_stock_warehouse_id': cls.wh.id,
            'jtl_stock_location_id': cls.stock_loc.id,
            'jtl_inbound_operation_types_ids': [(6, 0, [cls.receipt_type.id])],
            'jtl_reconcile_exclude_picking_type_ids': [(6, 0, [cls.receipt_type.id])],
            'jtl_inbound_trigger_status': 'assigned',
            'inbound_sync_date': '2026-01-01 00:00:00',
        })
        cls.supplier_a = env['res.partner'].create({
            'name': 'Supplier A4', 'ref': 'SUPA4', 'is_company': True,
            'luumos_jtl_inbound_handling': 'aggregated_nightly',
        })
        cls.supplier_b = env['res.partner'].create({
            'name': 'Supplier B4', 'ref': 'SUPB4', 'is_company': True,
        })
        cls.prod_a = env['product.product'].create({
            'name': 'Glitter 38', 'default_code': 'GL-38', 'type': 'consu',
            'is_storable': True, 'luumos_jtl_external_id': JFA, 'standard_price': 10.0,
        })
        cls.prod_b = env['product.product'].create({
            'name': 'Glitter 39', 'default_code': 'GL-39', 'type': 'consu',
            'is_storable': True, 'luumos_jtl_external_id': JFB, 'standard_price': 10.0,
        })
        cls.user_proc = env['res.users'].create({
            'name': 'Procurement P4', 'login': 'proc_16743', 'email': 'proc@example.com',
            'groups_id': [(6, 0, [env.ref('base.group_user').id,
                                  env.ref('purchase.group_purchase_user').id])],
        })
        cls.tonight = date(2026, 10, 16)
        cls.last_night = date(2026, 10, 15)

    # ---- helpers -------------------------------------------------------
    def _receipt(self, lines, partner=None):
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
        self.assertEqual(picking.state, 'assigned')
        return picking

    def _po(self, lines, partner=None, confirm=True):
        partner = partner or self.supplier_a
        po = self.env['purchase.order'].create({
            'partner_id': partner.id,
            'picking_type_id': self.receipt_type.id,
            'order_line': [(0, 0, {
                'product_id': product.id, 'product_qty': qty, 'price_unit': 12.0,
            }) for product, qty in lines],
        })
        if confirm:
            po.button_confirm()
            self.assertEqual(po.state, 'purchase')
            self.assertEqual(len(po.picking_ids), 1)
        return po

    def _validate(self, picking, quantities=None):
        for move in picking.move_ids:
            qty = (quantities or {}).get(move.product_id, move.product_uom_qty)
            move.write({'quantity': qty, 'picked': bool(qty)})
        picking.with_context(skip_backorder=True).button_validate()
        self.assertEqual(picking.state, 'done')

    def _sent_batch(self, pickings, inbound_id='IN-OLD', night=None):
        night = night or self.last_night
        now = fields.Datetime.now()
        batch = self.env['luumos.jtl.inbound.batch'].create({
            'supplier_id': self.supplier_a.id,
            'jtl_instance_id': self.instance.id,
            'merchant_inbound_number': f"SUPA4-{night:%Y%m%d}",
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

    def _reconcile(self, batch, payload):
        def fake(inst, endpoint, method="GET", payload_=None, headers=None, **kw):
            return _FakeResponse(200, payload)

        with patch.object(type(self.instance), '_make_jtl_api_call', fake):
            result = batch._reconcile_from_jtl()
        self.assertEqual(result[0], 'reconciled', result[1])
        return result

    def _overage(self, picking, items):
        """Send ``picking`` in a batch, let JTL report ``items``; return the
        overage move(s) the reconciliation booked."""
        batch = self._sent_batch(picking)
        self._reconcile(batch, self._jtl('Receipted', items))
        self.assertTrue(batch.overage_picking_id)
        return batch, batch.overage_picking_id.move_ids

    def _local(self, hour, minute=0, day=None):
        day = day or self.tonight
        return pytz.timezone('Europe/Zurich').localize(
            datetime(day.year, day.month, day.day, hour, minute))

    def _run(self, force=True, when=None, api=None):
        calls = []
        api = api or {}

        def fake_api(inst, endpoint, method="GET", payload=None, headers=None):
            calls.append((method, endpoint, payload))
            handler = api.get((method, endpoint.split('?')[0])) or api.get(method)
            if handler is None:
                return _FakeResponse(201, {'inboundId': 'IN-NEW', 'status': 'Preparation'})
            return handler(endpoint, payload) if callable(handler) else handler

        Connector = type(self.instance)
        with patch.object(Connector, '_make_jtl_api_call', fake_api), \
                patch.object(Connector, '_jtl_local_now', lambda s: when or self._local(21, 30)):
            summary = self.env['luumos.jtl.connector'].sync_jtl_supplier_inbound_batches(force=force)
        return summary, calls

    def _wizard(self, move):
        return self.env['luumos.jtl.overage.attach.wizard'].with_context(default_move_id=move.id).create({})

    def _activities(self, batch):
        return self.env['mail.activity'].sudo().search([
            ('res_model', '=', 'luumos.jtl.inbound.batch'), ('res_id', '=', batch.id)])

    def _warning(self, po, when):
        with patch.object(type(self.instance), '_jtl_local_now', lambda s: when):
            po.invalidate_recordset(['luumos_jtl_cutoff_warning'])
            return po.luumos_jtl_cutoff_warning

    # ---- overage review ---------------------------------------------------
    def test_overage_rows_are_pending_with_context(self):
        receipt = self._receipt([(self.prod_a, 3)])
        batch, moves = self._overage(receipt, [(JFA, 5, 0), (JFB, 1, 0)])
        self.assertEqual(len(moves), 2)
        self.assertEqual(set(moves.mapped('luumos_jtl_overage_review')), {'pending'})
        self.assertEqual(moves.luumos_jtl_overage_supplier_id, self.supplier_a)
        self.assertEqual(moves.luumos_jtl_overage_batch_id, batch)
        self.assertFalse(moves.purchase_line_id)
        action = self.env.ref('jtl_ffn_connector_by_luumos.action_jtl_overage_review')
        self.assertEqual(action.res_model, 'stock.move')
        listed = self.env['stock.move'].search([('luumos_jtl_overage_review', '!=', False)])
        self.assertTrue(moves <= listed)
        self.assertFalse(receipt.move_ids & listed)

    def test_attach_to_po_raises_ordered_qty_without_new_receipt(self):
        po = self._po([(self.prod_a, 3)])
        line, receipt = po.order_line, po.picking_ids
        batch, moves = self._overage(receipt, [(JFA, 5, 0)])
        self.assertEqual(receipt.state, 'done')
        move = moves
        wizard = self._wizard(move)
        self.assertEqual(wizard.purchase_line_id, line)
        self.assertEqual(wizard.candidate_line_ids, line)
        self.assertFalse(wizard.create_bill)  # the order was already waiting for a bill
        wizard.action_confirm()
        self.assertEqual(line.product_qty, 5)
        self.assertEqual(line.qty_received, 5)
        self.assertEqual(line.qty_to_invoice, 5)
        self.assertEqual(po.invoice_status, 'to invoice')
        self.assertEqual(po.picking_ids, receipt | batch.overage_picking_id)
        self.assertEqual(set(po.picking_ids.mapped('state')), {'done'})
        self.assertEqual(move.purchase_line_id, line)
        self.assertEqual(move.luumos_jtl_overage_review, 'attached')
        self.assertEqual(move.luumos_jtl_overage_purchase_id, po)
        self.assertEqual(move.luumos_jtl_overage_reviewed_by_id, self.env.user)
        self.assertEqual(batch.overage_picking_id.purchase_id, po)
        self.assertTrue(po.message_ids.filtered(lambda m: 'Over-shipment' in (m.body or '')))

    def test_attach_candidates_are_same_supplier_product_and_confirmed(self):
        receipt = self._receipt([(self.prod_a, 1)])
        batch, move = self._overage(receipt, [(JFA, 2, 0)])
        other_supplier = self._po([(self.prod_a, 5)], partner=self.supplier_b)
        other_product = self._po([(self.prod_b, 5)])
        draft = self._po([(self.prod_a, 5)], confirm=False)
        good = self._po([(self.prod_a, 5)])
        wizard = self._wizard(move)
        self.assertEqual(wizard.candidate_line_ids, good.order_line)
        self.assertEqual(wizard.purchase_line_id, good.order_line)
        wizard.purchase_line_id = other_supplier.order_line
        with self.assertRaises(UserError):
            wizard.action_confirm()
        with self.assertRaises(UserError):
            move._jtl_overage_attach(draft.order_line)
        with self.assertRaises(UserError):
            move._jtl_overage_attach(other_product.order_line)
        self.assertEqual(move.luumos_jtl_overage_review, 'pending')

    def test_attach_prefers_the_batch_purchase_line(self):
        older = self._po([(self.prod_a, 4)])
        current = self._po([(self.prod_a, 2)])
        batch, move = self._overage(current.picking_ids, [(JFA, 3, 0)])
        wizard = self._wizard(move)
        self.assertEqual(wizard.candidate_line_ids, older.order_line | current.order_line)
        self.assertEqual(wizard.purchase_line_id, current.order_line)

    def test_attach_with_open_backorder_leaves_it_untouched(self):
        po = self._po([(self.prod_a, 5)])
        line, first = po.order_line, po.picking_ids
        self._validate(first, {self.prod_a: 2})
        backorder = po.picking_ids - first
        self.assertEqual(backorder.state, 'assigned')
        self.assertEqual(backorder.move_ids.product_uom_qty, 3)
        plain = self._receipt([(self.prod_a, 2)])
        batch, move = self._overage(plain, [(JFA, 3, 0)])
        move._jtl_overage_attach(line)
        self.assertEqual(line.product_qty, 6)
        self.assertEqual(line.qty_received, 3)
        self.assertEqual(po.picking_ids, first | backorder | batch.overage_picking_id)
        self.assertEqual(len(backorder.move_ids), 1)
        self.assertEqual(backorder.move_ids.product_uom_qty, 3)
        self.assertEqual(backorder.state, 'assigned')

    def test_keep_as_adjustment(self):
        receipt = self._receipt([(self.prod_a, 1)])
        batch, move = self._overage(receipt, [(JFA, 3, 0)])
        move.with_user(self.user_proc).action_jtl_overage_keep()
        self.assertEqual(move.luumos_jtl_overage_review, 'kept')
        self.assertEqual(move.luumos_jtl_overage_reviewed_by_id, self.user_proc)
        self.assertTrue(move.luumos_jtl_overage_reviewed_date)
        self.assertFalse(move.purchase_line_id)
        self.assertTrue(batch.overage_picking_id.message_ids.filtered(
            lambda m: 'kept as an inventory adjustment' in (m.body or '')))

    def test_reviewed_line_cannot_be_reviewed_again(self):
        receipt = self._receipt([(self.prod_a, 1)])
        batch, move = self._overage(receipt, [(JFA, 3, 0)])
        po = self._po([(self.prod_a, 5)])
        move.action_jtl_overage_keep()
        with self.assertRaises(UserError):
            move.action_jtl_overage_keep()
        with self.assertRaises(UserError):
            move._jtl_overage_attach(po.order_line)
        with self.assertRaises(UserError):
            move.action_jtl_overage_attach_to_po()
        self.assertEqual(po.order_line.product_qty, 5)

    def test_attach_wizard_can_create_the_bill(self):
        journal = self.env['account.journal'].search([
            ('type', '=', 'purchase'), ('company_id', '=', self.env.company.id)], limit=1)
        if not journal:
            self.skipTest('no purchase journal on this database')
        po = self._po([(self.prod_a, 3)])
        batch, move = self._overage(po.picking_ids, [(JFA, 5, 0)])
        wizard = self._wizard(move)
        wizard.create_bill = True
        action = wizard.action_confirm()
        self.assertEqual(action.get('res_model'), 'account.move')
        bill = po.invoice_ids
        self.assertEqual(len(bill), 1)
        self.assertEqual(bill.state, 'draft')
        self.assertEqual(bill.invoice_line_ids.filtered(lambda l: l.product_id == self.prod_a).quantity, 5)

    # ---- cutoff banner ----------------------------------------------------
    def test_cutoff_warning_before_confirmation(self):
        po = self._po([(self.prod_a, 3)], confirm=False)
        self.assertFalse(self._warning(po, self._local(10, 0)))
        self.assertFalse(self._warning(po, self._local(17, 30)))
        warning = self._warning(po, self._local(17, 31))
        self.assertTrue(warning)
        self.assertIn('17:30', warning)
        self.assertIn("won't reach JTL tonight", warning)
        one_to_one = self._po([(self.prod_a, 3)], partner=self.supplier_b, confirm=False)
        self.assertFalse(self._warning(one_to_one, self._local(18, 0)))

    def test_cutoff_warning_after_confirmation(self):
        po = self._po([(self.prod_a, 3)])
        receipt = po.picking_ids
        po.write({'date_approve': '2026-10-16 16:10:00'})  # 18:10 local
        warning = self._warning(po, self._local(18, 30))
        self.assertTrue(warning)
        self.assertIn('Confirmed after', warning)
        self.assertIn('17:30', warning)
        # yesterday's late confirmation is not today's problem
        self.assertFalse(self._warning(po, self._local(9, 0, day=date(2026, 10, 17))))
        # confirmed in time
        po.write({'date_approve': '2026-10-16 13:00:00'})  # 15:00 local
        self.assertFalse(self._warning(po, self._local(18, 30)))
        # once the receipt is in a batch the banner has nothing left to say
        po.write({'date_approve': '2026-10-16 16:10:00'})
        self.assertTrue(self._warning(po, self._local(18, 30)))
        self._sent_batch(receipt, night=self.tonight)
        self.assertFalse(self._warning(po, self._local(18, 30)))

    def test_cutoff_time_is_configurable(self):
        self.env['ir.config_parameter'].sudo().set_param('jtl_ffn_connector_by_luumos.po_cutoff_time', '16:00')
        po = self._po([(self.prod_a, 3)], confirm=False)
        warning = self._warning(po, self._local(16, 30))
        self.assertTrue(warning)
        self.assertIn('16:00', warning)
        self.assertFalse(self._warning(po, self._local(15, 59)))
        self.env['ir.config_parameter'].sudo().set_param('jtl_ffn_connector_by_luumos.po_cutoff_time', 'soon')
        self.assertEqual(self.instance._jtl_po_cutoff_time().strftime('%H:%M'), '17:30')

    # ---- alert channel ----------------------------------------------------
    def test_digest_goes_to_the_mailing_list(self):
        self.instance.write({
            'jtl_inbound_batch_digest_emails': 'ops@example.com; inbound-list@example.com, ops@example.com',
            'jtl_inbound_error_alerts_ids': [(6, 0, [self.user_proc.id])],
        })
        config = self.env['luumos.jtl.alert.config'].sudo().search([('code', '=', 'inbound')], limit=1)
        if not config:
            config = self.env['luumos.jtl.alert.config'].sudo().create({'code': 'inbound', 'name': 'Inbound'})
        config.send_email = True
        logs = self.instance._inbound_batch_log(self.supplier_a, 'SUPA4-20261016', 'Skipped: still Pending')
        mail = self.instance._notify_inbound_batch_failures(logs, self.tonight)
        self.assertEqual(mail.email_to, 'ops@example.com,inbound-list@example.com,proc@example.com')
        self.assertIn('SUPA4-20261016', mail.body_html)
        config.send_email = False
        mail = self.instance._notify_inbound_batch_failures(logs, self.tonight)
        self.assertEqual(mail.email_to, 'ops@example.com,inbound-list@example.com')
        self.instance.jtl_inbound_batch_digest_emails = False
        self.assertFalse(self.instance._notify_inbound_batch_failures(logs, self.tonight))
        self.assertFalse(self.instance._notify_inbound_batch_failures(logs.browse(), self.tonight))

    def test_skip_schedules_one_todo_and_reconcile_closes_it(self):
        self.instance.write({
            'jtl_inbound_batch_skip_activity': True,
            'jtl_inbound_batch_activity_user_id': self.user_proc.id,
        })
        old = self._receipt([(self.prod_a, 3)])
        batch = self._sent_batch(old)
        self._receipt([(self.prod_a, 2)])
        pending = {('GET', '/api/v1/merchant/inbounds/IN-OLD'):
                   _FakeResponse(200, self._jtl('Pending', [(JFA, 3, 3)]))}
        summary, calls = self._run(api=pending)
        self.assertEqual(len(summary['skipped']), 1)
        self.assertEqual([c[0] for c in calls], ['GET'])
        activities = self._activities(batch)
        self.assertEqual(len(activities), 1)
        self.assertEqual(activities.user_id, self.user_proc)
        self.assertEqual(activities.summary, self.instance._INBOUND_BATCH_SKIP_ACTIVITY_SUMMARY)
        self.assertIn('still Pending', activities.note)
        summary, calls = self._run(api=pending)
        self.assertEqual(len(summary['skipped']), 1)
        self.assertEqual(len(self._activities(batch)), 1)
        self._reconcile(batch, self._jtl('Receipted', [(JFA, 3, 0)]))
        self.assertFalse(self._activities(batch))
        self.assertEqual(old.state, 'done')

    def test_skip_todo_is_opt_in(self):
        old = self._receipt([(self.prod_a, 3)])
        batch = self._sent_batch(old)
        self._receipt([(self.prod_a, 2)])
        summary, _ = self._run(api={('GET', '/api/v1/merchant/inbounds/IN-OLD'):
                                    _FakeResponse(200, self._jtl('Pending', [(JFA, 3, 3)]))})
        self.assertEqual(len(summary['skipped']), 1)
        self.assertFalse(self._activities(batch))
