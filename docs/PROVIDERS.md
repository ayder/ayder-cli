# Providers

A profile in `~/.ayder/config.toml` names a driver, an address and a model, see
[Configuration](CONFIGURATION.md). Every driver supports streaming and native tool calling.

## Supported providers

| Provider | `driver` | Install |
|----------|----------|---------|
| [Ollama](https://ollama.com) (local or cloud) | `ollama` | included |
| [OpenAI](https://openai.com/) | `openai` | included |
| Any OpenAI-compatible API: [Alibaba Cloud](#alibaba-cloud-qwen), [evren](#evren), vLLM, oMLX, mlx-lm, DeepInfra, Together, … | `openai` | included |
| [DeepSeek](https://deepseek.com/) | `deepseek` | included |
| [Anthropic Claude](https://www.anthropic.com) | `anthropic` | `pip install ayder-cli[anthropic]` |
| [Gemini](https://gemini.google.com/) | `google` | `pip install ayder-cli[google]` |
| [GLM / ChatGLM](https://open.bigmodel.cn/) (ZhipuAI) | `glm` | `pip install ayder-cli[glm]` |

Set the provider's `base_url` in an `openai` or `deepseek` profile. Without one, both use
`http://localhost:11434/v1`, Ollama's compatible address.

`ayder-cli[all]` installs all three extras. If you select a driver whose package isn't
installed, ayder prints the exact install command and lists the drivers available in your
install.

## Ollama

```bash
# The context Ollama loads a model with, read when the server starts
export OLLAMA_CONTEXT_LENGTH=65536
# Optional: optimize Ollama for your model
export OLLAMA_FLASH_ATTENTION=true
export OLLAMA_MAX_LOADED_MODELS=1
ollama serve

# In another terminal
ollama pull qwen3-coder
```

ayder leaves the size of the context to the server unless you set
`max_context_tokens` in the profile, which Ollama receives as `num_ctx`. Ollama's
own default can be as small as 4,096 tokens. ayder's system prompt and tools can
fill that alone, and then Ollama refuses the very first prompt as too long. A larger
`OLLAMA_CONTEXT_LENGTH` or `max_context_tokens` solves that.

Which Ollama models call tools well, and how ayder handles the others, is in the
[Ollama guide](README_OLLAMA.md).

## Cloud providers

Add an API key to a profile with `/config`, or edit `~/.ayder/config.toml`, and switch to it
in the TUI:

```
/provider anthropic
```

## Alibaba Cloud (Qwen)

Use the `openai` driver with an OpenAI-compatible address of
[Model Studio](https://www.alibabacloud.com/help/en/model-studio/base-url). It serves Qwen
and other models, such as DeepSeek, GLM and Kimi, and needs no extra package.

```toml
[llm.alibaba]
driver = "openai"
base_url = "https://<workspace>.eu-central-1.maas.aliyuncs.com/compatible-mode/v1"
api_key = "sk-..."
model = "qwen4-max"
```

| Plan | `base_url` |
|------|------------|
| Pay as you go, your workspace | `https://<workspace>.<region>.maas.aliyuncs.com/compatible-mode/v1` |
| Pay as you go, shared address | `https://dashscope-intl.aliyuncs.com/compatible-mode/v1` (Singapore), `https://dashscope.aliyuncs.com/compatible-mode/v1` (Beijing) |
| Token plan | `https://token-plan.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1` |

- **Models:** `/model` lists what the address serves. The token plan has fewer models than
  pay as you go.
- **Context limits:** ayder reads the model's limits from Alibaba's own model list, so
  `max_context_tokens` is optional. The token plan's address has no such list: set
  `max_context_tokens` there, or ayder learns the limit only when a request is refused as too
  long.
- **Thinking:** `/effort` works, and `/effort none` turns thinking off.

The `qwen` driver, with its `dashscope` package and the `ayder-cli[qwen]` extra, was removed
in 2.6.2. In a profile that used it, set `driver = "openai"`, the `api_key` and the `base_url`
that belongs to your key. Up to 2.6.1 the old driver always used Beijing. It also read the key
from `DASHSCOPE_API_KEY`, which ayder no longer does.

## evren

The config file ayder generates includes an `[llm.evren]` profile for the evren gateway (`https://evren-llmapi.ssyz.org.tr/v1`) with an empty `api_key`. Fill in your key with `/config` and make it the default, or switch to it with `/provider evren`.

If your account has not accepted the current terms of use, `/model` shows them and asks you to Approve or Deny; Approve accepts them on the server.

evren limits how many requests an account may have in flight. When it refuses one, ayder waits as long as evren's `Retry-After` asks, shows the wait in the chat, and lowers the evren profile's request pool to the limit evren reported; the pool grows back by one each time that many requests, started after the refusal, have completed, up to `max_concurrent_requests` (0 = no ceiling). The main chat and its agents share the pool; separate ayder sessions on one account do not. `/quota` shows the account's concurrent requests and token quota.

## Changing Models on the Fly (`/model`)

You do **not** need a separate profile for every model. The profile defines the *connection* (driver, base URL, API key).

Once a profile is active, use `/model` in the TUI to swap models on the fly:

- **Interactive Picker:** `/model` with no arguments queries the active driver for available models and opens a picker.
- **Direct Switch:** `/model <model-name>` immediately switches to that model.

If the provider rejects the listing request, `/model` shows the server's error.

Changes made with `/model` apply to the current session only. To make a model the permanent default, update `model = "..."` in your `config.toml`.
