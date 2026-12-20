"""Ready-made model providers for Settings › Kết nối › Model AI (AO-101): data only, written by people.

A template fills the form of an `openai_compatible` connection (AO-69): its id, API address, header and suggested
models; the person pastes a key and saves. `catalog` names the provider in the models.dev catalog
(services/model_catalog.py), which gives the models' prices, context window and tool calling. The address never comes
from the downloaded catalog (AO-101 CD-1): a "{resource}" or "{region}" in it is typed by the person in the form.
"""

from __future__ import annotations

from dataclasses import dataclass

BEARER = "bearer"
API_KEY_HEADER = "api-key"  # Azure OpenAI
AUTH_HEADERS = (BEARER, API_KEY_HEADER)


@dataclass(frozen=True)
class ProviderTemplate:
    """One provider as the Kết nối page offers it. `id` is the suggested connection id (the model chain's prefix)."""

    id: str
    name: str
    base_url: str
    catalog: str
    key_url: str
    models: tuple[str, ...]
    auth_header: str = BEARER
    note: str = ""


TEMPLATES: tuple[ProviderTemplate, ...] = (
    ProviderTemplate("openai", "OpenAI", "https://api.openai.com/v1", "openai", "https://platform.openai.com/api-keys", ("gpt-6.2-sol", "gpt-6.1-terra")),
    ProviderTemplate("gemini", "Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "google", "https://aistudio.google.com/apikey", ("gemini-4-neon", "gemini-3.8-flash")),
    ProviderTemplate("xai", "xAI Grok", "https://api.x.ai/v1", "xai", "https://console.x.ai", ("grok-4.7", "grok-4.3")),
    ProviderTemplate("mistral", "Mistral", "https://api.mistral.ai/v1", "mistral", "https://console.mistral.ai/api-keys", ("mistral-large-4", "mistral-5-flash")),
    ProviderTemplate("deepseek", "DeepSeek", "https://api.deepseek.com", "deepseek", "https://platform.deepseek.com/api_keys", ("deepseek-v4-pro", "deepseek-flash")),
    ProviderTemplate(
        "qwen", "Qwen (Alibaba DashScope)", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "alibaba", "https://modelstudio.console.alibabacloud.com", ("qwen4-max", "qwen4-35b-a3b")
    ),
    ProviderTemplate("moonshot", "Kimi (Moonshot AI)", "https://api.moonshot.ai/v1", "moonshotai", "https://platform.moonshot.ai/console/api-keys", ("kimi-k3.1-pro", "kimi-k3")),
    ProviderTemplate("zhipu", "GLM (Zhipu AI)", "https://open.bigmodel.cn/api/paas/v4", "zhipuai", "https://open.bigmodel.cn/usercenter/apikeys", ("glm-5.4", "glm-5.3-flash")),
    ProviderTemplate("minimax", "MiniMax", "https://api.minimax.io/v1", "minimax", "https://platform.minimax.io", ("MiniMax-M4", "MiniMax-M3.1-Flash")),
    ProviderTemplate("openrouter", "OpenRouter", "https://openrouter.ai/api/v1", "openrouter", "https://openrouter.ai/keys", ("google/gemini-helium", "mistralai/mistral-5-flash")),
    ProviderTemplate(
        "together", "Together AI", "https://api.together.xyz/v1", "togetherai", "https://api.together.ai/settings/api-keys", ("deepseek-ai/DeepSeek-V4.1-Flash-1214", "moonshotai/Kimi-K3.1-Pro")
    ),
    ProviderTemplate("groq", "Groq", "https://api.groq.com/openai/v1", "groq", "https://console.groq.com/keys", ("openai/gpt-oss-120b", "qwen/qwen3.8-27b")),
    ProviderTemplate(
        "fireworks",
        "Fireworks AI",
        "https://api.fireworks.ai/inference/v1",
        "fireworks-ai",
        "https://app.fireworks.ai/settings/users/api-keys",
        ("accounts/fireworks/models/deepseek-v4p1-flash-1214", "accounts/fireworks/models/minimax-m4"),
    ),
    ProviderTemplate(
        "azure",
        "Azure OpenAI",
        "https://{resource}.openai.azure.com/openai/v1",
        "azure",
        "https://portal.azure.com",
        ("gpt-6.2-sol", "gpt-6.1-terra"),
        auth_header=API_KEY_HEADER,
        note="Tên model là tên deployment của bạn trên Azure",
    ),
    ProviderTemplate(
        "bedrock",
        "AWS Bedrock",
        "https://bedrock-runtime.{region}.amazonaws.com/openai/v1",
        "amazon-bedrock",
        "https://console.aws.amazon.com/bedrock/home#/api-keys",
        ("openai.gpt-6.2-sol", "global.zai.glm-5.4"),
        note="Dùng Bedrock API key (Bearer), không dùng access key IAM",
    ),
)

# Anthropic is in the catalog for Claude's prices; its API key signs the Claude CLI in (Kết nối › Claude), not a template
CATALOG_PROVIDERS: tuple[str, ...] = ("anthropic", *(t.catalog for t in TEMPLATES))
