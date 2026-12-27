"""Bounded subprocess for local text previews. No disk extraction or Office automation."""

from __future__ import annotations

import io
import json
import logging
import os
import re
import sys
import zipfile

MAX_FILE = 12 * 1024 * 1024
MAX_TEXT = 500_000
MAX_PAGES = 100
MEMORY = 384 * 1024 * 1024


def _limits():
    if os.name == "nt":
        import secrets

        import win32api
        import win32job as job

        handle = job.CreateJobObject(None, secrets.token_hex(24))
        tag = job.JobObjectExtendedLimitInformation
        limits = job.QueryInformationJobObject(handle, tag)
        limits["BasicLimitInformation"]["LimitFlags"] |= job.JOB_OBJECT_LIMIT_PROCESS_MEMORY
        limits["ProcessMemoryLimit"] = MEMORY
        job.SetInformationJobObject(handle, tag, limits)
        job.AssignProcessToJobObject(handle, win32api.GetCurrentProcess())
        return handle
    import resource

    resource.setrlimit(resource.RLIMIT_CPU, (6, 6))
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    return None


def _pdf(data: bytes):
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data), strict=True)
    if reader.is_encrypted:
        raise ValueError
    for index, page in enumerate(reader.pages):
        if index == MAX_PAGES:
            yield None
            return
        text = page.extract_text()
        if text.strip():
            yield f"[{index + 1}]\n{text}"


def _nodes(root, local):
    return root.iterfind(".//{*}" + local)


def _joined(elem):
    return "".join(node.text or "" for node in _nodes(elem, "t"))


def _office(kind: str, data: bytes):
    from defusedxml.ElementTree import fromstring

    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = archive.namelist()
        if len(names) > 1500 or len(set(names)) != len(names):
            raise ValueError
        remaining = 24 * 1024 * 1024

        def read(name):
            nonlocal remaining
            info = archive.getinfo(name)
            if info.flag_bits & 1 or info.compress_type not in (
                zipfile.ZIP_STORED,
                zipfile.ZIP_DEFLATED,
            ):
                raise ValueError
            if info.file_size > remaining or info.file_size > max(1024, 250 * info.compress_size):
                raise ValueError
            remaining -= info.file_size
            return fromstring(
                archive.read(name), forbid_dtd=True, forbid_entities=True, forbid_external=True
            )

        if kind == "docx":
            for paragraph in _nodes(read("word/document.xml"), "p"):
                yield _joined(paragraph)
            return
        pattern = r"ppt/slides/slide(\d+)\.xml" if kind == "pptx" else r"xl/worksheets/sheet(\d+)\.xml"
        parts = sorted((int(m[1]), name) for name in names if (m := re.fullmatch(pattern, name)))
        strings = []
        if kind == "xlsx" and "xl/sharedStrings.xml" in names:
            strings = [_joined(node) for node in _nodes(read("xl/sharedStrings.xml"), "si")]
        for count, (number, name) in enumerate(parts):
            if count == MAX_PAGES:
                yield None
                return
            root = read(name)
            if kind == "pptx":
                for paragraph in _nodes(root, "p"):
                    value = _joined(paragraph)
                    if value:
                        yield f"[{number}] {value}"
            else:
                for cell in _nodes(root, "c"):
                    category = cell.get("t")
                    value = cell.findtext("{*}v", "")
                    if category == "s":
                        index = int(value)
                        if not 0 <= index < len(strings):
                            raise ValueError
                        value = strings[index]
                    elif category == "inlineStr":
                        value = _joined(cell)
                    if value:
                        yield f"[{number} {cell.get('r', '')}] {value}"


def main() -> None:
    logging.disable(logging.CRITICAL)
    limit_handle = _limits()
    kind = sys.argv[1]
    data = sys.stdin.buffer.read(MAX_FILE + 1)
    if len(data) > MAX_FILE or kind not in {"pdf", "docx", "pptx", "xlsx"}:
        raise ValueError
    lines = _pdf(data) if kind == "pdf" else _office(kind, data)
    out, length, truncated = [], 0, False
    for line in lines:
        if line is None:
            truncated = True
            break
        if not line:
            continue
        out.append(line[: MAX_TEXT - length])
        length += len(line) + 1
        if length > MAX_TEXT:
            truncated = True
            break
    result = {"text": "\n".join(out), "truncated": truncated}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))
    del limit_handle


if __name__ == "__main__":
    main()
