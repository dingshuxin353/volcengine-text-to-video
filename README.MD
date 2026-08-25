# Volcengine Text to Video

一个面向 Agent 的火山方舟文生视频 Skill。它只接受文字提示词，通过异步视频生成接口创建任务、查询状态并下载视频。

## 能力边界

- 仅支持文生视频，一次生成一个视频。
- 默认模型：`doubao-seedance-2-5-260628`。
- 支持切换 Seedance 2.5、Seedance 2.0、Seedance 2.0 Fast 和 Seedance 2.0 Mini。
- 支持配置时长、画幅、分辨率、同步音频和水印。
- 支持任务超时后的恢复查询，不会盲目重复提交付费任务。
- 不支持图片、视频或音频参考输入、视频编辑、批量任务和回调。

## 本地配置

进入内层 Skill 目录后运行：

```bash
python3 scripts/volcengine_text_to_video.py init-config
```
该命令会创建仅供本机使用的 `.env`。请在本地编辑器中填写：

```dotenv
ARK_API_KEY=
ARK_VIDEO_MODEL=doubao-seedance-2-5-260628
# 只有使用 ep-... Endpoint ID 时才需要：
# ARK_VIDEO_MODEL_PROFILE=seedance-2.5
```

API Key 可在[火山方舟 API Key 管理](https://console.volcengine.com/ark/region:cn-beijing/apiKey)获取。不要把 Key 发到对话、命令行参数、日志或 Git 仓库中。

模型解析顺序为：命令行 `--model` 单次覆盖、`.env` 中的 `ARK_VIDEO_MODEL`、内置默认模型。脚本不读取系统环境变量，也不会在模型失败时自动切换。

## 使用

检查本地配置：

```bash
python3 scripts/volcengine_text_to_video.py doctor
```

查看支持的模型及参数范围：

```bash
python3 scripts/volcengine_text_to_video.py models
```

生成视频：

```bash
python3 scripts/volcengine_text_to_video.py generate \
  --prompt "雨后的上海街头，电影感镜头缓慢向前移动" \
  --duration 5 \
  --ratio 16:9 \
  --resolution 720p \
  --output-dir ./outputs
```

单次切换到 Seedance 2.0 Fast：

```bash
python3 scripts/volcengine_text_to_video.py generate \
  --model doubao-seedance-2-0-fast-260128 \
  --prompt "一只橘猫在阳光下伸懒腰" \
  --duration 8
```

本地等待超时后，使用生成的任务记录恢复：

```bash
python3 scripts/volcengine_text_to_video.py resume \
  --record /absolute/path/to/task.volcengine-video.json
```

任务记录保存任务 ID、实际模型与生成参数，但不保存 API Key 或临时下载 URL。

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
    └── .env.example
```
