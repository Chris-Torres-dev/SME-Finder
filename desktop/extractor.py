import os
import re
import hashlib
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Iterable

import fitz
from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph


SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".doc", ".txt"}
UPLOAD_EXTENSIONS = SUPPORTED_EXTENSIONS | {".zip"}
MAX_ARCHIVE_FILES = 200
MAX_ARCHIVE_MEMBER_BYTES = 25 * 1024 * 1024
MAX_ARCHIVE_EXPANDED_BYTES = 100 * 1024 * 1024
MAX_COMPRESSION_RATIO = 200
PDF_STRUCTURED_SECTIONS = (
    "Name",
    "Source",
    "Information",
    "Title",
    "Experience",
    "Education",
    "Skills",
)
PDF_SECTION_HEADING_RE = re.compile(
    rf"^\s*({'|'.join(re.escape(section) for section in PDF_STRUCTURED_SECTIONS)})\s*[:.\-–—]?\s*$",
    re.IGNORECASE,
)
PDF_LIST_MARKER_RE = re.compile(r"^\s*(?:[-*•]\s+|\d+[.)]\s+)")


def supported(path: str | Path) -> bool:
    return Path(path).suffix.lower() in SUPPORTED_EXTENSIONS


def supported_upload(path: str | Path) -> bool:
    return Path(path).suffix.lower() in UPLOAD_EXTENSIONS


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def discover_files(folder: str) -> list[str]:
    root = Path(folder).expanduser()
    if not root.exists():
        return []
    return [str(p) for p in root.rglob("*") if p.is_file() and supported(p)]


def save_uploaded_files(files: Iterable, dest_dir: str = "data/uploads") -> list[str]:
    os.makedirs(dest_dir, exist_ok=True)
    saved = []
    for uploaded in files or []:
        safe_name = re.sub(r"[^A-Za-z0-9._ -]+", "_", uploaded.name).strip() or "upload"
        path = Path(dest_dir) / safe_name
        counter = 1
        while path.exists():
            path = Path(dest_dir) / f"{Path(safe_name).stem}_{counter}{Path(safe_name).suffix}"
            counter += 1
        path.write_bytes(uploaded.getbuffer())
        saved.append(str(path))
    return saved


def safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._ -]+", "_", name).strip() or "upload"


def save_uploaded_file_to_temp(uploaded, suffix: str | None = None) -> str:
    suffix = suffix if suffix is not None else Path(uploaded.name).suffix
    handle = tempfile.NamedTemporaryFile(prefix="sme_upload_", suffix=suffix, delete=False)
    try:
        handle.write(uploaded.getbuffer())
        return handle.name
    finally:
        handle.close()


def extract_zip_safely(zip_path: str, archive_name: str = "") -> tuple[list[dict[str, str]], int, list[str], str]:
    extract_root = Path(tempfile.mkdtemp(prefix="sme_zip_extract_")).resolve()
    extracted: list[dict[str, str]] = []
    ignored = 0
    errors: list[str] = []
    try:
        with zipfile.ZipFile(zip_path) as zf:
            file_infos = [info for info in zf.infolist() if not info.is_dir()]
            if len(file_infos) > MAX_ARCHIVE_FILES:
                return [], len(file_infos), [f"{archive_name or Path(zip_path).name}: archive contains too many files (maximum {MAX_ARCHIVE_FILES})"], str(extract_root)
            expanded_total = sum(max(0, info.file_size) for info in file_infos)
            if expanded_total > MAX_ARCHIVE_EXPANDED_BYTES:
                return [], len(file_infos), [f"{archive_name or Path(zip_path).name}: expanded archive is too large"], str(extract_root)
            seen_targets: set[str] = set()
            for info in zf.infolist():
                if info.is_dir():
                    continue
                raw_name = info.filename.replace("\\", "/")
                if raw_name.startswith("/") or re.match(r"^[A-Za-z]:/", raw_name):
                    ignored += 1
                    errors.append(f"Skipped unsafe absolute ZIP member: {info.filename}")
                    continue
                inner_name = raw_name
                if not inner_name or Path(inner_name).suffix.lower() not in SUPPORTED_EXTENSIONS:
                    ignored += 1
                    continue
                if info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
                    ignored += 1
                    errors.append(f"{info.filename}: file is too large")
                    continue
                if info.file_size and info.file_size / max(1, info.compress_size) > MAX_COMPRESSION_RATIO:
                    ignored += 1
                    errors.append(f"{info.filename}: unsafe compression ratio")
                    continue
                target = (extract_root / inner_name).resolve()
                try:
                    relative_target = target.relative_to(extract_root)
                except ValueError:
                    ignored += 1
                    errors.append(f"Skipped unsafe ZIP member: {info.filename}")
                    continue
                target_key = str(target).casefold()
                if target_key in seen_targets:
                    ignored += 1
                    errors.append(f"Skipped duplicate ZIP member: {info.filename}")
                    continue
                seen_targets.add(target_key)
                inner_name = relative_target.as_posix()
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    with zf.open(info) as src, target.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    extracted.append(
                        {
                            "path": str(target),
                            "display_name": f"{archive_name or Path(zip_path).name}/{inner_name}",
                            "logical_path": f"zip://{archive_name or Path(zip_path).name}!/{inner_name}",
                            "original_zip_filename": archive_name or Path(zip_path).name,
                            "internal_zip_path": inner_name,
                            "original_basename": Path(inner_name).name,
                        }
                    )
                except Exception:
                    errors.append(f"{info.filename}: could not be extracted")
    except zipfile.BadZipFile:
        errors.append(f"{archive_name or Path(zip_path).name}: not a valid ZIP file")
    except Exception:
        errors.append(f"{archive_name or Path(zip_path).name}: archive could not be read")
    return extracted, ignored, errors, str(extract_root)


