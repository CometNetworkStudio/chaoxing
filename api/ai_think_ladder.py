# -*- coding: utf-8 -*-
"""AI 实践「思维阶梯」自动训练与评分。

流程：读取作答页参数 → 初始化/复用作答记录 → 读取当前题目并调用
OmniTask AI 网关选择答案 → 通过主对话流式接口提交答案 → 循环直到全部
知识点完成 → 提交任务 → 生成学习质量评估报告并读取分数。
"""

from __future__ import annotations

import json
import re
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests

from api.logger import logger

AI_HOST = "https://mooc2-ans.chaoxing.com"
LOAD_URL = f"{AI_HOST}/mooc2-ans/ai-evaluate/v2/answer/load-data"
INIT_URL = f"{AI_HOST}/mooc2-ans/ai-evaluate/v2/answer/init"
SUBMIT_URL = f"{AI_HOST}/mooc2-ans/ai-evaluate/v2/answer/submit"
TALK_URL = f"{AI_HOST}/ai-ans/ai-evaluate/think/main-talk"
REPORT_URL = f"{AI_HOST}/ai-ans/ai-evaluate/think/end-report"

SPECIAL_MARKS = ("RightMark", "QuestionTip", "SummaryTopic", "TopicTest", "SonQuestion", "showTipBtn")


def _as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _headers(referer: str) -> dict[str, str]:
    return {"Referer": referer, "X-Requested-With": "XMLHttpRequest"}


def _iter_sse(response: requests.Response):
    event = ""
    for raw in response.iter_lines(decode_unicode=False):
        if raw is None:
            continue
        line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        line = line.rstrip("\r")
        if not line:
            event = ""
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event = line[6:].strip()
            continue
        if line.startswith("data:"):
            yield event, line[5:].strip()
        else:
            yield event, line.strip()


def _load_data(session: requests.Session, params: dict[str, str], headers: dict[str, str], record_uuid: str = "") -> dict:
    query = {
        "courseid": params["courseid"],
        "clazzid": params["clazzid"],
        "cpi": params["cpi"],
        "publishRelationUuid": params["publishRelationUuid"],
        "recordUuid": record_uuid,
    }
    response = session.get(LOAD_URL, params=query, headers=headers, timeout=30)
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(f"读取思维阶梯任务失败: HTTP {response.status_code}") from exc
    if payload.get("errorCode") not in (None, 0, "0", 200, "200"):
        raise RuntimeError(payload.get("errorMsg") or payload.get("msg") or "读取思维阶梯任务失败")
    if not payload.get("status") and not payload.get("data"):
        raise RuntimeError(payload.get("errorMsg") or payload.get("msg") or "读取思维阶梯任务失败")
    return payload.get("data") or {}


def _init_record(session: requests.Session, params: dict[str, str], headers: dict[str, str]) -> str:
    data = {
        "type": "2",
        "courseid": params["courseid"],
        "clazzid": params["clazzid"],
        "cpi": params["cpi"],
        "publishRelationUuid": params["publishRelationUuid"],
    }
    response = session.post(INIT_URL, data=data, headers=headers, timeout=30)
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(f"初始化思维阶梯失败: HTTP {response.status_code}") from exc
    record_uuid = str((payload.get("data") or {}).get("recordUuid") or "")
    if not payload.get("status") or not record_uuid:
        raise RuntimeError(payload.get("msg") or payload.get("errorMsg") or "初始化思维阶梯失败")
    return record_uuid


def _parse_content(message: dict) -> dict:
    content = message.get("content")
    if isinstance(content, dict):
        return content
    if not isinstance(content, str):
        return {}
    text = content.strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _parse_options(raw: Any) -> list[dict]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if not isinstance(raw, list):
        return []
    options = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        letter = str(item.get("option") or "").strip().upper()
        text = str(item.get("optionContent") or "").strip()
        if letter:
            options.append({"letter": letter, "text": text})
    return options


