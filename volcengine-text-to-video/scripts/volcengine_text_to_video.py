#!/usr/bin/env python3
"""Create, monitor, resume, and download text-only Volcengine Ark videos."""

from __future__ import annotations

import argparse
import datetime as dt
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import time
from typing import Any
import urllib.error
import urllib.request


BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
DEFAULT_MODEL = "doubao-seedance-2-5-260628"
SKILL_ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = SKILL_ROOT / ".env"
ENV_EXAMPLE_PATH = SKILL_ROOT / ".env.example"
API_KEY_URL = "https://console.volcengine.com/ark/region:cn-beijing/apiKey"
MODEL_SERVICE_URL = (
    "https://console.volcengine.com/ark/region:cn-beijing/"
    "openManagement?LLM=%7B%7D&OpenTokenDrawer=false"
)
USER_AGENT = "volcengine-text-to-video/1.0"

RATIOS = ("16:9", "4:3", "1:1", "3:4", "9:16", "21:9", "adaptive")
RESOLUTIONS = ("480p", "720p", "1080p", "4k")
TERMINAL_FAILURE_STATES = {"failed", "cancelled", "expired"}

MODEL_ALIASES = {
    "seedance-2.5": "doubao-seedance-2-5-260628",
    "seedance-2.0": "doubao-seedance-2-0-260128",
    "seedance-2.0-fast": "doubao-seedance-2-0-fast-260128",
    "seedance-2.0-mini": "doubao-seedance-2-0-mini-260615",
}

PROFILE_RULES = {
    "seedance-2.5": {
        "model": "doubao-seedance-2-5-260628",
        "duration_min": 4,
        "duration_max": 30,
        "resolutions": ("480p", "720p", "1080p"),
    },
    "seedance-2.0": {
        "model": "doubao-seedance-2-0-260128",
        "duration_min": 4,
        "duration_max": 15,
        "resolutions": ("480p", "720p", "1080p", "4k"),
    },
    "seedance-2.0-fast": {
        "model": "doubao-seedance-2-0-fast-260128",
        "duration_min": 4,
        "duration_max": 15,
        "resolutions": ("480p", "720p"),
    },
    "seedance-2.0-mini": {
        "model": "doubao-seedance-2-0-mini-260615",
        "duration_min": 4,
        "duration_max": 15,
        "resolutions": ("480p", "720p"),
    },
}

MODEL_TO_PROFILE = {
    rule["model"]: profile for profile, rule in PROFILE_RULES.items()
}


