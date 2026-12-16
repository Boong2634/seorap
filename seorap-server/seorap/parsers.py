import csv
import io
import json
import re
import subprocess
import sys
import zipfile
from html.parser import HTMLParser
from pathlib import PurePosixPath
from xml.etree import ElementTree

MAX_SEGMENTS = 2600
MAX_SECTION = 14000
MAX_TEXT = 400000
MAX_XML = 14_000_000
TEXT_FORMATS = {"TXT", "MD", "JSON", "LOG", "CSV", "TSV", "VTT", "SRT", "XML", "HTML"}
OFFICE_FORMATS = {"DOCX", "XLSX", "PPTX", "HWPX"}
IMAGE_FORMATS = {"PNG", "JPG", "JPEG", "WEBP", "GIF", "BMP", "AVIF"}


class ImageRecognitionUnavailable(ValueError):
    pass


def segment(location, text):
    return {"location": location, "text": text.strip()[:MAX_SECTION]}


def blocks(text, label="문단"):
    return [segment(f"{label} {index}", part) for index, part in enumerate(
        (part for part in re.split(r"\n\s*\n", text) if part.strip()), 1
    )][:MAX_SEGMENTS]


def markdown(text):
    result, lines, label, fence = [], [], "문단 1", None
    for line in text.splitlines():
        delimiter = re.match(r"^\s*(" + chr(96) + r"{3,}|~{3,})", line)
        heading = re.match(r"^#{1,6}\s+(.+?)\s*#*\s*$", line) if not fence else None
        if delimiter:
            family = delimiter[1][0]
            fence = None if fence == family else fence or family
        if heading:
            if lines:
                result.append(segment(label, "\n".join(lines)))
            label, lines = heading[1], []
        lines.append(line)
    if lines:
        result.append(segment(label, "\n".join(lines)))
    return [part for part in result if part["text"]][:MAX_SEGMENTS]


class ReadableHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "template"}:
            self.skip.append(tag)
        elif not self.skip and tag in {"p", "div", "br", "li", "h1", "h2", "h3"}:
            self.parts.append("\n\n")

    def handle_endtag(self, tag):
        if self.skip and self.skip[-1] == tag:
            self.skip.pop()

    def handle_data(self, text):
        if not self.skip:
            self.parts.append(text)


def decode(raw):
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp949", errors="replace")


def parse_text(text, fmt):
    if fmt == "MD":
        return markdown(text)
    if fmt in {"CSV", "TSV"}:
        rows = csv.reader(io.StringIO(text), delimiter="\t" if fmt == "TSV" else ",")
        header = next(rows, [])
        result = [segment("1행 · 열 제목", " · ".join(header))] if header else []
        for index, row in enumerate(rows, 2):
            if index > MAX_SEGMENTS:
                break
            line = " · ".join(f"{header[i]}: {cell}" if i < len(header) else cell for i, cell in enumerate(row))
            if line.strip():
                result.append(segment(f"{index}행", line))
        return result
    if fmt == "HTML":
        reader = ReadableHTML()
        reader.feed(text)
        text = "".join(reader.parts)
    return blocks(text, "자막" if fmt in {"SRT", "VTT"} else "문단")


def elements(node, tag):
    return (child for child in node.iter() if child.tag.rsplit("}", 1)[-1] == tag)


def joined(node, tag):
    return "".join(child.text or "" for child in elements(node, tag))


def number(path):
    return int(re.search(r"(\d+)\.xml$", path)[1])


