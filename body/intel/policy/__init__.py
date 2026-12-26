"""policy域。

六件套：collect（采集）/tools（工具）/agent（子 Agent，S6）/
routes+mcp（S7 接口层）/module（统一情报模块骨架）。

对外：from body.intel.policy import fetch_policy_events, get_latest_policies,
      search_policy, PolicyModule

PolicyModule 经模块级 __getattr__（PEP 562）惰性导出：module.py 顶层 import
core_engine（heavy imports：feedparser/pandas/curl_cffi）+ sub_agents，顶层直接
import 会让任何 `import domains.policy` 连带加载 module，拖慢
collect.fetch_policy_events 首次调用。惰性导出保持 `from body.intel.policy import
PolicyModule` 可用，又不连带加载 module——仅真正访问 PolicyModule 时才加载。
"""
from body.intel.policy.collect import fetch_policy_events
from body.intel.policy.tools import get_latest_policies
from body.intel.policy.tools import search_policy

__all__ = ['fetch_policy_events', 'get_latest_policies', 'search_policy']


def __getattr__(name):
    """PEP 562：PolicyModule 惰性导出（避免 import domains.policy 连带加载 module）。"""
    if name == "PolicyModule":
        from body.intel.policy.module import PolicyModule
        return PolicyModule
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
