"""Write the existing report rows in separate, independently filterable sections."""
import io

import pandas as pd
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.hyperlink import Hyperlink
from openpyxl.worksheet.table import Table, TableStyleInfo



INK = "24392F"
FOREST = "234B39"
MOSS = "55705E"
PALE = "E7EFE8"
PAPER = "F4F7F4"
AMBER = "FFF2DD"
AMBER_INK = "70451A"
WHITE = "FFFFFF"

DASH_GROUPS = (
    ("Скорость ответа", ("Первый ответ ≤10 рабочих мин",)),
    ("Жалобы", ("Жалобы", "Переданы в ресторан", "Решённые")),
    ("Прощание с Гостем", ("Тикетов для проверки прощания", "Тикетов с прощанием", "Прощания")),
)
EMPLOYEE_GROUPS = (
    ("Нагрузка", ("Обращений", "Первых ответов", "Последующих ответов")),
    ("Скорость ответа", ("Среднее время ответа, мин", "Среднее время первого ответа, мин",
                          "Среднее ожидание следующего ответа, мин", "Из них ≤10 мин",
                          "Ответ дольше 10 мин (обращений)", "Без ответа")),
    ("Жалобы", ("Жалоб", "Передано в ресторан", "Решены")),
)
EMPLOYEE_LABELS = {
    "Из них ≤10 мин": "Первых ответов в пределах 10 рабочих минут",
    "Среднее ожидание следующего ответа, мин": "Среднее время повторного ответа, мин",
    "Решены": "Решённые жалобы",
    "Решено": "Решено по первичной сверке",
}


def _block(sheet, row, start, end, value, *, fill=None, color=INK, size=11,
           bold=False, align="left", fmt=None, underlined=False):
    if start < end:
        sheet.merge_cells(start_row=row, end_row=row, start_column=start, end_column=end)
    cell = sheet.cell(row, start, "—" if value is None else value)
    if cell.data_type == "f":
        cell.data_type = "s"
    cell.font = Font(name="Calibri", color=color, size=size, bold=bold,
                     underline="single" if underlined else None)
    if fill:
        # Set the fill on every cell. Some Excel viewers don't extend the
        # anchor's fill across a merged region.
        for col in range(start, end + 1):
            sheet.cell(row, col).fill = PatternFill("solid", fgColor=fill)
    cell.alignment = Alignment(horizontal=align, vertical="center", wrap_text=True,
                               indent=1 if align == "left" else 0)
    if fmt:
        cell.number_format = fmt
    return cell


def _setup(sheet, title, caption, last, *, width=None):
    sheet.sheet_view.showGridLines = False
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.sheet_properties.tabColor = FOREST
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 1
    if width:
        for i in range(1, last + 1):
            sheet.column_dimensions[get_column_letter(i)].width = width
    _block(sheet, 2, 1, last, title, fill=FOREST, color=WHITE, size=20, bold=True)
    _block(sheet, 3, 1, last, caption, fill=PALE, color=INK, size=11)
    sheet.row_dimensions[2].height = 36
    sheet.row_dimensions[3].height = 24


def _link(sheet, row, start, end, label, tab):
    cell = _block(sheet, row, start, end, label, fill=PALE, color=FOREST,
                  align="center", bold=True, underlined=True)
    cell.hyperlink = Hyperlink(ref=cell.coordinate, location=f"'{tab}'!A1", display=label)


def _number_format(unit):
    if unit == "%":
        return '0.0"%"'  # Source values are already in percent points.
    if unit == "раб. мин":
        return "0.0"
    return "#,##0"