def office(path, fmt):
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        remaining = 50_000_000

        def read(name):
            nonlocal remaining
            entry = archive.getinfo(name)
            remaining -= entry.file_size
            if entry.file_size > MAX_XML or remaining < 0:
                raise ValueError("문서의 압축 해제 한도를 초과했습니다.")
            source = archive.read(entry)
            if re.search(br"<!\s*(?:DOCTYPE|ENTITY)", source, re.IGNORECASE):
                raise ValueError("지원하지 않는 XML 문서입니다.")
            return ElementTree.fromstring(source)

        def selected(pattern, limit):
            return sorted((name for name in names if re.fullmatch(pattern, name)), key=number)[:limit]

        if fmt in {"DOCX", "HWPX"}:
            paths = ["word/document.xml"] if fmt == "DOCX" else selected(r"Contents/section\d+\.xml", 100)
            result = []
            for section, name in enumerate(paths, 1):
                prefix = f"섹션 {section} · " if fmt == "HWPX" else ""
                for index, paragraph in enumerate(elements(read(name), "p"), 1):
                    value = joined(paragraph, "t")
                    if value.strip():
                        result.append(segment(f"{prefix}문단 {index}", value))
                    if len(result) >= MAX_SEGMENTS:
                        return result
            return result
        if fmt == "PPTX":
            return [segment(f"슬라이드 {number(name)}", "\n".join(
                joined(paragraph, "t") for paragraph in elements(read(name), "p")
            )) for name in selected(r"ppt/slides/slide\d+\.xml", 220)]

        strings = [joined(node, "t") for node in elements(read("xl/sharedStrings.xml"), "si")] if "xl/sharedStrings.xml" in names else []
        paths = selected(r"xl/worksheets/sheet\d+\.xml", 35)
        sheet_names = []
        if "xl/workbook.xml" in names:
            sheet_names = [node.get("name") for node in elements(read("xl/workbook.xml"), "sheet")]
        if "xl/_rels/workbook.xml.rels" in names and "xl/workbook.xml" in names:
            relations = {node.get("Id"): node.get("Target", "") for node in elements(read("xl/_rels/workbook.xml.rels"), "Relationship")}
            mapped = []
            for node in elements(read("xl/workbook.xml"), "sheet"):
                ref = next((value for key, value in node.attrib.items() if key.endswith("}id")), "")
                target = relations.get(ref, "")
                member = str(PurePosixPath("xl") / target) if not target.startswith("/") else target.lstrip("/")
                if member in names:
                    mapped.append((node.get("name"), member))
            sheets = mapped[:35] if mapped else list(zip(sheet_names + [None] * len(paths), paths))
        else:
            sheets = list(zip(sheet_names + [None] * len(paths), paths))
        result = []
        for index, (sheet, name) in enumerate(sheets, 1):
            sheet = sheet or f"시트 {index}"
            for row in elements(read(name), "row"):
                cells = []
                for cell in elements(row, "c"):
                    value = joined(cell, "v")
                    if cell.get("t") == "s" and value.isdigit() and int(value) < len(strings):
                        value = strings[int(value)]
                    elif cell.get("t") == "inlineStr":
                        value = joined(cell, "t")
                    if value:
                        cells.append((cell.get("r", ""), value))
                if cells:
                    first, last = cells[0][0], cells[-1][0]
                    location = first + (f":{last}" if first != last else "")
                    result.append(segment(f"{sheet} 시트 {location}", " · ".join(value for _, value in cells)))
                if len(result) >= MAX_SEGMENTS:
                    return result
        return result


def extract(path, fmt):
    if fmt in IMAGE_FORMATS:
        raise ImageRecognitionUnavailable("이미지 글자 인식은 ChatGPT 구독을 연결한 뒤 실행하세요.")
    if fmt in TEXT_FORMATS:
        with open(path, "rb") as source:
            return parse_text(decode(source.read(MAX_TEXT * 4))[:MAX_TEXT], fmt)
    if fmt in OFFICE_FORMATS:
        return [part for part in office(path, fmt) if part["text"]]
    if fmt == "PDF":
        from pypdf import PdfReader

        pdf = PdfReader(path, strict=False)
        if pdf.is_encrypted:
            raise ValueError("암호화된 PDF입니다. 잠금을 해제한 파일을 선택하세요.")
        result = []
        for index, page in enumerate(pdf.pages[:180], 1):
            text = page.extract_text()
            if text and text.strip():
                result.append(segment(f"PDF {index}쪽", text))
        return result
    return []


def isolated_extract(path, fmt):
    try:
        result = subprocess.run([sys.executable, "-m", "seorap.parsers", str(path), fmt],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60, check=False)
    except subprocess.TimeoutExpired as error:
        raise ValueError("본문 읽기 제한 시간을 초과했습니다.") from error
    if not result.stdout:
        raise ValueError("본문을 읽지 못했습니다.")
    response = json.loads(result.stdout)
    if result.returncode:
        raise ValueError(response.get("error") or "본문을 읽지 못했습니다.")
    return response["segments"]


if __name__ == "__main__":
    if sys.platform.startswith("linux"):
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (430_000_000, 430_000_000))
    try:
        print(json.dumps({"segments":extract(*sys.argv[1:])}))
    except Exception as error:
        print(json.dumps({"error":str(error) if isinstance(error, ValueError) else "본문을 읽지 못했습니다."}))
        sys.exit(1)
