# -*- coding: utf-8 -*-
"""AI 实践 lib1（作品上传/思维导图/分析报告）的生成与提交。

处理 ``fileModeType=0`` 的作品上传任务：支持图片思维导图与 docx 分析报告。
不处理情景对话、思维阶梯、思辨擂台和多卡片作品。
"""

from __future__ import annotations

import json
import base64
import re
import textwrap
import time
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from xml.sax.saxutils import escape as xml_escape

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageFont

from api.logger import logger

AI_EVAL_HOST = "https://mooc2-ans.chaoxing.com"
UPLOAD_URL = "https://mooc1.chaoxing.com/upload-ans/upload/uploadNew"
MERMAID_INK = "https://mermaid.ink/img"
FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]


def _font(size: int):
    for path in FONT_CANDIDATES:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _wrap(text: str, width: int) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not text:
        return ""
    return "\n".join(textwrap.wrap(text, width=width, break_long_words=True))


MERMAID_PROMPT = """你是教学设计专家。请根据下面的作业标题和要求，制作一张内容完整、结构清晰的 Mermaid 思维导图。
只输出合法的 Mermaid 代码，不要输出 Markdown 代码围栏或任何解释。

规则：
- 必须使用 Mermaid `mindmap` 语法，第一行必须是 `mindmap`。
- 默认使用简体中文；如果作业要求是英文则使用英文。
- 根节点写导图主题；一级分支、二级分支、三级分支要完整覆盖作业要求中的每一个知识点、子要点和关键表述，不能遗漏。
- 无论作业是否明确要求，都必须在导图中加入：至少 2 个与主题密切相关的经典案例或现实案例节点（写出案例名称及体现的原理）；一个独立的“学习感悟”或“学习心得”分支（写出一两句理论联系实际的体会）；并用 ★ 标记至少 3 个重点节点、用 ▲ 标记至少 1 个难点节点。
- 如果作业明确要求使用 ★ 标记重点、用 ▲ 标记难点，或要求加入案例、学习感悟，则必须全部满足，不能省略。
- 每个节点文字尽量精炼但语义完整，一般不超过 24 个汉字或 48 个拉丁字符；不要使用换行。
- 节点文字中禁止使用英文括号、方括号、花括号、双引号、单引号、反引号、分号、冒号、竖线、井号；需要分隔时用空格或中文顿号，但不要滥用标点。
- 不要输出多余的空行或注释；层级缩进用 2 个空格。

作业标题：
{title}

作业要求：
{requirement}
"""


def _chat_with_retry(chat, messages: list[dict], model: str = "", attempts: int = 3) -> str:
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            text = str(chat(messages, model=model) or "").strip()
            if text:
                return text
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            logger.warning("AI 调用失败（第 {}/{} 次）: {}", attempt, attempts, exc)
        if attempt < attempts:
            time.sleep(3 * attempt)
    if last_exc:
        raise last_exc
    raise RuntimeError("AI 未返回内容")


def generate_mermaid_with_ai(title: str, requirement: str, chat, model: str = "") -> str:
    """通过 OmniTask AI 网关生成 Mermaid 代码。"""
    if not callable(chat):
        raise RuntimeError("当前任务未绑定 AI API 凭据")
    messages = [{"role": "user", "content": MERMAID_PROMPT.format(title=title, requirement=requirement)}]
    text = _chat_with_retry(chat, messages, model=model).strip()
    text = re.sub(r"^```(?:mermaid)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text).strip()
    for marker in ("mindmap", "graph ", "flowchart "):
        index = text.find(marker)
        if index >= 0:
            text = text[index:]
            break
    if not text.startswith(("mindmap", "graph ", "flowchart ")):
        raise RuntimeError("AI 未返回有效 Mermaid 代码")
    return text


def render_mermaid_png(code: str, out_path: Path, width: int = 2400) -> Path:
    """用 mermaid.ink 渲染 Mermaid 代码为高清 PNG（失败自动重试）。"""
    encoded = base64.urlsafe_b64encode(code.encode("utf-8")).decode("ascii")
    last_error = ""
    for attempt in range(1, 5):
        try:
            response = requests.get(
                f"{MERMAID_INK}/{encoded}",
                params={"type": "png", "bgColor": "white", "width": width},
                timeout=120,
            )
            if response.status_code == 200 and response.content:
                out_path.write_bytes(response.content)
                return out_path
            last_error = f"HTTP {response.status_code} {response.text[:120]}"
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)
        if attempt < 4:
            time.sleep(3 * attempt)
    raise RuntimeError(f"Mermaid 渲染失败: {last_error}")


