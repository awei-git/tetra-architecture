# security: log redaction and access-token verification

- `log_safety.py`: a logging filter that rewrites `api_key`, `token` and `access_token` query
  parameters to `REDACTED`, and quiets the HTTP client request lines.
- `access_auth.py`: Cloudflare Access JWT verification for a read-only console. RS256 only,
  audience, issuer and an allow list of subject IDs; bounded, fail-closed key refresh; every
  failure is the same `AccessDenied`.

## Tests

```bash
pytest security
```

The Access tests sign tokens with locally generated keys and serve the key set through a mock
transport for a synthetic team domain; nothing goes over the network.
