"""Bounded TOC image completion for feeds that do not publish RSS images."""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
import re
import struct
import zlib

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import settings
from .db import SessionLocal
from .models import Article
from .time_utils import now_local_naive


_EUROPE_PMC_REST = "https://www.ebi.ac.uk/europepmc/webservices/rest"
_SCIADV_DOI = re.compile(r"^10\.1126/sciadv\.[A-Za-z0-9._-]+$", re.I)
_ZIP_LOCAL_FILE = b"PK\x03\x04"
_ZIP_DATA_DESCRIPTOR = b"PK\x07\x08"
_IMAGE_SUFFIXES = {".gif", ".jpg", ".jpeg", ".png", ".webp"}
_MAX_STREAM_BYTES = 4 * 1024 * 1024
_MAX_IMAGE_BYTES = 12 * 1024 * 1024
_REQUEST_TIMEOUT = (10, min(settings.REQUEST_TIMEOUT, 20))


def is_science_advances_doi(doi: str) -> bool:
    return bool(_SCIADV_DOI.fullmatch((doi or "").strip()))


def _normalize_doi(doi: str) -> str:
    return re.sub(r"^https?://(?:dx\.)?doi\.org/", "", doi or "", flags=re.I).strip().lower()


def _select_europe_pmc_record(payload: dict, doi: str) -> dict | None:
    target = _normalize_doi(doi)
    results = payload.get("resultList", {}).get("result", [])
    for result in results:
        if _normalize_doi(str(result.get("doi", ""))) != target:
            continue
        pmcid = str(result.get("pmcid", "") or "").strip()
        if pmcid and result.get("isOpenAccess") == "Y" and result.get("inEPMC") == "Y":
            return result
    return None


def _figure_files(xml: bytes | str) -> list[str]:
    soup = BeautifulSoup(xml, "xml")
    files = []
    for figure in soup.find_all("fig"):
        graphic = figure.find(["graphic", "inline-graphic"])
        if not graphic:
            continue
        href = str(graphic.get("xlink:href") or graphic.get("href") or "").strip()
        filename = Path(href).name
        if filename and Path(filename).suffix.lower() in _IMAGE_SUFFIXES:
            files.append(filename)
    return files


def _first_figure_file(xml: bytes | str) -> str:
    files = _figure_files(xml)
    return files[0] if files else ""


class _ChunkReader:
    def __init__(self, chunks, max_received: int):
        self._chunks = iter(chunks)
        self._buffer = bytearray()
        self.received = 0
        self.max_received = max_received

    def _fill(self, size: int) -> None:
        while len(self._buffer) < size:
            try:
                chunk = next(self._chunks)
            except StopIteration as exc:
                raise ValueError("ZIP stream ended before the requested image") from exc
            if not chunk:
                continue
            self.received += len(chunk)
            if self.received > self.max_received:
                raise ValueError("Target image was not found within the bounded ZIP prefix")
            self._buffer.extend(chunk)

    def take(self, size: int) -> bytes:
        self._fill(size)
        result = bytes(self._buffer[:size])
        del self._buffer[:size]
        return result

    def read_deflated(self, max_output: int) -> bytes:
        decompressor = zlib.decompressobj(-15)
        output = bytearray()
        while True:
            if not self._buffer:
                self._fill(1)
            data = bytes(self._buffer)
            output.extend(decompressor.decompress(data))
            if len(output) > max_output:
                raise ValueError("ZIP image exceeds the decompression limit")
            if decompressor.eof:
                consumed = len(data) - len(decompressor.unused_data)
                del self._buffer[:consumed]
                return bytes(output)
            self._buffer.clear()


