# -*- coding: utf-8 -*-
"""The stock-reconcile pending-inbound exclusion only fires for open pickings
whose cached JTL status says JTL already holds the units.

Rules 1-3: open picking, excluded picking type, heading to
jtl_stock_location_id. Rule 4 adds the status discriminator so a receipt JTL
is still expecting (`Pending`) does not hide real drift.
"""
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestReconcilePendingInbound(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.wh = env.ref('stock.warehouse0')
        cls.jtl_loc = cls.wh.lot_stock_id
        cls.supplier_loc = env.ref('stock.stock_location_suppliers')
        cls.receipt_type = cls.wh.in_type_id
        cls.other_loc = env['stock.location'].create({
            'name': 'Elsewhere',
            'usage': 'internal',
            'location_id': cls.wh.view_location_id.id,
        })
        env['luumos.jtl.connector'].search([]).write({'active': False})
        cls.instance = env['luumos.jtl.connector'].create({
            'name': 'Test JTL',
            'jtl_stock_location_id': cls.jtl_loc.id,
            'jtl_reconcile_exclude_picking_type_ids': [(6, 0, [cls.receipt_type.id])],
        })
        cls.product = env['product.product'].create({
            'name': 'Sparkle Shine 38',
            'type': 'consu',
            'is_storable': True,
            'luumos_jtl_external_id': 'JF-SHOE',
        })

    def _make_receipt(self, status, dest=None, done=False, product=None):
        product = product or self.product
        picking = self.env['stock.picking'].create({
            'picking_type_id': self.receipt_type.id,
            'location_id': self.supplier_loc.id,
            'location_dest_id': (dest or self.jtl_loc).id,
            'move_ids': [(0, 0, {
                'name': product.name,
                'product_id': product.id,
                'product_uom_qty': 4,
                'product_uom': product.uom_id.id,
                'location_id': self.supplier_loc.id,
                'location_dest_id': (dest or self.jtl_loc).id,
            })],
        })
        picking.action_confirm()
        picking.luumos_jtl_shipping_status = status
        if done:
            picking.move_ids.write({'quantity': 4, 'picked': True})
            picking.button_validate()
            self.assertEqual(picking.state, 'done')
        return picking

    def _pending_ids(self):
        return self.env['luumos.jtl.connector']._reconcile_pending_inbound_product_ids(self.instance)

    def test_default_status_set(self):
        self.assertEqual(
            self.instance.jtl_reconcile_pending_shipping_statuses,
            'Receipted,PartiallyReceipted,Closed,Shipped,Completed,Arrived')
        self.assertEqual(
            self.env['luumos.jtl.connector']._reconcile_pending_shipping_status_set(self.instance),
            {'receipted', 'partiallyreceipted', 'closed', 'shipped', 'completed', 'arrived'})

    def test_pending_receipt_is_not_in_flight(self):
        """JTL has not received anything yet: drift on this SKU is real."""
        self._make_receipt('Pending')
        self.assertEqual(self._pending_ids(), set())

    def test_receipted_open_picking_is_in_flight(self):
        """Partial receipt: JTL booked units, Odoo picking still open."""
        self._make_receipt('Receipted')
        self.assertEqual(self._pending_ids(), {self.product.id})

    def test_status_without_value_is_not_in_flight(self):
        self._make_receipt(False)
        self.assertEqual(self._pending_ids(), set())

    def test_done_picking_is_not_in_flight(self):
        self._make_receipt('Receipted', done=True)
        self.assertEqual(self._pending_ids(), set())

    def test_other_destination_is_not_in_flight(self):
        self._make_receipt('Receipted', dest=self.other_loc)
        self.assertEqual(self._pending_ids(), set())

    def test_blank_status_config_keeps_broad_filter(self):
        """Empty status list = the 18.0.1.7.4 behaviour (rules 1-3 only)."""
        self.instance.jtl_reconcile_pending_shipping_statuses = False
        self._make_receipt('Pending')
        self.assertEqual(self._pending_ids(), {self.product.id})

    def test_custom_status_set_is_case_insensitive(self):
        self.instance.jtl_reconcile_pending_shipping_statuses = ' pending , ARRIVED'
        self._make_receipt('Pending')
        self.assertEqual(self._pending_ids(), {self.product.id})
        self.instance.jtl_reconcile_pending_shipping_statuses = 'Receipted'
        self.assertEqual(self._pending_ids(), set())

    def test_no_exclude_types_returns_empty(self):
        self.instance.jtl_reconcile_exclude_picking_type_ids = [(5, 0, 0)]
        self._make_receipt('Receipted')
        self.assertEqual(self._pending_ids(), set())

    def test_build_diff_buckets_only_in_flight_skus(self):
        """End to end: the same positive delta is `drift` while JTL is still
        expecting the receipt and `pending_inbound` once JTL booked it."""
        other = self.env['product.product'].create({
            'name': 'Sparkle Shine 39',
            'type': 'consu',
            'is_storable': True,
            'luumos_jtl_external_id': 'JF-SHOE-39',
        })
        self._make_receipt('Pending', product=self.product)
        self._make_receipt('Receipted', product=other)
        jtl = {
            'JF-SHOE': {'stockLevel': 10, 'stockLevelReserved': 0, 'merchantSku': 'A'},
            'JF-SHOE-39': {'stockLevel': 10, 'stockLevelReserved': 0, 'merchantSku': 'B'},
        }
        odoo = {
            'JF-SHOE': {'product_id': self.product.id, 'product_name': 'A', 'default_code': '',
                        'quantity': 6.0, 'reserved_quantity': 0.0, 'last_sync': None,
                        'standard_price': 10.0},
            'JF-SHOE-39': {'product_id': other.id, 'product_name': 'B', 'default_code': '',
                           'quantity': 6.0, 'reserved_quantity': 0.0, 'last_sync': None,
                           'standard_price': 10.0},
        }
        connector = self.env['luumos.jtl.connector']
        rows, totals = connector._reconcile_build_diff(
            jtl, odoo, 7,
            pending_inbound_product_ids=connector._reconcile_pending_inbound_product_ids(self.instance))
        buckets = {r['jfsku']: r['bucket'] for r in rows}
        self.assertEqual(buckets['JF-SHOE-39'], 'pending_inbound')
        self.assertIn(buckets['JF-SHOE'], ('drift', 'stale'))
        self.assertEqual(totals['count_pending_inbound'], 1)
