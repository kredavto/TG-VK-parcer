"""Выгрузка результатов в CSV, XLSX и JSON."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

#: Технические поля, которые не нужны в выгрузке: оценка достоверности,
#: число вхождений и число источников. Убираются из всех форматов.
EXCLUDED_FIELDS = ("score", "occurrences", "source_count")

CONTACT_FIELDS = [
    "kind",
    "normalized",
    "display",
    "name",
    "platform",
    "tg_username",
    "tg_user_id",
    "company",
    "website",
    "source_titles",
    "origin_chats",
    "first_seen",
    "last_seen",
]

HIT_FIELDS = [
    "kind",
    "value",
    "display",
    "name",
    "platform",
    "source_platform",
    "source_key",
    "source_title",
    "source_url",
    "item_kind",
    "item_url",
    "author",
    "published_at",
    "context",
    "text",
]


def _write_csv(path: Path, rows: list[dict[str, Any]], fields: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in fields})
    return path


def export_csv(path: str | Path, contacts: list[dict[str, Any]], hits: list[dict[str, Any]]) -> list[Path]:
    """Пишет два файла: контакты и найденные места.

    Имя задаётся аргументом path: «out.csv» -> out.csv + out_hits.csv,
    «contacts.csv» -> contacts.csv + hits.csv.
    """
    base = Path(path)
    if base.suffix.lower() != ".csv":
        base = base / "contacts.csv"
    base.parent.mkdir(parents=True, exist_ok=True)

    contacts_path = base
    if base.name == "contacts.csv":
        hits_path = base.parent / "hits.csv"
    else:
        hits_path = base.with_name(f"{base.stem}_hits.csv")

    _write_csv(contacts_path, contacts, CONTACT_FIELDS)
    _write_csv(hits_path, hits, HIT_FIELDS)
    return [contacts_path, hits_path]


def export_json(path: str | Path, contacts: list[dict[str, Any]], hits: list[dict[str, Any]]) -> Path:
    """Пишет один JSON-файл с разделами contacts и hits."""
    target = Path(path)
    if target.suffix.lower() != ".json":
        target = target / "contacts.json"
    target.parent.mkdir(parents=True, exist_ok=True)

    def clean(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Убирает технические поля из всех форматов выгрузки."""
        return [
            {key: value for key, value in row.items() if key not in EXCLUDED_FIELDS}
            for row in rows
        ]

    target.write_text(
        json.dumps(
            {"contacts": clean(contacts), "hits": clean(hits)},
            ensure_ascii=False,
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    return target


def _xlsx_target(path: str | Path) -> Path:
    target = Path(path)
    if target.suffix.lower() not in {".xlsx", ".xlsm"}:
        target = target / "contacts.xlsx"
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _build_workbook(sheets: list[tuple[str, list[dict[str, Any]], list[str]]]):
    """Книга с листами (название, строки, колонки) и общим оформлением."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    workbook = Workbook()
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", start_color="2F5597")

    def add_sheet(title: str, rows: list[dict[str, Any]], fields: list[str]) -> None:
        sheet = workbook.create_sheet(title=title)
        sheet.append(fields)
        for cell in sheet[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(vertical="center")
        for row in rows:
            sheet.append([row.get(field, "") for field in fields])
        sheet.freeze_panes = "A2"
        for index, field in enumerate(fields, start=1):
            width = max(len(field) + 2, 14)
            if field in {"context", "text"}:
                width = 60
            elif field in {"display", "value", "source_title", "item_url", "source_url"}:
                width = 34
            elif field == "source_titles":
                width = 50
            elif field in {"company", "website"}:
                width = 30
            elif field in {"tg_username", "tg_user_id"}:
                width = 22
            sheet.column_dimensions[get_column_letter(index)].width = min(width, 70)
        sheet.auto_filter.ref = sheet.dimensions

    workbook.remove(workbook.active)
    for title, rows, fields in sheets:
        add_sheet(title, rows, fields)
    return workbook


def export_xlsx(path: str | Path, contacts: list[dict[str, Any]], hits: list[dict[str, Any]]) -> Path:
    """Пишет Excel-книгу с листами «Контакты» и «Найденные места»."""
    target = _xlsx_target(path)
    workbook = _build_workbook(
        [
            ("Контакты", contacts, CONTACT_FIELDS),
            ("Найденные места", hits, HIT_FIELDS),
        ]
    )
    workbook.save(target)
    return target


def export_xlsx_sheets(
    path: str | Path,
    sheets: list[tuple[str, list[dict[str, Any]]]],
    hits: list[dict[str, Any]] | None = None,
) -> Path:
    """Книга с листами по видам контактов.

    sheets — список пар (название листа, строки); колонки у всех листов
    одинаковые (CONTACT_FIELDS). Лист «Найденные места» добавляется последним,
    если передан hits.
    """
    target = _xlsx_target(path)
    plan = [(title, rows, CONTACT_FIELDS) for title, rows in sheets]
    if hits is not None:
        plan.append(("Найденные места", hits, HIT_FIELDS))
    workbook = _build_workbook(plan)
    workbook.save(target)
    return target


def export(path: str | Path, contacts: list[dict[str, Any]], hits: list[dict[str, Any]], fmt: str = "xlsx") -> list[Path]:
    """Универсальная точка входа: выбирает формат по расширению или по fmt."""
    suffix = Path(path).suffix.lower()
    if suffix in {".csv"}:
        return export_csv(path, contacts, hits)
    if suffix == ".json":
        return [export_json(path, contacts, hits)]
    if suffix in {".xlsx", ".xlsm"}:
        return [export_xlsx(path, contacts, hits)]
    if fmt == "csv":
        return export_csv(path, contacts, hits)
    if fmt == "json":
        return [export_json(path, contacts, hits)]
    return [export_xlsx(path, contacts, hits)]
