import datetime
import json
import re
import time
import logging
from body.utils import timeutil
from .db import log
from .ingest_macro import WSCN_LIVES, ingest_macro_heavy, ingest_macro_light


def _pkg():
    from body.core.data_engine import macro_data as _m
    return _m

SNAPSHOT_IDS = {
    "DFII10": ("美国10Y TIPS实际利率", "%", "US"),
    "T10YIE": ("美国10Y盈亏平衡通胀", "%", "US"),
    "DGS10": ("美国10Y国债收益率", "%", "US"),
    "VIX": ("VIX恐慌指数", "点", "US"),
    "CPI_YOY_US": ("美国CPI同比", "%", "US"),
    "PCE_YOY_US": ("美国核心PCE同比", "%", "US"),
    "GB_CPI_YOY": ("英国CPI同比", "%", "GB"),
    "DE_CPI_YOY": ("德国CPI同比", "%", "DE"),
    "FR_CPI_YOY": ("法国CPI同比", "%", "FR"),
    "CN_CPI_YOY": ("中国CPI同比", "%", "CN"),
    "CN_PPI_YOY": ("中国PPI同比", "%", "CN"),
    "CN_PMI_MFG": ("中国制造业PMI", "点", "CN"),
    "CN_SOCFIN": ("中国社融增量", "亿元/月", "CN"),
    "CN_M2_YOY": ("中国M2同比", "%", "CN"),
    "LPR_1Y": ("LPR 1年期", "%", "CN"),
    "LPR_5Y": ("LPR 5年期以上", "%", "CN"),
    "CN_YLD_10Y": ("中国10Y国债收益率", "%", "CN"),
    "US_YLD_10Y": ("美国10Y国债收益率(东财)", "%", "US"),
    "NORTHBOUND_NETBUY": ("北向成交净买额", "亿元", "CN"),
    "MARGIN_BALANCE": ("两融余额", "亿元", "CN"),
    "PE_HS300": ("沪深300静态PE", "倍", "CN"),
    "PE_HS300_PCT": ("沪深300静态PE分位", "%", "CN"),
    "AU_CNY_G": ("沪金主力(收盘)", "元/克", "CN"),
    "AG_CNY_KG": ("沪银主力(收盘)", "元/千克", "CN"),
    "XAU_SPOT_USD": ("伦敦金现", "美元/盎司", "US"),
    "XAG_SPOT_USD": ("伦敦银现", "美元/盎司", "US"),
    "GLD_HOLDING_T": ("SPDR黄金ETF持仓", "吨", "US"),
    "SGE_AU_BENCH": ("上海金基准价", "元/克", "CN"),
}

# 就业分组（get_macro_snapshot / get_employment_snapshot 用）：series_id -> (中文名, 单位, 地区)
# 顺序即展示顺序；地区码 US/CN/DE/FR/EU/JP/GB/KR/AU/CA/HK 对应就业面板的国家切换。
EMPLOYMENT_IDS = {
    "US_UNRATE": ("美国失业率", "%", "US"),
    "US_U6RATE": ("美国U6广义失业率", "%", "US"),
    "US_PAYEMS": ("美国非农就业", "千人", "US"),
    "US_ICSA": ("美国初请失业金", "人", "US"),
    "US_CCSA": ("美国持续申请失业金", "人", "US"),
    "US_JTSJOL": ("美国职位空缺", "千人", "US"),
    "US_CIVPART": ("美国劳动参与率", "%", "US"),
    "US_AHETPI": ("美国非农平均时薪", "美元/小时", "US"),
    "CN_UNEMP": ("中国城镇调查失业率", "%", "CN"),
    "CN_UNEMP_2559": ("中国25-59岁失业率", "%", "CN"),
    "CN_UNEMP_LOCAL": ("中国本地户籍失业率", "%", "CN"),
    "CN_UNEMP_NONLOCAL": ("中国外来户籍失业率", "%", "CN"),
    # 国际主要经济体（2026-12 拓展）：德/法/欧/日/英/韩/澳/加/港
    "DE_UNRATE": ("德国失业率", "%", "DE"),
    "FR_UNRATE": ("法国失业率", "%", "FR"),
    "EU_UNRATE": ("欧元区失业率", "%", "EU"),
    "JP_UNRATE": ("日本失业率", "%", "JP"),
    "JP_EMPLOY": ("日本就业人数", "人", "JP"),
    "GB_UNRATE": ("英国失业率", "%", "GB"),
    "KR_UNRATE": ("韩国失业率", "%", "KR"),
    "AU_UNRATE": ("澳大利亚失业率", "%", "AU"),
    "CA_UNRATE": ("加拿大失业率", "%", "CA"),
    "HK_UNRATE": ("香港失业率", "%", "HK"),
}


