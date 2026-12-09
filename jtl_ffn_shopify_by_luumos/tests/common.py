# -*- coding: utf-8 -*-
from unittest.mock import patch

from odoo.tests import TransactionCase

ORDER_GID = 'gid://shopify/Order/5550002001'


class BridgeCase(TransactionCase):
    """A JTL instance, a Shopify store that sends returns to Shopify, and a
    stocked product sold with a Shopify discount line."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.wh = env.ref('stock.warehouse0')
        env['luumos.jtl.connector'].search([]).write({'active': False})
        cls.jtl = env['luumos.jtl.connector'].create({
            'name': 'Bridge JTL',
            'jtl_return_operation_types_ids': [(6, 0, [cls.wh.in_type_id.id])],
        })
        cls.shop = env['luumos.shopify.instance'].create({
            'name': 'Bridge Shop',
            'company_id': env.company.id,
            'luumos_shopify_shop_domain': 'jtl-bridge.myshopify.com',
            'luumos_shopify_currency_code': env.company.currency_id.name,
        })
        cls.shop.write({'state': 'active', 'luumos_shopify_return_sync_outbound': True})
        cls.partner = env['res.partner'].create({'name': 'Bridge Buyer'})
        cls.product = env['product.product'].create({
            'name': 'Bridge Shoe 39', 'type': 'consu', 'is_storable': True,
            'list_price': 100.0, 'invoice_policy': 'order',
            'luumos_jtl_external_id': 'JF-BRIDGE', 'taxes_id': [(5, 0, 0)],
        })
        cls.discount = env['product.product'].create({
            'name': 'Shopify Discount', 'type': 'service',
            'default_code': 'shopifydiscountproduct', 'invoice_policy': 'order',
            'taxes_id': [(5, 0, 0)],
        })
        env['stock.quant']._update_available_quantity(cls.product, cls.wh.lot_stock_id, 10)
        cls.Line = env['luumos.jtl.return.data.queue.line']
        cls.Queue = type(env['luumos.shopify.return.queue.line'])
        cls._ensure_sale_journal()

    @classmethod
    def _ensure_sale_journal(cls):
        env, company = cls.env, cls.env.company
        if env['account.journal'].search([('type', '=', 'sale'), ('company_id', '=', company.id)], limit=1):
            return
        Account = env['account.account']
        income = Account.create({'name': 'Bridge Income', 'code': 'BI3000',
                                 'account_type': 'income', 'company_ids': [(6, 0, [company.id])]})
        Account.create({'name': 'Bridge Receivable', 'code': 'BR1100', 'reconcile': True,
                        'account_type': 'asset_receivable', 'company_ids': [(6, 0, [company.id])]})
        env['account.journal'].create({'name': 'Bridge Sales', 'type': 'sale', 'code': 'BSJ',
                                       'company_id': company.id, 'default_account_id': income.id})

    def setUp(self):
        super().setUp()
        self.creates, self.closes = [], []
        patchers = [
            patch.object(self.Queue, '_luumos_shopify_enqueue_create',
                         lambda q, instance, sale_lines, **kw: self.creates.append(sale_lines)
                         or (q.browse(), [])),
            patch.object(self.Queue, '_luumos_shopify_enqueue_close',
                         lambda q, instance, move, **kw: self.closes.append(move)
                         or (q.browse(), [])),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    # ------------------------------------------------------------------
    def _order(self, shopify=True, name=None):
        vals = {
            'partner_id': self.partner.id,
            'warehouse_id': self.wh.id,
            'order_line': [
                (0, 0, {'product_id': self.product.id, 'product_uom_qty': 1, 'price_unit': 100.0}),
                (0, 0, {'product_id': self.discount.id, 'product_uom_qty': 1, 'price_unit': -20.0}),
            ],
        }
        if shopify:
            vals.update({
                'luumos_shopify_instance_id': self.shop.id,
                'luumos_shopify_external_id': ORDER_GID,
                'luumos_shopify_order_number': name or '#1001',
            })
        if name:
            vals['name'] = name
        return self.env['sale.order'].create(vals)

    def _delivered(self, order, outbound_id='AKV-BRIDGE-1'):
        order.action_confirm()
        delivery = order.picking_ids
        delivery.action_assign()
        delivery.move_ids.write({'quantity': 1, 'picked': True})
        delivery.button_validate()
        delivery.luumos_jtl_outbound_inbound_id = outbound_id
        invoice = order._create_invoices()
        invoice.action_post()
        return delivery

    def _jtl_return(self, return_id='RET-BRIDGE-1', outbound_id='AKV-BRIDGE-1',
                    reason='TooSmall', state='Arrived', **extra):
        item = {'jfsku': 'JF-BRIDGE', 'quantity': 1, 'reason': reason}
        if outbound_id:
            item['outboundId'] = outbound_id
        data = {'returnId': return_id, 'merchantReturnNumber': 'Return#' + return_id,
                'state': state, 'items': [item],
                'internalNote': '', 'externalNote': '', 'contact': ''}
        data.update(extra)
        status, logs = self.Line._import_jtl_return(data, self.jtl)
        self.assertEqual(status, 'imported', logs)
        return self.env['stock.picking'].search([('luumos_jtl_outbound_inbound_id', '=', return_id)])

    @staticmethod
    def _negatives(order):
        return order.order_line.filtered(lambda l: l.product_uom_qty < 0)

    @staticmethod
    def _credit_note(order):
        return order.invoice_ids.filtered(lambda m: m.move_type == 'out_refund')
