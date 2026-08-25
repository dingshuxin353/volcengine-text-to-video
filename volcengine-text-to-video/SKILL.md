---
name: volcengine-text-to-video
description: Generate and download text or local-image-guided videos through Volcengine Ark Seedance with a Skill-local API key, selectable models, batch execution, and resumable tasks. Use for 火山方舟、豆包 Seedance、Volcengine or Ark 文生视频、首帧生视频、首尾帧生视频或参考图生视频 requests. Do not use for video/audio reference input or video editing.
---

# Volcengine Text to Video

Generate one or more Seedance videos with the bundled script. Keep the user's prompt as supplied unless they ask for rewriting.

## Modes and defaults

- `text`: prompt only.
- `first-frame`: one local image with role `first_frame`.
- `first-last-frame`: two local images with roles `first_frame` and `last_frame`.
- `reference`: local images with role `reference_image`; Seedance 2.5 accepts up to 30, while Seedance 2.0 profiles accept up to 9.

When `--mode` is omitted, infer `text`, `first-frame`, `first-last-frame`, or `reference` from 0, 1, 2, or 3+ images. If the user's intended use of one or two images is ambiguous, ask one short question before running the script.

Use 5 seconds, 720p, synchronized audio, and no watermark by default. Use `16:9` for text mode and `adaptive` for image modes. Seedance 2.5 first-frame and first-last-frame tasks require `adaptive`.

A clear request to generate authorizes the requested single or batch submission. Do not ask the user to confirm final prompts. For a batch, report the task count, effective model, and shared non-default parameters without enumerating every prompt for confirmation. State that Ark charges may apply, but do not hard-code a price.

## Credentials and first use

The script reads `ARK_API_KEY` only from `.env` in this Skill's root. It does not read the shell environment, parent folders, command-line arguments, or another credential store.

Never ask the user to paste a key into the conversation. Never print it, put it in a command, or save it in task metadata.

Run the requested `generate` or `batch` command after local preflight. If the key is missing, the script:

1. Copies local image inputs into private job input folders and writes prepared task records.
2. Creates the Skill-local `.env` without overwriting an existing file.
3. Returns `AUTH_MISSING` with the record or batch manifest path before any provider submission.

Direct the user to [Ark API Key management](https://console.volcengine.com/ark/region:cn-beijing/apiKey), tell them to fill `ARK_API_KEY` locally, and ask them to reply **“已配置并继续”**. Continue the preserved request without asking for prompts or images again:

```bash
python3 <skill-root>/scripts/volcengine_text_to_video.py continue \
  --record /absolute/path/to/task.volcengine-video.json
```

For a prepared batch:

```bash
python3 <skill-root>/scripts/volcengine_text_to_video.py continue \
  --batch /absolute/path/to/tasks.volcengine-video-batch.json
```

If Ark rejects the configured key, repair that same local credential. Do not fall back to another account or credential source.

## Model selection and validation

Resolve the model in this order:

1. Command-line `--model` as an override for one command or whole batch.
2. A per-job `model` in a batch file.
3. `ARK_VIDEO_MODEL` in the local `.env`.
4. `doubao-seedance-2-5-260628`.

Supported profiles:

| Profile | Model ID | Duration | Resolution | Reference images |
|---|---|---|---|---|
| `seedance-2.5` | `doubao-seedance-2-5-260628` | 4–30 or `-1` | 480p, 720p, 1080p | 1–30 |
| `seedance-2.0` | `doubao-seedance-2-0-260128` | 4–15 or `-1` | 480p, 720p, 1080p, 4k | 1–9 |
| `seedance-2.0-fast` | `doubao-seedance-2-0-fast-260128` | 4–15 or `-1` | 480p, 720p | 1–9 |
| `seedance-2.0-mini` | `doubao-seedance-2-0-mini-260615` | 4–15 or `-1` | 480p, 720p | 1–9 |

Accept `-1` only when the user explicitly asks the model to choose the duration. Reject invalid parameters before submission; never clamp values or silently switch models. An `ep-...` Endpoint ID additionally requires `ARK_VIDEO_MODEL_PROFILE` or `--model-profile`.

## Local images

Pass local paths with repeatable `--image`. The script validates supported formats, file size, readable dimensions where available, image count, model limits, and final request size. It preserves private copies for continuation, converts them to Base64 Data URLs only while building the request, and never writes Base64 into task records.

Each image must be under 30 MB. The completed JSON request must be at most 64 MB. Supported extensions are JPEG, PNG, WebP, BMP, TIFF, GIF, HEIC, and HEIF. Observe Ark restrictions for direct reference media containing real human faces.

## Single generation

Text:

```bash
python3 <skill-root>/scripts/volcengine_text_to_video.py generate \
  --prompt "..." \
  --output-dir /absolute/output/directory
```

First frame:

```bash
python3 <skill-root>/scripts/volcengine_text_to_video.py generate \
  --prompt "..." \
  --image /absolute/opening.png \
  --mode first-frame \
  --output-dir /absolute/output/directory
```

Repeat `--image` twice for `first-last-frame`, or pass one or more images with `--mode reference`. Pass only non-default generation options the user requested.

## Batch generation

Use a JSON array of independent jobs. Each job receives its own prepared record, provider task ID, output video, failure state, and recovery path.

```bash
python3 <skill-root>/scripts/volcengine_text_to_video.py batch \
  --file /absolute/jobs.json \
  --output-dir /absolute/output/directory \
  --concurrency 2
```

Paths inside the batch file are resolved relative to that file. Concurrency defaults to 1 and is capped at 8. Read [references/batch.md](references/batch.md) when constructing or recovering a batch file.

## Resume and failures

`continue` creates a provider task from a prepared local record that has no task ID. `resume` only queries and downloads a task that already has an ID:

```bash
python3 <skill-root>/scripts/volcengine_text_to_video.py resume \
  --record /absolute/path/to/task.volcengine-video.json
```

Never use `continue` on a record in `submitting` or `submission_uncertain`. If creation times out before a task ID is received, report that submission is uncertain and direct the user to inspect Ark's task list. Do not automatically retry creation.

In a batch, preserve successful jobs and handle failed jobs independently. Do not resubmit records that already contain a task ID.

Translate failures into concise messages for missing or invalid credentials, unavailable model/service, insufficient balance, invalid model/image parameters, quota/rate limits, content safety, provider task failure, local timeout, and download failure. Include the task ID when known.

Read [references/api.md](references/api.md) when model limits, image roles, response fields, or an Ark error need investigation.
