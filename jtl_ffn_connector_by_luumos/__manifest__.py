# -*- coding: utf-8 -*-
# Part of jtl_ffn_connector_by_luumos. See LICENSE file for full copyright and licensing details.
{
    'name': 'JTL Fulfillment Network Connector by Luumos',
    'version': '18.0.1.0.0',
    'category': 'Inventory/Inventory',
    'summary': 'Run your fulfillment through the JTL Fulfillment Network: products, stock, deliveries, receipts and returns',
    'description': """
Connects Odoo to the JTL Fulfillment Network (JTL FFN) Merchant API.

- Products and pictures go to JTL, stock levels come back.
- Ready deliveries become JTL outbounds; tracking comes back and the delivery is validated.
- Receipts become JTL inbounds, one per receipt or one nightly batch per supplier.
- Returns booked at JTL become return pickings and credit notes in Odoo.
- Every call is logged; failed jobs retry from a queue.
""",
    'author': 'Luumos',
    'maintainer': 'Luumos',
    'website': 'https://luumos.ch',
    'license': 'LGPL-3',
    'depends': ['mail', 'account', 'stock_delivery', 'sale_stock', 'purchase_stock', 'project'],
    'external_dependencies': {'python': ['requests', 'xlsxwriter']},
    'data': [
        'security/security_group.xml',
        'security/ir.model.access.csv',
        'data/jtl_connector_data.xml',
        'data/ir_sequence_data.xml',
        'data/ir_cron_data.xml',
        'data/jtl_alert_config_data.xml',
        'data/project_tag_data.xml',
        'wizard/jtl_manual_operation_wizard_views.xml',
        'views/jtl_connector_views.xml',
        'wizard/res_config_settings_views.xml',
        'views/product_views.xml',
        'views/res_partner_views.xml',
        'views/stock_picking_views.xml',
        'views/jtl_product_data_queue_views.xml',
        'views/jtl_stock_data_queue_views.xml',
        'views/jtl_outbound_data_queue_views.xml',
        'views/jtl_inbound_data_queue_views.xml',
        'views/jtl_inbound_batch_views.xml',
        'views/jtl_overage_review_views.xml',
        'views/purchase_order_views.xml',
        'wizard/jtl_overage_attach_wizard_views.xml',
        'views/jtl_return_data_queue_views.xml',
        'views/stock_warehouse_views.xml',
        'views/delivery_carrier_views.xml',
        'views/jtl_log_lines_views.xml',
        'views/jtl_alert_config_views.xml',
        'views/jtl_execution_log_views.xml',
    ],
    'installable': True,
    'auto_install': False,
    'application': True,
}
