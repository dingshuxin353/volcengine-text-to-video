#!/usr/bin/env python3
"""Create, monitor, resume, and download Volcengine Ark videos."""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime as dt
from dataclasses import dataclass
import hashlib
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
USER_AGENT = "volcengine-text-to-video/1.1"

RATIOS = ("16:9", "4:3", "1:1", "3:4", "9:16", "21:9", "adaptive")
RESOLUTIONS = ("480p", "720p", "1080p", "4k")
MODES = ("text", "first-frame", "first-last-frame", "reference")
TERMINAL_FAILURE_STATES = {"failed", "cancelled", "expired"}
MAX_IMAGE_BYTES = 30 * 1024 * 1024
MAX_REQUEST_BYTES = 64 * 1024 * 1024
MAX_BATCH_CONCURRENCY = 8

IMAGE_MIME_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".gif": "image/gif",
    ".heic": "image/heic",
    ".heif": "image/heif",
}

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
        "reference_image_max": 30,
    },
    "seedance-2.0": {
        "model": "doubao-seedance-2-0-260128",
        "duration_min": 4,
        "duration_max": 15,
        "resolutions": ("480p", "720p", "1080p", "4k"),
        "reference_image_max": 9,
    },
    "seedance-2.0-fast": {
        "model": "doubao-seedance-2-0-fast-260128",
        "duration_min": 4,
        "duration_max": 15,
        "resolutions": ("480p", "720p"),
        "reference_image_max": 9,
    },
    "seedance-2.0-mini": {
        "model": "doubao-seedance-2-0-mini-260615",
        "duration_min": 4,
        "duration_max": 15,
        "resolutions": ("480p", "720p"),
        "reference_image_max": 9,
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


@dataclass(frozen=True)
class ImageSource:
    path: Path
    mime_type: str
    size: int
    sha256: str
    width: int | None
    height: int | None


@dataclass(frozen=True)
class JobSpec:
    prompt: str
    mode: str
    images: tuple[ImageSource, ...]
    runtime: RuntimeConfig
    duration: int
    ratio: str
    resolution: str
    generate_audio: bool
    watermark: bool
    output_dir: Path
    name: str | None
    warnings: tuple[str, ...]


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
            next_steps=["调整提示词中的敏感内容后创建新任务。"],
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
    mode: str = "text",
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
    if (
        runtime.profile == "seedance-2.5"
        and mode in {"first-frame", "first-last-frame"}
        and ratio != "adaptive"
    ):
        raise SkillError(
            "RATIO_NOT_SUPPORTED",
            "Seedance 2.5 的首帧和首尾帧模式仅支持 adaptive。",
            details={
                "model": runtime.model,
                "mode": mode,
                "requested_ratio": ratio,
                "allowed_ratios": ["adaptive"],
            },
        )


def default_ratio_for_mode(mode: str) -> str:
    return "16:9" if mode == "text" else "adaptive"


def resolve_mode(mode: str | None, image_count: int) -> str:
    if mode:
        resolved = mode.strip().lower()
        if resolved not in MODES:
            raise SkillError(
                "MODE_INVALID",
                f"不支持的生成模式：{mode}",
                details={"allowed_modes": list(MODES)},
            )
        return resolved
    if image_count == 0:
        return "text"
    if image_count == 1:
        return "first-frame"
    if image_count == 2:
        return "first-last-frame"
    return "reference"


def validate_image_count(
    *, runtime: RuntimeConfig, mode: str, image_count: int
) -> None:
    if mode == "text":
        expected = image_count == 0
        allowed: Any = 0
    elif mode == "first-frame":
        expected = image_count == 1
        allowed = 1
    elif mode == "first-last-frame":
        expected = image_count == 2
        allowed = 2
    else:
        maximum = int(PROFILE_RULES[runtime.profile]["reference_image_max"])
        expected = 1 <= image_count <= maximum
        allowed = [1, maximum]
    if not expected:
        raise SkillError(
            "IMAGE_COUNT_INVALID",
            f"{mode} 模式收到 {image_count} 张图片，数量不符合要求。",
            details={
                "mode": mode,
                "image_count": image_count,
                "allowed": allowed,
                "model_profile": runtime.profile,
            },
        )


def image_roles(mode: str, image_count: int) -> list[str]:
    if mode == "text":
        return []
    if mode == "first-frame":
        return ["first_frame"]
    if mode == "first-last-frame":
        return ["first_frame", "last_frame"]
    return ["reference_image"] * image_count


def _signature_matches(mime_type: str, header: bytes) -> bool:
    if mime_type == "image/jpeg":
        return header.startswith(b"\xff\xd8\xff")
    if mime_type == "image/png":
        return header.startswith(b"\x89PNG\r\n\x1a\n")
    if mime_type == "image/gif":
        return header.startswith((b"GIF87a", b"GIF89a"))
    if mime_type == "image/bmp":
        return header.startswith(b"BM")
    if mime_type == "image/tiff":
        return header.startswith((b"II*\x00", b"MM\x00*"))
    if mime_type == "image/webp":
        return len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP"
    if mime_type in {"image/heic", "image/heif"}:
        return len(header) >= 12 and header[4:8] == b"ftyp"
    return False


def _jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    offset = 2
    sof_markers = {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
    while offset + 4 <= len(data):
        if data[offset] != 0xFF:
            offset += 1
            continue
        while offset < len(data) and data[offset] == 0xFF:
            offset += 1
        if offset >= len(data):
            break
        marker = data[offset]
        offset += 1
        if marker in {0xD8, 0xD9}:
            continue
        if offset + 2 > len(data):
            break
        segment_length = int.from_bytes(data[offset : offset + 2], "big")
        if segment_length < 2 or offset + segment_length > len(data):
            break
        if marker in sof_markers and segment_length >= 7:
            height = int.from_bytes(data[offset + 3 : offset + 5], "big")
            width = int.from_bytes(data[offset + 5 : offset + 7], "big")
            return width, height
        offset += segment_length
    return None


def read_image_dimensions(
    path: Path, mime_type: str
) -> tuple[int, int] | None:
    with path.open("rb") as handle:
        data = handle.read(1024 * 1024)
    if mime_type == "image/png" and len(data) >= 24:
        return (
            int.from_bytes(data[16:20], "big"),
            int.from_bytes(data[20:24], "big"),
        )
    if mime_type == "image/gif" and len(data) >= 10:
        return (
            int.from_bytes(data[6:8], "little"),
            int.from_bytes(data[8:10], "little"),
        )
    if mime_type == "image/bmp" and len(data) >= 26:
        width = int.from_bytes(data[18:22], "little", signed=True)
        height = int.from_bytes(data[22:26], "little", signed=True)
        return abs(width), abs(height)
    if mime_type == "image/jpeg":
        return _jpeg_dimensions(data)
    if mime_type == "image/webp" and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b"VP8X":
            width = 1 + int.from_bytes(data[24:27], "little")
            height = 1 + int.from_bytes(data[27:30], "little")
            return width, height
    return None


def inspect_image_source(value: str, *, base_dir: Path | None = None) -> ImageSource:
    candidate = Path(value).expanduser()
    if not candidate.is_absolute() and base_dir is not None:
        candidate = base_dir / candidate
    path = candidate.resolve()
    if not path.exists() or not path.is_file():
        raise SkillError(
            "IMAGE_NOT_FOUND",
            f"找不到本地图片：{path}",
            details={"image_path": str(path)},
        )
    mime_type = IMAGE_MIME_TYPES.get(path.suffix.lower())
    if mime_type is None:
        raise SkillError(
            "IMAGE_FORMAT_NOT_SUPPORTED",
            f"不支持的图片格式：{path.suffix or '无扩展名'}",
            details={"image_path": str(path), "allowed": sorted(IMAGE_MIME_TYPES)},
        )
    size = path.stat().st_size
    if size <= 0 or size >= MAX_IMAGE_BYTES:
        raise SkillError(
            "IMAGE_SIZE_INVALID",
            "单张图片必须大于 0 字节且小于 30 MB。",
            details={"image_path": str(path), "bytes": size},
        )
    with path.open("rb") as handle:
        header = handle.read(64)
    if not _signature_matches(mime_type, header):
        raise SkillError(
            "IMAGE_FORMAT_MISMATCH",
            "图片扩展名与文件内容不匹配。",
            details={"image_path": str(path), "mime_type": mime_type},
        )
    dimensions = read_image_dimensions(path, mime_type)
    if dimensions is not None:
        width, height = dimensions
        ratio = width / height if height else 0
        if not (300 <= width <= 6000 and 300 <= height <= 6000):
            raise SkillError(
                "IMAGE_DIMENSIONS_INVALID",
                "图片宽高必须在 300–6000 像素之间。",
                details={"image_path": str(path), "width": width, "height": height},
            )
        if not (0.4 <= ratio <= 2.5):
            raise SkillError(
                "IMAGE_RATIO_INVALID",
                "图片宽高比必须在 0.4–2.5 之间。",
                details={"image_path": str(path), "ratio": ratio},
            )
    else:
        width = None
        height = None
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return ImageSource(
        path=path,
        mime_type=mime_type,
        size=size,
        sha256=digest.hexdigest(),
        width=width,
        height=height,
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
            next_steps=["调整提示词后创建新任务。"],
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
        raise SkillError("PROMPT_MISSING", "视频生成需要非空提示词。")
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


def inputs_dir_for_record(record_path: Path) -> Path:
    suffix = ".volcengine-video.json"
    name = record_path.name
    base = name[: -len(suffix)] if name.endswith(suffix) else record_path.stem
    return record_path.with_name(f"{base}.inputs")


def image_record_fields(source: ImageSource, path: Path, role: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "path": str(path),
        "source_name": source.path.name,
        "role": role,
        "mime_type": source.mime_type,
        "bytes": source.size,
        "sha256": source.sha256,
    }
    if source.width is not None and source.height is not None:
        payload["width"] = source.width
        payload["height"] = source.height
    return payload


def copy_job_images(
    sources: tuple[ImageSource, ...], roles: list[str], record_path: Path
) -> list[dict[str, Any]]:
    if not sources:
        return []
    inputs_dir = inputs_dir_for_record(record_path)
    inputs_dir.mkdir(parents=True, exist_ok=False)
    os.chmod(inputs_dir, 0o700)
    records: list[dict[str, Any]] = []
    try:
        for index, (source, role) in enumerate(zip(sources, roles), start=1):
            label = slugify(source.path.stem)[:40]
            target = inputs_dir / f"{index:02d}-{label}{source.path.suffix.lower()}"
            shutil.copyfile(source.path, target)
            os.chmod(target, 0o600)
            records.append(image_record_fields(source, target, role))
    except Exception:
        shutil.rmtree(inputs_dir, ignore_errors=True)
        raise
    return records


def build_job_spec(
    *,
    prompt: str,
    image_values: list[str],
    mode_value: str | None,
    model: str | None,
    model_profile: str | None,
    duration: int,
    ratio: str | None,
    resolution: str,
    generate_audio: bool,
    watermark: bool,
    output_dir: Path,
    name: str | None,
    image_base_dir: Path | None = None,
) -> JobSpec:
    runtime = resolve_runtime(
        model_override=model,
        profile_override=model_profile,
        require_key=False,
    )
    images = tuple(
        inspect_image_source(value, base_dir=image_base_dir) for value in image_values
    )
    mode = resolve_mode(mode_value, len(images))
    validate_image_count(runtime=runtime, mode=mode, image_count=len(images))
    effective_ratio = ratio or default_ratio_for_mode(mode)
    validate_generation(
        runtime=runtime,
        duration=duration,
        resolution=resolution,
        ratio=effective_ratio,
        mode=mode,
    )
    warnings = prompt_warnings(prompt, duration)
    for image in images:
        if image.width is None or image.height is None:
            warnings.append(
                f"本地未读取到 {image.path.name} 的尺寸；方舟将在提交时校验。"
            )
    return JobSpec(
        prompt=prompt,
        mode=mode,
        images=images,
        runtime=runtime,
        duration=duration,
        ratio=effective_ratio,
        resolution=resolution,
        generate_audio=generate_audio,
        watermark=watermark,
        output_dir=output_dir,
        name=name,
        warnings=tuple(warnings),
    )


def prepare_job_record(spec: JobSpec) -> Path:
    record_path, video_path = create_job_paths(
        spec.output_dir, name=spec.name, prompt=spec.prompt
    )
    roles = image_roles(spec.mode, len(spec.images))
    image_records = copy_job_images(spec.images, roles, record_path)
    record: dict[str, Any] = {
        "schema_version": 2,
        "provider_name": "volcengine-ark",
        "task_id": None,
        "status": "prepared",
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "request": {
            "model": spec.runtime.model,
            "model_profile": spec.runtime.profile,
            "prompt": spec.prompt,
            "mode": spec.mode,
            "images": image_records,
            "resolution": spec.resolution,
            "ratio": spec.ratio,
            "duration": spec.duration,
            "generate_audio": spec.generate_audio,
            "watermark": spec.watermark,
        },
        "output": {"video_path": str(video_path)},
        "warnings": list(spec.warnings),
        "error": None,
    }
    atomic_write_json(record_path, record)
    return record_path


def verify_record_image(image: dict[str, Any]) -> tuple[Path, str, str]:
    path_value = image.get("path")
    mime_type = image.get("mime_type")
    expected_hash = image.get("sha256")
    if not all(isinstance(value, str) and value for value in (path_value, mime_type, expected_hash)):
        raise SkillError("RECORD_INVALID", "任务记录中的图片信息不完整。")
    source = inspect_image_source(path_value)
    if source.mime_type != mime_type or source.sha256 != expected_hash:
        raise SkillError(
            "IMAGE_CHANGED",
            "待提交图片与任务准备时不一致。",
            details={"image_path": str(source.path)},
        )
    role = image.get("role")
    if role not in {"first_frame", "last_frame", "reference_image"}:
        raise SkillError("RECORD_INVALID", "任务记录中的图片角色无效。")
    return source.path, source.mime_type, role


def build_request_payload(record: dict[str, Any]) -> dict[str, Any]:
    request = record.get("request")
    if not isinstance(request, dict):
        raise SkillError("RECORD_INVALID", "任务记录缺少 request。")
    prompt = request.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise SkillError("RECORD_INVALID", "任务记录缺少提示词。")
    images = request.get("images") or []
    if not isinstance(images, list):
        raise SkillError("RECORD_INVALID", "任务记录中的 images 不是列表。")
    model = request.get("model")
    profile_value = request.get("model_profile")
    mode = request.get("mode")
    duration = request.get("duration")
    resolution = request.get("resolution")
    ratio = request.get("ratio")
    if not isinstance(model, str) or not model:
        raise SkillError("RECORD_INVALID", "任务记录缺少模型。")
    if not isinstance(profile_value, str):
        raise SkillError("RECORD_INVALID", "任务记录缺少模型能力档案。")
    profile = normalize_profile(profile_value)
    inferred_profile = infer_profile(model)
    if inferred_profile and inferred_profile != profile:
        raise SkillError("RECORD_INVALID", "任务记录中的模型与能力档案不一致。")
    if not isinstance(mode, str) or mode not in MODES:
        raise SkillError("RECORD_INVALID", "任务记录中的生成模式无效。")
    if isinstance(duration, bool) or not isinstance(duration, int):
        raise SkillError("RECORD_INVALID", "任务记录中的时长无效。")
    if not isinstance(resolution, str) or not isinstance(ratio, str):
        raise SkillError("RECORD_INVALID", "任务记录中的分辨率或画幅无效。")
    runtime = RuntimeConfig(
        api_key="",
        model=model,
        profile=profile or profile_value,
        model_source="record",
        profile_source="record",
    )
    validate_image_count(runtime=runtime, mode=mode, image_count=len(images))
    validate_generation(
        runtime=runtime,
        duration=duration,
        resolution=resolution,
        ratio=ratio,
        mode=mode,
    )
    expected_roles = image_roles(mode, len(images))
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for index, image in enumerate(images):
        if not isinstance(image, dict):
            raise SkillError("RECORD_INVALID", "任务记录中的图片条目无效。")
        path, mime_type, role = verify_record_image(image)
        if role != expected_roles[index]:
            raise SkillError("RECORD_INVALID", "任务记录中的图片角色与模式不一致。")
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{mime_type};base64,{encoded}"},
                "role": role,
            }
        )
    payload = {
        "model": model,
        "content": content,
        "resolution": resolution,
        "ratio": ratio,
        "duration": duration,
        "generate_audio": request.get("generate_audio"),
        "watermark": request.get("watermark"),
    }
    body_size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    if body_size > MAX_REQUEST_BYTES:
        raise SkillError(
            "REQUEST_TOO_LARGE",
            "Base64 编码后的请求体超过 64 MB。",
            details={"request_bytes": body_size, "maximum_bytes": MAX_REQUEST_BYTES},
        )
    return payload


def ensure_local_env() -> tuple[bool, int]:
    if ENV_PATH.exists():
        return False, stat.S_IMODE(ENV_PATH.stat().st_mode)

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
    return True, 0o600


def run_init_config(_args: argparse.Namespace) -> int:
    created, mode = ensure_local_env()
    emit(
        {
            "ok": True,
            "created": created,
            "env_path": str(ENV_PATH),
            "mode": oct(mode),
            "api_key_url": API_KEY_URL,
            "message": (
                "已创建本地配置。请在本地填写 ARK_API_KEY，不要发到对话中。"
                if created
                else "本地 .env 已存在，未覆盖。"
            ),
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
                "reference_images": {
                    "min": 1,
                    "max": rules["reference_image_max"],
                },
                "default": rules["model"] == DEFAULT_MODEL,
            }
        )
    emit(
        {
            "ok": True,
            "models": models,
            "modes": list(MODES),
            "ratios": list(RATIOS),
            "default_duration": 5,
            "default_ratio": {"text": "16:9", "image": "adaptive"},
            "note": "Endpoint ID 需要同时声明对应的模型能力档案。",
        }
    )
    return 0


def video_path_from_record(record: dict[str, Any], record_path: Path) -> Path:
    output = record.get("output")
    path_value = output.get("video_path") if isinstance(output, dict) else None
    if isinstance(path_value, str) and path_value:
        return Path(path_value).expanduser().resolve()
    return record_path.with_suffix(".mp4")


def submit_prepared_record(
    record_path: Path,
    *,
    poll_interval: float,
    timeout: float,
    request_timeout: float,
) -> dict[str, Any]:
    record_path = record_path.expanduser().resolve()
    record = read_json_file(record_path)
    task_id = record.get("task_id")
    if isinstance(task_id, str) and task_id:
        raise SkillError(
            "TASK_ALREADY_SUBMITTED",
            "该记录已经有任务 ID，不能再次创建任务。",
            details={"task_id": task_id, "record_path": str(record_path)},
            next_steps=[
                f"使用 resume --record {record_path} 查询并下载原任务。"
            ],
        )
    status_value = str(record.get("status") or "")
    if status_value in {"submitting", "submission_uncertain"}:
        raise SkillError(
            "SUBMISSION_UNCERTAIN",
            "该记录可能已经向方舟提交，不能自动再次创建。",
            details={"record_path": str(record_path)},
            next_steps=["先在方舟任务列表中核对；找到任务 ID 后使用 resume。"],
        )
    if status_value not in {
        "prepared",
        "auth_required",
        "submission_failed",
        "validation_failed",
    }:
        raise SkillError(
            "RECORD_NOT_SUBMITTABLE",
            f"状态为 {status_value or 'unknown'} 的记录不能创建任务。",
            details={"record_path": str(record_path)},
        )

    try:
        api_key = load_api_key()
    except SkillError as exc:
        if exc.code != "AUTH_MISSING":
            raise
        created, _mode = ensure_local_env()
        update_record(record, record_path, status="auth_required")
        exc.details["record_path"] = str(record_path)
        exc.details["env_created"] = created
        exc.next_steps.append(
            f"配置完成后运行：python3 {Path(__file__).resolve()} continue --record {record_path}"
        )
        raise

    try:
        request_payload = build_request_payload(record)
    except SkillError as exc:
        exc.details.setdefault("record_path", str(record_path))
        update_record(
            record,
            record_path,
            status="validation_failed",
            error={"code": exc.code, "message": exc.message},
        )
        raise

    client = ArkClient(api_key, timeout=request_timeout)
    update_record(record, record_path, status="submitting", error=None)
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

    video_path = video_path_from_record(record, record_path)
    result = wait_for_task(
        client,
        task_id=task_id,
        record=record,
        record_path=record_path,
        poll_interval=poll_interval,
        timeout=timeout,
    )
    download_succeeded_task(
        client,
        result=result,
        task_id=task_id,
        record=record,
        record_path=record_path,
        video_path=video_path,
    )
    request = record.get("request")
    model = request.get("model") if isinstance(request, dict) else None
    return {
        "ok": True,
        "task_id": task_id,
        "model": result.get("model") or model,
        "video_path": str(video_path),
        "record_path": str(record_path),
        "warnings": record.get("warnings") or [],
    }


def run_generate(args: argparse.Namespace) -> int:
    prompt = read_prompt(args)
    spec = build_job_spec(
        prompt=prompt,
        image_values=args.image or [],
        mode_value=args.mode,
        model=args.model,
        model_profile=args.model_profile,
        duration=args.duration,
        ratio=args.ratio,
        resolution=args.resolution,
        generate_audio=args.generate_audio,
        watermark=args.watermark,
        output_dir=Path(args.output_dir).expanduser().resolve(),
        name=args.name,
    )
    record_path = prepare_job_record(spec)
    result = submit_prepared_record(
        record_path,
        poll_interval=args.poll_interval,
        timeout=args.timeout,
        request_timeout=args.request_timeout,
    )
    emit(result)
    return 0


def read_batch_items(path: Path) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SkillError("BATCH_FILE_NOT_FOUND", f"找不到批量任务文件：{path}") from exc
    except json.JSONDecodeError as exc:
        raise SkillError(
            "BATCH_FILE_INVALID",
            f"批量任务文件不是有效 JSON：{path}",
            details={"line": exc.lineno, "column": exc.colno},
        ) from exc
    if not isinstance(parsed, list) or not parsed:
        raise SkillError("BATCH_FILE_INVALID", "批量任务文件必须是非空 JSON 数组。")
    if not all(isinstance(item, dict) for item in parsed):
        raise SkillError("BATCH_FILE_INVALID", "批量任务数组中的每一项必须是对象。")
    return parsed


def batch_job_specs(
    path: Path,
    *,
    output_dir: Path,
    model_override: str | None,
    profile_override: str | None,
) -> list[JobSpec]:
    allowed_fields = {
        "prompt",
        "images",
        "mode",
        "model",
        "model_profile",
        "duration",
        "ratio",
        "resolution",
        "generate_audio",
        "watermark",
        "name",
    }
    specs: list[JobSpec] = []
    for index, item in enumerate(read_batch_items(path), start=1):
        unknown = sorted(set(item) - allowed_fields)
        if unknown:
            raise SkillError(
                "BATCH_ITEM_INVALID",
                f"批量任务第 {index} 项包含未知字段。",
                details={"index": index, "unknown_fields": unknown},
            )
        prompt = item.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise SkillError(
                "BATCH_ITEM_INVALID",
                f"批量任务第 {index} 项缺少非空 prompt。",
                details={"index": index},
            )
        images_value = item.get("images", [])
        if not isinstance(images_value, list) or not all(
            isinstance(value, str) and value.strip() for value in images_value
        ):
            raise SkillError(
                "BATCH_ITEM_INVALID",
                f"批量任务第 {index} 项的 images 必须是图片路径数组。",
                details={"index": index},
            )
        duration = item.get("duration", 5)
        if isinstance(duration, bool) or not isinstance(duration, int):
            raise SkillError(
                "BATCH_ITEM_INVALID",
                f"批量任务第 {index} 项的 duration 必须是整数。",
                details={"index": index},
            )
        generate_audio = item.get("generate_audio", True)
        watermark = item.get("watermark", False)
        if not isinstance(generate_audio, bool) or not isinstance(watermark, bool):
            raise SkillError(
                "BATCH_ITEM_INVALID",
                f"批量任务第 {index} 项的音频和水印字段必须是布尔值。",
                details={"index": index},
            )
        string_fields = ("mode", "model", "model_profile", "ratio", "resolution", "name")
        for field in string_fields:
            value = item.get(field)
            if value is not None and not isinstance(value, str):
                raise SkillError(
                    "BATCH_ITEM_INVALID",
                    f"批量任务第 {index} 项的 {field} 必须是字符串。",
                    details={"index": index, "field": field},
                )
        try:
            spec = build_job_spec(
                prompt=prompt.strip(),
                image_values=images_value,
                mode_value=item.get("mode"),
                model=model_override or item.get("model"),
                model_profile=profile_override or item.get("model_profile"),
                duration=duration,
                ratio=item.get("ratio"),
                resolution=item.get("resolution", "720p"),
                generate_audio=generate_audio,
                watermark=watermark,
                output_dir=output_dir,
                name=item.get("name"),
                image_base_dir=path.parent,
            )
        except SkillError as exc:
            raise SkillError(
                "BATCH_ITEM_INVALID",
                f"批量任务第 {index} 项未通过预检：{exc.message}",
                details={"index": index, "item_error": exc.as_dict()},
            ) from exc
        specs.append(spec)
    return specs


def prepare_batch_manifest(
    *, specs: list[JobSpec], batch_file: Path, output_dir: Path, concurrency: int
) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    label = slugify(batch_file.stem)
    manifest_path = output_dir / f"{stamp}-{label}.volcengine-video-batch.json"
    jobs = []
    for index, spec in enumerate(specs, start=1):
        record_path = prepare_job_record(spec)
        jobs.append(
            {
                "index": index,
                "record_path": str(record_path),
                "status": "prepared",
                "error": None,
            }
        )
    manifest = {
        "schema_version": 1,
        "kind": "volcengine-video-batch",
        "status": "prepared",
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "source_file": str(batch_file),
        "concurrency": concurrency,
        "jobs": jobs,
    }
    atomic_write_json(manifest_path, manifest)
    return manifest_path


def update_batch_manifest(
    manifest: dict[str, Any], manifest_path: Path, *, status: str | None = None
) -> None:
    if status is not None:
        manifest["status"] = status
    manifest["updated_at"] = utc_now()
    atomic_write_json(manifest_path, manifest)


def process_batch_record(
    record_path: Path,
    *,
    poll_interval: float,
    timeout: float,
    request_timeout: float,
) -> dict[str, Any]:
    record = read_json_file(record_path)
    task_id = record.get("task_id")
    if isinstance(task_id, str) and task_id:
        return resume_record_path(
            record_path,
            poll_interval=poll_interval,
            timeout=timeout,
            request_timeout=request_timeout,
        )
    return submit_prepared_record(
        record_path,
        poll_interval=poll_interval,
        timeout=timeout,
        request_timeout=request_timeout,
    )


def submit_batch_manifest(
    manifest_path: Path,
    *,
    concurrency: int | None,
    poll_interval: float,
    timeout: float,
    request_timeout: float,
) -> dict[str, Any]:
    manifest_path = manifest_path.expanduser().resolve()
    manifest = read_json_file(manifest_path)
    if manifest.get("kind") != "volcengine-video-batch":
        raise SkillError("BATCH_MANIFEST_INVALID", "文件不是视频批量任务记录。")
    jobs = manifest.get("jobs")
    if not isinstance(jobs, list) or not jobs:
        raise SkillError("BATCH_MANIFEST_INVALID", "批量任务记录没有 jobs。")
    try:
        load_api_key()
    except SkillError as exc:
        if exc.code != "AUTH_MISSING":
            raise
        created, _mode = ensure_local_env()
        for job in jobs:
            if not isinstance(job, dict):
                continue
            record_value = job.get("record_path")
            if isinstance(record_value, str):
                record_path = Path(record_value)
                record = read_json_file(record_path)
                if not record.get("task_id"):
                    update_record(record, record_path, status="auth_required")
                    job["status"] = "auth_required"
        update_batch_manifest(manifest, manifest_path, status="auth_required")
        exc.details["batch_path"] = str(manifest_path)
        exc.details["env_created"] = created
        exc.next_steps.append(
            f"配置完成后运行：python3 {Path(__file__).resolve()} continue --batch {manifest_path}"
        )
        raise

    update_batch_manifest(manifest, manifest_path, status="running")
    configured_concurrency = manifest.get("concurrency", 1)
    if not isinstance(configured_concurrency, int) or configured_concurrency < 1:
        configured_concurrency = 1
    requested_concurrency = concurrency or configured_concurrency
    worker_count = min(
        max(1, requested_concurrency), MAX_BATCH_CONCURRENCY, len(jobs)
    )
    futures = {}
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        for job in jobs:
            if not isinstance(job, dict) or not isinstance(job.get("record_path"), str):
                raise SkillError("BATCH_MANIFEST_INVALID", "批量任务条目缺少 record_path。")
            record_path = Path(job["record_path"])
            future = executor.submit(
                process_batch_record,
                record_path,
                poll_interval=poll_interval,
                timeout=timeout,
                request_timeout=request_timeout,
            )
            futures[future] = job

        for future in as_completed(futures):
            job = futures[future]
            try:
                job["result"] = future.result()
                job["status"] = "succeeded"
                job["error"] = None
            except SkillError as exc:
                job["status"] = "failed"
                job["error"] = exc.as_dict()
                job.pop("result", None)
            except Exception as exc:
                job["status"] = "failed"
                job["error"] = {
                    "ok": False,
                    "code": "LOCAL_BATCH_ERROR",
                    "message": redact_text(str(exc)),
                }
                job.pop("result", None)
            update_batch_manifest(manifest, manifest_path)

    succeeded = sum(1 for job in jobs if job.get("status") == "succeeded")
    failed = len(jobs) - succeeded
    final_status = "succeeded" if failed == 0 else "failed" if succeeded == 0 else "partial"
    update_batch_manifest(manifest, manifest_path, status=final_status)
    return {
        "ok": failed == 0,
        "batch_path": str(manifest_path),
        "status": final_status,
        "total": len(jobs),
        "succeeded": succeeded,
        "failed": failed,
        "jobs": jobs,
    }


def run_batch(args: argparse.Namespace) -> int:
    batch_file = Path(args.file).expanduser().resolve()
    output_dir = Path(args.output_dir).expanduser().resolve()
    specs = batch_job_specs(
        batch_file,
        output_dir=output_dir,
        model_override=args.model,
        profile_override=args.model_profile,
    )
    manifest_path = prepare_batch_manifest(
        specs=specs,
        batch_file=batch_file,
        output_dir=output_dir,
        concurrency=args.concurrency,
    )
    result = submit_batch_manifest(
        manifest_path,
        concurrency=args.concurrency,
        poll_interval=args.poll_interval,
        timeout=args.timeout,
        request_timeout=args.request_timeout,
    )
    emit(result)
    return 0 if result["ok"] else 2


def run_continue(args: argparse.Namespace) -> int:
    if args.batch:
        result = submit_batch_manifest(
            Path(args.batch),
            concurrency=args.concurrency,
            poll_interval=args.poll_interval,
            timeout=args.timeout,
            request_timeout=args.request_timeout,
        )
        emit(result)
        return 0 if result["ok"] else 2
    result = submit_prepared_record(
        Path(args.record),
        poll_interval=args.poll_interval,
        timeout=args.timeout,
        request_timeout=args.request_timeout,
    )
    emit(result)
    return 0


def resume_record_path(
    record_path: Path,
    *,
    poll_interval: float,
    timeout: float,
    request_timeout: float,
) -> dict[str, Any]:
    record_path = record_path.expanduser().resolve()
    record = read_json_file(record_path)
    task_id = record.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        raise SkillError(
            "TASK_ID_MISSING",
            "任务记录中没有 task_id，无法直接恢复。",
            details={"record_path": str(record_path)},
            next_steps=[
                "若该记录尚未提交，请使用 continue --record。",
                "如果创建请求曾经不确定，请先在方舟任务列表找到任务 ID。",
            ],
        )
    video_path = video_path_from_record(record, record_path)
    if video_path.exists() and video_path.stat().st_size > 0:
        update_record(record, record_path, status="succeeded")
        return {
            "ok": True,
            "task_id": task_id,
            "video_path": str(video_path),
            "record_path": str(record_path),
            "message": "本地视频已存在，无需重新下载。",
        }
    api_key = load_api_key()
    client = ArkClient(api_key, timeout=request_timeout)
    result = wait_for_task(
        client,
        task_id=task_id,
        record=record,
        record_path=record_path,
        poll_interval=poll_interval,
        timeout=timeout,
    )
    download_succeeded_task(
        client,
        result=result,
        task_id=task_id,
        record=record,
        record_path=record_path,
        video_path=video_path,
    )
    return {
        "ok": True,
        "task_id": task_id,
        "model": result.get("model"),
        "video_path": str(video_path),
        "record_path": str(record_path),
    }


def run_resume(args: argparse.Namespace) -> int:
    if args.record:
        result = resume_record_path(
            Path(args.record),
            poll_interval=args.poll_interval,
            timeout=args.timeout,
            request_timeout=args.request_timeout,
        )
        emit(result)
        return 0

    api_key = load_api_key()
    client = ArkClient(api_key, timeout=args.request_timeout)
    task_id = args.task_id
    output_dir = Path(args.output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    label = slugify(args.name or task_id)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    record_path = output_dir / f"{stamp}-{label}.volcengine-video.json"
    video_path = output_dir / f"{stamp}-{label}.mp4"
    record = {
        "schema_version": 2,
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


def batch_concurrency(value: str) -> int:
    parsed = int(value)
    if not 1 <= parsed <= MAX_BATCH_CONCURRENCY:
        raise argparse.ArgumentTypeError(
            f"must be between 1 and {MAX_BATCH_CONCURRENCY}"
        )
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate text or image-guided videos through Volcengine Ark."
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
        "generate", help="Create, poll, and download one video."
    )
    prompt_group = generate.add_mutually_exclusive_group(required=True)
    prompt_group.add_argument("--prompt")
    prompt_group.add_argument("--prompt-file")
    generate.add_argument("--model")
    generate.add_argument("--model-profile", choices=tuple(PROFILE_RULES))
    generate.add_argument(
        "--image",
        action="append",
        help="Local image path. Repeat for first-last or reference mode.",
    )
    generate.add_argument("--mode", choices=MODES)
    generate.add_argument("--duration", type=int, default=5)
    generate.add_argument(
        "--ratio",
        choices=RATIOS,
        help="Defaults to 16:9 for text and adaptive for image modes.",
    )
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

    batch = subparsers.add_parser(
        "batch", help="Create and monitor multiple independent video tasks."
    )
    batch.add_argument("--file", required=True, help="JSON array of video jobs.")
    batch.add_argument("--model")
    batch.add_argument("--model-profile", choices=tuple(PROFILE_RULES))
    batch.add_argument("--output-dir", default=".")
    batch.add_argument("--concurrency", type=batch_concurrency, default=1)
    batch.add_argument("--poll-interval", type=positive_float, default=10.0)
    batch.add_argument("--timeout", type=positive_float, default=1800.0)
    batch.add_argument("--request-timeout", type=positive_float, default=60.0)
    batch.set_defaults(handler=run_batch)

    continue_task = subparsers.add_parser(
        "continue", help="Submit a prepared local record after configuration."
    )
    continue_source = continue_task.add_mutually_exclusive_group(required=True)
    continue_source.add_argument("--record")
    continue_source.add_argument("--batch")
    continue_task.add_argument("--concurrency", type=batch_concurrency)
    continue_task.add_argument(
        "--poll-interval", type=positive_float, default=10.0
    )
    continue_task.add_argument("--timeout", type=positive_float, default=1800.0)
    continue_task.add_argument(
        "--request-timeout", type=positive_float, default=60.0
    )
    continue_task.set_defaults(handler=run_continue)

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
