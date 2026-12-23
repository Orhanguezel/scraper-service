import io
import socket
from pathlib import Path
from unittest.mock import AsyncMock
import pytest
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
from src.engine.pdf_worker import extract_pdf, public_destination, PdfFailure


def pdf_bytes(text=None, encrypted=False, pages=1):
    writer = PdfWriter()
    for _ in range(pages):
        page = writer.add_blank_page(width=200, height=200)
        if text:
            font = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Helvetica')})
            page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
            stream = DecodedStreamObject(); stream.set_data(f'BT /F1 12 Tf 10 100 Td ({text}) Tj ET'.encode())
            page[NameObject('/Contents')] = writer._add_object(stream)
    if encrypted: writer.encrypt('private-password')
    data = io.BytesIO(); writer.write(data); return data.getvalue()


def test_text_has_page_numbers():
    result = extract_pdf(pdf_bytes('Cooling tower catalog', pages=2))
    assert result['state'] == 'extracted'
    assert result['pages'] == [{'page': 1, 'text': 'Cooling tower catalog'}, {'page': 2, 'text': 'Cooling tower catalog'}]


def test_empty_encrypted_and_invalid_distinct():
    assert extract_pdf(pdf_bytes())['state'] == 'no_extractable_text'
    assert extract_pdf(pdf_bytes())['ocr_required'] is True
    assert extract_pdf(pdf_bytes(encrypted=True))['state'] == 'encrypted'
    with pytest.raises(PdfFailure, match='signature'): extract_pdf(b'<html>not pdf</html>')
    with pytest.raises(PdfFailure, match='page_limit'): extract_pdf(pdf_bytes(pages=61))


@pytest.mark.parametrize('url', ['http://example.com/a.pdf', 'https://user:secret@example.com/a.pdf', 'https://example.com:8443/a.pdf'])
def test_url_contract(url):
    with pytest.raises(PdfFailure, match='url_invalid'): public_destination(url)


@pytest.mark.parametrize('ip', ['127.0.0.1', '10.0.0.1', '169.254.169.254', '::1', '::ffff:127.0.0.1', '100.64.0.1'])
def test_private_dns_rejected(monkeypatch, ip):
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *a, **k: [(None,None,None,None,(ip,443))])
    with pytest.raises(PdfFailure, match='private_destination'): public_destination('https://catalog.example/a.pdf')


def test_public_ip_is_pinned(monkeypatch):
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *a, **k: [(None,None,None,None,('93.184.216.34',443))])
    assert public_destination('https://example.com/a.pdf?q=1') == ('example.com','93.184.216.34','/a.pdf?q=1')


@pytest.mark.asyncio
async def test_existing_scrape_cache_contract(monkeypatch):
    from src.engine import service
    from src.schemas.scrape import ScrapeRequest
    monkeypatch.setattr(service, 'get_cached', AsyncMock(return_value=None))
    save = AsyncMock(); monkeypatch.setattr(service, 'set_cached', save)
    extraction = {'state':'extracted','pages':[{'page':1,'text':'Catalog'}], 'content_hash':'abc','final_url':'https://example.com/a.pdf'}
    monkeypatch.setattr(service, 'extract_pdf_url', AsyncMock(return_value=extraction))
    response = await service.perform_scrape(ScrapeRequest(url='https://example.com/a.pdf', profile='pdf-document', return_text=True), AsyncMock())
    assert response.success and response.text == 'Catalog' and response.data['pages'][0]['page'] == 1
    save.assert_awaited_once()
    monkeypatch.setattr(service, 'extract_pdf_url', AsyncMock(return_value={'state':'failed','error':'pdf_too_large'})); save.reset_mock()
    response = await service.perform_scrape(ScrapeRequest(url='https://example.com/a.pdf', profile='pdf-document'), AsyncMock())
    assert not response.success and response.error == 'pdf_too_large'
    save.assert_not_awaited()


def test_redirect_cannot_reach_private_ip(monkeypatch):
    from src.engine import pdf_worker
    def resolve(host, *args, **kwargs):
        return [(None,None,None,None,('127.0.0.1' if host == 'private.test' else '93.184.216.34',443))]
    monkeypatch.setattr(socket, 'getaddrinfo', resolve)
    class Redirect:
        status = 302
        def getheader(self, name): return 'https://private.test/catalog.pdf'
    class Connection:
        def __init__(self, *args, **kwargs): pass
        def request(self, *args, **kwargs): pass
        def getresponse(self): return Redirect()
        def close(self): pass
    monkeypatch.setattr(pdf_worker.http.client, 'HTTPSConnection', Connection)
    with pytest.raises(PdfFailure, match='private_destination'): pdf_worker.download_pdf('https://example.com/a.pdf')


def test_download_checks_content_type_and_declared_size(monkeypatch):
    from src.engine import pdf_worker
    monkeypatch.setattr(pdf_worker, 'public_destination', lambda url: ('example.com','93.184.216.34','/a.pdf'))
    class Response:
        status = 200
        headers = {'Content-Type':'text/html'}
        def getheader(self, name, default=None): return self.headers.get(name, default)
    class Connection:
        def __init__(self,*args,**kwargs): pass
        def request(self,*args,**kwargs): pass
        def getresponse(self): return Response()
        def close(self): pass
    monkeypatch.setattr(pdf_worker.http.client, 'HTTPSConnection', Connection)
    with pytest.raises(PdfFailure, match='content_type_invalid'): pdf_worker.download_pdf('https://example.com/a.pdf')
    Response.headers = {'Content-Type':'application/pdf','Content-Length':'8000001'}
    with pytest.raises(PdfFailure, match='too_large'): pdf_worker.download_pdf('https://example.com/a.pdf')


@pytest.mark.asyncio
async def test_cache_rebuilds_text_from_pages(monkeypatch):
    from src.engine import service
    from src.schemas.scrape import ScrapeRequest
    from datetime import datetime, timezone
    cached = dict(success=True,url='https://example.com/a.pdf',profile='pdf-document',profile_version='v1',final_url='https://example.com/a.pdf',status_code=200,fetched_at=datetime.now(timezone.utc).isoformat(),cache_hit=False,duration_ms=1,data={'pages':[{'page':1,'text':'Cached catalog'}]},text=None)
    monkeypatch.setattr(service,'get_cached',AsyncMock(return_value=cached))
    response = await service.perform_scrape(ScrapeRequest(url='https://example.com/a.pdf',profile='pdf-document',return_text=True),AsyncMock())
    assert response.cache_hit and response.text == 'Cached catalog'


@pytest.mark.asyncio
async def test_worker_uses_module_to_avoid_selectors_shadow(monkeypatch):
    from src.engine import pdf
    process = AsyncMock()
    process.returncode = 0
    process.communicate.return_value = (b'{"state":"extracted","pages":[]}', b'')
    launch = AsyncMock(return_value=process)
    monkeypatch.setattr(pdf.asyncio, 'create_subprocess_exec', launch)
    assert (await pdf.extract_pdf_url('https://example.com/a.pdf'))['state'] == 'extracted'
    assert launch.call_args.args[1:] == ('-m', 'src.engine.pdf_worker')
    assert launch.call_args.kwargs['cwd'] == str(Path(__file__).resolve().parents[1])
