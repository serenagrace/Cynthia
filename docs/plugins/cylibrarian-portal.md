# Canalave private portal

Optional CyAPI routes for browsing, search, collections, review, Trash, and ingest.
Disabled by default. This is a private LAN service, not a hardened public portal.

## Credentials

While Cynthia is stopped, use its application working directory and environment.
In a Git checkout, ignore the credential files first:

```bash
printf '\n/canalave-portal-auth.json\n/canalave-portal-proxy.conf\n/canalave-worker-token\n' \
  >> "$(git rev-parse --git-path info/exclude)"
env/bin/python -m cylibrarian.portal_auth
```

The prompts create non-overwriting 0600 auth/proxy files.
Keep them private here, not Git, Discord, shared storage, or logs.
The nginx configuration reader needs access to the proxy include, not world-readability.

## Configuration

Use your actual trusted private subnets and HTTPS origin:

```yaml
canalave:
  portal_enabled: true
  portal_origin: https://canalave.home.arpa
  portal_networks: ["192.168.10.0/24"]
```

The origin must match the browser URL/port and a trusted certificate.
Only private/loopback networks are accepted. Invalid settings or missing
credentials block registration. Sessions reset with CyAPI.

## Reverse proxy

Place this only inside the reviewed private HTTPS virtual host, using the actual
listener, subnet, paths, and CyAPI port:

```nginx
location ^~ /canalave/ {
    allow 192.168.10.0/24;
    deny all;
    access_log off;
    client_max_body_size 16k;
    include /path/to/working-directory/canalave-portal-proxy.conf;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_buffering off;
    proxy_cache off;
    proxy_pass http://127.0.0.1:8000;
}
```

Replace client forwarding headers; review real-IP settings.
Explicitly deny `/canalave` and `/canalave/` on every public/catch-all host.
Do not forward the private listener; check IPv6, VPN, router, and firewall paths.
Validate nginx configuration and schedule reload/restart during maintenance.
Leave password bypass disabled.

## Data and changes

Previews, originals, OCR, metadata, and face crops are sensitive.
AI filtering can miss explicit content; review labels manually.
Trash retains files until confirmed purge.
Credential rotation requires both generated files and a coordinated reload/restart.

[Archive](cylibrarian.md) · [Desktop worker](cylibrarian-worker.md) · [CyAPI](cyapi.md)
