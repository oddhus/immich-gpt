from unittest.mock import patch

from app.services.ai_provider import OpenAIProvider, build_provider


def test_openai_provider_sets_default_timeout():
    with patch("openai.OpenAI") as openai:
        OpenAIProvider("key")

    openai.assert_called_once_with(api_key="key", timeout=120)


def test_build_provider_allows_openai_timeout_override():
    with patch("openai.OpenAI") as openai:
        build_provider("openai", {"api_key": "key", "timeout": 45})

    openai.assert_called_once_with(api_key="key", timeout=45)


# --- Ollama / local OpenAI-compatible vision detection ---------------------

import pytest as _pytest


@_pytest.mark.parametrize("model", [
    "llava:13b", "qwen2.5vl:7b", "qwen3-vl:8b-instruct", "qwen2-vl", "qwen3-vl-4b",
    "llama3.2-vision:11b", "gemma3:12b", "mistral-small3.1", "minicpm-v", "moondream",
])
def test_ollama_recognises_vision_models(model):
    from app.services.ai_provider import OllamaProvider
    assert OllamaProvider("https://ollama.example.com", model)._is_vision_model()


@_pytest.mark.parametrize("model", ["qwen3.5:9b", "llama3.1:8b", "devlin-7b", "mistral:7b"])
def test_ollama_text_models_get_no_image(model):
    from app.services.ai_provider import OllamaProvider
    assert not OllamaProvider("https://ollama.example.com", model)._is_vision_model()


def test_supports_images_setting_overrides_the_name_guess():
    from app.services.ai_provider import build_provider
    p = build_provider("ollama", {"base_url": "https://ollama.example.com", "model_name": "qwen3.8:27b", "supports_images": True})
    assert p._is_vision_model()
    p = build_provider("ollama", {"base_url": "https://ollama.example.com", "model_name": "llava", "supports_images": False})
    assert not p._is_vision_model()
    p = build_provider("ollama", {"base_url": "https://ollama.example.com", "model_name": "qwen3.8:27b"})
    assert not p._is_vision_model()
