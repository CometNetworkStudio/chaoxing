# -*- coding: utf-8 -*-
"""AI 实践「思辨擂台」自动辩论与评分。

流程：读取任务页参数 → 初始化/复用辩论记录 → AI 生成每轮辩词并通过
debate-chat 流式接口发送 → 完成规定轮数 → 提交并读取评分。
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
CHAT_URL = f"{AI_HOST}/ai-ans/ai-evaluate/v2/debate-chat"
EVAL_URL = f"{AI_HOST}/ai-ans/ai-evaluate/v2/evaluate/stream"

DEBATE_SYSTEM_PROMPT = """你是正在完成超星学习通「AI实践-思辨擂台」任务的大学生辩手。
请根据辩题、立场和对话，替学生本人写下一轮辩论发言。只输出辩词正文，不要前缀、Markdown、编号或引号；使用简体中文，约 200 到 300 个汉字；坚持己方立场，反驳对方最新观点并结合马克思主义理论和具体案例，避免重复。"""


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
        raise RuntimeError(f"读取思辨擂台任务失败: HTTP {response.status_code}") from exc
    if payload.get("errorCode") not in (None, 0, "0", 200, "200"):
        raise RuntimeError(payload.get("errorMsg") or payload.get("msg") or "读取思辨擂台任务失败")
    if not payload.get("status") and not payload.get("data"):
        raise RuntimeError(payload.get("errorMsg") or payload.get("msg") or "读取思辨擂台任务失败")
    return payload.get("data") or {}


def _init_record(session: requests.Session, params: dict[str, str], headers: dict[str, str], position: int = 0) -> str:
    data = {
        "courseid": params["courseid"],
        "clazzid": params["clazzid"],
        "cpi": params["cpi"],
        "publishRelationUuid": params["publishRelationUuid"],
        "type": "5",
        "position": str(position),
    }
    response = session.post(INIT_URL, data=data, headers=headers, timeout=30)
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(f"初始化思辨擂台失败: HTTP {response.status_code}") from exc
    record_uuid = str((payload.get("data") or {}).get("recordUuid") or "")
    if not payload.get("status") or not record_uuid:
        raise RuntimeError(payload.get("msg") or payload.get("errorMsg") or "初始化思辨擂台失败")
    return record_uuid


def _parse_score_standard(raw: Any) -> list[dict]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


def _stream_debate_chat(
    session: requests.Session,
    page_url: str,
    params: dict[str, str],
    record_uuid: str,
    ai_enc: str,
    user_message: str,
) -> str:
    query = {
        "courseId": params["courseid"],
        "cpi": params["cpi"],
        "recordUuid": record_uuid,
        "clazzId": params["clazzid"],
        "isPreview": 0,
        "aiEnc": ai_enc,
    }
    req_headers = _headers(page_url)
    # 前端使用 FormData 提交，保持 multipart/form-data 兼容
    files = {"userMessage": (None, user_message)}
    chunks: list[str] = []
    with session.post(
        CHAT_URL,
        params=query,
        files=files,
        headers=req_headers,
        stream=True,
        timeout=(15, 180),
    ) as response:
        if response.status_code >= 400:
            try:
                body = response.text[:300]
            except Exception:  # noqa: BLE001
                body = ""
            raise RuntimeError(f"思辨擂台对话失败: HTTP {response.status_code} {body}")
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
                raise RuntimeError(str(item.get("msg") or item.get("content") or "思辨擂台对话返回错误"))
            if item.get("type") == "text":
                content = item.get("content")
                if isinstance(content, str):
                    chunks.append(content.replace("[debateBothEnd]", ""))
    return "".join(chunks)


def _chat_with_retry(chat, model: str, messages: list[dict], attempts: int = 3) -> str:
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            reply = str(chat(messages, model=model) or "").strip()
            if reply:
                return reply
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            logger.warning("思辨擂台 AI 调用失败（第 {}/{} 次）: {}", attempt, attempts, exc)
        if attempt < attempts:
            time.sleep(3 * attempt)
    if last_exc:
        raise last_exc
    raise RuntimeError("AI 未返回辩词内容")


def _generate_turn(
    chat,
    model: str,
    data: dict,
    messages: list[dict],
    position: int,
    turn_no: int,
    rounds: int,
) -> str:
    pro = str(data.get("proArguments") or "")
    con = str(data.get("conArguments") or "")
    our_side = "正方（支持、同意辩题观点）" if position == 0 else "反方（反对辩题观点）"
    our_argument = pro if position == 0 else con
    opponent_argument = con if position == 0 else pro
    standards = _parse_score_standard(data.get("scoreStandard") or data.get("scoreStandards"))
    rubric = "、".join(str(item.get("dimension") or "") for item in standards if item.get("dimension")) or "论点契合、论据充分、逻辑清晰、针对反驳"
    # 仅保留最近几轮对话，控制提示词长度和耗时
    transcript_lines = []
    for item in messages[-5:]:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "")
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        speaker = "我方" if role == "user" else "对方"
        limit = 260 if role == "user" else 700
        transcript_lines.append(f"{speaker}：{content[:limit]}")
    transcript = "\n".join(transcript_lines) or "（尚无对话）"
    is_last = turn_no >= rounds
    prompt = f"""辩题：{data.get('title', '')}
