"""Reconcile a selected bibliography with Zotero My Library through its local API."""
import asyncio
import hashlib
import re
import sys
from pathlib import Path
from typing import Literal
from urllib.parse import urljoin, urlsplit
from urllib.request import url2pathname

import httpx
from pydantic import BaseModel
import pymupdf
from cnki.foreground import activate_zotero
from wos_delivery import pdf_destination, pdf_matches, save_verified_pdf
from zotero_credentials import cached_key, forget_key, remember_key

BASE = "http://127.0.0.1:23119"
LIBRARY = "/api/users/0"
AUTHORIZATION_WAIT = 180
_lock = asyncio.Lock()
_keys: dict[str, str] = {}


class AuthorizationRequired(PermissionError):
    pass


class ArchiveRecord(BaseModel):
    title: str
    authors: list[str]
    year: int | None = None
    source: str
    url: str
    item_type: Literal["journalArticle", "conferencePaper", "thesis", "preprint"]
    doi: str | None = None
    abstract: str | None = None
    volume: str | None = None
    issue: str | None = None
    pages: str | None = None
    file_path: str | None = None
    full_text_url: str | None = None
    full_text_verified: bool = False


def _title(value):
    return re.sub(r"\W", "", value.casefold())


def _doi(value):
    return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", (value or "").strip(), flags=re.I).lower()


def _entry(record, collection):
    source_field = {"journalArticle": "publicationTitle", "conferencePaper": "proceedingsTitle",
                    "thesis": "university", "preprint": "repository"}[record.item_type]
    item = {
        "itemType": record.item_type,
        "title": record.title,
        source_field: record.source,
        "date": str(record.year) if record.year else "",
        "url": record.url,
        "collections": [collection],
        "creators": [],
    }
    for author in record.authors:
        last, comma, first = author.strip().partition(",")
        if last:
            creator = {"lastName": last.strip(), "firstName": first.strip()} if comma and first.strip() else {"name": last}
            item["creators"].append({"creatorType": "author", **creator})
    if record.doi and record.item_type != "thesis":
        item["DOI"] = _doi(record.doi)
    if record.abstract:
        item["abstractNote"] = record.abstract
    if record.item_type == "journalArticle":
        item.update({field: value for field in ("volume", "issue", "pages")
                     if (value := getattr(record, field))})
    return item


