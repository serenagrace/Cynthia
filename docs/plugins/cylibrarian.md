# CyLibrarian / Canalave

A local archive with content-addressed blobs, PostgreSQL metadata, search,
AI/OCR analysis, review, and collections. Requires CyAPI.

## Install

Use Cynthia 2.1+, Python 3.11, and PostgreSQL server binaries on `PATH`.
Add `serenagrace/CyLibrarian` to `plugins.toml`.
Set an absolute writable `canalave.path`; a root bot needs a trusted non-root
`canalave.postgres_user` with archive access.
Restart through Cynthia's non-root installation environment.

The worker initializes/manages its marked private Unix-socket cluster.
It does not overwrite nonempty uninitialized directories or manage unmarked
clusters. Changing the path does not move data; PostgreSQL major upgrades need
a separate migration.

## Submit and ingest

Use `/canalave_text`, `file`, or `url`, then search/review through `/library`.
Supported URLs import media, not original page HTML; unsupported URLs are
recorded, not captured. Obtain any required reproduction permission.

Place finished files/Takeout archives in `ingest-inbox/`, then approve them.
Copy elsewhere first and move completed files in. Pause/stop preserve checkpoints
and take effect between members/model calls.
Successful sources move to `ingest-sources/` and expire after 30 days under
identity/checksum checks. Originals and annotations use exact-byte deduplication.

## Analysis

Install Ollama, Tesseract, FFmpeg, and pinned vision assets. From a separate
trusted plugin checkout, using the bot environment:

```bash
/path/to/cynthia/env/bin/python bin/setup_vision_models.py /path/to/archive/vision-models
```

Provision `llama3.2:3b`, `qwen2.5vl:7b`, and `gemma3:4b` in the configured private
`ollama-models/` directory, not just the user's normal Ollama cache.
With Cynthia stopped, use an unused loopback provisioning server:

```bash
OLLAMA_MODELS=/path/to/archive/ollama-models OLLAMA_HOST=127.0.0.1:11435 \
  OLLAMA_NO_CLOUD=1 CUDA_VISIBLE_DEVICES=-1 ollama serve
```

In another terminal, set `OLLAMA_HOST` to that port, pull the three models,
then stop provisioning before starting Cynthia.
Missing models keep analysis queued while imports can continue.
Analysis defaults to CPU. `canalave.analysis_gpu` opts into GPU after restart.
GPU/reserve settings reduce contention, not guarantee
stream/CV continuity. OpenCV and Tesseract remain CPU-only.

Enable `canalave.coordinate_llm_ingest` only with compatible CyLLM.
Coordination waits for unload. After interrupted ingest, verify
the old archive model server has stopped before `/library ingest_recover`.

## Review, privacy, and backups

Tags, face matches, and NSFW labels are unverified suggestions.
Unclassified items remain visible and can contain explicit material.
Discord previews/excerpts disclose content to Discord; storage is not encrypted.
Back up blobs and PostgreSQL with database-aware tools.
Trash is recoverable until explicitly emptied; purging is permanent, while
retained source archives can recreate items through a new import.

See [private portal](cylibrarian-portal.md) and [desktop worker](cylibrarian-worker.md).
Older versions may not preserve inbox approvals or contributor labels;
back up and stage unapproved sources before rollback.

[Source](https://github.com/serenagrace/CyLibrarian) · [Catalog](README.md)
