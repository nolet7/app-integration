# 5xx responses from the sync service

1. Cloud Run → service → Logs, filter `severity>=ERROR`. Group by correlation id.
2. Database errors: Cloud SQL → instance health, connections (pool max 5 per instance x max 4
   instances). Restart a stuck revision by deploying the same image.
3. Recent deploy? Roll back per [deploy-and-rollback.md](deploy-and-rollback.md).
4. `429` is not an error: rate limiting is working. Check which key is calling.