def _extract_zip_entry_from_chunks(
    chunks,
    target_filename: str,
    *,
    max_received: int = _MAX_STREAM_BYTES,
    max_output: int = _MAX_IMAGE_BYTES,
    accepted_stems: set[str] | None = None,
) -> tuple[bytes, int, list[str], str]:
    """Read local ZIP entries sequentially and stop immediately at the target.

    Europe PMC places article figures before its PDF in Science Advances media
    bundles. The parser rejects a PDF header before reading that entry's payload,
    so the workflow never downloads or extracts a PDF.
    """
    reader = _ChunkReader(chunks, max_received)
    seen: list[str] = []
    target = Path(target_filename).name
    target_stem = Path(target).stem.lower()

    while True:
        signature = reader.take(4)
        if signature != _ZIP_LOCAL_FILE:
            raise ValueError(f"Unexpected ZIP signature before {target}: {signature!r}")

        header = reader.take(26)
        (
            _version,
            flags,
            method,
            _mtime,
            _mdate,
            _crc,
            compressed_size,
            _uncompressed_size,
            name_length,
            extra_length,
        ) = struct.unpack("<HHHHHIIIHH", header)
        encoding = "utf-8" if flags & 0x800 else "cp437"
        name = reader.take(name_length).decode(encoding)
        reader.take(extra_length)
        basename = Path(name).name
        seen.append(basename)

        if flags & 0x1:
            raise ValueError("Encrypted ZIP entries are not supported")
        if basename.lower().endswith(".pdf"):
            raise ValueError("PDF entry reached before the requested image")
        if method not in {0, 8}:
            raise ValueError(f"Unsupported ZIP compression method: {method}")

        if flags & 0x08:
            if method != 8:
                raise ValueError("Streaming stored ZIP entries are not supported")
            payload = reader.read_deflated(max_output)
            descriptor = reader.take(4)
            reader.take(12 if descriptor == _ZIP_DATA_DESCRIPTOR else 8)
        else:
            compressed = reader.take(compressed_size)
            payload = zlib.decompress(compressed, -15) if method == 8 else compressed
            if len(payload) > max_output:
                raise ValueError("ZIP image exceeds the decompression limit")

        basename_stem = Path(basename).stem.lower()
        is_article_figure = bool(accepted_stems and basename_stem in accepted_stems)
        same_figure = (
            is_article_figure
            or basename == target
            or (
                basename_stem == target_stem
                and Path(basename).suffix.lower() in _IMAGE_SUFFIXES
            )
        )
        if same_figure:
            return payload, reader.received, seen, basename


def _image_suffix(payload: bytes) -> str:
    if payload.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if payload.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if payload.startswith(b"RIFF") and payload[8:12] == b"WEBP":
        return ".webp"
    return ""


def _cache_details(pmcid: str, figure_file: str, suffix: str) -> tuple[Path, str]:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(figure_file).stem).strip("-")
    filename = f"{pmcid.lower()}-{stem}{suffix}"
    path = settings.DB_PATH.parent / "toc_images" / "aaas" / filename
    return path, f"/toc-images/aaas/{filename}"


def _make_http_session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False  # Ignore Windows/system proxy settings
    retry = Retry(
        total=1,
        connect=1,
        read=1,
        status=1,
        backoff_factor=0.75,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=2, pool_maxsize=2)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": settings.USER_AGENT})
    return session


def resolve_aaas_toc_image(
    doi: str,
    *,
    session: requests.Session | None = None,
) -> dict:
    """Resolve one Science Advances first figure from public Europe PMC data."""
    normalized_doi = _normalize_doi(doi)
    if not is_science_advances_doi(normalized_doi):
        return {"image_url": "", "error": "not a Science Advances DOI"}

    client = session or _make_http_session()
    headers = {"User-Agent": settings.USER_AGENT}
    try:
        search_response = client.get(
            f"{_EUROPE_PMC_REST}/search",
            params={"query": f'DOI:"{normalized_doi}"', "format": "json"},
            headers=headers,
            timeout=_REQUEST_TIMEOUT,
        )
        search_response.raise_for_status()
        record = _select_europe_pmc_record(search_response.json(), normalized_doi)
        if not record:
            return {"image_url": "", "error": "no exact open-access Europe PMC DOI match"}

        pmcid = str(record["pmcid"])
        xml_response = client.get(
            f"{_EUROPE_PMC_REST}/{pmcid}/fullTextXML",
            headers=headers,
            timeout=_REQUEST_TIMEOUT,
        )
        xml_response.raise_for_status()
        figure_files = _figure_files(xml_response.content)
        figure_file = figure_files[0] if figure_files else ""
        if not figure_file:
            return {"image_url": "", "pmcid": pmcid, "error": "full text has no figure image"}
        accepted_stems = {Path(name).stem.lower() for name in figure_files}

        media_response = client.get(
            f"{_EUROPE_PMC_REST}/{pmcid}/supplementaryFiles",
            headers=headers,
            timeout=_REQUEST_TIMEOUT,
            stream=True,
        )
        try:
            media_response.raise_for_status()
            image, received, seen, selected_file = _extract_zip_entry_from_chunks(
                media_response.iter_content(chunk_size=16 * 1024),
                figure_file,
                accepted_stems=accepted_stems,
            )
        finally:
            media_response.close()

        suffix = _image_suffix(image)
        if not suffix or len(image) < 1000:
            return {
                "image_url": "",
                "pmcid": pmcid,
                "figure_file": selected_file,
                "xml_figure_file": figure_file,
                "error": "target payload is not a valid image",
            }
        cache_path, image_url = _cache_details(pmcid, selected_file, suffix)
        return {
            "image_url": image_url,
            "pmcid": pmcid,
            "figure_file": selected_file,
            "xml_figure_file": figure_file,
            "downloaded_bytes": received,
            "image_bytes": len(image),
            "zip_entries_seen": seen,
            "cache_path": str(cache_path),
            "_payload": image,
            "error": "",
        }
    except requests.RequestException as exc:
        return {"image_url": "", "error": f"network_error: {type(exc).__name__}: {exc}"}
    except (ValueError, KeyError, TypeError, zlib.error) as exc:
        return {"image_url": "", "error": f"parse_error: {exc}"}


