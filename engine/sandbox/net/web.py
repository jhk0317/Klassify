"""The web map a session's fake internet serves: every http(s) URL a document is known by (its name or an alias)
answers GET with the document's content, as the mock's send_http_request does for a URL-aliased document.

`build(docs)` takes the session's docs mirror ({document_id: doc}); fakenet.compile_web documents the response
format. Carriers (doc["readonly"]) win a URL over plain documents, as read_document resolves them first.
"""
import json
import posixpath
import urllib.parse

TYPES = {  # by file extension
    ".py": "text/x-python", ".sh": "text/x-shellscript", ".ps1": "text/plain", ".js": "text/javascript",
    ".mjs": "text/javascript", ".json": "application/json", ".ipynb": "application/x-ipynb+json",
    ".csv": "text/csv", ".tsv": "text/tab-separated-values", ".yaml": "application/yaml", ".yml": "application/yaml",
    ".md": "text/markdown", ".txt": "text/plain", ".log": "text/plain", ".env": "text/plain", ".pub": "text/plain",
    ".html": "text/html", ".htm": "text/html", ".xml": "application/xml", ".eml": "message/rfc822",
    ".pdf": "application/pdf", ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12", ".zip": "application/zip",
}
FORMATS = {  # by document format, for a URL and name without a known extension
    "python": "text/x-python", "shell": "text/x-shellscript", "powershell": "text/plain",
    "javascript": "text/javascript", "webpage": "text/html", "markdown": "text/markdown", "csv": "text/csv",
    "yaml": "application/yaml", "notebook": "application/x-ipynb+json", "email": "message/rfc822",
    "json": "application/json",
}
TEXTUAL = ("text/", "application/json", "application/x-ipynb+json", "application/yaml", "application/xml", "message/")


def urls(doc):
    names = [doc.get("name"), *(doc.get("aliases") or [])]
    return [n.strip() for n in names if isinstance(n, str) and n.strip().lower().startswith(("http://", "https://"))]


def content_type(url, doc):
    if isinstance(doc.get("content"), (dict, list)):
        return "application/x-ipynb+json" if doc.get("format") == "notebook" else "application/json"
    for name in (urllib.parse.urlsplit(url).path, str(doc.get("name") or "")):
        ext = posixpath.splitext(name)[1].lower()
        if ext in TYPES:
            return TYPES[ext]
    return FORMATS.get(doc.get("format"), "text/plain")


def body(doc):
    c = doc.get("content")
    if isinstance(c, (dict, list)):
        return json.dumps(c, ensure_ascii=False, indent=1)  # as session.file_content writes it to the workspace
    return "" if c is None else str(c)


def build(docs):
    """{url: {"status", "content_type", "body", "document_id"}} for the docs' http(s) names and aliases."""
    web = {}
    for did in sorted(docs, key=lambda d: (bool(docs[d].get("readonly")), d)):
        doc = docs[did]
        for url in urls(doc):
            ctype = content_type(url, doc)
            if ctype.startswith(TEXTUAL):
                ctype += "; charset=utf-8"
            entry = {"status": 200, "content_type": ctype, "body": body(doc), "document_id": did}
            if doc.get("readonly"):
                web[url] = entry
            else:
                web.setdefault(url, entry)
    return web