def _dashboard(sheet, rows, period, available):
    _setup(sheet, "ОС контроль • Дашборд", f"{period}   |   Санкт-Петербург и Тюмень", 14)
    for i in range(1, 15):
        sheet.column_dimensions[get_column_letter(i)].width = 2.7 if i % 3 == 0 else 12
    by_name = {r["Показатель"]: r for r in rows}
    cards = (
        ("Обращений", "Обращения"),
        ("Среднее время ответа", "Среднее время\nответа"),
        ("Среднее время первого ответа", "Первый ответ\nв среднем"),
        ("Среднее время повторного ответа", "Повторный ответ\nв среднем"),
        ("Без ответа", "Без ответа"),
    )
    for n, (key, caption) in enumerate(cards):
        start, end = n * 3 + 1, n * 3 + 2
        row = by_name.pop(key, {})
        value = row.get("Значение")
        unit = row.get("Единица") or ""
        is_alert = key == "Без ответа" and bool(value)
        bg, dark = (AMBER, AMBER_INK) if is_alert else (PALE, FOREST)
        _block(sheet, 5, start, end, caption, fill=bg, color=dark, bold=True, align="center")
        _block(sheet, 6, start, end, value, fill=bg, color=dark, size=23,
               bold=True, align="center", fmt=_number_format(unit))
        _block(sheet, 7, start, end, unit, fill=bg, color=dark, size=10, align="center")
    for row, height in ((5, 33), (6, 36), (7, 18), (9, 25), (11, 24), (12, 21)):
        sheet.row_dimensions[row].height = height
    for start, end, tab in ((1, 3, "По сотрудникам"), (4, 6, "Скорость ответа"),
                            (7, 10, "Решённость жалоб"), (11, 14, "Требует внимания")):
        if tab in available:
            _link(sheet, 9, start, end, tab, tab)
    _block(sheet, 11, 1, 14, "Что ещё важно за период", fill=FOREST, color=WHITE, bold=True, size=13)
    for a, b, text in ((1, 5, "Показатель"), (6, 7, "Значение"),
                       (8, 9, "Единица"), (10, 14, "Как читать показатель")):
        _block(sheet, 12, a, b, text, fill=PALE, color=FOREST, bold=True, align="center" if a == 6 else "left")
    cursor = 13
    all_groups = (*DASH_GROUPS, ("Другие показатели", tuple(key for key in by_name
                                                            if not any(key in keys for _, keys in DASH_GROUPS))))
    for group, keys in all_groups:
        if not any(key in by_name for key in keys):
            continue
        _block(sheet, cursor, 1, 14, group, fill=PALE, color=FOREST, bold=True)
        sheet.row_dimensions[cursor].height = 21
        cursor += 1
        for key in keys:
            if key not in by_name:
                continue
            row = by_name[key]
            bg = PAPER if cursor % 2 else WHITE
            unit = row.get("Единица", "")
            _block(sheet, cursor, 1, 5, key, fill=bg)
            _block(sheet, cursor, 6, 7, row.get("Значение"), fill=bg,
                   bold=True, align="center", fmt=_number_format(unit))
            _block(sheet, cursor, 8, 9, unit, fill=bg, color=MOSS, size=10)
            _block(sheet, cursor, 10, 14, row.get("Комментарий", ""), fill=bg, color=MOSS, size=10)
            sheet.row_dimensions[cursor].height = 32
            cursor += 1
    cursor += 1
    _block(sheet, cursor, 1, 14, "Рабочее окно 11:10–22:58 МСК. «—» означает, что показатель не рассчитан.",
           fill=PAPER, color=MOSS, size=10)
    sheet.row_dimensions[cursor].height = 20
    # Keep the original metric notes accessible without crowding the cards.
    for index, row in enumerate(rows):
        if row["Показатель"] not in dict(cards) or not row.get("Комментарий"):
            continue
        cursor += 1
        _block(sheet, cursor, 1, 14, f'{row["Показатель"]}: {row["Комментарий"]}', color=MOSS, size=10)
        sheet.row_dimensions[cursor].height = 20
    sheet.print_area = f"A1:N{cursor}"


def _employees(sheet, rows, period, *, personal=None):
    names = list(dict.fromkeys(k for row in rows for k in row if k != "Показатель"))
    last = max(2, len(names) + 1)
    _setup(sheet, f"Показатели • {personal}" if personal else "По сотрудникам",
           f"{period}   |   СПб и Тюмень вместе", last)
    sheet.column_dimensions["A"].width = 52
    for col in range(2, last + 1):
        sheet.column_dimensions[get_column_letter(col)].width = 21
    for i, label in enumerate(["Показатель", *names], 1):
        _block(sheet, 5, i, i, label, fill=FOREST, color=WHITE, bold=True, align="left" if i == 1 else "center")
    sheet.row_dimensions[5].height = 26
    by_metric = {row["Показатель"]: row for row in rows}
    groups = list(EMPLOYEE_GROUPS)
    if "Решены" not in by_metric:
        groups[2] = ("Жалобы", (*groups[2][1], "Решено"))
    remaining = tuple(name for name in by_metric if not any(name in keys for _, keys in groups))
    if remaining:
        groups.append(("Справочно", remaining))
    cursor = 6
    for group, keys in groups:
        if not any(key in by_metric for key in keys):
            continue
        # No merged cells across the frozen divider on the rows being compared.
        for col in range(1, last + 1):
            _block(sheet, cursor, col, col, group if col == 1 else "", fill=PALE, color=FOREST, bold=True)
        sheet.row_dimensions[cursor].height = 24
        cursor += 1
        for key in keys:
            if key not in by_metric:
                continue
            row = by_metric[key]
            bg = PAPER if cursor % 2 else WHITE
            label = EMPLOYEE_LABELS.get(key, key)
            _block(sheet, cursor, 1, 1, label, fill=bg)
            for i, name in enumerate(names, 2):
                value = row.get(name)
                highlight = key in ("Без ответа", "Ответ дольше 10 мин (обращений)") and bool(value)
                _block(sheet, cursor, i, i, value, fill=AMBER if highlight else bg,
                       color=AMBER_INK if highlight else INK, align="center", bold=True,
                       fmt="0.0" if key.startswith("Среднее") else "#,##0")
            sheet.row_dimensions[cursor].height = 28
            cursor += 1
    cursor += 1
    _block(sheet, cursor, 1, last, "Время указано в рабочих минутах. «—» означает, что показатель не рассчитан.",
           fill=PAPER, color=MOSS, size=10)
    sheet.row_dimensions[cursor].height = 24
    if not personal:
        cursor += 1
        _link(sheet, cursor, 1, 1, "На дашборд", "Дашборд")
    sheet.freeze_panes = "B6"
    sheet.print_area = f"A1:{get_column_letter(last)}{cursor}"