def _question_of(message: dict) -> dict:
    content = _parse_content(message)
    if not content:
        return {}
    options = _parse_options(content.get("questionOptions"))
    return {
        "stem": str(content.get("questionStem") or "").strip(),
        "options": options,
        "type": str(content.get("questionType") or "").strip(),
        "type_int": str(content.get("questionTypeInt") or "").strip(),
        "prepend": str(content.get("preAppendContent") or "").strip(),
        "dimension": str(content.get("dimension") or "").strip(),
        "knowledge": str(content.get("knowledgePoint") or "").strip(),
        "agent_type": int(message.get("agentType") or 0),
    }


def _all_topics_done(data: dict) -> bool:
    dimensions = data.get("dimensionList") or []
    topics: list[dict] = []
    for dim in dimensions:
        if isinstance(dim, dict):
            topics.extend([t for t in (dim.get("topicList") or []) if isinstance(t, dict)])
    if topics:
        return all(bool(t.get("isDone")) for t in topics)
    uncomplete = data.get("unCompleteTopic")
    if isinstance(uncomplete, list):
        return len(uncomplete) == 0
    return bool(data.get("allComplete"))


def _stream_talk(
    session: requests.Session,
    page_url: str,
    params: dict[str, str],
    record_uuid: str,
    ai_enc: str,
    user_message: str,
) -> dict[str, Any]:
    query = {
        "courseId": params["courseid"],
        "clazzId": params["clazzid"],
        "cpi": params["cpi"],
        "aiEnc": ai_enc,
        "recordUuid": record_uuid,
        "isPreview": 0,
        "newAnswerView": "true",
    }
    req_headers = {**_headers(page_url), "Content-Type": "application/x-www-form-urlencoded"}
    markers: list[str] = []
    text_parts: list[str] = []
    with session.post(
        TALK_URL,
        params=query,
        data={"userMessage": user_message},
        headers=req_headers,
        stream=True,
        timeout=(15, 180),
    ) as response:
        if response.status_code >= 400:
            body = response.text[:300] if response.text else ""
            raise RuntimeError(f"思维阶梯对话失败: HTTP {response.status_code} {body}")
        for event, payload in _iter_sse(response):
            if not payload or payload == "[DONE]":
                continue
            try:
                item = json.loads(payload)
            except ValueError:
                continue
            if not isinstance(item, dict):
                continue
            if item.get("errorCode") not in (None, 0, "0"):
                raise RuntimeError(str(item.get("msg") or item.get("content") or "思维阶梯对话返回错误"))
            content = item.get("content")
            if not isinstance(content, str):
                continue
            if any(mark in content for mark in SPECIAL_MARKS):
                markers.append(content)
                continue
            if item.get("type"):
                text_parts.append(content)
            elif event == "message":
                text_parts.append(content)
    return {"markers": markers, "text": "".join(text_parts)}


