"""Archive an exported WoS journal article and its verified PDF in local Zotero."""
from contextlib import asynccontextmanager
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
import uuid

import httpx
from mcp.server.fastmcp import FastMCP
import pymupdf

from cnki import zotero
from wos_search import close_wos_session, wos_search
from zotero_delivery import archive_selection, reuse_zotero_full_text
from wos_delivery import resolve_full_text


@asynccontextmanager
async def _lifespan(server):
    try:
        yield {}
    finally:
        await close_wos_session()


mcp = FastMCP("wos-local", lifespan=_lifespan)
mcp.tool()(wos_search)
mcp.tool()(archive_selection)
mcp.tool()(reuse_zotero_full_text)
mcp.tool()(resolve_full_text)


@mcp.tool()
async def wos_archive(ris_path: str, pdf_path: str, full_text_url: str,
                      collection_name: str) -> dict:
    """Archive one WoS journal RIS record with a DOI-matched PDF in My Library."""
    fields = {}
    for line in Path(ris_path).read_text(encoding="utf-8-sig").splitlines():
        if match := re.fullmatch(r"([A-Z0-9]{2})  -\s*(.*)", line):
            fields.setdefault(match[1], []).append(match[2].strip())
    if fields.get("TY") != ["JOUR"] or len(fields.get("ER", [])) != 1:
        raise ValueError("Expected exactly one WoS journal article in RIS")
    title, doi, accession = (fields[tag][0] for tag in ("TI", "DO", "AN"))
    if not re.fullmatch(r"WOS:\d+", accession) or not re.fullmatch(r"10\.\d+/\S+", doi):
        raise ValueError("Expected a WoS accession number and DOI")
    pdf = Path(pdf_path)
    with pymupdf.open(pdf) as document:
        first_page = document[0].get_text()
    normalize = lambda value: re.sub(r"\W+", "", value).casefold()
    if doi.casefold() not in first_page.casefold() or normalize(title) not in normalize(first_page):
        raise ValueError("PDF first page does not match the RIS title and DOI")
    source = urlsplit(full_text_url)
    if source.scheme != "https" or not source.hostname:
        raise ValueError("Expected an HTTPS full-text source URL")

    record_url = f"https://www.webofscience.com/wos/woscc/full-record/{accession}"
    session = uuid.uuid4().hex
    item = {
        "id": session,
        "itemType": "journalArticle",
        "title": title,
        "creators": [],
        "DOI": doi,
        "url": record_url,
        "extra": f"Web of Science accession number: {accession}",
    }
    for author in fields.get("AU", []):
        last, _, first = author.partition(",")
        item["creators"].append({"creatorType": "author", "lastName": last.strip(),
                                 "firstName": first.strip()})
    for tag, field in {"T2": "publicationTitle", "PY": "date", "VL": "volume",
                       "IS": "issue", "C7": "pages", "SN": "ISSN", "AB": "abstractNote"}.items():
        if fields.get(tag):
            item[field] = fields[tag][0]

    async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
        base = zotero.ZOTERO_LOCAL_API
        search_url = f"{base}/api/users/0/items/top"

        async def matching_items():
            matches = {}
            for query in (doi, title):
                response = await client.get(search_url, params={"q": query, "qmode": "everything"})
                response.raise_for_status()
                for entry in response.json():
                    data = entry["data"]
                    if (data.get("DOI", "").casefold() == doi.casefold()
                            or normalize(data.get("title", "")) == normalize(title)):
                        matches[entry["key"]] = data
            return matches

        state = await client.post(f"{base}/connector/getSelectedCollection",
                                  headers=zotero._CONN_HEADERS, json={})
        state.raise_for_status()
        if state.json()["libraryID"] != 1:
            raise ValueError("Select My Library in Zotero before archiving")
        existing = await matching_items()
        if not existing:
            await zotero._collection_target(client, collection_name)
            response = await client.post(
                f"{base}/connector/saveItems", headers=zotero._CONN_HEADERS,
                content=json.dumps({"sessionID": session, "items": [item], "uri": record_url}),
            )
            response.raise_for_status()
            await zotero._upload_attachment(client, session, session, str(pdf), title, full_text_url)
        saved = await matching_items()
        if len(saved) != 1:
            raise RuntimeError("Could not locate a unique archived Zotero record")
        key, data = next(iter(saved.items()))
        collection_keys = []
        for collection_key in data["collections"]:
            response = await client.get(f"{base}/api/users/0/collections/{collection_key}")
            response.raise_for_status()
            collection = response.json()["data"]
            if collection["name"] == collection_name.strip() and not collection["parentCollection"]:
                collection_keys.append(collection_key)
        children = await client.get(f"{base}/api/users/0/items/{key}/children")
        children.raise_for_status()
        attachments = [entry["key"] for entry in children.json()
                       if entry["data"].get("contentType") == "application/pdf"
                       and entry["data"].get("url") == full_text_url]
        return {"item_key": key, "collections": collection_keys, "pdf_keys": attachments,
                "already_exists": bool(existing),
                "success": data.get("DOI", "").casefold() == doi.casefold()
                and data.get("url") == record_url and bool(collection_keys) and bool(attachments)}


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Web of Science MCP server")
    parser.add_argument("--http", nargs="?", const=8849, type=int,
                        help="以常驻 HTTP 服务运行（默认端口 8849）")
    parser.add_argument("--port", type=int, default=0, help="常驻服务的端口")
    parser.add_argument("--host", default="127.0.0.1", help="常驻服务的监听地址")
    args = parser.parse_args()
    port = args.port or args.http
    if port:
        from cnki.resident import run_http
        run_http(mcp, "wos-local", port, args.host)
    else:
        mcp.run()