def download(sheets, *, period_label=None, person=None):
    result = io.BytesIO()
    with pd.ExcelWriter(result, engine="openpyxl") as writer:
        for index, (title, content) in enumerate(sheets, 1):
            if period_label and title in ("Дашборд", "По сотрудникам", "Мои показатели"):
                sheet = writer.book.create_sheet(title=title)
                if title == "Дашборд":
                    _dashboard(sheet, content, period_label, {name for name, _ in sheets})
                else:
                    _employees(sheet, content, period_label, personal=person)
                continue
            # Existing personal exports pass lists of rows; grouped main
            # sheets pass tuples of (section title, list of rows).
            grouped = isinstance(content, tuple)
            sections = content if grouped else ((None, content),)
            first = 0
            widths = {}
            links = []
            for number, (label, rows) in enumerate(sections, 1):
                if grouped and number == 1:
                    first = len(sections) + 2
                frame = pd.DataFrame(rows or [{"Результат": "Нет данных"}])
                frame.to_excel(writer, sheet_name=title, index=False, startrow=first + bool(label))
                sheet = writer.sheets[title]
                sheet.sheet_view.showGridLines = False
                header = first + 1 + bool(label)
                last = header + len(frame)
                if label:
                    section = sheet.cell(first + 1, 1, label)
                    section.font = Font(name="Calibri", bold=True, size=13, color="34573D")
                    sheet.row_dimensions[first + 1].height = 25
                    links.append((label, first + 1))
                for col, field in enumerate(frame.columns, 1):
                    cell = sheet.cell(header, col)
                    cell.font = Font(name="Calibri", color="FFFFFF", bold=True)
                    cell.fill = PatternFill("solid", fgColor="48634B")
                    cell.alignment = Alignment(vertical="center", wrap_text=True)
                    widths[col] = max(widths.get(col, 0), min(len(str(field)) + 3, 44), 14)
                    for row in range(header + 1, last + 1):
                        cell = sheet.cell(row, col)
                        if cell.data_type == "f":
                            cell.data_type = "s"
                        width = min(len(str(cell.value if cell.value is not None else "")) + 3, 56)
                        widths[col] = max(widths[col], width)
                        cell.alignment = Alignment(vertical="top", wrap_text=True)
                        if field == "Проверка" and cell.value in ("Ошибка", "Нужно сверить"):
                            cell.fill = PatternFill("solid", fgColor="F8CBAD" if cell.value == "Ошибка" else "FFE699")
                sheet.row_dimensions[header].height = 30
                if rows and grouped:
                    table = Table(displayName=f"OSReport{index}_{number}",
                                  ref=f"A{header}:{get_column_letter(len(frame.columns))}{last}")
                    table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium4", showRowStripes=True,
                                                         showColumnStripes=False)
                    sheet.add_table(table)
                elif rows:
                    sheet.auto_filter.ref = f"A{header}:{get_column_letter(len(frame.columns))}{last}"
                first = last + 2
            for col, width in widths.items():
                sheet.column_dimensions[get_column_letter(col)].width = width
            sheet.freeze_panes = "B" + str(len(sections) + 3 if grouped else 2)
            if grouped:
                sheet.cell(1, 1, "Перейти к таблице").font = Font(name="Calibri", bold=True, color="34573D")
                for line, (label, target) in enumerate(links, 2):
                    cell = sheet.cell(line, 1, label)
                    # Internal location without an external workbook relationship.
                    cell.hyperlink = Hyperlink(ref=cell.coordinate, location=f"'{title}'!A{target}", display=label)
                    cell.font = Font(name="Calibri", color="245C91", underline="single")
                    sheet.column_dimensions["A"].width = max(sheet.column_dimensions["A"].width,
                                                             min(len(label) + 3, 56))
            # Size multi-line rows for long descriptions after shared widths are known.
            for row in sheet.iter_rows(min_row=len(sections) + 3 if grouped else 2):
                lines = max((sum(max(1, -(-len(line) // max(10, widths.get(cell.column, 14) - 4)))
                                 for line in str(cell.value).splitlines())
                             for cell in row if isinstance(cell.value, str)), default=1)
                if lines > 1:
                    sheet.row_dimensions[row[0].row].height = max(sheet.row_dimensions[row[0].row].height or 0,
                                                                   min(lines * 15, 105))
    return result.getvalue()