class LocalLibrary:
    def __init__(self, client, server_id):
        self.client = client
        self.server_id = server_id
        self.requested_authorization = False
        self.storage = None

    async def read(self, route, **params):
        response = await self.client.get(LIBRARY + route, params=params)
        response.raise_for_status()
        return response.json()

    async def read_all(self, route, page_size=100, **params):
        items = []
        start = 0
        while True:
            batch = await self.read(route, limit=page_size, start=start, **params)
            if not isinstance(batch, list):
                return batch
            items.extend(batch)
            if len(batch) < page_size:
                return items
            start += len(batch)

    async def write(self, method, route, *, require_reusable=False, **options):
        headers = {**options.pop("headers", {}), "Zotero-Server-ID": self.server_id}
        for _ in range(2):
            key = _keys.get(self.server_id)
            if not key and (key := await asyncio.to_thread(cached_key, self.server_id)):
                self.storage = "system_credential_store"
                _keys[self.server_id] = key
            if not key:
                if self.requested_authorization:
                    raise AuthorizationRequired("本次单次授权已用完。后续写入已暂停，未重复弹窗。")
                self.requested_authorization = True
                async def authorize():
                    return await self.client.post("/api/local/authorize",
                                                  headers={"Zotero-Server-ID": self.server_id},
                                                  json={"appName": "Paper Search Plus"},
                                                  timeout=AUTHORIZATION_WAIT)
                try:
                    task = asyncio.create_task(authorize())
                    try:
                        done, _ = await asyncio.wait({task}, timeout=0.3)
                        if not done:
                            await activate_zotero()
                            print(f"Waiting up to {AUTHORIZATION_WAIT}s for Zotero desktop authorization",
                                  file=sys.stderr, flush=True)
                        response = await task
                    finally:
                        if not task.done():
                            task.cancel()
                except (TimeoutError, httpx.TimeoutException) as error:
                    raise AuthorizationRequired("Zotero 授权等待超时，请在桌面端授权后续办") from error
                if response.status_code in (401, 403, 429):
                    raise AuthorizationRequired(f"Zotero 写入授权请求未获批准（HTTP {response.status_code}）")
                response.raise_for_status()
                authorization = response.json()
                key = authorization["key"]
                if authorization.get("remember"):
                    _keys[self.server_id] = key
                    stored = await asyncio.to_thread(remember_key, self.server_id, key)
                    self.storage = "system_credential_store" if stored else "current_process"
                else:
                    self.storage = "single_use"
                    if require_reusable:
                        raise AuthorizationRequired("新集合和其中的条目需要分别写入。Zotero 返回单次授权，已在创建空集合前暂停。")
            response = await self.client.request(method, LIBRARY + route,
                                                 headers={**headers, "Zotero-API-Key": key}, **options)
            if response.status_code != 401:
                response.raise_for_status()
                return response
            _keys.pop(self.server_id, None)
            await asyncio.to_thread(forget_key, self.server_id)
        raise AuthorizationRequired("Zotero 拒绝写入授权")

    async def create(self, route, data, *, require_reusable=False):
        response = await self.write("POST", route, json=[data], require_reusable=require_reusable)
        result = response.json()
        if result.get("failed"):
            raise ValueError(str(result["failed"]))
        return result["successful"]["0"]["key"]

    async def collection(self, name):
        rows = await self.read_all("/collections/top")
        matches = [row["key"] for row in rows if row["data"]["name"] == name]
        if len(matches) > 1:
            raise ValueError("我的文库存在多个同名顶层集合")
        if matches:
            return matches[0]
        key = await self.create("/collections", {"name": name, "parentCollection": False}, require_reusable=True)
        saved = await self.read("/collections/" + key)
        if saved["data"]["name"] != name:
            raise ValueError("创建后的 Zotero 集合名称不匹配")
        return key

    async def match(self, record):
        found = {}
        doi = _doi(record.doi)
        for query in dict.fromkeys(filter(None, (doi, record.title))):
            for row in await self.read("/items/top", q=query, qmode="everything"):
                if row.get("data", {}).get("itemType") in {"note", "attachment", "annotation"}:
                    continue
                found[row["key"]] = row
            exact = [row for row in found.values() if doi and _doi(row["data"].get("DOI")) == doi]
            if exact:
                return exact
        matches = []
        first_author = _title(record.authors[0]) if record.authors else ""
        for row in found.values():
            data = row["data"]
            existing_doi = _doi(data.get("DOI"))
            existing_title = data.get("title") or ""
            if _title(existing_title) != _title(record.title) or (doi and existing_doi and doi != existing_doi):
                continue
            if record.year and str(record.year) not in data.get("date", ""):
                continue
            creators = data.get("creators", [])
            if first_author and creators:
                lead = creators[0]
                last = _title(lead.get("name", lead.get("lastName", "")))
                if last and last not in first_author and first_author not in last:
                    continue
            matches.append(row)
        return matches

    async def existing_pdf(self, attachment, record):
        response = await self.client.get(f"{LIBRARY}/items/{attachment}/file/view/url")
        if response.status_code != 200:
            return None
        url = urlsplit(response.text.strip())
        if url.scheme != "file" or url.netloc not in {"", "localhost"}:
            return None
        try:
            data = Path(url2pathname(url.path)).read_bytes()
            if pdf_matches(data, record.title, _doi(record.doi)):
                return data
        except (OSError, pymupdf.FileDataError, RuntimeError, IndexError):
            return None
        return None

    async def attach(self, key, record):
        if not (record.file_path and record.full_text_verified):
            return None
        path = Path(record.file_path)
        if not path.is_absolute():
            raise ValueError("Expected an absolute verified full-text path")
        content = path.read_bytes()
        if content.startswith(b"%PDF-"):
            if not pdf_matches(content, record.title, _doi(record.doi)):
                raise ValueError("Local PDF title or DOI could not be verified")
            media = "application/pdf"
        elif content.startswith((b"CAJ", b"HN", b"KDH")):
            media = "application/octet-stream"
        else:
            raise ValueError("Unknown full-text format")
        digest = hashlib.md5(content, usedforsecurity=False).hexdigest()
        children = await self.read_all(f"/items/{key}/children")
        stored = [row for row in children if row["data"].get("itemType") == "attachment"]
        for row in stored:
            data = row["data"]
            if media == "application/pdf" and data.get("contentType") == media and data.get("md5"):
                if not await self.existing_pdf(row["key"], record):
                    continue
                # Update only the legacy title copied verbatim from our generated filename.
                old_title = data.get("title") or ""
                if (old_title == path.name and data.get("md5") == digest and data.get("url") == record.full_text_url
                        and re.match(r"^(?:[0-9a-f]{9,12}|WOS-\d+) ", old_title)
                        and (_keys.get(self.server_id) or await asyncio.to_thread(cached_key, self.server_id))):
                    await self.write("PATCH", f"/items/{row['key']}",
                                     headers={"If-Unmodified-Since-Version": str(row["version"])},
                                     json={"title": record.title})
                return row["key"]
            if media != "application/pdf" and data.get("md5") == digest:
                return row["key"]
        source = record.full_text_url or record.url
        pending = next((row["key"] for row in stored if not row["data"].get("md5")
                        and row["data"].get("linkMode") == "imported_url"
                        and row["data"].get("url") == source
                        and row["data"].get("filename") == path.name), None)
        child = pending or await self.create("/items", {
            "itemType": "attachment", "parentItem": key, "linkMode": "imported_url",
            "title": record.title, "filename": path.name, "url": source, "contentType": media,
        })
        route = f"/items/{child}/file"
        precondition = {"If-None-Match": "*"}
        reply = (await self.write("POST", route, headers=precondition, data={
            "md5": digest, "filename": path.name, "filesize": len(content),
            "mtime": path.stat().st_mtime_ns // 1_000_000,
        })).json()
        if not reply.get("exists"):
            upload_url = urljoin(BASE, reply["url"])
            parsed = urlsplit(upload_url)
            if parsed.hostname not in {"localhost", "127.0.0.1", "::1"} or parsed.port != 23119:
                raise ValueError("Zotero returned a nonlocal upload URL")
            upload = await self.client.post(upload_url, content=content, headers={"Content-Type": media})
            upload.raise_for_status()
            await self.write("POST", route, headers=precondition, data={"upload": reply["uploadKey"]})
        saved = await self.read(f"/items/{child}")
        if saved["data"].get("md5") != digest or saved["data"].get("parentItem") != key:
            raise ValueError("Zotero attachment checksum or parent verification failed")
        return child

    async def reconcile(self, record, collection):
        existing = await self.match(record)
        if len(existing) > 1:
            raise ValueError("存在多个可能匹配的 Zotero 条目")
        if not existing:
            key = await self.create("/items", _entry(record, collection))
        else:
            row = existing[0]
            key = row["key"]
            memberships = row["data"].get("collections", [])
            if collection not in memberships:
                await self.write("PATCH", f"/items/{key}",
                                 headers={"If-Unmodified-Since-Version": str(row["version"])},
                                 json={"collections": [*memberships, collection]})
        saved = await self.read(f"/items/{key}")
        if collection not in saved["data"].get("collections", []):
            raise ValueError("Zotero collection membership verification failed")
        result = {"title": record.title, "item_key": key, "already_exists": bool(existing)}
        try:
            result["attachment_key"] = await self.attach(key, record)
        except AuthorizationRequired as error:
            result["authorization_required"] = True
            result["attachment_error"] = str(error)
        except (OSError, httpx.HTTPError, ValueError, PermissionError) as error:
            result["attachment_error"] = str(error)
        return result


