"""Isolated PDF fetch/parser. No credentials or arbitrary request headers accepted."""
import hashlib
import http.client
import io
import ipaddress
import json
import resource
import socket
import ssl
import sys
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

MAX_BYTES = 8_000_000
MAX_PAGES = 60
MAX_CHARS = 240_000
MAX_PAGE_STREAM = 4_000_000


class PdfFailure(Exception):
    pass


def public_destination(url: str) -> tuple[str, str, str]:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.port not in (None, 443):
        raise PdfFailure("pdf_url_invalid")
    host = parsed.hostname.encode("idna").decode("ascii")
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    ips = [entry[4][0] for entry in addresses]
    if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
        raise PdfFailure("pdf_private_destination")
    return host, ips[0], (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")


def download_pdf(url: str) -> tuple[bytes, str]:
    """Resolve once per hop, pin the connection to that public IP; TLS validates original host."""
    for _ in range(4):
        host, ip, path = public_destination(url)
        connection = http.client.HTTPSConnection(host, 443, timeout=8)
        connection._create_connection = lambda _address, timeout=8, source_address=None: socket.create_connection((ip, 443), timeout, source_address)
        try:
            connection.request("GET", path, headers={"Accept": "application/pdf", "Accept-Encoding": "identity", "User-Agent": "IhracatRadari-PDF/1.0"})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                if not location:
                    raise PdfFailure("pdf_redirect_invalid")
                url = urljoin(url, location)
                continue
            if response.status != 200:
                raise PdfFailure(f"pdf_http_{response.status}")
            content_type = (response.getheader("Content-Type") or "").split(";")[0].strip().lower()
            if content_type not in ("application/pdf", "application/octet-stream"):
                raise PdfFailure("pdf_content_type_invalid")
            if response.getheader("Content-Encoding", "identity") != "identity":
                raise PdfFailure("pdf_encoding_unsupported")
            length = response.getheader("Content-Length")
            if length and int(length) > MAX_BYTES:
                raise PdfFailure("pdf_too_large")
            chunks = []
            total = 0
            while chunk := response.read(min(65536, MAX_BYTES + 1 - total)):
                total += len(chunk)
                if total > MAX_BYTES:
                    raise PdfFailure("pdf_too_large")
                chunks.append(chunk)
            data = b"".join(chunks)
            if not data.startswith(b"%PDF-"):
                raise PdfFailure("pdf_signature_invalid")
            return data, url
        finally:
            connection.close()
    raise PdfFailure("pdf_redirect_limit")


def extract_pdf(data: bytes) -> dict:
    from pypdf import PdfReader
    if len(data) > MAX_BYTES:
        raise PdfFailure("pdf_too_large")
    if not data.startswith(b"%PDF-"):
        raise PdfFailure("pdf_signature_invalid")
    reader = PdfReader(io.BytesIO(data), strict=True)
    if reader.is_encrypted:
        return {"state": "encrypted", "ocr_required": False, "pages": [], "page_count": None, "truncated": False}
    count = len(reader.pages)
    if count > MAX_PAGES:
        raise PdfFailure("pdf_page_limit")
    pages = []
    remaining = MAX_CHARS
    truncated = False
    for number, page in enumerate(reader.pages, 1):
        contents = page.get_contents()
        if contents is not None and len(contents.get_data()) > MAX_PAGE_STREAM:
            raise PdfFailure("pdf_page_stream_limit")
        text = (page.extract_text() or "").strip()
        if len(text) > remaining:
            text = text[:remaining]
            truncated = True
        pages.append({"page": number, "text": text})
        remaining -= len(text)
        if remaining == 0:
            truncated = truncated or number < count
            break
    return {"state": "extracted" if any(page["text"] for page in pages) else "no_extractable_text", "ocr_required": not any(page["text"] for page in pages), "pages": pages, "page_count": count, "truncated": truncated}


def main() -> None:
    # Resource limits apply to this disposable process only, never the HTTP server.
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_CPU, (15, 15))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    source_url = ""
    try:
        source_url = json.loads(sys.stdin.buffer.read(8192))["url"]
        data, final_url = download_pdf(source_url)
        result = extract_pdf(data)
        result.update({"source_url": source_url, "final_url": final_url, "fetched_at": datetime.now(timezone.utc).isoformat(), "content_hash": hashlib.sha256(data).hexdigest(), "bytes": len(data), "parser": "pypdf", "limits": {"bytes": MAX_BYTES, "pages": MAX_PAGES, "characters": MAX_CHARS}})
    except PdfFailure as error:
        result = {"state": "failed", "error": str(error), "source_url": source_url}
    except TimeoutError:
        result = {"state": "failed", "error": "pdf_network_timeout", "source_url": source_url}
    except socket.gaierror:
        result = {"state": "failed", "error": "pdf_dns_failed", "source_url": source_url}
    except ssl.SSLError:
        result = {"state": "failed", "error": "pdf_tls_failed", "source_url": source_url}
    except MemoryError:
        result = {"state": "failed", "error": "pdf_memory_limit", "source_url": source_url}
    except Exception:
        result = {"state": "failed", "error": "pdf_parse_or_fetch_failed", "source_url": source_url}
    sys.stdout.write(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
