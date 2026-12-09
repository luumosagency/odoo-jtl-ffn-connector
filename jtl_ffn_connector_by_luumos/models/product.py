# -*- coding: utf-8 -*-
import base64
import json
import requests
import logging
from datetime import timedelta
from odoo import api, fields, models, _

from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)

class ProductProduct(models.Model):
    _inherit = 'product.product'

    luumos_jtl_sync = fields.Boolean(string='Sync to JTL', copy=False, help='If the box is checked the Transfer is synced to JTL.')
    luumos_jtl_initial_sync = fields.Datetime(string='Initial Sync Date', copy=False, help='Shows the inital sync date to JTL of the Transfer.')
    luumos_jtl_last_sync_date = fields.Datetime(string='Last Sync Date', copy=False, help='Shows the last updated sync date to JTL of the Transfer.')
    luumos_jtl_external_id = fields.Char(string='JTL External ID (jfsku)', copy=False)
    luumos_jtl_last_stock_sync_date = fields.Datetime(string='Last Stock Sync Date', copy=False, help='Shows the last updated sync date to JTL.')
    luumos_jtl_needs_sync = fields.Boolean(default=False)
    luumos_jtl_last_scrap_stock_update = fields.Datetime(string='Last Scrap Stock Update')
    luumos_jtl_auto_product_sync = fields.Boolean("Auto Product Sync")

    def write(self, vals):
        relevant_fields = {'name', 'default_code', 'barcode', 'weight', 'uom_id', 'categ_id',
                           'list_price', 'description_sale', 'hs_code', 'country_of_origin',
                           'seller_ids'}
        if any(field in vals for field in relevant_fields):
            vals['luumos_jtl_needs_sync'] = True
        return super().write(vals)

    def _luumos_jtl_product_identifiers(self, supplierinfo):
        """Extension point: extra identifiers for the JTL product payload.

        Return a dict with any of the keys ``asin``, ``isbn``, ``upc`` (sent
        under ``identifier``) and ``unNumber``, ``fnsku``, ``hazardIdentifier``
        (sent under ``specifications``). ``supplierinfo`` is the product's only
        vendor line. The default sends none of them.
        """
        return {}

    def _luumos_jtl_origin_country(self, instance):
        """Country of origin sent to JTL: the product's own, else the country
        of the JTL warehouse address, else the company's. Empty when none is
        known."""
        self.ensure_one()
        country = self.country_of_origin
        if not country and instance and instance.jtl_stock_warehouse_id:
            country = instance.jtl_stock_warehouse_id.partner_id.country_id
        if not country:
            country = self.env.company.country_id
        return country.code or ""

    def _prepare_jtl_product_payload(self, instance_id, queue_line):
        """ Method to create the payload for product """
        self.ensure_one()
        log_model = self.env['luumos.jtl.log.lines']
        product_model_id = self.env.ref('product.model_product_product').id
        # Price Details
        instance = self.env['luumos.jtl.connector'].browse(instance_id).exists()
        company_currency = self.env.user.company_id.currency_id
        price = self.lst_price or 0.0
        date = fields.Date.context_today(self)
        currency_name = company_currency.name

        if instance and instance.jtl_product_pricelist_id:
            target_currency = instance.jtl_product_pricelist_id.currency_id
            if target_currency != company_currency:
                price = company_currency._convert(
                    from_amount=price,
                    to_currency=target_currency,
                    company=self.env.company,
                    date=date
                )
                currency_name = target_currency.name
        payload = {
            "merchantSku": self.default_code or "",
            "name": self.name or "",
            "identifier": {
                "mpn": {
                    "manufacturer": "",
                    "partNumber": "",
                },
                "ean": self.barcode or "0000000000000",
                "isbn": "",
                "upc": "",
                "asin": ""
            },
            "unit": self.uom_id.name or "Piece",
            "isSellable": self.sale_ok,
            "isPurchasable": self.purchase_ok,
            "productType": "",
            "productGroup": self.categ_id.name if self.categ_id else "All",
            "originCountry": self._luumos_jtl_origin_country(instance),
            "manufacturer": "",
            "weight": self.weight if self.weight and self.weight > 0 else 0.01,
            "netWeight": self.weight if self.weight and self.weight > 0 else 0.01,
            "note": self.description_sale or "",
            "specifications": {
                "taric": self.hs_code or "",
                "unNumber": "",
                "fnsku": "",
                "hazardIdentifier": "",
                "isBatch": False,
                "isDivisible": False,
                "isBestBefore": False,
                "isSerialNumber": False,
                "isBillOfMaterials": False,
                "billOfMaterialsComponents": [],
                "isPackaging": False,
            },
            "attributes": [],
            "netRetailPrice": {
                "amount": round(price, 2),
                "currency": currency_name or company_currency.name,
            },
        }
        # Check supplier
        if self.product_tmpl_id.product_variant_count > 1:
            supplier = self.seller_ids.filtered(lambda ven: ven.product_id.id == self.id)
        else:
            supplier = self.seller_ids.filtered(lambda ven: ven.product_tmpl_id.id == self.product_tmpl_id.id)
        supplier_count = len(supplier)
        if supplier_count == 1:
            partner = supplier.partner_id
            payload["identifier"]["mpn"]["manufacturer"] = partner.name or "Unknown"
            payload["identifier"]["mpn"]["partNumber"] = supplier.product_code or self.default_code or "UNKNOWN-PARTNO"
            payload["manufacturer"] = partner.name or "Unknown"
            identifiers = self._luumos_jtl_product_identifiers(supplier) or {}
            for key in ('asin', 'isbn', 'upc'):
                if identifiers.get(key):
                    payload["identifier"][key] = identifiers[key]
            for key in ('unNumber', 'fnsku', 'hazardIdentifier'):
                if identifiers.get(key):
                    payload["specifications"][key] = identifiers[key]
        else:
            if supplier_count > 1:
                log_model.create([{
                    'jtl_instance_id': instance.id,
                    'model_id': product_model_id,
                    'default_code': self.default_code,
                    'res_id': self.id,
                    'reference': self.name,
                    'message': f"Failed to update vendor details for {self.display_name} since it has more than one supplier",
                    'log_line_type': 'fail',
                    'jtl_sync_type': 'product',
                    'type': 'export',
                    'jtl_product_data_queue_line_id': queue_line.id,
                }])
            payload["identifier"].pop("mpn", None)
            payload.pop("manufacturer", None)
        # Product Type
        payload["productType"] = {"product": "product", "consu": "product", "service": "service"}.get(self.type, "product")
        # Variant attributes
        for ptav in self.product_template_attribute_value_ids:
            payload["attributes"].append({
                "key": ptav.attribute_id.name,
                "value": ptav.name,
                "attributeType": "String"
            })
            variant_desc = ", ".join([ptav.name for ptav in self.product_template_attribute_value_ids])
            payload["name"] = f"{self.name} ({variant_desc})"
        return payload

    def _upload_jtl_product_picture(self, jfsku, instance, queue_line):
        log_model = self.env['luumos.jtl.log.lines']
        product_model_id = self.env.ref('product.model_product_product').id
        if not self.image_1920:
            return
        try:
            image_base64 = self.image_1920.decode('utf-8')
            response = instance._make_jtl_api_call(
                f'/api/v1/merchant/products/{jfsku}/pictures', method='POST',
                payload={"data": image_base64})
            if response.status_code not in [200, 201]:
                log_model.create([{
                    'jtl_instance_id': instance.id,
                    'model_id': product_model_id,
                    'default_code': self.default_code or jfsku,
                    'res_id': self.id,
                    'reference': self.name,
                    'message': f'Failed product image export: {response.status_code} - {response.text}',
                    'log_line_type': 'fail',
                    'jtl_sync_type': 'product',
                    'type': 'export',
                    'jtl_product_data_queue_line_id': queue_line.id,
                }])
        except Exception as e:
            log_model.create([{
                'jtl_instance_id': instance.id,
                'model_id': product_model_id,
                'default_code': self.default_code or jfsku,
                'res_id': self.id,
                'reference': self.name,
                'message': f'Exception during product image export: {str(e)}',
                'log_line_type': 'fail',
                'jtl_sync_type': 'product',
                'type': 'export',
                'jtl_product_data_queue_line_id': queue_line.id,
            }])

    def action_sync_to_jtl(self):
        """ Creates or Updates the Product in JTL """
        products = self.filtered(lambda rec: rec.active and rec.type == 'consu' and rec.is_storable)
        if products:
            queues = self.env['luumos.jtl.product.data.queue'].create_product_export_queue(products.ids, manual=True)
            if queues:
                for queue in queues:
                    queue.jtl_product_queue_line_ids.jtl_process_product_queue_lines(manual=True)

    def action_sync_stock_jtl(self, skip_process=False):
        """ Syncs the Product stock in JTL """
        products = self.filtered(lambda rec: rec.active and rec.type == 'consu' and rec.is_storable)
        instance = self.env['luumos.jtl.connector'].search([('active', '=', True)], limit=1)
        if products and instance:
            line_vals = []
            for product in products:
                if not product.luumos_jtl_external_id:
                    _logger.warning("Product %s not synced with JTL FFN, skipping.", product.display_name)
                    continue
                endpoint = f"/api/v1/merchant/stocks/{product.luumos_jtl_external_id}"
                response = instance._make_jtl_api_call(endpoint, method="GET")
                if response.status_code not in (200, 201):
                    raise ValidationError(_("Failed to fetch stock from JTL for %s: %s") % ( product.display_name, response.text))
                data = response.json()
                line_vals.append((0, 0, {
                    'jtl_instance_id': instance.id,
                    'jtl_sku': data.get('merchantSku'),
                    'jtl_stock_data': json.dumps(data),
                    'jtl_product_id': product.id,
                    'jtl_type': 'import',
                }))

                blocked_qty = data.get("stockLevelBlocked", 0.0)
                if blocked_qty and blocked_qty > 0:
                    one_week_ago = fields.Datetime.now() - timedelta(days=7)
                    if not product.luumos_jtl_last_scrap_stock_update or product.luumos_jtl_last_scrap_stock_update < one_week_ago:
                        scrap_vals = {
                            'product_id': product.id,
                            'scrap_qty': blocked_qty,
                            'company_id': self.env.user.company_id.id,
                            'location_id': instance.jtl_stock_location_id.id,
                            'scrap_location_id': instance.jtl_scrap_location_id.id,
                            'origin': _('JTL Scrap Sync (Manual)'),
                        }
                        scrap = self.env['stock.scrap'].create(scrap_vals)
                        scrap.action_validate()
                        product.luumos_jtl_last_scrap_stock_update = fields.Datetime.now()

            if line_vals:
                queue = self.env['luumos.jtl.stock.data.queue'].create([{
                    'jtl_instance_id': instance.id,
                    'sync_type': 'manual',
                    'jtl_stock_queue_line_ids': line_vals,
                }])
                _logger.info(f"JTL stock import queue created: {queue.name}")
                if not skip_process:
                    queue.jtl_stock_queue_line_ids.jtl_process_stock_queue_lines(manual=True)

    def action_jtl_ffn_product_redirect(self):
        return {
            'type': 'ir.actions.act_url',
            'url': f'https://fulfillment.jtl-software.com/merchant/products/{self.luumos_jtl_external_id}',
            'target': 'new',
        }

    def action_periodical_stock_sync_jtl(self):
        """Method to sync stock of products which are not synced for 2 weeks."""
        domain = [('luumos_jtl_last_stock_sync_date', '<=', fields.Datetime().now() - timedelta(days=14)),
                  ('luumos_jtl_sync', '=', True)] + self._luumos_jtl_periodic_stock_domain()
        records = self.search(domain)
        if records:
            records.action_sync_stock_jtl(skip_process=True)

    @api.model
    def _luumos_jtl_periodic_stock_domain(self):
        """Extension point: which JTL products the fortnightly stock re-sync
        covers (on top of "synced to JTL, last stock sync older than 14 days").
        Default: active, sellable products that JTL knows."""
        return [('luumos_jtl_external_id', '!=', False), ('active', '=', True), ('sale_ok', '=', True)]

    def action_toggle_jtl_auto_sync(self):
        """Switch automatic product sync to JTL on or off."""
        to_enable = self.filtered(lambda r: not r.luumos_jtl_auto_product_sync)
        to_disable = self - to_enable
        if to_enable:
            to_enable.write({'luumos_jtl_auto_product_sync': True})
        if to_disable:
            to_disable.write({'luumos_jtl_auto_product_sync': False})

    def action_sync_jtl_stock_by_count(self):
        """Method to sync JTl stock, first 15 instantly, remaining by queue lines."""
        self[15:].action_sync_stock_jtl(skip_process=True)
        self[:15].action_sync_stock_jtl()
