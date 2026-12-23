# Canalave desktop worker

Optional private-HTTPS analysis on another machine. The worker runs both image
models, CPU OpenCV, and Tesseract; videos stay on the archive.

## Server setup

First configure the [private portal](cylibrarian-portal.md).
With Cynthia stopped, ignore `/canalave-worker-token` in its working directory
and run `env/bin/python -m cylibrarian.remote_auth`.
Enable `canalave.remote_worker_enabled`.

The private proxy needs a more-specific `/canalave/worker/` location with the
same network/header/credential protections, a 3m body limit, forwarded
`Authorization`, and 180-second read timeout. Keep the main portal's 16k limit.
Neither route may be public.

## Desktop setup

Check out the exact CyLibrarian version installed on the server.
Install Python 3.11, Ollama, Tesseract, and an NVIDIA driver for GPU inference.
Use matching server image models; defaults are `qwen2.5vl:7b` and `gemma3:4b`.
On Windows, put Tesseract and `nvidia-smi` on the launching session's `PATH`.

```powershell
py -3.11 -m venv env
.\env\Scripts\python -m pip install aiohttp pillow pillow-heif opencv-python-headless numpy
.\env\Scripts\python bin\setup_vision_models.py .\vision-models
```

Privately transfer the token without changing its bytes and restrict its NTFS
permissions to the worker account before transfer. Copy only a public CA/server
certificate, never its private key; verify that certificate through a trusted channel.

## Run

```powershell
.\env\Scripts\python -m cylibrarian.remote_client --url https://PORTAL_HOST `
  --token-file .\canalave-worker-token --ca-file .\canalave-tls-cert.pem `
  --vision-models .\vision-models --threads 4
```

The URL must match the certificate's hostname/IP. TLS verification cannot be
disabled; omit `--ca-file` only when
the runtime already trusts the issuer.
Keep the terminal open; Ctrl+C stops the worker.

## Performance and recovery

`--batch-size 32` groups model passes; default is one.
`--prefetch-memory-gib` bounds cached bytes, not process RAM.
`--gpu-memory-gib` uses a separate local Ollama process and a VRAM reserve,
not a hard cap. Other GPU users and model eviction still matter.

Status shows recently connected workers; disconnected leases eventually expire.
Pausing ingest stops new leases. Regenerate the server credential during
maintenance to revoke workers, then restart Cynthia.

[Archive](cylibrarian.md) · [Portal](cylibrarian-portal.md)