async def archive_selection(collection_name: str, records: list[ArchiveRecord]) -> dict:
    """Create/reuse a My Library collection, reconcile items and verify uploaded original files."""
    if not collection_name.strip() or not records or any(not record.title.strip() for record in records):
        raise ValueError("Collection and titles must be nonempty")
    async with _lock, httpx.AsyncClient(base_url=BASE, trust_env=False, timeout=90,
                                         headers={"Zotero-Allowed-Request": "1"}) as client:
        try:
            probe = await client.get(LIBRARY + "/collections/top", params={"limit": 1}, timeout=3)
        except (httpx.ConnectError, httpx.TimeoutException):
            return {"status": "zotero_unavailable", "records": []}
        if probe.status_code in (401, 403, 404):
            return {"status": "local_api_unavailable", "records": []}
        probe.raise_for_status()
        server_id = probe.headers.get("Zotero-Server-ID")
        if not server_id:
            return {"status": "local_write_api_unavailable", "records": []}
        library = LocalLibrary(client, server_id)
        try:
            collection = await library.collection(collection_name.strip())
        except AuthorizationRequired as error:
            return {"status": "zotero_authorization_required", "message": str(error),
                    "authorization_storage": library.storage, "archived_count": 0,
                    "attachment_count": 0, "records": []}
        # A single approved write can add a batch of missing titles to an existing collection.
        # Reconcile below reads each item back, including partial successes.
        if len(records) > 1:
            new = {}
            for record in records:
                if not await library.match(record):
                    identity = _doi(record.doi) or (_title(record.title), record.year)
                    new.setdefault(identity, _entry(record, collection))
            entries = list(new.values())
            for offset in range(0, len(entries), 50):
                try:
                    await library.write("POST", "/items", json=entries[offset:offset + 50])
                except (AuthorizationRequired, httpx.HTTPError):
                    break
        results = []
        for record in records:
            try:
                result = await library.reconcile(record, collection)
            except AuthorizationRequired as error:
                results.append({"title": record.title, "error": str(error), "authorization_required": True})
                continue
            except (httpx.HTTPError, ValueError) as error:
                result = {"title": record.title, "error": str(error)}
            results.append(result)
    return {
        "status": "zotero_authorization_required" if any(row.get("authorization_required") for row in results)
        else "ok" if all(row.get("item_key") and not row.get("attachment_error") for row in results)
        else "partial",
        "authorization_storage": library.storage,
        "collection_key": collection,
        "collection_url": f"zotero://select/library/collections/{collection}",
        "archived_count": sum(bool(row.get("item_key")) for row in results),
        "attachment_count": sum(bool(row.get("attachment_key")) for row in results),
        "records": results,
    }



