-- materials_bench_v3 benchmark schema
-- 目标：面向材料科学复杂结构数据，评测 B-Tree / GIN / GiST / BRIN / 表达式索引的推荐能力。
-- 说明：故意不声明 PRIMARY KEY，避免 No Index 组自带主键索引。

DROP TABLE IF EXISTS materials_bench_v3 CASCADE;
DROP TYPE IF EXISTS bench_basic_info CASCADE;
DROP TYPE IF EXISTS bench_experiment_info CASCADE;

CREATE TYPE bench_basic_info AS (
    chemical_formula TEXT,
    macro_morphology TEXT,
    preparation_method TEXT,
    experimental_result BOOLEAN,
    reference_count INT
);

CREATE TYPE bench_experiment_info AS (
    lab_id TEXT,
    instrument TEXT,
    measurement_method TEXT,
    sample_batch TEXT
);

CREATE TABLE materials_bench_v3 (
    material_id BIGINT GENERATED ALWAYS AS IDENTITY,

    -- 基础分类与标量信息：B-Tree / text_pattern_ops
    material_class TEXT NOT NULL,
    chemical_formula TEXT NOT NULL,
    macro_morphology TEXT NOT NULL,
    preparation_method TEXT NOT NULL,
    experimental_result BOOLEAN NOT NULL,

    -- 复合类型：保留原始材料库风格，用于表达式索引和 advisor path extraction 测试
    basic_info bench_basic_info NOT NULL,
    experiment_info bench_experiment_info NOT NULL,

    -- 组成/集合属性：GIN array_ops
    elements TEXT[] NOT NULL,
    dopants TEXT[] NOT NULL,
    phases TEXT[] NOT NULL,
    measurement_methods TEXT[] NOT NULL,
    data_sources TEXT[] NOT NULL,

    -- 晶体结构字段：标量过滤 + 数组文件检索
    crystal_system TEXT NOT NULL,
    space_group TEXT NOT NULL,
    group_number INT,
    structure_temperature NUMERIC(8, 2),
    structure_pressure NUMERIC(10, 3),
    cif_files TEXT[] NOT NULL,

    -- 物性标量字段：范围过滤 / Top-K / 稀疏科学属性
    density NUMERIC(8, 3),
    band_gap_ev NUMERIC(6, 3),
    formation_energy NUMERIC(8, 4),
    tmit_k NUMERIC(8, 2),
    curie_temp_k NUMERIC(8, 2),
    neel_temp_k NUMERIC(8, 2),
    seebeck_peak NUMERIC(10, 3),
    resistivity_300k NUMERIC(14, 8),
    emissivity_8_14um NUMERIC(6, 4),

    -- 区间字段：GiST range_ops
    temp_range NUMRANGE NOT NULL,
    pressure_range NUMRANGE NOT NULL,
    wavelength_range NUMRANGE NOT NULL,

    -- 嵌套半结构化属性：GIN jsonb_ops / jsonb_path_ops
    properties JSONB NOT NULL,

    -- 时间字段：BRIN，要求数据生成时与物理插入顺序保持强/弱相关
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,

    CHECK (array_length(elements, 1) >= 1),
    CHECK (array_length(phases, 1) >= 1),
    CHECK (array_length(measurement_methods, 1) >= 1),
    CHECK (array_length(data_sources, 1) >= 1),
    CHECK (array_length(cif_files, 1) >= 1),
    CHECK (lower(temp_range) IS NOT NULL),
    CHECK (upper(temp_range) IS NOT NULL),
    CHECK (lower(pressure_range) IS NOT NULL),
    CHECK (upper(pressure_range) IS NOT NULL),
    CHECK (lower(wavelength_range) IS NOT NULL),
    CHECK (upper(wavelength_range) IS NOT NULL)
);

COMMENT ON TABLE materials_bench_v3 IS '材料科学复杂结构 benchmark 表，用于评测异构索引推荐能力。';
COMMENT ON COLUMN materials_bench_v3.material_id IS '样本编号；不声明主键，避免 No Index 基线自带索引。';
COMMENT ON COLUMN materials_bench_v3.material_class IS '材料类别，Zipf-like 分布，适合 B-Tree 等值过滤。';
COMMENT ON COLUMN materials_bench_v3.chemical_formula IS '化学式，适合 B-Tree text_pattern_ops 前缀匹配。';
COMMENT ON COLUMN materials_bench_v3.basic_info IS '复合类型基础信息，用于表达式索引与复合路径访问测试。';
COMMENT ON COLUMN materials_bench_v3.experiment_info IS '复合类型实验信息，用于表达式索引与批次过滤测试。';
COMMENT ON COLUMN materials_bench_v3.elements IS '材料元素组成数组，适合 GIN 包含/重叠查询。';
COMMENT ON COLUMN materials_bench_v3.dopants IS '掺杂元素数组，稀疏长尾分布，适合低选择率 GIN 查询。';
COMMENT ON COLUMN materials_bench_v3.phases IS '相组成数组，适合 GIN 重叠查询。';
COMMENT ON COLUMN materials_bench_v3.measurement_methods IS '测量方法集合，适合 GIN 包含查询。';
COMMENT ON COLUMN materials_bench_v3.cif_files IS 'CIF 文件集合，适合 GIN 重叠查询。';
COMMENT ON COLUMN materials_bench_v3.properties IS '嵌套 JSONB 科学属性，适合 GIN containment / JSONPath 查询。';
COMMENT ON COLUMN materials_bench_v3.temp_range IS '有效温度区间，适合 GiST range 查询。';
COMMENT ON COLUMN materials_bench_v3.pressure_range IS '有效压力区间，适合 GiST range 查询。';
COMMENT ON COLUMN materials_bench_v3.wavelength_range IS '有效波长区间，适合 GiST range 查询。';
COMMENT ON COLUMN materials_bench_v3.created_at IS '创建时间；数据生成时与插入顺序强相关，用于 BRIN。';
COMMENT ON COLUMN materials_bench_v3.updated_at IS '更新时间；与插入顺序弱相关，用于 BRIN 对照。';
