# PDF document extraction contract

Added profile on existing authenticated, rate-limited `/api/v1/scrape` route:

```json
{"url":"https://company.example/catalog.pdf","profile":"pdf-document","mode":"fast","return_text":true}
```

Uses the existing Bearer API key. Request cookies, custom headers, POST bodies and dynamic browser settings are not forwarded for PDFs. Only HTTPS port 443 URLs without credentials are accepted. Every DNS result must be globally routable; the socket pins the validated IP and TLS validates the original hostname. Up to three redirects, each independently validated.

Response uses existing `ScrapeResponse`. `data` contains:

```json
{"state":"extracted","source_url":"https://company.example/catalog.pdf","final_url":"https://company.example/catalog.pdf","fetched_at":"2026-09-08T00:00:00+00:00","content_hash":"sha256","bytes":12345,"parser":"pypdf","page_count":2,"pages":[{"page":1,"text":"Product specifications"}],"truncated":false,"ocr_required":false,"limits":{"bytes":8000000,"pages":60,"characters":240000}}
```

`state` values: `extracted`, `no_extractable_text`, `encrypted`, `failed`. Empty text can mean image-only or blank content, so it does not prove an image scan; `ocr_required` means the text extraction path cannot supply usable content. OCR itself is not implemented. Encrypted content is not decrypted. `success=true` means the document was inspected; consumers must check `state` before deriving claims. Failure includes a concrete `error` and is not cached. Successful observations reuse existing Redis caching; page evidence retains the original fetch time even when cache is hit.

The parser runs in a disposable process: 512 MB virtual memory, 15 CPU seconds, 25 seconds overall worker deadline, two concurrent workers, two-second queue admission timeout. Download limit is 8 MB, document limit 60 pages, per-page uncompressed stream limit 4 MB, returned text limit 240,000 characters. The subprocess isolates decompression/parser resource exhaustion; no document scripts execute. Limits are server constants, not user overrides.

Maintained dependency: `pypdf==6.18.0`. Primary docs checked 2026-09-08:
https://pypdf.readthedocs.io/en/stable/user/extract-text.html
https://pypdf.readthedocs.io/en/stable/user/installation.html
Docs explicitly note extraction memory costs and lack of OCR.

Validation: 17 PDF tests; full existing suite 57 passed. Python compilation passed. Real W3C dummy PDF downloaded through curl was parsed to page 1 text `Dummy PDF file`. Deployed 2026-09-08 on vps-guezel, `/var/www/vps-guezel/scraper-service`, by scoped overlays over exact running API/worker images. Both local authenticated endpoint and authenticated Radar-server request succeeded, returning page 1 text and SHA-256 `3df79d34abbca99308e79cb94461c1893582604d68329a41fd4bec1885e6adb4`. Private destination rejection was verified live. Worker launches as a module to avoid shadowing stdlib selectors with engine/selectors.py. Source/image backups and live evidence: `/var/backups/scraper-pdf-20260908/`; image tags `scraper-service-api:before-pdf-20260908` and `scraper-service-worker:before-pdf-20260908`. Rollback: retag those as latest and recreate only api/worker with compose --no-build --no-deps, restore source tar and remove newly added PDF modules. Test dependency installed into isolated `/tmp/scraper-pdf-test-deps`, not the shared virtual environment.

Radar integration: call its existing scraper URL with the request above, validate page result shape, store each snippet with `source_url` plus `#page=N`, `content_hash` and `data.fetched_at`; do not treat failed, encrypted or no-text documents as successful product extraction. Preserve truncated scope.
