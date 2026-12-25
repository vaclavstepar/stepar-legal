#!/usr/bin/env python3
"""Build and verify printable copies of the published terms, including Ireland's appendix."""

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import unicodedata
from datetime import date
from functools import cache
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from xml.sax.saxutils import escape, quoteattr

from lxml import etree, html
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Paragraph

COUNTRIES = "bg cz de es fr hr hu ie pl ro si sk".split()
BASE = "https://vaclavstepar.github.io/stepar-legal/"
WIDTH, HEIGHT = A4
MARGIN = 47
COLUMN = WIDTH - 2 * MARGIN
INK, DARK, TEAL, MUTED = "#192E3A", "#103A4C", "#005D65", "#445C68"
BODY = {"de": (10.85, 14.1), "ie": (11.25, 15.3), "hu": (10.65, 13.85),
        "bg": (10.7, 14), "fr": (10.85, 14.1), "si": (10.85, 14.1)}
MONTHS = {
    "es": "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre",
    "fr": "janvier février mars avril mai juin juillet août septembre octobre novembre décembre",
    "hr": "siječnja veljače ožujka travnja svibnja lipnja srpnja kolovoza rujna listopada studenoga prosinca",
    "hu": "január február március április május június július augusztus szeptember október november december",
    "ie": "January February March April May June July August September October November December",
    "pl": "stycznia lutego marca kwietnia maja czerwca lipca sierpnia września października listopada grudnia",
    "ro": "ianuarie februarie martie aprilie mai iunie iulie august septembrie octombrie noiembrie decembrie",
    "si": "januarja februarja marca aprila maja junija julija avgusta septembra oktobra novembra decembra",
}


def publication_date(code, header):
    """Use the date stated in the document, never the CI build date."""
    s = " ".join(header.casefold().split())
    iso = re.search(r"\b\d{4}-\d{2}-\d{2}\b", s)
    if iso:
        return date.fromisoformat(iso[0])
    numeric = re.search(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})", s)
    if numeric:
        return date(*map(int, reversed(numeric.groups())))
    for month, name in enumerate(MONTHS.get(code, "").casefold().split(), 1):
        if code == "hu":
            match = re.search(r"(\d{4})\. +"+name+r" +(\d{1,2})", s)
            if match:
                return date(int(match[1]), month, int(match[2]))
        else:
            match = re.search(r"(\d{1,2})\.? (?:de )?"+name+r" (?:de )?(\d{4})", s)
            if match:
                return date(int(match[2]), month, int(match[1]))
    raise ValueError(f"{code}: could not read the effective date in the document header")


def register_fonts():
    for name, style in (("Carlito", "Regular"), ("CarlitoB", "Bold")):
        result = subprocess.check_output(
            ["fc-match", "-f", "%{family}\\n%{file}", f"Carlito:style={style}"], text=True
        )
        family, path = result.splitlines()
        if "Carlito" not in family:
            raise RuntimeError("Install the Carlito fonts before building PDFs")
        pdfmetrics.registerFont(TTFont(name, path))
    pdfmetrics.registerFontFamily("Carlito", normal="Carlito", bold="CarlitoB")


def canonical(s):
    return re.sub(r"\s", "", unicodedata.normalize("NFKC", s))


class DenyResources(etree.Resolver):
    def resolve(self, url, public_id, context):
        raise ValueError("External resources are disabled")


def annotation(url):
    return '<link color="#005B82" href=' + quoteattr(url) + '><u>'


def inline(node, doc):
    """Construct only known text markup. Source attributes never reach the renderer as markup."""
    def text(value):
        s = escape(value or "")
        if doc.code == "de":
            s = s.replace("\n", "<br/>")
        if doc.code in ("sk", "cz"):
            s = re.sub(r"\b([SZszVKvkUAuaIOio]) ", r"\1&#160;", s)
        if doc.code == "fr":
            s = re.sub(r" ([:;»])", r"&#160;\1", s).replace("« ", "«&#160;")
        return s

    parts = [text(node.text)]
    for child in node:
        if child.tag == "br":
            parts.append("<br/>")
        elif child.tag in ("strong", "b"):
            parts.append("<b>" + inline(child, doc) + "</b>")
        elif child.tag == "small":
            parts.append(inline(child, doc))
        elif child.tag == "a":
            href = child.get("href", "")
            if not href or re.search(r"[\s\\\x00-\x1f\x7f]", href):
                raise ValueError(f"{doc.path}: invalid link")
            url = urljoin(BASE + doc.path, href)
            parsed = urlsplit(url)
            if parsed.scheme not in ("https", "http", "mailto", "tel"):
                raise ValueError(f"{doc.path}: unsupported link protocol")
            if parsed.scheme in ("https", "http") and not parsed.hostname:
                raise ValueError(f"{doc.path}: link lacks a host")
            doc.links.append(url)
            label = inline(child, doc)
            if parsed.scheme == "tel":
                label = label.replace(" ", "&#160;")
            parts.append(annotation(url) + label + "</u></link>")
        else:
            raise ValueError(f"{doc.path}: unsupported inline element {child.tag}")
        parts.append(text(child.tail))
    return "".join(parts)


