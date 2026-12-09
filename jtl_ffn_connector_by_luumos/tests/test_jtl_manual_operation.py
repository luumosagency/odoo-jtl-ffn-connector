# -*- coding: utf-8 -*-
"""Manual Operation wizard on the JTL instance."""
import json
from unittest.mock import patch

from odoo.exceptions import ValidationError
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
class TestJtlManualOperation(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.wh = env.ref('stock.warehouse0')
        cls.stock = cls.wh.lot_stock_id
        env['luumos.jtl.connector'].search([]).write({'active': False})
        cls.instance = env['luumos.jtl.connector'].create({
            'name': 'Test JTL MANUAL',
            'jtl_stock_location_id': cls.stock.id,
            'jtl_outbound_operation_types_ids': [(6, 0, [cls.wh.out_type_id.id])],
        })
        cls.product = env['product.product'].create({
            'name': 'Manual Shoe MANUAL',
            'type': 'consu',
            'is_storable': True,
            'default_code': 'MANUAL-SKU',
        })
        cls.Connector = type(cls.instance)

    def _wizard(self, **vals):
        return self.env['luumos.jtl.manual.operation.wizard'].with_context(
            active_id=self.instance.id).create(vals)

    def _run(self, wizard, routes):
        def fake(conn, endpoint, method="GET", payload=None, headers=None):
            for prefix, response in routes.items():
                if endpoint.startswith(prefix):
                    return response
            return _Resp(404)
        with patch.object(self.Connector, '_make_jtl_api_call', fake):
            wizard.action_execute()
        return wizard.result_summary

    def _delivery(self):
        picking = self.env['stock.picking'].create({
            'picking_type_id': self.wh.out_type_id.id,
            'location_id': self.stock.id,
            'location_dest_id': self.env.ref('stock.stock_location_customers').id,
        })
        return picking

    def test_unknown_return_is_reported_not_raised(self):
        summary = self._run(self._wizard(operation='return', external_ids='NOPE1\nNOPE2'), {})
        self.assertIn('NOPE1 — failed: not found in JTL', summary)
        self.assertIn('2 failed', summary)

    def test_return_already_closed_in_odoo_is_skipped(self):
        closed = self._delivery()
        closed.write({'luumos_jtl_outbound_inbound_id': 'RET-MANUAL'})
        closed.action_cancel()
        line_model = type(self.env['luumos.jtl.return.data.queue.line'])
        with patch.object(line_model, '_find_existing_return_picking', lambda s, d: closed):
            summary = self._run(
                self._wizard(operation='return', external_ids='RET-MANUAL'),
                {'/api/v1/merchant/returns/RET-MANUAL': _Resp(200, {'returnId': 'RET-MANUAL'})})
        self.assertIn('skipped', summary)

    def test_new_return_goes_through_the_importer(self):
        line_model = type(self.env['luumos.jtl.return.data.queue.line'])
        calls = []

        def fake_import(s, data, instance):
            calls.append(data['returnId'])
            return 'imported', s.env['luumos.jtl.log.lines']
        with patch.object(line_model, '_import_jtl_return', fake_import):
            summary = self._run(
                self._wizard(operation='return', external_ids='Return#77'),
                {"/api/v1/merchant/returns?$filter=": _Resp(200, {'items': [
                    {'returnId': 'RET-NEW', 'merchantReturnNumber': 'Return#77'}]})})
        self.assertEqual(calls, ['RET-NEW'])
        self.assertIn('1 imported', summary)

    def test_outbound_by_name_links_the_jtl_id_and_fetches(self):
        picking = self._delivery()
        fetched = []
        with patch.object(type(picking), '_fetch_jtl_outbound_info',
                          lambda s, inst, oid: fetched.append(oid)):
            summary = self._run(
                self._wizard(operation='outbound', external_ids=picking.name),
                {"/api/v1/merchant/outbounds?$filter=": _Resp(200, {'items': [
                    {'outboundId': 'OUT-MANUAL', 'merchantOutboundNumber': picking.name}]})})
        self.assertEqual(picking.luumos_jtl_outbound_inbound_id, 'OUT-MANUAL')
        self.assertEqual(fetched, ['OUT-MANUAL'])
        self.assertIn('updated', summary)

    def test_stock_without_jfsku_is_refused(self):
        summary = self._run(self._wizard(operation='stock', external_ids='MANUAL-SKU'), {})
        self.assertIn('has no jfsku', summary)

    def test_product_import_links_jfsku_by_sku(self):
        summary = self._run(
            self._wizard(operation='product', external_ids='MANUAL-SKU'),
            {"/api/v1/merchant/products?$filter=": _Resp(200, {'items': [
                {'jfsku': 'JF17328', 'merchantSku': 'MANUAL-SKU'}]})})
        self.assertEqual(self.product.luumos_jtl_external_id, 'JF17328')
        self.assertIn('linked to jfsku JF17328', summary)

    def test_run_posts_a_chatter_summary(self):
        before = len(self.instance.message_ids)
        self._run(self._wizard(operation='return', external_ids='NOPE'), {})
        self.assertEqual(len(self.instance.message_ids), before + 1)
        self.assertIn('Manual operation', self.instance.message_ids[0].body)

    def test_stock_cannot_be_exported(self):
        with self.assertRaises(ValidationError):
            self._wizard(operation='stock', direction='export')
