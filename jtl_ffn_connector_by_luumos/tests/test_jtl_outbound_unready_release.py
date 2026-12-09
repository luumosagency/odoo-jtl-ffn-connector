# -*- coding: utf-8 -*-
"""An outbound queue line whose delivery left Ready before it reached JTL is
cancelled instead of hanging in draft; a Waiting delivery is queued again
once Ready, a delivery validated in Odoo gets a note."""
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged


class _Resp:
    status_code = 500
    text = 'test: no JTL'
    content = b''

    def json(self):
        return {}


@tagged('post_install', '-at_install')
class TestJtlOutboundUnreadyRelease(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.wh = env.ref('stock.warehouse0')
        env['luumos.jtl.connector'].search([]).write({'active': False})
        cls.instance = env['luumos.jtl.connector'].create({
            'name': 'Test JTL unready', 'jtl_outbound_trigger_status': 'assigned'})
        cls.Connector = type(cls.instance)
        cls.product = env['product.product'].create({
            'name': 'Unready Shoe', 'type': 'consu', 'is_storable': True,
            'luumos_jtl_external_id': 'JF-UNREADY',
        })
        env['stock.quant']._update_available_quantity(cls.product, cls.wh.lot_stock_id, 10)
        cls.Line = env['luumos.jtl.outbound.data.queue.line']

    def _queued_delivery(self):
        customers = self.env.ref('stock.stock_location_customers')
        picking = self.env['stock.picking'].create({
            'picking_type_id': self.wh.out_type_id.id,
            'location_id': self.wh.lot_stock_id.id,
            'location_dest_id': customers.id,
            'move_ids': [(0, 0, {
                'name': self.product.name,
                'product_id': self.product.id,
                'product_uom_qty': 1,
                'product_uom': self.product.uom_id.id,
                'location_id': self.wh.lot_stock_id.id,
                'location_dest_id': customers.id,
            })],
        })
        picking.action_confirm()
        picking.action_assign()
        self.assertEqual(picking.state, 'assigned')
        queue = self.env['luumos.jtl.outbound.data.queue'].create({
            'jtl_instance_id': self.instance.id,
            'jtl_outbound_queue_line_ids': [(0, 0, {
                'jtl_instance_id': self.instance.id,
                'jtl_delivery_id': picking.id,
                'jtl_type': 'export',
            })],
        })
        picking.luumos_jtl_sync_process = 'in_queue'
        return picking, queue.jtl_outbound_queue_line_ids

    def _run_cron(self):
        with patch.object(self.Connector, '_make_jtl_api_call', lambda *a, **k: _Resp()):
            self.Line.jtl_process_outbound_queue_lines()

    def test_waiting_delivery_is_released_for_a_fresh_queue(self):
        picking, line = self._queued_delivery()
        picking.do_unreserve()
        self.assertNotEqual(picking.state, 'assigned')
        self._run_cron()
        self.assertEqual(line.state, 'cancel')
        self.assertFalse(picking.luumos_jtl_sync_process)
        self.assertEqual(line.jtl_outbound_queue_id.state, 'completed')

    def test_delivery_validated_in_odoo_gets_a_note(self):
        picking, line = self._queued_delivery()
        picking.move_ids.quantity = 1
        picking.move_ids.picked = True
        picking._action_done()
        self.assertEqual(picking.state, 'done')
        self._run_cron()
        self.assertEqual(line.state, 'cancel')
        self.assertEqual(picking.luumos_jtl_sync_process, 'in_queue')
        self.assertTrue(any('nothing was sent to the fulfiller' in (m.body or '')
                            for m in picking.message_ids))

    def test_cancelled_delivery_line_is_cancelled(self):
        picking, line = self._queued_delivery()
        picking.action_cancel()
        self._run_cron()
        self.assertEqual(line.state, 'cancel')

    def test_ready_delivery_is_left_alone(self):
        picking, line = self._queued_delivery()
        line.jtl_delivery_id = picking
        self.Line.browse()._jtl_release_unready_lines(self.instance)
        released = line._jtl_release_unready_lines(self.instance)
        self.assertFalse(released)
        self.assertEqual(line.state, 'draft')
        self.assertEqual(picking.luumos_jtl_sync_process, 'in_queue')

    def test_manual_run_releases_and_logs_no_mismatch(self):
        picking, line = self._queued_delivery()
        picking.do_unreserve()
        line.jtl_outbound_queue_id.action_process_queue_manually()
        self.assertEqual(line.state, 'cancel')
        self.assertFalse(self.env['luumos.jtl.log.lines'].search([
            ('jtl_outbound_data_queue_line_id', '=', line.id),
            ('message', '=', 'Mismatch in trigger status and delivery state')]))