我方立场：{our_side}
我方核心论点：{our_argument}
对方核心论点：{opponent_argument}
评分维度：{rubric}

最近对话：
{transcript}

请写第 {turn_no}/{rounds} 轮我方发言（{"最后一轮总结陈词，回应对方并升华我方立场" if is_last else "结合理论依据与具体案例展开，并直接反驳对方最新观点"}）。约 200 到 300 个汉字，只输出辩词正文，不要前缀、标题或引号。"""
    reply = _chat_with_retry(
        chat,
        model,
        [
            {"role": "system", "content": DEBATE_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
    )
    reply = re.sub(r"^```(?:\w+)?\s*|\s*```$", "", reply).strip()
    reply = re.sub(r"^(?:我方|学生|辩手|正方|反方)\s*[：:]\s*", "", reply).strip()
    reply = reply.strip("\"“”")
    if len(reply) < 30:
        raise RuntimeError(f"AI 生成的辩词过短: {reply[:80]}")
    return reply


def _score_from_data(data: dict, record_uuid: str = "", position: int = 0) -> float | None:
    if not isinstance(data, dict):
        return None
    records = data.get("answerRecords") or []
    if isinstance(records, list):
        for record in records:
            if not isinstance(record, dict):
                continue
            if record_uuid and str(record.get("recordUuid") or "") != record_uuid:
                continue
            for key in ("score", "totalScore"):
                value = _as_float(record.get(key))
                if value is not None:
                    return value
    result = data.get("evaluateResult")
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            result = None
    if isinstance(result, dict):
        for key in ("totalScore", "score", "aiScore"):
            value = _as_float(result.get(key))
            if value is not None:
                return value
        both = result.get("debateBothScore")
        if isinstance(both, dict):
            side = both.get("pro_side" if position == 0 else "con_side")
            if isinstance(side, dict):
                for key in ("totalScore", "score"):
                    value = _as_float(side.get(key))
                    if value is not None:
                        return value
    for key in ("score", "recordScore", "totalScore"):
        value = _as_float(data.get(key))
        if value is not None:
            return value
    return None


def _score_from_stream_text(text: str, position: int = 0) -> float | None:
    cleaned = str(text or "").replace("[debateBothEnd]", "").replace("\r", "").strip()
    if not cleaned:
        return None
    normalized = re.sub(r"\}\s*\{", "},{", cleaned)
    objects: list[dict] = []
    try:
        if normalized.startswith("{") and normalized.endswith("}"):
            normalized = "[" + normalized + "]"
        parsed = json.loads(normalized)
        if isinstance(parsed, dict):
            objects = [parsed]
        elif isinstance(parsed, list):
            objects = [item for item in parsed if isinstance(item, dict)]
    except ValueError:
        # 尝试逐个匹配 JSON 对象
        decoder = json.JSONDecoder()
        idx = 0
        while idx < len(normalized):
            brace = normalized.find("{", idx)
            if brace < 0:
                break
            try:
                obj, end = decoder.raw_decode(normalized, brace)
                if isinstance(obj, dict):
                    objects.append(obj)
                idx = end
            except ValueError:
                idx = brace + 1
    if objects:
        merged: dict[str, Any] = {}
        for obj in objects:
            merged.update(obj)
        for key in ("totalScore", "score"):
            value = _as_float(merged.get(key))
            if value is not None:
                return value
        both = merged.get("debateBothScore")
        if isinstance(both, dict):
            side = both.get("pro_side" if position == 0 else "con_side")
            if isinstance(side, dict):
                for key in ("totalScore", "score"):
                    value = _as_float(side.get(key))
                    if value is not None:
                        return value
        for side_key in ("pro_side", "con_side"):
            side = merged.get(side_key)
            if isinstance(side, dict):
                value = _as_float(side.get("totalScore"))
                if value is not None:
                    return value
    match = re.search(r'"(?:totalScore|score)"\s*:\s*([0-9]+(?:\.[0-9]+)?)', cleaned)
    return float(match.group(1)) if match else None


def _submit_and_evaluate(
    session: requests.Session,
    page_url: str,
    params: dict[str, str],
    headers: dict[str, str],
    record_uuid: str,
    ai_enc: str,
    position: int,
) -> float | None:
    submit = session.post(
        SUBMIT_URL,
        data={
            "courseid": params["courseid"],
            "clazzid": params["clazzid"],
            "cpi": params["cpi"],
            "recordUuid": record_uuid,
        },
        headers=headers,
        timeout=30,
    )
    try:
        submit_payload = submit.json()
    except ValueError as exc:
        raise RuntimeError(f"提交思辨擂台失败: HTTP {submit.status_code}") from exc
    if not submit_payload.get("status"):
        raise RuntimeError(submit_payload.get("msg") or submit_payload.get("errorMsg") or "提交思辨擂台失败")

    query = {
        "courseId": params["courseid"],
        "clazzId": params["clazzid"] or 0,
        "cpi": params["cpi"],
        "recordUuid": record_uuid,
        "isPreview": 0,
        "aiEnc": ai_enc,
    }
    stream_text: list[str] = []
    try:
        with session.get(
            EVAL_URL,
            params=query,
            headers={**headers, "Accept": "text/event-stream"},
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
                        stream_text.append(payload)
                        continue
                    if isinstance(item, dict):
                        if item.get("errorCode") not in (None, 0, "0"):
                            message = str(item.get("content") or item.get("msg") or "AI 评分失败")
                            if item.get("errorCode") == 4506:
                                raise RuntimeError(message)
                            continue
                        if item.get("type") == "text" and isinstance(item.get("content"), str):
                            stream_text.append(item["content"].replace("[debateBothEnd]", ""))
                    elif isinstance(item, str):
                        stream_text.append(item)
    except RuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取思辨擂台评分流失败，将回查结果: {}", exc)

    stream_score = _score_from_stream_text("".join(stream_text), position=position)
    deadline = time.time() + 120
    while True:
        try:
            data = _load_data(session, params, headers, record_uuid=record_uuid)
            score = _score_from_data(data, record_uuid, position=position)
            if score is not None:
                return score
            if stream_score is not None and str(data.get("recordStatus")) in ("1", "2"):
                return stream_score
        except Exception as exc:  # noqa: BLE001
            logger.debug("回查思辨擂台评分失败: {}", exc)
        if time.time() >= deadline:
            return stream_score
        time.sleep(2)


def submit_debate_practice(
    session: requests.Session,
    study_url: str,
    chat=None,
    model: str = "",
    workdir: Any = None,
    position: int | None = None,
) -> dict[str, Any]:
    """完成一个「思辨擂台」AI 实践并返回评分信息。"""
    if not callable(chat):
        raise RuntimeError("思辨擂台 AI 实践必须绑定 AI API 凭据，用于调用 OmniTask AI 网关生成辩词")
    page = session.get(study_url, timeout=30, allow_redirects=True)
    final_url = page.url
    if "studebatetheme" not in final_url and "stuaskAndQ" not in final_url:
        raise RuntimeError("不是思辨擂台作答页")
    parsed = urlparse(final_url)
    query = parse_qs(parsed.query)
    params = {
        "courseid": (query.get("courseid") or [""])[0],
        "clazzid": (query.get("clazzid") or [""])[0],
        "cpi": (query.get("cpi") or [""])[0],
        "publishRelationUuid": (query.get("publishRelationUuid") or [""])[0],
    }
    if not all(params.values()):
        raise RuntimeError("思辨擂台链接缺少必要参数")
    headers = _headers(final_url)

    data = _load_data(session, params, headers)
    record_uuid = str(data.get("recordUuid") or "")
    record_status = data.get("recordStatus")
    if record_uuid and record_status in (2, "2"):
        score = _score_from_data(data, record_uuid, position=int(data.get("position") or 0))
        if score is not None:
            logger.info("思辨擂台已完成，沿用记录分数: {} 分, record={}", score, record_uuid)
            return {"record_uuid": record_uuid, "score": score, "source": "ai", "status": "已完成"}

    position_setting = int(data.get("positionSetting") or 0)
    chosen_position = int(position) if position in (0, 1) else 0
    if position_setting not in (0, None) and data.get("position") in (0, 1):
        chosen_position = int(data.get("position"))
    if not record_uuid or record_status not in (0, "0", None):
        record_uuid = _init_record(session, params, headers, position=chosen_position)
        data = _load_data(session, params, headers, record_uuid=record_uuid)
    ai_enc = str(data.get("aiEnc") or "")
    if not ai_enc:
        raise RuntimeError("思辨擂台任务缺少 aiEnc")
    if str(data.get("taskEndedFlag") or "") == "1":
        raise RuntimeError("思辨擂台任务已结束或超出作答时间")
    position = int(data.get("position") if data.get("position") in (0, 1, "0", "1") else chosen_position)
    rounds = int(data.get("roundsNum") or 5)
    rounds = max(1, min(20, rounds))
    target = 2 * rounds

    # 反方（position=1）由 AI 正方先开场
    if position == 1 and not (data.get("messages") or []):
        _stream_debate_chat(session, final_url, params, record_uuid, ai_enc, "")
        data = _load_data(session, params, headers, record_uuid=record_uuid)

    sent_turns = 0
    last_count = -1
    stagnant = 0
    for _ in range(target * 3 + 5):
        data = _load_data(session, params, headers, record_uuid=record_uuid)
        messages = data.get("messages") or []
        if len(messages) >= target:
            break
        if len(messages) == last_count:
            stagnant += 1
            if stagnant >= 3:
                raise RuntimeError("思辨擂台发送辩词后消息数未增加")
        else:
            stagnant = 0
            last_count = len(messages)
            # 等待服务端写入消息
            if messages and isinstance(messages[-1], dict) and str(messages[-1].get("role")) == "user":
                time.sleep(1)
                continue
        turn_no = sum(1 for item in messages if isinstance(item, dict) and str(item.get("role")) == "user") + 1
        text = _generate_turn(chat, model, data, messages, position, turn_no, rounds)
        sent_turns += 1
        logger.info("思辨擂台第 {}/{} 轮我方发言: {}", turn_no, rounds, text[:60])
        if position == 1 and len(messages) >= target - 1:
            _stream_debate_chat(session, final_url, params, record_uuid, ai_enc, text)
        else:
            reply = _stream_debate_chat(session, final_url, params, record_uuid, ai_enc, text)
            if not reply:
                logger.debug("思辨擂台 AI 回复为空，继续读取记录")
        last_count = len(messages)
        time.sleep(0.5)

    data = _load_data(session, params, headers, record_uuid=record_uuid)
    messages = data.get("messages") or []
    if len(messages) < target:
        logger.warning("思辨擂台当前消息数 {}/{}，仍将提交", len(messages), target)
    score = _submit_and_evaluate(
        session,
        final_url,
        params,
        headers,
        record_uuid,
        ai_enc,
        position,
    )
    if workdir:
        try:
            from pathlib import Path

            out = Path(workdir) / f"omnitask-debate-{record_uuid}.json"
            out.write_text(
                json.dumps(
                    {
                        "title": data.get("title", ""),
                        "record_uuid": record_uuid,
                        "score": score,
                        "position": position,
                        "messages": messages,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:  # noqa: BLE001
            pass
    logger.info("思辨擂台已完成: {} 分, record={}", score if score is not None else "未知", record_uuid)
    return {
        "record_uuid": record_uuid,
        "score": score,
        "position": position,
        "rounds": rounds,
        "turns": sent_turns,
        "source": "ai",
        "status": "已提交",
    }