# 国内宏观补充（财政/FAI/外贸/地产 → macro 域）：series_id -> (中文名, 单位, 地区)
DOMESTIC_IDS = {
    "CN_FISCAL_REV": ("中国一般公共预算收入(当月)", "亿元", "CN"),
    "CN_FISCAL_REV_CUM": ("中国一般公共预算收入(累计)", "亿元", "CN"),
    "CN_FISCAL_REV_CUM_YOY": ("中国一般公共预算收入累计同比", "%", "CN"),
    "CN_FISCAL_EXP_CUM": ("中国一般公共预算支出(累计)", "亿元", "CN"),
    "CN_FISCAL_EXP_CUM_YOY": ("中国一般公共预算支出累计同比", "%", "CN"),
    "CN_GOV_FUND_REV_CUM": ("中国政府性基金预算收入(累计)", "亿元", "CN"),
    "CN_GOV_FUND_REV_CUM_YOY": ("中国政府性基金预算收入累计同比", "%", "CN"),
    "CN_GOV_FUND_EXP_CUM": ("中国政府性基金预算支出(累计)", "亿元", "CN"),
    "CN_GOV_FUND_EXP_CUM_YOY": ("中国政府性基金预算支出累计同比", "%", "CN"),
    "CN_LAND_REV_CUM": ("中国国有土地出让收入(累计)", "亿元", "CN"),
    "CN_LAND_REV_CUM_YOY": ("中国国有土地出让收入累计同比", "%", "CN"),
    "CN_FAI_CUM": ("中国固定资产投资(累计)", "亿元", "CN"),
    "CN_FAI_CUM_YOY": ("中国固定资产投资累计同比", "%", "CN"),
    "CN_FAI_BI_YOY": ("中国基础设施投资同比", "%", "CN"),
    "CN_FAI_DEV_YOY": ("中国房地产开发投资同比", "%", "CN"),
    "CN_FAI_MFG_YOY": ("中国制造业投资同比", "%", "CN"),
    "CN_FAI_PRIVATE_YOY": ("中国民间固定资产投资同比", "%", "CN"),
    "CN_FAI_IND_YOY": ("中国工业投资同比", "%", "CN"),
    "CN_FAI_1ST_YOY": ("中国第一产业投资同比", "%", "CN"),
    "CN_HOUSE_INV": ("中国房地产开发投资(累计)", "亿元", "CN"),
    "CN_HOUSE_INV_YOY": ("中国房地产开发投资累计同比", "%", "CN"),
    "CN_HOUSE_SALES": ("中国新建商品房销售面积(累计)", "万平方米", "CN"),
    "CN_HOUSE_SALES_YOY": ("中国新建商品房销售面积累计同比", "%", "CN"),
    "CN_HOUSE_SALES_AMT": ("中国新建商品房销售额(累计)", "亿元", "CN"),
    "CN_HOUSE_SALES_AMT_YOY": ("中国新建商品房销售额累计同比", "%", "CN"),
    "CN_HOUSE_NEWSTART": ("中国房屋新开工面积(累计)", "万平方米", "CN"),
    "CN_HOUSE_NEWSTART_YOY": ("中国房屋新开工面积累计同比", "%", "CN"),
    "CN_HOUSE_COMPLETE": ("中国房屋竣工面积(累计)", "万平方米", "CN"),
    "CN_HOUSE_COMPLETE_YOY": ("中国房屋竣工面积累计同比", "%", "CN"),
    "CN_HOUSE_INVENTORY": ("中国新建商品房待售面积", "万平方米", "CN"),
    "CN_HOUSE_INVENTORY_YOY": ("中国新建商品房待售面积同比", "%", "CN"),
    "CN_HOUSE_CONSTRUCT": ("中国房屋施工面积(累计)", "万平方米", "CN"),
    "CN_HOUSE_CONSTRUCT_YOY": ("中国房屋施工面积累计同比", "%", "CN"),
    "CN_SPECIAL_BOND_M": ("中国新增专项债当月发行", "亿元", "CN"),
    "CN_SPECIAL_BOND_CUM": ("中国新增专项债累计发行", "亿元", "CN"),
    "CN_LOCALBOND_NEW_M": ("中国新增地方债当月发行", "亿元", "CN"),
    "CN_LOCALBOND_NEW_CUM": ("中国新增地方债累计发行", "亿元", "CN"),
    "CN_LOCALBOND_TOTAL_CUM": ("中国地方债累计发行合计", "亿元", "CN"),
    "CN_RETAIL_M": ("中国社零总额(当月)", "亿元", "CN"),
    "CN_RETAIL_CUM": ("中国社零总额(累计)", "亿元", "CN"),
    "CN_RETAIL_YOY": ("中国社零总额同比", "%", "CN"),
    "CN_RETAIL_CUM_YOY": ("中国社零总额累计同比", "%", "CN"),
    "CN_ELEC_YOY": ("中国全社会用电量同比", "%", "CN"),
    "CN_ELEC_TOTAL": ("中国全社会用电量", "万千瓦时", "CN"),
    "CN_ELEC_IND_YOY": ("中国第二产业用电量同比", "%", "CN"),
    "CN_ELEC_SERV_YOY": ("中国第三产业用电量同比", "%", "CN"),
    "CN_ELEC_HOUSE_YOY": ("中国居民生活用电量同比", "%", "CN"),
    "CN_FREIGHT_YOY": ("中国全社会货运量同比", "%", "CN"),
    "CN_FREIGHT_RAIL_YOY": ("中国铁路货运量同比", "%", "CN"),
    "CN_FREIGHT_ROAD_YOY": ("中国公路货运量同比", "%", "CN"),
    "CN_FREIGHT_WATER_YOY": ("中国水运货运量同比", "%", "CN"),
    "CN_PORT_THROUGHPUT_YOY": ("中国沿海港口货物吞吐量同比", "%", "CN"),
    "CN_POSTAL_YOY": ("中国邮政业务总量同比", "%", "CN"),
    "CN_EXPRESS_YOY": ("中国特快专递(快递)同比", "%", "CN"),
    "CN_STOCK_FIN": ("中国股票市场募集资金(月)", "亿元", "CN"),
    "CN_IPO_FIN": ("中国IPO募集资金(月)", "亿元", "CN"),
    "CN_TAX_REV_CUM": ("中国税收收入(累计)", "亿元", "CN"),
    "CN_TAX_REV_CUM_YOY": ("中国税收收入累计同比", "%", "CN"),
    "CN_HOUSEHOLD_DEPOSIT": ("中国住户存款余额", "亿元", "CN"),
    "CN_IND_VA_YOY": ("中国规模以上工业增加值同比", "%", "CN"),
    "CN_IND_VA_CUM_YOY": ("中国规模以上工业增加值累计同比", "%", "CN"),
    "CN_RETAIL_CATERING_CUM": ("中国餐饮收入(累计)", "亿元", "CN"),
    "CN_RETAIL_CATERING_CUM_YOY": ("中国餐饮收入累计同比", "%", "CN"),
    "CN_RETAIL_GOODS_CUM": ("中国商品零售额(累计)", "亿元", "CN"),
    "CN_RETAIL_GOODS_CUM_YOY": ("中国商品零售额累计同比", "%", "CN"),
    "CN_RETAIL_EX_AUTO_CUM": ("中国除汽车以外零售额(累计)", "亿元", "CN"),
    "CN_RETAIL_EX_AUTO_CUM_YOY": ("中国除汽车以外零售额累计同比", "%", "CN"),
    "CN_RETAIL_ONLINE_CUM": ("中国网上商品零售额(累计)", "亿元", "CN"),
    "CN_RETAIL_ONLINE_CUM_YOY": ("中国网上商品零售额累计同比", "%", "CN"),
    "CN_RETAIL_GRAIN_CUM": ("中国粮油食品类零售额(累计)", "亿元", "CN"),
    "CN_RETAIL_GRAIN_CUM_YOY": ("中国粮油食品类零售额累计同比", "%", "CN"),
    "CN_RETAIL_BEVERAGE_CUM": ("中国饮料类零售额(累计)", "亿元", "CN"),
    "CN_RETAIL_BEVERAGE_CUM_YOY": ("中国饮料类零售额累计同比", "%", "CN"),
    "CN_RETAIL_TOBACCO_CUM": ("中国烟酒类零售额(累计)", "亿元", "CN"),
    "CN_RETAIL_TOBACCO_CUM_YOY": ("中国烟酒类零售额累计同比", "%", "CN"),
    "CN_RETAIL_CLOTHES_CUM": ("中国服装鞋帽针纺织品类零售额(累计)", "亿元", "CN"),
    "CN_RETAIL_CLOTHES_CUM_YOY": ("中国服装鞋帽针纺织品类零售额累计同比", "%", "CN"),
    "CN_RETAIL_COSMETIC_CUM": ("中国化妆品类零售额(累计)", "亿元", "CN"),
    "CN_RETAIL_COSMETIC_CUM_YOY": ("中国化妆品类零售额累计同比", "%", "CN"),
    "CN_RETAIL_JEWELRY_CUM": ("中国金银珠宝类零售额(累计)", "亿元", "CN"),
    "CN_RETAIL_JEWELRY_CUM_YOY": ("中国金银珠宝类零售额累计同比", "%", "CN"),
    "CN_RETAIL_DAILY_CUM": ("中国日用品类零售额(累计)", "亿元", "CN"),
    "CN_RETAIL_DAILY_CUM_YOY": ("中国日用品类零售额累计同比", "%", "CN"),
    "CN_RETAIL_APPLIANCE_CUM": ("中国家用电器音像器材类零售额(累计)", "亿元", "CN"),
    "CN_RETAIL_APPLIANCE_CUM_YOY": ("中国家用电器音像器材类零售额累计同比", "%", "CN"),
    "CN_RETAIL_AUTO_CUM": ("中国汽车类零售额(累计)", "亿元", "CN"),
    "CN_RETAIL_AUTO_CUM_YOY": ("中国汽车类零售额累计同比", "%", "CN"),
    "CN_RETAIL_OIL_CUM": ("中国石油及制品类零售额(累计)", "亿元", "CN"),
    "CN_RETAIL_OIL_CUM_YOY": ("中国石油及制品类零售额累计同比", "%", "CN"),
    "CN_IND_SOE_YOY": ("中国国有控股工业增加值同比", "%", "CN"),
    "CN_IND_PRIVATE_YOY": ("中国私营工业增加值同比", "%", "CN"),
    "CN_IND_FOREIGN_YOY": ("中国外商及港澳台工业增加值同比", "%", "CN"),
    "CN_IND_AUTO_YOY": ("中国汽车制造业增加值同比", "%", "CN"),
    "CN_IND_ELECTRONIC_YOY": ("中国电子设备制造业增加值同比", "%", "CN"),
    "CN_IND_ELEC_EQ_YOY": ("中国电气机械制造业增加值同比", "%", "CN"),
    "CN_IND_COAL_YOY": ("中国煤炭开采业增加值同比", "%", "CN"),
    "CN_IND_CHEM_YOY": ("中国化工制造业增加值同比", "%", "CN"),
    "CN_ELEC_GEN": ("中国发电量(当月)", "亿千瓦时", "CN"),
    "CN_ELEC_GEN_YOY": ("中国发电量同比", "%", "CN"),
    "CN_CRUDE_PROCESS": ("中国原油加工量(当月)", "万吨", "CN"),
    "CN_CRUDE_PROCESS_YOY": ("中国原油加工量同比", "%", "CN"),
    "CN_GDP_ABS": ("中国国内生产总值(前三季度累计)", "亿元", "CN"),
    "CN_GDP_YOY": ("中国国内生产总值同比(前三季度)", "%", "CN"),
    "CN_GDP_Q3_ABS": ("中国国内生产总值(三季度)", "亿元", "CN"),
    "CN_GDP_Q3_YOY": ("中国国内生产总值三季度同比", "%", "CN"),
    "CN_GDP_PRIMARY_ABS": ("中国第一产业增加值(前三季度)", "亿元", "CN"),
    "CN_GDP_PRIMARY_YOY": ("中国第一产业增加值同比(前三季度)", "%", "CN"),
    "CN_GDP_SECONDARY_ABS": ("中国第二产业增加值(前三季度)", "亿元", "CN"),
    "CN_GDP_SECONDARY_YOY": ("中国第二产业增加值同比(前三季度)", "%", "CN"),
    "CN_GDP_TERTIARY_ABS": ("中国第三产业增加值(前三季度)", "亿元", "CN"),
    "CN_GDP_TERTIARY_YOY": ("中国第三产业增加值同比(前三季度)", "%", "CN"),
    "CN_GDP_IND_ABS": ("中国工业增加值(前三季度)", "亿元", "CN"),
    "CN_GDP_IND_YOY": ("中国工业增加值同比(前三季度)", "%", "CN"),
    "CN_GDP_MANUFACTURING_ABS": ("中国制造业增加值(前三季度)", "亿元", "CN"),
    "CN_GDP_MANUFACTURING_YOY": ("中国制造业增加值同比(前三季度)", "%", "CN"),
    "CN_GDP_CONSTRUCTION_ABS": ("中国建筑业增加值(前三季度)", "亿元", "CN"),
    "CN_GDP_CONSTRUCTION_YOY": ("中国建筑业增加值同比(前三季度)", "%", "CN"),
    "CN_GDP_WHOLESALE_ABS": ("中国批发和零售业增加值(前三季度)", "亿元", "CN"),
    "CN_GDP_WHOLESALE_YOY": ("中国批发和零售业增加值同比(前三季度)", "%", "CN"),
    "CN_GDP_TRANSPORT_ABS": ("中国交通运输仓储邮政业增加值(前三季度)", "亿元", "CN"),
    "CN_GDP_TRANSPORT_YOY": ("中国交通运输仓储邮政业增加值同比(前三季度)", "%", "CN"),
    "CN_GDP_HOTEL_ABS": ("中国住宿和餐饮业增加值(前三季度)", "亿元", "CN"),
    "CN_GDP_HOTEL_YOY": ("中国住宿和餐饮业增加值同比(前三季度)", "%", "CN"),
    "CN_GDP_FINANCE_ABS": ("中国金融业增加值(前三季度)", "亿元", "CN"),
    "CN_GDP_FINANCE_YOY": ("中国金融业增加值同比(前三季度)", "%", "CN"),
    "CN_GDP_REALESTATE_ABS": ("中国房地产业增加值(前三季度)", "亿元", "CN"),
    "CN_GDP_REALESTATE_YOY": ("中国房地产业增加值同比(前三季度)", "%", "CN"),
    "CN_GDP_IT_ABS": ("中国信息传输软件和信息技术服务业增加值(前三季度)", "亿元", "CN"),
    "CN_GDP_IT_YOY": ("中国信息传输软件和信息技术服务业增加值同比(前三季度)", "%", "CN"),
    "CN_GDP_LEASE_ABS": ("中国租赁和商务服务业增加值(前三季度)", "亿元", "CN"),
    "CN_GDP_LEASE_YOY": ("中国租赁和商务服务业增加值同比(前三季度)", "%", "CN"),
    "CN_INCOME_ABS": ("中国全国居民人均可支配收入(前三季度累计)", "元", "CN"),
    "CN_INCOME_YOY": ("中国全国居民人均可支配收入同比(名义)", "%", "CN"),
    "CN_IND_OILGAS_YOY": ("中国石油天然气开采业增加值同比(当月)", "%", "CN"),
    "CN_IND_OILGAS_CUM_YOY": ("中国石油天然气开采业增加值同比(累计)", "%", "CN"),
    "CN_IND_FOODPROC_YOY": ("中国农副食品加工业增加值同比(当月)", "%", "CN"),
    "CN_IND_FOODPROC_CUM_YOY": ("中国农副食品加工业增加值同比(累计)", "%", "CN"),
    "CN_IND_FOOD_YOY": ("中国食品制造业增加值同比(当月)", "%", "CN"),
    "CN_IND_FOOD_CUM_YOY": ("中国食品制造业增加值同比(累计)", "%", "CN"),
    "CN_IND_BEVERAGE_YOY": ("中国酒饮料和精制茶制造业增加值同比(当月)", "%", "CN"),
    "CN_IND_BEVERAGE_CUM_YOY": ("中国酒饮料和精制茶制造业增加值同比(累计)", "%", "CN"),
    "CN_IND_TEXTILE_YOY": ("中国纺织业增加值同比(当月)", "%", "CN"),
    "CN_IND_TEXTILE_CUM_YOY": ("中国纺织业增加值同比(累计)", "%", "CN"),
    "CN_IND_PHARMA_YOY": ("中国医药制造业增加值同比(当月)", "%", "CN"),
    "CN_IND_PHARMA_CUM_YOY": ("中国医药制造业增加值同比(累计)", "%", "CN"),
    "CN_IND_RUBBER_YOY": ("中国橡胶和塑料制品业增加值同比(当月)", "%", "CN"),
    "CN_IND_RUBBER_CUM_YOY": ("中国橡胶和塑料制品业增加值同比(累计)", "%", "CN"),
    "CN_IND_BUILDING_YOY": ("中国非金属矿物制品业增加值同比(当月)", "%", "CN"),
    "CN_IND_BUILDING_CUM_YOY": ("中国非金属矿物制品业增加值同比(累计)", "%", "CN"),
    "CN_IND_STEEL_YOY": ("中国黑色金属冶炼和压延加工业增加值同比(当月)", "%", "CN"),
    "CN_IND_STEEL_CUM_YOY": ("中国黑色金属冶炼和压延加工业增加值同比(累计)", "%", "CN"),
    "CN_IND_NONFERROUS_YOY": ("中国有色金属冶炼和压延加工业增加值同比(当月)", "%", "CN"),
    "CN_IND_NONFERROUS_CUM_YOY": ("中国有色金属冶炼和压延加工业增加值同比(累计)", "%", "CN"),
    "CN_IND_METALPROD_YOY": ("中国金属制品业增加值同比(当月)", "%", "CN"),
    "CN_IND_METALPROD_CUM_YOY": ("中国金属制品业增加值同比(累计)", "%", "CN"),
    "CN_IND_GENERAL_EQ_YOY": ("中国通用设备制造业增加值同比(当月)", "%", "CN"),
    "CN_IND_GENERAL_EQ_CUM_YOY": ("中国通用设备制造业增加值同比(累计)", "%", "CN"),
    "CN_IND_SPECIAL_EQ_YOY": ("中国专用设备制造业增加值同比(当月)", "%", "CN"),
    "CN_IND_SPECIAL_EQ_CUM_YOY": ("中国专用设备制造业增加值同比(累计)", "%", "CN"),
    "CN_IND_RAILSHIP_YOY": ("中国铁路船舶航空航天设备制造业增加值同比(当月)", "%", "CN"),
    "CN_IND_RAILSHIP_CUM_YOY": ("中国铁路船舶航空航天设备制造业增加值同比(累计)", "%", "CN"),
    "CN_IND_ELEC_POWER_YOY": ("中国电力热力生产和供应业增加值同比(当月)", "%", "CN"),
    "CN_IND_ELEC_POWER_CUM_YOY": ("中国电力热力生产和供应业增加值同比(累计)", "%", "CN"),
    "CN_IND_AUTO_CUM_YOY": ("中国汽车制造业增加值同比(累计)", "%", "CN"),
    "CN_IND_ELECTRONIC_CUM_YOY": ("中国计算机通信电子设备制造业增加值同比(累计)", "%", "CN"),
    "CN_IND_ELEC_EQ_CUM_YOY": ("中国电气机械和器材制造业增加值同比(累计)", "%", "CN"),
    "CN_IND_COAL_CUM_YOY": ("中国煤炭开采和洗选业增加值同比(累计)", "%", "CN"),
    "CN_IND_CHEM_CUM_YOY": ("中国化学原料和化学制品制造业增加值同比(累计)", "%", "CN"),
    "CN_UNEMP_1624": ("中国城镇16-24岁劳动力失业率(不含在校生)", "%", "CN"),
    "CN_UNEMP_2529": ("中国城镇25-29岁劳动力失业率(不含在校生)", "%", "CN"),
    "CN_UNEMP_3059": ("中国城镇30-59岁劳动力失业率(不含在校生)", "%", "CN"),
    "CN_CONFIDENCE": ("中国消费者信心指数", "指数", "CN"),
    "CN_CONFIDENCE_SATIS": ("中国消费者满意指数", "指数", "CN"),
    "CN_CONFIDENCE_EXPECT": ("中国消费者预期指数", "指数", "CN"),
    "CN_CONFIDENCE_YOY": ("中国消费者信心指数同比", "%", "CN"),
    "CN_SENTIMENT": ("中国社会情绪(新闻词频)", "指数", "CN"),
    "CN_CITY_CC_POI_chaoyang_total": ("长春朝阳区POI密度(综合)", "个/km²", "CN"),
    "CN_CITY_CC_POI_chaoyang_food": ("长春朝阳区POI密度(餐饮)", "个/km²", "CN"),
    "CN_CITY_CC_POI_chaoyang_shop": ("长春朝阳区POI密度(零售)", "个/km²", "CN"),
    "CN_CITY_CC_POI_nanguan_total": ("长春南关区POI密度(综合)", "个/km²", "CN"),
    "CN_CITY_CC_POI_nanguan_food": ("长春南关区POI密度(餐饮)", "个/km²", "CN"),
    "CN_CITY_CC_POI_nanguan_shop": ("长春南关区POI密度(零售)", "个/km²", "CN"),
    "CN_CITY_CC_POI_kuancheng_total": ("长春宽城区POI密度(综合)", "个/km²", "CN"),
    "CN_CITY_CC_POI_kuancheng_food": ("长春宽城区POI密度(餐饮)", "个/km²", "CN"),
    "CN_CITY_CC_POI_kuancheng_shop": ("长春宽城区POI密度(零售)", "个/km²", "CN"),
    "CN_CITY_CC_POI_erdao_total": ("长春二道区POI密度(综合)", "个/km²", "CN"),
    "CN_CITY_CC_POI_erdao_food": ("长春二道区POI密度(餐饮)", "个/km²", "CN"),
    "CN_CITY_CC_POI_erdao_shop": ("长春二道区POI密度(零售)", "个/km²", "CN"),
    "CN_CITY_CC_POI_lvyuan_total": ("长春绿园区POI密度(综合)", "个/km²", "CN"),
    "CN_CITY_CC_POI_lvyuan_food": ("长春绿园区POI密度(餐饮)", "个/km²", "CN"),
    "CN_CITY_CC_POI_lvyuan_shop": ("长春绿园区POI密度(零售)", "个/km²", "CN"),
    "CN_CITY_CC_HOUSEPRICE": ("长春新房房价同比", "指数", "CN"),
    "CN_CITY_CC_HOUSEPRICE_M": ("长春新房房价环比", "指数", "CN"),
    "CN_CITY_CC_HOUSEPRICE_2ND": ("长春二手房价同比", "指数", "CN"),
    "CN_CITY_CC_HOUSEPRICE_2ND_M": ("长春二手房价环比", "指数", "CN"),
    "CN_CITY_SY_HOUSE_NEW_YOY": ("中国沈阳新房房价同比", "指数", "CN"),
    "CN_CITY_SY_HOUSE_2ND_YOY": ("中国沈阳二手房价同比", "指数", "CN"),
    "CN_CITY_HARB_HOUSE_NEW_YOY": ("中国哈尔滨新房房价同比", "指数", "CN"),
    "CN_CITY_HARB_HOUSE_2ND_YOY": ("中国哈尔滨二手房价同比", "指数", "CN"),
    "CN_CITY_URUMQI_HOUSE_NEW_YOY": ("中国乌鲁木齐新房房价同比", "指数", "CN"),
    "CN_CITY_URUMQI_HOUSE_2ND_YOY": ("中国乌鲁木齐二手房价同比", "指数", "CN"),
    "CN_PROV_LN_GDP": ("中国辽宁地区生产总值", "亿元", "CN"),
    "CN_PROV_LN_GDP_YOY": ("中国辽宁地区生产总值同比", "%", "CN"),
    "CN_PROV_LN_FISCAL": ("中国辽宁一般公共预算收入", "亿元", "CN"),
    "CN_PROV_LN_FISCAL_YOY": ("中国辽宁一般公共预算收入同比", "%", "CN"),
    "CN_PROV_LN_POP": ("中国辽宁年末常住人口", "万人", "CN"),
    "CN_PROV_LN_RETAIL": ("中国辽宁社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_LN_RETAIL_YOY": ("中国辽宁社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_HLJ_GDP": ("中国黑龙江地区生产总值", "亿元", "CN"),
    "CN_PROV_HLJ_GDP_YOY": ("中国黑龙江地区生产总值同比", "%", "CN"),
    "CN_PROV_HLJ_FISCAL": ("中国黑龙江一般公共预算收入", "亿元", "CN"),
    "CN_PROV_HLJ_FISCAL_YOY": ("中国黑龙江一般公共预算收入同比", "%", "CN"),
    "CN_PROV_HLJ_POP": ("中国黑龙江年末常住人口", "万人", "CN"),
    "CN_PROV_HLJ_RETAIL": ("中国黑龙江社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_HLJ_RETAIL_YOY": ("中国黑龙江社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_JL_GDP": ("中国吉林地区生产总值", "亿元", "CN"),
    "CN_PROV_JL_GDP_YOY": ("中国吉林地区生产总值同比", "%", "CN"),
    "CN_PROV_JL_FISCAL": ("中国吉林一般公共预算收入", "亿元", "CN"),
    "CN_PROV_JL_FISCAL_YOY": ("中国吉林一般公共预算收入同比", "%", "CN"),
    "CN_PROV_JL_POP": ("中国吉林年末常住人口", "万人", "CN"),
    "CN_PROV_JL_RETAIL": ("中国吉林社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_JL_RETAIL_YOY": ("中国吉林社会消费品零售总额同比", "%", "CN"),
    "CN_CITY_CC_GDP": ("长春市地区生产总值", "亿元", "CN"),
    "CN_CITY_CC_GDP_YOY": ("长春市地区生产总值同比", "%", "CN"),
    "CN_CITY_CC_POP": ("长春市年末常住人口", "万人", "CN"),
    "CN_CITY_CC_RETAIL": ("长春市社会消费品零售总额", "亿元", "CN"),
    "CN_CITY_CC_RETAIL_YOY": ("长春市社会消费品零售总额同比", "%", "CN"),
    "CN_CITY_CC_INCOME": ("长春市城镇居民人均可支配收入", "元", "CN"),
    "CN_CITY_CC_INCOME_ALL": ("长春市居民人均可支配收入", "元", "CN"),
    "CN_PROV_XJ_GDP": ("中国新疆地区生产总值", "亿元", "CN"),
    "CN_PROV_XJ_GDP_YOY": ("中国新疆地区生产总值同比", "%", "CN"),
    "CN_PROV_XJ_FISCAL": ("中国新疆一般公共预算收入", "亿元", "CN"),
    "CN_PROV_XJ_FISCAL_YOY": ("中国新疆一般公共预算收入同比", "%", "CN"),
    "CN_PROV_XJ_POP": ("中国新疆年末常住人口", "万人", "CN"),
    "CN_PROV_XJ_RETAIL": ("中国新疆社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_XJ_RETAIL_YOY": ("中国新疆社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_SH_GDP": ("中国上海地区生产总值", "亿元", "CN"),
    "CN_PROV_SH_GDP_YOY": ("中国上海地区生产总值同比", "%", "CN"),
    "CN_PROV_SH_FISCAL": ("中国上海一般公共预算收入", "亿元", "CN"),
    "CN_PROV_SH_FISCAL_YOY": ("中国上海一般公共预算收入同比", "%", "CN"),
    "CN_PROV_SH_POP": ("中国上海年末常住人口", "万人", "CN"),
    "CN_PROV_SH_RETAIL": ("中国上海社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_SH_RETAIL_YOY": ("中国上海社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_ZJ_GDP": ("中国浙江地区生产总值", "亿元", "CN"),
    "CN_PROV_ZJ_GDP_YOY": ("中国浙江地区生产总值同比", "%", "CN"),
    "CN_PROV_ZJ_FISCAL": ("中国浙江一般公共预算收入", "亿元", "CN"),
    "CN_PROV_ZJ_FISCAL_YOY": ("中国浙江一般公共预算收入同比", "%", "CN"),
    "CN_PROV_ZJ_POP": ("中国浙江年末常住人口", "万人", "CN"),
    "CN_PROV_ZJ_RETAIL": ("中国浙江社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_ZJ_RETAIL_YOY": ("中国浙江社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_BJ_GDP": ("中国北京地区生产总值", "亿元", "CN"),
    "CN_PROV_BJ_GDP_YOY": ("中国北京地区生产总值同比", "%", "CN"),
    "CN_PROV_BJ_FISCAL": ("中国北京一般公共预算收入", "亿元", "CN"),
    "CN_PROV_BJ_FISCAL_YOY": ("中国北京一般公共预算收入同比", "%", "CN"),
    "CN_PROV_BJ_POP": ("中国北京年末常住人口", "万人", "CN"),
    "CN_PROV_BJ_RETAIL": ("中国北京社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_BJ_RETAIL_YOY": ("中国北京社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_HEB_GDP": ("中国河北地区生产总值", "亿元", "CN"),
    "CN_PROV_HEB_GDP_YOY": ("中国河北地区生产总值同比", "%", "CN"),
    "CN_PROV_HEB_FISCAL": ("中国河北一般公共预算收入", "亿元", "CN"),
    "CN_PROV_HEB_FISCAL_YOY": ("中国河北一般公共预算收入同比", "%", "CN"),
    "CN_PROV_HEB_POP": ("中国河北年末常住人口", "万人", "CN"),
    "CN_PROV_HEB_RETAIL": ("中国河北社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_HEB_RETAIL_YOY": ("中国河北社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_FJ_GDP": ("中国福建地区生产总值", "亿元", "CN"),
    "CN_PROV_FJ_GDP_YOY": ("中国福建地区生产总值同比", "%", "CN"),
    "CN_PROV_FJ_FISCAL": ("中国福建一般公共预算收入", "亿元", "CN"),
    "CN_PROV_FJ_FISCAL_YOY": ("中国福建一般公共预算收入同比", "%", "CN"),
    "CN_PROV_FJ_POP": ("中国福建年末常住人口", "万人", "CN"),
    "CN_PROV_FJ_RETAIL": ("中国福建社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_FJ_RETAIL_YOY": ("中国福建社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_CQ_GDP": ("中国重庆地区生产总值", "亿元", "CN"),
    "CN_PROV_CQ_GDP_YOY": ("中国重庆地区生产总值同比", "%", "CN"),
    "CN_PROV_CQ_FISCAL": ("中国重庆一般公共预算收入", "亿元", "CN"),
    "CN_PROV_CQ_FISCAL_YOY": ("中国重庆一般公共预算收入同比", "%", "CN"),
    "CN_PROV_CQ_POP": ("中国重庆年末常住人口", "万人", "CN"),
    "CN_PROV_CQ_RETAIL": ("中国重庆社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_CQ_RETAIL_YOY": ("中国重庆社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_HEN_GDP": ("中国河南地区生产总值", "亿元", "CN"),
    "CN_PROV_HEN_GDP_YOY": ("中国河南地区生产总值同比", "%", "CN"),
    "CN_PROV_HEN_FISCAL": ("中国河南一般公共预算收入", "亿元", "CN"),
    "CN_PROV_HEN_FISCAL_YOY": ("中国河南一般公共预算收入同比", "%", "CN"),
    "CN_PROV_HEN_POP": ("中国河南年末常住人口", "万人", "CN"),
    "CN_PROV_HEN_RETAIL": ("中国河南社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_HEN_RETAIL_YOY": ("中国河南社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_HUB_GDP": ("中国湖北地区生产总值", "亿元", "CN"),
    "CN_PROV_HUB_GDP_YOY": ("中国湖北地区生产总值同比", "%", "CN"),
    "CN_PROV_HUB_FISCAL": ("中国湖北一般公共预算收入", "亿元", "CN"),
    "CN_PROV_HUB_FISCAL_YOY": ("中国湖北一般公共预算收入同比", "%", "CN"),
    "CN_PROV_HUB_POP": ("中国湖北年末常住人口", "万人", "CN"),
    "CN_PROV_HUB_RETAIL": ("中国湖北社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_HUB_RETAIL_YOY": ("中国湖北社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_SD_GDP": ("中国山东地区生产总值", "亿元", "CN"),
    "CN_PROV_SD_GDP_YOY": ("中国山东地区生产总值同比", "%", "CN"),
    "CN_PROV_SD_FISCAL": ("中国山东一般公共预算收入", "亿元", "CN"),
    "CN_PROV_SD_FISCAL_YOY": ("中国山东一般公共预算收入同比", "%", "CN"),
    "CN_PROV_SD_POP": ("中国山东年末常住人口", "万人", "CN"),
    "CN_PROV_SD_RETAIL": ("中国山东社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_SD_RETAIL_YOY": ("中国山东社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_GX_GDP": ("中国广西地区生产总值", "亿元", "CN"),
    "CN_PROV_GX_GDP_YOY": ("中国广西地区生产总值同比", "%", "CN"),
    "CN_PROV_GX_FISCAL": ("中国广西一般公共预算收入", "亿元", "CN"),
    "CN_PROV_GX_FISCAL_YOY": ("中国广西一般公共预算收入同比", "%", "CN"),
    "CN_PROV_GX_POP": ("中国广西年末常住人口", "万人", "CN"),
    "CN_PROV_GX_RETAIL": ("中国广西社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_GX_RETAIL_YOY": ("中国广西社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_HAN_GDP": ("中国海南地区生产总值", "亿元", "CN"),
    "CN_PROV_HAN_GDP_YOY": ("中国海南地区生产总值同比", "%", "CN"),
    "CN_PROV_HAN_FISCAL": ("中国海南一般公共预算收入", "亿元", "CN"),
    "CN_PROV_HAN_FISCAL_YOY": ("中国海南一般公共预算收入同比", "%", "CN"),
    "CN_PROV_HAN_POP": ("中国海南年末常住人口", "万人", "CN"),
    "CN_PROV_HAN_RETAIL": ("中国海南社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_HAN_RETAIL_YOY": ("中国海南社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_YN_GDP": ("中国云南地区生产总值", "亿元", "CN"),
    "CN_PROV_YN_GDP_YOY": ("中国云南地区生产总值同比", "%", "CN"),
    "CN_PROV_YN_FISCAL": ("中国云南一般公共预算收入", "亿元", "CN"),
    "CN_PROV_YN_FISCAL_YOY": ("中国云南一般公共预算收入同比", "%", "CN"),
    "CN_PROV_YN_POP": ("中国云南年末常住人口", "万人", "CN"),
    "CN_PROV_YN_RETAIL": ("中国云南社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_YN_RETAIL_YOY": ("中国云南社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_XZ_GDP": ("中国西藏地区生产总值", "亿元", "CN"),
    "CN_PROV_XZ_GDP_YOY": ("中国西藏地区生产总值同比", "%", "CN"),
    "CN_PROV_XZ_FISCAL": ("中国西藏一般公共预算收入", "亿元", "CN"),
    "CN_PROV_XZ_FISCAL_YOY": ("中国西藏一般公共预算收入同比", "%", "CN"),
    "CN_PROV_XZ_POP": ("中国西藏年末常住人口", "万人", "CN"),
    "CN_PROV_XZ_RETAIL": ("中国西藏社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_XZ_RETAIL_YOY": ("中国西藏社会消费品零售总额同比", "%", "CN"),
    "CN_CITY_CC_RENT": ("长春市整租平均租金", "元/月", "CN"),
    "CN_CITY_CC_RENT_MED": ("长春市整租租金中位数", "元/月", "CN"),
    "CN_LOCALBOND_TOTAL_M": ("中国地方债当月发行合计", "亿元", "CN"),
    "CN_EXPORT": ("中国出口额(当月)", "亿美元", "CN"),
    "CN_IMPORT": ("中国进口额(当月)", "亿美元", "CN"),
    "CN_TRADE_BAL": ("中国贸易差额(当月)", "亿美元", "CN"),
    "CN_EXPORT_CUM_YOY": ("中国出口额累计同比", "%", "CN"),
    "CN_IMPORT_CUM_YOY": ("中国进口额累计同比", "%", "CN"),
    "CN_HOUSE_NEW_L1": ("70城新房一线同比", "%", "CN"),
    "CN_HOUSE_NEW_L2": ("70城新房二线同比", "%", "CN"),
    "CN_HOUSE_NEW_L3": ("70城新房三线同比", "%", "CN"),
    "CN_HOUSE_OLD_L1": ("70城二手一线同比", "%", "CN"),
    "CN_HOUSE_OLD_L2": ("70城二手二线同比", "%", "CN"),
    "CN_HOUSE_OLD_L3": ("70城二手三线同比", "%", "CN"),
    "CN_REALESTATE_IDX": ("中国国房景气指数", "点", "CN"),
    "CN_PROV_JS_GDP": ("中国江苏地区生产总值", "亿元", "CN"),
    "CN_PROV_JS_GDP_YOY": ("中国江苏地区生产总值同比", "%", "CN"),
    "CN_PROV_JS_FISCAL": ("中国江苏一般公共预算收入", "亿元", "CN"),
    "CN_PROV_JS_FISCAL_YOY": ("中国江苏一般公共预算收入同比", "%", "CN"),
    "CN_PROV_JS_POP": ("中国江苏年末常住人口", "万人", "CN"),
    "CN_PROV_JS_RETAIL": ("中国江苏社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_JS_RETAIL_YOY": ("中国江苏社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_GD_GDP": ("中国广东地区生产总值", "亿元", "CN"),
    "CN_PROV_GD_GDP_YOY": ("中国广东地区生产总值同比", "%", "CN"),
    "CN_PROV_GD_FISCAL": ("中国广东一般公共预算收入", "亿元", "CN"),
    "CN_PROV_GD_FISCAL_YOY": ("中国广东一般公共预算收入同比", "%", "CN"),
    "CN_PROV_GD_POP": ("中国广东年末常住人口", "万人", "CN"),
    "CN_PROV_GD_RETAIL": ("中国广东社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_GD_RETAIL_YOY": ("中国广东社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_TJ_GDP": ("中国天津地区生产总值", "亿元", "CN"),
    "CN_PROV_TJ_GDP_YOY": ("中国天津地区生产总值同比", "%", "CN"),
    "CN_PROV_TJ_FISCAL": ("中国天津一般公共预算收入", "亿元", "CN"),
    "CN_PROV_TJ_FISCAL_YOY": ("中国天津一般公共预算收入同比", "%", "CN"),
    "CN_PROV_TJ_POP": ("中国天津年末常住人口", "万人", "CN"),
    "CN_PROV_TJ_RETAIL": ("中国天津社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_TJ_RETAIL_YOY": ("中国天津社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_AH_GDP": ("中国安徽地区生产总值", "亿元", "CN"),
    "CN_PROV_AH_GDP_YOY": ("中国安徽地区生产总值同比", "%", "CN"),
    "CN_PROV_AH_FISCAL": ("中国安徽一般公共预算收入", "亿元", "CN"),
    "CN_PROV_AH_FISCAL_YOY": ("中国安徽一般公共预算收入同比", "%", "CN"),
    "CN_PROV_AH_POP": ("中国安徽年末常住人口", "万人", "CN"),
    "CN_PROV_AH_RETAIL": ("中国安徽社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_AH_RETAIL_YOY": ("中国安徽社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_JX_GDP": ("中国江西地区生产总值", "亿元", "CN"),
    "CN_PROV_JX_GDP_YOY": ("中国江西地区生产总值同比", "%", "CN"),
    "CN_PROV_JX_FISCAL": ("中国江西一般公共预算收入", "亿元", "CN"),
    "CN_PROV_JX_FISCAL_YOY": ("中国江西一般公共预算收入同比", "%", "CN"),
    "CN_PROV_JX_POP": ("中国江西年末常住人口", "万人", "CN"),
    "CN_PROV_JX_RETAIL": ("中国江西社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_JX_RETAIL_YOY": ("中国江西社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_HUN_GDP": ("中国湖南地区生产总值", "亿元", "CN"),
    "CN_PROV_HUN_GDP_YOY": ("中国湖南地区生产总值同比", "%", "CN"),
    "CN_PROV_HUN_FISCAL": ("中国湖南一般公共预算收入", "亿元", "CN"),
    "CN_PROV_HUN_FISCAL_YOY": ("中国湖南一般公共预算收入同比", "%", "CN"),
    "CN_PROV_HUN_POP": ("中国湖南年末常住人口", "万人", "CN"),
    "CN_PROV_HUN_RETAIL": ("中国湖南社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_HUN_RETAIL_YOY": ("中国湖南社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_SN_GDP": ("中国陕西地区生产总值", "亿元", "CN"),
    "CN_PROV_SN_GDP_YOY": ("中国陕西地区生产总值同比", "%", "CN"),
    "CN_PROV_SN_FISCAL": ("中国陕西一般公共预算收入", "亿元", "CN"),
    "CN_PROV_SN_FISCAL_YOY": ("中国陕西一般公共预算收入同比", "%", "CN"),
    "CN_PROV_SN_POP": ("中国陕西年末常住人口", "万人", "CN"),
    "CN_PROV_SN_RETAIL": ("中国陕西社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_SN_RETAIL_YOY": ("中国陕西社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_SC_GDP": ("中国四川地区生产总值", "亿元", "CN"),
    "CN_PROV_SC_GDP_YOY": ("中国四川地区生产总值同比", "%", "CN"),
    "CN_PROV_SC_FISCAL": ("中国四川一般公共预算收入", "亿元", "CN"),
    "CN_PROV_SC_FISCAL_YOY": ("中国四川一般公共预算收入同比", "%", "CN"),
    "CN_PROV_SC_POP": ("中国四川年末常住人口", "万人", "CN"),
    "CN_PROV_SC_RETAIL": ("中国四川社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_SC_RETAIL_YOY": ("中国四川社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_SX_GDP": ("中国山西地区生产总值", "亿元", "CN"),
    "CN_PROV_SX_GDP_YOY": ("中国山西地区生产总值同比", "%", "CN"),
    "CN_PROV_SX_FISCAL": ("中国山西一般公共预算收入", "亿元", "CN"),
    "CN_PROV_SX_FISCAL_YOY": ("中国山西一般公共预算收入同比", "%", "CN"),
    "CN_PROV_SX_POP": ("中国山西年末常住人口", "万人", "CN"),
    "CN_PROV_SX_RETAIL": ("中国山西社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_SX_RETAIL_YOY": ("中国山西社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_GS_GDP": ("中国甘肃地区生产总值", "亿元", "CN"),
    "CN_PROV_GS_GDP_YOY": ("中国甘肃地区生产总值同比", "%", "CN"),
    "CN_PROV_GS_FISCAL": ("中国甘肃一般公共预算收入", "亿元", "CN"),
    "CN_PROV_GS_FISCAL_YOY": ("中国甘肃一般公共预算收入同比", "%", "CN"),
    "CN_PROV_GS_POP": ("中国甘肃年末常住人口", "万人", "CN"),
    "CN_PROV_GS_RETAIL": ("中国甘肃社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_GS_RETAIL_YOY": ("中国甘肃社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_NM_GDP": ("中国内蒙古地区生产总值", "亿元", "CN"),
    "CN_PROV_NM_GDP_YOY": ("中国内蒙古地区生产总值同比", "%", "CN"),
    "CN_PROV_NM_FISCAL": ("中国内蒙古一般公共预算收入", "亿元", "CN"),
    "CN_PROV_NM_FISCAL_YOY": ("中国内蒙古一般公共预算收入同比", "%", "CN"),
    "CN_PROV_NM_POP": ("中国内蒙古年末常住人口", "万人", "CN"),
    "CN_PROV_NM_RETAIL": ("中国内蒙古社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_NM_RETAIL_YOY": ("中国内蒙古社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_GZ_GDP": ("中国贵州地区生产总值", "亿元", "CN"),
    "CN_PROV_GZ_GDP_YOY": ("中国贵州地区生产总值同比", "%", "CN"),
    "CN_PROV_GZ_FISCAL": ("中国贵州一般公共预算收入", "亿元", "CN"),
    "CN_PROV_GZ_FISCAL_YOY": ("中国贵州一般公共预算收入同比", "%", "CN"),
    "CN_PROV_GZ_POP": ("中国贵州年末常住人口", "万人", "CN"),
    "CN_PROV_GZ_RETAIL": ("中国贵州社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_GZ_RETAIL_YOY": ("中国贵州社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_NX_GDP": ("中国宁夏地区生产总值", "亿元", "CN"),
    "CN_PROV_NX_GDP_YOY": ("中国宁夏地区生产总值同比", "%", "CN"),
    "CN_PROV_NX_FISCAL": ("中国宁夏一般公共预算收入", "亿元", "CN"),
    "CN_PROV_NX_FISCAL_YOY": ("中国宁夏一般公共预算收入同比", "%", "CN"),
    "CN_PROV_NX_POP": ("中国宁夏年末常住人口", "万人", "CN"),
    "CN_PROV_NX_RETAIL": ("中国宁夏社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_NX_RETAIL_YOY": ("中国宁夏社会消费品零售总额同比", "%", "CN"),
    "CN_PROV_QH_GDP": ("中国青海地区生产总值", "亿元", "CN"),
    "CN_PROV_QH_GDP_YOY": ("中国青海地区生产总值同比", "%", "CN"),
    "CN_PROV_QH_FISCAL": ("中国青海一般公共预算收入", "亿元", "CN"),
    "CN_PROV_QH_FISCAL_YOY": ("中国青海一般公共预算收入同比", "%", "CN"),
    "CN_PROV_QH_POP": ("中国青海年末常住人口", "万人", "CN"),
    "CN_PROV_QH_RETAIL": ("中国青海社会消费品零售总额", "亿元", "CN"),
    "CN_PROV_QH_RETAIL_YOY": ("中国青海社会消费品零售总额同比", "%", "CN"),
}


# ---------- 基础设施 ----------

def _fresh(date_str, days):
    """date 是否在近 days 天内（date 形如 'YYYY-MM-DD' 或完整时间串）。"""
    try:
        d = datetime.datetime.strptime(str(date_str)[:10], "%Y-%m-%d").date()
        return d >= datetime.date.today() - datetime.timedelta(days=days)
    except ValueError:
        return False


def get_macro_series(series_id, days=90, limit=400):
    """单序列最近 days 天（升序，最多 limit 条）。返回 {name, unit, source, points}。"""
    cutoff = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    conn = _pkg().get_conn()
    rows = conn.execute(
        "SELECT date, value, name, unit, source FROM macro_series "
        "WHERE series_id=? AND date>=? ORDER BY date LIMIT ?",
        (series_id, cutoff, limit)).fetchall()
    if not rows:
        return {"series_id": series_id, "points": [], "error": "无数据"}
    r0 = rows[-1]
    return {"series_id": series_id, "name": r0["name"], "unit": r0["unit"],
            "source": r0["source"],
            "points": [[r["date"], r["value"]] for r in rows]}


def get_series_full(series_id, max_points=30000):
    """单序列全量升序到最新（供周期推导/历史节点取数，不受 400 限制）。
    取最近 max_points 点后反转；value 非 NULL。返回 {name, unit, points}。"""
    conn = _pkg().get_conn()
    rows = conn.execute(
        "SELECT date, value, name, unit FROM macro_series WHERE series_id=? "
        "AND value IS NOT NULL ORDER BY date DESC LIMIT ?",
        (series_id, max_points)).fetchall()
    if not rows:
        return {"series_id": series_id, "points": [], "error": "无数据"}
    rows.reverse()
    return {"series_id": series_id, "name": rows[-1]["name"], "unit": rows[-1]["unit"],
            "points": [[r["date"], r["value"]] for r in rows]}



def get_real_rate(max_age_days=10):
    """实际利率（黄金定价锚）：优先 DFII10（TIPS 直接给出，近 max_age_days 天内
    视为有效）；否则名义 10Y（DGS10，缺失回退东财 US_YLD_10Y）减 T10YIE 推算。
    缺真值返回 real_rate=None 并写明缺什么，绝不估算（fail-closed）。"""
    conn = _pkg().get_conn()

    def last(sid):
        r = conn.execute(
            "SELECT date, value FROM macro_series WHERE series_id=? "
            "AND value IS NOT NULL ORDER BY date DESC LIMIT 1", (sid,)).fetchone()
        return (r["date"], r["value"]) if r else (None, None)

    d_ii, v_ii = last("DFII10")
    if v_ii is not None and _fresh(d_ii, max_age_days):
        return {"real_rate": v_ii, "method": "DFII10(TIPS直接)", "date": d_ii,
                "nominal": None, "breakeven": None}
    _, v_n = last("DGS10")
    if v_n is None:
        _, v_n = last("US_YLD_10Y")
    d_b, v_b = last("T10YIE")
    if v_n is not None and v_b is not None:
        return {"real_rate": round(v_n - v_b, 3), "method": "名义10Y−盈亏平衡通胀",
                "date": d_b, "nominal": v_n, "breakeven": v_b}
    missing = []
    if v_n is None:
        missing.append("名义利率10Y")
    if v_b is None:
        missing.append("盈亏平衡通胀T10YIE")
    return {"real_rate": None, "reason": "缺 %s（不估算）" % "、".join(missing),
            "nominal": v_n, "breakeven": v_b}


def get_macro_calendar(days=7, impact=None, limit=100):
    """未来 days 天（含昨日）宏观事件，按时间升序，最多 limit 条。
    impact='high' 只看高影响；None 不过滤。"""
    conn = _pkg().get_conn()
    now = timeutil.now_local()
    start = (datetime.datetime.strptime(now, "%Y-%m-%d %H:%M:%S")
             - datetime.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    end = (datetime.datetime.strptime(now, "%Y-%m-%d %H:%M:%S")
           + datetime.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    sql = ("SELECT event_time, currency, impact, title, forecast, previous "
           "FROM macro_events WHERE event_time BETWEEN ? AND ?")
    args = [start, end]
    if impact:
        sql += " AND impact=?"
        args.append(impact)
    args.append(limit)
    rows = conn.execute(sql + " ORDER BY event_time LIMIT ?", args).fetchall()
    return {"events": [{"time": r["event_time"], "currency": r["currency"],
                        "impact": r["impact"], "title": r["title"],
                        "forecast": r["forecast"], "previous": r["previous"]}
                       for r in rows]}


def get_macro_snapshot(series_points=6):
    """宏观仪表盘（干净 dict）：各关键序列最新值+前值变化、就业分组、实际利率、近 7 日事件。
    每序列限取 series_points 个点（最新在前），单条 SQL/序列，符合限返回约定。"""
    conn = _pkg().get_conn()

    def _entries(ids):
        """批量读 series_id → {sid: {name,unit,region,latest,date,prev,delta}}；无行跳过。"""
        out = {}
        for sid, (name, unit, region) in ids.items():
            rows = conn.execute(
                "SELECT date, value FROM macro_series WHERE series_id=? "
                "ORDER BY date DESC LIMIT ?", (sid, series_points)).fetchall()
            if not rows:
                continue
            latest, prev = rows[0], (rows[1] if len(rows) > 1 else None)
            entry = {"name": name, "unit": unit, "region": region,
                     "latest": latest["value"], "date": latest["date"]}
            if prev is not None:
                entry["prev"] = prev["value"]
                if latest["value"] is not None and prev["value"] is not None:
                    entry["delta"] = round(latest["value"] - prev["value"], 3)
            out[sid] = entry
        return out

    return {"series": _entries(SNAPSHOT_IDS), "employment": _entries(EMPLOYMENT_IDS),
            "real_rate": get_real_rate(),
            "calendar_next": get_macro_calendar(days=7, limit=12),
            "updated_at": timeutil.now_local()}


def get_domestic_snapshot(series_points=6):
    """国内宏观补充（财政/FAI/外贸/地产）快照：最新值+前值变化。
    与 get_macro_snapshot 同约定；无行跳过，不伪造。"""
    conn = _pkg().get_conn()
    out = {}
    for sid, (name, unit, region) in DOMESTIC_IDS.items():
        rows = conn.execute(
            "SELECT date, value FROM macro_series WHERE series_id=? "
            "ORDER BY date DESC LIMIT ?", (sid, series_points)).fetchall()
        if not rows:
            continue
        latest, prev = rows[0], (rows[1] if len(rows) > 1 else None)
        entry = {"name": name, "unit": unit, "region": region,
                 "latest": latest["value"], "date": latest["date"]}
        if prev is not None:
            entry["prev"] = prev["value"]
            if latest["value"] is not None and prev["value"] is not None:
                entry["delta"] = round(latest["value"] - prev["value"], 3)
        out[sid] = entry
    return {"domestic": out, "updated_at": timeutil.now_local()}


def get_employment_snapshot(country="us", spark_points=40):
    """就业面板数据（按国家）：最新值+前值变化+近 spark_points 个点（供迷你走势）。

    country: 'us' | 'cn'。返回 [{"sid","name","unit","latest","date",
    "prev","delta","spark"}]，spark 为升序数值列表（可能比 spark_points 短）。
    """
    region = str(country or "").strip().upper()
    if region not in {reg for _, _, reg in EMPLOYMENT_IDS.values()}:
        region = "US"
    conn = _pkg().get_conn()
    out = []
    for sid, (name, unit, reg) in EMPLOYMENT_IDS.items():
        if reg != region:
            continue
        rows = conn.execute(
            "SELECT date, value FROM macro_series WHERE series_id=? "
            "ORDER BY date DESC LIMIT ?", (sid, spark_points)).fetchall()
        if not rows:
            continue
        latest, prev = rows[0], (rows[1] if len(rows) > 1 else None)
        entry = {"sid": sid, "name": name, "unit": unit,
                 "latest": latest["value"], "date": latest["date"],
                 "spark": [r["value"] for r in reversed(rows)
                           if r["value"] is not None]}
        if prev is not None:
            entry["prev"] = prev["value"]
            if latest["value"] is not None and prev["value"] is not None:
                entry["delta"] = round(latest["value"] - prev["value"], 3)
        out.append(entry)
    return out


def get_employment_divergence(country="us"):
    """就业分歧解读（#6/#11，typed code 非 LLM）：持续申请(CCSA) vs 初请(ICSA) 最近方向分歧。

    方向判断以持续申请(CCSA)为准：CCSA 上行 = 软化早期信号（强于初请短期改善），
    即便初请改善也不得报「韧性尚存」。方向取最近两点环比（周频）。
    返回 {divergence, icsa_direction, ccsa_direction, icsa_latest, ccsa_latest,
          direction_note, data_insufficient, anchors}；数据不足 fail-closed（mixed + 标注）。
    """
    if str(country or "").strip().upper() not in ("US", ""):
        return {"divergence": "mixed", "icsa_direction": None, "ccsa_direction": None,
                "icsa_latest": None, "ccsa_latest": None,
                "direction_note": "就业分歧仅适用于美国（ICSA/CCSA），其他地区不武断判断",
                "data_insufficient": True, "anchors": "country=%s" % country}
    conn = _pkg().get_conn()

    def _latest_two(sid):
        rows = conn.execute(
            "SELECT date, value FROM macro_series WHERE series_id=? "
            "ORDER BY date DESC LIMIT 8", (sid,)).fetchall()
        return [(r["date"], r["value"]) for r in rows if r["value"] is not None][:2]

    icsa = _latest_two("US_ICSA")
    ccsa = _latest_two("US_CCSA")
    if len(icsa) < 2 or len(ccsa) < 2:
        return {"divergence": "mixed", "icsa_direction": None, "ccsa_direction": None,
                "icsa_latest": (icsa[0][1] if icsa else None),
                "ccsa_latest": (ccsa[0][1] if ccsa else None),
                "direction_note": "就业分歧数据不足（ICSA/CCSA 缺真值），不武断判断",
                "data_insufficient": True,
                "anchors": "ICSA 点数=%d CCSA 点数=%d" % (len(icsa), len(ccsa))}

    def _direction(series):
        v_new, v_old = series[0][1], series[1][1]
        if v_new > v_old:
            return "up"
        if v_new < v_old:
            return "down"
        return "flat"

    def _classify(icsa, ccsa):
        """方向判断以 CCSA 为准，产出分歧/文案/锚点与结果 dict。"""
        dcn = {"up": "上行", "down": "下行", "flat": "走平"}
        icsa_dir = _direction(icsa)
        ccsa_dir = _direction(ccsa)
        if ccsa_dir == "up" and icsa_dir == "down":
            div = "softening_early"       # 持续申请上行 + 初请下行 = 软化早期（CCSA 为准）
        elif icsa_dir == "down" and ccsa_dir == "down":
            div = "tightening"            # 双改善
        else:
            div = "mixed"                 # 信号不一 / 走平，不武断
        # 方向文案以 CCSA 为准：CCSA 上行即软化，即便初请改善；绝不报「韧性尚存」
        if ccsa_dir == "up":
            note = "软化早期信号（持续申请上行），就业韧性转弱"
        elif ccsa_dir == "down" and icsa_dir == "down":
            note = "初请与持续申请双下行，就业需求稳健"
        elif ccsa_dir == "down":
            note = "持续申请下行但初请未同步，就业信号不一"
        else:
            note = "持续申请走平，就业信号不明朗"
        anchors = ("ICSA %s：%s→%s；CCSA %s：%s→%s（环比，方向判断以 CCSA 为准）"
                   % (dcn[icsa_dir], icsa[1][1], icsa[0][1],
                      dcn[ccsa_dir], ccsa[1][1], ccsa[0][1]))
        return {"divergence": div, "icsa_direction": icsa_dir, "ccsa_direction": ccsa_dir,
                "icsa_latest": icsa[0][1], "ccsa_latest": ccsa[0][1],
                "direction_note": note, "data_insufficient": False, "anchors": anchors}

    return _classify(icsa, ccsa)


# ---------- news_engine 用的华尔街见闻快讯 ----------

def wscn_items(limit=40):
    """华尔街见闻 全球直播（JSON，非 RSS）。title 优先，缺则取 content_text 首句。"""
    r = _pkg()._http_get(WSCN_LIVES + "?channel=global-channel&limit=%d" % max(20, limit))
    items = []
    for it in r.json().get("data", {}).get("items") or []:
        raw_title = (it.get("title") or "").strip()
        if not raw_title:
            body = re.sub(r"\s+", " ", (it.get("content_text") or "")).strip()
            raw_title = re.split(r"。|\n", body)[0] if body else ""
        raw_title = raw_title[:80]
        if not raw_title:
            continue
        ts = it.get("display_time")
        try:
            published = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(ts)))
        except (TypeError, ValueError):
            published = ""
        items.append({"title": raw_title,
                      "url": (it.get("uri") or it.get("url") or "").strip(),
                      "source": "华尔街见闻", "published": published})
        if len(items) >= limit:
            break
    return items


if __name__ == "__main__":
    print(json.dumps(ingest_macro_light(), ensure_ascii=False, indent=2))
    print(json.dumps(ingest_macro_heavy(force=True), ensure_ascii=False, indent=2))
    snap = get_macro_snapshot()
    print("快照序列数:", len(snap["series"]),
          "实际利率:", snap["real_rate"].get("real_rate"))
