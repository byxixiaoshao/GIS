-- 国内就业与产业趋势情报模块（.就业mod）表 schema
-- 原则：每条数据带 evidence_id/source/source_url/publish_date/as_of/region/industry/
--       occupation/major/status(ok|degraded|blocked)；统计口径不得混用（statistic_scope/unit）；
--       缺失标 missing/degraded；不估算、不编造（fail-closed）。
-- 引擎：SQLite（WAL），独立于 .高考mod 与 refactor_workshop。

-- 证据/来源登记（每条入库记录可溯源）
CREATE TABLE IF NOT EXISTS evidence (
  evidence_id   TEXT PRIMARY KEY,        -- sha256(源|表|row_digest)[:16]，确定性
  source        TEXT NOT NULL,           -- mohrss|miit|ndrc|moe|stats|gov|local-gov|industry-assoc|...
  source_url    TEXT,
  dataset       TEXT,                    -- 数据集/文件标识
  table_name    TEXT,                    -- 目标表
  row_digest    TEXT,                    -- 行内容指纹（去重用）
  publish_date  TEXT,                    -- 官方发布日期（YYYY-MM-DD）
  as_of         TEXT NOT NULL,           -- 数据发布时间/抓取时间
  fetched_at    TEXT NOT NULL,
  UNIQUE(source, table_name, row_digest)
);

-- 1) 就业/人才/产业政策（国务院/人社部/教育部/发改委/工信部/地方政府）
CREATE TABLE IF NOT EXISTS policy_events (
  id            INTEGER PRIMARY KEY,
  evidence_id   TEXT UNIQUE NOT NULL,
  source        TEXT NOT NULL,
  source_url    TEXT,
  publish_date  TEXT,                    -- 官方发布日期
  as_of         TEXT NOT NULL,
  title         TEXT NOT NULL,           -- 政策标题
  doc_no        TEXT,                    -- 文号（如 国发〔2025〕x号）
  policy_type   TEXT,                    -- 就业/人才/产业/技能/创业...
  level         TEXT,                    -- 国家|部委|省市
  region        TEXT,                    -- 全国|北京|广东...
  industry      TEXT,                    -- 相关产业（空=综合）
  occupation    TEXT,                    -- 相关职业（空=综合）
  summary       TEXT,                    -- 摘要（不编造，来自正文）
  key_points    TEXT,                    -- 关键措施（JSON 数组字符串，来自正文）
  status        TEXT NOT NULL DEFAULT 'ok',   -- ok|degraded|blocked
  data_quality  TEXT NOT NULL DEFAULT 'ok',   -- ok|degraded（缺发布日→degraded）
  fetched_at    TEXT NOT NULL
);

-- 2) 行业趋势（统计局/行业协会/公开报告：规模/增速/投资/景气/重点规划）
CREATE TABLE IF NOT EXISTS industry_trends (
  id            INTEGER PRIMARY KEY,
  evidence_id   TEXT UNIQUE NOT NULL,
  source        TEXT NOT NULL,
  source_url    TEXT,
  publish_date  TEXT,
  as_of         TEXT NOT NULL,
  industry      TEXT NOT NULL,           -- 行业名（如 人工智能/新能源/高端装备）
  metric        TEXT NOT NULL,           -- 规模|增速|投资|景气|利润|出口|规划目标
  period        TEXT,                    -- 统计期（如 2024年报/2025Q3/2026E）
  statistic_scope TEXT,                  -- 统计口径（如 规模以上工业企业/全行业）
  unit          TEXT,                    -- 单位（亿元/%/点/个）
  value         REAL,                    -- 数值（确定性；缺失→NULL+degraded）
  value_text    TEXT,                    -- 非数值/范围/文本值（如 ">5000"）
  region        TEXT,                    -- 全国|省|市
  summary       TEXT,
  status        TEXT NOT NULL DEFAULT 'ok',
  data_quality  TEXT NOT NULL DEFAULT 'ok',
  fetched_at    TEXT NOT NULL
);

