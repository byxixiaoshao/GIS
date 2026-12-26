"""AGPL v3 授权声明（每次运行输出一次）。

命令行与 MCP server 打印到 stderr（不污染 stdout 主输出，也不破坏 MCP stdio 协议）；
WebUI 由 webapp 启动钩子打印一次，并在页面内渲染同一段声明。
"""
import sys

LICENSE_NOTICE = (
    "本项目遵循 AGPL v3 开源协议，未经授权禁止商用。"
    "若您是通过其他渠道购买进行使用，建议立刻退款并从 GitHub 原作者仓库进行获取。"
)

LICENSE_LABEL = "[AGPL v3 授权声明] " + LICENSE_NOTICE


def print_license_notice(stream=None):
    """打印一次授权声明。stream 为空时用 stderr。失败静默（不阻断主流程）。"""
    out = stream or sys.stderr
    try:
        print(LICENSE_LABEL, file=out, flush=True)
    except Exception:
        pass
