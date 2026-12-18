"""Document parsing (`core/architecture.md` §3, `IMPLEMENTATION_PLAN.md` Stage D).

Docling is the primary parser for rich formats (``.pdf/.docx/.xlsx/.pptx/.html/.epub``). Plain-text
formats (``.txt/.md``) are decoded directly - this keeps the pipeline importable and unit-testable
without the heavy Docling dependency, and avoids spinning up Docling for trivial text files.

``DocumentParser.parse`` dispatches on the file extension and returns a :class:`ParsedDocument`
(the extracted text plus structural metadata). Docling itself is imported lazily, only when a rich
format is encountered.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from io import BytesIO
from typing import Any

# Formats handled natively (decoded as UTF-8 text, no Docling needed).
PLAIN_TEXT_EXTENSIONS = frozenset({".txt", ".md", ".markdown"})

# Rich formats delegated to Docling.
DOCLING_EXTENSIONS = frozenset({".pdf", ".docx", ".xlsx", ".pptx", ".html", ".htm", ".epub"})

SUPPORTED_EXTENSIONS = PLAIN_TEXT_EXTENSIONS | DOCLING_EXTENSIONS

# A single PDF page larger than this is very likely to OOM the Docling rasterizer: Docling renders
# each page to an image for layout analysis, and PIL's decompression-bomb guard (~89.5M pixels)
# rejects oversized rasters. e.g. a 1920x21420pt "catalog" page is ~164M pixels at 2x scale.
MAX_PDF_PAGE_POINTS = 20_000.0  # longest side, in PDF points (1/72 inch)
MAX_PDF_PAGE_PIXELS = 60_000_000  # width*height at 72dpi (a proxy for the raster memory)

# A "digital" PDF already carries a text layer: extracting it with pypdf takes milliseconds,
# while Docling would rasterize + OCR every page for minutes. Below this density (characters per
# page) the text layer is considered unusable (a scan) and Docling is used instead.
PDF_TEXT_LAYER_MIN_CHARS_PER_PAGE = 200

# Docling tuning: OCR and table structure are the two slowest stages (EasyOCR + TableFormer on
# CPU); they stay off unless explicitly enabled via the environment.
DOCLING_IMAGES_SCALE = 1.0  # Docling's default 2.0 rasterizes 4x more pixels per page

# Oversized pages (long "banner" price lists, posters, CAD exports) are sliced into A4-sized tiles
# before Docling sees them, so the document is indexed instead of rejected.
PDF_TILE_POINTS = 842.0  # A4 long side in points
PDF_TILE_OVERLAP_POINTS = 24.0  # tiles overlap slightly so a row of text is never cut in half
MAX_PDF_SPLIT_TILES = 600  # a sanity cap: beyond this the document is not worth indexing


def _env_flag(name: str, *, default: bool = False) -> bool:
    import os

    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


class PageTooLargeError(ValueError):
    """Raised when a PDF page is too large for the rasterization-based Docling parser."""


def _pdf_page_dimensions(data: bytes) -> list[tuple[float, float]]:
    """Returns ``(width, height)`` in PDF points for each page (``[]`` if the PDF can't be read)."""
    try:
        from pypdf import PdfReader
    except ImportError:  # pragma: no cover - exercised only without the ingestion extra
        return []
    try:
        reader = PdfReader(BytesIO(data))
    except Exception:
        return []
    dims: list[tuple[float, float]] = []
    for page in reader.pages:
        try:
            box = page.mediabox
            dims.append((float(box.width), float(box.height)))
        except Exception:
            dims.append((0.0, 0.0))
    return dims


def _page_too_large(width: float, height: float) -> bool:
    return max(width, height) > MAX_PDF_PAGE_POINTS or bool(
        width and height and width * height > MAX_PDF_PAGE_PIXELS
    )


def _tile_bounds(origin: float, size: float) -> list[tuple[float, float]]:
    """Splits ``[origin, origin + size)`` into overlapping tiles of at most ``PDF_TILE_POINTS``."""
    if size <= PDF_TILE_POINTS:
        return [(origin, origin + size)]
    import math

    count = math.ceil(size / PDF_TILE_POINTS)
    step = size / count
    bounds: list[tuple[float, float]] = []
    for index in range(count):
        low = origin + index * step
        high = low + step
        bounds.append(
            (
                max(origin, low - PDF_TILE_OVERLAP_POINTS),
                min(origin + size, high + PDF_TILE_OVERLAP_POINTS),
            )
        )
    return bounds


_Matrix = tuple[float, float, float, float, float, float]
_IDENTITY: _Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _multiply(m: _Matrix, n: _Matrix) -> _Matrix:
    a, b, c, d, e, f = m
    a2, b2, c2, d2, e2, f2 = n
    return (
        a * a2 + b * c2,
        a * b2 + b * d2,
        c * a2 + d * c2,
        c * b2 + d * d2,
        e * a2 + f * c2 + e2,
        e * b2 + f * d2 + f2,
    )


def _apply(m: _Matrix, x: float, y: float) -> tuple[float, float]:
    a, b, c, d, e, f = m
    return (a * x + c * y + e, b * x + d * y + f)


def _clip_text_to_box(
    source: Any, tile: Any, writer: Any, box: tuple[float, float, float, float]
) -> None:
    """Gives ``tile`` a copy of ``source``'s content stream without text blocks outside ``box``.

    A tiled page keeps the *whole* content stream of the original page - only the media box is
    narrowed - so a text extractor (which ignores the box) would report the full page text for
    every tile and multiply the indexed text by the number of tiles. Walking the content stream and
    removing ``BT ... ET`` blocks positioned outside the tile keeps the text layer tile-local.
    Images and vector art are left untouched: the media box clips them at render time.
    """
    from pypdf.generic import ContentStream, NameObject

    x0, y0, x1, y1 = box
    contents = source.get_contents()
    if contents is None:
        return
    stream = ContentStream(contents, source.indirect_reference.pdf)
    current: _Matrix = _IDENTITY
    saved: list[_Matrix] = []
    kept: list[tuple[list[Any], Any]] = []
    block: list[tuple[list[Any], Any]] | None = None
    block_visible = False
    text_matrix: _Matrix = _IDENTITY
    for operands, operator in stream.operations:
        op = operator.decode("latin-1") if isinstance(operator, bytes) else str(operator)
        if op == "BT":
            block, block_visible, text_matrix = [], False, _IDENTITY
        if block is not None:
            if op in {"Tm", "Td", "TD"}:
                values = [float(value) for value in operands]
                update = (
                    (values[0], values[1], values[2], values[3], values[4], values[5])
                    if op == "Tm"
                    else _multiply((1.0, 0.0, 0.0, 1.0, values[0], values[1]), text_matrix)
                )
                text_matrix = update
                px, py = _apply(_multiply(text_matrix, current), 0.0, 0.0)
                if x0 <= px <= x1 and y0 <= py <= y1:
                    block_visible = True
            block.append((operands, operator))
            if op == "ET":
                if block_visible:
                    kept.extend(block)
                block = None
            continue
        if op == "q":
            saved.append(current)
        elif op == "Q" and saved:
            current = saved.pop()
        elif op == "cm":
            values = [float(value) for value in operands]
            current = _multiply(
                (values[0], values[1], values[2], values[3], values[4], values[5]), current
            )
        kept.append((operands, operator))
    if block is not None:  # unbalanced BT: keep the stream as-is
        return
    stream.operations = kept
    # NOTE: not ``replace_contents`` - the cloned tiles share one indirect content object, so
    # replacing it would strip the text of every other tile as well. Each tile gets its own object.
    tile[NameObject("/Contents")] = writer._add_object(stream)


def split_large_pdf_pages(data: bytes) -> bytes | None:
    """Rewrites a PDF so that no page exceeds the rasterizer limits, tiling oversized pages.

    Each oversized page is cut into a grid of A4-sized tiles (top-to-bottom, left-to-right, i.e.
    reading order) by narrowing the media/crop box; the text layer survives because the content
    stream is reused, with the text blocks outside the tile removed (see :func:`_clip_text_to_box`)
    so the same text is not indexed once per tile. Returns ``None`` when the PDF cannot be
    rewritten (``pypdf`` missing or a broken file); raises :class:`PageTooLargeError` when the page
    count would explode.
    """
    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError:  # pragma: no cover - exercised only without the ingestion extra
        return None
    try:
        reader = PdfReader(BytesIO(data))
        writer = PdfWriter()
        tiles = 0
        for page in reader.pages:
            box = page.mediabox
            left, bottom = float(box.left), float(box.bottom)
            width, height = float(box.width), float(box.height)
            columns = _tile_bounds(left, width)
            rows = _tile_bounds(bottom, height)
            tiles += len(columns) * len(rows)
            if tiles > MAX_PDF_SPLIT_TILES:
                raise PageTooLargeError(
                    f"PDF page is too large to index ({width:.0f}x{height:.0f} pt, "
                    f"{width / 72:.0f}x{height / 72:.0f} in): splitting it would produce more "
                    f"than {MAX_PDF_SPLIT_TILES} pages. Export the source at a smaller page size "
                    "or upload the original spreadsheet instead."
                )
            single = len(columns) == 1 and len(rows) == 1
            for y0, y1 in reversed(rows):  # PDF y grows upwards; emit top tiles first
                for x0, x1 in columns:
                    tile = writer.add_page(page)
                    tile.mediabox.lower_left = (x0, y0)
                    tile.mediabox.upper_right = (x1, y1)
                    tile.cropbox.lower_left = (x0, y0)
                    tile.cropbox.upper_right = (x1, y1)
                    if not single:
                        _clip_text_to_box(page, tile, writer, (x0, y0, x1, y1))
        buffer = BytesIO()
        writer.write(buffer)
        return buffer.getvalue()
    except PageTooLargeError:
        raise
    except Exception:
        return None


def _pdf_text_layer(data: bytes) -> tuple[str, int, int] | None:
    """Extracts the embedded text layer of a PDF: ``(text, page_count, chars)`` or ``None``."""
    try:
        from pypdf import PdfReader
    except ImportError:  # pragma: no cover - exercised only without the ingestion extra
        return None
    try:
        reader = PdfReader(BytesIO(data))
        pages = reader.pages
        parts: list[str] = []
        for page in pages:
            try:
                parts.append(page.extract_text() or "")
            except Exception:
                parts.append("")
    except Exception:
        return None
    text = "\n\n".join(part.strip() for part in parts if part.strip())
    return text, len(pages), len(text)


@dataclass
class ParsedDocument:
    """The result of parsing a raw file: extracted text plus structural metadata."""

    text: str
    metadata: dict[str, Any] = field(default_factory=dict)


def _extension(filename: str) -> str:
    dot = filename.rfind(".")
    return filename[dot:].lower() if dot != -1 else ""


class DocumentParser:
    """Parses raw document bytes into text, dispatching by extension.

    Plain-text formats are decoded directly; rich formats go through Docling (imported lazily).
    """

    def __init__(self, docling_converter: object | None = None) -> None:
        self._converter = docling_converter

    @staticmethod
    def supports(filename: str) -> bool:
        return _extension(filename) in SUPPORTED_EXTENSIONS

    def parse(self, filename: str, data: bytes) -> ParsedDocument:
        ext = _extension(filename)
        if ext in PLAIN_TEXT_EXTENSIONS:
            return self._parse_plain_text(filename, data, ext)
        if ext in DOCLING_EXTENSIONS:
            return self._parse_with_docling(filename, data, ext)
        raise ValueError(f"unsupported document type: {filename!r} (extension {ext!r})")

    def _parse_plain_text(self, filename: str, data: bytes, ext: str) -> ParsedDocument:
        text = data.decode("utf-8", errors="replace")
        return ParsedDocument(
            text=text,
            metadata={"filename": filename, "extension": ext, "parser": "plain_text"},
        )

    def _parse_with_docling(self, filename: str, data: bytes, ext: str) -> ParsedDocument:
        metadata: dict[str, Any] = {"filename": filename, "extension": ext, "parser": "docling"}
        if ext == ".pdf":
            fast = self._parse_pdf_text_layer(filename, data)
            if fast is not None:
                return fast
            data, was_split = self._prepare_pdf(data)
            if was_split:
                metadata["pdf_pages_split"] = True
        converter = self._resolve_converter()
        text = self._convert(converter, filename, data)
        return ParsedDocument(text=text, metadata=metadata)

    @staticmethod
    def _parse_pdf_text_layer(filename: str, data: bytes) -> ParsedDocument | None:
        """Fast path for digital PDFs: returns the embedded text layer, or ``None`` for scans.

        Docling renders and OCRs every page, which costs minutes per document on CPU. Most
        uploads are exported (not scanned) PDFs that already contain the full text, so pypdf
        extraction gives the same content in milliseconds.
        """
        extracted = _pdf_text_layer(data)
        if extracted is None:
            return None
        text, pages, chars = extracted
        if pages <= 0 or chars < PDF_TEXT_LAYER_MIN_CHARS_PER_PAGE * pages:
            return None
        metadata: dict[str, Any] = {
            "filename": filename,
            "extension": ".pdf",
            "parser": "pdf_text_layer",
            "pdf_pages": pages,
        }
        # Single-page PDFs can be cited by page; multi-page text layers are flattened
        # (concatenated) by pypdf, so a per-chunk page cannot be attributed reliably.
        if pages == 1:
            metadata["page"] = 1
        return ParsedDocument(text=text, metadata=metadata)

    @staticmethod
    def _prepare_pdf(data: bytes) -> tuple[bytes, bool]:
        """Tiles PDF pages that are too large to rasterize, before Docling spends minutes or OOMs.

        Docling renders each PDF page to an image for layout analysis; a page such as a
        1920x21420pt "catalog" produces a raster far over PIL's decompression-bomb limit and fails
        in the worker. Such pages are sliced into A4-sized tiles here; only when the rewrite is
        impossible do we fail fast with a clear, actionable message.
        """
        oversized = [
            (width, height)
            for width, height in _pdf_page_dimensions(data)
            if _page_too_large(width, height)
        ]
        if not oversized:
            return data, False
        split = split_large_pdf_pages(data)
        if split is not None:
            return split, True
        width, height = oversized[0]
        raise PageTooLargeError(
            f"PDF page is too large to index ({width:.0f}x{height:.0f} pt, "
            f"{width / 72:.0f}x{height / 72:.0f} in) and could not be split automatically. "
            "Split the document into smaller pages or export it at a lower resolution "
            "before uploading."
        )

    def _resolve_converter(self) -> object:
        if self._converter is not None:
            return self._converter
        try:
            from docling.datamodel.base_models import InputFormat
            from docling.document_converter import DocumentConverter, PdfFormatOption
        except ImportError as exc:  # pragma: no cover - exercised only without the heavy dep
            raise RuntimeError(
                "docling is not installed; install it or inject a docling_converter "
                "(pip install docling)"
            ) from exc
        self._converter = DocumentConverter(
            format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=self._pdf_options())}
        )
        return self._converter

    @staticmethod
    def _pdf_options() -> Any:
        """Docling defaults (OCR + table structure + 2x rasterization) cost minutes per page on
        CPU; only what is actually needed is enabled, and the thread pool is matched to the
        worker's CPU quota (``OMP_NUM_THREADS``) instead of the host core count."""
        import os

        from docling.datamodel.pipeline_options import PdfPipelineOptions

        options = PdfPipelineOptions()
        options.do_ocr = _env_flag("INGEST_PDF_OCR", default=False)
        options.do_table_structure = _env_flag("INGEST_PDF_TABLES", default=False)
        options.images_scale = DOCLING_IMAGES_SCALE
        options.generate_page_images = False
        try:
            from docling.datamodel.pipeline_options import AcceleratorOptions

            threads = int(os.getenv("OMP_NUM_THREADS", "2") or 2)
            options.accelerator_options = AcceleratorOptions(num_threads=max(threads, 1))
        except Exception:  # pragma: no cover - depends on the installed docling version
            pass
        return options

    @staticmethod
    def _convert(converter: object, filename: str, data: bytes) -> str:
        """Writes the bytes to a temp file and runs the Docling converter, returning Markdown."""
        import tempfile
        from pathlib import Path

        suffix = _extension(filename) or ""
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(data)
            tmp_path = Path(tmp.name)
        try:
            result = converter.convert(str(tmp_path))  # type: ignore[attr-defined]
            return str(result.document.export_to_markdown())
        finally:
            tmp_path.unlink(missing_ok=True)
