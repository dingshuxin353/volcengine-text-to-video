# Volcengine Text to Video

一个面向 Agent 的火山方舟 Seedance 视频生成 Skill。支持纯文字、首帧、首尾帧和参考图生成视频，也支持由多个独立任务组成的批量生成。

## 能力

- 支持纯文字生成视频。
- 支持本地图片作为首帧、首尾帧或参考图。
- 本地图片由脚本自动转换为 API 所需的 Base64 Data URL。
- 支持 Seedance 2.5、Seedance 2.0、Seedance 2.0 Fast 和 Seedance 2.0 Mini。
- 支持配置时长、画幅、分辨率、同步音频和水印。
- 支持批量任务及 1～8 的受控并发。
- 缺少 Key 时保存待执行任务，配置后无需重新输入即可继续。
- 已取得任务 ID 后只恢复查询和下载，不盲目重复提交。
- 不支持参考视频、参考音频、视频编辑和回调。

## 本地配置

运行生成命令时，如果没有配置 Key，脚本会自动创建仅供本机使用的 `.env`，并在提交前停止。也可以主动运行：

```bash
python3 scripts/volcengine_text_to_video.py init-config
```

请在本地编辑器中填写：

```dotenv
ARK_API_KEY=
ARK_VIDEO_MODEL=doubao-seedance-2-5-260628
# 只有使用 ep-... Endpoint ID 时才需要：
# ARK_VIDEO_MODEL_PROFILE=seedance-2.5
```

API Key 可在[火山方舟 API Key 管理](https://console.volcengine.com/ark/region:cn-beijing/apiKey)获取。不要把 Key 发到对话、命令行参数、日志或 Git 仓库中。

模型解析顺序为：命令行全局覆盖、批量任务中的单条模型、`.env` 中的默认模型、内置 Seedance 2.5。脚本不读取系统环境变量，也不会在模型失败时自动切换。

## 单条生成

纯文字：

```bash
python3 scripts/volcengine_text_to_video.py generate \
  --prompt "雨后的上海街头，电影感镜头缓慢向前移动" \
  --duration 5 \
  --output-dir ./outputs
```

单张首帧：

```bash
python3 scripts/volcengine_text_to_video.py generate \
  --prompt "让画面里的云层缓慢移动" \
  --image /absolute/opening.png \
  --mode first-frame \
  --output-dir ./outputs
```

首尾帧：

```bash
python3 scripts/volcengine_text_to_video.py generate \
  --prompt "从白天平滑过渡到夜晚" \
  --image /absolute/first.png \
  --image /absolute/last.png \
  --mode first-last-frame \
  --output-dir ./outputs
```

参考图：

```bash
python3 scripts/volcengine_text_to_video.py generate \
  --prompt "参考图片中的角色和画面风格生成一段奔跑镜头" \
  --image /absolute/character.png \
  --image /absolute/style.png \
  --mode reference \
  --output-dir ./outputs
```

未指定 `--mode` 时，0、1、2、3 张及以上图片会依次推断为纯文字、首帧、首尾帧和参考图模式。文字模式默认 `16:9`，图片模式默认 `adaptive`。

## 批量生成

创建 `jobs.json`：

```json
[
  {
    "name": "text-job",
    "prompt": "海边日出，镜头缓慢向前"
  },
  {
    "name": "image-job",
    "prompt": "让树叶轻轻摆动",
    "images": ["./opening.png"],
    "mode": "first-frame",
    "duration": 5
  }
]
```

执行：

```bash
python3 scripts/volcengine_text_to_video.py batch \
  --file /absolute/jobs.json \
  --output-dir ./outputs \
  --concurrency 2
```

批量文件中的图片路径相对于 `jobs.json` 所在目录解析。每条任务都有独立记录、任务 ID、视频文件和错误状态。

## 配置后继续

缺少 Key 时，错误结果会给出单条记录或批量清单路径。配置完成后运行：

```bash
python3 scripts/volcengine_text_to_video.py continue \
  --record /absolute/task.volcengine-video.json
```

或：

```bash
python3 scripts/volcengine_text_to_video.py continue \
  --batch /absolute/tasks.volcengine-video-batch.json
```

已经获得任务 ID 的记录使用 `resume`：

```bash
python3 scripts/volcengine_text_to_video.py resume \
  --record /absolute/task.volcengine-video.json
```

任务记录保存实际模型、生成参数、图片角色、输入文件哈希和任务 ID，不保存 API Key、Base64 内容或临时下载 URL。

## 项目结构

```text
volcengine-text-to-video/
├── README.MD
├── tests/
└── volcengine-text-to-video/
    ├── SKILL.md
    ├── agents/openai.yaml
    ├── scripts/volcengine_text_to_video.py
    ├── references/api.md
    ├── references/batch.md
    └── .env.example
```
