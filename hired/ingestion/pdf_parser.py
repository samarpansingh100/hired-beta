"""Bounded PDF text extraction with optional local OCR for scanned PDFs."""

from pathlib import Path

from pdfminer.high_level import extract_text

from .exceptions import ResumeParsingError

MAX_PDF_PAGES = 30
MAX_EXTRACTED_CHARS = 2_000_000
MAX_RENDERED_PAGE_PIXELS = 15_000_000
MAX_TOTAL_RENDERED_PIXELS = 120_000_000


def _parse_pdf(file_path: Path) -> str:
    try:
        with file_path.open("rb") as stream:
            header = stream.read(1024)
        if b"%PDF-" not in header:
            raise ResumeParsingError("This file does not appear to be a valid PDF.")
        text = extract_text(str(file_path), maxpages=MAX_PDF_PAGES, caching=False)
        text = text[:MAX_EXTRACTED_CHARS]
        if text.strip():
            return text
        return _ocr_scanned_pdf(file_path)
    except ResumeParsingError:
        raise
    except Exception as exc:
        kind = type(exc).__name__
        if "password" in kind.lower() or "encrypt" in kind.lower():
            raise ResumeParsingError("This PDF is password-protected. Remove the password and try again.") from exc
        raise ResumeParsingError(
            f"Could not read this PDF ({kind}). Re-save it as a standard PDF or upload a DOCX."
        ) from exc


def _ocr_scanned_pdf(file_path: Path) -> str:
    try:
        import easyocr
        import pypdfium2 as pdfium
    except ImportError as exc:
        raise ResumeParsingError(
            "This PDF has no selectable text and appears to be scanned. Local PDF OCR is not installed; see README.md for optional OCR setup."
        ) from exc

    document = None
    try:
        reader = easyocr.Reader(["en"], gpu=False, download_enabled=False)
        document = pdfium.PdfDocument(str(file_path))
        page_count = len(document)
        if page_count > MAX_PDF_PAGES:
            raise ResumeParsingError("Scanned PDF exceeds the 30-page OCR limit.")
        extracted = []
        total_pixels = 0
        for index in range(page_count):
            page = document[index]
            width, height = page.get_size()
            if width <= 0 or height <= 0:
                continue
            scale = 1.5
            pixels = width * scale * height * scale
            if pixels > MAX_RENDERED_PAGE_PIXELS:
                scale *= (MAX_RENDERED_PAGE_PIXELS / pixels) ** 0.5
                pixels = width * scale * height * scale
            total_pixels += int(pixels)
            if total_pixels > MAX_TOTAL_RENDERED_PIXELS:
                raise ResumeParsingError("Scanned PDF exceeds the total OCR processing limit.")
            bitmap = page.render(scale=scale, grayscale=True)
            image = bitmap.to_pil()
            lines = reader.readtext(image, detail=0, paragraph=True)
            extracted.extend(line.strip() for line in lines if line.strip())
            image.close()
            bitmap.close()
            page.close()
        text = "\n".join(extracted).strip()
        if not text:
            raise ResumeParsingError("Local OCR found no readable text in this scanned PDF.")
        return text[:MAX_EXTRACTED_CHARS]
    except ResumeParsingError:
        raise
    except Exception as exc:
        kind = type(exc).__name__
        if "model" in str(exc).lower() or "download" in str(exc).lower():
            raise ResumeParsingError("Local OCR model files are missing. Install the EasyOCR model before analyzing scanned PDFs.") from exc
        raise ResumeParsingError(f"Local OCR could not process this scanned PDF ({kind}).") from exc
    finally:
        if document is not None:
            document.close()
