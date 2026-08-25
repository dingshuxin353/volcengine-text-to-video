from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = (
    PROJECT_ROOT
    / "volcengine-text-to-video"
    / "scripts"
    / "volcengine_text_to_video.py"
)
SPEC = importlib.util.spec_from_file_location(
    "volcengine_text_to_video_under_test", SCRIPT_PATH
)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class MockState:
    def __init__(self) -> None:
        self.posts: list[dict] = []
        self.post_attempts = 0
        self.query_counts: dict[str, int] = {}
        self.task_models: dict[str, str] = {}
        self.statuses = ["queued", "succeeded"]
        self.expected_key = "test-ark-key"
        self.video_bytes = b"\x00\x00\x00\x18ftypmp42mock-video"


class MockArkHandler(BaseHTTPRequestHandler):
    state: MockState

    def send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        self.state.post_attempts += 1
        if self.path != "/contents/generations/tasks":
            self.send_json(404, {"error": {"code": "NotFound"}})
            return
        if self.headers.get("Authorization") != f"Bearer {self.state.expected_key}":
            self.send_json(
                401,
                {
                    "error": {
                        "code": "Unauthorized",
                        "message": "invalid api key",
                    }
                },
            )
            return
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        self.state.posts.append(payload)
        task_id = f"cgt-test-{len(self.state.posts):03d}"
        self.state.task_models[task_id] = payload["model"]
        self.send_json(200, {"id": task_id})

    def do_GET(self) -> None:
        if self.path == "/video.mp4":
            body = self.state.video_bytes
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        prefix = "/contents/generations/tasks/"
        if not self.path.startswith(prefix):
            self.send_json(404, {"error": {"code": "NotFound"}})
            return
        task_id = self.path[len(prefix) :]
        if task_id not in self.state.task_models:
            self.send_json(404, {"error": {"code": "NotFound"}})
            return
        if self.headers.get("Authorization") != f"Bearer {self.state.expected_key}":
            self.send_json(401, {"error": {"code": "Unauthorized"}})
            return
        query_count = self.state.query_counts.get(task_id, 0)
        index = min(query_count, len(self.state.statuses) - 1)
        status = self.state.statuses[index]
        self.state.query_counts[task_id] = query_count + 1
        payload = {
            "id": task_id,
            "model": self.state.task_models[task_id],
            "status": status,
            "resolution": "720p",
            "ratio": "16:9",
            "duration": 5,
            "generate_audio": True,
            "usage": {"completion_tokens": 123},
        }
        if status == "succeeded":
            host, port = self.server.server_address
            payload["content"] = {"video_url": f"http://{host}:{port}/video.mp4"}
        self.send_json(200, payload)

    def log_message(self, _format: str, *_args) -> None:
        return


class VolcengineTextToVideoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.temp_root = Path(self.temporary.name)
        self.skill_root = self.temp_root / "skill"
        self.skill_root.mkdir()
        self.env_path = self.skill_root / ".env"
        self.example_path = self.skill_root / ".env.example"
        self.example_path.write_text(
            "ARK_API_KEY=\n"
            "ARK_VIDEO_MODEL=doubao-seedance-2-5-260628\n",
            encoding="utf-8",
        )

        self.state = MockState()
        MockArkHandler.state = self.state
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MockArkHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        host, port = self.server.server_address

        self.originals = {
            "SKILL_ROOT": MODULE.SKILL_ROOT,
            "ENV_PATH": MODULE.ENV_PATH,
            "ENV_EXAMPLE_PATH": MODULE.ENV_EXAMPLE_PATH,
            "BASE_URL": MODULE.BASE_URL,
        }
        MODULE.SKILL_ROOT = self.skill_root
        MODULE.ENV_PATH = self.env_path
        MODULE.ENV_EXAMPLE_PATH = self.example_path
        MODULE.BASE_URL = f"http://{host}:{port}"
        self.addCleanup(self.restore_module)

    def restore_module(self) -> None:
        for key, value in self.originals.items():
            setattr(MODULE, key, value)

    def write_env(
        self,
        *,
        model: str = "doubao-seedance-2-5-260628",
        profile: str | None = None,
        key: str = "test-ark-key",
    ) -> None:
        content = f"ARK_API_KEY={key}\nARK_VIDEO_MODEL={model}\n"
        if profile:
            content += f"ARK_VIDEO_MODEL_PROFILE={profile}\n"
        self.env_path.write_text(content, encoding="utf-8")
        os.chmod(self.env_path, 0o600)

    def run_cli(self, args: list[str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = MODULE.main(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def write_png(
        self, path: Path, *, width: int = 640, height: int = 480
    ) -> bytes:
        def chunk(name: bytes, payload: bytes) -> bytes:
            body = name + payload
            return (
                struct.pack(">I", len(payload))
                + body
                + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
            )

        row = b"\x00" + (b"\x20\x40\x60" * width)
        raw = row * height
        data = (
            b"\x89PNG\r\n\x1a\n"
            + chunk(
                b"IHDR",
                struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0),
            )
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b"")
        )
        path.write_bytes(data)
        return data

    def last_json(self, text: str) -> dict:
        start = text.rfind("\n{")
        if start >= 0:
            text = text[start + 1 :]
        return json.loads(text)

    def test_models_does_not_require_credentials(self) -> None:
        code, stdout, stderr = self.run_cli(["models"])
        self.assertEqual(code, 0, stderr)
        payload = json.loads(stdout)
        self.assertEqual(len(payload["models"]), 4)
        fast = next(
            item
            for item in payload["models"]
            if item["profile"] == "seedance-2.0-fast"
        )
        self.assertEqual(fast["duration"]["max"], 15)
        self.assertEqual(fast["resolutions"], ["480p", "720p"])
        self.assertEqual(fast["reference_images"]["max"], 9)
        self.assertEqual(
            payload["modes"],
            ["text", "first-frame", "first-last-frame", "reference"],
        )

    def test_init_config_is_private_and_never_overwrites(self) -> None:
        code, stdout, stderr = self.run_cli(["init-config"])
        self.assertEqual(code, 0, stderr)
        self.assertTrue(json.loads(stdout)["created"])
        self.assertEqual(self.env_path.stat().st_mode & 0o777, 0o600)
        original = self.env_path.read_text(encoding="utf-8")

        self.env_path.write_text(original + "# local-note\n", encoding="utf-8")
        code, stdout, stderr = self.run_cli(["init-config"])
        self.assertEqual(code, 0, stderr)
        self.assertFalse(json.loads(stdout)["created"])
        self.assertTrue(
            self.env_path.read_text(encoding="utf-8").endswith("# local-note\n")
        )

    def test_system_environment_key_is_ignored(self) -> None:
        with mock.patch.dict(os.environ, {"ARK_API_KEY": "global-secret"}):
            code, _stdout, stderr = self.run_cli(["doctor"])
        self.assertEqual(code, 2)
        error = json.loads(stderr)
        self.assertEqual(error["code"], "AUTH_MISSING")
        self.assertNotIn("global-secret", stderr)

    def test_endpoint_requires_a_profile(self) -> None:
        self.write_env(model="ep-test-endpoint")
        code, _stdout, stderr = self.run_cli(["doctor"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(stderr)["code"], "MODEL_PROFILE_MISSING")

        self.write_env(
            model="ep-test-endpoint", profile="seedance-2.0-fast"
        )
        code, stdout, stderr = self.run_cli(["doctor"])
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["model_profile"], "seedance-2.0-fast")

    def test_fast_rejects_duration_over_fifteen_before_submission(self) -> None:
        self.write_env(model="doubao-seedance-2-0-fast-260128")
        output_dir = self.temp_root / "outputs"
        code, _stdout, stderr = self.run_cli(
            [
                "generate",
                "--prompt",
                "一只猫在窗边伸懒腰",
                "--duration",
                "20",
                "--output-dir",
                str(output_dir),
            ]
        )
        self.assertEqual(code, 2)
        self.assertEqual(
            json.loads(stderr)["code"], "DURATION_NOT_SUPPORTED"
        )
        self.assertEqual(self.state.posts, [])
        self.assertFalse(output_dir.exists())

    def test_each_model_profile_enforces_its_own_duration_range(self) -> None:
        for profile, rules in MODULE.PROFILE_RULES.items():
            runtime = MODULE.RuntimeConfig(
                api_key="test",
                model=rules["model"],
                profile=profile,
                model_source="test",
                profile_source="test",
            )
            for duration in (
                rules["duration_min"],
                rules["duration_max"],
                -1,
            ):
                MODULE.validate_generation(
                    runtime=runtime,
                    duration=duration,
                    resolution=rules["resolutions"][0],
                    ratio="16:9",
                )
            for duration in (
                rules["duration_min"] - 1,
                rules["duration_max"] + 1,
            ):
                with self.assertRaises(MODULE.SkillError) as raised:
                    MODULE.validate_generation(
                        runtime=runtime,
                        duration=duration,
                        resolution=rules["resolutions"][0],
                        ratio="16:9",
                    )
                self.assertEqual(
                    raised.exception.code, "DURATION_NOT_SUPPORTED"
                )

    def test_model_override_generates_and_record_omits_secrets_and_url(self) -> None:
        self.write_env()
        output_dir = self.temp_root / "outputs"
        code, stdout, stderr = self.run_cli(
            [
                "generate",
                "--model",
                "seedance-2.0-fast",
                "--prompt",
                "雨后的城市街头，镜头缓慢前进",
                "--duration",
                "15",
                "--output-dir",
                str(output_dir),
                "--poll-interval",
                "0.01",
                "--timeout",
                "2",
            ]
        )
        self.assertEqual(code, 0, stderr)
        result = json.loads(stdout)
        self.assertEqual(
            self.state.posts[0]["model"],
            "doubao-seedance-2-0-fast-260128",
        )
        self.assertEqual(self.state.posts[0]["duration"], 15)
        video_path = Path(result["video_path"])
        record_path = Path(result["record_path"])
        self.assertEqual(video_path.read_bytes(), self.state.video_bytes)
        record_text = record_path.read_text(encoding="utf-8")
        self.assertNotIn("test-ark-key", record_text)
        self.assertNotIn("video_url", record_text)
        self.assertNotIn("/video.mp4", record_text)
        record = json.loads(record_text)
        self.assertEqual(record["status"], "succeeded")
        self.assertEqual(record["task_id"], "cgt-test-001")

    def test_rejected_key_is_redacted_and_submission_is_not_retried(self) -> None:
        secret = "private-key-must-not-leak"
        self.write_env(key=secret)
        self.state.expected_key = "different-key"
        output_dir = self.temp_root / "rejected"
        code, _stdout, stderr = self.run_cli(
            [
                "generate",
                "--prompt",
                "一片安静的森林",
                "--output-dir",
                str(output_dir),
            ]
        )
        self.assertEqual(code, 2)
        error = self.last_json(stderr)
        self.assertEqual(error["code"], "AUTH_INVALID")
        self.assertNotIn(secret, stderr)
        records = list(output_dir.glob("*.volcengine-video.json"))
        self.assertEqual(len(records), 1)
        self.assertNotIn(secret, records[0].read_text(encoding="utf-8"))
        self.assertEqual(self.state.post_attempts, 1)

    def test_first_frame_image_is_encoded_but_not_persisted_as_base64(self) -> None:
        self.write_env()
        image_path = self.temp_root / "opening.png"
        image_bytes = self.write_png(image_path)
        output_dir = self.temp_root / "image-output"
        code, stdout, stderr = self.run_cli(
            [
                "generate",
                "--prompt",
                "让画面中的云缓慢移动",
                "--image",
                str(image_path),
                "--output-dir",
                str(output_dir),
                "--poll-interval",
                "0.01",
                "--timeout",
                "2",
            ]
        )
        self.assertEqual(code, 0, stderr)
        post = self.state.posts[0]
        self.assertEqual(post["ratio"], "adaptive")
        self.assertEqual(post["content"][0]["type"], "text")
        image_item = post["content"][1]
        self.assertEqual(image_item["role"], "first_frame")
        data_url = image_item["image_url"]["url"]
        self.assertTrue(data_url.startswith("data:image/png;base64,"))
        self.assertEqual(
            MODULE.base64.b64decode(data_url.split(",", 1)[1]), image_bytes
        )

        result = json.loads(stdout)
        record_path = Path(result["record_path"])
        record_text = record_path.read_text(encoding="utf-8")
        self.assertNotIn("data:image", record_text)
        self.assertNotIn(data_url.split(",", 1)[1], record_text)
        record = json.loads(record_text)
        self.assertEqual(record["request"]["mode"], "first-frame")
        copied_image = Path(record["request"]["images"][0]["path"])
        self.assertNotEqual(copied_image, image_path)
        self.assertEqual(copied_image.read_bytes(), image_bytes)

    def test_two_images_default_to_first_last_roles(self) -> None:
        self.write_env()
        first = self.temp_root / "first.png"
        last = self.temp_root / "last.png"
        self.write_png(first)
        self.write_png(last)
        code, _stdout, stderr = self.run_cli(
            [
                "generate",
                "--prompt",
                "从白天平滑过渡到夜晚",
                "--image",
                str(first),
                "--image",
                str(last),
                "--output-dir",
                str(self.temp_root / "first-last-output"),
                "--poll-interval",
                "0.01",
                "--timeout",
                "2",
            ]
        )
        self.assertEqual(code, 0, stderr)
        images = self.state.posts[0]["content"][1:]
        self.assertEqual(
            [item["role"] for item in images], ["first_frame", "last_frame"]
        )

    def test_fast_reference_images_use_base64_and_profile_limit(self) -> None:
        self.write_env(model="doubao-seedance-2-0-fast-260128")
        image_paths = []
        for index in range(3):
            path = self.temp_root / f"reference-{index}.png"
            self.write_png(path)
            image_paths.append(path)
        args = [
            "generate",
            "--prompt",
            "参考这些图片生成连续镜头",
            "--mode",
            "reference",
            "--duration",
            "15",
            "--output-dir",
            str(self.temp_root / "fast-reference-output"),
            "--poll-interval",
            "0.01",
            "--timeout",
            "2",
        ]
        for path in image_paths:
            args.extend(["--image", str(path)])
        code, _stdout, stderr = self.run_cli(args)
        self.assertEqual(code, 0, stderr)
        post = self.state.posts[0]
        self.assertEqual(post["model"], "doubao-seedance-2-0-fast-260128")
        self.assertEqual(post["duration"], 15)
        self.assertEqual(
            [item["role"] for item in post["content"][1:]],
            ["reference_image", "reference_image", "reference_image"],
        )
        self.assertTrue(
            all(
                item["image_url"]["url"].startswith("data:image/png;base64,")
                for item in post["content"][1:]
            )
        )

        runtime = MODULE.RuntimeConfig(
            api_key="test",
            model="doubao-seedance-2-0-fast-260128",
            profile="seedance-2.0-fast",
            model_source="test",
            profile_source="test",
        )
        MODULE.validate_image_count(runtime=runtime, mode="reference", image_count=9)
        with self.assertRaises(MODULE.SkillError) as raised:
            MODULE.validate_image_count(
                runtime=runtime, mode="reference", image_count=10
            )
        self.assertEqual(raised.exception.code, "IMAGE_COUNT_INVALID")

    def test_request_size_limit_is_checked_before_post_and_base64_is_not_saved(self) -> None:
        self.write_env()
        image_path = self.temp_root / "large-request.png"
        self.write_png(image_path)
        output_dir = self.temp_root / "large-request-output"
        with mock.patch.object(MODULE, "MAX_REQUEST_BYTES", 100):
            code, _stdout, stderr = self.run_cli(
                [
                    "generate",
                    "--prompt",
                    "让画面轻微运动",
                    "--image",
                    str(image_path),
                    "--output-dir",
                    str(output_dir),
                ]
            )
        self.assertEqual(code, 2)
        error = json.loads(stderr)
        self.assertEqual(error["code"], "REQUEST_TOO_LARGE")
        self.assertEqual(self.state.posts, [])
        record_path = Path(error["details"]["record_path"])
        self.assertNotIn(
            "data:image", record_path.read_text(encoding="utf-8")
        )

    def test_missing_key_prepares_image_job_and_continue_uses_same_record(self) -> None:
        image_path = self.temp_root / "continue.png"
        self.write_png(image_path)
        output_dir = self.temp_root / "continue-output"
        code, _stdout, stderr = self.run_cli(
            [
                "generate",
                "--prompt",
                "镜头缓慢推进",
                "--image",
                str(image_path),
                "--output-dir",
                str(output_dir),
            ]
        )
        self.assertEqual(code, 2)
        error = json.loads(stderr)
        self.assertEqual(error["code"], "AUTH_MISSING")
        record_path = Path(error["details"]["record_path"])
        self.assertEqual(json.loads(record_path.read_text())["status"], "auth_required")
        self.assertTrue(self.env_path.exists())
        self.assertEqual(self.env_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.state.posts, [])

        image_path.unlink()
        self.write_env()
        code, stdout, stderr = self.run_cli(
            [
                "continue",
                "--record",
                str(record_path),
                "--poll-interval",
                "0.01",
                "--timeout",
                "2",
            ]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.state.posts), 1)
        self.assertEqual(json.loads(stdout)["record_path"], str(record_path))

    def test_seedance_25_rejects_fixed_ratio_for_first_frame(self) -> None:
        self.write_env()
        image_path = self.temp_root / "ratio.png"
        self.write_png(image_path)
        code, _stdout, stderr = self.run_cli(
            [
                "generate",
                "--prompt",
                "水面轻微波动",
                "--image",
                str(image_path),
                "--ratio",
                "16:9",
                "--output-dir",
                str(self.temp_root / "ratio-output"),
            ]
        )
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(stderr)["code"], "RATIO_NOT_SUPPORTED")
        self.assertEqual(self.state.posts, [])

    def test_batch_supports_mixed_text_and_image_jobs(self) -> None:
        self.write_env()
        image_path = self.temp_root / "batch-image.png"
        self.write_png(image_path)
        batch_file = self.temp_root / "jobs.json"
        batch_file.write_text(
            json.dumps(
                [
                    {"prompt": "海边日出", "name": "text-job"},
                    {
                        "prompt": "让树叶轻轻摆动",
                        "images": [image_path.name],
                        "mode": "first-frame",
                        "name": "image-job",
                    },
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        output_dir = self.temp_root / "batch-output"
        code, stdout, stderr = self.run_cli(
            [
                "batch",
                "--file",
                str(batch_file),
                "--output-dir",
                str(output_dir),
                "--concurrency",
                "2",
                "--poll-interval",
                "0.01",
                "--timeout",
                "2",
            ]
        )
        self.assertEqual(code, 0, stderr)
        result = json.loads(stdout)
        self.assertTrue(result["ok"])
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["succeeded"], 2)
        self.assertEqual(len(self.state.posts), 2)
        self.assertEqual(
            sorted(len(post["content"]) for post in self.state.posts), [1, 2]
        )
        text_post = next(post for post in self.state.posts if len(post["content"]) == 1)
        image_post = next(post for post in self.state.posts if len(post["content"]) == 2)
        self.assertEqual(text_post["ratio"], "16:9")
        self.assertEqual(image_post["ratio"], "adaptive")
        manifest_text = Path(result["batch_path"]).read_text(encoding="utf-8")
        self.assertNotIn("data:image", manifest_text)
        self.assertNotIn("test-ark-key", manifest_text)

    def test_batch_without_key_prepares_all_jobs_then_continues(self) -> None:
        image_path = self.temp_root / "batch-continue.png"
        self.write_png(image_path)
        batch_file = self.temp_root / "continue-jobs.json"
        batch_file.write_text(
            json.dumps(
                [
                    {"prompt": "城市延时摄影"},
                    {
                        "prompt": "镜头缓慢拉远",
                        "images": [image_path.name],
                    },
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        code, _stdout, stderr = self.run_cli(
            [
                "batch",
                "--file",
                str(batch_file),
                "--output-dir",
                str(self.temp_root / "batch-continue-output"),
            ]
        )
        self.assertEqual(code, 2)
        error = json.loads(stderr)
        self.assertEqual(error["code"], "AUTH_MISSING")
        batch_path = Path(error["details"]["batch_path"])
        manifest = json.loads(batch_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["status"], "auth_required")
        self.assertEqual(
            [job["status"] for job in manifest["jobs"]],
            ["auth_required", "auth_required"],
        )
        self.assertEqual(self.state.posts, [])

        image_path.unlink()
        self.write_env()
        code, stdout, stderr = self.run_cli(
            [
                "continue",
                "--batch",
                str(batch_path),
                "--concurrency",
                "2",
                "--poll-interval",
                "0.01",
                "--timeout",
                "2",
            ]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["succeeded"], 2)
        self.assertEqual(len(self.state.posts), 2)

    def test_timeout_record_resumes_without_second_submission(self) -> None:
        self.write_env(model="doubao-seedance-2-0-fast-260128")
        self.state.statuses = ["running"]
        output_dir = self.temp_root / "timeout-output"
        code, _stdout, stderr = self.run_cli(
            [
                "generate",
                "--prompt",
                "海边日落",
                "--output-dir",
                str(output_dir),
                "--poll-interval",
                "0.01",
                "--timeout",
                "0.02",
            ]
        )
        self.assertEqual(code, 2)
        error = self.last_json(stderr)
        self.assertEqual(error["code"], "LOCAL_TIMEOUT")
        record_path = Path(error["details"]["record_path"])
        self.assertEqual(len(self.state.posts), 1)

        self.state.statuses = ["succeeded"]
        self.state.query_counts = {}
        code, stdout, stderr = self.run_cli(
            [
                "resume",
                "--record",
                str(record_path),
                "--poll-interval",
                "0.01",
                "--timeout",
                "2",
            ]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.state.posts), 1)
        result = json.loads(stdout)
        self.assertTrue(Path(result["video_path"]).exists())

    def test_continue_refuses_to_resubmit_completed_record(self) -> None:
        self.write_env()
        output_dir = self.temp_root / "completed-output"
        code, stdout, stderr = self.run_cli(
            [
                "generate",
                "--prompt",
                "清晨的森林薄雾",
                "--output-dir",
                str(output_dir),
                "--poll-interval",
                "0.01",
                "--timeout",
                "2",
            ]
        )
        self.assertEqual(code, 0, stderr)
        record_path = Path(json.loads(stdout)["record_path"])
        self.assertEqual(len(self.state.posts), 1)

        code, _stdout, stderr = self.run_cli(
            [
                "continue",
                "--record",
                str(record_path),
                "--poll-interval",
                "0.01",
                "--timeout",
                "2",
            ]
        )
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(stderr)["code"], "TASK_ALREADY_SUBMITTED")
        self.assertEqual(len(self.state.posts), 1)


if __name__ == "__main__":
    unittest.main()
