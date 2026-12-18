# Data-subject erasure request

1. Verify the request through the company's privacy process (not in this system).
2. Run, with your own name as requester:
   ```bash
   curl -X POST https://<host>/api/privacy/erase -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
     -d '{"email": "person@example.com", "requested_by": "dpo@company.com", "delete_in_crm": true}'
   ```
   or `python -m app.cli erase --email person@example.com --requested-by dpo@company.com --delete-in-crm`
3. The response lists what was removed. The person is added to a hashed suppression list, so a later
   marketing export cannot recreate them (those rows are rejected with `ERASED`).
4. Ask marketing to delete the contact in the marketing platform too; the CRM recycle bin empties
   itself after 15 days (Salesforce), or hard-delete there if required.
5. File the response JSON with the request. Only the email's hash is kept here.
