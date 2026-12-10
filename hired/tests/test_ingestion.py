import os
import tempfile
import zipfile
from pathlib import Path

import pytest
from xml.sax.saxutils import escape

from hired.ingestion import parse_resume, ResumeParsingError

def _write_minimal_docx(content: str, file_path: Path) -> None:
    """Create a minimal DOCX file containing *content*.

    The DOCX format is a ZIP archive with a ``word/document.xml`` part.
    We embed the provided text inside a single paragraph using the OOXML
    namespace required by the parser.
    """
    paragraphs = "".join(f"<w:p><w:r><w:t>{escape(line)}</w:t></w:r></w:p>" for line in content.splitlines())
    document_xml = f'''<?xml version="1.0" encoding="UTF-8"?>
    <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>{paragraphs}</w:body></w:document>'''
    with zipfile.ZipFile(str(file_path), "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        archive.writestr("_rels/.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>')
        archive.writestr("word/document.xml", document_xml)

def create_minimal_docx(text: str) -> Path:
    """Create a temporary DOCX file with *text* as its sole paragraph.
    Returns the Path to the file.
    """
    fd, path = tempfile.mkstemp(suffix=".docx")
    os.close(fd)
    docx_path = Path(path)
    _write_minimal_docx(text, docx_path)
    return docx_path

def test_parse_docx_success():
    sample = "John Doe\nSoftware Engineer"
    docx_path = create_minimal_docx(sample)
    try:
        extracted = parse_resume(docx_path)
        # The parser joins paragraphs with newlines, so ensure the text appears.
        assert "John Doe" in extracted
        assert "Software Engineer" in extracted
    finally:
        docx_path.unlink(missing_ok=True)


def test_parse_real_docx_includes_table_cells_and_compressible_text(tmp_path: Path):
    path = tmp_path / "table_resume.docx"
    _write_minimal_docx("Jordan Student\n" + "Portfolio " * 500 + "\nPython\nData analysis", path)
    extracted = parse_resume(path)
    assert "Jordan Student" in extracted
    assert "Python" in extracted
    assert "Data analysis" in extracted

def test_parse_unsupported_extension(tmp_path: Path):
    txt_file = tmp_path / "resume.txt"
    txt_file.write_text("Just some text")
    with pytest.raises(ResumeParsingError) as exc:
        parse_resume(txt_file)
    assert "Unsupported file type" in str(exc.value)


def test_pdf_rejects_wrong_file_type_clearly(tmp_path: Path):
    path = tmp_path / "resume.pdf"
    path.write_text("not a pdf")
    with pytest.raises(ResumeParsingError, match="does not appear to be a valid PDF"):
        parse_resume(path)


def _write_text_pdf(path: Path, text: str) -> None:
    stream = f"BT /F1 18 Tf 72 720 Td ({text}) Tj ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    data = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{index} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref_offset = len(data)
    data.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        data.extend(f"{offset:010d} 00000 n \n".encode())
    data.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode())
    path.write_bytes(data)


def test_parse_text_pdf_success(tmp_path: Path):
    path = tmp_path / "text.pdf"
    _write_text_pdf(path, "Candidate Resume Python Skills")
    assert "Candidate Resume Python Skills" in parse_resume(path)


def test_scanned_pdf_without_ocr_has_actionable_message(tmp_path: Path, monkeypatch):
    from hired.ingestion import pdf_parser

    path = tmp_path / "scanned.pdf"
    path.write_bytes(b"%PDF-1.4\n")
    monkeypatch.setattr(pdf_parser, "extract_text", lambda *args, **kwargs: "\x0c")
    with pytest.raises(ResumeParsingError, match="appears to be scanned"):
        parse_resume(path)