def extract_text(path: str) -> tuple[str, str]:
    ext = Path(path).suffix.lower()
    try:
        if ext == ".pdf":
            content = extract_pdf(path)
            if not content.strip():
                return "", "No selectable text in PDF. For scanned pages, run OCR and upload a searchable PDF."
            return content, ""
        if ext == ".docx":
            return extract_docx(path), ""
        if ext == ".doc":
            return extract_doc(path)
        if ext == ".txt":
            raw = Path(path).read_bytes()
            try:
                return raw.decode("utf-8-sig"), ""
            except UnicodeDecodeError:
                return raw.decode("cp1252", errors="replace"), ""
        return "", f"Unsupported file type: {ext}"
    except Exception:
        return "", f"Could not extract this {ext.lstrip('.') or 'document'} file."


def _pdf_column_text(page) -> str | None:
    """Split only on a clear gutter with overlapping left/right columns.

    PyMuPDF may group two horizontally adjacent lines into one block,
    so use text lines instead of blocks. Exclude binary image data.
    """
    layout = page.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)
    lines = []
    for block in layout.get("blocks", []):
        for line in block.get("lines", []):
            if line.get("dir") != (1.0, 0.0):
                return None
            text = "".join(span["text"] for span in line["spans"]).strip()
            if text:
                lines.append((*line["bbox"], text))
    if len(lines) < 4:
        return None
    # A centered name or contact line can bridge the gutter. Keep the
    # introductory rows above the first parallel pair in reading order.
    lines.sort(key=lambda line: (line[1], line[0]))
    for i, (a, b) in enumerate(zip(lines, lines[1:])):
        if b[1] < a[3] and (a[2] + 24 < b[0] or b[2] + 24 < a[0]):
            if i and len(lines) - i >= 4:
                body = _pdf_columns(lines[i:])
                if body:
                    header = [line[4] for line in lines[:i]]
                    return "\n".join([*header, body])
            break
    return _pdf_columns(lines)


def _pdf_columns(lines: list[tuple]) -> str | None:
    lines.sort(key=lambda line: line[0])
    right_edge = lines[0][2]
    gutters = []
    for index, line in enumerate(lines[1:], 1):
        gap = line[0] - right_edge
        if gap > 24 and 2 <= index <= len(lines) - 2:
            gutters.append((gap, index))
        right_edge = max(right_edge, line[2])
    if not gutters:
        return None
    _, split = max(gutters)
    left, right = lines[:split], lines[split:]
    for column in (left, right):
        column.sort(key=lambda line: (line[1], line[0]))
    if max(left[0][1], right[0][1]) >= min(left[-1][1], right[-1][1]):
        return None
    return "\n".join(line[4] for line in left + right)


def extract_pdf(path: str) -> str:
    chunks = []
    with fitz.open(path) as doc:
        for page in doc:
            columns = _pdf_column_text(page)
            if columns:
                chunks.append(columns)
                continue
            # PDF content streams need not follow the visible order. Sorting can
            # help one-column documents, but can merge unrelated columns into
            # single lines. Preserve source order when blocks sit side by side;
            # neither method guarantees logical order on complex layouts.
            blocks = [b for b in page.get_text("blocks") if len(b) >= 7 and b[6] == 0 and str(b[4]).strip()]
            side_by_side = len(blocks) > 300 or any(
                min(a[3], b[3]) > max(a[1], b[1])
                and (a[2] + 24 < b[0] or b[2] + 24 < a[0])
                for index, a in enumerate(blocks)
                for b in blocks[index + 1 :]
            )
            chunks.append(page.get_text("text", sort=not side_by_side))
    return "\n".join(chunks)


