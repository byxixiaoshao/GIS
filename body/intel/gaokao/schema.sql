-- 高考高校数据模块（.高考mod）表 schema
-- 原则：所有分数线/计划/人数带 省份/年份/科类/批次/来源/evidence_id/as_of（约束1）
--       分数与位次分列，位次缺失 → data_quality='degraded'（约束2）
--       分类仅来自官方名单或数据集字段（约束3）
--       公告 content_hash 去重，未核实 status!='verified'（约束4）
-- 引擎：SQLite（WAL）

-- 证据/来源登记（每条入库记录可溯源）
CREATE TABLE IF NOT EXISTS evidence (
  evidence_id   TEXT PRIMARY KEY,        -- sha256(province|year|category|batch|univ_code|major_code|source|row_digest)[:16]，确定性
  source        TEXT NOT NULL,           -- gaokao-compass|gaokao-pro|official-notice|sunlight-gaokao
  source_url    TEXT,
  dataset       TEXT,                    -- 数据集/文件标识
  table_name    TEXT,                    -- 目标表
  row_digest    TEXT,                    -- 行内容指纹（去重用）
  as_of         TEXT NOT NULL,           -- 数据发布时间/抓取时间
  fetched_at    TEXT NOT NULL,
  UNIQUE(source, table_name, row_digest)
);

-- 院校投档线（历史分数线，主表）—— GaokaoCompass school-admission
CREATE TABLE IF NOT EXISTS score (
  id              INTEGER PRIMARY KEY,
  evidence_id     TEXT UNIQUE NOT NULL,
  province        TEXT NOT NULL,
  year            INTEGER NOT NULL,
  category        TEXT NOT NULL,         -- 物理类/历史类/理科/文科/综合
  batch           TEXT NOT NULL,         -- 本科批/本科一批/专科批...
  university_code TEXT,
  university_name TEXT,
  major_group     TEXT,                  -- 专业组
  subject_req     TEXT,                  -- 选科要求
  score_value     INTEGER,               -- 最低分（分数）
  rank_value      INTEGER,               -- 最低位次（位次，与分数分列）
  control_score   INTEGER,               -- 省控线
  score_diff      INTEGER,               -- 线差
  admit_count     INTEGER,               -- 录取人数
  source          TEXT NOT NULL,
  as_of           TEXT NOT NULL,
  data_quality    TEXT NOT NULL DEFAULT 'ok',   -- ok|degraded（无位次→degraded）
  verified        INTEGER NOT NULL DEFAULT 0,   -- 1=官方核实
  UNIQUE(province, year, category, batch, university_code, major_group, source)
);
CREATE INDEX IF NOT EXISTS idx_score_univ ON score(province, university_name, year);
CREATE INDEX IF NOT EXISTS idx_score_lookup ON score(province, year, category, batch, score_value);

-- 专业级录取分数 —— GaokaoCompass major-admission
CREATE TABLE IF NOT EXISTS major_score (
  id              INTEGER PRIMARY KEY,
  evidence_id     TEXT UNIQUE NOT NULL,
  province        TEXT NOT NULL,
  year            INTEGER NOT NULL,
  category        TEXT NOT NULL,
  batch           TEXT NOT NULL,
  university_code TEXT,
  university_name TEXT,
  major_group     TEXT,
  major_code      TEXT,
  major_name      TEXT,
  major_note      TEXT,
  subject_req     TEXT,
  min_score       INTEGER,
  min_rank        INTEGER,
  max_score       INTEGER,
  avg_score       INTEGER,
  admit_count     INTEGER,
  school_province TEXT,
  source          TEXT NOT NULL,
  as_of           TEXT NOT NULL,
  data_quality    TEXT NOT NULL DEFAULT 'ok',
  verified        INTEGER NOT NULL DEFAULT 0,
  UNIQUE(province, year, category, university_code, major_group, major_code, source)
);
CREATE INDEX IF NOT EXISTS idx_major_univ ON major_score(province, university_name, year);

-- 招生计划（历史招生人数）—— GaokaoCompass enrollment-plan
CREATE TABLE IF NOT EXISTS plan (
  id              INTEGER PRIMARY KEY,
  evidence_id     TEXT UNIQUE NOT NULL,
  province        TEXT NOT NULL,
  year            INTEGER NOT NULL,
  category        TEXT NOT NULL,
  batch           TEXT NOT NULL,
  university_code TEXT,
  university_name TEXT,
  major_code      TEXT,
  major_name      TEXT,
  plan_count      INTEGER,               -- 计划数（人数）
  school_province TEXT,
  source          TEXT NOT NULL,
  as_of           TEXT NOT NULL,
  data_quality    TEXT NOT NULL DEFAULT 'ok',
  verified        INTEGER NOT NULL DEFAULT 0,
  UNIQUE(province, year, category, university_code, major_code, source)
);
CREATE INDEX IF NOT EXISTS idx_plan_univ ON plan(province, university_name, year);

