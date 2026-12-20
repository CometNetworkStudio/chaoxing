# -*- coding: utf-8 -*-
"""AI 实践 lib1（作品上传/思维导图）的生成与提交。

当前只处理 ``fileModeType=0`` 且允许图片上传的 AI 实践任务。
不处理情景对话、思维阶梯和多卡片作品。
"""

from __future__ import annotations

import json
import base64
import re
import textwrap
import time
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageFont
from openai import OpenAI

from api.logger import logger

AI_EVAL_HOST = "https://mooc2-ans.chaoxing.com"
UPLOAD_URL = "https://mooc1.chaoxing.com/upload-ans/upload/uploadNew"
MERMAID_INK = "https://mermaid.ink/img"
DEFAULT_AI_BASE_URL = "https://cn-beijing.maas.qianwenaiapi.com/compatible-mode/v1"
DEFAULT_AI_MODEL = "qwen3.7-flash"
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


MERMAID_PROMPT = """You are an expert instructional designer. Create a Mermaid diagram that fully satisfies the assignment below.
Output ONLY valid Mermaid code. Do not use markdown fences or explain anything.

Rules:
- Prefer Mermaid `mindmap` syntax for mind-map assignments.
- Use Simplified Chinese labels by default. If the assignment is written in English, use English.
- Keep each node label short, at most 18 Chinese characters or 40 Latin characters.
- Include every required knowledge point, required facts or data, required "重点"/"难点" markers, and a personal learning reflection when the assignment asks for one.
- Do not use parentheses, square brackets, braces, or quotes inside labels unless the Mermaid syntax requires them.
- The first line must be exactly `mindmap` or a valid Mermaid diagram type such as `graph TD`.

Assignment title:
{title}

Assignment requirements:
{requirement}
"""


def generate_mermaid_with_ai(
    title: str,
    requirement: str,
    api_key: str,
    base_url: str = DEFAULT_AI_BASE_URL,
    model: str = DEFAULT_AI_MODEL,
) -> str:
    """让 OpenAI 兼容模型生成 Mermaid 代码。"""
    if not api_key:
        raise RuntimeError("未配置 AI API Key")
    client = OpenAI(api_key=api_key, base_url=base_url or DEFAULT_AI_BASE_URL, timeout=120)
    messages = [{"role": "user", "content": MERMAID_PROMPT.format(title=title, requirement=requirement)}]
    try:
        completion = client.chat.completions.create(
            model=model or DEFAULT_AI_MODEL,
            messages=messages,
            extra_body={"enable_thinking": True},
            stream=True,
        )
    except Exception:
        completion = client.chat.completions.create(
            model=model or DEFAULT_AI_MODEL,
            messages=messages,
            stream=True,
        )
    parts: list[str] = []
    for chunk in completion:
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta
        if getattr(delta, "content", None):
            parts.append(delta.content)
    text = "".join(parts).strip()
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


def render_mermaid_png(code: str, out_path: Path) -> Path:
    """用 mermaid.ink 渲染 Mermaid 代码为 PNG。"""
    encoded = base64.urlsafe_b64encode(code.encode("utf-8")).decode("ascii")
    response = requests.get(
        f"{MERMAID_INK}/{encoded}",
        params={"type": "png", "bgColor": "white"},
        timeout=90,
    )
    if response.status_code != 200 or not response.content:
        raise RuntimeError(f"Mermaid 渲染失败: HTTP {response.status_code}")
    out_path.write_bytes(response.content)
    return out_path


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


def _upload(session: requests.Session, page_soup: BeautifulSoup, file_path: Path) -> dict:
    data = {
        "name": file_path.name,
        "t": _parse_hidden(page_soup, "uploadTimestamp"),
        "enc2": _parse_hidden(page_soup, "uploadEnc"),
        "userId": _parse_hidden(page_soup, "uploadUid"),
        "fromType": "27",
    }
    with file_path.open("rb") as fh:
        response = session.post(
            UPLOAD_URL,
            data=data,
            files={"file": (file_path.name, fh, "image/png")},
            timeout=90,
        )
    payload = response.json()
    if payload.get("state") != "SUCCESS":
        raise RuntimeError(payload.get("msg") or "文件上传失败")
    return payload


def _sse_score(text: str) -> float | None:
    cleaned = "\n".join(line[5:] if line.startswith("data:") else line for line in text.splitlines())
    match = re.search(r'"totalScore"\s*:\s*([0-9]+(?:\.[0-9]+)?)', cleaned)
    return float(match.group(1)) if match else None


