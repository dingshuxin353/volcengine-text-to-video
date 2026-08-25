# Batch jobs

Use a JSON array. Each item creates one independent Ark task.

```json
[
  {
    "name": "text-job",
    "prompt": "海边日出，镜头缓慢向前"
  },
  {
    "name": "first-frame-job",
    "prompt": "让树叶轻轻摆动",
    "images": ["./opening.png"],
    "mode": "first-frame",
    "duration": 5,
    "resolution": "720p",
    "generate_audio": true,
    "watermark": false
  },
  {
    "name": "reference-job",
    "prompt": "参考图片中的人物和风格生成一段奔跑镜头",
    "images": ["./character.png", "./style.png"],
    "mode": "reference",
    "model": "doubao-seedance-2-0-fast-260128"
  }
]
```

## Fields

| Field | Type | Required | Notes |
|---|---|---|---|
| `prompt` | string | yes | Non-empty prompt for this task |
| `images` | string[] | no | Local paths relative to the batch file |
| `mode` | string | no | `text`, `first-frame`, `first-last-frame`, or `reference`; inferred from image count when omitted |
| `model` | string | no | Model ID, alias, or Endpoint ID |
| `model_profile` | string | for unknown/Endpoint models | Declares parameter limits |
| `duration` | integer | no | Default 5; profile-specific range or `-1` |
| `ratio` | string | no | Default `16:9` for text and `adaptive` for image modes |
| `resolution` | string | no | Default `720p` |
| `generate_audio` | boolean | no | Default `true` |
| `watermark` | boolean | no | Default `false` |
| `name` | string | no | Output filename label |

Unknown fields and invalid field types are rejected before any provider request.

## Model precedence

1. `batch --model` applies to every job.
2. A job's `model` applies to that job.
3. `ARK_VIDEO_MODEL` in the Skill-local `.env`.
4. Built-in Seedance 2.5 default.

The same precedence applies to the model profile. A command-level override intentionally replaces per-job values.

## Execution and recovery

`--concurrency` defaults to 1 and accepts 1–8. Every job has its own `.volcengine-video.json` record. The batch manifest stores record paths and result summaries but does not contain prompts copied outside those records, API keys, Base64 image data, or temporary video URLs.

If credentials are missing, all validated jobs stop at `auth_required`. Continue the same batch manifest after local configuration:

```bash
python3 scripts/volcengine_text_to_video.py continue \
  --batch /absolute/tasks.volcengine-video-batch.json
```

If a job already has a task ID, batch continuation queries and downloads that task instead of creating it again. Jobs without task IDs are submitted independently. A failure in one job does not overwrite or resubmit successful jobs.
