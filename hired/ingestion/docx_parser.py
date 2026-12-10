"""Resource-bounded OOXML text extraction using Python's safe XML parser."""

import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

from .exceptions import ResumeParsingError

MAX_DOCX_MEMBERS = 256
MAX_DOCX_PACKAGE_BYTES = 50 * 1024 * 1024
MAX_DOCX_XML_BYTES = 8 * 1024 * 1024


def _parse_docx(file_path: Path) -> str:
    try:
        with zipfile.ZipFile(file_path, "r") as archive:
            members = archive.infolist()
            if len(members) > MAX_DOCX_MEMBERS:
                raise ResumeParsingError("DOCX contains too many archive members.")
            names = [member.filename for member in members]
            if len(set(names)) != len(names):
                raise ResumeParsingError("DOCX contains duplicate archive entries and cannot be parsed safely.")
            if sum(member.file_size for member in members) > MAX_DOCX_PACKAGE_BYTES:
                raise ResumeParsingError("DOCX expands beyond the 50 MiB processing limit.")
            target = next((member for member in members if member.filename == "word/document.xml"), None)
            if target is None:
                raise ResumeParsingError("DOCX document content is missing; re-save the file as .docx.")
            if target.file_size > MAX_DOCX_XML_BYTES:
                raise ResumeParsingError("DOCX document XML exceeds the 8 MiB processing limit.")
            with archive.open(target) as stream:
                xml_bytes = stream.read(MAX_DOCX_XML_BYTES + 1)
            if len(xml_bytes) > MAX_DOCX_XML_BYTES:
                raise ResumeParsingError("DOCX document XML exceeds the 8 MiB processing limit.")
        root = ET.fromstring(xml_bytes)
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        paragraphs = []
        for para in root.findall(".//w:p", ns):
            text = "".join(node.text or "" for node in para.findall(".//w:t", ns))
            if text.strip():
                paragraphs.append(text)
        extracted = "\n".join(paragraphs).strip()
        if not extracted:
            raise ResumeParsingError("DOCX parsing produced empty content.")
        return extracted
    except ResumeParsingError:
        raise
    except zipfile.BadZipFile as exc:
        raise ResumeParsingError("This DOCX is damaged or is not a valid Word document. Re-save it as .docx and try again.") from exc
    except NotImplementedError as exc:
        raise ResumeParsingError("This DOCX uses an unsupported compression format. Re-save it as .docx and try again.") from exc
    except Exception as exc:
        raise ResumeParsingError(
            f"Could not parse this DOCX ({type(exc).__name__}). Re-save it as .docx or upload a PDF."
        ) from exc
