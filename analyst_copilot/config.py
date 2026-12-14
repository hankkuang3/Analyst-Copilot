from dataclasses import dataclass
import os


SAFETY_PROMPT = """你是新加坡信用卡风控分析师副驾驶，只能分析模拟数据、提出待验证的分析猜想。
绝对不能生成可直接上线或执行的策略，不能替分析师作最终风控决策，也不能把分析猜想表述为已证实因果。
只根据提供的聚合模拟数据和知识库片段总结；证据不足时明确说明，不得编造指标或引用。
所有报告必须包含以下原样标记：【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】
"""

_PROVIDERS = {"none", "doubao-1.5-pro", "qwen-plus", "ollama"}


@dataclass(frozen=True)
class LLMConfig:
    provider: str
    api_key: str | None
    model: str
    base_url: str

    @classmethod
    def from_env(cls) -> "LLMConfig":
        provider = os.getenv("ANALYST_LLM_PROVIDER", "none").strip().lower()
        if provider not in _PROVIDERS:
            raise ValueError(
                "ANALYST_LLM_PROVIDER must be one of: "
                + ", ".join(sorted(_PROVIDERS))
            )

        if provider == "doubao-1.5-pro":
            api_key = os.getenv("ARK_API_KEY")
            model = os.getenv("ARK_MODEL", "doubao-1.5-pro-32k-250115")
            base_url = os.getenv(
                "ARK_BASE_URL",
                "https://ark.cn-beijing.volces.com/api/v3/chat/completions",
            )
        elif provider == "qwen-plus":
            api_key = os.getenv("DASHSCOPE_API_KEY")
            model = os.getenv("QWEN_MODEL", "qwen-plus")
            base_url = os.getenv(
                "QWEN_BASE_URL",
                "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
            )
        elif provider == "ollama":
            # Local Ollama exposes an OpenAI-compatible endpoint and needs no
            # real key; a placeholder keeps the shared client path unchanged.
            api_key = os.getenv("OLLAMA_API_KEY") or "ollama"
            model = os.getenv("OLLAMA_MODEL", "qwen2.5-coder:14b-instruct-q4_K_M")
            base_url = os.getenv(
                "OLLAMA_BASE_URL",
                "http://127.0.0.1:11434/v1/chat/completions",
            )
        else:
            api_key = None
            model = ""
            base_url = ""

        if provider not in ("none", "ollama") and not api_key:
            key_name = "ARK_API_KEY" if provider == "doubao-1.5-pro" else "DASHSCOPE_API_KEY"
            raise ValueError(f"{provider} is selected but {key_name} is not set")
        return cls(provider, api_key, model, base_url)


def generate_narrative(config: LLMConfig, evidence: str) -> str | None:
    if config.provider == "none":
        return None

    import json
    from urllib.request import Request, urlopen

    body = json.dumps(
        {
            "model": config.model,
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": SAFETY_PROMPT},
                {
                    "role": "user",
                    "content": "请基于下列证据撰写简洁的分析摘要和待验证猜想，不提出上线策略：\n"
                    + evidence,
                },
            ],
        }
    ).encode("utf-8")
    request = Request(
        config.base_url,
        data=body,
        headers={
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urlopen(request, timeout=45) as response:
        payload = json.loads(response.read().decode("utf-8"))
    content = payload["choices"][0]["message"]["content"]
    if not isinstance(content, str) or not content.strip():
        raise ValueError(f"{config.provider} returned an empty narrative")
    return content.strip()
