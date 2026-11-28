# OmniTask 接入说明

本仓库通过 `omnitask_entry.py` 接入 OmniTask，业务逻辑仍复用 `api/` 与 `main.py`。

## 入口

- manifest：`omnitask.json`
- stdio 入口：`omnitask_entry.py`
- 运行方式：平台 Host 以子进程启动，stdin 写入一条 JSON 请求，stdout 逐行输出事件。

## 动作

| action | 名称 | 说明 |
|---|---|---|
| `study` | 刷课 | 完成视频、音频、文档、阅读、章节检测、直播任务点 |
| `learning_count` | 增加学习次数 | 按章节轮询访问，增加章节学习次数 |

平台页的课程列表由 `@listing` 提供，列出来自 `get_course_list()`。进度按课程任务点完成数计算，已完成章节数单独统计。

## 凭据

添加凭据时先选择登录方式：

| key | 说明 |
|---|---|
| `auth_method` | 登录方式，账号密码或 Cookie，二选一 |
| `username` / `password` | 账号密码登录 |
| `cookie` | Cookie 登录 |
| `tiku_token` | 言溪 / LIKE 题库 Token，位于高级 |
| `tiku_api_key` | AI / 硅基流动 API Key，位于高级 |
| `go_authorization` | GO题可选 Token，位于高级 |

账号密码和 Cookie 只需填写一组。题库与 API 配置在「高级」里。

## 主要参数

`study`：

- `course_ids` 课程，留空为全部，支持 `课程ID` 或 `课程ID:班级ID`
- `speed` 倍速，1 到 2
- `jobs` 并发章节数
- `notopen_action` 未开放章节处理，`retry` 或 `continue`
- `work_redo_enabled` 章节检测答错后重做
- `tiku_provider` 题库，可多个用逗号分隔
- `tiku_submit` 是否提交答案
- `limit` 最多处理章节数，0 为不限

`learning_count`：

- `course_ids` 课程
- `target_count` 每门课程目标次数，每次访问约停留 30 秒

## 安全与工作区

- 平台模式不生成 `config.ini`。
- 登录 Cookie 只保存在内存，不写 `cookies.txt`。
- 不启用 `TikuManual`，因为它需要终端交互。
- loguru 不再写 `chaoxing.log`，日志转发到平台任务事件。
- 任务工作区由 Host 管理，成功后自动清理。

## 本地校验

在脚本目录执行：

```bash
python -m omnitask_sdk.cli check
```

需要完整依赖时安装 `requirements.txt`；自动验证码识别是可选依赖，见 `requirements-captcha.txt`。
