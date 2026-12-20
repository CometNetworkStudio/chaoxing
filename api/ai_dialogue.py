# -*- coding: utf-8 -*-
"""AI 实践 lib0（情景对话）自动作答与评分。

流程：读取作答页参数 → 初始化/复用作答记录 → 多轮发送学生回复（必须使用
OpenAI 兼容模型生成，未配置 AI API Key 时拒绝执行）→ 结束练习 →
读取 AI 评分。仅处理文本情景对话；语音/VR 等模式暂不支持。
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
CHAT_URL = f"{AI_HOST}/ai-ans/ai-evaluate/v2/scene-chat"
EVAL_URL = f"{AI_HOST}/ai-ans/ai-evaluate/v2/evaluate/stream"

DIALOGUE_SYSTEM_PROMPT = """你是正在完成超星学习通「AI实践-情景对话」任务的大学生。
请根据任务标题、任务要求、场景设定和已有对话，替学生角色写一段自然、观点明确、条理清晰的发言。

要求：
- 直接输出学生要对 AI 角色说的内容，不要加“我：”之类的前缀，也不要加引号或 Markdown。
- 控制在 40 到 180 个汉字，使用简体中文（题目为英文时用英文）。
- 紧扣任务要求中的知识点，回应对方刚才的观点；如果任务要求包含多个场景或要点，只写当前这一轮最合适的一段，不要一次复述全部要求。
- 不要重复自己已经说过的内容，不要编造与课程无关的信息。
"""


def _as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _headers(referer: str) -> dict[str, str]:
    return {"Referer": referer, "X-Requested-With": "XMLHttpRequest"}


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
        raise RuntimeError(f"读取 AI 对话任务失败: HTTP {response.status_code}") from exc
    if payload.get("errorCode") not in (None, 0, "0", 200, "200"):
        raise RuntimeError(payload.get("errorMsg") or payload.get("msg") or "读取 AI 对话任务失败")
    if not payload.get("status") and not payload.get("data"):
        raise RuntimeError(payload.get("errorMsg") or payload.get("msg") or "读取 AI 对话任务失败")
    return payload.get("data") or {}


def _init_record(session: requests.Session, params: dict[str, str], headers: dict[str, str], scene: str) -> str:
    data = {
        "courseid": params["courseid"],
        "clazzid": params["clazzid"],
        "cpi": params["cpi"],
        "publishRelationUuid": params["publishRelationUuid"],
        "scene": scene,
    }
    response = session.post(INIT_URL, data=data, headers=headers, timeout=30)
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(f"初始化 AI 对话失败: HTTP {response.status_code}") from exc
    record_uuid = str((payload.get("data") or {}).get("recordUuid") or "")
    if not payload.get("status") or not record_uuid:
        raise RuntimeError(payload.get("msg") or payload.get("errorMsg") or "初始化 AI 对话失败")
    return record_uuid


def _iter_sse(response: requests.Response, event_out: list[str]):
    """逐行读取 SSE，yield (event, data_payload)。"""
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
            event_out[:] = [event]
            continue
        if line.startswith("data:"):
            yield event, line[5:].strip()
        else:
            yield event, line.strip()


def _extract_chat_chunk(payload: str) -> str:
    if not payload or payload == "[DONE]":
        return ""
    try:
        item = json.loads(payload)
    except ValueError:
        return payload
    if isinstance(item, (str, int, float)):
        return str(item)
    if not isinstance(item, dict):
        return ""
    if item.get("type") == "conversation.search.result":
        return ""
    if item.get("errorCode") not in (None, 0, "0"):
        raise RuntimeError(str(item.get("msg") or item.get("content") or "AI 对话接口返回错误"))
    value = item.get("content")
    if value is None:
        value = item.get("scene")
    if value is None:
        value = item.get("data")
    if isinstance(value, (str, int, float)):
        return str(value)
    if isinstance(value, dict):
        inner = value.get("content")
        if isinstance(inner, str):
            return inner
    return ""


def _send_message(
    session: requests.Session,
    params: dict[str, str],
    headers: dict[str, str],
    record_uuid: str,
    ai_enc: str,
    user_message: str,
) -> str:
    query = {
        "courseId": params["courseid"],
        "clazzId": params["clazzid"] or 0,
        "cpi": params["cpi"],
        "aiEnc": ai_enc,
        "recordUuid": record_uuid,
        "isPreview": 0,
        "isUseJson": "true",
    }
    req_headers = {
        **headers,
        "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
        "Accept": "text/event-stream",
    }
    with session.post(
        CHAT_URL,
        params=query,
        data={"userMessage": user_message},
        headers=req_headers,
        stream=True,
        timeout=(15, 180),
    ) as response:
        if response.status_code >= 400:
            raise RuntimeError(f"发送对话失败: HTTP {response.status_code}")
        content_type = response.headers.get("Content-Type", "")
        if "event-stream" not in content_type and "json" in content_type:
            payload = response.json()
            raise RuntimeError(str(payload.get("msg") or payload.get("errorMsg") or "发送对话失败"))
        parts: list[str] = []
        event_box: list[str] = [""]
        for event, payload in _iter_sse(response, event_box):
            if payload == "[DONE]":
                break
            if event == "error":
                try:
                    err = json.loads(payload)
                    message = err.get("msg") or err.get("content") or payload
                except ValueError:
                    message = payload
                raise RuntimeError(str(message))
            chunk = _extract_chat_chunk(payload)
            if chunk:
                parts.append(chunk)
        return "".join(parts).strip()


def _chat_text(messages: list[dict], chat, model: str) -> str:
    if not callable(chat):
        raise RuntimeError("当前任务未绑定 AI API 凭据")
    return str(chat(messages, model=model) or "").strip()


def _history_lines(history: list[dict], limit: int = 16) -> str:
    lines: list[str] = []
    for item in history[-limit:]:
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        role = item.get("role")
        prefix = "我说" if role == "user" else "对方说"
        lines.append(f"{prefix}：{content}")
    return "\n".join(lines)


def _generate_reply_with_ai(
    info: dict,
    history: list[dict],
    chat,
    model: str,
) -> str:
    prompt = (
        f"任务标题：{info.get('title', '')}\n"
        f"你的角色：{info.get('userCharacter', '学生')}\n"
        f"AI 角色：{info.get('aiCharacter', 'AI')}\n"
        f"任务要求：\n{info.get('requirement', '')}\n\n"
        f"场景说明：\n{info.get('scene', '')}\n\n"
        f"已有对话：\n{_history_lines(history)}\n\n"
        "请写出你现在要对 AI 角色说的下一段话。"
    )
    messages = [
        {"role": "system", "content": DIALOGUE_SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ]
    text = _chat_text(messages, chat, model)
    text = re.sub(r"^(?:我|学生|答)\s*[:：]\s*", "", text)
    text = re.sub(r"^[“\"']+|[”\"']+$", "", text).strip()
    if not text:
        raise RuntimeError("AI 未返回有效对话内容")
    return text





def _auto_turns(requirement: str) -> int:
    text = str(requirement or "")
    count = len(re.findall(r"场景\s*[①②③④⑤⑥⑦⑧⑨⑩\d]", text))
    if not count:
        count = len(re.findall(r"[①②③④⑤⑥⑦⑧⑨⑩]", text))
    if not count:
        count = len(re.findall(r"(?m)^\s*\d+[.、)]\s*", text))
    if not count:
        count = 4
    return max(1, min(8, count))


def _score_from_data(data: dict, record_uuid: str = "") -> float | None:
    if not isinstance(data, dict):
        return None
    for record in data.get("answerRecords") or []:
        if record_uuid and str(record.get("recordUuid") or "") != record_uuid:
            continue
        value = _as_float(record.get("score"))
        if value is not None:
            return value
    value = _as_float(data.get("recordScore"))
    if value is not None:
        return value
    result = data.get("evaluateResult")
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            result = None
    if isinstance(result, dict):
        for key in ("totalScore", "aiScore", "score"):
            value = _as_float(result.get(key))
            if value is not None:
                return value
        inner = result.get("data")
        if isinstance(inner, dict):
            for key in ("totalScore", "aiScore", "score"):
                value = _as_float(inner.get(key))
                if value is not None:
                    return value
    return None


def _score_from_stream_text(text: str) -> float | None:
    cleaned = str(text or "").replace("[debateBothEnd]", "").replace("\r", "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    if cleaned:
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict):
                for key in ("totalScore", "aiScore", "score"):
                    value = _as_float(parsed.get(key))
                    if value is not None:
                        return value
        except ValueError:
            pass
    match = re.search(r'"(?:totalScore|aiScore|score)"\s*:\s*([0-9]+(?:\.[0-9]+)?)', cleaned)
    return float(match.group(1)) if match else None


def _submit_and_evaluate(
    session: requests.Session,
    params: dict[str, str],
    headers: dict[str, str],
    record_uuid: str,
    ai_enc: str,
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
        raise RuntimeError(f"结束练习失败: HTTP {submit.status_code}") from exc
    if not submit_payload.get("status"):
        raise RuntimeError(submit_payload.get("msg") or submit_payload.get("errorMsg") or "结束练习失败")
    if submit_payload.get("data") not in (1, "1", True):
        raise RuntimeError(submit_payload.get("msg") or f"结束练习返回异常: {submit_payload.get('data')}")

    query = {
        "courseId": params["courseid"],
        "clazzId": params["clazzid"] or 0,
        "cpi": params["cpi"],
        "aiEnc": ai_enc,
        "recordUuid": record_uuid,
        "isPreview": 0,
        "useJsonScheme": "true",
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
                event_box = [""]
                for event, payload in _iter_sse(response, event_box):
                    if payload == "[DONE]":
                        break
                    try:
                        item = json.loads(payload)
                    except ValueError:
                        stream_text.append(payload)
                        continue
                    if isinstance(item, dict):
                        if item.get("errorCode") not in (None, 0, "0"):
                            message = item.get("content") or item.get("msg") or "AI 评分失败"
                            if item.get("errorCode") == 4506:
                                raise RuntimeError(str(message))
                            stream_text.append(payload)
                            continue
                        if item.get("type") == "text" and isinstance(item.get("content"), str):
                            stream_text.append(item["content"].replace("[debateBothEnd]", ""))
                    elif isinstance(item, str):
                        stream_text.append(item)
    except RuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取评分流失败，将回查评分结果: {}", exc)

    score = _score_from_stream_text("".join(stream_text))
    deadline = time.time() + 90
    while True:
        try:
            data = _load_data(session, params, headers, record_uuid=record_uuid)
            loaded = _score_from_data(data, record_uuid)
            if loaded is not None:
                return loaded
            if score is not None and data.get("recordStatus") not in (0, "0", None):
                return score
        except Exception as exc:  # noqa: BLE001
            logger.debug("回查 AI 对话评分失败: {}", exc)
        if time.time() >= deadline:
            return score
        time.sleep(2)


def _run_dialogue_attempt(
    session: requests.Session,
    params: dict[str, str],
    headers: dict[str, str],
    data: dict,
    chat,
    model: str,
    total_turns: int,
    workdir: Any = None,
) -> dict[str, Any]:
    ai_enc = str(data.get("aiEnc") or "")
    if not ai_enc:
        raise RuntimeError("情景对话缺少 aiEnc")
    record_uuid = str(data.get("recordUuid") or "")
    messages = [dict(item) for item in (data.get("messages") or []) if item.get("role") in ("user", "assistant")]
    existing_user_count = sum(1 for item in messages if item.get("role") == "user")
    if not record_uuid:
        record_uuid = _init_record(session, params, headers, str(data.get("scene") or ""))
        messages = [item for item in messages if item.get("role") == "assistant" and item.get("isPrologue")]
    remaining_turns = max(0, total_turns - existing_user_count)
    sent = 0
    for index in range(remaining_turns):
        try:
            reply = _generate_reply_with_ai(
                data,
                messages,
                chat,
                model,
            )
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"AI 生成情景对话回复失败: {exc}") from exc
        ai_reply = _send_message(session, params, headers, record_uuid, ai_enc, reply)
        if not ai_reply:
            raise RuntimeError("AI 对话未返回回复")
        messages.append({"role": "user", "content": reply})
        messages.append({"role": "assistant", "content": ai_reply})
        sent += 1
        logger.info("情景对话第 {}/{} 轮完成", existing_user_count + index + 1, total_turns)

    score = _submit_and_evaluate(session, params, headers, record_uuid, ai_enc)
    if workdir:
        try:
            from pathlib import Path

            out = Path(workdir) / f"omnitask-dialogue-{record_uuid}.json"
            out.write_text(
                json.dumps(
                    {
                        "title": data.get("title", ""),
                        "record_uuid": record_uuid,
                        "score": score,
                        "messages": messages,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:  # noqa: BLE001
            pass
    logger.info("AI 情景对话已提交: {} 分, record={}", score if score is not None else "未知", record_uuid)
    return {
        "record_uuid": record_uuid,
        "score": score,
        "turns": sent + existing_user_count,
        "source": "ai",
        "messages": messages,
        "status": "已提交",
    }


def submit_dialogue_practice(
    session: requests.Session,
    study_url: str,
    chat=None,
    model: str = "",
    turns: int = 3,
    min_score: float = 60.0,
    max_attempts: int = 3,
    workdir: Any = None,
) -> dict[str, Any]:
    """完成一个文本情景对话 AI 实践，支持最低分重试，返回分数与记录 ID。"""
    if not callable(chat):
        raise RuntimeError("情景对话 AI 实践必须绑定 AI API 凭据，用于调用 OmniTask AI 网关生成回复")
    page = session.get(study_url, timeout=30, allow_redirects=True)
    final_url = page.url
    if "situationalDialogue" not in final_url:
        raise RuntimeError("不是情景对话作答页")
    parsed = urlparse(final_url)
    query = parse_qs(parsed.query)
    params = {
        "courseid": (query.get("courseid") or [""])[0],
        "clazzid": (query.get("clazzid") or [""])[0],
        "cpi": (query.get("cpi") or [""])[0],
        "publishRelationUuid": (query.get("publishRelationUuid") or [""])[0],
    }
    if not all(params.values()):
        raise RuntimeError("情景对话链接缺少必要参数")
    headers = _headers(final_url)
    data = _load_data(session, params, headers)
    if int(data.get("isAliVideoCall") or 0) or str(data.get("vrSpaceAnswerUrl") or "").strip():
        raise RuntimeError("暂不支持视频通话或 VR 情景对话")
    scene_chat_type = int(data.get("sceneChatType") or 0)
    if scene_chat_type not in (0, 1, 2):
        raise RuntimeError(f"暂不支持该情景对话模式: sceneChatType={scene_chat_type}")

    total_turns = max(1, min(12, int(turns) if turns and int(turns) > 0 else 3))
    # 每次重试都从最新任务数据重新初始化作答
    min_score = float(min_score) if min_score is not None else 60.0
    max_attempts = max(1, min(10, int(max_attempts) if max_attempts and int(max_attempts) > 0 else 3))
    attempts = 0
    scores: list[float] = []
    best: dict[str, Any] | None = None
    while attempts < max_attempts:
        if attempts > 0:
            data = _load_data(session, params, headers)
            remain = data.get("remainScoreCount")
            if remain is not None:
                try:
                    if int(remain) <= 0:
                        logger.warning("平台剩余作答次数不足，停止重试")
                        break
                except (TypeError, ValueError):
                    pass
        attempts += 1
        outcome = _run_dialogue_attempt(
            session, params, headers, data, chat, model, total_turns, workdir=workdir
        )
        score = outcome.get("score")
        if score is not None:
            scores.append(float(score))
        if best is None or (
            score is not None and (best.get("score") is None or score > best.get("score"))
        ):
            best = outcome
        if score is not None and score >= min_score:
            break
        if attempts < max_attempts:
            logger.info(
                "情景对话得分 {} 低于最低分 {}，准备第 {} 次尝试",
                score if score is not None else "未知",
                min_score,
                attempts + 1,
            )
    if best is None:
        raise RuntimeError("情景对话未完成任何一次作答")
    result = dict(best)
    result["source"] = "ai"
    result["status"] = "已提交"
    result["attempts"] = attempts
    result["scores"] = scores
    logger.info(
        "AI 情景对话完成: 最佳 {} 分, 尝试 {} 次, 各次分数={}",
        result.get("score") if result.get("score") is not None else "未知",
        attempts,
        scores,
    )
    return result