-- 3) 职业与技能（职业分类大典/新职业/紧缺职业目录/技能需求）
CREATE TABLE IF NOT EXISTS occupation_skills (
  id            INTEGER PRIMARY KEY,
  evidence_id   TEXT UNIQUE NOT NULL,
  source        TEXT NOT NULL,
  source_url    TEXT,
  publish_date  TEXT,
  as_of         TEXT NOT NULL,
  occupation    TEXT NOT NULL,           -- 职业名称（如 人工智能训练师）
  occupation_code TEXT,                  -- 职业分类大典代码（如 4-04-05-05）
  category      TEXT,                    -- 新职业|紧缺职业|技能人才|职业分类
  skill_demand  TEXT,                    -- 技能需求描述
  region        TEXT,
  industry      TEXT,
  status        TEXT NOT NULL DEFAULT 'ok',
  data_quality  TEXT NOT NULL DEFAULT 'ok',
  fetched_at    TEXT NOT NULL
);

-- 4) 专业与就业（专业备案/审批/高校就业质量报告摘要/专业对应行业参考）
CREATE TABLE IF NOT EXISTS major_employment (
  id            INTEGER PRIMARY KEY,
  evidence_id   TEXT UNIQUE NOT NULL,
  source        TEXT NOT NULL,
  source_url    TEXT,
  publish_date  TEXT,
  as_of         TEXT NOT NULL,
  major         TEXT NOT NULL,           -- 专业名称
  major_code    TEXT,                    -- 专业代码（如 080901）
  major_type    TEXT,                    -- 本科|专科|研究生
  degree_level  TEXT,                    -- 学士|硕士|博士
  metric        TEXT,                    -- 备案|审批|就业率|薪资|对口行业
  period        TEXT,
  statistic_scope TEXT,
  unit          TEXT,
  value         REAL,
  value_text    TEXT,
  university    TEXT,                    -- 高校（就业质量报告）
  industry      TEXT,                    -- 对应行业参考
  summary       TEXT,
  status        TEXT NOT NULL DEFAULT 'ok',
  data_quality  TEXT NOT NULL DEFAULT 'ok',
  fetched_at    TEXT NOT NULL
);

-- 5) 招聘需求（国考/省考/央企国企校招公告：岗位类别与数量统计，不采集个人数据）
CREATE TABLE IF NOT EXISTS recruitment_demand (
  id            INTEGER PRIMARY KEY,
  evidence_id   TEXT UNIQUE NOT NULL,
  source        TEXT NOT NULL,
  source_url    TEXT,
  publish_date  TEXT,
  as_of         TEXT NOT NULL,
  recruit_type  TEXT NOT NULL,           -- 国考|省考|央企国企校招|事业单位
  region        TEXT,                    -- 全国|省|市
  category      TEXT,                    -- 岗位类别（如 中央机关/税务/金融）
  industry      TEXT,
  occupation    TEXT,
  positions     INTEGER,                 -- 岗位数（确定性；缺失→NULL+degraded）
  headcount     INTEGER,                 -- 招录人数
  statistic_scope TEXT,                  -- 统计口径（如 中央机关及其直属机构/全省）
  summary       TEXT,
  status        TEXT NOT NULL DEFAULT 'ok',
  data_quality  TEXT NOT NULL DEFAULT 'ok',
  fetched_at    TEXT NOT NULL
);

-- 6) 区域产业（地方重点产业/产业集群/人才补贴/产业规划）
CREATE TABLE IF NOT EXISTS regional_industry (
  id            INTEGER PRIMARY KEY,
  evidence_id   TEXT UNIQUE NOT NULL,
  source        TEXT NOT NULL,
  source_url    TEXT,
  publish_date  TEXT,
  as_of         TEXT NOT NULL,
  region        TEXT NOT NULL,           -- 省/市
  industry      TEXT NOT NULL,           -- 重点产业/集群
  metric        TEXT,                    -- 集群规模|人才补贴|规划目标|产值
  period        TEXT,
  statistic_scope TEXT,
  unit          TEXT,
  value         REAL,
  value_text    TEXT,
  policy_ref    TEXT,                    -- 相关人才/产业政策标题
  summary       TEXT,
  status        TEXT NOT NULL DEFAULT 'ok',
  data_quality  TEXT NOT NULL DEFAULT 'ok',
  fetched_at    TEXT NOT NULL
);

