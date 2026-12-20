# -*- coding: utf-8 -*-
"""OmniTask stdio 适配层。

平台只通过 stdin/stdout 与本文件交互；真正的业务逻辑仍复用 chaoxing 的 api 包。
平台模式下不生成 config.ini，不写 cookies.txt，不启用 TikuManual。
"""

from __future__ import annotations

import builtins
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from omnitask_sdk import action, listing, serve
from omnitask_sdk.context import CancelledError

import api.base as base
from api import ai_debate, ai_dialogue, ai_practice, ai_think_ladder, task_engine
from api.answer import DummyTiku, Tiku
from api.logger import logger

import main as chaoxing_main

# 平台 stdout 只能输出协议 JSON，把业务代码里零散的 print 全部改到 stderr。
_REAL_PRINT = builtins.print


def _print_to_stderr(*args, **kwargs):
    kwargs["file"] = sys.stderr
    return _REAL_PRINT(*args, **kwargs)


builtins.print = _print_to_stderr

# 内存 Cookie 存储：避免登录时把凭据写到工作区的 cookies.txt。
_COOKIE_TEXT = {"value": ""}
_EMIT_LOCK = threading.RLock()


def _normalize_cookie_text(value) -> str:
    text = str(value or "").replace("\r", "\n").strip()
    if not text:
        return ""
    # 同时兼容浏览器复制的一行 Cookie 和多行键值。
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    return "; ".join(lines)


