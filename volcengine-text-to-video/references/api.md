# Volcengine Ark text-to-video API

Source basis: user-supplied Volcengine create-task documentation plus the official query-task documentation, checked 2026-08-25.

## Endpoints and authentication

- Create: `POST https://ark.cn-beijing.volces.com/api/v3/contents/generations/tasks`
- Query: `GET https://ark.cn-beijing.volces.com/api/v3/contents/generations/tasks/{task_id}`
- Authentication: `Authorization: Bearer <ARK_API_KEY>`
- Key management: https://console.volcengine.com/ark/region:cn-beijing/apiKey

The create endpoint accepts a Model ID or an `ep-...` Endpoint ID. Direct Model IDs avoid an endpoint-creation step; the account must still have the selected model service enabled.

## Text-only request

Use body fields, not parameters appended to the prompt, so Ark performs strong validation:

```json
{
  "model": "doubao-seedance-2-5-260628",
  "content": [
    {
      "type": "text",
      "text": "A concise video prompt"
    }
  ],
  "resolution": "720p",
  "ratio": "16:9",
  "duration": 5,
  "generate_audio": true,
  "watermark": false
}
```

Chinese prompts are recommended to stay under about 500 Chinese characters and English prompts under about 1000 words. These are quality recommendations, not request-size validation limits.

## Built-in model rules

| Model ID | Duration | Resolution |
|---|---|---|
| `doubao-seedance-2-5-260628` | 4–30 or `-1` | 480p, 720p, 1080p |
| `doubao-seedance-2-0-260128` | 4–15 or `-1` | 480p, 720p, 1080p, 4k |
| `doubao-seedance-2-0-fast-260128` | 4–15 or `-1` | 480p, 720p |
| `doubao-seedance-2-0-mini-260615` | 4–15 or `-1` | 480p, 720p |

All four profiles support text-to-video with or without synchronized audio. Supported ratios are `16:9`, `4:3`, `1:1`, `3:4`, `9:16`, `21:9`, and `adaptive`.

For text-to-video, `-1` lets the model select a supported integer duration. Since duration affects billing, use it only by explicit user choice.

## Task lifecycle

Create returns an `id`. Query until one of these states:

- `queued`
- `running`
- `succeeded`
- `failed`
- `cancelled`
- `expired`

On success, download `content.video_url` immediately. Do not persist that temporary URL in the task record. Task IDs are retained by Ark for seven days.

Useful safe response fields include `model`, `status`, `usage`, `seed`, `resolution`, `ratio`, `duration`, `framespersecond`, and `generate_audio`.

## Failure handling

- HTTP 401: invalid API key.
- HTTP 403: model or account permission.
- HTTP 402 or balance-related provider code: billing or balance.
- HTTP 429 / `QuotaExceeded`: queued-task or rate quota.
- `InputTextSensitiveContentDetected`: prompt rejected by safety checks.
- `OutputVideoSensitiveContentDetected`: generated output rejected.
- `InvalidParameter...`: model/parameter incompatibility.

Creation is not safe to retry after a transport timeout because the provider may already have created a paid task. Query and download operations are safe to repeat.

## Official documentation

- Create task: https://docs.volcengine.com/docs/82379/1520757
- Query task: https://docs.volcengine.com/docs/82379/1521309
- Model list: https://docs.volcengine.com/docs/82379/1330310
- Seedance 2.5 notes: https://docs.volcengine.com/docs/82379/2607688