-- 检索索引
CREATE INDEX IF NOT EXISTS idx_policy_date ON policy_events(publish_date);
CREATE INDEX IF NOT EXISTS idx_policy_region ON policy_events(region);
CREATE INDEX IF NOT EXISTS idx_industry_name ON industry_trends(industry);
CREATE INDEX IF NOT EXISTS idx_occ_name ON occupation_skills(occupation);
CREATE INDEX IF NOT EXISTS idx_major_name ON major_employment(major);
CREATE INDEX IF NOT EXISTS idx_recruit_type ON recruitment_demand(recruit_type);
CREATE INDEX IF NOT EXISTS idx_regional_region ON regional_industry(region);

-- ============ 质量门槛改造（补数验收 v2） ============

-- 4b) 专业目录（major_catalog）：专业备案/审批（就业情报中的“专业设置/备案”，非就业质量）
CREATE TABLE IF NOT EXISTS major_catalog (
  id            INTEGER PRIMARY KEY,
  evidence_id   TEXT UNIQUE NOT NULL,
  source        TEXT NOT NULL,
  source_url    TEXT,
  publish_date  TEXT,
  as_of         TEXT NOT NULL,
  major         TEXT NOT NULL,
  major_code    TEXT,
  major_type    TEXT,                    -- 本科|专科|研究生
  degree_level  TEXT,
  university    TEXT,
  industry      TEXT,                    -- 学科门类（如 工学/理学/管理学）
  metric        TEXT,                    -- 备案|新增|撤销
  period        TEXT,
  data_year     TEXT,
  summary       TEXT,
  status        TEXT NOT NULL DEFAULT 'ok',
  data_quality  TEXT NOT NULL DEFAULT 'ok',
  fetched_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_catalog_major ON major_catalog(major);

-- 4c) 专业就业质量（major_outcome）：就业率/深造率/行业流向（就业情报核心）
CREATE TABLE IF NOT EXISTS major_outcome (
  id            INTEGER PRIMARY KEY,
  evidence_id   TEXT UNIQUE NOT NULL,
  source        TEXT NOT NULL,
  source_url    TEXT,
  publish_date  TEXT,
  as_of         TEXT NOT NULL,
  major         TEXT NOT NULL,
  major_type    TEXT,
  university    TEXT,
  metric        TEXT,                    -- 就业质量|毕业去向
  period        TEXT,                    -- 届（2024届）
  data_year     TEXT,
  statistic_scope TEXT,
  unit          TEXT,
  value         REAL,                    -- 主要指标值（就业率/落实率）
  就业率        REAL,
  深造率        REAL,
  行业流向      TEXT,                    -- 行业/就业单位去向（JSON 或文本）
  value_text    TEXT,
  summary       TEXT,
  status        TEXT NOT NULL DEFAULT 'ok',
  data_quality  TEXT NOT NULL DEFAULT 'ok',
  fetched_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outcome_major ON major_outcome(major);
CREATE INDEX IF NOT EXISTS idx_outcome_univ ON major_outcome(university);

-- 5) 跨表关联：职业↔专业↔行业（occupation_major_map）
CREATE TABLE IF NOT EXISTS occupation_major_map (
  id            INTEGER PRIMARY KEY,
  evidence_id   TEXT UNIQUE NOT NULL,
  source        TEXT NOT NULL,
  source_url    TEXT,
  as_of         TEXT NOT NULL,
  occupation    TEXT NOT NULL,
  major         TEXT,
  industry      TEXT,
  relation_type TEXT,                    -- 新职业→行业 | 职业→专业 | 专业→行业
  mapping_basis TEXT,                     -- 映射依据（官方职业标准/专业目录/新职业信息）
  confidence    TEXT DEFAULT 'medium',
  data_year     TEXT,
  status        TEXT NOT NULL DEFAULT 'ok',
  data_quality  TEXT NOT NULL DEFAULT 'ok',
  fetched_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_map_occ ON occupation_major_map(occupation);
CREATE INDEX IF NOT EXISTS idx_map_major ON occupation_major_map(major);
CREATE INDEX IF NOT EXISTS idx_map_industry ON occupation_major_map(industry);