def _center_text(draw: ImageDraw.ImageDraw, box, text: str, font, fill: str):
    x1, y1, x2, y2 = box
    size = getattr(font, "size", 20)
    lines = _wrap(text, max(6, int((x2 - x1) / (size * 0.95))))
    if not lines:
        return
    line_height = size + 8
    total = len(lines) * line_height
    y = y1 + (y2 - y1 - total) / 2
    for line in lines.splitlines():
        w = draw.textlength(line, font=font)
        draw.text((x1 + (x2 - x1 - w) / 2, y), line, font=font, fill=fill)
        y += line_height


def _specific_marx_mindmap(draw, W, H, font_big, font_mid, font_small, font_tiny):
    center = (W // 2, H // 2)
    draw.rounded_rectangle((center[0] - 260, center[1] - 75, center[0] + 260, center[1] + 75), radius=30, fill="#1867C0", outline="#0d47a1", width=4)
    _center_text(draw, (center[0] - 250, center[1] - 60, center[0] + 250, center[1] + 60), "什么是马克思主义", font_big, "white")
    branches = [
        ("历史地位", ["四次评选", "三个一生", "千年第一思想家", "BBC 1999 马克思第一"], (360, 260)),
        ("科学内涵", ["六个维度", "世界观", "方法论", "人民性", "实践性", "科学性", "革命性"], (1640, 260)),
        ("学习意义", ["当代价值三维度", "观察时代", "把握时代", "引领时代", "学习态度与方法"], (360, 1120)),
        ("重点与难点", ["重点：科学内涵", "难点：六个维度关系", "唯物辩证法", "认识论"], (1640, 1120)),
    ]
    for title, items, (x, y) in branches:
        draw.rounded_rectangle((x - 190, y - 48, x + 190, y + 48), radius=22, fill="#e3f0fc", outline="#1867C0", width=4)
        _center_text(draw, (x - 180, y - 40, x + 180, y + 40), title, font_mid, "#0d47a1")
        draw.line((center[0], center[1], x, y), fill="#5cbbf6", width=6)
        start_y = y - (len(items) - 1) * 42
        for i, item in enumerate(items):
            yy = start_y + i * 84
            bx = x + (260 if x > center[0] else -260)
            draw.rounded_rectangle((bx - 190, yy - 30, bx + 190, yy + 30), radius=14, fill="white", outline="#90caf9", width=3)
            _center_text(draw, (bx - 180, yy - 24, bx + 180, yy + 24), item, font_small, "#263238")
            draw.line((x, y, bx, yy), fill="#90caf9", width=3)
    draw.rounded_rectangle((720, 1260, 1280, 1350), radius=18, fill="#fff3e0", outline="#ef6c00", width=3)
    _center_text(draw, (730, 1270, 1270, 1340), "学习感悟：用辩证思维看问题，理论联系实际", font_small, "#e65100")
    draw.rounded_rectangle((1450, 180, 1580, 225), radius=10, fill="#c62828")
    _center_text(draw, (1455, 185, 1575, 220), "重点", font_tiny, "white")
    draw.rounded_rectangle((1450, 1040, 1580, 1085), radius=10, fill="#ef6c00")
    _center_text(draw, (1455, 1045, 1575, 1080), "难点", font_tiny, "white")


def _generic_mindmap(title: str, requirement: str, out_path: Path):
    W, H = 2000, 1400
    img = Image.new("RGB", (W, H), "#f7f9fc")
    draw = ImageDraw.Draw(img)
    font_big, font_mid, font_small, font_tiny = _font(40), _font(28), _font(23), _font(20)
    center = (W // 2, H // 2)
    clean_title = re.sub(r"^[^：:]*[：:]", "", title or "").strip() or "知识思维导图"
    clean_title = clean_title.replace("知识思维导图", "").strip() or "知识思维导图"
    draw.rounded_rectangle((center[0] - 300, center[1] - 80, center[0] + 300, center[1] + 80), radius=30, fill="#1867C0", outline="#0d47a1", width=4)
    _center_text(draw, (center[0] - 290, center[1] - 65, center[0] + 290, center[1] + 65), clean_title, font_big, "white")
    raw_lines = [re.sub(r"\s+", " ", x).strip() for x in str(requirement or "").splitlines()]
    numbered = [x for x in raw_lines if re.match(r"^\s*(?:\d+\.\d+|\d+[.、]|[①②③④⑤⑥⑦⑧⑨⑩])", x)]
    if not numbered:
        numbered = [x for x in raw_lines if x][:4]
    branches: list[tuple[str, list[str]]] = []
    for line in numbered[:3]:
        text = re.sub(r"^\s*(?:\d+\.\d+|\d+[.、]|[①②③④⑤⑥⑦⑧⑨⑩])\s*", "", line)
        title_text = re.split(r"[：:，,]", text)[0].strip()[:18] or "核心内容"
        parts = [x.strip() for x in re.split(r"[，,、；;]", text) if x.strip()]
        children = parts[1:5] if len(parts) > 1 else [text[:24]]
        branches.append((title_text, children))
    if "1848" in requirement or "习近平" in requirement:
        branches.append(("关键时间节点", ["1848《共产党宣言》", "习近平新时代中国特色社会主义思想"]))
    if len(branches) < 4:
        branches.append(("重点与难点", ["重点：核心概念", "难点：知识之间的关系"]))
    positions = [(360, 260), (1640, 260), (360, 1120), (1640, 1120)]
    for idx, (label, items) in enumerate(branches[:4]):
        x, y = positions[idx]
        draw.rounded_rectangle((x - 190, y - 48, x + 190, y + 48), radius=22, fill="#e3f0fc", outline="#1867C0", width=4)
        _center_text(draw, (x - 180, y - 40, x + 180, y + 40), label, font_mid, "#0d47a1")
        draw.line((center[0], center[1], x, y), fill="#5cbbf6", width=6)
        start_y = y - (len(items) - 1) * 42
        for i, item in enumerate(items):
            yy = start_y + i * 84
            bx = x + (260 if x > center[0] else -260)
            draw.rounded_rectangle((bx - 190, yy - 30, bx + 190, yy + 30), radius=14, fill="white", outline="#90caf9", width=3)
            _center_text(draw, (bx - 180, yy - 24, bx + 180, yy + 24), item, font_small, "#263238")
            draw.line((x, y, bx, yy), fill="#90caf9", width=3)
    draw.rounded_rectangle((720, 1260, 1280, 1350), radius=18, fill="#fff3e0", outline="#ef6c00", width=3)
    _center_text(draw, (730, 1270, 1270, 1340), "学习感悟：理论联系实际，用所学知识分析现实问题", font_small, "#e65100")
    if "重点" in requirement:
        draw.rounded_rectangle((1450, 180, 1580, 225), radius=10, fill="#c62828")
        _center_text(draw, (1455, 185, 1575, 220), "重点", font_tiny, "white")
    if "难点" in requirement:
        draw.rounded_rectangle((1450, 1040, 1580, 1085), radius=10, fill="#ef6c00")
        _center_text(draw, (1455, 1045, 1575, 1080), "难点", font_tiny, "white")
    img.save(out_path)


def generate_mindmap_image(title: str, requirement: str, out_path: Path) -> Path:
    W, H = 2000, 1400
    if "什么是马克思主义" in f"{title} {requirement}":
        img = Image.new("RGB", (W, H), "#f7f9fc")
        _specific_marx_mindmap(ImageDraw.Draw(img), W, H, _font(46), _font(30), _font(25), _font(22))
        img.save(out_path)
    else:
        _generic_mindmap(title, requirement, out_path)
    return out_path


def _parse_hidden(soup: BeautifulSoup, key: str) -> str:
    el = soup.find("input", {"id": key})
    return el.get("value") if el else ""


MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


def _upload(session: requests.Session, page_soup: BeautifulSoup, file_path: Path) -> dict:
    data = {
        "name": file_path.name,
        "t": _parse_hidden(page_soup, "uploadTimestamp"),
        "enc2": _parse_hidden(page_soup, "uploadEnc"),
        "userId": _parse_hidden(page_soup, "uploadUid"),
        "fromType": "27",
    }
    mime = MIME_TYPES.get(file_path.suffix.lower(), "application/octet-stream")
    with file_path.open("rb") as fh:
        response = session.post(
            UPLOAD_URL,
            data=data,
            files={"file": (file_path.name, fh, mime)},
            timeout=120,
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(f"文件上传返回非 JSON: HTTP {response.status_code}") from exc
    if payload.get("state") != "SUCCESS":
        raise RuntimeError(payload.get("msg") or "文件上传失败")
    return payload


REPORT_PROMPT = """你是马克思主义理论课程的学习者。请根据下面的任务要求，撰写一篇完整、规范、立场正确的分析报告。

任务标题：
{title}

任务要求：
{requirement}

写作要求：
- 请选择任务要求中的“主题一”展开分析，围绕科学社会主义基本原则在当代中国的坚持和发展来写。
- 自拟一个明确的报告标题（第一行单独写标题）。
- 正文不少于 1800 个汉字，使用简体中文，层次清晰，包含引言、主体分节和结语。
- 必须运用本专题至少 5 个核心概念，例如：两个必然、无产阶级历史使命、公有制、按劳分配、党的领导、共同富裕、实践把握等，并在文中明确写出这些概念。
- 必须结合具体案例或实际，例如脱贫攻坚、共同富裕示范区建设、国有企业改革发展、社会保障和民生改善、党的全面领导等，不能空谈理论。
- 政治立场坚定，逻辑清晰，有独立的分析判断；不要编造虚假数据或政策文件。
- 直接输出报告正文，不要使用 Markdown 标记（不要出现 #、*、- 等符号），不要输出“以下是报告”之类的说明。分节标题可写成“一、……”“二、……”的格式，每段一行。"""


def _chinese_char_count(text: str) -> int:
    return len(re.findall(r"[\u4e00-\u9fff]", str(text or "")))


def generate_report_text(title: str, requirement: str, chat, model: str = "") -> str:
    if not callable(chat):
        raise RuntimeError("分析报告任务需要绑定 AI API 凭据")
    messages = [{"role": "user", "content": REPORT_PROMPT.format(title=title, requirement=requirement)}]
    text = _chat_with_retry(chat, messages, model=model)
    text = _clean_report_text(text)
    if _chinese_char_count(text) < 1000:
        expand_prompt = f"""请把下面这篇报告扩写得更充实，保持原有主题和立场，补充理论阐释和具体案例。
扩写后的正文不少于 1800 个汉字，仍然只输出报告正文，不要使用 Markdown 标记。

原标题：{title}
原任务要求：{requirement}

原报告：
{text}
"""
        expanded = _chat_with_retry(chat, [{"role": "user", "content": expand_prompt}], model=model)
        expanded = _clean_report_text(expanded)
        if _chinese_char_count(expanded) > _chinese_char_count(text):
            text = expanded
    if _chinese_char_count(text) < 800:
        raise RuntimeError(f"AI 生成报告字数不足: {_chinese_char_count(text)} 字")
    return text


def _clean_report_text(text: str) -> str:
    cleaned = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    cleaned = re.sub(r"^```(?:\w+)?\s*", "", cleaned.strip())
    cleaned = re.sub(r"\s*```$", "", cleaned)
    lines = []
    for raw in cleaned.splitlines():
        line = raw.strip()
        if not line:
            continue
        line = re.sub(r"^#{1,6}\s*", "", line)
        line = line.replace("**", "").replace("__", "").replace("`", "")
        line = re.sub(r"^[-*•]\s+", "", line)
        line = line.strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def _docx_paragraph(text: str, style: str = "body") -> str:
    if style == "title":
        ppr = '<w:pPr><w:jc w:val="center"/><w:spacing w:before="120" w:after="240" w:line="360" w:lineRule="auto"/></w:pPr>'
        rpr = '<w:rPr><w:rFonts w:ascii="Times New Roman" w:eastAsia="黑体" w:hAnsi="Times New Roman"/><w:b/><w:sz w:val="32"/><w:szCs w:val="32"/></w:rPr>'
    elif style == "heading":
        ppr = '<w:pPr><w:spacing w:before="180" w:after="80" w:line="360" w:lineRule="auto"/><w:ind w:firstLine="0"/></w:pPr>'
        rpr = '<w:rPr><w:rFonts w:ascii="Times New Roman" w:eastAsia="黑体" w:hAnsi="Times New Roman"/><w:b/><w:sz w:val="26"/><w:szCs w:val="26"/></w:rPr>'
    else:
        ppr = '<w:pPr><w:spacing w:line="360" w:lineRule="auto"/><w:ind w:firstLineChars="200" w:firstLine="480"/><w:jc w:val="both"/></w:pPr>'
        rpr = '<w:rPr><w:rFonts w:ascii="Times New Roman" w:eastAsia="宋体" w:hAnsi="Times New Roman"/><w:sz w:val="24"/><w:szCs w:val="24"/></w:rPr>'
    text = xml_escape(text)
    return f'<w:p>{ppr}<w:r>{rpr}<w:t xml:space="preserve">{text}</w:t></w:r></w:p>'


def write_report_docx(text: str, out_path: Path, fallback_title: str = "") -> Path:
    """用标准库生成一个最小但完整可读的 docx 文件。"""
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    if not lines:
        lines = [fallback_title or "分析报告"]
    title_line = lines[0]
    body_lines = lines[1:] if len(lines) > 1 else []
    if not body_lines:
        body_lines = [title_line]
    paragraphs = [_docx_paragraph(title_line, "title")]
    for line in body_lines:
        style = "heading" if re.match(r"^[一二三四五六七八九十]+[、.．]", line) or re.match(r"^（[一二三四五六七八九十]+）", line) else "body"
        paragraphs.append(_docx_paragraph(line, style))
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        + "".join(paragraphs)
        + '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1440" w:right="1800" w:bottom="1440" w:left="1800" w:header="851" w:footer="992" w:gutter="0"/></w:sectPr>'
        "</w:body></w:document>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
        '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>'
        "</Relationships>"
    )
    doc_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>'
    )
    core_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:dcmitype="http://purl.org/dc/dcmitype/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f"<dc:title>{xml_escape(title_line)}</dc:title>"
        "<dc:creator>OmniTask</dc:creator>"
        "</cp:coreProperties>"
    )
    app_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" '
        'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
        "<Application>OmniTask</Application>"
        "</Properties>"
    )
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", document_xml)
        zf.writestr("word/_rels/document.xml.rels", doc_rels)
        zf.writestr("docProps/core.xml", core_xml)
        zf.writestr("docProps/app.xml", app_xml)
    return out_path