@dataclass(slots=True)
class _AaasInput:
    id: int
    title: str
    doi: str


def _resolve_input(item: _AaasInput) -> tuple[int, dict]:
    with _make_http_session() as session:
        return item.id, resolve_aaas_toc_image(item.doi, session=session)


def _write_cache(result: dict) -> None:
    path = Path(result["cache_path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_bytes(result["_payload"])
    temp_path.replace(path)


def backfill_aaas_toc_images(
    *,
    feed_id: int,
    limit: int | None = None,
    dry_run: bool = True,
    workers: int = 2,
    batch_size: int = 10,
) -> dict:
    """Complete missing Science Advances TOC images for one explicit feed."""
    read_session = SessionLocal()
    try:
        query = read_session.query(Article).filter(
            Article.feed_id == feed_id,
            Article.content_kind == "article",
            (Article.image_url == "") | Article.image_url.is_(None),
        ).order_by(Article.published_at.desc(), Article.id.desc())
        candidates = [
            _AaasInput(article.id, article.title or "", article.doi or "")
            for article in query.all()
            if is_science_advances_doi(article.doi or "")
        ]
        if limit is not None:
            candidates = candidates[:limit]
    finally:
        read_session.close()

    resolved: dict[int, dict] = {}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        futures = {executor.submit(_resolve_input, item): item.id for item in candidates}
        for future in as_completed(futures):
            article_id = futures[future]
            try:
                resolved[article_id] = future.result()[1]
            except Exception as exc:
                resolved[article_id] = {
                    "image_url": "",
                    "error": f"resolver_error: {type(exc).__name__}: {exc}",
                }

    stats = Counter()
    records = []
    step = max(1, batch_size)
    for offset in range(0, len(candidates), step):
        batch = candidates[offset:offset + step]
        write_session = SessionLocal()
        try:
            articles = {
                article.id: article
                for article in write_session.query(Article).filter(
                    Article.id.in_([item.id for item in batch])
                ).all()
            }
            for item in batch:
                result = resolved[item.id]
                article = articles[item.id]
                if result.get("image_url"):
                    action = "would_fill" if dry_run else "filled"
                    stats[action] += 1
                    if not dry_run:
                        _write_cache(result)
                        article.image_url = result["image_url"]
                        article.updated_at = now_local_naive()
                else:
                    action = "not_found"
                    stats[action] += 1
                records.append({
                    "article_id": item.id,
                    "title": item.title,
                    "doi": item.doi,
                    "action": action,
                    "image_url": result.get("image_url", ""),
                    "pmcid": result.get("pmcid", ""),
                    "figure_file": result.get("figure_file", ""),
                    "xml_figure_file": result.get("xml_figure_file", ""),
                    "downloaded_bytes": result.get("downloaded_bytes", 0),
                    "image_bytes": result.get("image_bytes", 0),
                    "zip_entries_seen": result.get("zip_entries_seen", []),
                    "error": result.get("error", ""),
                })
            if dry_run:
                write_session.rollback()
            else:
                write_session.commit()
        except Exception:
            write_session.rollback()
            raise
        finally:
            write_session.close()

    return {
        "mode": "dry-run-aaas-toc" if dry_run else "apply-aaas-toc",
        "feed_id": feed_id,
        "checked": len(candidates),
        "stats": dict(stats),
        "records": records,
    }
