"""Deterministic, stdlib-only ECMA-376 PresentationML (.pptx) generator.

Produces bounded, content-only slide decks with fixed ZIP timestamps, strict
XML-escaped UTF-8 text (rejecting control characters), speaker notes, tables,
and a dedicated Sources/Provenance slide. Zero third-party dependencies.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from io import BytesIO
from typing import Sequence
from xml.sax.saxutils import escape
import zipfile

from .document_build_contracts import (
    CellValue,
    DocumentBuildSpec,
    MAX_FILE_BYTES,
    MAX_SLIDES,
    ReportTable,
    canonical_spec,
    text_content,
)

FIXED_ZIP_TIMESTAMP: tuple[int, int, int, int, int, int] = (2020, 1, 1, 0, 0, 0)
FIXED_ISO_TIMESTAMP = "2020-01-01T00:00:00Z"
PPTX_CREATOR = "Seraph"

_SLIDE_WIDTH_EMU = 12_192_000   # 13.333 in (16:9 widescreen)
_SLIDE_HEIGHT_EMU = 6_858_000   # 7.5 in
_XML_ESCAPE_ENTITIES = {'"': "&quot;", "'": "&apos;"}

_NS_CT = "http://schemas.openxmlformats.org/package/2006/content-types"
_NS_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_NS_OD_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_NS_CP = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
_NS_DC = "http://purl.org/dc/elements/1.1/"
_NS_DCTERMS = "http://purl.org/dc/terms/"
_NS_XSI = "http://www.w3.org/2001/XMLSchema-instance"

_CT_RELS = "application/vnd.openxmlformats-package.relationships+xml"
_CT_XML = "application/xml"
_CT_PRESENTATION = "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
_CT_SLIDE_MASTER = "application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"
_CT_SLIDE_LAYOUT = "application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"
_CT_THEME = "application/vnd.openxmlformats-officedocument.theme+xml"
_CT_CORE = "application/vnd.openxmlformats-package.core-properties+xml"
_CT_SLIDE = "application/vnd.openxmlformats-officedocument.presentationml.slide+xml"
_CT_NOTES = "application/vnd.openxmlformats-officedocument.presentationml.notesSlide+xml"
_CT_NOTES_MASTER = "application/vnd.openxmlformats-officedocument.presentationml.notesMaster+xml"


@dataclass(frozen=True)
class _SlidePart:
    slide_index: int
    slide_xml: str
    notes_index: int | None
    notes_xml: str | None


def _display_cell(value: CellValue) -> str:
    if value is None:
        return ""
    if value is True:
        return "TRUE"
    if value is False:
        return "FALSE"
    return str(value)


def _xml_text(value: str) -> str:
    text_content(value)
    return escape(value, _XML_ESCAPE_ENTITIES)


def _paragraph_xml(
    text: str,
    *,
    font_size_hundredths: int,
    bold: bool = False,
    color_hex: str = "1F2937",
    bullet: bool = False,
    align: str = "l",
    space_after_pts: int = 400,
) -> str:
    safe_text = _xml_text(text)
    bold_attr = ' b="1"' if bold else ""
    bullet_xml = '<a:buChar char="&#x2022;"/>' if bullet else "<a:buNone/>"
    indent_attrs = ' marL="285750" indent="-171450"' if bullet else ""
    return (
        f'<a:p><a:pPr algn="{align}"{indent_attrs}>'
        f'<a:spcAft><a:spcPts val="{space_after_pts}"/></a:spcAft>'
        f"{bullet_xml}</a:pPr>"
        f'<a:r><a:rPr lang="en-US" sz="{font_size_hundredths}"{bold_attr} dirty="0">'
        f'<a:solidFill><a:srgbClr val="{color_hex}"/></a:solidFill>'
        f'<a:latin typeface="Calibri"/></a:rPr>'
        f"<a:t>{safe_text}</a:t></a:r>"
        f'<a:endParaRPr lang="en-US" sz="{font_size_hundredths}" dirty="0"/></a:p>'
    )


def _textbox_xml(
    shape_id: int,
    name: str,
    *,
    x: int,
    y: int,
    cx: int,
    cy: int,
    paragraphs: Sequence[str],
    anchor: str = "t",
) -> str:
    safe_name = _xml_text(name)
    body_xml = "".join(paragraphs)
    return (
        f'<p:sp><p:nvSpPr><p:cNvPr id="{shape_id}" name="{safe_name}"/>'
        '<p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>'
        f'<p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:noFill/></p:spPr>'
        f'<p:txBody><a:bodyPr wrap="square" anchor="{anchor}" rtlCol="0"/>'
        f"<a:lstStyle/>{body_xml}</p:txBody></p:sp>"
    )


def _table_xml(
    shape_id: int,
    name: str,
    table: ReportTable,
    *,
    x: int,
    y: int,
    cx: int,
    cy: int,
    font_size_hundredths: int,
) -> str:
    safe_name = _xml_text(name)
    col_count = len(table.columns)
    col_width = cx // col_count
    grid_cols = "".join(f'<a:gridCol w="{col_width}"/>' for _ in range(col_count))
    total_rows = 1 + len(table.rows)
    row_height = max(228_600, min(457_200, cy // max(1, total_rows)))

    def _cell(text: str, *, header: bool) -> str:
        fill = "E5E7EB" if header else "FFFFFF"
        text_color = "111827" if header else "1F2937"
        p_xml = _paragraph_xml(
            text,
            font_size_hundredths=font_size_hundredths,
            bold=header,
            color_hex=text_color,
            space_after_pts=0,
        )
        return (
            f'<a:tc><a:txBody><a:bodyPr wrap="square"/><a:lstStyle/>{p_xml}</a:txBody>'
            '<a:tcPr marL="91440" marR="91440" marT="45720" marB="45720">'
            '<a:lnL w="6350"><a:solidFill><a:srgbClr val="D1D5DB"/></a:solidFill></a:lnL>'
            '<a:lnR w="6350"><a:solidFill><a:srgbClr val="D1D5DB"/></a:solidFill></a:lnR>'
            '<a:lnT w="6350"><a:solidFill><a:srgbClr val="D1D5DB"/></a:solidFill></a:lnT>'
            '<a:lnB w="6350"><a:solidFill><a:srgbClr val="D1D5DB"/></a:solidFill></a:lnB>'
            f'<a:solidFill><a:srgbClr val="{fill}"/></a:solidFill>'
            "</a:tcPr></a:tc>"
        )

    header_row = (
        f'<a:tr h="{row_height}">'
        + "".join(_cell(column, header=True) for column in table.columns)
        + "</a:tr>"
    )
    data_rows = "".join(
        f'<a:tr h="{row_height}">'
        + "".join(_cell(_display_cell(val), header=False) for val in row)
        + "</a:tr>"
        for row in table.rows
    )
    return (
        '<p:graphicFrame><p:nvGraphicFramePr>'
        f'<p:cNvPr id="{shape_id}" name="{safe_name}"/>'
        "<p:cNvGraphicFramePr><a:graphicFrameLocks noGrp=\"1\"/></p:cNvGraphicFramePr>"
        "<p:nvPr/></p:nvGraphicFramePr>"
        f'<p:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/></p:xfrm>'
        '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table">'
        f'<a:tbl><a:tblPr firstRow="1" bandRow="1"/><a:tblGrid>{grid_cols}</a:tblGrid>'
        f"{header_row}{data_rows}</a:tbl></a:graphicData></a:graphic></p:graphicFrame>"
    )


def _wrap_slide(shapes_xml: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:sld xmlns:a="{_NS_A}" xmlns:r="{_NS_OD_REL}" xmlns:p="{_NS_P}">'
        "<p:cSld><p:spTree>"
        '<p:nvGrpSpPr><p:cNvPr id="1" name=""/>'
        "<p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>"
        '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
        '<a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
        f"{shapes_xml}</p:spTree></p:cSld>"
        "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>"
    )


def _wrap_notes(notes_lines: Sequence[str]) -> str:
    paragraphs = [
        _paragraph_xml(line, font_size_hundredths=1200, color_hex="374151", space_after_pts=200)
        for line in notes_lines
    ]
    body_xml = "".join(paragraphs)
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:notes xmlns:a="{_NS_A}" xmlns:r="{_NS_OD_REL}" xmlns:p="{_NS_P}">'
        "<p:cSld><p:spTree>"
        '<p:nvGrpSpPr><p:cNvPr id="1" name=""/>'
        "<p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>"
        "<p:grpSpPr/>"
        '<p:sp><p:nvSpPr><p:cNvPr id="2" name="Notes Placeholder"/>'
        '<p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr>'
        '<p:nvPr><p:ph type="body" idx="1"/></p:nvPr></p:nvSpPr>'
        "<p:spPr/>"
        f'<p:txBody><a:bodyPr/><a:lstStyle/>{body_xml}</p:txBody></p:sp>'
        "</p:spTree></p:cSld>"
        "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:notes>"
    )


def _content_types_xml(slides: Sequence[_SlidePart]) -> str:
    overrides = [
        f'<Override PartName="/ppt/presentation.xml" ContentType="{_CT_PRESENTATION}"/>',
        f'<Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="{_CT_SLIDE_MASTER}"/>',
        f'<Override PartName="/ppt/notesMasters/notesMaster1.xml" ContentType="{_CT_NOTES_MASTER}"/>',
        f'<Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="{_CT_SLIDE_LAYOUT}"/>',
        f'<Override PartName="/ppt/theme/theme1.xml" ContentType="{_CT_THEME}"/>',
        f'<Override PartName="/docProps/core.xml" ContentType="{_CT_CORE}"/>',
    ]
    for slide in slides:
        overrides.append(
            f'<Override PartName="/ppt/slides/slide{slide.slide_index}.xml" ContentType="{_CT_SLIDE}"/>'
        )
        if slide.notes_index is not None:
            overrides.append(
                f'<Override PartName="/ppt/notesSlides/notesSlide{slide.notes_index}.xml" ContentType="{_CT_NOTES}"/>'
            )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Types xmlns="{_NS_CT}">'
        f'<Default Extension="rels" ContentType="{_CT_RELS}"/>'
        f'<Default Extension="xml" ContentType="{_CT_XML}"/>'
        + "".join(overrides)
        + "</Types>"
    )


def _package_rels_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_NS_REL}">'
        f'<Relationship Id="rId1" Type="{_NS_OD_REL}/officeDocument" Target="ppt/presentation.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
        "</Relationships>"
    )


def _core_props_xml(spec: DocumentBuildSpec, spec_sha256: str) -> str:
    title = _xml_text(spec.title)
    creator = _xml_text(PPTX_CREATOR)
    source_summary = ", ".join(citation.source_ref for citation in spec.citations)
    description_raw = f"spec_sha256={spec_sha256}; kind={spec.kind}; style={spec.style_preset}"
    if source_summary:
        description_raw = f"{description_raw}; sources={source_summary}"
    description = _xml_text(description_raw)
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<cp:coreProperties xmlns:cp="{_NS_CP}" xmlns:dc="{_NS_DC}" '
        f'xmlns:dcterms="{_NS_DCTERMS}" xmlns:xsi="{_NS_XSI}">'
        f"<dc:title>{title}</dc:title>"
        "<dc:subject>Seraph bounded slides deliverable</dc:subject>"
        f"<dc:creator>{creator}</dc:creator>"
        f"<dc:description>{description}</dc:description>"
        f'<dcterms:created xsi:type="dcterms:W3CDTF">{FIXED_ISO_TIMESTAMP}</dcterms:created>'
        f'<dcterms:modified xsi:type="dcterms:W3CDTF">{FIXED_ISO_TIMESTAMP}</dcterms:modified>'
        "</cp:coreProperties>"
    )


def _presentation_xml(slides: Sequence[_SlidePart]) -> str:
    slide_ids = "".join(
        f'<p:sldId id="{255 + slide.slide_index}" r:id="rId{slide.slide_index + 2}"/>'
        for slide in slides
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:presentation xmlns:a="{_NS_A}" xmlns:r="{_NS_OD_REL}" xmlns:p="{_NS_P}">'
        '<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
        '<p:notesMasterIdLst><p:notesMasterId r:id="rId2"/></p:notesMasterIdLst>'
        f"<p:sldIdLst>{slide_ids}</p:sldIdLst>"
        f'<p:sldSz cx="{_SLIDE_WIDTH_EMU}" cy="{_SLIDE_HEIGHT_EMU}" type="screen16x9"/>'
        '<p:notesSz cx="6858000" cy="9144000"/>'
        "</p:presentation>"
    )


def _presentation_rels_xml(slides: Sequence[_SlidePart]) -> str:
    rels = [
        f'<Relationship Id="rId1" Type="{_NS_OD_REL}/slideMaster" Target="slideMasters/slideMaster1.xml"/>',
        f'<Relationship Id="rId2" Type="{_NS_OD_REL}/notesMaster" Target="notesMasters/notesMaster1.xml"/>',
    ]
    for slide in slides:
        rels.append(
            f'<Relationship Id="rId{slide.slide_index + 2}" Type="{_NS_OD_REL}/slide" '
            f'Target="slides/slide{slide.slide_index}.xml"/>'
        )
    rels.append(
        f'<Relationship Id="rId{len(slides) + 3}" Type="{_NS_OD_REL}/theme" Target="theme/theme1.xml"/>'
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_NS_REL}">' + "".join(rels) + "</Relationships>"
    )


def _notes_master_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:notesMaster xmlns:a="{_NS_A}" xmlns:r="{_NS_OD_REL}" xmlns:p="{_NS_P}">'
        '<p:cSld><p:bg><p:bgPr><a:solidFill><a:srgbClr val="FFFFFF"/></a:solidFill>'
        "<a:effectLst/></p:bgPr></p:bg>"
        '<p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        "<p:grpSpPr/></p:spTree></p:cSld>"
        '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" '
        'accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>'
        "</p:notesMaster>"
    )


def _notes_master_rels_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_NS_REL}">'
        f'<Relationship Id="rId1" Type="{_NS_OD_REL}/theme" Target="../theme/theme1.xml"/>'
        "</Relationships>"
    )


def _slide_master_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:sldMaster xmlns:a="{_NS_A}" xmlns:r="{_NS_OD_REL}" xmlns:p="{_NS_P}">'
        '<p:cSld><p:bg><p:bgPr><a:solidFill><a:srgbClr val="FFFFFF"/></a:solidFill>'
        "<a:effectLst/></p:bgPr></p:bg>"
        '<p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        "<p:grpSpPr/></p:spTree></p:cSld>"
        '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" '
        'accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>'
        '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst>'
        "</p:sldMaster>"
    )


def _slide_master_rels_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_NS_REL}">'
        f'<Relationship Id="rId1" Type="{_NS_OD_REL}/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
        f'<Relationship Id="rId2" Type="{_NS_OD_REL}/theme" Target="../theme/theme1.xml"/>'
        "</Relationships>"
    )


def _slide_layout_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:sldLayout xmlns:a="{_NS_A}" xmlns:r="{_NS_OD_REL}" xmlns:p="{_NS_P}" type="blank" preserve="1">'
        '<p:cSld name="Blank"><p:spTree>'
        '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        "<p:grpSpPr/></p:spTree></p:cSld>"
        "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sldLayout>"
    )


def _slide_layout_rels_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_NS_REL}">'
        f'<Relationship Id="rId1" Type="{_NS_OD_REL}/slideMaster" Target="../slideMasters/slideMaster1.xml"/>'
        "</Relationships>"
    )


def _theme_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<a:theme xmlns:a="{_NS_A}" name="Seraph">'
        "<a:themeElements>"
        '<a:clrScheme name="Seraph">'
        '<a:dk1><a:srgbClr val="111827"/></a:dk1>'
        '<a:lt1><a:srgbClr val="FFFFFF"/></a:lt1>'
        '<a:dk2><a:srgbClr val="374151"/></a:dk2>'
        '<a:lt2><a:srgbClr val="F3F4F6"/></a:lt2>'
        '<a:accent1><a:srgbClr val="2563EB"/></a:accent1>'
        '<a:accent2><a:srgbClr val="4F46E5"/></a:accent2>'
        '<a:accent3><a:srgbClr val="059669"/></a:accent3>'
        '<a:accent4><a:srgbClr val="D97706"/></a:accent4>'
        '<a:accent5><a:srgbClr val="DC2626"/></a:accent5>'
        '<a:accent6><a:srgbClr val="6B7280"/></a:accent6>'
        '<a:hlink><a:srgbClr val="2563EB"/></a:hlink>'
        '<a:folHlink><a:srgbClr val="7C3AED"/></a:folHlink>'
        "</a:clrScheme>"
        '<a:fontScheme name="Seraph">'
        '<a:majorFont><a:latin typeface="Calibri"/><a:ea typeface=""/><a:cs typeface=""/></a:majorFont>'
        '<a:minorFont><a:latin typeface="Calibri"/><a:ea typeface=""/><a:cs typeface=""/></a:minorFont>'
        "</a:fontScheme>"
        '<a:fmtScheme name="Seraph">'
        '<a:fillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
        '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
        '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:fillStyleLst>'
        '<a:lnStyleLst><a:ln w="6350"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>'
        '<a:ln w="12700"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>'
        '<a:ln w="19050"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln></a:lnStyleLst>'
        '<a:effectStyleLst><a:effectStyle><a:effectLst/></a:effectStyle>'
        '<a:effectStyle><a:effectLst/></a:effectStyle>'
        '<a:effectStyle><a:effectLst/></a:effectStyle></a:effectStyleLst>'
        '<a:bgFillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
        '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
        '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:bgFillStyleLst>'
        "</a:fmtScheme>"
        "</a:themeElements><a:objectDefaults/></a:theme>"
    )


def _slide_rels_xml(notes_index: int | None) -> str:
    rels = [
        f'<Relationship Id="rId1" Type="{_NS_OD_REL}/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
    ]
    if notes_index is not None:
        rels.append(
            f'<Relationship Id="rId2" Type="{_NS_OD_REL}/notesSlide" Target="../notesSlides/notesSlide{notes_index}.xml"/>'
        )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_NS_REL}">' + "".join(rels) + "</Relationships>"
    )


def _notes_rels_xml(slide_index: int) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_NS_REL}">'
        f'<Relationship Id="rId1" Type="{_NS_OD_REL}/slide" Target="../slides/slide{slide_index}.xml"/>'
        f'<Relationship Id="rId2" Type="{_NS_OD_REL}/notesMaster" Target="../notesMasters/notesMaster1.xml"/>'
        "</Relationships>"
    )


def _write_deterministic_entry(zf: zipfile.ZipFile, name: str, content: str) -> None:
    info = zipfile.ZipInfo(filename=name, date_time=FIXED_ZIP_TIMESTAMP)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 0
    info.external_attr = 0o600 << 16
    zf.writestr(info, content.encode("utf-8"))


def pptx(
    spec: DocumentBuildSpec,
    semantic: Sequence[tuple[str, object]] | None = None,
) -> bytes:
    """Render a validated ``DocumentBuildSpec`` as a deterministic bounded ``.pptx`` archive."""
    del semantic  # Structured rendering uses the validated spec directly.
    if spec.kind == "table_workbook":
        raise ValueError("document_pptx_table_workbook_unsupported")

    # Validate text safety across every string in the deck before building XML.
    text_content(spec.title)
    labels = {citation.source_ref: citation.label for citation in spec.citations}
    spec_sha256 = hashlib.sha256(canonical_spec(spec)).hexdigest()

    is_compact = spec.style_preset == "compact"
    body_size = 1500 if is_compact else 1800
    heading_size = 2400 if is_compact else 2800
    table_font_size = 1000 if is_compact else 1200

    slide_count = 1 + len(spec.sections) + len(spec.tables) + 1
    if slide_count > MAX_SLIDES:
        raise ValueError("document_pptx_slide_bound")

    slides: list[_SlidePart] = []
    next_slide = 1
    next_notes = 1

    # 1. Title slide
    title_shapes = _textbox_xml(
        2,
        "Deck Title",
        x=914_400,
        y=1_828_800,
        cx=10_363_200,
        cy=1_828_800,
        anchor="b",
        paragraphs=[
            _paragraph_xml(
                spec.title,
                font_size_hundredths=4000 if is_compact else 4400,
                bold=True,
                color_hex="111827",
                space_after_pts=800,
            ),
        ],
    ) + _textbox_xml(
        3,
        "Deck Provenance Subtitle",
        x=914_400,
        y=3_886_200,
        cx=10_363_200,
        cy=1_371_600,
        anchor="t",
        paragraphs=[
            _paragraph_xml(
                f"Prepared by {PPTX_CREATOR} · {len(spec.sections)} section(s) · "
                f"{len(spec.tables)} table(s) · {len(spec.citations)} citation(s)",
                font_size_hundredths=1600,
                color_hex="4B5563",
                space_after_pts=300,
            ),
            _paragraph_xml(
                f"Spec SHA-256: {spec_sha256[:16]}… · Style: {spec.style_preset}",
                font_size_hundredths=1300,
                color_hex="6B7280",
                space_after_pts=0,
            ),
        ],
    )
    slides.append(_SlidePart(next_slide, _wrap_slide(title_shapes), None, None))
    next_slide += 1

    # 2. Section bullet slides + speaker notes
    for section in spec.sections:
        bullet_paragraphs = [
            _paragraph_xml(
                paragraph,
                font_size_hundredths=body_size,
                bullet=True,
                space_after_pts=300,
            )
            for paragraph in section.paragraphs
        ] or [
            _paragraph_xml(
                "(No body items)",
                font_size_hundredths=body_size,
                color_hex="6B7280",
                space_after_pts=0,
            )
        ]
        shapes = _textbox_xml(
            2,
            f"Section Heading {next_slide}",
            x=685_800,
            y=457_200,
            cx=10_820_400,
            cy=822_960,
            paragraphs=[
                _paragraph_xml(
                    section.heading,
                    font_size_hundredths=heading_size,
                    bold=True,
                    color_hex="111827",
                    space_after_pts=0,
                )
            ],
        ) + _textbox_xml(
            3,
            f"Section Body {next_slide}",
            x=685_800,
            y=1_463_040,
            cx=10_820_400,
            cy=4_800_600,
            paragraphs=bullet_paragraphs,
        )
        notes_lines = [f"Section: {section.heading}"]
        if section.citation_refs:
            notes_lines.append("Citations:")
            for ref in section.citation_refs:
                notes_lines.append(f"- {labels[ref]}: {ref}")
        else:
            notes_lines.append("No citations attached to this section.")
        notes_lines.append(f"Spec SHA-256: {spec_sha256}")
        slides.append(
            _SlidePart(
                next_slide,
                _wrap_slide(shapes),
                next_notes,
                _wrap_notes(notes_lines),
            )
        )
        next_slide += 1
        next_notes += 1

    # 3. Table slides
    for table in spec.tables:
        if not isinstance(table, ReportTable):
            raise ValueError("document_report_table_required")
        shapes = _textbox_xml(
            2,
            f"Table Heading {next_slide}",
            x=685_800,
            y=457_200,
            cx=10_820_400,
            cy=731_520,
            paragraphs=[
                _paragraph_xml(
                    table.title,
                    font_size_hundredths=heading_size,
                    bold=True,
                    color_hex="111827",
                    space_after_pts=0,
                )
            ],
        ) + _table_xml(
            3,
            f"Table {next_slide}",
            table,
            x=685_800,
            y=1_371_600,
            cx=10_820_400,
            cy=4_800_600,
            font_size_hundredths=table_font_size,
        )
        notes_idx: int | None = None
        notes_body: str | None = None
        if table.citation_refs:
            notes_idx = next_notes
            next_notes += 1
            notes_lines = [f"Table: {table.title}", "Citations:"]
            notes_lines.extend(f"- {labels[ref]}: {ref}" for ref in table.citation_refs)
            notes_body = _wrap_notes(notes_lines)
        slides.append(_SlidePart(next_slide, _wrap_slide(shapes), notes_idx, notes_body))
        next_slide += 1

    # 4. Dedicated Sources & Provenance slide
    source_paragraphs = [
        _paragraph_xml(
            f"{citation.label}: {citation.source_ref}",
            font_size_hundredths=1300 if is_compact else 1500,
            bullet=True,
            space_after_pts=250,
        )
        for citation in spec.citations
    ] or [
        _paragraph_xml(
            "No external citations declared.",
            font_size_hundredths=body_size,
            color_hex="6B7280",
            space_after_pts=300,
        )
    ]
    source_paragraphs.extend(
        [
            _paragraph_xml(
                f"Creator: {PPTX_CREATOR} | Kind: {spec.kind} | Style: {spec.style_preset}",
                font_size_hundredths=1200,
                color_hex="4B5563",
                space_after_pts=150,
            ),
            _paragraph_xml(
                f"Canonical spec SHA-256: {spec_sha256}",
                font_size_hundredths=1200,
                color_hex="4B5563",
                space_after_pts=0,
            ),
        ]
    )
    sources_shapes = _textbox_xml(
        2,
        "Sources & Provenance Heading",
        x=685_800,
        y=457_200,
        cx=10_820_400,
        cy=822_960,
        paragraphs=[
            _paragraph_xml(
                "Sources & Provenance",
                font_size_hundredths=heading_size,
                bold=True,
                color_hex="111827",
                space_after_pts=0,
            )
        ],
    ) + _textbox_xml(
        3,
        "Sources & Provenance Body",
        x=685_800,
        y=1_463_040,
        cx=10_820_400,
        cy=4_800_600,
        paragraphs=source_paragraphs,
    )
    slides.append(_SlidePart(next_slide, _wrap_slide(sources_shapes), None, None))

    target = BytesIO()
    with zipfile.ZipFile(target, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        _write_deterministic_entry(zf, "[Content_Types].xml", _content_types_xml(slides))
        _write_deterministic_entry(zf, "_rels/.rels", _package_rels_xml())
        _write_deterministic_entry(zf, "docProps/core.xml", _core_props_xml(spec, spec_sha256))
        _write_deterministic_entry(zf, "ppt/presentation.xml", _presentation_xml(slides))
        _write_deterministic_entry(zf, "ppt/_rels/presentation.xml.rels", _presentation_rels_xml(slides))
        _write_deterministic_entry(zf, "ppt/slideMasters/slideMaster1.xml", _slide_master_xml())
        _write_deterministic_entry(zf, "ppt/slideMasters/_rels/slideMaster1.xml.rels", _slide_master_rels_xml())
        _write_deterministic_entry(zf, "ppt/notesMasters/notesMaster1.xml", _notes_master_xml())
        _write_deterministic_entry(zf, "ppt/notesMasters/_rels/notesMaster1.xml.rels", _notes_master_rels_xml())
        _write_deterministic_entry(zf, "ppt/slideLayouts/slideLayout1.xml", _slide_layout_xml())
        _write_deterministic_entry(zf, "ppt/slideLayouts/_rels/slideLayout1.xml.rels", _slide_layout_rels_xml())
        _write_deterministic_entry(zf, "ppt/theme/theme1.xml", _theme_xml())
        for slide in slides:
            _write_deterministic_entry(zf, f"ppt/slides/slide{slide.slide_index}.xml", slide.slide_xml)
            _write_deterministic_entry(
                zf,
                f"ppt/slides/_rels/slide{slide.slide_index}.xml.rels",
                _slide_rels_xml(slide.notes_index),
            )
            if slide.notes_index is not None and slide.notes_xml is not None:
                _write_deterministic_entry(
                    zf,
                    f"ppt/notesSlides/notesSlide{slide.notes_index}.xml",
                    slide.notes_xml,
                )
                _write_deterministic_entry(
                    zf,
                    f"ppt/notesSlides/_rels/notesSlide{slide.notes_index}.xml.rels",
                    _notes_rels_xml(slide.slide_index),
                )

    payload = target.getvalue()
    if not 0 < len(payload) <= MAX_FILE_BYTES:
        raise ValueError("document_pptx_byte_bound")
    return payload