class Block:
    def __init__(self, node, doc, intro):
        code = doc.code
        self.text = node.text_content().strip()
        self.tag = node.tag
        self.group = node.getparent() if node.getparent().tag == "div" else None
        self.contact = node.get("class") in ("box", "company") and len(self.text) > 75
        self.form = doc.appendix and "____" in self.text
        self.gap = 6
        markup = inline(node, doc)
        size, leading = BODY.get(code, (11, 14.5))
        font, color = "Carlito", INK
        if self.tag == "h1":
            size, leading = (18, 23) if code == "pl" else (22, 26)
            if doc.appendix:
                size, leading = 20.5, 23
            self.gap, font, color = 3, "CarlitoB", DARK
        elif self.tag == "h2":
            size, leading = 13.3, 16
            self.gap, font, color = 12, "CarlitoB", TEAL
        elif self.tag == "h3" or (code == "hr" and self.group is not None and self.group[0] == node):
            self.tag = "h3"
            size, leading = 12.1, 14.4
            self.gap, font, color = 9, "CarlitoB", DARK
        elif node.get("class") == "version":
            size, leading = 9, 11
            self.gap, font, color = 0, "CarlitoB", TEAL
        elif intro:
            size, leading = 10, 12.6
            self.gap, color = 3, MUTED
        elif code == "de":
            markup = re.sub(r"^(\d+\.\d+) ", r"<b>\1</b>&#160;&#160;", markup)
            if self.text.startswith("An:"):
                size, leading = 10.35, 18
                self.contact = True
        elif self.form:
            leading = 52
        style = ParagraphStyle("terms", fontName=font, fontSize=size, leading=leading,
                               textColor=HexColor(color), splitLongWords=False)
        self.paragraph = Paragraph(markup, style)
        _, self.height = self.paragraph.wrap(COLUMN, HEIGHT)
        self.form_lines = []
        if self.form:
            # Extend the fields as vector rules, retaining the exact original text.
            for line in markup.split("<br/>"):
                if not re.fullmatch(r"[^<&>]*_{4,}", line):
                    break
                if pdfmetrics.stringWidth(line, font, size) > COLUMN:
                    label, blanks = re.fullmatch(r"(.*?)(_+)", line).groups()
                    self.form_lines.extend([label.rstrip(), blanks])
                else:
                    self.form_lines.append(line)
            if len(self.form_lines) * leading != self.height:
                self.form_lines.clear()
        for line in self.paragraph.blPara.lines:
            extra = line[0] if isinstance(line, tuple) else line.extraSpace
            if extra < -6:
                raise ValueError(f"{doc.path}: text exceeds column width near {self.text[:50]!r}")


class Document:
    def __init__(self, root, code, appendix=False):
        self.code, self.appendix = code, appendix
        self.path = code + ("/otkaz-current.html" if appendix else "/op-current.html")
        data = read_file(root, self.path)
        self.sha256 = hashlib.sha256(data).hexdigest()
        parser = html.HTMLParser(encoding="utf-8", no_network=True, recover=False, remove_comments=True)
        parser.resolvers.add(DenyResources())
        tree = html.fromstring(data, parser=parser)
        main, = tree.xpath("//main")
        title, = main.xpath("./h1")
        self.title = title.text_content().strip()
        self.lang = tree.get("lang").split("-")[0] + "-" + code.upper()
        self.original = canonical(main.text_content())
        self.links, self.blocks, header = [], [], []
        intro = True
        for node in main:
            if node.tag == "h2":
                intro = False
            if intro:
                header.append(node.text_content())
            nodes = node if node.tag == "div" and node.xpath("./p|./h3") else [node]
            for part in nodes:
                if part.tag not in ("p", "h1", "h2", "h3", "div"):
                    raise ValueError(f"{self.path}: unsupported block {part.tag}")
                self.blocks.append(Block(part, self, intro))
        if intro or not self.original:
            raise ValueError(f"{self.path}: missing sections")
        self.date = publication_date(code, " ".join(header))
        version = re.search(r"Version\s+(v?[\d.]+)", " ".join(header), re.I)
        self.version = version[1] if version else None

    def metadata(self):
        return {"path": self.path, "sha256": self.sha256, "title": self.title,
                "date": self.date.isoformat(), "version": self.version}


