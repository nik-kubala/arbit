"""Bezpečný čistý stdlib XLSX export/import pre jednotnú Review Queue (Wave 1 C10).

Nevyžaduje externé knižnice (`openpyxl` nie je v `requirements.txt`): pracuje priamo
s OOXML ZIP/XML štruktúrou so striktnou ochranou proti nedôveryhodným vstupom:
- odmietne makrá (`vbaProject.bin`, `activeX`, `macroEnabled`),
- odmietne externé odkazy (`externalLinks`, `TargetMode="External"`),
- odmietne DTD/XXE (`<!DOCTYPE`, `<!ENTITY`),
- odmietne vzorce vrátane uložených (cached) výsledkov vzorcov (`<f>` elementy aj hodnoty
  začínajúce na `=`),
- odmietne ZIP/decompression bomby (max 10 MiB komprimovane, 32 MiB dekomprimovane,
  max 100 položiek, max kompresný pomer 100×),
- pri exporte escapuje spreadsheet injection (texty začínajúce `=`, `+`, `-`, `@`, `\t`, `\r`
  dostanú bezpečný prefix `'`).
"""
from __future__ import annotations

import io
import re
import zipfile
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape as _xml_escape
from typing import Any, Mapping, Sequence

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

MAX_COMPRESSED_BYTES = 10 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 32 * 1024 * 1024
MAX_ZIP_ENTRIES = 100
MAX_COMPRESSION_RATIO = 100.0
MAX_ROWS = 50_000

IMMUTABLE_COLUMNS: tuple[str, ...] = (
    "proposal_id",
    "decision_revision",
    "category",
    "entity_type",
    "sport",
    "competition",
    "bookmaker",
    "source",
    "native_identifiers",
    "raw_labels",
    "suggested_canonical",
    "alternative_candidates",
    "existing_evidence",
    "reason",
    "fixture_examples",
    "current_status",
    "observation_count",
    "impact_score",
)

EDITABLE_COLUMNS: tuple[str, ...] = (
    "decision",
    "corrected_canonical",
    "research_evidence",
    "reviewer_notes",
)

ALL_COLUMNS: tuple[str, ...] = IMMUTABLE_COLUMNS + EDITABLE_COLUMNS

_INJECTION_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_COL_REF_RE = re.compile(r"^([A-Z]+)(\d+)$")
_NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


class UnsafeSpreadsheetError(ValueError):
    """Vyvolaná pri porušení bezpečnostných pravidiel importovaného XLSX súboru."""


def escape_spreadsheet_cell(value: Any) -> str:
    """Escapuje bunku proti formula/CSV injection a odstráni riadiace znaky XML."""
    if value is None:
        return ""
    s = str(value)
    # Odstráň neplatné XML 1.0 riadiace znaky okrem \t, \n, \r
    s = "".join(ch for ch in s if ch in ("\t", "\n", "\r") or ord(ch) >= 0x20)
    if s and s[0] in _INJECTION_PREFIXES:
        s = "'" + s
    return s


def _col_letter(idx: int) -> str:
    """0-based index -> Excel písmeno stĺpca (0->A, 25->Z, 26->AA)."""
    out = []
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(65 + rem))
    return "".join(reversed(out))


def _col_index(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _sheet_xml(rows: Sequence[Sequence[tuple[str, int]]]) -> bytes:
    """Vytvorí `xl/worksheets/sheetN.xml` s inline strings (`t="inlineStr"`)."""
    parts = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        f'<worksheet xmlns="{_NS_MAIN}">',
        '<sheetViews><sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        '</sheetView></sheetViews>',
        "<sheetData>",
    ]
    for r_idx, row in enumerate(rows, start=1):
        parts.append(f'<row r="{r_idx}">')
        for c_idx, (val, style_id) in enumerate(row):
            ref = f"{_col_letter(c_idx)}{r_idx}"
            esc = _xml_escape(val)
            parts.append(
                f'<c r="{ref}" s="{style_id}" t="inlineStr"><is><t xml:space="preserve">{esc}</t></is></c>'
            )
        parts.append("</row>")
    parts.append("</sheetData></worksheet>")
    return "".join(parts).encode("utf-8")


