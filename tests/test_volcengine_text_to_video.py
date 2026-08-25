from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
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
        self.query_count = 0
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
        self.send_json(200, {"id": "cgt-test-001"})

    def do_GET(self) -> None:
        if self.path == "/video.mp4":
            body = self.state.video_bytes
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path != "/contents/generations/tasks/cgt-test-001":
            self.send_json(404, {"error": {"code": "NotFound"}})
            return
        if self.headers.get("Authorization") != f"Bearer {self.state.expected_key}":
            self.send_json(401, {"error": {"code": "Unauthorized"}})
            return
        index = min(self.state.query_count, len(self.state.statuses) - 1)
        status = self.state.statuses[index]
        self.state.query_count += 1
        payload = {
            "id": "cgt-test-001",
            "model": (
                self.state.posts[-1]["model"]
                if self.state.posts
                else "doubao-seedance-2-0-fast-260128"
            ),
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
        self.state.query_count = 0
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


if __name__ == "__main__":
    unittest.main()
