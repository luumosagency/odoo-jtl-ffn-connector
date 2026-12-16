# JTL Fulfillment Network Connector for Odoo, by Luumos

An open-source connector between **Odoo 18, 19 and 20** and the **JTL
Fulfillment Network (FFN)**: products, deliveries, purchase receipts, stock and customer
returns kept in step between Odoo and your JTL fulfiller.

<p><picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/banner-dark.png">
  <img src="docs/banner-light.png" alt="JTL, connected to Odoo by Luumos" width="100%">
</picture></p>

Moving to a JTL fulfiller while your shop keeps shipping, or need it adapted
to your business? See [Work with Luumos](#work-with-luumos).

> **Status: pre-release.** The code is being prepared for its first tagged
> release. Until that tag exists, expect breaking changes and do not install it
> on a production database.

## Versions

The connector is available for Odoo 18, 19 and 20, with the same features.
Each Odoo version has its own branch. You are on the branch for **Odoo 19**.

| Odoo | Branch | Python | PostgreSQL |
|------|--------|--------|------------|
| 18.0 | [`18.0`](https://github.com/luumosagency/odoo-jtl-ffn-connector/tree/18.0) | 3.10 to 3.14 | 12 or newer |
| 19.0 | [`19.0`](https://github.com/luumosagency/odoo-jtl-ffn-connector/tree/19.0) | 3.10 to 3.14 | 13 or newer |
| 20.0 | [`20.0`](https://github.com/luumosagency/odoo-jtl-ffn-connector/tree/20.0) | 3.12 to 3.14 | 16 or newer |

Python and PostgreSQL versions are those Odoo itself requires.

## What it does

- **Products:** products with a JTL SKU are created and updated in JTL as
  merchant products, with identifiers, dimensions, weight, country of origin,
  customs data and the main picture.
- **Deliveries (outbounds):** a ready delivery becomes a JTL outbound with the
  shipping address, the shipping method mapped to JTL, item prices and
  discounts, and the invoice PDF attached when you choose a report. Shipping
  notifications bring the tracking numbers back and validate the delivery.
- **Holding a delivery:** tick **Hold from JTL** on a delivery to keep it out
  of the export until you release it. A delivery JTL has not picked yet can be
  cancelled at JTL from Odoo; changing its quantities cancels and resends it.
- **Purchase receipts (inbounds):** receipts become JTL inbounds, one per
  receipt or one per supplier per night. What the fulfiller books in is
  received in Odoo, and units beyond the order land in a review list instead
  of disappearing into stock.
- **Purchase order cutoff:** with nightly inbounds, an order confirmed after
  the fulfiller's cutoff time shows a warning that it misses tonight's batch.
- **Stock:** stock levels and stock changes are imported from JTL. Reserved
  quantities of open deliveries are protected, and a reconcile report compares
  JTL and Odoo SKU by SKU before anything is written.
- **Customer returns:** returns booked at JTL become incoming return pickings
  on the right order, with negative sale order lines, the return reason and
  the return label. A parcel sent back with the wrong delivery slip is still
  booked on the order it came from, and items scanned later are added to
  the same return. Validating the return posts the credit note.
- **Orders paid outside Odoo:** for orders billed by a marketplace, the credit
  note is paid on the journal the money came in on, and the assigned user gets
  a To-Do to refund the customer there.
- **Return to sender:** a parcel the carrier could not deliver opens a task in
  the project you choose.
- **In your language:** English, German (also Swiss German), French and
  Italian.
- **Reliability:**
  - every sync goes through a queue with retries and a log per line;
  - each API call is logged, and failures alert the people you choose by
    e-mail or in Discuss;
  - the OAuth token refresh is locked, so parallel jobs never invalidate each
    other's token;
  - all scheduled jobs ship inactive: you switch on what you use.

## Requirements

- Odoo 19.0 (Community or Enterprise) with Sales, Purchase, Inventory,
  Invoicing and Project
- Python packages `requests` and `xlsxwriter`
- A JTL FFN merchant account and an app registered in the JTL customer centre
  (client id, client secret, redirect URI)

## Installation

```bash
pip install requests xlsxwriter
# add this repository to your Odoo addons path, then:
odoo-bin -d <database> -i jtl_ffn_connector_by_luumos
```

Then, in Odoo:

1. **JTL > Instance:** enter the client id, client secret and redirect URI of
   your JTL app, then press **Authorize** and sign in at JTL. The redirect URI
   is `https://<your-odoo>/luumos_jtl/oauth/callback`.
2. On the instance, choose the JTL warehouse and fulfiller, the Odoo
   warehouse and stock location, the operation types for deliveries, receipts
   and returns, the return locations and the time zone of your fulfiller.
3. Map your carriers to JTL shipping methods.
4. **JTL > Configuration > Settings:** queue clean-up, purchase order cutoff,
   the project for return-to-sender tasks and who is alerted in Discuss. Who
   is alerted by e-mail is set on the instance.
5. **JTL > Configuration > Crons:** activate the JTL jobs you need.

One instance per database: the connector talks to one JTL merchant account.

## With Shopify

Install [Shopify Connector by Luumos](https://github.com/luumosagency/odoo-shopify-connector)
as well, and the bridge `jtl_ffn_shopify_by_luumos` from this repository
installs with it. On a Shopify order it:

- keeps a delivery at JTL in step with Shopify: an order the customer may
  still edit is held, and a cancellation or an edit in Shopify cancels or
  resends the outbound at JTL;
- credits returns from the right lines, Shopify discount lines included;
- reports a JTL return to Shopify with the reason mapped to Shopify's return
  reasons, and lets Shopify refund the credit note;
- finds the order of a return by its Shopify order name in the parcel notes;
- leaves orders paid on a marketplace out of Shopify: their returns are
  refunded on the marketplace's journal, never by Shopify.

Orders from your other channels keep the plain Odoo behaviour.

## Extending

Sales channels (web shops, marketplaces, point of sale) connect through
extension points with safe defaults. See [EXTENDING.md](EXTENDING.md). The
module `jtl_ffn_shopify_by_luumos` is a complete example.

## Work with Luumos

The connector is free and stays free. When you want the people who built it at
your side, talk to us directly.

### Switching fulfillers in a running business

Your shop keeps shipping while you move. Stock, open deliveries, inbounds and
returns stay consistent between JTL and Odoo, and nothing is shipped or
booked twice. We plan the switch with you, rehearse it on a copy of your
database, run the cutover and stay with you through the first weeks live.

### Customization

Bridges to your sales channels and carriers, your own return rules, reports,
or a process only your business has. Built on the connector's extension
points, so your changes survive updates. Support retainers are available.

### Looking for a partner

Need an implementation partner for Odoo and JTL, or are you an Odoo partner,
agency or fulfiller who wants to offer this connector to your clients? We work
with you on projects, as a second line behind your support team, or hand in
hand on the whole rollout.

**Contact:** Franco Steiner, [franco@luumos.ch](mailto:franco@luumos.ch),
[luumos.ch](https://luumos.ch)

## Contributing

Issues and pull requests are welcome. Please run the module's test suite before
opening a pull request.

## License

[LGPL-3.0](LICENSE). Copyright Luumos Agency by Franco Steiner.