_STYLES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    f'<styleSheet xmlns="{_NS_MAIN}">'
    '<fonts count="3">'
    '<font><sz val="11"/><name val="Calibri"/></font>'
    '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>'
    '<font><b/><sz val="11"/><color rgb="FF111827"/><name val="Calibri"/></font>'
    '</fonts>'
    '<fills count="5">'
    '<fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill>'
    '<fill><patternFill patternType="solid"><fgColor rgb="FF1F2937"/></patternFill></fill>'
    '<fill><patternFill patternType="solid"><fgColor rgb="FFFEF3C7"/></patternFill></fill>'
    '<fill><patternFill patternType="solid"><fgColor rgb="FFF3F4F6"/></patternFill></fill>'
    '</fills>'
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="5">'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'          # 0: plain
    '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>'  # 1: immutable header
    '<xf numFmtId="0" fontId="2" fillId="3" borderId="0" xfId="0" applyFont="1" applyFill="1"/>'  # 2: editable header
    '<xf numFmtId="0" fontId="0" fillId="4" borderId="0" xfId="0" applyFill="1"/>'                # 3: immutable data
    '<xf numFmtId="0" fontId="0" fillId="3" borderId="0" xfId="0" applyFill="1"/>'                # 4: editable data
    '</cellXfs>'
    '</styleSheet>'
).encode("utf-8")

_CONTENT_TYPES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
    '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
    '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
    '</Types>'
).encode("utf-8")

_ROOT_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
    '</Relationships>'
).encode("utf-8")

_WORKBOOK_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    f'<workbook xmlns="{_NS_MAIN}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
    '<sheets>'
    '<sheet name="Review_Queue" sheetId="1" r:id="rId1"/>'
    '<sheet name="Navod" sheetId="2" r:id="rId2"/>'
    '</sheets>'
    '</workbook>'
).encode("utf-8")

_WORKBOOK_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
    '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
    '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
    '</Relationships>'
).encode("utf-8")


def export_proposals_xlsx(rows: Sequence[Mapping[str, Any]]) -> bytes:
    """Vygeneruje čitateľný `.xlsx` súbor s hárkami `Review_Queue` a `Navod`."""
    header: list[tuple[str, int]] = []
    for col in IMMUTABLE_COLUMNS:
        header.append((col, 1))
    for col in EDITABLE_COLUMNS:
        header.append((col, 2))

    sheet1_rows: list[list[tuple[str, int]]] = [header]
    for r in rows:
        out_row: list[tuple[str, int]] = []
        for col in IMMUTABLE_COLUMNS:
            out_row.append((escape_spreadsheet_cell(r.get(col, "")), 3))
        for col in EDITABLE_COLUMNS:
            out_row.append((escape_spreadsheet_cell(r.get(col, "")), 4))
        sheet1_rows.append(out_row)

    guide_rows: list[list[tuple[str, int]]] = [
        [("Sekcia", 1), ("Popis a povolené hodnoty", 1)],
        [("Nemenné stĺpce (sivé)", 3), (
            "proposal_id, decision_revision, category, entity_type, sport, competition, bookmaker, "
            "source, native_identifiers, raw_labels, suggested_canonical, alternative_candidates, "
            "existing_evidence, reason, fixture_examples, current_status, observation_count, impact_score — "
            "NEUPRAVUJTE; import ich overuje proti databáze a nikdy neprepisuje pozorované kurzy.", 0)],
        [("Upraviteľné stĺpce (žlté)", 4), (
            "decision, corrected_canonical, research_evidence, reviewer_notes. "
            "Prázdny stĺpec decision = ponechať nevyriešené (čiastočné vyplnenie je povolené).", 0)],
        [("Povolené rozhodnutia: identity", 3), (
            "approve | reject | correct (vyžaduje corrected_canonical) | distinct | defer | quarantine | revoke", 0)],
        [("Povolené rozhodnutia: market_classification", 3), (
            "approve | reject | correct (vyžaduje corrected_canonical) | defer", 0)],
        [("Povolené rozhodnutia: odds_anomaly", 3), (
            "confirm_genuine | reject_false_arb | defer | quarantine (kurzy sa nikdy ručne neprepisujú!)", 0)],
        [("Bezpečnosť", 3), (
            "Nepoužívajte vzorce (=...), makrá ani externé odkazy — import ich z bezpečnostných dôvodov odmietne.", 0)],
    ]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES_XML)
        zf.writestr("_rels/.rels", _ROOT_RELS_XML)
        zf.writestr("xl/workbook.xml", _WORKBOOK_XML)
        zf.writestr("xl/_rels/workbook.xml.rels", _WORKBOOK_RELS_XML)
        zf.writestr("xl/styles.xml", _STYLES_XML)
        zf.writestr("xl/worksheets/sheet1.xml", _sheet_xml(sheet1_rows))
        zf.writestr("xl/worksheets/sheet2.xml", _sheet_xml(guide_rows))
    return buf.getvalue()