async def reuse_zotero_full_text(record: ArchiveRecord, output_path: str | None = None,
                                 output_dir: str | None = None) -> dict:
    """Copy a matching PDF from Zotero. Use output_dir for a title-based filename."""
    target = pdf_destination(record.title, _doi(record.doi), output_path, output_dir)
    if target.is_file():
        try:
            if pdf_matches(target.read_bytes(), record.title, _doi(record.doi)):
                return {"full_text_status": "verified", "pdf_path": str(target), "reused": True}
        except (pymupdf.FileDataError, RuntimeError, IndexError):
            pass
        return {"full_text_status": "existing_file_mismatch"}
    async with httpx.AsyncClient(base_url=BASE, trust_env=False, timeout=10,
                                 headers={"Zotero-Allowed-Request": "1"}) as client:
        library = LocalLibrary(client, "")
        try:
            matches = await library.match(record)
            if len(matches) != 1:
                return {"full_text_status": "zotero_record_not_unique_or_missing"}
            children = await library.read_all(f"/items/{matches[0]['key']}/children")
            for row in children:
                item = row["data"]
                if item.get("contentType") != "application/pdf":
                    continue
                data = await library.existing_pdf(row["key"], record)
                if data and save_verified_pdf(data, record.title, _doi(record.doi), target):
                    return {"full_text_status": "verified", "pdf_path": str(target),
                            "full_text_url": item.get("url") or record.url,
                            "reused": True, "attachment_key": row["key"]}
        except httpx.HTTPError:
            return {"full_text_status": "zotero_lookup_unavailable"}
    return {"full_text_status": "zotero_pdf_unavailable"}
