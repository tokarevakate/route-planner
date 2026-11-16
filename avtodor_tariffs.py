"""Чтение таблицы М-4 для легкового автомобиля без транспондера."""

from html.parser import HTMLParser
import re
from urllib.request import Request, urlopen

URL = "https://avtodor-tr.ru/road/tariffs/"
M4_GATES = {
    (21, 93): (71,), (93, 211): (133,), (211, 266): (228,),
    (266, 322): (322,), (322, 401): (339,), (401, 464): (416, 460),
}


class TableRows(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag == "td" and self.row is not None:
            self.cell = []

    def handle_endtag(self, tag):
        if tag == "td" and self.cell is not None:
            self.row.append(" ".join(" ".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)


def parse_m4(html):
    parser = TableRows()
    parser.feed(html)
    tariffs = {}
    for cells in parser.rows:
        if len(cells) < 7:
            continue
        section = re.fullmatch(r"(\d+)\s*[-–—]\s*(\d+)\s*км", cells[1])
        if not section:
            continue
        bounds = tuple(map(int, section.groups()))
        gates = tuple(map(int, re.findall(r"\d+", cells[0])))
        if M4_GATES.get(bounds) != gates:
            continue
        amounts = [int(cell.replace(" ", "")) for cell in cells[2:]
                   if re.fullmatch(r"\d+(?: \d{3})*", cell)]
        if len(amounts) != 5 or bounds in tariffs or min(amounts) <= 0:
            raise ValueError("Неизвестный формат тарифов М-4")
        tariffs[bounds] = tuple(amounts[:2])
    if tariffs.keys() != M4_GATES.keys():
        raise ValueError("Таблица тарифов М-4 неполная")
    return tariffs


def fetch_m4():
    request = Request(URL, headers={"User-Agent": "KlinTverRoutePlanner/2.3"})
    try:
        with urlopen(request, timeout=6) as response:
            html = response.read(6_000_000).decode(response.headers.get_content_charset() or "utf-8")
        return parse_m4(html)
    except (OSError, ValueError, LookupError):
        return None


def match_m4_sections(toll_maneuvers):
    """Сопоставляет явно названные ПВП с опубликованными участками."""
    matched = {}
    for names, elapsed in toll_maneuvers:
        name = " ".join(names)
        if not re.search(r"(?<!\w)[МM][-– ]?4(?!\d)|«Дон»", name, re.I):
            return None
        gate = re.search(r"(?:ПВП|пункт взимания платы)\s*[,]?\s*(?:км\s*)?(\d+)\b", name, re.I)
        if gate is None:
            return None
        km = int(gate.group(1))
        section = next((bounds for bounds, gates in M4_GATES.items() if km in gates), None)
        if section is None:
            return None
        matched.setdefault(section, {}).setdefault(km, elapsed)
    if not matched or any(set(gates) != set(M4_GATES[bounds]) for bounds, gates in matched.items()):
        return None
    return {bounds: min(gates.values()) for bounds, gates in matched.items()}
