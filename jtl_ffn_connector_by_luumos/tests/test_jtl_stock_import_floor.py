# -*- coding: utf-8 -*-
"""The JTL stock import never sets on-hand below what open
JTL-synced pickings still hold reserved at the JTL stock location."""
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestJtlStockImportFloor(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.wh = env.ref('stock.warehouse0')
        cls.stock = cls.wh.lot_stock_id
        cls.int_type = cls.wh.int_type_id
        cls.dest = env['stock.location'].create({
            'name': 'Festival 17311',
            'usage': 'internal',
            'location_id': cls.wh.view_location_id.id,
        })
        cls.product = env['product.product'].create({
            'name': 'Floor Shoe 17311',
            'type': 'consu',
            'is_storable': True,
        })
        env['stock.quant']._update_available_quantity(cls.product, cls.stock, 5)
        cls.line_model = env['luumos.jtl.stock.data.queue.line']

    def _transfer(self, qty, jtl_id=False):
        picking = self.env['stock.picking'].create({
            'picking_type_id': self.int_type.id,
            'location_id': self.stock.id,
            'location_dest_id': self.dest.id,
            'move_type': 'one',
            'move_ids': [(0, 0, {
                'name': self.product.name,
                'product_id': self.product.id,
                'product_uom_qty': qty,
                'product_uom': self.product.uom_id.id,
                'location_id': self.stock.id,
                'location_dest_id': self.dest.id,
            })],
        })
        picking.action_confirm()
        picking.action_assign()
        if jtl_id:
            picking.luumos_jtl_outbound_inbound_id = jtl_id
        return picking

    def _import(self, qty):
        return self.line_model._jtl_apply_stock_quant(self.product, qty, self.stock.id)

    def test_import_keeps_on_hand_at_synced_reserve(self):
        picking = self._transfer(3, jtl_id='AKV-17311-A')
        quant = self._import(0)
        self.assertEqual(quant.quantity, 3)
        self.assertEqual(picking.state, 'assigned')

    def test_import_above_reserve_is_applied(self):
        self._transfer(3, jtl_id='AKV-17311-B')
        quant = self._import(4)
        self.assertEqual(quant.quantity, 4)

    def test_unsynced_reserve_is_no_floor(self):
        self._transfer(3)
        quant = self._import(0)
        self.assertEqual(quant.quantity, 0)

    def test_cancelled_synced_picking_is_no_floor(self):
        picking = self._transfer(3, jtl_id='AKV-17311-C')
        picking.action_cancel()
        quant = self._import(1)
        self.assertEqual(quant.quantity, 1)
