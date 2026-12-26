"""employment域（移植模块 .就业mod + 11 国/地区就业指标快照，body 化后单一目录）。

六件套内聚：
  mcp.py      MCP 工具 employment_data（就业情报查询，确定性检索，fail-closed）
  module.py   统一情报模块骨架（EmploymentModule 5 类方法 + _adapt）

数据流：
  snapshot（默认）：11 国/地区就业指标快照（委托 macro 域 fetch_employment /
      macro_data.get_employment_snapshot + get_employment_divergence，与 WebUI
      就业面板 / PolicyAgent 同一来源）；落库委托 macro_data.ingest_employment。
  jobs：jobs.db 就业情报（政策/行业/职业/专业/岗位/区域产业/就业质量），
      MCP 工具 employment_data 对接 employment.ingest.query（确定性检索，fail-closed）。

注意：与宏观域 employment（11 国就业指标快照）不同名，避免混淆。

对外：from body.intel.employment import employment_data, EmploymentModule

EmploymentModule 经模块级 __getattr__（PEP 562）惰性导出：module.py 顶层 import
core_engine（heavy imports：pandas/curl_cffi），顶层直接 import 会让任何
`import body.intel.employment` 连带加载 core_engine，拖慢首次调用。惰性导出保持
`from body.intel.employment import EmploymentModule` 可用，又不连带加载 module——
仅真正访问 EmploymentModule 时才加载。
"""
from .mcp import employment_data

__all__ = ["employment_data"]


def __getattr__(name):
    """PEP 562：EmploymentModule 惰性导出（避免 import body.intel.employment 连带加载 module）。"""
    if name == "EmploymentModule":
        from .module import EmploymentModule
        return EmploymentModule
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
