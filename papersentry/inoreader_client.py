"""
PaperSentry Inoreader API 客户端 (预留模块)

注意：
- 此模块为预留接口，第一版不使用
- 需要按 Inoreader 官方 API 文档接入
- 第一版以本地状态为准，不依赖 Inoreader API

Inoreader API 文档: https://www.inoreader.com/developers/
"""

from .config import settings


class InoreaderClient:
    """Inoreader API 客户端"""

    def __init__(self):
        self.client_id = settings.INOREADER_CLIENT_ID
        self.client_secret = settings.INOREADER_CLIENT_SECRET
        self.access_token = settings.INOREADER_ACCESS_TOKEN
        self.refresh_token = settings.INOREADER_REFRESH_TOKEN
        self.base_url = "https://www.inoreader.com/reader/api/0"

    def is_configured(self) -> bool:
        """检查是否已配置"""
        return bool(self.access_token)

    # TODO: 实现以下功能
    # - get_subscription_list(): 获取订阅列表
    # - get_unread_count(): 获取未读数
    # - mark_as_read(article_id): 标记已读
    # - mark_as_starred(article_id): 标记星标
    # - sync_read_status(): 同步已读状态
    # - sync_starred_status(): 同步星标状态

    def get_status(self) -> dict:
        """获取配置状态"""
        return {
            "configured": self.is_configured(),
            "has_client_id": bool(self.client_id),
            "has_client_secret": bool(self.client_secret),
            "has_access_token": bool(self.access_token),
            "has_refresh_token": bool(self.refresh_token),
            "note": "第一版以本地状态为准，Inoreader 同步功能待后续实现",
        }
