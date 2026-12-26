"""共享量化层（S1/S5 拆分）：纯计算、无业务状态。

monte_carlo.py（概率推演引擎）、quant_*（量化因子，B2，随各域拆分迁入）。
"""
from body._shared.quant.monte_carlo import fetch_monte_carlo
__all__ = ["fetch_monte_carlo"]
