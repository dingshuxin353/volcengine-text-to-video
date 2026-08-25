---
name: volcengine-text-to-video
description: Generate and download one text-only video through Volcengine Ark's Seedance API with a locally configured API key, selectable model, and resumable asynchronous task. Use for 火山方舟、豆包 Seedance、Volcengine or Ark 文生视频 requests. Do not use for image-, video-, or audio-referenced generation, video editing, or batch jobs.
---

# Volcengine Text to Video

Generate one video from a text prompt with the bundled script. Keep the user's original prompt unless they ask for rewriting.

## Boundary and defaults

- Accept text only. Do not add reference images, reference video, reference audio, editing, extension, callbacks, or batch submission.
- Default to 5 seconds, `16:9`, `720p`, synchronized audio enabled, watermark disabled, and MP4 output.
- Ask only for a missing choice that materially changes the result. Otherwise use the defaults.
- Treat a clear request to generate as authorization for one paid submission. A planning, comparison, or prompt-writing request is not authorization.
- Before submission, state the exact model, prompt, duration, ratio, resolution, audio setting, and that Ark charges may apply. Do not hard-code a price because rates and promotions change.

## Credentials

The script reads `ARK_API_KEY` only from `.env` in this Skill's root. It does not read the shell environment, parent folders, command-line arguments, or another credential store.

Never ask the user to paste a key into the conversation. Never print it, put it in a command, or save it in task metadata.

Run the local check before a paid request:

```bash
python3 <skill-root>/scripts/volcengine_text_to_video.py doctor
```

If the key is missing:

1. Preserve the prompt and chosen parameters in the conversation.
2. Run `init-config`. It creates `<skill-root>/.env` without overwriting an existing file.
3. Direct the user to [Ark API Key management](https://console.volcengine.com/ark/region:cn-beijing/apiKey), then tell them to fill `ARK_API_KEY` locally and reply **“已配置并继续”**.
4. Stop before submitting. After that reply, rerun `doctor` and continue the preserved request without asking for the prompt again.

If Ark rejects the configured key, repair that same local credential. Do not fall back to another account or credential source.

## Model selection and validation

Resolve the model in this order:

1. `--model` for a one-off override.
2. `ARK_VIDEO_MODEL` in the local `.env`.
3. `doubao-seedance-2-5-260628`.

Supported profiles:

| Profile | Model ID | Duration | Resolution |
|---|---|---|---|
| `seedance-2.5` | `doubao-seedance-2-5-260628` | 4–30 or `-1` | 480p, 720p, 1080p |
| `seedance-2.0` | `doubao-seedance-2-0-260128` | 4–15 or `-1` | 480p, 720p, 1080p, 4k |
| `seedance-2.0-fast` | `doubao-seedance-2-0-fast-260128` | 4–15 or `-1` | 480p, 720p |
| `seedance-2.0-mini` | `doubao-seedance-2-0-mini-260615` | 4–15 or `-1` | 480p, 720p |

Use 5 seconds by default because it is valid for all profiles. Accept `-1` only when the user explicitly asks the model to choose the duration; warn that output length and cost become uncertain.

Validate parameters against the effective model before submission. Reject an invalid duration or resolution clearly; never clamp a value or silently switch models. An `ep-...` Endpoint ID additionally requires `ARK_VIDEO_MODEL_PROFILE` or `--model-profile` so validation remains accurate.

Use `models` to inspect the built-in table:

```bash
python3 <skill-root>/scripts/volcengine_text_to_video.py models
```

## Generate

Pass only non-default options the user requested:

```bash
python3 <skill-root>/scripts/volcengine_text_to_video.py generate \
  --prompt "..." \
  --output-dir /absolute/output/directory
```

Useful options:

- `--model MODEL_OR_ENDPOINT` and `--model-profile PROFILE`
- `--duration 4..30` or explicit `-1`
- `--ratio 16:9|4:3|1:1|3:4|9:16|21:9|adaptive`
- `--resolution 480p|720p|1080p|4k`
- `--no-audio`
- `--watermark`
- `--prompt-file /absolute/prompt.txt`

The script writes a task record before submission, adds the task ID immediately after Ark returns it, polls, downloads the video, and updates the record. It never stores the key or temporary download URL.

## Resume and failures

On local timeout, do not submit again. Resume the original task:

```bash
python3 <skill-root>/scripts/volcengine_text_to_video.py resume \
  --record /absolute/path/to/task.volcengine-video.json
```

If creation times out before a task ID is received, report that submission is uncertain and direct the user to inspect Ark's task list. Never retry creation automatically because the first paid request may have reached the provider.

Translate structured failures into a concise user message. Distinguish missing or invalid credentials, unavailable model/service, insufficient balance, invalid model parameters, quota/rate limits, content safety, provider task failure, local timeout, and download failure. Include the task ID when known.

Read [references/api.md](references/api.md) only when model limits, response fields, or an Ark error need investigation.
