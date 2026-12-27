import io
import zipfile

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from qqmail.contracts import Attachment, MailError
from qqmail.files import view


def pdf(text, password=None):
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=300)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
    )
    content = DecodedStreamObject()
    content.set_data(f"BT /F1 12 Tf 10 260 Td ({text}) Tj ET".encode())
    page[NameObject("/Contents")] = writer._add_object(content)
    if password:
        writer.encrypt(password)
    out = io.BytesIO()
    writer.write(out)
    return Attachment("invoice.pdf", "application/pdf", out.getvalue())


def document(kind, elements):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for key, xml in elements.items():
            archive.writestr(key, xml.encode())
    return Attachment("data." + kind, "application/octet-stream", out.getvalue())


def test_text_preview_units():
    sample = Attachment("数据.txt", "text/plain", "第一条\n第二条".encode("gb18030"))
    head = view(sample, 0, 3, "auto")
    assert head["content"] == "第一条" and head["next_offset"] == 3
    assert view(sample, head["next_offset"], 20, "auto")["content"] == "\n第二条"


def test_pdf_preview():
    assert "Sample" in view(pdf("Sample"), 0, 200, "auto")["content"]
    assert not view(pdf(""), 0, 200, "auto")["text_found"]
    with pytest.raises(MailError) as exc:
        view(pdf("Sample", password="fake"), 0, 200, "auto")
    assert exc.value.code == "preview_unavailable"


@pytest.mark.parametrize(
    ("kind", "elements", "expected"),
    [
        ("docx", {"word/document.xml": "<doc><p><r><t>中</t></r><t>文</t></p></doc>"}, "中文"),
        ("pptx", {"ppt/slides/slide2.xml": "<s><p><t>附页</t></p></s>"}, "[2] 附页"),
        (
            "xlsx",
            {
                "xl/sharedStrings.xml": "<sst><si><t>总量</t></si></sst>",
                "xl/worksheets/sheet1.xml": '<s><c r="B3" t="s"><v>0</v></c><c r="B4"><f>X</f><v>14</v></c></s>',
            },
            "[1 B3] 总量\n[1 B4] 14",
        ),
    ],
)
def test_office_previews_without_disk_extraction(kind, elements, expected):
    data = view(document(kind, elements), 0, 200, "auto")
    assert data["content"] == expected and data["format"] == kind


@pytest.mark.parametrize(
    "xml",
    [
        '<!DOCTYPE d [<!ENTITY ex "test">]><d><p><t>&ex;</t></p></d>',
        "<doc><p><t>" + "z" * 100_000 + "</t></p></doc>",
        "<malformed>",
    ],
    ids=["entities", "excessive-compression", "malformed"],
)
def test_untrusted_document_failure_is_sanitized(xml):
    attachment = document("docx", {"word/document.xml": xml})
    with pytest.raises(MailError) as exc:
        view(attachment, 0, 200, "document")
    assert exc.value.code == "preview_unavailable"
    assert xml not in str(exc.value)
    assert view(attachment, 0, 256, "base64")["content"]
