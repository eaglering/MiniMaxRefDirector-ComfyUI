import atexit

from . import server  # registers /minimax_ref/api routes
from . import spa_server  # registers /minimax_ref/api/spa/* routes

from .lib import deepseek_bridge  # DeepSeek 扩展 WS 桥接（路由经 register_routes 注册）

from .subject import MiniMaxRefSubject
from .director import MiniMaxRefDirector
from .guide import MiniMaxRefGuide
from .combine import MiniMaxRefCombine
from .ext_node import MiniMaxRefExtManager
from .spa_node import MiniMaxRefDirectorSPA
from .lib.utils import RefJoinString
from .lib.video import RefMergeVideosFromPaths
from .lib.audio import RefSaveAudio
from .lib.image import RefSaveImage
from .lib.hybrid import RefHybridLoader
from .lib.utils import RefPureVRAM

from comfy_api.latest import ComfyExtension, io
from typing_extensions import override

class PromptRelay(ComfyExtension):
    @override
    async def get_node_list(self) -> list[type[io.ComfyNode]]:
        return [
            MiniMaxRefDirector,
            MiniMaxRefDirectorSPA,
            MiniMaxRefGuide,
            MiniMaxRefCombine,
            MiniMaxRefSubject,
            RefJoinString,
            RefMergeVideosFromPaths,
            RefSaveAudio,
            RefSaveImage,
            RefPureVRAM,
        ]

async def comfy_entrypoint() -> PromptRelay:
    return PromptRelay()
    
NODE_CLASS_MAPPINGS = {
    "MiniMaxRefSubject": MiniMaxRefSubject,
    "MiniMaxRefDirector": MiniMaxRefDirector,
    "MiniMaxRefGuide": MiniMaxRefGuide,
    "MiniMaxRefCombine": MiniMaxRefCombine,
    "MiniMaxRefMergeVideosFromPaths": RefMergeVideosFromPaths,
    "MiniMaxRefSaveImage": RefSaveImage,
    "MiniMaxRefSaveAudio": RefSaveAudio,
    "MiniMaxRefJoinString": RefJoinString,
    "MiniMaxRefHybridLoader": RefHybridLoader,
    "MiniMaxRefPureVRAM": RefPureVRAM,
    "MiniMaxRefExtManager": MiniMaxRefExtManager,
    "MiniMaxRefDirectorSPA": MiniMaxRefDirectorSPA,
}
NODE_DISPLAY_NAME_MAPPINGS = {
    "MiniMaxRefSubject": "MiniMax Subject",
    "MiniMaxRefDirector": "MiniMax Super Director",
    "MiniMaxRefGuide": "MiniMax Ref Guide",
    "MiniMaxRefCombine": "MiniMax Ref Combine",
    "MiniMaxRefMergeVideosFromPaths": "Merge Videos From Paths",
    "MiniMaxRefSaveImage": "Save Image",
    "MiniMaxRefSaveAudio": "Save Audio",
    "MiniMaxRefJoinString": "Join Strings",
    "MiniMaxRefHybridLoader": "MiniMax Ref Hybrid Loader",
    "MiniMaxRefPureVRAM": "MiniMax Ref Pure VRAM",
    "MiniMaxRefExtManager": "MiniMax Ref Ext Manager",
    "MiniMaxRefDirectorSPA": "MiniMax Director SPA",
}

WEB_DIRECTORY = "./js"

# 若 server 模块导入时 PromptServer.instance 尚未就绪，其惰性收集的路由
# 会在本包导入完成后由 server._LazyRoutes.flush() 注册到 PromptServer。
try:
    from .server import _LazyRoutes
    _LazyRoutes.flush()
except Exception:
    pass

# DeepSeek 扩展 WS 桥接路由（若 PromptServer 尚未就绪则保持待注册，下次导入再试）
try:
    from .lib import deepseek_bridge as _deepseek_bridge
    _deepseek_bridge.register_routes()
except Exception:
    pass

@atexit.register
def _stop_all_local_llm_services():
    """ComfyUI 退出/重启时主动关闭本插件启动过的全部本地 LLM 服务。

    仅关闭登记在 service_pids.json 中的实例（llama-server / strata / ollama），
    外部手动运行的服务不受影响。
    """
    try:
        # 直接按注册表 PID 回收，不取 _LLM_INFER_LOCK——退出时若有推理在跑，
        # 等锁可能永远阻塞，导致进程无法正常结束。taskkill /T 会回收派生子进程。
        from .lib.service_registry import stop_all

        stop_all()
    except Exception:
        pass


__all__ = ['NODE_CLASS_MAPPINGS', 'NODE_DISPLAY_NAME_MAPPINGS', 'WEB_DIRECTORY']