class SkillError(Exception):
    """A safe, structured error intended for the calling Agent."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        next_steps: list[str] | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.next_steps = next_steps or []
        self.details = details or {}

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "code": self.code,
            "message": self.message,
        }
        if self.next_steps:
            payload["next_steps"] = self.next_steps
        if self.details:
            payload["details"] = self.details
        return payload


@dataclass(frozen=True)
class RuntimeConfig:
    api_key: str
    model: str
    profile: str
    model_source: str
    profile_source: str


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def emit(payload: dict[str, Any], *, stream=None) -> None:
    if stream is None:
        stream = sys.stdout
    print(json.dumps(payload, ensure_ascii=False, indent=2), file=stream)


def emit_event(event: str, **fields: Any) -> None:
    print(
        json.dumps({"event": event, **fields}, ensure_ascii=False),
        file=sys.stderr,
        flush=True,
    )


def parse_env_file(path: Path | None = None) -> dict[str, str]:
    path = path or ENV_PATH
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for line_number, raw_line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise SkillError(
                "CONFIG_INVALID",
                f"{path} 第 {line_number} 行不是 KEY=VALUE 格式。",
                next_steps=[f"修正本地配置文件：{path}"],
            )
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if (
            len(value) >= 2
            and value[0] == value[-1]
            and value[0] in {"'", '"'}
        ):
            value = value[1:-1]
        values[key] = value
    return values


def is_missing_key(value: str) -> bool:
    normalized = value.strip().lower()
    return not normalized or normalized in {
        "your_api_key",
        "replace_me",
        "<ark_api_key>",
        "ark_api_key",
    }


def normalize_profile(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    aliases = {
        "2.5": "seedance-2.5",
        "2.0": "seedance-2.0",
        "2.0-fast": "seedance-2.0-fast",
        "2.0-mini": "seedance-2.0-mini",
    }
    normalized = aliases.get(normalized, normalized)
    if normalized not in PROFILE_RULES:
        raise SkillError(
            "MODEL_PROFILE_INVALID",
            f"不支持的模型能力档案：{value}",
            next_steps=[
                "使用 models 命令查看可选档案。",
                "可选值：seedance-2.5、seedance-2.0、seedance-2.0-fast、seedance-2.0-mini。",
            ],
        )
    return normalized


def infer_profile(model: str) -> str | None:
    if model in MODEL_TO_PROFILE:
        return MODEL_TO_PROFILE[model]
    lowered = model.lower()
    if "seedance-2-0-fast" in lowered:
        return "seedance-2.0-fast"
    if "seedance-2-0-mini" in lowered:
        return "seedance-2.0-mini"
    if "seedance-2-5" in lowered:
        return "seedance-2.5"
    if "seedance-2-0" in lowered:
        return "seedance-2.0"
    return None


def resolve_runtime(
    *,
    model_override: str | None = None,
    profile_override: str | None = None,
    require_key: bool = True,
) -> RuntimeConfig:
    local_config = parse_env_file()

    if model_override:
        raw_model = model_override.strip()
        model_source = "command_line"
        configured_profile = profile_override
        profile_source = "command_line" if profile_override else "inferred"
    elif local_config.get("ARK_VIDEO_MODEL", "").strip():
        raw_model = local_config["ARK_VIDEO_MODEL"].strip()
        model_source = "skill_env"
        configured_profile = (
            profile_override or local_config.get("ARK_VIDEO_MODEL_PROFILE")
        )
        profile_source = (
            "command_line"
            if profile_override
            else "skill_env"
            if local_config.get("ARK_VIDEO_MODEL_PROFILE")
            else "inferred"
        )
    else:
        raw_model = DEFAULT_MODEL
        model_source = "built_in_default"
        configured_profile = profile_override
        profile_source = "command_line" if profile_override else "inferred"

    model = MODEL_ALIASES.get(raw_model.lower(), raw_model)
    inferred_profile = infer_profile(model)
    explicit_profile = normalize_profile(configured_profile)

    if inferred_profile and explicit_profile and inferred_profile != explicit_profile:
        raise SkillError(
            "MODEL_PROFILE_CONFLICT",
            "配置的模型与模型能力档案不一致。",
            details={"model": model, "inferred_profile": inferred_profile},
            next_steps=["修正 ARK_VIDEO_MODEL_PROFILE，或删除该行让脚本自动识别。"],
        )

    profile = inferred_profile or explicit_profile
    if profile is None:
        source_hint = (
            "--model-profile"
            if model_source == "command_line"
            else "ARK_VIDEO_MODEL_PROFILE"
        )
        raise SkillError(
            "MODEL_PROFILE_MISSING",
            f"无法判断模型 {model} 的时长和分辨率限制。",
            details={"model": model},
            next_steps=[
                f"为该 Model ID 或 Endpoint ID 配置 {source_hint}。",
                "使用 models 命令查看可选档案。",
            ],
        )

    api_key = local_config.get("ARK_API_KEY", "").strip()
    if require_key and is_missing_key(api_key):
        raise SkillError(
            "AUTH_MISSING",
            "Skill 本地 .env 中尚未配置 ARK_API_KEY。",
            details={"env_path": str(ENV_PATH), "credential_source": "skill_env"},
            next_steps=[
                f"运行：python3 {Path(__file__).resolve()} init-config",
                f"在本地编辑 {ENV_PATH}，不要把 Key 发到对话中。",
                f"获取 Key：{API_KEY_URL}",
                "完成后回复“已配置并继续”。",
            ],
        )

    return RuntimeConfig(
        api_key=api_key,
        model=model,
        profile=profile,
        model_source=model_source,
        profile_source=profile_source,
    )


def load_api_key() -> str:
    local_config = parse_env_file()
    api_key = local_config.get("ARK_API_KEY", "").strip()
    if is_missing_key(api_key):
        raise SkillError(
            "AUTH_MISSING",
            "恢复任务前需要在 Skill 本地 .env 中配置 ARK_API_KEY。",
            details={"env_path": str(ENV_PATH), "credential_source": "skill_env"},
            next_steps=[
                f"在本地编辑 {ENV_PATH}，不要把 Key 发到对话中。",
                f"获取 Key：{API_KEY_URL}",
                "完成后回复“已配置并继续”。",
            ],
        )
    return api_key


def redact_text(value: str, api_key: str = "") -> str:
    cleaned = value
    if api_key:
        cleaned = cleaned.replace(api_key, "[REDACTED]")
    cleaned = re.sub(
        r"(?i)(authorization\s*:\s*bearer\s+)[^\s\"']+",
        r"\1[REDACTED]",
        cleaned,
    )
    cleaned = re.sub(
        r"(?i)([?&](?:key|api_key|ark_api_key)=)[^&\s]+",
        r"\1[REDACTED]",
        cleaned,
    )
    return cleaned[:1000]


def provider_error_fields(
    body: bytes, headers: Any, api_key: str
) -> tuple[str, str, str | None]:
    provider_code = ""
    provider_message = ""
    request_id: str | None = None
    try:
        parsed = json.loads(body.decode("utf-8")) if body else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        parsed = {}

    if isinstance(parsed, dict):
        error = parsed.get("error")
        if isinstance(error, dict):
            provider_code = str(error.get("code") or "")
            provider_message = str(error.get("message") or "")
        provider_code = provider_code or str(parsed.get("code") or "")
        provider_message = provider_message or str(
            parsed.get("message") or parsed.get("error_message") or ""
        )
        request_id = (
            str(parsed.get("request_id"))
            if parsed.get("request_id") is not None
            else None
        )

    if not request_id and headers is not None:
        request_id = headers.get("x-request-id") or headers.get("x-tt-logid")

    return (
        redact_text(provider_code, api_key),
        redact_text(provider_message, api_key),
        request_id,
    )


def translate_provider_error(
    *,
    http_status: int,
    provider_code: str,
    provider_message: str,
    request_id: str | None,
) -> SkillError:
    marker = f"{provider_code} {provider_message}".lower()
    details: dict[str, Any] = {"http_status": http_status}
    if provider_code:
        details["provider_code"] = provider_code
    if request_id:
        details["request_id"] = request_id

    if http_status == 401 or "unauth" in marker or "invalid api key" in marker:
        return SkillError(
            "AUTH_INVALID",
            "火山方舟拒绝了 Skill 本地 .env 中的 API Key。",
            details=details,
            next_steps=[
                f"在 {API_KEY_URL} 检查或重新创建 Key。",
                f"只在本地更新 {ENV_PATH}；不要把 Key 发到对话中。",
            ],
        )
    if (
        http_status == 402
        or "insufficient" in marker
        or "balance" in marker
        or "billing" in marker
    ):
        return SkillError(
            "BILLING_REQUIRED",
            "当前火山方舟账号的余额、资源包或计费状态无法完成生成。",
            details=details,
            next_steps=["检查方舟账户余额、资源包和模型开通状态后再提交。"],
        )
    if "sensitive" in marker or "risk" in marker or "content" in marker and "block" in marker:
        return SkillError(
            "CONTENT_BLOCKED",
            "提示词或生成结果未通过火山方舟内容安全检查。",
            details=details,
            next_steps=["调整提示词中的敏感内容后，由用户重新确认再创建新任务。"],
        )
    if http_status == 429 or "quotaexceeded" in marker or "rate" in marker:
        return SkillError(
            "QUOTA_EXCEEDED",
            "火山方舟当前排队任务数、并发或调用频率超过配额。",
            details=details,
            next_steps=["稍后重试；不要立即并发提交相同任务。"],
        )
    if http_status == 403 or "permission" in marker or "accessdenied" in marker:
        return SkillError(
            "MODEL_ACCESS_DENIED",
            "当前账号或 API Key 没有使用所选模型的权限。",
            details=details,
            next_steps=[
                f"在模型开通管理中检查所选模型：{MODEL_SERVICE_URL}",
                "确认 Key 与开通模型属于同一方舟账号。",
            ],
        )
    if http_status == 404 or "notfound" in marker or "not found" in marker:
        return SkillError(
            "MODEL_OR_TASK_NOT_FOUND",
            "所选模型、Endpoint 或任务不存在，或者已超过保留期限。",
            details=details,
            next_steps=["检查实际 Model ID、Endpoint ID 或任务 ID。"],
        )
    if http_status == 400 or "invalidparameter" in marker or "invalid parameter" in marker:
        return SkillError(
            "INVALID_REQUEST",
            "火山方舟拒绝了当前模型参数组合。",
            details=details,
            next_steps=["依据所选模型检查时长、分辨率、画幅和模型开通状态。"],
        )
    return SkillError(
        "PROVIDER_ERROR",
        "火山方舟返回了未分类错误。",
        details=details,
        next_steps=["保留 Request ID，并根据方舟控制台或官方错误码继续排查。"],
    )


class ArkClient:
    def __init__(
        self,
        api_key: str,
        *,
        timeout: float = 60.0,
        base_url: str | None = None,
    ) -> None:
        self.api_key = api_key
        self.timeout = timeout
        self.base_url = (base_url or BASE_URL).rstrip("/")

    def _json_request(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        body = (
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if payload is not None
            else None
        )
        request = urllib.request.Request(
            url,
            data=body,
            method=method,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                response_body = response.read()
        except urllib.error.HTTPError as exc:
            error_body = exc.read()
            provider_code, provider_message, request_id = provider_error_fields(
                error_body, exc.headers, self.api_key
            )
            raise translate_provider_error(
                http_status=exc.code,
                provider_code=provider_code,
                provider_message=provider_message,
                request_id=request_id,
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            safe_message = redact_text(str(exc), self.api_key)
            if method == "POST":
                raise SkillError(
                    "SUBMISSION_UNCERTAIN",
                    "创建请求在收到任务 ID 前发生网络错误；请求可能已经到达火山方舟。",
                    details={"transport_error": safe_message},
                    next_steps=[
                        "不要自动重新提交，以免产生重复任务和费用。",
                        "先在方舟任务列表中核对最近任务；找到任务 ID 后使用 resume --task-id。",
                    ],
                ) from exc
            raise SkillError(
                "NETWORK_ERROR",
                "查询火山方舟任务时发生网络错误。",
                details={"transport_error": safe_message},
                next_steps=["网络恢复后使用 resume 继续查询原任务。"],
            ) from exc

        try:
            parsed = json.loads(response_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            code = "SUBMISSION_UNCERTAIN" if method == "POST" else "PROVIDER_RESPONSE_INVALID"
            raise SkillError(
                code,
                "火山方舟返回了无法解析的响应。",
                next_steps=(
                    [
                        "不要自动重新提交；先在方舟任务列表检查是否已经创建任务。",
                    ]
                    if method == "POST"
                    else ["稍后使用 resume 重新查询原任务。"]
                ),
            ) from exc
        if not isinstance(parsed, dict):
            raise SkillError(
                "PROVIDER_RESPONSE_INVALID",
                "火山方舟返回的 JSON 不是对象。",
            )
        return parsed

    def create_task(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._json_request(
            "POST", "/contents/generations/tasks", payload=payload
        )

    def get_task(self, task_id: str) -> dict[str, Any]:
        return self._json_request(
            "GET", f"/contents/generations/tasks/{task_id}"
        )

    def download(self, url: str, target: Path) -> None:
        temporary = target.with_name(f".{target.name}.part")
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                with temporary.open("wb") as output:
                    shutil.copyfileobj(response, output)
            if temporary.stat().st_size == 0:
                raise OSError("downloaded file is empty")
            os.replace(temporary, target)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
            if temporary.exists():
                temporary.unlink()
            raise SkillError(
                "DOWNLOAD_FAILED",
                "任务已经成功，但视频下载失败。",
                details={"download_error": redact_text(str(exc), self.api_key)},
                next_steps=["在下载链接失效前使用 resume 重新查询并下载原任务。"],
            ) from exc


def validate_generation(
    *,
    runtime: RuntimeConfig,
    duration: int,
    resolution: str,
    ratio: str,
) -> None:
    rules = PROFILE_RULES[runtime.profile]
    if duration != -1 and not (
        rules["duration_min"] <= duration <= rules["duration_max"]
    ):
        raise SkillError(
            "DURATION_NOT_SUPPORTED",
            (
                f"{runtime.profile} 仅支持 {rules['duration_min']}–"
                f"{rules['duration_max']} 秒，或显式使用 -1。"
            ),
            details={
                "model": runtime.model,
                "requested_duration": duration,
                "allowed_duration": [
                    rules["duration_min"],
                    rules["duration_max"],
                    -1,
                ],
            },
            next_steps=["修改时长；脚本不会自动裁剪，也不会切换模型。"],
        )
    if resolution not in rules["resolutions"]:
        raise SkillError(
            "RESOLUTION_NOT_SUPPORTED",
            f"{runtime.profile} 不支持 {resolution}。",
            details={
                "model": runtime.model,
                "requested_resolution": resolution,
                "allowed_resolutions": list(rules["resolutions"]),
            },
            next_steps=["修改分辨率；脚本不会自动降级，也不会切换模型。"],
        )
    if ratio not in RATIOS:
        raise SkillError(
            "RATIO_NOT_SUPPORTED",
            f"不支持的画幅：{ratio}",
            details={"allowed_ratios": list(RATIOS)},
        )


def prompt_warnings(prompt: str, duration: int) -> list[str]:
    warnings: list[str] = []
    chinese_characters = len(re.findall(r"[\u3400-\u9fff]", prompt))
    english_words = len(re.findall(r"\b[A-Za-z][A-Za-z'-]*\b", prompt))
    if chinese_characters > 500:
        warnings.append("中文提示词超过约 500 字，模型可能忽略部分细节。")
    if english_words > 1000:
        warnings.append("英文提示词超过约 1000 词，模型可能忽略部分细节。")
    if duration == -1:
        warnings.append("智能时长已开启；实际视频长度和费用将在生成后确定。")
    return warnings


def slugify(value: str) -> str:
    normalized = value.strip().lower()
    normalized = re.sub(r"[^a-z0-9\u3400-\u9fff]+", "-", normalized)
    normalized = re.sub(r"-+", "-", normalized).strip("-")
    return normalized[:60] or "volcengine-video"


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def read_json_file(path: Path) -> dict[str, Any]:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SkillError(
            "RECORD_NOT_FOUND",
            f"找不到任务记录：{path}",
        ) from exc
    except json.JSONDecodeError as exc:
        raise SkillError(
            "RECORD_INVALID",
            f"任务记录不是有效 JSON：{path}",
        ) from exc
    if not isinstance(parsed, dict):
        raise SkillError("RECORD_INVALID", f"任务记录格式错误：{path}")
    return parsed


def update_record(
    record: dict[str, Any],
    record_path: Path,
    **changes: Any,
) -> None:
    record.update(changes)
    record["updated_at"] = utc_now()
    atomic_write_json(record_path, record)


def safe_task_fields(result: dict[str, Any]) -> dict[str, Any]:
    allowed = (
        "model",
        "status",
        "created_at",
        "updated_at",
        "seed",
        "resolution",
        "ratio",
        "duration",
        "frames",
        "framespersecond",
        "generate_audio",
        "watermark",
        "usage",
    )
    return {key: result[key] for key in allowed if key in result}


def task_error(result: dict[str, Any], task_id: str) -> SkillError:
    error = result.get("error")
    provider_code = ""
    provider_message = ""
    if isinstance(error, dict):
        provider_code = str(error.get("code") or "")
        provider_message = str(error.get("message") or "")
    marker = f"{provider_code} {provider_message}".lower()
    details: dict[str, Any] = {"task_id": task_id}
    if provider_code:
        details["provider_code"] = redact_text(provider_code)
    if "sensitive" in marker or "risk" in marker:
        return SkillError(
            "CONTENT_BLOCKED",
            "火山方舟在生成过程中拦截了提示词或输出视频。",
            details=details,
            next_steps=["调整提示词后，由用户重新确认再创建新任务。"],
        )
    return SkillError(
        "PROVIDER_TASK_FAILED",
        f"火山方舟任务结束，状态为 {result.get('status') or 'failed'}。",
        details=details,
        next_steps=["保留任务 ID，并在方舟控制台查看该任务的错误详情。"],
    )


def wait_for_task(
    client: ArkClient,
    *,
    task_id: str,
    record: dict[str, Any],
    record_path: Path,
    poll_interval: float,
    timeout: float,
) -> dict[str, Any]:
    started = time.monotonic()
    while True:
        result = client.get_task(task_id)
        status_value = str(result.get("status") or "unknown").lower()
        update_record(
            record,
            record_path,
            status=status_value,
            provider=safe_task_fields(result),
        )
        emit_event("task_status", task_id=task_id, status=status_value)

        if status_value == "succeeded":
            return result
        if status_value in TERMINAL_FAILURE_STATES:
            failure = task_error(result, task_id)
            update_record(
                record,
                record_path,
                status=status_value,
                error={
                    "code": failure.code,
                    "message": failure.message,
                    "provider_code": failure.details.get("provider_code"),
                },
            )
            raise failure
        if time.monotonic() - started >= timeout:
            update_record(record, record_path, status="local_timeout")
            raise SkillError(
                "LOCAL_TIMEOUT",
                "本地等待已超时，但云端任务可能仍在运行。",
                details={"task_id": task_id, "record_path": str(record_path)},
                next_steps=[
                    (
                        f"运行：python3 {Path(__file__).resolve()} resume "
                        f"--record {record_path}"
                    ),
                    "不要重新创建同一视频任务。",
                ],
            )
        time.sleep(poll_interval)


def download_succeeded_task(
    client: ArkClient,
    *,
    result: dict[str, Any],
    task_id: str,
    record: dict[str, Any],
    record_path: Path,
    video_path: Path,
) -> None:
    content = result.get("content")
    video_url = content.get("video_url") if isinstance(content, dict) else None
    if not isinstance(video_url, str) or not video_url:
        update_record(record, record_path, status="download_failed")
        raise SkillError(
            "VIDEO_URL_MISSING",
            "任务成功，但响应中没有 content.video_url。",
            details={"task_id": task_id, "record_path": str(record_path)},
            next_steps=["稍后使用 resume 重新查询原任务。"],
        )

    update_record(record, record_path, status="downloading")
    try:
        client.download(video_url, video_path)
    except SkillError as exc:
        exc.details.setdefault("task_id", task_id)
        exc.details.setdefault("record_path", str(record_path))
        update_record(
            record,
            record_path,
            status="download_failed",
            error={"code": exc.code, "message": exc.message},
        )
        raise

    update_record(
        record,
        record_path,
        status="succeeded",
        output={
            "video_path": str(video_path),
            "bytes": video_path.stat().st_size,
        },
        provider=safe_task_fields(result),
        error=None,
    )


def read_prompt(args: argparse.Namespace) -> str:
    if args.prompt_file:
        prompt_path = Path(args.prompt_file).expanduser().resolve()
        try:
            prompt = prompt_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SkillError(
                "PROMPT_FILE_ERROR",
                f"无法读取提示词文件：{prompt_path}",
                details={"error": str(exc)},
            ) from exc
    else:
        prompt = args.prompt
    prompt = (prompt or "").strip()
    if not prompt:
        raise SkillError("PROMPT_MISSING", "文生视频需要非空提示词。")
    return prompt


def create_job_paths(
    output_dir: Path,
    *,
    name: str | None,
    prompt: str,
) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    label = slugify(name or prompt[:40])
    base = f"{stamp}-{label}"
    return (
        output_dir / f"{base}.volcengine-video.json",
        output_dir / f"{base}.mp4",
    )


def run_init_config(_args: argparse.Namespace) -> int:
    if ENV_PATH.exists():
        mode = stat.S_IMODE(ENV_PATH.stat().st_mode)
        emit(
            {
                "ok": True,
                "created": False,
                "env_path": str(ENV_PATH),
                "mode": oct(mode),
                "message": "本地 .env 已存在，未覆盖。",
            }
        )
        return 0

    template = (
        ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
        if ENV_EXAMPLE_PATH.exists()
        else (
            f"ARK_API_KEY=\n"
            f"ARK_VIDEO_MODEL={DEFAULT_MODEL}\n"
            f"# ARK_VIDEO_MODEL_PROFILE=seedance-2.5\n"
        )
    )
    descriptor = os.open(
        ENV_PATH,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o600,
    )
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(template)
    emit(
        {
            "ok": True,
            "created": True,
            "env_path": str(ENV_PATH),
            "mode": "0o600",
            "api_key_url": API_KEY_URL,
            "message": "已创建本地配置。请在本地填写 ARK_API_KEY，不要发到对话中。",
        }
    )
    return 0


def run_doctor(args: argparse.Namespace) -> int:
    runtime = resolve_runtime(
        model_override=args.model,
        profile_override=args.model_profile,
        require_key=True,
    )
    mode = stat.S_IMODE(ENV_PATH.stat().st_mode)
    warnings: list[str] = []
    if mode & 0o077:
        warnings.append(
            f"{ENV_PATH} 当前权限为 {oct(mode)}；建议执行 chmod 600。"
        )
    emit(
        {
            "ok": True,
            "credential_source": "skill_env",
            "env_path": str(ENV_PATH),
            "env_mode": oct(mode),
            "model": runtime.model,
            "model_profile": runtime.profile,
            "model_source": runtime.model_source,
            "profile_source": runtime.profile_source,
            "rules": PROFILE_RULES[runtime.profile],
            "warnings": warnings,
            "message": "本地凭据和模型配置可用；权限、余额与模型开通状态将在生成时验证。",
        }
    )
    return 0


def run_models(_args: argparse.Namespace) -> int:
    models = []
    for profile, rules in PROFILE_RULES.items():
        models.append(
            {
                "profile": profile,
                "model": rules["model"],
                "duration": {
                    "min": rules["duration_min"],
                    "max": rules["duration_max"],
                    "smart": -1,
                },
                "resolutions": list(rules["resolutions"]),
                "default": rules["model"] == DEFAULT_MODEL,
            }
        )
    emit(
        {
            "ok": True,
            "models": models,
            "ratios": list(RATIOS),
            "default_duration": 5,
            "note": "Endpoint ID 需要同时声明对应的模型能力档案。",
        }
    )
    return 0


def run_generate(args: argparse.Namespace) -> int:
    runtime = resolve_runtime(
        model_override=args.model,
        profile_override=args.model_profile,
        require_key=True,
    )
    validate_generation(
        runtime=runtime,
        duration=args.duration,
        resolution=args.resolution,
        ratio=args.ratio,
    )
    prompt = read_prompt(args)
    warnings = prompt_warnings(prompt, args.duration)
    output_dir = Path(args.output_dir).expanduser().resolve()
    record_path, video_path = create_job_paths(
        output_dir, name=args.name, prompt=prompt
    )
    request_payload = {
        "model": runtime.model,
        "content": [{"type": "text", "text": prompt}],
        "resolution": args.resolution,
        "ratio": args.ratio,
        "duration": args.duration,
        "generate_audio": args.generate_audio,
        "watermark": args.watermark,
    }
    record: dict[str, Any] = {
        "schema_version": 1,
        "provider_name": "volcengine-ark",
        "task_id": None,
        "status": "submitting",
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "request": {
            "model": runtime.model,
            "model_profile": runtime.profile,
            "prompt": prompt,
            "resolution": args.resolution,
            "ratio": args.ratio,
            "duration": args.duration,
            "generate_audio": args.generate_audio,
            "watermark": args.watermark,
        },
        "output": {"video_path": str(video_path)},
        "warnings": warnings,
        "error": None,
    }
    atomic_write_json(record_path, record)

    client = ArkClient(runtime.api_key, timeout=args.request_timeout)
    try:
        create_result = client.create_task(request_payload)
    except SkillError as exc:
        exc.details.setdefault("record_path", str(record_path))
        update_record(
            record,
            record_path,
            status=(
                "submission_uncertain"
                if exc.code == "SUBMISSION_UNCERTAIN"
                else "submission_failed"
            ),
            error={"code": exc.code, "message": exc.message},
        )
        raise

    task_id = create_result.get("id")
    if not isinstance(task_id, str) or not task_id:
        update_record(record, record_path, status="submission_uncertain")
        raise SkillError(
            "SUBMISSION_UNCERTAIN",
            "火山方舟接受了创建请求，但响应中没有任务 ID。",
            details={"record_path": str(record_path)},
            next_steps=[
                "不要自动重新提交；先在方舟任务列表中核对最近任务。",
            ],
        )

    update_record(record, record_path, task_id=task_id, status="queued")
    emit_event("task_created", task_id=task_id, record_path=str(record_path))

    result = wait_for_task(
        client,
        task_id=task_id,
        record=record,
        record_path=record_path,
        poll_interval=args.poll_interval,
        timeout=args.timeout,
    )
    download_succeeded_task(
        client,
        result=result,
        task_id=task_id,
        record=record,
        record_path=record_path,
        video_path=video_path,
    )
    emit(
        {
            "ok": True,
            "task_id": task_id,
            "model": result.get("model") or runtime.model,
            "video_path": str(video_path),
            "record_path": str(record_path),
            "warnings": warnings,
        }
    )
    return 0


def run_resume(args: argparse.Namespace) -> int:
    api_key = load_api_key()
    client = ArkClient(api_key, timeout=args.request_timeout)

    if args.record:
        record_path = Path(args.record).expanduser().resolve()
        record = read_json_file(record_path)
        task_id = record.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise SkillError(
                "TASK_ID_MISSING",
                "任务记录中没有 task_id，无法直接恢复。",
                details={"record_path": str(record_path)},
                next_steps=[
                    "如果创建请求曾经不确定，请先在方舟任务列表找到任务 ID。",
                    "找到后使用 resume --task-id TASK_ID。",
                ],
            )
        output = record.get("output")
        existing_path = (
            output.get("video_path") if isinstance(output, dict) else None
        )
        if isinstance(existing_path, str) and existing_path:
            video_path = Path(existing_path).expanduser().resolve()
        else:
            video_path = record_path.with_suffix(".mp4")
    else:
        task_id = args.task_id
        output_dir = Path(args.output_dir).expanduser().resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        label = slugify(args.name or task_id)
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        record_path = output_dir / f"{stamp}-{label}.volcengine-video.json"
        video_path = output_dir / f"{stamp}-{label}.mp4"
        record = {
            "schema_version": 1,
            "provider_name": "volcengine-ark",
            "task_id": task_id,
            "status": "resuming",
            "created_at": utc_now(),
            "updated_at": utc_now(),
            "request": None,
            "output": {"video_path": str(video_path)},
            "error": None,
        }
        atomic_write_json(record_path, record)

    if video_path.exists() and video_path.stat().st_size > 0:
        update_record(record, record_path, status="succeeded")
        emit(
            {
                "ok": True,
                "task_id": task_id,
                "video_path": str(video_path),
                "record_path": str(record_path),
                "message": "本地视频已存在，无需重新下载。",
            }
        )
        return 0

    result = wait_for_task(
        client,
        task_id=task_id,
        record=record,
        record_path=record_path,
        poll_interval=args.poll_interval,
        timeout=args.timeout,
    )
    download_succeeded_task(
        client,
        result=result,
        task_id=task_id,
        record=record,
        record_path=record_path,
        video_path=video_path,
    )
    emit(
        {
            "ok": True,
            "task_id": task_id,
            "model": result.get("model"),
            "video_path": str(video_path),
            "record_path": str(record_path),
        }
    )
    return 0


def positive_float(value: str) -> float:
    parsed = float(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate text-only videos through Volcengine Ark."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_config = subparsers.add_parser(
        "init-config", help="Create a private local .env without overwriting."
    )
    init_config.set_defaults(handler=run_init_config)

    doctor = subparsers.add_parser(
        "doctor", help="Check local key and effective model configuration."
    )
    doctor.add_argument("--model")
    doctor.add_argument("--model-profile", choices=tuple(PROFILE_RULES))
    doctor.set_defaults(handler=run_doctor)

    models = subparsers.add_parser(
        "models", help="List built-in models and their parameter limits."
    )
    models.set_defaults(handler=run_models)

    generate = subparsers.add_parser(
        "generate", help="Create, poll, and download one text-only video."
    )
    prompt_group = generate.add_mutually_exclusive_group(required=True)
    prompt_group.add_argument("--prompt")
    prompt_group.add_argument("--prompt-file")
    generate.add_argument("--model")
    generate.add_argument("--model-profile", choices=tuple(PROFILE_RULES))
    generate.add_argument("--duration", type=int, default=5)
    generate.add_argument("--ratio", choices=RATIOS, default="16:9")
    generate.add_argument("--resolution", choices=RESOLUTIONS, default="720p")
    generate.add_argument(
        "--audio", dest="generate_audio", action="store_true", default=True
    )
    generate.add_argument(
        "--no-audio", dest="generate_audio", action="store_false"
    )
    generate.add_argument(
        "--watermark", dest="watermark", action="store_true", default=False
    )
    generate.add_argument(
        "--no-watermark", dest="watermark", action="store_false"
    )
    generate.add_argument("--output-dir", default=".")
    generate.add_argument("--name")
    generate.add_argument("--poll-interval", type=positive_float, default=10.0)
    generate.add_argument("--timeout", type=positive_float, default=1800.0)
    generate.add_argument("--request-timeout", type=positive_float, default=60.0)
    generate.set_defaults(handler=run_generate)

    resume = subparsers.add_parser(
        "resume", help="Query and download an existing task without resubmitting."
    )
    resume_source = resume.add_mutually_exclusive_group(required=True)
    resume_source.add_argument("--record")
    resume_source.add_argument("--task-id")
    resume.add_argument("--output-dir", default=".")
    resume.add_argument("--name")
    resume.add_argument("--poll-interval", type=positive_float, default=10.0)
    resume.add_argument("--timeout", type=positive_float, default=1800.0)
    resume.add_argument("--request-timeout", type=positive_float, default=60.0)
    resume.set_defaults(handler=run_resume)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except SkillError as exc:
        emit(exc.as_dict(), stream=sys.stderr)
        return 2
    except KeyboardInterrupt:
        emit(
            {
                "ok": False,
                "code": "INTERRUPTED",
                "message": "本地操作已中断。若已有任务 ID，请使用 resume；不要盲目重提。",
            },
            stream=sys.stderr,
        )
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
