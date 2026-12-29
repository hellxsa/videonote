
from engine.vendor.gpt.base import GPT
from engine.vendor.gpt.provider.OpenAI_compatible_provider import OpenAICompatibleProvider
from engine.vendor.gpt.universal_gpt import UniversalGPT
from engine.vendor.models.model_config import ModelConfig


class GPTFactory:
    @staticmethod
    def from_config(config: ModelConfig) -> GPT:
        client = OpenAICompatibleProvider(api_key=config.api_key, base_url=config.base_url).get_client
        return UniversalGPT(client=client, model=config.model_name)