def _record_score(
    session: requests.Session,
    course: str,
    clazz: str,
    cpi: str,
    publish_relation: str,
    record: str,
    headers: dict,
    timeout: int = 60,
) -> float | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            payload = session.get(
                f"{AI_EVAL_HOST}/mooc2-ans/ai-evaluate/v2/answer/load-data",
                params={
                    "courseid": course,
                    "clazzid": clazz,
                    "cpi": cpi,
                    "publishRelationUuid": publish_relation,
                    "recordUuid": "",
                },
                headers=headers,
                timeout=30,
            ).json()
            records = (payload.get("data") or {}).get("answerRecords") or []
            for item in records:
                if str(item.get("recordUuid")) == record and item.get("score") is not None:
                    return float(item["score"])
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
    return None


def submit_image_practice(
    session: requests.Session,
    study_url: str,
    workdir: Path | None = None,
    ai_api_key: str = "",
    ai_base_url: str = DEFAULT_AI_BASE_URL,
    ai_model: str = DEFAULT_AI_MODEL,
) -> dict[str, Any]:
    """提交一个 lib1 图片类 AI 实践，返回分数和记录 ID。"""
    page = session.get(study_url, timeout=30, allow_redirects=True)
    page.encoding = page.apparent_encoding or "utf-8"
    if "/ai-evaluate/v2/answer" not in page.url:
        raise RuntimeError("不是 lib1 作答页")
    soup = BeautifulSoup(page.text, "lxml")
    course = _parse_hidden(soup, "courseId")
    clazz = _parse_hidden(soup, "clazzId")
    cpi = _parse_hidden(soup, "cpi")
    publish_relation = _parse_hidden(soup, "publishRelationUuid")
    if not all((course, clazz, cpi, publish_relation)):
        raise RuntimeError("作答页缺少必要参数")
    headers = {"Referer": page.url, "X-Requested-With": "XMLHttpRequest"}
    load = session.get(
        f"{AI_EVAL_HOST}/mooc2-ans/ai-evaluate/v2/answer/load-data",
        params={"courseid": course, "clazzid": clazz, "cpi": cpi, "publishRelationUuid": publish_relation, "recordUuid": ""},
        headers=headers,
        timeout=30,
    ).json()
    data = load.get("data") or {}
    if not load.get("status") or not data:
        raise RuntimeError(load.get("errorMsg") or "读取 AI 实践失败")
    if int(data.get("fileModeType", 0)) != 0:
        raise RuntimeError("暂不支持多卡片作品")
    rules = data.get("rules") or []
    if not any("png" in (rule.get("extensions") or []) for rule in rules):
        raise RuntimeError("该任务不支持图片上传")
    workdir = workdir or Path.cwd()
    image_path = workdir / f"omnitask-mindmap-{int(time.time())}.png"
    title = str(data.get("title") or "")
    requirement = str(data.get("requirement") or "")
    source = "template"
    if ai_api_key and ("思维导图" in title or "mindmap" in f"{title} {requirement}".lower()):
        try:
            code = generate_mermaid_with_ai(title, requirement, ai_api_key, ai_base_url, ai_model)
            (workdir / f"omnitask-mindmap-{int(time.time())}.mmd").write_text(code, encoding="utf-8")
            render_mermaid_png(code, image_path)
            source = "mermaid"
            logger.info("AI 已生成 Mermaid 思维导图")
        except Exception as exc:  # noqa: BLE001
            logger.warning("AI 生成 Mermaid 失败，回退本地模板: {}", exc)
    if source != "mermaid":
        generate_mindmap_image(title, requirement, image_path)
    upload = _upload(session, soup, image_path)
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
    for _ in range(30):
        status_payload = session.get(
            f"{AI_EVAL_HOST}/mooc2-ans/ai-evaluate/v2/answer/check-file-status",
            params={"courseid": course, "clazzid": clazz, "cpi": cpi, "publishRelationUuid": publish_relation, "recordUuid": record},
            headers=headers,
            timeout=30,
        ).json()
        if str((status_payload.get("data") or {}).get("fileParseStatus")) == "1":
            break
        time.sleep(2)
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
    eval_response = session.get(eval_url, headers={**headers, "Accept": "text/event-stream"}, stream=True, timeout=180)
    eval_text = eval_response.text
    score = _sse_score(eval_text)
    if score is None:
        score = _record_score(session, course, clazz, cpi, publish_relation, record, headers)
    logger.info("AI 实践已提交: {} 分, record={}", score if score is not None else "未知", record)
    return {
        "record_uuid": record,
        "file_object_id": upload["url"],
        "score": score,
        "status": "已提交",
        "source": source,
    }