def _ask_select(chat, model: str, data: dict, question: dict, recent: list[dict]) -> str:
    options = question["options"]
    option_lines = "\n".join(f"{opt['letter']}. {opt['text']}" for opt in options) or "（无选项，请直接给出简短作答）"
    history_lines = []
    for item in recent[-4:]:
        line = (
            f"题目：{item.get('stem', '')[:240]}\n"
            f"选项：{item.get('options_text', '')[:300]}\n"
            f"上次选择：{item.get('chosen', '')}\n"
            f"反馈：{item.get('feedback', '')[:400]}"
        )
        history_lines.append(line)
    history = "\n\n".join(history_lines) if history_lines else "（暂无）"
    feedback = question.get("prepend") or "（无）"
    prompt = f"""你是马克思主义理论课程的学习助手，请准确完成超星学习通「AI 思维阶梯」中的一道题。

任务标题：{data.get('title', '')}
任务要求：{data.get('requirement', '')}
当前维度：{question.get('dimension', '')}
当前知识点：{question.get('knowledge', '')}
题型：{question.get('type', '')}（questionTypeInt={question.get('type_int', '')}）
题干：{question.get('stem', '')}
选项：
{option_lines}

上一轮反馈/提示：
{feedback}

之前的作答记录（供避免重复错误）：
{history}

作答要求：
1. 严格依据马克思主义基本原理和题目要求，选出最准确的答案。
2. 判断题按选项内容判断“正确/错误”对应的字母；单选题选唯一最准确项；多选题选出全部正确项。
3. 若题干包含绝对化表述、逻辑陷阱或“回到原题”，请结合反馈仔细辨析，不要被之前的错误答案影响。
4. 只输出答案字母，不要输出解释、标点或其他文字。单选题/判断题输出一个字母，多选题输出按字母顺序连接的多个字母（如 ABD）。如果没有任何选项，则直接输出一段 80 字以内的正确答案。"""
    messages = [
        {"role": "system", "content": "你擅长马克思主义理论课程选择题，只输出答案字母或极简答案。"},
        {"role": "user", "content": prompt},
    ]
    reply = ""
    last_exc: Exception | None = None
    for attempt in range(1, 4):
        try:
            reply = str(chat(messages, model=model) or "").strip()
            if reply:
                break
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            logger.warning("思维阶梯 AI 调用失败（第 {}/3 次）: {}", attempt, exc)
        if attempt < 3:
            time.sleep(2 * attempt)
    if not reply and last_exc:
        raise last_exc
    if not options:
        cleaned = re.sub(r"^```(?:\w+)?\s*|\s*```$", "", reply).strip()
        if not cleaned:
            raise RuntimeError("AI 未返回思维阶梯答案")
        return cleaned

    valid = {opt["letter"] for opt in options}
    parsed = reply
    try:
        obj = json.loads(reply)
        if isinstance(obj, dict) and obj.get("answer") is not None:
            parsed = str(obj.get("answer"))
    except ValueError:
        match = re.search(r"\{[^{}]*\}", reply, re.S)
        if match:
            try:
                obj = json.loads(match.group(0))
                if isinstance(obj, dict) and obj.get("answer") is not None:
                    parsed = str(obj.get("answer"))
            except ValueError:
                pass
    parsed = parsed.upper()
    letters = [ch for ch in re.findall(r"[A-H]", parsed) if ch in valid]
    if not letters:
        # 允许模型直接输出选项内容
        normalized = reply.strip().lower()
        for opt in options:
            text = opt["text"].strip().lower()
            if text and (normalized == text or normalized.startswith(text) or text in normalized):
                letters = [opt["letter"]]
                break
    if not letters:
        raise RuntimeError(f"AI 未返回有效选项字母: {reply[:120]}")
    unique = sorted(set(letters))
    if question.get("type_int") == "1":
        return "".join(unique)
    return unique[0]


def _score_from_data(data: dict, record_uuid: str = "") -> float | None:
    if not isinstance(data, dict):
        return None
    records = data.get("answerRecords") or []
    if isinstance(records, list):
        for record in records:
            if not isinstance(record, dict):
                continue
            if record_uuid and str(record.get("recordUuid") or "") != record_uuid:
                continue
            for key in ("score", "totalScore", "aiScore"):
                value = _as_float(record.get(key))
                if value is not None:
                    return value
    for key in ("score", "recordScore", "totalScore"):
        value = _as_float(data.get(key))
        if value is not None:
            return value
    for key in ("evaluateResult", "reportData", "endReport"):
        result = data.get(key)
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except ValueError:
                result = None
        if isinstance(result, dict):
            for k in ("totalScore", "score", "aiScore"):
                value = _as_float(result.get(k))
                if value is not None:
                    return value
    return None