def paginate(blocks, first_page_extra=0):
    """Minimize page count, then balance free space and prefer breaks at headings."""
    n = len(blocks)

    @cache
    def best(i):
        if i == n:
            return 0, []
        score, pages = float("inf"), []
        height = first_page_extra if i == 0 else 0
        for j in range(i + 1, n + 1):
            last = blocks[j-1]
            height += last.height + (last.gap if j > i + 1 else 0)
            if height > 725:
                break
            cost = 100 + ((725 - height) / 89) ** 2
            if j < n:
                nxt = blocks[j]
                if last.tag.startswith("h") or last.text.endswith(":") or nxt.contact:
                    continue
                if last.group is not None and last.group is nxt.group:
                    continue
                if not nxt.tag.startswith("h"):
                    cost += 1
            rest, following = best(j)
            if cost + rest < score:
                score, pages = cost + rest, [blocks[i:j]] + following
        return score, pages

    result = best(0)[1]
    if not result:
        raise ValueError("A paragraph or a group of paragraphs cannot fit on an A4 page")
    return result


def page_groups(doc):
    if not doc.appendix:
        return paginate(doc.blocks)
    # Start the model form on a fresh page for printing and handwriting.
    for i, block in enumerate(doc.blocks):
        if block.tag == "h2" and "model cancellation form" in block.text.casefold():
            return paginate(doc.blocks[:i], 16) + paginate(doc.blocks[i:])
    raise ValueError(f"{doc.path}: model cancellation form missing")


def draw_page(canvas, doc, blocks, site, number, total):
    canvas.setFillColor(HexColor(DARK))
    canvas.setFont("CarlitoB", 11.6)
    canvas.drawString(MARGIN, HEIGHT-34, "ŠTĚPAŘ")
    canvas.setFont("Carlito", 9.2)
    canvas.setFillColor(HexColor(MUTED))
    canvas.drawRightString(WIDTH-MARGIN, HEIGHT-34, site)
    canvas.linkURL("https://" + site + "/", (WIDTH-MARGIN-92, HEIGHT-36, WIDTH-MARGIN, HEIGHT-23))
    canvas.setStrokeColor(HexColor("#C6D9DF"))
    canvas.setLineWidth(0.7)
    for y in (42, HEIGHT-43):
        canvas.line(MARGIN, y, WIDTH-MARGIN, y)
    caption = ("Appendix  ·  " if doc.appendix else "") + doc.title + "  ·  " + doc.date.isoformat()
    if pdfmetrics.stringWidth(caption, "Carlito", 8.8) > COLUMN - 45:
        raise ValueError(f"{doc.path}: footer exceeds column width")
    canvas.setFont("Carlito", 8.8)
    canvas.drawString(MARGIN, 26.5, caption)
    canvas.setFont("CarlitoB", 9)
    canvas.drawRightString(WIDTH-MARGIN, 26.5, f"{number} / {total}")

    y = HEIGHT - 59
    if doc.appendix and blocks[0] is doc.blocks[0]:
        canvas.setFont("CarlitoB", 9.6)
        canvas.setFillColor(HexColor(TEAL))
        canvas.drawString(MARGIN, y-9.5, "APPENDIX")
        y -= 16
    fixed = sum(block.height for block in blocks)
    gaps = sum(block.gap for block in blocks[1:])
    limit = 2.9 if any(b.form for b in blocks) else 1.68
    scale = min((y - 60 - fixed) / max(gaps, 1), limit)
    if fixed > y - 54 or (gaps and scale < 0.85):
        raise ValueError(f"{doc.path}: page {number} too tall")
    for j, block in enumerate(blocks):
        if j:
            y -= block.gap * scale
        if block.tag.startswith("h"):
            key = f"section-{number}-{j}"
            canvas.bookmarkHorizontalAbsolute(key, y+8)
            canvas.addOutlineEntry(block.text, key, level=int(block.tag[1])-1)
        if block.contact or block.group is not None:
            canvas.setLineWidth(1.25)
            canvas.setStrokeColor(HexColor("#87B9BF"))
            top = y + (block.gap * scale if j and blocks[j-1].group is block.group and block.group is not None else 0)
            canvas.line(MARGIN-9, top, MARGIN-9, y-block.height)
        if block.form_lines:
            style = block.paragraph.style
            canvas.setFont(style.fontName, style.fontSize)
            canvas.setFillColor(HexColor(INK))
            canvas.setStrokeColor(HexColor(INK))
            canvas.setLineWidth(0.64)
            for k, line in enumerate(block.form_lines):
                baseline = y - 13 - k * style.leading
                canvas.drawString(MARGIN, baseline, line)
                if line.endswith("_"):
                    end = MARGIN + pdfmetrics.stringWidth(line, style.fontName, style.fontSize)
                    canvas.line(end - 0.2, baseline - 1.19, WIDTH - MARGIN - 3, baseline - 1.19)
        else:
            block.paragraph.drawOn(canvas, MARGIN, y - block.height)
        y -= block.height
    canvas.showPage()