def _sse_score(text: str) -> float | None:
    cleaned = "\n".join(line[5:] if line.startswith("data:") else line for line in text.splitlines())
    cleaned = cleaned.replace("[debateBothEnd]", "")
    for key in ("totalScore", "score"):
        match = re.search(rf'"{key}"\s*:\s*([0-9]+(?:\.[0-9]+)?)', cleaned)
        if match:
            return float(match.group(1))
    return None


def _score_from_loaded(data: dict, record: str) -> float | None:
    if not isinstance(data, dict):
        return None
    for item in data.get("answerRecords") or []:
        if not isinstance(item, dict):
            continue
        if record and str(item.get("recordUuid") or "") != record:
            continue
        for key in ("score", "totalScore"):
            if item.get(key) not in (None, ""):
                try:
                    return float(item[key])
                except (TypeError, ValueError):
                    pass
    result = data.get("evaluateResult")
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            result = None
    if isinstance(result, dict):
        for key in ("totalScore", "score", "aiScore"):
            if result.get(key) not in (None, ""):
                try:
                    return float(result[key])
                except (TypeError, ValueError):
                    pass
    for key in ("score", "recordScore", "totalScore"):
        if data.get(key) not in (None, ""):
            try:
                return float(data[key])
            except (TypeError, ValueError):
                pass
    return None