-- 一分一段（考生排名分布）—— GaokaoCompass score-range
CREATE TABLE IF NOT EXISTS score_range (
  id               INTEGER PRIMARY KEY,
  evidence_id      TEXT UNIQUE NOT NULL,
  province         TEXT NOT NULL,
  year             INTEGER NOT NULL,
  category         TEXT,
  batch            TEXT,
  control_score    INTEGER,
  score            INTEGER,
  score_range      TEXT,
  segment_count    INTEGER,
  cumulative_count INTEGER,              -- 累计人数（≈位次）
  rank_range       TEXT,
  source           TEXT NOT NULL,
  as_of            TEXT NOT NULL,
  UNIQUE(province, year, category, score, source)
);
-- 冗余索引已移除（idx_sr 与 idx_range_pyc_score 同列，删除；见存储优化记录）

-- 高校分类 —— 标签必须来自官方名单或数据集字段（约束3）
CREATE TABLE IF NOT EXISTS university (
  id                   INTEGER PRIMARY KEY,
  evidence_id          TEXT UNIQUE NOT NULL,
  university_code      TEXT,
  national_code        TEXT,             -- 教育部5位国标码（跨省稳定，如 10001=北京大学）
  university_name      TEXT NOT NULL UNIQUE,
  province             TEXT,             -- 学校所在省份
  nature               TEXT,             -- 公办|民办（数据集字段）
  is_985               INTEGER,          -- 0/1（数据集字段）
  is_211               INTEGER,          -- 0/1（数据集字段）
  is_double_first_class INTEGER,         -- 双一流 0/1（教育部官方名单）
  school_type          TEXT,             -- 院校类型：综合/理工/师范...（教育部名单）
  affiliation          TEXT,             -- 隶属：教育部/省属/工信部...（教育部名单）
  level_official       TEXT,             -- 官方层次（本科/专科，掌上高考）
  official_as_of       TEXT,             -- 官方字段抓取时间（溯源）
  official_source      TEXT,             -- 官方字段来源（第三方聚合官方名单）
  whitelist            INTEGER DEFAULT 0,   -- 有效普通高校主校白名单（Web/推荐层只消费 1）
  entity_status        TEXT,             -- normal|independent_college|continuing_education|hmt|campus|unconfirmed
  alias                TEXT,             -- 别名（历史旧名/校区全称）
  campus_of            TEXT,             -- 校区归属母体校名
  code_status          TEXT,             -- mapped|unmapped|待考试院核实（省代码状态）
  tier                 TEXT,             -- 本科主校|专科主校|独立学院|独立候选待核实|专科职院|未确认|校区|港澳台|继续教育
  official_url         TEXT,             -- 学校官网（仅官方域名 .edu.cn/.gov.cn 或已核实官方站；不 LLM 猜/不拼域名）
  official_url_source  TEXT,             -- 官网来源（school_index/info.json/阳光高考/官方名单）
  official_url_as_of   TEXT,             -- 官网获取时间
  official_url_status  TEXT,             -- ok|empty|unconfirmed（empty=查无，unconfirmed=非官方/未核实）
  tag_source           TEXT NOT NULL,    -- gaokao-compass|moedu-list|sunlight-gaokao
  tag_as_of            TEXT NOT NULL,
  verified             INTEGER NOT NULL DEFAULT 0,
  UNIQUE(university_name, tag_source)
);

-- 类型标签（每校多标签：公办/民办/中外合作/本科/专科/985/211/双一流...）
-- 来源：数据集字段（gaokao-compass）或官方名单（moedu-list），不 LLM 猜（约束3）
CREATE TABLE IF NOT EXISTS university_tag (
  id            INTEGER PRIMARY KEY,
  university_id INTEGER NOT NULL,
  tag           TEXT NOT NULL,
  tag_group     TEXT NOT NULL,          -- 性质|重点|层次
  source        TEXT NOT NULL,          -- gaokao-compass|moedu-list|sunlight-gaokao
  as_of         TEXT NOT NULL,
  UNIQUE(university_id, tag)
);
CREATE INDEX IF NOT EXISTS idx_utag ON university_tag(tag);

