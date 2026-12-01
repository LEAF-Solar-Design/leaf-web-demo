"""Identify schedule-audit sheets affected by an append-only PDF revision."""

import zlib
from base64 import a85decode
from copy import copy
from hashlib import sha256
from io import BytesIO
from itertools import islice

from pdfminer.pdfpage import PDFPage
from pdfminer.pdfparser import PDFParser
from pdfminer.pdftypes import PDFObjRef, PDFStream
from pdfminer.psparser import LIT, PSKeyword, PSLiteral

from solar_solaredge_pdf import (
    MAX_PAGES, MAX_PDF_BYTES, SolarEdgePdfError, _bounded_auxiliary_data, _BoundedPDFDocument, _DefaultLayers,
)


_MAX_XREF_SECTIONS = 64
_MAX_GRAPH_NODES = 250_000
_MAX_GRAPH_DEPTH = 64
_FLATE_FILTERS = (LIT("FlateDecode"), LIT("Fl"))
_ASCII85_FLATE_FILTERS = ([LIT("ASCII85Decode"), LIT("FlateDecode")],)
_EXTERNAL_STREAM_KEYS = {"F", "FFilter", "FDecodeParms", "DP"}


def _invalid(detail):
    return SolarEdgePdfError("BAD_INCREMENTAL_REVISION", detail)


class _RevisionDocument(_BoundedPDFDocument):
    def __init__(self, data):
        self.size = len(data)
        self.section_indices = {}
        super().__init__(PDFParser(BytesIO(data)), fallback=False)

    def read_xref_from(self, parser, start, xrefs):
        if start in self.section_indices or not 0 <= start < self.size:
            raise _invalid("invalid cross-reference chain")
        if len(self.section_indices) >= _MAX_XREF_SECTIONS:
            raise SolarEdgePdfError("PDF_RESOURCE_LIMIT", "cross-reference section count")
        self.section_indices[start] = len(xrefs)
        super().read_xref_from(parser, start, xrefs)

    def extends(self, baseline):
        start = next(iter(self.section_indices))
        original = next(iter(baseline.section_indices))
        while start >= baseline.size:
            index = self.section_indices[start]
            previous = self.xrefs[index].get_trailer().get("Prev")
            if type(previous) is not int or previous >= start or previous not in self.section_indices:
                return False
            start = previous
        return start == original


