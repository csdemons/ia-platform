import asyncio
import io
import xml.etree.ElementTree as ET
import zipfile

from minio import Minio
from minio.error import MinioException
from urllib3.exceptions import HTTPError

from orchestrator.app.contracts import DependencyUnavailable, InputTooLarge


class MinioObjects:
    def __init__(self, client: Minio, bucket: str, max_bytes: int):
        self.client = client
        self.bucket = bucket
        self.max_bytes = max_bytes

    def _read(self, key: str) -> bytes:
        try:
            response = self.client.get_object(self.bucket, key)
            try:
                data = response.read(self.max_bytes + 1)
            finally:
                response.close()
                response.release_conn()
        except (MinioException, HTTPError, OSError):
            raise DependencyUnavailable("minio_unavailable") from None
        if len(data) > self.max_bytes:
            raise InputTooLarge("object_too_large")
        return data

    async def read(self, key: str) -> bytes:
        return await asyncio.to_thread(self._read, key)


class DocxReader:
    _namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    _max_document_xml = 16 * 1024 * 1024

    def extract(self, content: bytes) -> list[str]:
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                resource = archive.getinfo("word/document.xml")
                if resource.file_size > self._max_document_xml:
                    raise InputTooLarge("docx_xml_too_large")
                with archive.open(resource) as file:
                    xml = file.read(self._max_document_xml + 1)
            if len(xml) > self._max_document_xml:
                raise InputTooLarge("docx_xml_too_large")
            # OOXML does not need a DTD. Reject entity declarations before parsing.
            if b"\0" in xml or b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:
                raise ValueError("unexpected xml encoding or declaration")
            root = ET.fromstring(xml)
        except (KeyError, ET.ParseError, OSError, RuntimeError, ValueError, zipfile.BadZipFile):
            raise DependencyUnavailable("invalid_docx") from None
        paragraphs = []
        for paragraph in root.iter(self._namespace + "p"):
            text = "".join(node.text or "" for node in paragraph.iter(self._namespace + "t"))
            if text.strip():
                paragraphs.append(text)
        return paragraphs