-- 省招生代码（院校代号）：各省考试院口径，带 province+year，不可跨省/跨年复用
-- 约束2：来源须带 province/year/category/batch/source_url/evidence_id/as_of
CREATE TABLE IF NOT EXISTS school_code (
  id            INTEGER PRIMARY KEY,
  evidence_id   TEXT UNIQUE NOT NULL,
  province      TEXT NOT NULL,
  year          INTEGER NOT NULL,
  category      TEXT,
  batch         TEXT,
  university_name TEXT,
  code          TEXT NOT NULL,          -- 省招生代码（院校代号，通常4位）
  code_len      INTEGER,
  source        TEXT NOT NULL,          -- gaokao-compass|sunlight-gaokao|zhangshang
  source_url    TEXT,
  as_of         TEXT NOT NULL,
  UNIQUE(province, year, code, source)
);
CREATE INDEX IF NOT EXISTS idx_school_code ON school_code(province, year, code);

-- 国标码 ↔ 省招生代码 映射链路（含专业组，见 code_map 用途）；unmapped 不猜
CREATE TABLE IF NOT EXISTS code_map (
  id            INTEGER PRIMARY KEY,
  university_name TEXT,
  national_code TEXT,                    -- 5位国标码
  province      TEXT,
  year          INTEGER,
  school_code   TEXT,                    -- 省招生代码
  major_group   TEXT,                    -- 专业组代码（新高考）
  status        TEXT NOT NULL DEFAULT 'unmapped',   -- mapped|unmapped|ambiguous
  evidence_id   TEXT,
  as_of         TEXT,
  UNIQUE(university_name, province, year)
);
CREATE INDEX IF NOT EXISTS idx_code_map ON code_map(status);

-- 掌上高考 school 索引（api.eol.cn school/lists）：school_id + code_enroll(教育部招生代码) + 隶属/双一流/985/211/层次/性质
-- 解决 school_id 索引可达（任务3）+ 国标码校准（任务1）+ 官方名单（任务6）
CREATE TABLE IF NOT EXISTS school_index (
  id            INTEGER PRIMARY KEY,
  school_id     TEXT UNIQUE NOT NULL,
  name          TEXT NOT NULL,
  code_enroll   TEXT,                     -- 教育部招生代码（7位，前5位=国标码）
  national_code TEXT,                     -- 前5位=教育部国标码
  belong        TEXT,                     -- 隶属（教育部/省等）
  dual_class    TEXT,                     -- 双一流名称
  f985          INTEGER,
  f211          INTEGER,
  level         TEXT,
  nature        TEXT,
  province      TEXT,
  city          TEXT,
  source        TEXT,
  as_of         TEXT
);
CREATE INDEX IF NOT EXISTS idx_si_nat ON school_index(national_code);

-- 官网公告/招生章程 —— content_hash 去重，未核实 status!='verified'（约束4）
CREATE TABLE IF NOT EXISTS notice (
  id               INTEGER PRIMARY KEY,
  evidence_id      TEXT UNIQUE NOT NULL,
  university_code  TEXT,
  university_name  TEXT,
  title            TEXT NOT NULL,
  url              TEXT NOT NULL,
  content_hash     TEXT NOT NULL UNIQUE, -- sha256(标题|正文归一化)[:16]，去重
  published_at     TEXT,                 -- 公告发布时间（若可得）
  notice_type      TEXT,                 -- 招生章程|招生简章|公示|录取公告...
  source           TEXT NOT NULL,        -- university-site|sunlight-gaokao
  status           TEXT NOT NULL DEFAULT 'unverified',  -- fetched|verified|unverified
  fetched_at       TEXT NOT NULL,
  as_of            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notice_univ ON notice(university_name, status);

-- 数据源登记（优先级/健康）
CREATE TABLE IF NOT EXISTS source_registry (
  source      TEXT PRIMARY KEY,
  kind        TEXT NOT NULL,             -- base|incremental|official
  priority    INTEGER NOT NULL,
  reachable   INTEGER NOT NULL DEFAULT 0,
  last_ok_at  TEXT,
  note        TEXT
);

-- 入库批次日志
CREATE TABLE IF NOT EXISTS ingest_log (
  id           INTEGER PRIMARY KEY,
  source       TEXT NOT NULL,
  dataset      TEXT NOT NULL,
  target_table TEXT NOT NULL,
  rows_read    INTEGER,
  rows_ok      INTEGER,
  rows_reject  INTEGER,
  reject_reasons TEXT,
  started_at   TEXT NOT NULL,
  finished_at  TEXT,
  status       TEXT NOT NULL             -- running|done|failed
);
