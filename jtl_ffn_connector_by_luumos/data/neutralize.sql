-- Runs only on a neutralized copy (Odoo.sh staging/dev builds, odoo-bin
-- neutralize), never on production. Keeps a production copy from talking
-- to JTL FFN with production credentials.

UPDATE jtl_connector
   SET jtl_client_secret = NULL,
       jtl_client_id = NULL,
       jtl_state_secret = NULL,
       active = false;
UPDATE jtl_connector_token
   SET access_token = NULL,
       refresh_token = NULL;

-- Stop this module's scheduled jobs. A later module update can switch
-- some back on; the blanked credentials above keep them from reaching anything.
UPDATE ir_cron
   SET active = false
 WHERE id IN (SELECT res_id FROM ir_model_data
              WHERE model = 'ir.cron' AND module = 'jtl_ffn_connector_by_luumos');