def _pdf_block_lines(block: dict) -> list[str]:
    """Reconstruct one PyMuPDF text block without inspecting image metadata."""
    if block.get("type") != 0:
        return []
    lines: list[str] = []
    for line in block.get("lines") or []:
        text = "".join(str(span.get("text") or "") for span in line.get("spans") or []).strip()
        if text:
            lines.append(text)
    return lines


def _normalize_pdf_text_block(lines: list[str]) -> str:
    """Join physical lines only within one block, preserving list boundaries."""
    content = [line.strip() for line in lines if line.strip()]
    if not content:
        return ""
    if not PDF_LIST_MARKER_RE.match(content[0]):
        return " ".join(content)

    items: list[str] = []
    for line in content:
        if PDF_LIST_MARKER_RE.match(line):
            items.append(line)
        elif items:
            items[-1] = f"{items[-1]} {line}"
        else:
            items.append(line)
    return "\n".join(items)


def extract_pdf_structured(path: str) -> str | None:
    """Return a block-aware seven-section parsing variant for eligible PDFs.

    The existing ``extract_pdf`` function remains the raw-source contract.
    This optional representation ignores image blocks, preserves block/page
    boundaries, and is accepted only when all seven standalone headings occur
    exactly once in the required order after the first Name heading.
    """
    try:
        blocks: list[tuple[list[str], str]] = []
        with fitz.open(path) as doc:
            for page in doc:
                page_dict = page.get_text("dict", sort=True, flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)
                for block in page_dict.get("blocks") or []:
                    lines = _pdf_block_lines(block)
                    if lines:
                        blocks.append((lines, _normalize_pdf_text_block(lines)))
    except Exception:
        return None

    first_name_index = next(
        (
            index
            for index, (lines, _text) in enumerate(blocks)
            if len(lines) == 1
            and (match := PDF_SECTION_HEADING_RE.fullmatch(lines[0]))
            and match.group(1).casefold() == "name"
        ),
        None,
    )
    if first_name_index is None:
        return None

    relevant = blocks[first_name_index:]
    heading_blocks: list[tuple[int, str, str]] = []
    for index, (lines, _text) in enumerate(relevant):
        if len(lines) != 1:
            continue
        match = PDF_SECTION_HEADING_RE.fullmatch(lines[0])
        if match:
            heading_blocks.append((index, match.group(1).casefold(), lines[0].strip()))

    expected = [section.casefold() for section in PDF_STRUCTURED_SECTIONS]
    observed = [section for _index, section, _heading in heading_blocks]
    if observed != expected:
        return None

    parts: list[str] = []
    for position, (block_index, _section, heading_text) in enumerate(heading_blocks):
        next_index = heading_blocks[position + 1][0] if position + 1 < len(heading_blocks) else len(relevant)
        content_blocks = [
            normalized
            for _lines, normalized in relevant[block_index + 1 : next_index]
            if normalized
        ]
        parts.append(heading_text)
        if content_blocks:
            parts.append("\n\n".join(content_blocks))
    return "\n".join(parts)


def _docx_lines(container) -> Iterable[str]:
    for block in container.iter_inner_content():
        if isinstance(block, Paragraph) and block.text:
            yield block.text
        elif isinstance(block, Table):
            seen = set()
            for row in block.rows:
                vals = []
                for cell in row.cells:
                    # python-docx repeats merged cells at each grid position.
                    if cell._tc in seen:
                        continue
                    seen.add(cell._tc)
                    value = "\n".join(_docx_lines(cell)).strip()
                    if value:
                        vals.append(value)
                if vals:
                    yield " | ".join(vals)


def extract_docx(path: str) -> str:
    doc = Document(path)
    parts = []
    # Templates often put the name and contact information in a page header.
    if doc.sections:
        first = doc.sections[0]
        if first.different_first_page_header_footer:
            parts.extend(_docx_lines(first.first_page_header))
        else:
            parts.extend(_docx_lines(first.header))
    parts.extend(_docx_lines(doc))
    return "\n".join(parts)


def extract_doc(path: str) -> tuple[str, str]:
    for tool in ("antiword", "catdoc"):
        if shutil.which(tool):
            result = subprocess.run([tool, path], capture_output=True, text=True, timeout=30, check=False)
            text = result.stdout.strip()
            if text:
                return text, ""
    raw = Path(path).read_bytes()
    chunks = re.findall(rb"[A-Za-z0-9][A-Za-z0-9 .,@:/_+#'&()\-]{3,}", raw)
    text = "\n".join(chunk.decode("latin-1", errors="ignore").strip() for chunk in chunks)
    text = re.sub(r"\n{3,}", "\n\n", text)
    if text.strip():
        return text, "Legacy .doc extracted with fallback text recovery; review formatting carefully."
    return "", "Legacy .doc extraction requires antiword or catdoc. Save as .docx or .pdf if this file imports blank."