def _finish_and_score(
    session: requests.Session,
    page_url: str,
    params: dict[str, str],
    headers: dict[str, str],
    record_uuid: str,
    ai_enc: str,
    record_status: Any,
) -> float | None:
    if record_status not in (1, "1", 2, "2"):
        response = session.post(
            SUBMIT_URL,
            params={
                "courseid": params["courseid"],
                "clazzid": params["clazzid"],
                "cpi": params["cpi"],
                "recordUuid": record_uuid,
            },
            headers=headers,
            timeout=30,
        )
        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError(f"提交思维阶梯任务失败: HTTP {response.status_code}") from exc
        if not payload.get("status"):
            raise RuntimeError(payload.get("msg") or payload.get("errorMsg") or "提交思维阶梯任务失败")

    score_from_stream: float | None = None
    query = {
        "courseId": params["courseid"],
        "clazzId": params["clazzid"],
        "cpi": params["cpi"],
        "aiEnc": ai_enc,
        "recordUuid": record_uuid,
        "isPreview": 0,
    }
    try:
        with session.post(
            REPORT_URL,
            params=query,
            data={},
            headers={**headers, "Content-Type": "application/x-www-form-urlencoded"},
            stream=True,
            timeout=(15, 240),
        ) as response:
            if response.status_code < 400:
                for event, payload in _iter_sse(response):
                    if not payload or payload == "[DONE]":
                        continue
                    try:
                        item = json.loads(payload)
                    except ValueError:
                        continue
                    if not isinstance(item, dict):
                        continue
                    if item.get("errorCode") not in (None, 0, "0"):
                        raise RuntimeError(str(item.get("msg") or item.get("content") or "生成思维阶梯报告失败"))
                    if str(item.get("id") or "") == "score":
                        value = _as_float(str(item.get("content") or "").strip())
                        if value is not None:
                            score_from_stream = value
    except RuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取思维阶梯评估报告流失败，将回查结果: {}", exc)

    deadline = time.time() + 120
    while True:
        try:
            data = _load_data(session, params, headers, record_uuid=record_uuid)
            score = _score_from_data(data, record_uuid)
            if score is not None:
                return score
            if score_from_stream is not None and str(data.get("recordStatus")) in ("1", "2"):
                return score_from_stream
        except Exception as exc:  # noqa: BLE001
            logger.debug("回查思维阶梯评分失败: {}", exc)
        if time.time() >= deadline:
            return score_from_stream
        time.sleep(2)


