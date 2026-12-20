# -*- coding: utf-8 -*-
"""超星任务引擎（课程专题/学习计划）读取。

任务引擎与章节、课堂活动是不同数据源：
- ``mobilelearn`` 的 ``getData`` 返回课程专题及其任务点进度；
- ``task.chaoxing.com`` 的 ``studyPlanSubPage`` 返回专题的 ``eTaskUserId``；
- 再用 ``getGroupData`` / ``getPlanDataByGroupId`` 展开课前、课中、课后计划。

本模块只做读取，不提交任何任务。
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from urllib.parse import quote

import requests

from api.base import SessionManager
from api.logger import logger

TASK_HOST = "https://task.chaoxing.com"
MOBILE_HOST = "https://mobilelearn.chaoxing.com"
TASK_REFERER = "https://mobilelearn.chaoxing.com/"


def task_session(base: requests.Session | None = None) -> requests.Session:
    """复制登录 Cookie 到 task.chaoxing.com 可用的会话。"""
    base = base or SessionManager.get_session()
    session = requests.Session()
    session.headers.update(base.headers)
    session.headers.setdefault("X-Requested-With", "XMLHttpRequest")
    for cookie in base.cookies:
        session.cookies.set(cookie.name, cookie.value, domain=".chaoxing.com", path="/")
    return session


def _data(response: requests.Response) -> Any:
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(f"任务接口返回非 JSON: HTTP {response.status_code}") from exc
    if payload.get("code") not in (200, "200"):
        raise RuntimeError(payload.get("message") or f"任务接口返回失败: {payload.get('code')}")
    return payload.get("data")


def _get_task_user_id(session: requests.Session, task_id: str) -> str:
    url = f"{TASK_HOST}/userStudyPlan/studyPlanSubPage?taskId={quote(str(task_id))}&encryJumpGroupId=null"
    response = session.get(url, headers={"Referer": TASK_REFERER}, timeout=20)
    match = re.search(r"(?:const|let|var)\s+eTaskUserId\s*=\s*['\"]([^'\"]+)", response.text)
    if not match:
        raise RuntimeError(f"专题 {task_id} 未返回 eTaskUserId")
    return match.group(1)


def _get_groups(session: requests.Session, task_user_id: str) -> list[dict]:
    response = session.post(
        f"{TASK_HOST}/userStudyPlan/getGroupData",
        params={"encryTaskUserId": task_user_id},
        headers={"Referer": TASK_REFERER},
        timeout=20,
    )
    data = _data(response)
    return data if isinstance(data, list) else []


def _get_plans(session: requests.Session, task_user_id: str, group_id: str) -> list[dict]:
    response = session.post(
        f"{TASK_HOST}/userStudyPlan/getPlanDataByGroupId",
        params={"encryTaskUserId": task_user_id, "encryGroupId": group_id},
        headers={"Referer": TASK_REFERER},
        timeout=20,
    )
    data = _data(response)
    return data if isinstance(data, list) else []


def get_to_study_url(session: requests.Session, task_user_id: str, encrypt_plan_id: str) -> str:
    response = session.post(
        f"{TASK_HOST}/userStudyPlan/getToStudyUrl",
        params={
            "encryptPlanId": encrypt_plan_id,
            "encryTaskUserId": task_user_id,
            "studyJumpType": 0,
            "isInterface": "false",
        },
        headers={"Referer": TASK_REFERER},
        timeout=20,
    )
    data = _data(response) or {}
    url = str(data.get("url") or "")
    domain = str(data.get("domainName") or "")
    if url.startswith("/") and domain:
        url = f"https://{domain}{url}"
    return url


def get_course_tasks(session: requests.Session, course_id: str, class_id: str) -> list[dict]:
    response = session.get(
        f"{MOBILE_HOST}/v2/apis/active/getData",
        params={"DB_STRATEGY": "DEFAULT", "courseId": course_id, "classId": class_id},
        timeout=30,
    )
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError("读取课程专题失败：返回非 JSON") from exc
    if payload.get("result") not in (1, "1"):
        raise RuntimeError(payload.get("msg") or "读取课程专题失败")
    data = payload.get("data")
    return data if isinstance(data, list) else []


def _plan_status(plan: dict) -> str:
    if plan.get("isFinish"):
        return "已完成:success"
    if plan.get("planAllowStudy") is False:
        return "未开放:grey"
    return "进行中:primary"


def _plan_score(plan: dict) -> str:
    score = plan.get("score")
    if isinstance(score, dict):
        value = score.get("totalScore")
        if value is None:
            value = score.get("score")
        return "" if value is None else str(value)
    return "" if score is None else str(score)


def _normalize_plan(task: dict, group: dict, plan: dict, task_user_id: str) -> dict:
    task_id = str(task.get("id") or "")
    plan_id = str(plan.get("planId") or "")
    progress = plan.get("jobCompleteRate")
    if plan.get("isFinish"):
        progress = 100
    if progress is None:
        progress = 0
    try:
        progress = int(float(progress))
    except (TypeError, ValueError):
        progress = 0
    group_name = str((group.get("taskGroup") or {}).get("name") or "")
    plan_type = plan.get("planType")
    return {
        "key": f"{task_id}:{plan_id}",
        "fields": {
            "plan_key": f"{task_id}:{plan_id}",
            "task_id": task_id,
            "task_name": str(task.get("name") or ""),
            "group_id": str((group.get("taskGroup") or {}).get("id") or ""),
            "group_name": group_name,
            "plan_id": plan_id,
            "name": str(plan.get("name") or ""),
            "plan_type": "" if plan_type is None else str(plan_type),
            "plan_type_name": str(plan.get("planTypeName") or ""),
            "progress": f"{progress}%",
            "score": _plan_score(plan),
            "status": _plan_status(plan),
            "finished": "true" if plan.get("isFinish") else "false",
            "start": str(plan.get("startDateStr") or ""),
            "end": str(plan.get("endDateStr") or ""),
            "external_data_id": str(plan.get("externalDataId") or ""),
            "encrypt_plan_id": str(plan.get("encryptPlanId") or ""),
            "encrypt_task_user_id": task_user_id,
            "allow_study": "true" if plan.get("planAllowStudy") is not False else "false",
        },
    }


def _expand_task(base: requests.Session, task: dict) -> list[dict]:
    task_id = str(task.get("id") or "")
    if not task_id:
        return []
    session = task_session(base)
    task_user_id = _get_task_user_id(session, task_id)
    groups = _get_groups(session, task_user_id)
    rows: list[dict] = []
    for group in groups:
        group_id = str(group.get("encryptGroupId") or "")
        if not group_id:
            continue
        for plan in _get_plans(session, task_user_id, group_id):
            rows.append(_normalize_plan(task, group, plan, task_user_id))
    return rows


def classify_ai_plan(fields: dict, timeout: int = 20) -> str:
    """判断 AI 实践的具体类型；常见题型先按名称识别，其余再请求作答页确认。"""
    if str(fields.get("plan_type_name") or "") != "AI实践":
        return ""
    name = str(fields.get("name") or "")
    if any(key in name for key in ("思维阶梯", "四阶训练")):
        return "思维阶梯"
    if any(key in name for key in ("思辨擂台", "辩论")):
        return "思辨擂台"
    if any(key in name for key in ("作品上传", "思维导图", "分析报告")):
        return "作品上传"
    if any(key in name for key in ("情景对话", "AI互动", "对话", "回应不同观点")):
        return "文本情景对话"
    if name.startswith(('用"', "用“")):
        return "文本情景对话"
    try:
        session = task_session()
        url = get_to_study_url(
            session,
            str(fields.get("encrypt_task_user_id") or ""),
            str(fields.get("encrypt_plan_id") or ""),
        )
        if not url:
            return ""
        response = session.get(url, timeout=timeout, allow_redirects=False)
        final_url = response.headers.get("Location") or url
        if response.status_code < 400 and "Location" not in response.headers and "situationalDialogue" not in final_url and "/ai-evaluate/v2/answer" not in final_url:
            final_url = session.get(url, timeout=timeout, allow_redirects=True).url
        if "situationalDialogue" in final_url:
            return "文本情景对话"
        if "think-ladder" in final_url:
            return "思维阶梯"
        if "studebatetheme" in final_url or "stuaskAndQ" in final_url:
            return "思辨擂台"
        if "/ai-evaluate/v2/answer" in final_url:
            return "作品上传"
        return "其他"
    except Exception as exc:  # noqa: BLE001
        logger.debug("判断 AI 实践类型失败: {}", exc)
        return ""


def list_plans(course_id: str, class_id: str, max_workers: int = 4) -> list[dict]:
    """展开一门课程的全部专题计划。"""
    base = SessionManager.get_session()
    tasks = get_course_tasks(base, course_id, class_id)
    rows: list[dict] = []
    if not tasks:
        return rows
    workers = max(1, min(max_workers, len(tasks)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_expand_task, base, task): task for task in tasks}
        for future in as_completed(futures):
            task = futures[future]
            try:
                rows.extend(future.result())
            except Exception as exc:  # noqa: BLE001
                logger.warning("读取专题任务失败: {}: {}", task.get("name", ""), exc)
    rows.sort(key=lambda item: (item["fields"]["task_id"], item["fields"]["group_id"], item["fields"]["plan_id"]))
    return rows