def verify(data, docs, page_count):
    # Poppler reads the finished file independently, with headers and footers clipped.
    text = subprocess.check_output(
        ["pdftotext", "-layout", "-enc", "UTF-8", "-x", "0", "-y", "49",
         "-W", str(int(WIDTH)), "-H", str(round(HEIGHT-98)), "-", "-"], input=data
    ).decode("utf-8")
    if text.count("\f") != page_count:
        raise ValueError("Unexpected page count")
    result = canonical(text)
    if len(docs) == 2:
        expected = docs[0].original + "APPENDIX" + docs[1].original
    else:
        expected = docs[0].original
    if result != expected:
        offset = next((i for i, (a, b) in enumerate(zip(result, expected)) if a != b),
                      min(len(result), len(expected)))
        raise ValueError(f"{docs[0].path}: text mismatch at normalized character {offset}")
    urls = subprocess.check_output(["pdfinfo", "-url", "-"], input=data).decode("utf-8")
    found = {line.split(maxsplit=2)[-1] for line in urls.splitlines() if line.strip()}
    for doc in docs:
        for target in doc.links:
            if target not in found:
                raise ValueError(f"{doc.path}: missing PDF link {target!r}")


def read_file(root, name):
    path = root / name
    if path.resolve() != path or not path.is_relative_to(root):
        raise ValueError(f"Unexpected source path {name}")
    return path.read_bytes()


def render(root, code):
    main = Document(root, code)
    docs = [main]
    if code == "ie":
        docs.append(Document(root, code, appendix=True))
    version = main.version
    version_path = code + "/version.txt"
    if (root / version_path).is_file():
        version = read_file(root, version_path).decode("utf-8-sig").strip()
    site = "www.stepar-med.de" if code == "de" else "www.stepar." + code
    pages = [(doc, group) for doc in docs for group in page_groups(doc)]
    # Keep unrelated deployments byte-identical by using the document date.
    os.environ["SOURCE_DATE_EPOCH"] = str((max(d.date for d in docs)-date(1970, 1, 1)).days * 86400)
    stream = io.BytesIO()
    canvas = Canvas(stream, pagesize=A4, lang=main.lang, initialFontName="Carlito", pageCompression=1)
    canvas.setTitle(main.title + " | ŠTĚPAŘ s.r.o.")
    canvas.setAuthor("ŠTĚPAŘ s.r.o.")
    canvas.setCreator("ŠTĚPAŘ s.r.o.")
    canvas.setSubject(site + " · " + main.date.isoformat())
    for i, (doc, blocks) in enumerate(pages, 1):
        draw_page(canvas, doc, blocks, site, i, len(pages))
    canvas.save()
    data = stream.getvalue()
    verify(data, docs, len(pages))
    metadata = {
        "file": code + ".pdf", "title": main.title, "language": main.lang,
        "date": main.date.isoformat(), "version": version,
        "sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "pages": len(pages),
        "sources": [doc.metadata() for doc in docs],
    }
    return data, metadata


def build(root, out):
    if out.resolve() != out.absolute():
        raise ValueError("Output directory cannot contain symlinks")
    register_fonts()
    manifest = {}
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        stage = Path(tmp)
        for code in COUNTRIES:
            data, meta = render(root.resolve(), code)
            (stage / meta["file"]).write_bytes(data)
            manifest[code] = meta
            print(f"{code}: verified {meta['pages']} pages, {meta['size']} bytes")
        name = "manifest.json"
        (stage / name).write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        # No files are replaced until all countries pass. Publish the index last.
        for filename in [m["file"] for m in manifest.values()] + [name]:
            (stage / filename).replace(out / filename)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    build(args.root, args.out)
