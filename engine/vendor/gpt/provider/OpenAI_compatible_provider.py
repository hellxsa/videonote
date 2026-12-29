from typing import Union

from engine.vendor.utils.logger import get_logger
from engine.vendor.utils.openai_client import build_openai_client

logging= get_logger(__name__)
class OpenAICompatibleProvider:
    def __init__(self, api_key: str, base_url: str, model: Union[str, None]=None,
                 proxy_url: Union[str, None]=None):
        # build_openai_client：注入显式代理（NEUTRALIZED：上游读全局代理配置文件，
        # 站点经 JobConfig.proxy_url 传入）+ 校验 api_key 非空
        self.client = build_openai_client(
            api_key, base_url, key_label="模型供应商的 API Key", proxy_url=proxy_url
        )
        self.model = model

    @property
    def get_client(self):
        return self.client