def _parse_cookie_text(text: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for item in str(text or "").split(";"):
        item = item.strip()
        if not item:
            continue
        key, separator, value = item.partition("=")
        if separator and key.strip():
            cookies[key.strip()] = value.strip()
    return cookies


def _memory_save_cookies(session) -> None:
    _COOKIE_TEXT["value"] = ";".join(f"{key}={value}" for key, value in session.cookies.items())


def _memory_use_cookies() -> dict[str, str]:
    return _parse_cookie_text(_COOKIE_TEXT["value"])


# SessionManager 在 api.base 模块内按名字查找 use_cookies/save_cookies，
# 这里替换模块属性即可让登录流程只使用内存 Cookie。
base.save_cookies = _memory_save_cookies
base.use_cookies = _memory_use_cookies


def _truthy(value, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _as_int(value, default: int, minimum: int | None = None, maximum: int | None = None) -> int:
    try:
        result = int(float(value))
    except (TypeError, ValueError):
        result = default
    if minimum is not None:
        result = max(minimum, result)
    if maximum is not None:
        result = min(maximum, result)
    return result


def _as_float(value, default: float, minimum: float | None = None, maximum: float | None = None) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        result = default
    if minimum is not None:
        result = max(minimum, result)
    if maximum is not None:
        result = min(maximum, result)
    return result


def _as_text(value, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip()


def _apply_proxy() -> None:
    proxy = _as_text(os.environ.get("OMNITASK_PROXY"))
    if not proxy:
        return
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        os.environ[key] = proxy


def _configure_logging(ctx=None, verbose: bool = False) -> None:
    """替换 loguru 默认 sink：不再写 chaoxing.log，并把日志转成平台事件。"""
    logger.remove()
    level = "DEBUG" if verbose else "INFO"

    if ctx is not None:
        def _ctx_sink(message) -> None:
            record = message.record
            name = record["level"].name.upper()
            if name in {"TRACE", "DEBUG"}:
                mapped = "debug"
            elif name == "WARNING":
                mapped = "warn"
            elif name in {"ERROR", "CRITICAL"}:
                mapped = "error"
            else:
                mapped = "info"
            try:
                with _EMIT_LOCK:
                    ctx.log(record["message"], mapped)
            except Exception:
                pass

        logger.add(_ctx_sink, level=level, enqueue=False, colorize=False, format="{message}")

    logger.add(
        sys.stderr,
        level=level,
        enqueue=False,
        colorize=False,
        format="{time:HH:mm:ss} | {level} | {message}",
    )


def _build_tiku(ctx):
    provider = _as_text(ctx.params.get("tiku_provider"))
    if not provider:
        return DummyTiku()

    names = [name.strip() for name in provider.split(",") if name.strip()]
    if "TikuManual" in names:
        raise RuntimeError("平台模式不支持手动题库 TikuManual，请改用其他题库或留空")

    valid = {"TikuYanxi", "TikuGo", "TikuLike", "TikuAdapter", "AI", "SiliconFlow"}
    invalid = [name for name in names if name not in valid]
    if invalid:
        raise RuntimeError("不支持的题库: " + ", ".join(invalid))

    credentials = ctx.credentials or {}
    token = _as_text(credentials.get("tiku_token"))
    api_key = _as_text(credentials.get("tiku_api_key"))
    go_authorization = _as_text(credentials.get("go_authorization"))
    endpoint = _as_text(ctx.params.get("tiku_endpoint"))
    model = _as_text(ctx.params.get("tiku_model"))
    tiku_url = _as_text(ctx.params.get("tiku_url"))

    if any(name in {"TikuYanxi", "TikuLike"} for name in names) and not token:
        raise RuntimeError("所选题库需要填写凭据 tiku_token")
    if any(name in {"AI", "SiliconFlow"} for name in names) and not api_key:
        raise RuntimeError("所选题库需要填写凭据 tiku_api_key")
    if "TikuAdapter" in names and not tiku_url:
        raise RuntimeError("TikuAdapter 需要填写题库地址 tiku_url")
    if "AI" in names and (not endpoint or not model):
        raise RuntimeError("AI 题库需要填写 tiku_endpoint 和 tiku_model")

    config = {
        "provider": ",".join(names),
        "submit": "true" if _truthy(ctx.params.get("tiku_submit")) else "false",
        "cover_rate": str(_as_float(ctx.params.get("tiku_cover_rate"), 0.9, 0.0, 1.0)),
        "delay": str(_as_float(ctx.params.get("tiku_delay"), 1.0, 0.0)),
        "tokens": token,
        "check_llm_connection": "false",
        "true_list": "正确,对,√,是",
        "false_list": "错误,错,×,否,不对,不正确",
        # AI
        "endpoint": endpoint,
        "key": api_key,
        "model": model,
        "http_proxy": "",
        "min_interval_seconds": "3",
        # SiliconFlow
        "siliconflow_key": api_key,
        "siliconflow_model": model or "deepseek-ai/DeepSeek-R1",
        "siliconflow_endpoint": endpoint or "https://api.siliconflow.cn/v1/chat/completions",
        # TikuAdapter
        "url": tiku_url,
        # GO题
        "go_authorization": go_authorization,
        "go_min_interval": "1.0",
        "go_retry_times": "3",
        "go_retry_backoff": "1.2",
        # LIKE
        "likeapi_search": False,
        "likeapi_vision": True,
        "likeapi_model": "glm-4.5-air",
        "likeapi_retry": True,
        "likeapi_retry_times": "3",
    }

    try:
        tiku = Tiku.get_tiku_from_config(config)
        tiku.init_tiku()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"题库初始化失败: {type(exc).__name__}: {exc}") from exc

    if _truthy(ctx.params.get("tiku_check_connection")) and any(
        name in {"AI", "SiliconFlow"} for name in names
    ):
        if not tiku.check_llm_connection():
            raise RuntimeError("大模型连接检查失败，请检查端点和 API Key")
    return tiku


def _create_chaoxing(ctx, tiku):
    credentials = ctx.credentials or {}
    username = _as_text(credentials.get("username"))
    password = str(credentials.get("password") or "")
    cookie = _as_text(credentials.get("cookie"))
    _COOKIE_TEXT["value"] = _normalize_cookie_text(cookie)

    if not cookie and (not username or not password):
        raise RuntimeError("请填写账号密码，或填写 Cookie")

    _apply_proxy()
    chaoxing = base.Chaoxing(
        account=base.Account(username, password),
        tiku=tiku,
        query_delay=_as_float(ctx.params.get("tiku_delay"), 1.0, 0.0),
        work_max_retries=_as_int(ctx.params.get("work_max_retries"), 3, 1, 10),
        work_redo_enabled=_truthy(ctx.params.get("work_redo_enabled")),
    )
    return chaoxing, bool(cookie)


def _login(ctx, chaoxing, use_cookie: bool) -> None:
    with _EMIT_LOCK:
        ctx.step("login", "登录", "running")
    try:
        state = chaoxing.login(login_with_cookies=use_cookie)
    except Exception as exc:  # noqa: BLE001
        with _EMIT_LOCK:
            ctx.step("login", "登录", "failed")
        raise RuntimeError(f"登录异常: {type(exc).__name__}: {exc}") from exc

    if not state.get("status"):
        message = str(state.get("msg") or "未知错误")
        with _EMIT_LOCK:
            ctx.step("login", "登录", "failed")
        raise RuntimeError(f"登录失败: {message}")
    with _EMIT_LOCK:
        ctx.step("login", "登录", "succeeded")


def _prepare(ctx, need_tiku: bool = True):
    _configure_logging(ctx, _truthy(ctx.params.get("verbose")))
    tiku = _build_tiku(ctx) if need_tiku else DummyTiku()
    chaoxing, use_cookie = _create_chaoxing(ctx, tiku)
    _login(ctx, chaoxing, use_cookie)
    return chaoxing


def _dedupe_courses(courses) -> list[dict]:
    result: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for course in courses or []:
        course_id = str(course.get("courseId", ""))
        clazz_id = str(course.get("clazzId", ""))
        key = (course_id, clazz_id)
        if not course_id or key in seen:
            continue
        seen.add(key)
        result.append(course)
    return result


def _select_courses(all_courses, course_ids: str) -> list[dict]:
    courses = _dedupe_courses(all_courses)
    tokens = [token.strip() for token in str(course_ids or "").split(",") if token.strip()]
    if not tokens or any(token.lower() == "all" for token in tokens):
        return courses

    selected: list[dict] = []
    for course in courses:
        course_id = str(course.get("courseId", ""))
        clazz_id = str(course.get("clazzId", ""))
        cpi = str(course.get("cpi", ""))
        keys = {course_id, f"{course_id}:{clazz_id}", f"{course_id}:{clazz_id}:{cpi}"}
        if keys.intersection(tokens):
            selected.append(course)
    if not selected:
        raise RuntimeError(f"未找到指定课程: {course_ids}")
    return selected


def _load_courses(ctx, chaoxing) -> list[dict]:
    with _EMIT_LOCK:
        ctx.step("courses", "读取课程", "running")
    all_courses = chaoxing.get_course_list()
    courses = _select_courses(all_courses, _as_text(ctx.params.get("course_ids")))
    with _EMIT_LOCK:
        ctx.step("courses", "读取课程", "succeeded")
        ctx.log(f"共 {len(courses)} 门课程")
    return courses


def _load_tasks(ctx, chaoxing, courses) -> list:
    with _EMIT_LOCK:
        ctx.step("chapters", "读取章节", "running")
    tasks: list = []
    limit = _as_int(ctx.params.get("limit"), 0, 0)
    for course in courses:
        title = course.get("title", "")
        logger.info("正在读取课程章节: {}", title)
        try:
            point_list = chaoxing.get_course_point(
                course["courseId"], course["clazzId"], course["cpi"]
            )
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"读取课程章节失败: {title}: {exc}") from exc
        for index, point in enumerate(point_list.get("points") or []):
            tasks.append(chaoxing_main.ChapterTask(point=point, index=index, course=course))
            if limit > 0 and len(tasks) >= limit:
                break
        if limit > 0 and len(tasks) >= limit:
            break

    with _EMIT_LOCK:
        ctx.step("chapters", "读取章节", "succeeded")
        ctx.log(f"共 {len(tasks)} 个章节待处理")
    return tasks


def _summarize(tasks) -> list[dict]:
    groups: dict[tuple[str, str], dict] = {}
    for task in tasks:
        course = task.course
        course_id = str(course.get("courseId", ""))
        clazz_id = str(course.get("clazzId", ""))
        key = (course_id, clazz_id)
        row = groups.get(key)
        if row is None:
            row = {
                "course": str(course.get("title", "")),
                "total": 0,
                "done": 0,
                "failed": 0,
                "not_open": 0,
            }
            groups[key] = row
        row["total"] += 1
        if task.result == chaoxing_main.ChapterResult.SUCCESS:
            row["done"] += 1
        elif task.result == chaoxing_main.ChapterResult.ERROR:
            row["failed"] += 1
        elif task.result == chaoxing_main.ChapterResult.NOT_OPEN:
            row["not_open"] += 1

    rows: list[dict] = []
    for row in groups.values():
        if row["failed"]:
            status = "有失败:error"
        elif row["not_open"]:
            status = "有未开放:warning"
        elif row["done"] == row["total"]:
            status = "已完成:success"
        elif row["done"]:
            status = "进行中:primary"
        else:
            status = "未完成:grey"
        rows.append(
            {
                "course": row["course"],
                "total": str(row["total"]),
                "done": str(row["done"]),
                "failed": str(row["failed"]),
                "not_open": str(row["not_open"]),
                "status": status,
            }
        )
    return rows


def _run_jobs(ctx, chaoxing, tasks, config) -> None:
    total = len(tasks)
    counters = {"done": 0, "failed": 0}
    counter_lock = threading.Lock()
    video_sent: dict[str, int] = {}
    video_lock = threading.Lock()

    def on_task_done(task) -> None:
        status = task.result
        with counter_lock:
            counters["done"] += 1
            if status == chaoxing_main.ChapterResult.ERROR:
                counters["failed"] += 1
            done = counters["done"]
            failed = counters["failed"]
        label = f"{task.course.get('title', '')} / {task.point.get('title', '')}"
        with _EMIT_LOCK:
            ctx.progress_of(done, total, label, unit="章")
            ctx.metric("failed", "失败章节", failed)
            if status == chaoxing_main.ChapterResult.ERROR:
                ctx.log(f"章节失败: {label}", "warn")
            elif status == chaoxing_main.ChapterResult.NOT_OPEN:
                ctx.log(f"章节未开放: {label}", "warn")

    def on_job(course, job, _job_info) -> None:
        name = job.get("name") or job.get("title") or job.get("type", "")
        with _EMIT_LOCK:
            ctx.metric("current", "当前任务点", f"{course.get('title', '')} / {name}")

    def on_video_progress(course, job, play_time, duration, _type) -> None:
        if not duration:
            return
        percent = min(100, int(play_time * 100 / duration))
        key = str(job.get("jobid") or job.get("name") or id(job))
        with video_lock:
            last = video_sent.get(key)
            if last is not None and percent < 100 and percent - last < 5:
                return
            video_sent[key] = percent
        with _EMIT_LOCK:
            ctx.metric("video", "当前视频", f"{percent}% {job.get('name', '')}".strip())

    chaoxing.kwargs["on_video_progress"] = on_video_progress

    processor = chaoxing_main.JobProcessor(
        chaoxing,
        tasks,
        config,
        on_task_done=on_task_done,
        on_job=on_job,
    )

    with _EMIT_LOCK:
        ctx.progress(0, "开始处理章节")

    error_box: list[BaseException] = []

    def runner() -> None:
        try:
            processor.run()
        except BaseException as exc:  # noqa: BLE001
            error_box.append(exc)

    thread = threading.Thread(target=runner, daemon=True, name="chaoxing-job-runner")
    thread.start()
    while thread.is_alive():
        if ctx.canceled:
            raise CancelledError("任务已取消")
        thread.join(0.5)
    if error_box:
        raise error_box[0]


def _build_common_config(ctx) -> dict:
    notopen = _as_text(ctx.params.get("notopen_action"), "retry")
    if notopen not in {"retry", "continue"}:
        notopen = "retry"
    return {
        "speed": _as_float(ctx.params.get("speed"), 1.0, 1.0, 2.0),
        "jobs": _as_int(ctx.params.get("jobs"), 4, 1, 8),
        "notopen_action": notopen,
        "retry_interval": _as_float(ctx.params.get("retry_interval"), 1.0, 0.0),
    }


@action("study")
def study(ctx) -> None:
    chaoxing = _prepare(ctx, need_tiku=True)
    courses = _load_courses(ctx, chaoxing)
    if not courses:
        with _EMIT_LOCK:
            ctx.log("没有可处理的课程", "warn")
        ctx.result = []
        return

    tasks = _load_tasks(ctx, chaoxing, courses)
    if not tasks:
        with _EMIT_LOCK:
            ctx.log("没有可处理的章节", "warn")
        ctx.result = []
        return

    config = _build_common_config(ctx)
    if not _as_text(ctx.params.get("tiku_provider")):
        with _EMIT_LOCK:
            ctx.log("未配置题库，章节检测将跳过", "warn")

    with _EMIT_LOCK:
        ctx.step("study", "处理章节", "running")
    _run_jobs(ctx, chaoxing, tasks, config)
    rows = _summarize(tasks)
    all_error = bool(rows) and all(str(row.get("status", "")).endswith(":error") for row in rows)
    with _EMIT_LOCK:
        ctx.step("study", "处理章节", "failed" if all_error else "succeeded")
    ctx.result = rows


@action("learning_count")
def learning_count(ctx) -> None:
    chaoxing = _prepare(ctx, need_tiku=False)
    courses = _load_courses(ctx, chaoxing)
    if not courses:
        with _EMIT_LOCK:
            ctx.log("没有可处理的课程", "warn")
        ctx.result = []
        return

    target = _as_int(ctx.params.get("target_count"), 10, 1, 1000)
    total_units = target * len(courses)
    counters = {"done": 0}
    rows: list[dict] = []
    emit_lock = threading.RLock()

    with _EMIT_LOCK:
        ctx.step("count", "增加学习次数", "running")
        ctx.log(f"开始增加学习次数，每门课程 {target} 次，每次约 30 秒")

    for course in courses:
        title = str(course.get("title", ""))
        try:
            point_list = chaoxing.get_course_point(
                course["courseId"], course["clazzId"], course["cpi"]
            )
            points = point_list.get("points") or []
        except Exception as exc:  # noqa: BLE001
            logger.error("读取课程章节失败: {}: {}", title, exc)
            rows.append(
                {"course": title, "target": str(target), "done": "0", "status": "读取章节失败:error"}
            )
            continue

        if not points:
            rows.append(
                {"course": title, "target": str(target), "done": "0", "status": "无章节:warning"}
            )
            continue

        state = {"done": 0}

        def on_progress(_course, current, target_count) -> None:
            if ctx.canceled:
                raise CancelledError("任务已取消")
            state["done"] = current
            with emit_lock:
                counters["done"] += 1
                with _EMIT_LOCK:
                    ctx.progress_of(
                        counters["done"],
                        total_units,
                        f"{_course.get('title', '')} {current}/{target_count}",
                        unit="次",
                    )

        try:
            result = chaoxing.increase_chapter_learning_count(
                course, points, target, on_progress=on_progress
            )
        except CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error("增加章节学习次数失败: {}: {}", title, exc)
            rows.append(
                {"course": title, "target": str(target), "done": str(state["done"]), "status": "失败:error"}
            )
            continue
        done = state["done"]
        if result == base.StudyResult.SUCCESS:
            status = "已完成:success"
        elif done > 0:
            status = "部分完成:warning"
        else:
            status = "失败:error"
        rows.append({"course": title, "target": str(target), "done": str(done), "status": status})

    has_error = any(str(row.get("status", "")).endswith(":error") for row in rows)
    all_error = bool(rows) and all(str(row.get("status", "")).endswith(":error") for row in rows)
    with _EMIT_LOCK:
        ctx.step("count", "增加学习次数", "failed" if all_error else "succeeded")
    if has_error and not all_error:
        with _EMIT_LOCK:
            ctx.log("部分课程增加学习次数失败，详见结果表", "warn")
    ctx.result = rows


def _course_progress(chaoxing, course) -> dict:
    chaoxing.rate_limiter.limit_rate(random_time=True, random_min=0, random_max=0.2)
    point_list = chaoxing.get_course_point(
        course["courseId"], course["clazzId"], course["cpi"]
    )
    points = point_list.get("points") or []
    total = len(points)
    done = sum(1 for point in points if point.get("has_finished"))
    if total == 0:
        return {
            "progress": "",
            "chapters": "0",
            "done": "0",
            "status": "暂无章节:grey",
        }
    job_progress = point_list.get("job_progress") or {}
    percent = job_progress.get("percent")
    if percent is None:
        percent = int(done * 100 / total)
    if percent >= 100:
        status = "已完成:success"
    elif percent > 0:
        status = "进行中:primary"
    else:
        status = "未开始:grey"
    return {
        "progress": f"{percent}%",
        "chapters": str(total),
        "done": str(done),
        "status": status,
    }


@listing()
def courses(ctx):
    _configure_logging(None, False)
    _apply_proxy()
    _COOKIE_TEXT["value"] = ""
    chaoxing, use_cookie = _create_chaoxing(ctx, DummyTiku())
    _login(ctx, chaoxing, use_cookie)

    all_courses = _dedupe_courses(chaoxing.get_course_list())
    include_progress = not _truthy(ctx.params.get("skip_progress"))

    progress_map: dict[tuple[str, str], dict] = {}
    if include_progress and all_courses:
        def fetch(course):
            key = (str(course.get("courseId", "")), str(course.get("clazzId", "")))
            try:
                return key, _course_progress(chaoxing, course)
            except Exception as exc:  # noqa: BLE001
                logger.warning("读取课程进度失败: {}: {}", course.get("title", ""), exc)
                return key, {
                    "progress": "",
                    "chapters": "",
                    "done": "",
                    "status": "读取失败:error",
                }

        with ThreadPoolExecutor(max_workers=4) as pool:
            for key, value in pool.map(fetch, all_courses):
                progress_map[key] = value

    items: list[dict] = []
    for course in all_courses:
        course_id = str(course.get("courseId", ""))
        clazz_id = str(course.get("clazzId", ""))
        course_key = f"{course_id}:{clazz_id}"
        fields = {
            "name": _as_text(course.get("title")),
            "cid": course_id,
            "clazz_id": clazz_id,
            "teacher": _as_text(course.get("teacher")),
            "desc": _as_text(course.get("desc")),
            "course_key": course_key,
            "progress": "",
            "chapters": "",
            "done": "",
            "status": "未计算:grey",
        }
        fields.update(progress_map.get((course_id, clazz_id), {}))
        items.append({"key": course_key, "fields": fields})
    return items


@listing("tasks")
def tasks(ctx):
    _configure_logging(None, False)
    _apply_proxy()
    _COOKIE_TEXT["value"] = ""
    chaoxing, use_cookie = _create_chaoxing(ctx, DummyTiku())
    _login(ctx, chaoxing, use_cookie)

    courses = _select_courses(chaoxing.get_course_list(), _as_text(ctx.params.get("course_ids")))
    rows: list[dict] = []
    for course in courses:
        course_id = str(course.get("courseId", ""))
        clazz_id = str(course.get("clazzId", ""))
        try:
            plans = task_engine.list_plans(course_id, clazz_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取任务计划失败: {}: {}", course.get("title", ""), exc)
            continue
        ai_items = [item for item in plans if item["fields"].get("plan_type_name") == "AI实践"]
        subtypes: dict[str, str] = {}
        if ai_items:
            with ThreadPoolExecutor(max_workers=8) as pool:
                futures = {
                    pool.submit(task_engine.classify_ai_plan, item["fields"]): item["key"]
                    for item in ai_items
                }
                for future in as_completed(futures):
                    key = futures[future]
                    try:
                        subtypes[key] = future.result()
                    except Exception:  # noqa: BLE001
                        subtypes[key] = ""
        for item in plans:
            fields = item["fields"]
            sub = subtypes.get(item["key"], "")
            base_type = _as_text(fields.get("plan_type_name"))
            fields["plan_type_label"] = f"{base_type} / {sub}" if sub else base_type
            fields["course_id"] = course_id
            fields["class_id"] = clazz_id
            fields["course_key"] = f"{course_id}:{clazz_id}"
            fields["course_name"] = _as_text(course.get("title"))
            rows.append(item)
    return rows


@action("study_tasks")
def study_tasks(ctx) -> None:
    chaoxing = _prepare(ctx, need_tiku=False)
    courses = _select_courses(chaoxing.get_course_list(), _as_text(ctx.params.get("course_ids")))
    if not courses:
        with _EMIT_LOCK:
            ctx.log("没有可处理的课程", "warn")
        ctx.result = []
        return

    plan_types = {
        item.strip()
        for item in _as_text(ctx.params.get("plan_types"), "AI实践").split(",")
        if item.strip()
    }
    selected_keys = {
        item.strip()
        for item in _as_text(ctx.params.get("plan_keys")).split(",")
        if item.strip()
    }
    limit = _as_int(ctx.params.get("limit"), 1, 0)
    dry_run = _truthy(ctx.params.get("dry_run"), True)

    candidates: list[dict] = []
    for course in courses:
        course_id = str(course.get("courseId", ""))
        clazz_id = str(course.get("clazzId", ""))
        with _EMIT_LOCK:
            ctx.log(f"读取任务计划: {course.get('title', '')}")
        try:
            plans = task_engine.list_plans(course_id, clazz_id)
        except Exception as exc:  # noqa: BLE001
            with _EMIT_LOCK:
                ctx.log(f"读取任务计划失败: {course.get('title', '')}: {exc}", "warn")
            continue
        for item in plans:
            fields = item["fields"]
            explicit = item["key"] in selected_keys
            if fields.get("finished") == "true" and not explicit:
                continue
            if selected_keys and not explicit:
                continue
            if not selected_keys and plan_types and fields.get("plan_type_name") not in plan_types:
                continue
            fields["course_name"] = _as_text(course.get("title"))
            candidates.append(item)
            if limit > 0 and len(candidates) >= limit:
                break
        if limit > 0 and len(candidates) >= limit:
            break

    if not candidates:
        with _EMIT_LOCK:
            ctx.log("没有匹配的待办任务", "warn")
        ctx.result = []
        return

    session = task_engine.task_session()
    has_ai = bool(getattr(ctx, "has_ai", False))

    def ai_chat(messages, model=""):
        if not has_ai:
            raise RuntimeError("该任务需要 AI API 凭据，请先在 OmniTask 凭据页添加")
        return ctx.ai.chat(messages, model=model)

    total = len(candidates)
    rows: list[dict] = []
    with _EMIT_LOCK:
        ctx.step("tasks", "处理任务", "running")
    for index, item in enumerate(candidates, start=1):
        if ctx.canceled:
            raise CancelledError("任务已取消")
        fields = item["fields"]
        label = f"{fields.get('task_name', '')} / {fields.get('name', '')}"
        with _EMIT_LOCK:
            ctx.progress_of(index - 1, total, label, unit="个")
        try:
            study_url = task_engine.get_to_study_url(
                session,
                fields.get("encrypt_task_user_id", ""),
                fields.get("encrypt_plan_id", ""),
            )
            if not study_url:
                raise RuntimeError("未返回任务学习链接")
            if dry_run:
                response = session.get(study_url, timeout=30, allow_redirects=True)
                final_url = response.url
                kind = "未知"
                if "situationalDialogue" in final_url:
                    kind = "情景对话"
                elif "think-ladder" in final_url:
                    kind = "思维阶梯"
                elif "studebatetheme" in final_url or "stuaskAndQ" in final_url:
                    kind = "思辨擂台"
                elif "/ai-evaluate/v2/answer" in final_url:
                    kind = "AI实践作答页"
                rows.append({
                    "course": fields.get("course_name", ""),
                    "task": fields.get("task_name", ""),
                    "plan": fields.get("name", ""),
                    "type": fields.get("plan_type_name", ""),
                    "score": "",
                    "status": f"预览:{kind}",
                    "detail": final_url,
                })
                with _EMIT_LOCK:
                    ctx.log(f"预览任务: {label} -> {kind}")
            else:
                response = session.get(study_url, timeout=30, allow_redirects=True)
                final_url = response.url
                workdir = Path(os.getenv("OMNITASK_WORKDIR") or ".")
                ai_model = _as_text(ctx.params.get("ai_model"))
                if "think-ladder" in final_url:
                    outcome = ai_think_ladder.submit_think_ladder_practice(
                        session,
                        study_url,
                        chat=ai_chat,
                        model=ai_model,
                        workdir=workdir,
                    )
                elif "studebatetheme" in final_url or "stuaskAndQ" in final_url:
                    outcome = ai_debate.submit_debate_practice(
                        session,
                        study_url,
                        chat=ai_chat,
                        model=ai_model,
                        workdir=workdir,
                    )
                elif "situationalDialogue" in final_url:
                    outcome = ai_dialogue.submit_dialogue_practice(
                        session,
                        study_url,
                        chat=ai_chat,
                        model=ai_model,
                        turns=_as_int(ctx.params.get("dialogue_turns"), 3, 1, 12),
                        min_score=_as_float(ctx.params.get("min_score"), 60, 0, 100),
                        max_attempts=_as_int(ctx.params.get("max_attempts"), 3, 1, 10),
                        workdir=workdir,
                    )
                elif "/ai-evaluate/v2/answer" in final_url:
                    outcome = ai_practice.submit_practice(
                        session,
                        study_url,
                        workdir=workdir,
                        chat=ai_chat,
                        model=ai_model,
                    )
                else:
                    raise RuntimeError("当前版本不支持该 AI 实践作答页")
                score = outcome.get("score")
                min_score = _as_float(ctx.params.get("min_score"), 60, 0, 100)
                extra = f" turns={outcome.get('turns')}" if outcome.get("turns") is not None else ""
                if outcome.get("steps") is not None:
                    extra += f" steps={outcome.get('steps')}"
                if outcome.get("rounds") is not None:
                    extra += f" rounds={outcome.get('rounds')}"
                if outcome.get("attempts"):
                    extra += f" attempts={outcome.get('attempts')}"
                if outcome.get("scores"):
                    extra += " scores=" + ",".join(str(x) for x in outcome.get("scores") or [])
                rows.append({
                    "course": fields.get("course_name", ""),
                    "task": fields.get("task_name", ""),
                    "plan": fields.get("name", ""),
                    "type": fields.get("plan_type_name", ""),
                    "score": "" if score is None else str(score),
                    "status": "已提交:success" if score is None or score >= min_score else "已提交:warning",
                    "detail": f"record={outcome.get('record_uuid', '')} source={outcome.get('source', '')}{extra}",
                })
                with _EMIT_LOCK:
                    ctx.log(f"AI 实践已提交: {label}，得分 {score if score is not None else '未知'}")
        except Exception as exc:  # noqa: BLE001
            rows.append({
                "course": fields.get("course_name", ""),
                "task": fields.get("task_name", ""),
                "plan": fields.get("name", ""),
                "type": fields.get("plan_type_name", ""),
                "score": "",
                "status": "失败:error",
                "detail": str(exc),
            })
            with _EMIT_LOCK:
                ctx.log(f"任务处理失败: {label}: {exc}", "warn")
        with _EMIT_LOCK:
            ctx.progress_of(index, total, label, unit="个")
    with _EMIT_LOCK:
        ctx.step("tasks", "处理任务", "succeeded")
    ctx.result = rows


if __name__ == "__main__":
    serve()
