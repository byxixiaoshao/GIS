"""高考域（移植模块 .高考mod / monitor/gaokao，body 化后单一目录）。

六件套内聚：
  mcp.py    MCP 工具 gaokao（对接 gaokao.scripts.query_chain：学校→专业目录→选科→
            分数线/位次/计划/录取数，只读联查 fail-closed）
  module.py 统一情报模块骨架（GaokaoModule 5 类方法 + _adapt +
            get_school_detail/get_school_list）

数据源：data/gaokao.db（学校/专业目录/选科/分数线/位次/计划/录取数）。
MCP 工具 gaokao 对接 gaokao.scripts.query_chain（只读联查，fail-closed）。

对外：from body.intel.gaokao import gaokao, GaokaoModule

GaokaoModule 经模块级 __getattr__（PEP 562）惰性导出：module.py 依赖 core_engine
（heavy imports：pandas/curl_cffi）+ 独立包 gaokao（body/intel/gaokao，需 body/ 入
sys.path），顶层直接 import 会让任何 import body.intel.gaokao 连带加载 module，
拖慢首次调用。惰性导出保持 from body.intel.gaokao import GaokaoModule 可用，
又不连带加载 module——仅真正访问 GaokaoModule 时才加载。
"""
from .mcp import gaokao

__all__ = ["gaokao"]


def __getattr__(name):
    """PEP 562：GaokaoModule 惰性导出（避免 import 连带加载 module）。"""
    if name == "GaokaoModule":
        from .module import GaokaoModule
        return GaokaoModule
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