def submit_think_ladder_practice(
    session: requests.Session,
    study_url: str,
    chat=None,
    model: str = "",
    workdir: Any = None,
    max_steps: int = 100,
) -> dict[str, Any]:
    """完成一个「思维阶梯」AI 实践并返回评分信息。"""
    if not callable(chat):
        raise RuntimeError("思维阶梯 AI 实践必须绑定 AI API 凭据，用于调用 OmniTask AI 网关答题")
    page = session.get(study_url, timeout=30, allow_redirects=True)
    final_url = page.url
    if "think-ladder" not in final_url:
        raise RuntimeError("不是思维阶梯作答页")
    parsed = urlparse(final_url)
    query = parse_qs(parsed.query)
    params = {
        "courseid": (query.get("courseid") or [""])[0],
        "clazzid": (query.get("clazzid") or [""])[0],
        "cpi": (query.get("cpi") or [""])[0],
        "publishRelationUuid": (query.get("publishRelationUuid") or [""])[0],
    }
    if not all(params.values()):
        raise RuntimeError("思维阶梯链接缺少必要参数")
    headers = _headers(final_url)

    data = _load_data(session, params, headers)
    record_uuid = str(data.get("recordUuid") or "")
    record_status = data.get("recordStatus")
    if record_uuid and record_status in (2, "2"):
        score = _score_from_data(data, record_uuid)
        if score is not None:
            logger.info("思维阶梯已完成，沿用记录分数: {} 分, record={}", score, record_uuid)
            return {"record_uuid": record_uuid, "score": score, "source": "ai", "status": "已完成", "steps": 0}
    if not record_uuid:
        record_uuid = _init_record(session, params, headers)
        data = _load_data(session, params, headers, record_uuid=record_uuid)
        record_status = data.get("recordStatus")
    ai_enc = str(data.get("aiEnc") or (query.get("aiEnc") or [""])[0])
    if not ai_enc:
        raise RuntimeError("思维阶梯任务缺少 aiEnc")

    messages = data.get("messageList") or []
    if not messages and record_status not in (1, "1", 2, "2"):
        _stream_talk(session, final_url, params, record_uuid, ai_enc, "")

    recent: list[dict] = []
    steps = 0
    stagnant = 0
    while steps < max_steps:
        data = _load_data(session, params, headers, record_uuid=record_uuid)
        record_status = data.get("recordStatus")
        if record_status in (1, "1", 2, "2"):
            break
        if _all_topics_done(data):
            break
        messages = data.get("messageList") or []
        if not messages:
            _stream_talk(session, final_url, params, record_uuid, ai_enc, "")
            continue
        last = messages[-1] if isinstance(messages[-1], dict) else {}
        if str(last.get("role")) == "1":
            stagnant += 1
            if stagnant > 3:
                raise RuntimeError("思维阶梯用户消息未得到 AI 回复")
            _stream_talk(session, final_url, params, record_uuid, ai_enc, "")
            continue
        question = _question_of(last)
        if not question.get("stem"):
            # 可能是总结/提示消息；尝试让服务端继续出题
            stagnant += 1
            if stagnant > 3:
                break
            result = _stream_talk(session, final_url, params, record_uuid, ai_enc, "")
            if any("SummaryTopic" in mark for mark in result.get("markers") or []):
                continue
            continue
        stagnant = 0
        answer = _ask_select(chat, model, data, question, recent)
        steps += 1
        logger.info(
            "思维阶梯第 {} 题: 知识点={} 选择={}",
            steps,
            question.get("knowledge", ""),
            answer,
        )
        options_text = "; ".join(f"{o['letter']}.{o['text']}" for o in question["options"])
        _stream_talk(session, final_url, params, record_uuid, ai_enc, answer)
        # 记录本轮结果用于后续避免重复错误
        after = _load_data(session, params, headers, record_uuid=record_uuid)
        after_messages = after.get("messageList") or []
        feedback = ""
        if len(after_messages) > len(messages):
            for item in after_messages[len(messages):]:
                if isinstance(item, dict) and str(item.get("role")) == "2":
                    parsed_feedback = _parse_content(item)
                    feedback = str(parsed_feedback.get("preAppendContent") or parsed_feedback.get("content") or "")
                    if not feedback:
                        feedback = str(item.get("content") or "")
                    break
        recent.append({
            "stem": question.get("stem", ""),
            "options_text": options_text,
            "chosen": answer,
            "feedback": feedback,
        })

    data = _load_data(session, params, headers, record_uuid=record_uuid)
    record_status = data.get("recordStatus")
    if record_status not in (1, "1", 2, "2") and not _all_topics_done(data):
        dimensions = data.get("dimensionList") or []
        remaining = sum(
            1 for dim in dimensions if isinstance(dim, dict)
            for topic in (dim.get("topicList") or [])
            if isinstance(topic, dict) and not topic.get("isDone")
        )
        logger.warning("思维阶梯答题达到上限，剩余知识点 {} 个，仍将提交当前记录", remaining)
    score = _finish_and_score(
        session,
        final_url,
        params,
        headers,
        record_uuid,
        ai_enc,
        record_status,
    )
    if workdir:
        try:
            from pathlib import Path

            out = Path(workdir) / f"omnitask-think-{record_uuid}.json"
            out.write_text(
                json.dumps(
                    {
                        "title": data.get("title", ""),
                        "record_uuid": record_uuid,
                        "score": score,
                        "steps": steps,
                        "recent": recent,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:  # noqa: BLE001
            pass
    logger.info("思维阶梯已完成: {} 分, record={}, 答题 {} 次", score if score is not None else "未知", record_uuid, steps)
    return {
        "record_uuid": record_uuid,
        "score": score,
        "steps": steps,
        "source": "ai",
        "status": "已提交",
    }
