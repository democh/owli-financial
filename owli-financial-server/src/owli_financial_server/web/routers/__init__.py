"""REST API & WebSocket 路由模块。

将 app.py 中的端点按职责拆分为独立的 APIRouter：
- general_router: 元信息、配置、工具类端点
- files_router: 文件读写、上传下载
- skills_router: 技能管理 CRUD
- market_router: 行情 REST API
- ws_router: WebSocket 通道（聊天、行情订阅）
"""
from .general_router import create_general_router
from .files_router import create_files_router
from .market_router import create_market_router
from .analysis_router import create_analysis_router
from .skills_router import create_skills_router
from .ws_router import create_ws_router

__all__ = [
    "create_general_router",
    "create_files_router",
    "create_market_router",
    "create_analysis_router",
    "create_skills_router",
    "create_ws_router",
]
