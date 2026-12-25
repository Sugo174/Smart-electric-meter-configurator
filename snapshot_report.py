"""Форматирование и печать сохранённых параметров прибора."""

from datetime import datetime
from html import escape
from io import BytesIO
import os
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate


# Только для просмотра и печати. Эмулятор использует исходные ключи файла.
_LABELS = {
    "ch1": "Канал А", "ch2": "Канал Б",
    "A": "Канал А", "B": "Канал Б", "a": "Канал А", "b": "Канал Б",
    "voltage": "Напряжение, В", "current": "Ток, А", "power": "Мощность, кВт",
    "energy_abs": "Суммарная энергия, кВт·ч",
    "energy_pos": "Положительная (прямая), кВт·ч",
    "energy_neg": "Отрицательная (обратная), кВт·ч",
    "total": "Итого, кВт·ч",
    "contract_day": "Контрактный день", "contract_hour": "Контрактный час",
    "records": "Снимки", "position": "Номер снимка", "date": "Дата снимка",
    "closed": "Период закрыт", "values": "Накопленные показания",
    "consumption": "Расход за период", "energy_type": "Вид энергии",
    "Количество тарифных периодов": "Количество периодов в регистре",
    "Максимальный ток, А": "Номинальный ток, А",
    "Сервисное инфо": "Сервисные сведения",
    "Версия формата": "Версия формата файла",
    "Дата": "Дата из сведений о приборе",
    "Активная страница": "Активная страница тарифного расписания",
    "Время переключения": "Время переключения страницы",
    "Слово регистра": "Значение регистра",
    "Текущий тариф": "Текущий тариф на момент выгрузки",
}
_LABELS.update({f"T{i}": f"Т{i}, кВт·ч" for i in range(1, 5)})
_WEEKDAYS = ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье")


def _display_value(key, value):
    if key == "Чётность":
        return {"Even": "Чётная", "Odd": "Нечётная", "None": "Без чётности"}.get(value, value)
    if key == "День недели" and type(value) is int and 1 <= value <= 7:
        return _WEEKDAYS[value - 1]
    if key in ("Тариф", "Текущий тариф") and type(value) is int:
        return f"Т{value}"
    if key in ("Контрактный час", "contract_hour") and type(value) is int:
        return f"{value:02d}:00"
    if key in ("date", "Дата и время счётчика", "Время переключения") and isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
        except ValueError:
            return value
        return stamp.strftime("%d.%m.%Y %H:%M" if key == "Время переключения" else "%d.%m.%Y %H:%M:%S")
    if key == "energy_type":
        return _LABELS.get(value, value)
    if isinstance(value, float):
        return f"{value:.6f}".rstrip("0").rstrip(".").replace(".", ",")
    return value


def snapshot_children(value, name=""):
    """Возвращает русские подписи для дерева просмотра и отчёта PDF."""
    if isinstance(value, dict):
        return (
            (_LABELS.get(key, key), _display_value(key, item))
            for key, item in value.items()
        )
    if isinstance(value, list) and any(isinstance(item, dict) for item in value):
        if name in ("Канал А", "Канал Б") and all(
            isinstance(item, dict) and "energy_pos" in item for item in value
        ):
            return ((f"Т{i}" if i <= 4 else "Итого", item) for i, item in enumerate(value, 1))
        if name == "Снимки":
            return (
                ("Текущие показания" if item.get("position") == 0 else
                 f"Снимок {item.get('position', i)}", item)
                for i, item in enumerate(value, 1)
            )
        return ((f"Период {i}", item) for i, item in enumerate(value, 1))
    return None


def snapshot_value(value):
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "Да" if value else "Нет"
    if isinstance(value, list):
        return ", ".join(map(str, value)) or "—"
    return str(value)


def create_snapshot_pdf(snapshot):
    fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    for name, path in (("EmisReport", "arial.ttf"), ("EmisReportBold", "arialbd.ttf")):
        pdfmetrics.registerFont(TTFont(name, str(fonts / path)))

    green = colors.HexColor("#00664D")
    muted = colors.HexColor("#437467")
    dark = colors.HexColor("#24332F")
    light = colors.HexColor("#DDF3EB")
    line = colors.HexColor("#9EC8BB")
    normal = ParagraphStyle("Value", fontName="EmisReport", fontSize=10, leading=14, textColor=dark)
    heading = ParagraphStyle("Heading", parent=normal, fontName="EmisReportBold", textColor=green)
    title = ParagraphStyle("Title", parent=heading, fontSize=19, leading=24, spaceAfter=16)

    def paragraph(text, style):
        return Paragraph(escape(text).replace("\n", "<br/>"), style)

    rows = [(paragraph("Параметр", heading), paragraph("Значение", heading))]
    table_style = [
        ("BACKGROUND", (0, 0), (-1, 0), light),
        ("LINEAFTER", (0, 0), (0, -1), 0.6, line),
        ("LINEBELOW", (0, 0), (-1, 0), 0.6, line),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 9),
        ("RIGHTPADDING", (0, 0), (-1, -1), 9),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]

    def add_rows(items, depth=0):
        for name, value in items:
            children = snapshot_children(value, name)
            if children is None:
                caption = ParagraphStyle("Caption", parent=normal, textColor=muted, leftIndent=depth * 10)
                rows.append((paragraph(name, caption), paragraph(snapshot_value(value), normal)))
                continue

            row = len(rows)
            group = ParagraphStyle("Group", parent=heading, leftIndent=depth * 10)
            rows.append((paragraph(name, group), ""))
            table_style.append(("BACKGROUND", (0, row), (-1, row), colors.HexColor("#F1F7F4")))
            children = list(children)
            if children:
                table_style.append(("NOSPLIT", (0, row), (-1, row + 1)))
                add_rows(children, depth + 1)

    add_rows(snapshot_children(snapshot))
    stream = BytesIO()
    document = SimpleDocTemplate(
        stream, pagesize=A4, leftMargin=32, rightMargin=32, topMargin=34, bottomMargin=34,
        title="Выгрузка EMIS",
    )
    table = LongTable(rows, colWidths=(document.width * 0.53, document.width * 0.47),
                      repeatRows=1, splitInRow=1, style=table_style)
    document.build([paragraph("Выгрузка EMIS", title), table])
    return stream.getvalue()
