# HTTPS and reverse proxy

The API binds to `127.0.0.1:8080` only, so nothing outside the machine can reach it. To let
agents and people on other machines in, put a reverse proxy with TLS in front of it.

## 1. Run a proxy

=== "Caddy"

    ```caddyfile
    haltwatch.example.com {
        reverse_proxy 127.0.0.1:8080
    }
    ```

    Caddy gets and renews the certificate on its own.

=== "nginx"

    ```nginx
    server {
        listen 443 ssl;
        server_name haltwatch.example.com;
        ssl_certificate     /etc/letsencrypt/live/haltwatch.example.com/fullchain.pem;
        ssl_certificate_key /etc/letsencrypt/live/haltwatch.example.com/privkey.pem;

        location / {
            proxy_pass http://127.0.0.1:8080;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            # live dashboard updates use server-sent events
            proxy_buffering off;
            proxy_read_timeout 1h;
        }
    }
    ```

## 2. Tell Haltwatch about it

In `.env`:

```bash
HALTWATCH_COOKIE_SECURE=true
HALTWATCH_PUBLIC_URL=https://haltwatch.example.com
HALTWATCH_TRUSTED_PROXIES=127.0.0.1
```

| Setting | Why |
| --- | --- |
| `HALTWATCH_COOKIE_SECURE` | The sign-in cookie is sent over HTTPS only |
| `HALTWATCH_PUBLIC_URL` | Links in Telegram alerts point here (https only) |
| `HALTWATCH_TRUSTED_PROXIES` | Comma-separated IPs or CIDRs whose `X-Forwarded-For` is trusted, so rate limits see real client addresses |

Then `docker compose up -d --wait` again, and point agents at
`HALTWATCH_URL=https://haltwatch.example.com`.
