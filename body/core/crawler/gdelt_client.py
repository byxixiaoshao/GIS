"""gdelt_client 本地实现：GDELT 2.0 Doc 2.0 timeline API（替代原 pip 包，接口一致）。

news_engine 用法：
    Filters(keyword=..., timespan="1h")
    GdeltClient().timeline_search("timelinetone", Filters(...)) -> DataFrame
列：datetime（int YYYYMMDDHHMMSS）+ value 列（timelinetone 模式为 Tone 系列分位数）。
原包缺失，故按同一调用面用 GDELT 官方 API 直连实现。
"""
import io
import logging
from dataclasses import dataclass

from body.utils import apiconfig
import pandas as pd
from curl_cffi import requests as creq

log = logging.getLogger("gdelt_client")

BASE = str(apiconfig.get("news", "gdelt_url", "https://api.gdeltproject.org/api/v2/doc/doc"))
# timeline 模式 -> API 的 mode 参数（timelinetone 对应 tone 时序）
_MODES = {"timeline": "timelinevol", "timelinetone": "timelinetone",
          "timelinetoneinfo": "timelinetoneinfo", "timelinevol": "timelinevol",
          "timelinelang": "timelinelang"}


@dataclass
class Filters:
    keyword: str = ""
    timespan: str = "1h"
    lang: str = None  # ISO 639-1，如 "eng"/"english" 由 GDELT 自行解析
    country: str = None
    domain: str = None


class GdeltClient:
    def timeline_search(self, mode="timelinetone", flt=None, timeout=25):
        """查询 GDELT timeline CSV。失败/零行返回空 DataFrame（含 datetime 列），
        绝不抛出——调用方把空结果当作「本轮无 GDELT 数据」正常跳过。"""
        flt = flt or Filters()
        m = _MODES.get(mode, "timelinetone")
        kw = (flt.keyword or "").strip()
        if not kw:
            return pd.DataFrame(columns=["datetime"])
        params = {"query": kw, "mode": m, "timespan": flt.timespan or "1h",
                  "format": "csv"}
        if flt.lang:
            params["sourcelang"] = flt.lang
        if flt.country:
            params["sourcecountry"] = flt.country
        if flt.domain:
            params["domain"] = flt.domain
        try:
            r = creq.get(BASE, params=params, impersonate="chrome",
                         timeout=timeout)
            if r.status_code != 200 or not r.content.strip():
                log.info("gdelt timeline HTTP %s", r.status_code)
                return pd.DataFrame(columns=["datetime"])
            df = pd.read_csv(io.StringIO(r.content.decode("utf-8", "replace")))
        except Exception as e:
            log.info("gdelt timeline 失败: %s", e)
            return pd.DataFrame(columns=["datetime"])
        # 规范列名：第一列必为 datetime（YYYYMMDDHHMMSS 整数），其余为 value 列
        cols = [str(c).strip().lower() for c in df.columns]
        df.columns = cols
        if "datetime" not in cols:
            df = df.rename(columns={cols[0]: "datetime"})
        return df
