"""Bounded resume ingestion for PDF, DOCX, and common raster images."""

from pathlib import Path
from typing import Union

from .docx_parser import _parse_docx
from .exceptions import ResumeParsingError
from .pdf_parser import _parse_pdf

MAX_FILE_BYTES = 15_000_000
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}


def parse_resume(file_path: Union[str, Path]) -> str:
    """Extract text from a bounded PDF, DOCX, or image file.

    Image and scanned-PDF OCR use local EasyOCR models when installed. OCR model
    downloads are disabled during analysis.
    """
    path = Path(file_path)
    try:
        if not path.is_file():
            raise ResumeParsingError("Resume file not found.")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise ResumeParsingError("Resume exceeds the 15 MB size limit.")
        ext = path.suffix.lower()
        if ext == ".pdf":
            return _parse_pdf(path)
        if ext == ".docx":
            return _parse_docx(path)
        if ext in IMAGE_EXTENSIONS:
            return _parse_image(path)
        raise ResumeParsingError("Unsupported file type. Upload PDF, DOCX, or a common image.")
    except ResumeParsingError:
        raise
    except OSError as exc:
        raise ResumeParsingError("Could not read the resume file.") from exc


def _parse_image(path: Path) -> str:
    try:
        import easyocr
        from PIL import Image
    except ImportError as exc:
        raise ResumeParsingError(
            "Image OCR dependencies are missing. Install requirements.txt."
        ) from exc

    try:
        with Image.open(path) as image:
            image.verify()
        with Image.open(path) as image:
            if image.width * image.height > 25_000_000:
                raise ResumeParsingError("Image exceeds the 25 megapixel limit.")
            if getattr(image, "n_frames", 1) > 1:
                raise ResumeParsingError("Animated or multi-page images are not supported.")
            image = image.convert("RGB")
            reader = easyocr.Reader(["en"], gpu=False, download_enabled=False)
            lines = reader.readtext(image, detail=0, paragraph=True)
        text = "\n".join(lines).strip()
        if not text:
            raise ResumeParsingError("Image OCR produced no text.")
        return text
    except ResumeParsingError:
        raise
    except Exception as exc:
        kind = type(exc).__name__
        if "model" in str(exc).lower() or "download" in str(exc).lower():
            raise ResumeParsingError("Local OCR model files are missing. Install the EasyOCR model before analyzing images.") from exc
        raise ResumeParsingError(f"Local OCR could not process this image ({kind}).") from exc


def parse_and_structure(file_path: Union[str, Path]):
    """Parse a file and return structured resume information."""
    from hired.preprocessing import extract_structured_info

    return extract_structured_info(parse_resume(file_path))


__all__ = ["parse_resume", "parse_and_structure", "ResumeParsingError"]