def _record_score(
    session: requests.Session,
    course: str,
    clazz: str,
    cpi: str,
    publish_relation: str,
    record: str,
    headers: dict,
    timeout: int = 90,
) -> float | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        for record_param in ("", record):
            try:
                payload = session.get(
                    f"{AI_EVAL_HOST}/mooc2-ans/ai-evaluate/v2/answer/load-data",
                    params={
                        "courseid": course,
                        "clazzid": clazz,
                        "cpi": cpi,
                        "publishRelationUuid": publish_relation,
                        "recordUuid": record_param,
                    },
                    headers=headers,
                    timeout=30,
                ).json()
                score = _score_from_loaded(payload.get("data") or {}, record)
                if score is not None:
                    return score
            except Exception:  # noqa: BLE001
                pass
        time.sleep(2)
    return None


def submit_practice(
    session: requests.Session,
    study_url: str,
    workdir: Path | None = None,
    chat=None,
    model: str = "",
) -> dict[str, Any]:
    """提交一个 lib1 作品上传类 AI 实践（图片思维导图或 docx 分析报告）。"""
    page = session.get(study_url, timeout=30, allow_redirects=True)
    page.encoding = page.apparent_encoding or "utf-8"
    if "/ai-evaluate/v2/answer" not in page.url:
        raise RuntimeError("不是 lib1 作答页")
    soup = BeautifulSoup(page.text, "lxml")
    query = parse_qs(urlparse(page.url).query)
    course = _parse_hidden(soup, "courseId") or (query.get("courseid") or [""])[0]
    clazz = _parse_hidden(soup, "clazzId") or (query.get("clazzid") or [""])[0]
    cpi = _parse_hidden(soup, "cpi") or (query.get("cpi") or [""])[0]
    publish_relation = _parse_hidden(soup, "publishRelationUuid") or (query.get("publishRelationUuid") or [""])[0]
    if not all((course, clazz, cpi, publish_relation)):
        raise RuntimeError("作答页缺少必要参数")
    headers = {"Referer": page.url, "X-Requested-With": "XMLHttpRequest"}
    try:
        load = session.get(
            f"{AI_EVAL_HOST}/mooc2-ans/ai-evaluate/v2/answer/load-data",
            params={"courseid": course, "clazzid": clazz, "cpi": cpi, "publishRelationUuid": publish_relation, "recordUuid": ""},
            headers=headers,
            timeout=30,
        ).json()
    except ValueError as exc:
        raise RuntimeError("读取 AI 实践任务失败：返回非 JSON") from exc
    data = load.get("data") or {}
    if not load.get("status") or not data:
        raise RuntimeError(load.get("errorMsg") or "读取 AI 实践失败")
    if int(data.get("fileModeType", 0)) != 0:
        raise RuntimeError("暂不支持多卡片作品")
    rules = data.get("rules") or []
    allowed_exts = {
        str(ext).lower().lstrip(".")
        for rule in rules if isinstance(rule, dict)
        for ext in (rule.get("extensions") or [])
    }
    allow_image = any(ext in allowed_exts for ext in ("png", "jpg", "jpeg"))
    allow_docx = "docx" in allowed_exts
    allow_document = any(ext in allowed_exts for ext in ("docx", "doc", "pdf"))
    if not allow_image and not allow_document:
        raise RuntimeError(f"该任务不支持自动生成的图片或文档格式: {sorted(allowed_exts)}")
    title = str(data.get("title") or "")
    requirement = str(data.get("requirement") or "")
    combined = f"{title} {requirement}"
    is_mindmap = "思维导图" in combined or "mindmap" in combined.lower()
    is_report = not is_mindmap and (
        "分析报告" in combined
        or "报告" in title
        or "不少于800字" in requirement.replace(" ", "")
        or "不少于 800 字" in requirement
    )
    workdir = workdir or Path.cwd()
    stamp = int(time.time() * 1000)
    source = "template"
    if is_report and allow_document:
        report_path = workdir / f"omnitask-report-{stamp}.docx"
        if "docx" not in allowed_exts:
            raise RuntimeError(f"当前报告任务要求格式 {sorted(allowed_exts)}，暂只支持 docx 自动生成")
        logger.info("AI 正在生成分析报告 docx")
        report_text = generate_report_text(title, requirement, chat, model=model)
        write_report_docx(report_text, report_path, fallback_title=title)
        (workdir / f"omnitask-report-{stamp}.txt").write_text(report_text, encoding="utf-8")
        file_path = report_path
        source = "ai-report"
    elif allow_image:
        image_path = workdir / f"omnitask-mindmap-{stamp}.png"
        if callable(chat) and is_mindmap:
            for gen_attempt in range(1, 3):
                try:
                    code = generate_mermaid_with_ai(title, requirement, chat, model=model)
                    (workdir / f"omnitask-mindmap-{stamp}-{gen_attempt}.mmd").write_text(code, encoding="utf-8")
                    render_mermaid_png(code, image_path)
                    source = "mermaid"
                    logger.info("AI 已生成 Mermaid 思维导图")
                    break
                except Exception as exc:  # noqa: BLE001
                    logger.warning("AI 生成 Mermaid 失败（第 {}/2 次）: {}", gen_attempt, exc)
        if source != "mermaid":
            generate_mindmap_image(title, requirement, image_path)
        file_path = image_path
    else:
        # 只允许 document 且不是报告时，按报告/说明文档处理
        docx_path = workdir / f"omnitask-document-{stamp}.docx"
        if "docx" not in allowed_exts:
            raise RuntimeError(f"当前任务要求格式 {sorted(allowed_exts)}，暂只支持 docx 自动生成")
        logger.info("AI 正在生成文档 docx")
        report_text = generate_report_text(title, requirement, chat, model=model)
        write_report_docx(report_text, docx_path, fallback_title=title)
        (workdir / f"omnitask-document-{stamp}.txt").write_text(report_text, encoding="utf-8")
        file_path = docx_path
        source = "ai-report"

    upload = _upload(session, soup, file_path)
    file_item = {"fileObjectId": upload["url"], "fileType": upload["fileType"], "name": upload["original"]}
    init = session.post(
        f"{AI_EVAL_HOST}/mooc2-ans/ai-evaluate/v2/answer/init",
        params={"courseid": course, "clazzid": clazz, "cpi": cpi, "publishRelationUuid": publish_relation},
        data={"type": str(data.get("type", 1)), "files": json.dumps([file_item], ensure_ascii=False)},
        headers=headers,
        timeout=30,
    ).json()
    if not init.get("status") or not init.get("data"):
        raise RuntimeError(init.get("msg") or "创建作答记录失败")
    record = init["data"]["recordUuid"]
    parse_ready = False
    for _ in range(60):
        status_payload = session.get(
            f"{AI_EVAL_HOST}/mooc2-ans/ai-evaluate/v2/answer/check-file-status",
            params={"courseid": course, "clazzid": clazz, "cpi": cpi, "publishRelationUuid": publish_relation, "recordUuid": record},
            headers=headers,
            timeout=30,
        ).json()
        if str((status_payload.get("data") or {}).get("fileParseStatus")) == "1":
            parse_ready = True
            break
        time.sleep(2)
    if not parse_ready:
        logger.warning("文件解析状态未确认完成，继续提交尝试")
    submit = session.post(
        f"{AI_EVAL_HOST}/mooc2-ans/ai-evaluate/v2/answer/submit",
        params={"courseid": course, "clazzid": clazz, "cpi": cpi, "recordUuid": record},
        headers=headers,
        timeout=30,
    ).json()
    if not submit.get("status"):
        raise RuntimeError(submit.get("msg") or "提交失败")
    eval_url = (
        f"{AI_EVAL_HOST}/ai-ans/ai-evaluate/v2/evaluate/stream?courseId={course}&clazzId={clazz}"
        f"&cpi={cpi}&recordUuid={record}&aiEnc={data.get('aiEnc', '')}&isPreview=0"
    )
    eval_response = session.get(
        eval_url,
        headers={**headers, "Accept": "text/event-stream"},
        stream=True,
        timeout=(15, 240),
    )
    eval_text = eval_response.text
    stream_score = _sse_score(eval_text)
    score = _record_score(session, course, clazz, cpi, publish_relation, record, headers, timeout=120)
    if score is None:
        score = stream_score
    logger.info("AI 实践已提交: {} 分, record={}", score if score is not None else "未知", record)
    return {
        "record_uuid": record,
        "file_object_id": upload["url"],
        "score": score,
        "status": "已提交",
        "source": source,
    }


def submit_image_practice(
    session: requests.Session,
    study_url: str,
    workdir: Path | None = None,
    chat=None,
    model: str = "",
) -> dict[str, Any]:
    """兼容旧调用：提交一个 lib1 作品上传类 AI 实践。"""
    return submit_practice(session, study_url, workdir=workdir, chat=chat, model=model)
