"""用户可见的产品与默认助手身份。"""

from sag_api.core.config import settings

PRODUCT_NAME = settings.edition.web if settings.edition else "SAG"
DEFAULT_AGENT_NAME = settings.edition.agent if settings.edition else "AIDesigner"
DEFAULT_AGENT_AVATAR = "AI"