def _check_xml_safe(raw: bytes, member_name: str) -> None:
    head = raw[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
        raise UnsafeSpreadsheetError(f"xml_dtd_forbidden:{member_name}")


def _read_zip_safe(zf: zipfile.ZipFile, name: str, max_bytes: int = MAX_UNCOMPRESSED_BYTES) -> bytes:
    info = zf.getinfo(name)
    if info.file_size > max_bytes:
        raise UnsafeSpreadsheetError(f"entry_too_large:{name}")
    data = zf.read(name)
    if len(data) > max_bytes:
        raise UnsafeSpreadsheetError(f"entry_too_large:{name}")
    return data


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def parse_proposals_xlsx(raw_bytes: bytes) -> list[dict[str, Any]]:
    """Bezpečne načíta hárok `Review_Queue` (alebo prvý pracovný hárok) z XLSX.

    Vyhodí `UnsafeSpreadsheetError` pri:
    - prekročení veľkosti / ZIP bombe,
    - prítomnosti makier alebo externých odkazov,
    - DTD/XXE deklaráciách,
    - akomkoľvek vzorci (`<f>`) vrátane cached hodnoty alebo bunky začínajúcej na `=`,
    - neplatnej schéme hlavičky.
    """
    if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
        raise UnsafeSpreadsheetError("empty_file")
    if len(raw_bytes) > MAX_COMPRESSED_BYTES:
        raise UnsafeSpreadsheetError("file_too_large")

    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes), "r")
    except zipfile.BadZipFile as exc:
        raise UnsafeSpreadsheetError("invalid_xlsx_zip") from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise UnsafeSpreadsheetError("too_many_zip_entries")
        total_uncompressed = 0
        for info in infos:
            lname = info.filename.lower()
            if ".." in info.filename or info.filename.startswith("/"):
                raise UnsafeSpreadsheetError(f"invalid_zip_path:{info.filename}")
            if ("vbaproject" in lname or lname.endswith(".bin")
                    or "activex" in lname or "macros" in lname):
                raise UnsafeSpreadsheetError(f"macros_forbidden:{info.filename}")
            if "externallink" in lname:
                raise UnsafeSpreadsheetError(f"external_links_forbidden:{info.filename}")
            total_uncompressed += info.file_size
            if total_uncompressed > MAX_UNCOMPRESSED_BYTES:
                raise UnsafeSpreadsheetError("decompression_bomb_limit")
            if info.compress_size > 0 and (info.file_size / info.compress_size) > MAX_COMPRESSION_RATIO:
                raise UnsafeSpreadsheetError(f"compression_ratio_exceeded:{info.filename}")

        names = set(zf.namelist())
        if "[Content_Types].xml" in names:
            ct = _read_zip_safe(zf, "[Content_Types].xml")
            _check_xml_safe(ct, "[Content_Types].xml")
            if b"macroEnabled" in ct or b"vbaProject" in ct or b"externalLink" in ct:
                raise UnsafeSpreadsheetError("macros_or_external_links_in_content_types")

        # Kontrola všetkých .rels súborov na TargetMode="External"
        for name in names:
            if name.lower().endswith(".rels"):
                rraw = _read_zip_safe(zf, name)
                _check_xml_safe(rraw, name)
                if b'TargetMode="External"' in rraw or b"TargetMode='External'" in rraw:
                    raise UnsafeSpreadsheetError(f"external_relationship_forbidden:{name}")

        # Zisti sharedStrings (ak Excel súbor uložil zdieľané reťazce)
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_raw = _read_zip_safe(zf, "xl/sharedStrings.xml")
            _check_xml_safe(ss_raw, "xl/sharedStrings.xml")
            try:
                ss_root = ET.fromstring(ss_raw)
            except ET.ParseError as exc:
                raise UnsafeSpreadsheetError("invalid_shared_strings_xml") from exc
            for si in ss_root:
                if _local_tag(si.tag) != "si":
                    continue
                pieces = [el.text or "" for el in si.iter() if _local_tag(el.tag) == "t"]
                shared_strings.append("".join(pieces))

        # Nájdi cieľový hárok (`Review_Queue` alebo prvý hárok)
        sheet_path = "xl/worksheets/sheet1.xml"
        if "xl/workbook.xml" in names:
            wb_raw = _read_zip_safe(zf, "xl/workbook.xml")
            _check_xml_safe(wb_raw, "xl/workbook.xml")
            if b"externalReferences" in wb_raw:
                raise UnsafeSpreadsheetError("external_references_forbidden")
            try:
                wb_root = ET.fromstring(wb_raw)
            except ET.ParseError as exc:
                raise UnsafeSpreadsheetError("invalid_workbook_xml") from exc
            rel_targets: dict[str, str] = {}
            if "xl/_rels/workbook.xml.rels" in names:
                wr = ET.fromstring(_read_zip_safe(zf, "xl/_rels/workbook.xml.rels"))
                for rel in wr:
                    rid = rel.attrib.get("Id")
                    tgt = rel.attrib.get("Target")
                    if rid and tgt:
                        # Absolútne ciele sú od koreňa ZIP balíka, relatívne od xl/workbook.xml.
                        rel_targets[rid] = tgt.removeprefix("/") if tgt.startswith(("/", "xl/")) else f"xl/{tgt}"
            chosen = None
            first = None
            for sh in wb_root.iter():
                if _local_tag(sh.tag) != "sheet":
                    continue
                sname = sh.attrib.get("name", "")
                rid = None
                for k, v in sh.attrib.items():
                    if k.endswith("}id") or k == "r:id":
                        rid = v
                        break
                target = rel_targets.get(rid or "")
                if target and first is None:
                    first = target
                if sname == "Review_Queue" and target:
                    chosen = target
                    break
            if chosen:
                sheet_path = chosen
            elif first:
                sheet_path = first

        if sheet_path not in names:
            raise UnsafeSpreadsheetError(f"worksheet_missing:{sheet_path}")

        sh_raw = _read_zip_safe(zf, sheet_path)
        _check_xml_safe(sh_raw, sheet_path)
        try:
            sh_root = ET.fromstring(sh_raw)
        except ET.ParseError as exc:
            raise UnsafeSpreadsheetError("invalid_worksheet_xml") from exc

        matrix: list[tuple[int, dict[int, str]]] = []
        for row_el in sh_root.iter():
            if _local_tag(row_el.tag) != "row":
                continue
            if len(matrix) >= MAX_ROWS:
                raise UnsafeSpreadsheetError("too_many_rows")
            r_num = int(row_el.attrib.get("r") or (len(matrix) + 1))
            row_vals: dict[int, str] = {}
            auto_col = 0
            for cell in row_el:
                if _local_tag(cell.tag) != "c":
                    continue
                ref = cell.attrib.get("r", "")
                m = _COL_REF_RE.match(ref)
                c_idx = _col_index(m.group(1)) if m else auto_col
                auto_col = c_idx + 1
                ctype = cell.attrib.get("t", "")
                val = ""
                for child in cell:
                    ctag = _local_tag(child.tag)
                    if ctag == "f":
                        # Odmietni každý vzorec aj s cached hodnotou!
                        raise UnsafeSpreadsheetError(f"formula_not_allowed:{ref or r_num}")
                    elif ctag == "is":
                        val = "".join(el.text or "" for el in child.iter() if _local_tag(el.tag) == "t")
                    elif ctag == "v":
                        raw_v = child.text or ""
                        if ctype == "s":
                            try:
                                val = shared_strings[int(raw_v)]
                            except (ValueError, IndexError) as exc:
                                raise UnsafeSpreadsheetError(f"invalid_shared_string_ref:{ref}") from exc
                        elif ctype == "b":
                            val = "true" if raw_v == "1" else "false"
                        else:
                            val = raw_v
                # Odmietni aj priamy textový vzorec začínajúci na '=' (okrem nášho escape prefixu "'=")
                if val.lstrip().startswith("="):
                    raise UnsafeSpreadsheetError(f"formula_text_not_allowed:{ref or r_num}")
                # Odstráň jeden úvodný escape apostrof pridaný pri exporte
                if len(val) >= 2 and val[0] == "'" and val[1] in _INJECTION_PREFIXES:
                    val = val[1:]
                row_vals[c_idx] = val
            matrix.append((r_num, row_vals))

    if not matrix:
        raise UnsafeSpreadsheetError("empty_worksheet")

    _, hdr_map = matrix[0]
    headers = {c_idx: val.strip() for c_idx, val in hdr_map.items() if val.strip()}
    required = {"proposal_id", "decision_revision", "category", "decision"}
    if not required.issubset(set(headers.values())):
        missing = sorted(required - set(headers.values()))
        raise UnsafeSpreadsheetError(f"missing_required_columns:{','.join(missing)}")

    parsed_rows: list[dict[str, Any]] = []
    for r_num, row_map in matrix[1:]:
        rec = {col_name: row_map.get(c_idx, "").strip() for c_idx, col_name in headers.items()}
        if not any(rec.values()):
            continue
        rec["_row_num"] = r_num
        parsed_rows.append(rec)
    return parsed_rows