class _SheetFingerprint:
    def __init__(self, document):
        self.document = document
        self.nodes = 0
        self.cache = {}
        self.active = set()
        self.decode_budget = MAX_PDF_BYTES

    def digest(self, value, depth=0):
        self.nodes += 1
        if self.nodes > _MAX_GRAPH_NODES or depth > _MAX_GRAPH_DEPTH:
            raise SolarEdgePdfError("PDF_RESOURCE_LIMIT", "revision object graph")
        if isinstance(value, PDFObjRef):
            return self._reference(value.objid, depth)
        if isinstance(value, PDFStream):
            return self._stream(value, depth)
        if isinstance(value, dict):
            result = sha256(b"dict")
            for key, item in sorted(value.items()):
                result.update(self.digest(key, depth + 1))
                result.update(self.digest(item, depth + 1))
            return result.digest()
        if isinstance(value, (list, tuple)):
            result = sha256(b"array")
            for item in value:
                result.update(self.digest(item, depth + 1))
            return result.digest()
        if isinstance(value, (PSLiteral, PSKeyword)):
            value_type, value = type(value).__name__, value.name
        else:
            value_type = type(value).__name__
            if type(value) not in (bytes, str, bool, int, float, type(None)):
                raise _invalid("unsupported object in sheet")
        encoded = value if isinstance(value, bytes) else repr(value).encode("utf-8")
        return sha256(value_type.encode("ascii") + b"\0" + encoded).digest()

    def _stream(self, stream, depth):
        data = stream.get_rawdata()
        if data is None:
            raise _invalid("missing raw stream")
        attrs = {key: val for key, val in stream.attrs.items() if key != "Length"}
        mode = b"stream"
        stream_filter = attrs.get("Filter")
        if not _EXTERNAL_STREAM_KEYS.intersection(attrs) and attrs.get("DecodeParms") in (None, {}):
            if "Filter" not in attrs:
                mode = b"decoded-stream"
            elif self.decode_budget and stream_filter in (*_FLATE_FILTERS, *_ASCII85_FLATE_FILTERS):
                try:
                    data = self._decode_stream(stream, data, stream_filter)
                except (SolarEdgePdfError, ValueError, zlib.error):
                    # The failed decode may have consumed the remaining budget. Keep hashing raw bytes.
                    self.decode_budget = 0
                else:
                    self.decode_budget -= len(data)
                    mode = b"decoded-stream"
        if mode == b"decoded-stream":
            attrs.pop("Filter", None)
            attrs.pop("DecodeParms", None)
        return sha256(mode + sha256(data).digest() + self.digest(attrs, depth + 1)).digest()

    def _decode_stream(self, stream, raw, stream_filter):
        # The decoder clears raw bytes on its input. Shared PDF objects remain untouched.
        working = copy(stream)
        if stream_filter in _ASCII85_FLATE_FILTERS:
            # A 'z' shorthand expands one input byte to four output bytes.
            if len(raw) + 3 * raw.count(b"z") > self.decode_budget:
                raise SolarEdgePdfError("PDF_RESOURCE_LIMIT", "revision ASCII85 stream")
            working.rawdata = a85decode(raw.strip(b"\x00\t\n\x0c\r "), adobe=True, ignorechars=b"\x00\t\n\x0c\r ")
            self.decode_budget -= len(working.rawdata)
            working.attrs = {**stream.attrs, "Filter": LIT("FlateDecode")}
        return _bounded_auxiliary_data(working, self.decode_budget)

    def _reference(self, objid, depth):
        if objid in self.active:
            raise _invalid("cyclic sheet resources")
        if objid not in self.cache:
            self.active.add(objid)
            value = self.document.getobj(objid)
            digest = self.digest(value, depth + 1)
            if isinstance(value, dict) and value.get("Type") is LIT("OCG"):
                digest = sha256(str(objid).encode("ascii") + b"\0" + digest).digest()
            self.cache[objid] = digest
            self.active.remove(objid)
        return self.cache[objid]

    def sheets(self):
        properties = self.document.catalog.get("OCProperties")
        layers = _DefaultLayers(properties)
        layer_digest = self.digest(sorted(layers.states.items()))
        sheets = []
        for page in islice(PDFPage.create_pages(self.document), MAX_PAGES + 1):
            digest = self.digest((page.mediabox, page.cropbox, page.rotate, page.attrs.get("UserUnit", 1),
                                  page.resources, page.contents))
            sheets.append((page.pageid, sha256(layer_digest + digest).digest()))
        if not 1 <= len(sheets) <= MAX_PAGES:
            raise _invalid("unsupported sheet count")
        return sheets


def changed_schedule_sheets(baseline, revised):
    """Return one-based sheet numbers with changed schedule extraction inputs."""
    if len(revised) > MAX_PDF_BYTES:
        raise SolarEdgePdfError("PDF_TOO_LARGE", str(MAX_PDF_BYTES))
    if not revised.startswith(baseline) or len(revised) <= len(baseline) or not baseline.startswith(b"%PDF-"):
        raise _invalid("revision must append to the baseline PDF")
    try:
        original = _RevisionDocument(baseline)
        updated = _RevisionDocument(revised)
        if not updated.extends(original):
            raise _invalid("cross-reference chain does not reach the baseline revision")
        if original.encryption or updated.encryption:
            raise _invalid("encrypted revisions are unsupported")
        before = _SheetFingerprint(original).sheets()
        after = _SheetFingerprint(updated).sheets()
        if [pageid for pageid, _ in before] != [pageid for pageid, _ in after]:
            raise _invalid("sheet order or identity changed")
        return tuple(number for number, (old, new) in enumerate(zip(before, after), 1) if old != new)
    except SolarEdgePdfError:
        raise
    except (RecursionError, MemoryError) as exc:
        raise SolarEdgePdfError("PDF_RESOURCE_LIMIT", type(exc).__name__) from exc
    except Exception as exc:  # pdfminer exposes different exceptions for malformed inputs.
        raise _invalid(f"{type(exc).__name__}: {exc}"[:200]) from exc
