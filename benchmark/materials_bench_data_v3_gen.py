#!/usr/bin/env python3
"""materials_bench_v3 数据生成器。

基于 materials_bench_data_v3_generation_plan.md 的需求说明，为 materials_bench_v3 表
生成带材料语义相关性的合成数据，用于异构索引推荐 benchmark。

技术方案：
  numpy Generator(seed) → 向量化字段生成 → 行格式化 → psycopg2 copy_expert 流式 COPY TEXT

用法：
  python3 materials_bench_data_v3_gen.py --scale small
  python3 materials_bench_data_v3_gen.py --rows 1000000 --seed 0.42
  python3 materials_bench_data_v3_gen.py --scale large --host 127.0.0.1 --db materials_bench
  python3 materials_bench_data_v3_gen.py --scale xxlarge --workers 16   # 50M 行，16 进程并行

执行前请先运行 materials_bench_schema_v3.sql 建表。
"""

from __future__ import annotations

import argparse
import json
import math
import multiprocessing as mp
import os
import sys
import time
from typing import Iterator, Optional

import numpy as np

# ============================================================
# 1. 集中配置
# ============================================================

DEFAULT_SEED = 0.42
DEFAULT_CHUNK_SIZE = 200_000


def _seed_to_int(seed: float) -> int:
    """将浮点种子（对齐 PostgreSQL setseed 取值 0-1）转为 numpy 可用的整数种子。"""
    return int(seed * (2**32 - 1)) & 0xFFFFFFFF

SCALE_PRESETS = {
    "small": 100_000,
    "medium": 1_000_000,
    "large": 10_000_000,
    "xlarge": 30_000_000,
    "xxlarge": 50_000_000,
    "xxxlarge": 100_000_000,
}

# 连接参数：对齐 materials_bench_run_experiment.py 约定
DEFAULT_HOST = "127.0.0.1"
DEFAULT_DB = "materials_bench"
DEFAULT_USER = "bench_user"
DEFAULT_PASSWORD = "bench_user"

# --- material_class Zipf-like 分布 (plan §4) ---
CLASS_NAMES = [
    "钙钛矿氧化物",
    "高熵合金",
    "拓扑材料",
    "二维半导体",
    "热电材料",
    "镍基氧化物电子相变材料",
    "锰基磷化物",
    "锰基硫化物",
    "红外伪装材料",
    "稀土掺杂氧化物",
]
CLASS_PROBS = [0.28, 0.18, 0.14, 0.10, 0.09, 0.08, 0.05, 0.04, 0.03, 0.01]

# --- 类别 → 字段映射 + 物性参数 (plan §5.1, §7.1) ---
# 每个类别包含：化学式/元素/结构的主次变体、物性均值/std/非空概率、方法池、形貌池、制备池
# is_electrical/is_magnetic/is_thermoelectric/is_optical 控制稀疏物性字段的非空
CLASS_CONFIG: dict[str, dict] = {
    "钙钛矿氧化物": {
        "primary_formula": "SrTiO3", "secondary_formula": "BaTiO3",
        "primary_elements": ["Sr", "Ti", "O"], "secondary_elements": ["Ba", "Ti", "O"],
        "primary_crystal": "cubic", "secondary_crystal": "tetragonal",
        "primary_space_group": "Pm-3m", "secondary_space_group": "P4mm",
        "primary_group_num": 221, "secondary_group_num": 99,
        "density_mean": 5.1, "density_std": 0.35,
        "band_gap_mean": 3.2, "band_gap_std": 0.2, "band_gap_null_prob": 0.15,
        "formation_energy_mean": -3.2, "formation_energy_std": 0.4, "formation_energy_null_prob": 0.1,
        "is_electrical": False, "is_magnetic": False, "is_thermoelectric": False, "is_optical": False,
        "phase_transition_mech": None,
        "method_pool": [("xrd", 0.55), ("neutron_diffraction", 0.25), ("uv_vis", 0.20)],
        "morphology_pool": [("powder", 0.50), ("bulk", 0.30), ("single_crystal", 0.20)],
        "preparation_pool": [("solid_state", 0.60), ("sol_gel", 0.30), ("hydrothermal", 0.10)],
    },
    "高熵合金": {
        "primary_formula": "CoCrFeVNi", "secondary_formula": "CoCrFeVCu",
        "primary_elements": ["Co", "Cr", "Fe", "V", "Ni"], "secondary_elements": ["Co", "Cr", "Fe", "V", "Cu"],
        "primary_crystal": "cubic", "secondary_crystal": "cubic",
        "primary_space_group": "Fm-3m", "secondary_space_group": "Fm-3m",
        "primary_group_num": 225, "secondary_group_num": 225,
        "density_mean": 7.8, "density_std": 0.4,
        "band_gap_mean": 0.0, "band_gap_std": 0.05, "band_gap_null_prob": 0.75,
        "formation_energy_mean": -0.5, "formation_energy_std": 0.3, "formation_energy_null_prob": 0.2,
        "is_electrical": False, "is_magnetic": True, "is_thermoelectric": False, "is_optical": False,
        "curie_mean": 500.0, "curie_std": 120.0, "curie_null_prob": 0.60,
        "neel_mean": 100.0, "neel_std": 30.0, "neel_null_prob": 0.80,
        "phase_transition_mech": None,
        "method_pool": [("xrd", 0.50), ("vsm", 0.35), ("neutron_diffraction", 0.15)],
        "morphology_pool": [("bulk", 0.60), ("powder", 0.30), ("thin_film", 0.10)],
        "preparation_pool": [("arc_melting", 0.70), ("mechanical_alloying", 0.30)],
    },
    "拓扑材料": {
        "primary_formula": "Bi2Se3", "secondary_formula": "Sb2Te3",
        "primary_elements": ["Bi", "Se"], "secondary_elements": ["Sb", "Te"],
        "primary_crystal": "rhombohedral", "secondary_crystal": "rhombohedral",
        "primary_space_group": "R-3m", "secondary_space_group": "R-3m",
        "primary_group_num": 166, "secondary_group_num": 166,
        "density_mean": 6.5, "density_std": 0.3,
        "band_gap_mean": 0.3, "band_gap_std": 0.1, "band_gap_null_prob": 0.25,
        "formation_energy_mean": -1.8, "formation_energy_std": 0.3, "formation_energy_null_prob": 0.15,
        "is_electrical": True, "is_magnetic": False, "is_thermoelectric": False, "is_optical": False,
        "tmit_mean": 250.0, "tmit_std": 60.0, "tmit_null_prob": 0.90,
        "resistivity_log_mean": -2.0, "resistivity_log_std": 0.8, "resistivity_null_prob": 0.3,
        "phase_transition_mech": None,
        "method_pool": [("four_probe", 0.15), ("hall", 0.55), ("xrd", 0.30)],
        "morphology_pool": [("single_crystal", 0.50), ("thin_film", 0.30), ("powder", 0.20)],
        "preparation_pool": [("cvd", 0.40), ("solid_state", 0.40), ("flux", 0.20)],
    },
    "二维半导体": {
        "primary_formula": "MoS2", "secondary_formula": "WSe2",
        "primary_elements": ["Mo", "S"], "secondary_elements": ["W", "Se"],
        "primary_crystal": "hexagonal", "secondary_crystal": "hexagonal",
        "primary_space_group": "P6_3/mmc", "secondary_space_group": "P6_3/mmc",
        "primary_group_num": 194, "secondary_group_num": 194,
        "density_mean": 5.0, "density_std": 0.4,
        "band_gap_mean": 1.5, "band_gap_std": 0.2, "band_gap_null_prob": 0.10,
        "formation_energy_mean": -1.5, "formation_energy_std": 0.25, "formation_energy_null_prob": 0.15,
        "is_electrical": True, "is_magnetic": False, "is_thermoelectric": False, "is_optical": True,
        "tmit_mean": 250.0, "tmit_std": 60.0, "tmit_null_prob": 0.85,
        "resistivity_log_mean": 1.0, "resistivity_log_std": 1.2, "resistivity_null_prob": 0.3,
        "emissivity_mean": 0.4, "emissivity_std": 0.15, "emissivity_null_prob": 0.60,
        "phase_transition_mech": None,
        "method_pool": [("uv_vis", 0.55), ("four_probe", 0.10), ("hall", 0.35)],
        "morphology_pool": [("thin_film", 0.60), ("powder", 0.30), ("single_crystal", 0.10)],
        "preparation_pool": [("cvd", 0.60), ("solid_state", 0.30), ("exfoliation", 0.10)],
    },
    "热电材料": {
        "primary_formula": "PbTe", "secondary_formula": "Bi2Te3",
        "primary_elements": ["Pb", "Te"], "secondary_elements": ["Bi", "Te"],
        "primary_crystal": "rhombohedral", "secondary_crystal": "cubic",
        "primary_space_group": "R-3m", "secondary_space_group": "Fm-3m",
        "primary_group_num": 166, "secondary_group_num": 225,
        "density_mean": 7.5, "density_std": 0.4,
        "band_gap_mean": 0.3, "band_gap_std": 0.1, "band_gap_null_prob": 0.20,
        "formation_energy_mean": -1.2, "formation_energy_std": 0.3, "formation_energy_null_prob": 0.15,
        "is_electrical": True, "is_magnetic": False, "is_thermoelectric": True, "is_optical": False,
        "tmit_mean": 250.0, "tmit_std": 60.0, "tmit_null_prob": 0.85,
        "resistivity_log_mean": -1.0, "resistivity_log_std": 1.0, "resistivity_null_prob": 0.25,
        "seebeck_mean": 200.0, "seebeck_std": 50.0, "seebeck_null_prob": 0.15,
        "phase_transition_mech": None,
        "method_pool": [("four_probe", 0.15), ("hall", 0.55), ("xrd", 0.30)],
        "morphology_pool": [("bulk", 0.50), ("powder", 0.30), ("single_crystal", 0.20)],
        "preparation_pool": [("solid_state", 0.50), ("spark_plasma", 0.30), ("cvd", 0.20)],
    },
    "镍基氧化物电子相变材料": {
        "primary_formula": "SmNiO3", "secondary_formula": "LaNiO3",
        "primary_elements": ["Sm", "Ni", "O"], "secondary_elements": ["La", "Ni", "O"],
        "primary_crystal": "orthorhombic", "secondary_crystal": "orthorhombic",
        "primary_space_group": "Pbnm", "secondary_space_group": "Pbnm",
        "primary_group_num": 62, "secondary_group_num": 62,
        "density_mean": 7.0, "density_std": 0.3,
        "band_gap_mean": 0.1, "band_gap_std": 0.08, "band_gap_null_prob": 0.30,
        "formation_energy_mean": -2.5, "formation_energy_std": 0.3, "formation_energy_null_prob": 0.15,
        "is_electrical": True, "is_magnetic": False, "is_thermoelectric": False, "is_optical": False,
        "tmit_mean": 280.0, "tmit_std": 35.0, "tmit_null_prob": 0.50,
        "resistivity_log_mean": -1.5, "resistivity_log_std": 1.5, "resistivity_null_prob": 0.2,
        "phase_transition_mech": "Mott transition",
        "method_pool": [("four_probe", 0.20), ("hall", 0.40), ("impedance", 0.40)],
        "morphology_pool": [("thin_film", 0.50), ("powder", 0.30), ("bulk", 0.20)],
        "preparation_pool": [("sputtering", 0.40), ("sol_gel", 0.30), ("solid_state", 0.30)],
    },
    "锰基磷化物": {
        "primary_formula": "MnP", "secondary_formula": "FeMnP",
        "primary_elements": ["Mn", "P"], "secondary_elements": ["Fe", "Mn", "P"],
        "primary_crystal": "orthorhombic", "secondary_crystal": "orthorhombic",
        "primary_space_group": "Pnma", "secondary_space_group": "Pnma",
        "primary_group_num": 62, "secondary_group_num": 62,
        "density_mean": 5.4, "density_std": 0.3,
        "band_gap_mean": 0.0, "band_gap_std": 0.05, "band_gap_null_prob": 0.80,
        "formation_energy_mean": -1.0, "formation_energy_std": 0.25, "formation_energy_null_prob": 0.2,
        "is_electrical": False, "is_magnetic": True, "is_thermoelectric": False, "is_optical": False,
        "curie_mean": 291.0, "curie_std": 40.0, "curie_null_prob": 0.35,
        "neel_mean": 150.0, "neel_std": 35.0, "neel_null_prob": 0.55,
        "resistivity_log_mean": 0.5, "resistivity_log_std": 1.0, "resistivity_null_prob": 0.4,
        "phase_transition_mech": None,
        "method_pool": [("vsm", 0.50), ("squid", 0.30), ("xrd", 0.20)],
        "morphology_pool": [("powder", 0.60), ("bulk", 0.30), ("single_crystal", 0.10)],
        "preparation_pool": [("solid_state", 0.60), ("flux", 0.30), ("cvd", 0.10)],
    },
    "锰基硫化物": {
        "primary_formula": "MnS", "secondary_formula": "alpha-MnS",
        "primary_elements": ["Mn", "S"], "secondary_elements": ["Mn", "S"],
        "primary_crystal": "cubic", "secondary_crystal": "cubic",
        "primary_space_group": "Fm-3m", "secondary_space_group": "Fm-3m",
        "primary_group_num": 225, "secondary_group_num": 225,
        "density_mean": 3.9, "density_std": 0.2,
        "band_gap_mean": 3.0, "band_gap_std": 0.2, "band_gap_null_prob": 0.15,
        "formation_energy_mean": -2.0, "formation_energy_std": 0.25, "formation_energy_null_prob": 0.2,
        "is_electrical": False, "is_magnetic": True, "is_thermoelectric": False, "is_optical": True,
        "curie_mean": 300.0, "curie_std": 45.0, "curie_null_prob": 0.40,
        "neel_mean": 140.0, "neel_std": 30.0, "neel_null_prob": 0.55,
        "resistivity_log_mean": 2.0, "resistivity_log_std": 1.2, "resistivity_null_prob": 0.45,
        "emissivity_mean": 0.4, "emissivity_std": 0.15, "emissivity_null_prob": 0.60,
        "phase_transition_mech": None,
        "method_pool": [("vsm", 0.40), ("uv_vis", 0.35), ("xrd", 0.25)],
        "morphology_pool": [("powder", 0.50), ("bulk", 0.30), ("thin_film", 0.20)],
        "preparation_pool": [("hydrothermal", 0.40), ("solid_state", 0.40), ("cvd", 0.20)],
    },
    "红外伪装材料": {
        "primary_formula": "VO2", "secondary_formula": "V2O3",
        "primary_elements": ["V", "O"], "secondary_elements": ["V", "O"],
        "primary_crystal": "monoclinic", "secondary_crystal": "monoclinic",
        "primary_space_group": "P2_1/c", "secondary_space_group": "P2_1/c",
        "primary_group_num": 14, "secondary_group_num": 14,
        "density_mean": 4.6, "density_std": 0.25,
        "band_gap_mean": 0.7, "band_gap_std": 0.15, "band_gap_null_prob": 0.20,
        "formation_energy_mean": -1.8, "formation_energy_std": 0.3, "formation_energy_null_prob": 0.15,
        "is_electrical": True, "is_magnetic": False, "is_thermoelectric": False, "is_optical": True,
        "tmit_mean": 340.0, "tmit_std": 20.0, "tmit_null_prob": 0.50,
        "resistivity_log_mean": -1.0, "resistivity_log_std": 1.3, "resistivity_null_prob": 0.25,
        "emissivity_mean": 0.68, "emissivity_std": 0.15, "emissivity_null_prob": 0.0,
        "phase_transition_mech": "Metal-insulator transition",
        "method_pool": [("ftir", 0.55), ("uv_vis", 0.30), ("four_probe", 0.15)],
        "morphology_pool": [("thin_film", 0.70), ("powder", 0.20), ("bulk", 0.10)],
        "preparation_pool": [("sputtering", 0.50), ("cvd", 0.30), ("sol_gel", 0.20)],
    },
    "稀土掺杂氧化物": {
        "primary_formula": "LaSrMnO3", "secondary_formula": "NdNiO3",
        "primary_elements": ["La", "Sr", "Mn", "O"], "secondary_elements": ["Nd", "Ni", "O"],
        "primary_crystal": "orthorhombic", "secondary_crystal": "orthorhombic",
        "primary_space_group": "Pbnm", "secondary_space_group": "Pbnm",
        "primary_group_num": 62, "secondary_group_num": 62,
        "density_mean": 6.8, "density_std": 0.3,
        "band_gap_mean": 0.2, "band_gap_std": 0.1, "band_gap_null_prob": 0.30,
        "formation_energy_mean": -2.3, "formation_energy_std": 0.3, "formation_energy_null_prob": 0.2,
        "is_electrical": True, "is_magnetic": True, "is_thermoelectric": False, "is_optical": False,
        "tmit_mean": 250.0, "tmit_std": 50.0, "tmit_null_prob": 0.60,
        "curie_mean": 310.0, "curie_std": 40.0, "curie_null_prob": 0.45,
        "resistivity_log_mean": -0.5, "resistivity_log_std": 1.2, "resistivity_null_prob": 0.3,
        "phase_transition_mech": None,
        "method_pool": [("vsm", 0.50), ("four_probe", 0.10), ("xrd", 0.40)],
        "morphology_pool": [("powder", 0.50), ("bulk", 0.30), ("thin_film", 0.20)],
        "preparation_pool": [("solid_state", 0.50), ("sol_gel", 0.30), ("sputtering", 0.20)],
    },
}

# --- dopants 分布 (plan §6.2) ---
# 单掺杂行占比（占全表）；La≈1.2%, Nd≈0.5% 保证 Q11 低选择率
DOPANT_SINGLE_PROBS = [
    ("Fe", 0.090), ("Co", 0.075), ("Ca", 0.065),
    ("Sr", 0.045), ("Ba", 0.035), ("La", 0.013), ("Nd", 0.005),
]  # sum=0.328
DOPANT_TWO_PROB = 0.02        # 双掺杂行占比
DOPANT_EMPTY_PROB = 1.0 - 0.328 - 0.020  # = 0.652
DOPANT_TWO_POOL = ["Fe", "Co", "Ca", "Sr", "Ba", "La", "Nd"]
DOPANT_TWO_WEIGHTS = [0.30, 0.25, 0.20, 0.12, 0.08, 0.03, 0.02]

# --- phases 分布 (plan §6.3)，权重和为 1.0 ---
PHASE_POOL = ["perovskite", "rocksalt", "hexagonal", "rhombohedral", "monoclinic", "spinel"]
PHASE_WEIGHTS = [0.22, 0.20, 0.20, 0.15, 0.13, 0.10]
PHASE_SECOND_PROB = 0.20  # 20% 行额外加第 2 个相

# --- pressure_range 分布（调整以同时命中 Q23 1-3% / Q24 5-10%）---
# [0,1) 82% | [1,2.5) 8% | [2.5,5) 7% | [5,20) 1.5% | [20,50) 1.5%
PRESSURE_BUCKETS = [
    (0.82, 0.0, 1.0),
    (0.90, 1.0, 2.5),
    (0.97, 2.5, 5.0),
    (0.985, 5.0, 20.0),
    (1.00, 20.0, 50.0),
]

# --- temp_range 分布（命中 Q21 5-10% / Q22 2-5%）---
TEMP_HIGH_PROB = 0.08  # 8% 行为高温区间（与 [250,420) 重叠）

# --- cif_files ---
CIF_ICSD_42_PROB = 0.003  # ICSD_000042.cif 注入概率 0.3%
CIF_TWO_PROB = 0.30       # 30% 行有第 2 个 cif 文件

# --- data_sources ---
DATA_SOURCE_POOL = ["internal", "ICSD", "literature", "MPDS", "CSD"]
DATA_SOURCE_WEIGHTS = [0.35, 0.25, 0.25, 0.10, 0.05]
DATA_SOURCE_SECOND_PROB = 0.25

# --- lab_id (长尾) ---
LAB_COUNT = 31  # lab_00 .. lab_30

# --- sample_batch ---
BATCH_COUNT = 1000  # batch_0001 .. batch_1000，batch_0042 命中 ~0.1%

# --- instrument 映射（按 primary method）---
INSTRUMENT_BY_METHOD = {
    "four_probe": "ppms",
    "hall": "ppms",
    "impedance": "impedance_analyzer",
    "vsm": "vsm",
    "squid": "mpms",
    "ftir": "ftir_spectrometer",
    "uv_vis": "uv_vis_spectrometer",
    "xrd": "xrd_diffractometer",
    "neutron_diffraction": "neutron_source",
}

# --- COPY 列顺序（排除 material_id，由 IDENTITY 自动生成）---
COPY_COLUMNS = [
    "material_class", "chemical_formula", "macro_morphology",
    "preparation_method", "experimental_result",
    "basic_info", "experiment_info",
    "elements", "dopants", "phases", "measurement_methods", "data_sources",
    "crystal_system", "space_group", "group_number",
    "structure_temperature", "structure_pressure", "cif_files",
    "density", "band_gap_ev", "formation_energy",
    "tmit_k", "curie_temp_k", "neel_temp_k",
    "seebeck_peak", "resistivity_300k", "emissivity_8_14um",
    "temp_range", "pressure_range", "wavelength_range",
    "properties", "created_at", "updated_at",
]

COPY_COLUMN_LIST = "(" + ", ".join(COPY_COLUMNS) + ")"


# ============================================================
# 2. COPY TEXT 格式化函数
# ============================================================

_NULL = "\\N"


def escape_text(s: str) -> str:
    """COPY TEXT 格式转义：反斜杠、tab、换行。"""
    if s is None:
        return _NULL
    # 快速路径：受控词表大多不含特殊字符，避免 4 次 replace
    if "\\" not in s and "\t" not in s and "\n" not in s and "\r" not in s:
        return s
    return s.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")


def fmt_text(s) -> str:
    return escape_text(s) if s is not None else _NULL


def fmt_bool(b: bool) -> str:
    return "t" if b else "f"


def fmt_int(v) -> str:
    if v is None:
        return _NULL
    return str(int(v))


def fmt_num(v, scale: int = 2) -> str:
    if v is None:
        return _NULL
    return f"{v:.{scale}f}"


def fmt_array(elems) -> str:
    """PostgreSQL TEXT[] COPY 表示：{e1,e2,e3}。空数组返回 {}。"""
    if not elems:
        return "{}"
    # 元素均为受控词表（元素符号/文件名等），不含逗号/花括号/反斜杠，无需引号转义
    return "{" + ",".join(elems) + "}"


def fmt_numrange(lo, hi, lo_inc: bool = True, hi_inc: bool = False, scale: int = 2) -> str:
    """PostgreSQL NUMRANGE COPY 表示：[lo,hi) 或 [lo,hi]。"""
    lb = "[" if lo_inc else "("
    ub = "]" if hi_inc else ")"
    return f"{lb}{fmt_num(lo, scale)},{fmt_num(hi, scale)}{ub}"


def fmt_composite(values) -> str:
    """PostgreSQL 复合类型 COPY 表示：(v1,v2,...)。NULL 字段为空字符串。"""
    parts = []
    for v in values:
        if v is None:
            parts.append("")
        elif isinstance(v, bool):
            parts.append("t" if v else "f")
        else:
            # 受控词表值，不含逗号/括号/反斜杠
            parts.append(str(v))
    return "(" + ",".join(parts) + ")"


def fmt_jsonb(obj: dict) -> str:
    """JSONB COPY 表示：紧凑 JSON 文本（已 strip nulls）。"""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def fmt_timestamp(ts_str: str) -> str:
    """numpy datetime64 字符串 '2021-06-15T12:30:00' → '2021-06-15 12:30:00'。"""
    return ts_str.replace("T", " ")


# ============================================================
# 3. ChunkGenerator 核心引擎
# ============================================================

class ChunkGenerator:
    """生成一个数据块的 COPY TEXT 行。

    使用 numpy 向量化生成随机决策数组，再逐行组装带相关性的复合字段。
    """

    def __init__(self, rng: np.random.Generator, offset: int,
                 chunk_size: int, total_rows: int):
        self.rng = rng
        self.offset = offset
        self.chunk_size = chunk_size
        self.total_rows = total_rows

    def generate(self) -> Iterator[str]:
        """生成格式化的 COPY TEXT 行（每行以 \\n 结尾）。"""
        rng = self.rng
        n = self.chunk_size
        gs = np.arange(self.offset, self.offset + n)
        total = self.total_rows

        # --- 向量化随机决策 ---
        class_idx = rng.choice(len(CLASS_NAMES), size=n, p=CLASS_PROBS)
        r_variant = rng.random(n)
        is_primary = r_variant < 0.70

        # 物性随机数
        r_density = rng.standard_normal(n)
        r_band = rng.standard_normal(n)
        r_band_null = rng.random(n)
        r_fe = rng.standard_normal(n)
        r_fe_null = rng.random(n)
        r_struct_temp = rng.random(n)
        r_struct_pres = rng.random(n)
        r_struct_pres_null = rng.random(n)

        # dopants
        r_dop = rng.random(n)
        r_dop2 = rng.random(n)
        r_dop_two_a = rng.random(n)
        r_dop_two_b = rng.random(n)

        # phases
        r_phase1 = rng.random(n)
        r_phase2 = rng.random(n)

        # methods
        r_method = rng.random(n)
        r_method2 = rng.random(n)

        # cif
        r_cif1 = rng.random(n)
        r_cif2 = rng.random(n)
        r_cif_42 = rng.random(n)

        # data_sources
        r_ds1 = rng.random(n)
        r_ds2 = rng.random(n)

        # 形貌、制备（类别相关偏斜）
        r_morph = rng.random(n)
        r_prep = rng.random(n)

        # phase_transition_mech 决策
        r_phasemech = rng.random(n)

        # wavelength 噪声
        r_wl1 = rng.random(n)
        r_wl2 = rng.random(n)

        # temp_range
        r_temp_grp = rng.random(n)
        r_temp_center = rng.standard_normal(n)
        r_temp_width = rng.random(n)

        # pressure
        r_pres = rng.random(n)

        # electrical/magnetic/optical/thermoelectric 字段
        r_tmit = rng.standard_normal(n)
        r_tmit_null = rng.random(n)
        r_curie = rng.standard_normal(n)
        r_curie_null = rng.random(n)
        r_neel = rng.standard_normal(n)
        r_neel_null = rng.random(n)
        r_seebeck = rng.standard_normal(n)
        r_seebeck_null = rng.random(n)
        r_resist = rng.standard_normal(n)
        r_resist_null = rng.random(n)
        r_emiss = rng.standard_normal(n)
        r_emiss_null = rng.random(n)

        # 实验元数据
        r_batch = rng.integers(1, BATCH_COUNT + 1, size=n)
        r_lab = rng.random(n)  # Zipf-like lab
        r_exp_result = rng.random(n)
        r_ref_count = np.clip(
            np.round(np.exp(rng.normal(1.5, 1.2, size=n))), 0, 999
        ).astype(int)

        # 时间字段（与物理顺序强相关，BRIN 友好）
        frac = (gs.astype(np.float64) / total) ** 2.0
        created_secs = (frac * 1095.0 * 86400.0).astype(np.int64)
        created_dt = np.datetime64("2020-01-01T00:00:00") + created_secs.astype("timedelta64[s]")
        updated_offset = (rng.random(n) * 180.0 * 86400.0).astype(np.int64)
        updated_dt = created_dt + updated_offset.astype("timedelta64[s]")
        created_strs = np.datetime_as_string(created_dt, unit="s")
        updated_strs = np.datetime_as_string(updated_dt, unit="s")

        # Zipf-like lab_id: power(r, 2.5) 映射到 0..LAB_COUNT-1，lab_00 最常见
        lab_idx = np.clip((np.power(r_lab, 2.5) * LAB_COUNT).astype(int), 0, LAB_COUNT - 1)

        for i in range(n):
            ci = int(class_idx[i])
            cname = CLASS_NAMES[ci]
            cfg = CLASS_CONFIG[cname]
            primary = bool(is_primary[i])

            # --- 化学式、元素、结构 ---
            formula_base = cfg["primary_formula"] if primary else cfg["secondary_formula"]
            formula = f"{formula_base}-{int(gs[i]):08d}"
            elems = cfg["primary_elements"] if primary else cfg["secondary_elements"]
            crystal = cfg["primary_crystal"] if primary else cfg["secondary_crystal"]
            space_group = cfg["primary_space_group"] if primary else cfg["secondary_space_group"]
            group_num = cfg["primary_group_num"] if primary else cfg["secondary_group_num"]

            # --- 形貌、制备、实验结果 ---
            morph = _weighted_pick(cfg["morphology_pool"], r_morph[i])
            prep = _weighted_pick(cfg["preparation_pool"], r_prep[i])
            exp_result = bool(r_exp_result[i] < 0.78)
            ref_count = int(r_ref_count[i])

            # --- 物性标量（类别条件分布）---
            density = cfg["density_mean"] + r_density[i] * cfg["density_std"]
            if r_band_null[i] < cfg["band_gap_null_prob"]:
                band_gap = None
            else:
                band_gap = max(0.0, cfg["band_gap_mean"] + r_band[i] * cfg["band_gap_std"])
            if r_fe_null[i] < cfg["formation_energy_null_prob"]:
                formation_energy = None
            else:
                formation_energy = cfg["formation_energy_mean"] + r_fe[i] * cfg["formation_energy_std"]

            # structure_temperature: 指数分布，P(290-310)≈1-2%
            structure_temp = min(50.0 + (-math.log(max(r_struct_temp[i], 1e-10))) * 90.0, 800.0)
            if r_struct_pres_null[i] < 0.25:
                structure_pressure = None
            elif r_struct_pres[i] < 0.95:
                structure_pressure = 0.1
            else:
                structure_pressure = 0.5 + r_struct_pres[i] * 49.5

            # tmit_k (电气类材料)
            tmit_k = None
            phase_mech = None
            if cfg["is_electrical"]:
                if r_tmit_null[i] >= cfg.get("tmit_null_prob", 1.0):
                    tmit_k = max(100.0, cfg["tmit_mean"] + r_tmit[i] * cfg["tmit_std"])
                    if cfg["phase_transition_mech"] == "Mott transition":
                        if r_phasemech[i] < 0.85:
                            phase_mech = "Mott transition"
                    elif cfg["phase_transition_mech"] == "Metal-insulator transition":
                        if r_phasemech[i] < 0.80:
                            phase_mech = "Metal-insulator transition"

            # curie_temp_k / neel_temp_k (磁性材料)
            curie_k = None
            neel_k = None
            mag_trans = None
            if cfg["is_magnetic"]:
                if r_curie_null[i] >= cfg.get("curie_null_prob", 1.0):
                    curie_k = max(50.0, cfg["curie_mean"] + r_curie[i] * cfg["curie_std"])
                    mag_trans = "paramagnetic-ferromagnetic"
                if r_neel_null[i] >= cfg.get("neel_null_prob", 1.0):
                    neel_k = max(20.0, cfg["neel_mean"] + r_neel[i] * cfg["neel_std"])
                    if mag_trans is None:
                        mag_trans = "paramagnetic-antiferromagnetic"

            # seebeck_peak (热电材料)
            seebeck = None
            if cfg["is_thermoelectric"]:
                if r_seebeck_null[i] >= cfg.get("seebeck_null_prob", 1.0):
                    seebeck = max(50.0, cfg["seebeck_mean"] + r_seebeck[i] * cfg["seebeck_std"])

            # resistivity_300k (log-normal)
            resistivity = None
            if r_resist_null[i] >= cfg.get("resistivity_null_prob", 1.0):
                resistivity = math.exp(cfg.get("resistivity_log_mean", 0.0) + r_resist[i] * cfg.get("resistivity_log_std", 1.0))

            # emissivity_8_14um (光学材料)
            emissivity = None
            if cfg["is_optical"]:
                if r_emiss_null[i] >= cfg.get("emissivity_null_prob", 1.0):
                    raw = cfg["emissivity_mean"] + r_emiss[i] * cfg["emissivity_std"]
                    emissivity = min(0.99, max(0.05, raw))

            # --- 数组字段 ---
            dopants = _gen_dopants(r_dop[i], r_dop_two_a[i], r_dop_two_b[i])
            phases = _gen_phases(r_phase1[i], r_phase2[i])
            methods = _gen_methods(cfg["method_pool"], r_method[i], r_method2[i])
            primary_method = methods[0]
            data_sources = _gen_data_sources(r_ds1[i], r_ds2[i])
            cif_files = _gen_cif_files(r_cif1[i], r_cif2[i], r_cif_42[i])

            # --- Range 字段 ---
            temp_range = _gen_temp_range(
                r_temp_grp[i], r_temp_center[i], r_temp_width[i], tmit_k, structure_temp
            )
            pressure_range = _gen_pressure_range(r_pres[i])
            wavelength_range = _gen_wavelength_range(cfg, r_wl1[i], r_wl2[i])

            # --- 实验元数据 ---
            batch = f"batch_{int(r_batch[i]):04d}"
            lab = f"lab_{int(lab_idx[i]):02d}"
            instrument = INSTRUMENT_BY_METHOD.get(primary_method, "xrd_diffractometer")

            # --- 复合类型 ---
            basic_info = fmt_composite([formula, morph, prep, exp_result, ref_count])
            experiment_info = fmt_composite([lab, instrument, primary_method, batch])

            # --- JSONB properties (嵌套, strip nulls) ---
            properties = _build_properties(
                crystal, space_group, group_num,
                tmit_k, resistivity, phase_mech,
                curie_k, neel_k, mag_trans,
                emissivity, batch, lab, instrument, primary_method,
            )

            # --- 组装 COPY 行 ---
            cells = [
                fmt_text(cname),
                fmt_text(formula),
                fmt_text(morph),
                fmt_text(prep),
                fmt_bool(exp_result),
                basic_info,
                experiment_info,
                fmt_array(elems),
                fmt_array(dopants),
                fmt_array(phases),
                fmt_array(methods),
                fmt_array(data_sources),
                fmt_text(crystal),
                fmt_text(space_group),
                fmt_int(group_num),
                fmt_num(structure_temp, 2),
                fmt_num(structure_pressure, 3),
                fmt_array(cif_files),
                fmt_num(density, 3),
                fmt_num(band_gap, 3),
                fmt_num(formation_energy, 4),
                fmt_num(tmit_k, 2),
                fmt_num(curie_k, 2),
                fmt_num(neel_k, 2),
                fmt_num(seebeck, 3),
                fmt_num(resistivity, 8),
                fmt_num(emissivity, 4),
                temp_range,
                pressure_range,
                wavelength_range,
                properties,
                fmt_timestamp(str(created_strs[i])),
                fmt_timestamp(str(updated_strs[i])),
            ]
            yield "\t".join(cells) + "\n"


# ============================================================
# 4. 字段生成辅助函数
# ============================================================

import bisect as _bisect

# 预计算累积概率数组，用 bisect 替代逐行线性搜索（消除 list(zip) 重复创建）
_PHASE_CUM = np.cumsum(PHASE_WEIGHTS).tolist()
_DS_CUM = np.cumsum(DATA_SOURCE_WEIGHTS).tolist()
_DOPANT_TWO_CUM = np.cumsum(DOPANT_TWO_WEIGHTS).tolist()


def _pick_cum(values: list, cum: list, r: float):
    """用 bisect 从预计算累积概率中选取，O(log n)。"""
    idx = _bisect.bisect_left(cum, r)
    return values[idx] if idx < len(values) else values[-1]


def _weighted_pick(pool, r: float) -> str:
    """从 [(value, prob), ...] 池中按概率选取。r 为 [0,1) 随机数。"""
    cum = 0.0
    for value, prob in pool:
        cum += prob
        if r < cum:
            return value
    return pool[-1][0]


def _gen_dopants(r: float, r_two_a: float, r_two_b: float) -> list[str]:
    """生成 dopants 数组 (plan §6.2)。r 为主选择器，r_two_a/r_two_b 为双掺杂元素选择。"""
    cum = 0.0
    for elem, prob in DOPANT_SINGLE_PROBS:
        cum += prob
        if r < cum:
            return [elem]
    # 双掺杂
    if r < cum + DOPANT_TWO_PROB:
        e1 = _pick_cum(DOPANT_TWO_POOL, _DOPANT_TWO_CUM, r_two_a)
        e2 = _pick_cum(DOPANT_TWO_POOL, _DOPANT_TWO_CUM, r_two_b)
        if e2 == e1:
            e2 = DOPANT_TWO_POOL[(DOPANT_TWO_POOL.index(e1) + 1) % len(DOPANT_TWO_POOL)]
        return [e1, e2]
    return []  # 空数组


def _gen_phases(r1: float, r2: float) -> list[str]:
    """生成 phases 数组 (plan §6.3)。"""
    phase1 = _pick_cum(PHASE_POOL, _PHASE_CUM, r1)
    if r2 < PHASE_SECOND_PROB:
        phase2 = _pick_cum(PHASE_POOL, _PHASE_CUM, r2 / PHASE_SECOND_PROB)
        if phase2 != phase1:
            return [phase1, phase2]
    return [phase1]


def _gen_methods(pool, r: float, r2: float) -> list[str]:
    """生成 measurement_methods 数组。r 选主方法，r2 决定是否加第 2 个。"""
    method1 = _weighted_pick(pool, r)
    if r2 < 0.25:
        method2 = _weighted_pick(pool, r2 / 0.25)
        if method2 != method1:
            return [method1, method2]
    return [method1]


def _gen_data_sources(r1: float, r2: float) -> list[str]:
    """生成 data_sources 数组。"""
    ds1 = _pick_cum(DATA_SOURCE_POOL, _DS_CUM, r1)
    if r2 < DATA_SOURCE_SECOND_PROB:
        ds2 = _pick_cum(DATA_SOURCE_POOL, _DS_CUM, r2 / DATA_SOURCE_SECOND_PROB)
        if ds2 != ds1:
            return [ds1, ds2]
    return [ds1]


def _gen_cif_files(r1: float, r2: float, r42: float) -> list[str]:
    """生成 cif_files 数组 (plan §6.5)。"""
    icsd_num = int(r1 * 999999) + 1
    files = [f"ICSD_{icsd_num:06d}.cif"]
    if r2 < CIF_TWO_PROB:
        icsd_num2 = int(r2 / CIF_TWO_PROB * 999999) + 1
        if icsd_num2 != icsd_num:
            files.append(f"ICSD_{icsd_num2:06d}.cif")
    if r42 < CIF_ICSD_42_PROB and "ICSD_000042.cif" not in files:
        files.append("ICSD_000042.cif")
    return files


def _gen_temp_range(r_grp: float, r_center: float, r_width: float,
                    tmit_k, struct_temp) -> str:
    """生成 temp_range（命中 Q21 重叠 5-10% / Q22 包含 300 为 2-5%）。

    分组（r_grp 均匀 [0,1)）：
      A 3.5%: 含 300 且与 [250,420) 重叠  → Q22 贡献
      B1 3.5%: 低于 300 但与 [250,420) 重叠
      B2 1.5%: 高于 300 但与 [250,420) 重叠
      C 91.5%: 低温区间 [80,200)，不重叠
    总重叠 ≈ 8.5%（Q21），含 300 ≈ 3.5%（Q22）。
    """
    width = 30.0 + r_width * 50.0  # 30-80K
    if r_grp < 0.035:
        # A: 含 300，中心 285-315，保证 lo≤300≤hi
        center = 300.0 + (r_width - 0.5) * 30.0
        lo = center - width / 2
        hi = center + width / 2
    elif r_grp < 0.07:
        # B1: 低于 300，[250, 295) 重叠但不含 300
        lo = 250.0 + r_width * 10.0
        hi = min(lo + width * 0.5, 295.0)
    elif r_grp < 0.085:
        # B2: 高于 300，[400, 420) 重叠但不含 300
        lo = 400.0 + r_width * 10.0
        hi = lo + width * 0.5
    else:
        # C: 低温 60-220，保证 hi < 250 不重叠 [250,420)
        center = 100.0 + r_width * 80.0  # 100-180
        half_w = 15.0 + r_width * 25.0   # 15-40
        lo = center - half_w
        hi = center + half_w
    return fmt_numrange(lo, hi, scale=2)


def _gen_pressure_range(r: float) -> str:
    """生成 pressure_range（命中 Q23 1-3% / Q24 5-10%）。"""
    for thresh, lo, hi in PRESSURE_BUCKETS:
        if r < thresh:
            return fmt_numrange(lo, hi, scale=3)
    return fmt_numrange(0.0, 1.0, scale=3)


def _gen_wavelength_range(cfg: dict, r1: float, r2: float) -> str:
    """生成 wavelength_range（类别条件，命中 Q25 3-8%）。r1/r2 为预生成随机数。"""
    if cfg["is_optical"] and cfg.get("emissivity_mean", 0) > 0.5:
        # 红外伪装材料：[8, 14)
        return fmt_numrange(8.0, 14.0, scale=2)
    elif cfg["is_optical"]:
        # 二维半导体/锰基硫化物等：[0.4, 2.5)
        return fmt_numrange(0.4, 2.5, scale=2)
    else:
        # 其他：窄随机窗口，不与 [8,14) 重叠
        lo = 0.3 + r1 * 2.0
        hi = lo + 0.5 + r2 * 1.5
        return fmt_numrange(lo, hi, scale=2)


def _build_properties(crystal, space_group, group_num,
                      tmit_k, resistivity, phase_mech,
                      curie_k, neel_k, mag_trans,
                      emissivity, batch, lab, instrument, method) -> str:
    """直接拼接 JSONB 字符串（等价 jsonb_strip_nulls），跳过 dict + json.dumps。

    所有字符串值均为受控 ASCII 词表（不含引号/反斜杠/控制字符），可安全直接拼接。
    """
    parts = []

    sub = []
    if crystal is not None:
        sub.append('"crystal_system":"' + crystal + '"')
    if space_group is not None:
        sub.append('"space_group":"' + space_group + '"')
    if group_num is not None:
        sub.append('"group_number":' + str(int(group_num)))
    if sub:
        parts.append('"structure":{' + ",".join(sub) + '}')

    sub = []
    if tmit_k is not None:
        sub.append('"tmit_k":' + format(float(tmit_k), ".2f"))
    if resistivity is not None:
        sub.append('"resistivity_300k":' + format(float(resistivity), ".8f"))
    if phase_mech is not None:
        sub.append('"phase_transition_mech":"' + phase_mech + '"')
    if sub:
        parts.append('"electrical":{' + ",".join(sub) + '}')

    sub = []
    if curie_k is not None:
        sub.append('"curie_temp_k":' + format(float(curie_k), ".2f"))
    if neel_k is not None:
        sub.append('"neel_temp_k":' + format(float(neel_k), ".2f"))
    if mag_trans is not None:
        sub.append('"magnetic_structure_transition":"' + mag_trans + '"')
    if sub:
        parts.append('"magnetic":{' + ",".join(sub) + '}')

    if emissivity is not None:
        em = float(emissivity)
        parts.append('"optical":{"emissivity_8_14um":' + format(em, ".4f") +
                     ',"transmittance_300k":' + format(round(1.0 - em * 0.6, 4), ".4f") + '}')

    parts.append('"experiment":{"sample_batch":"' + batch + '","lab_id":"' + lab +
                 '","instrument":"' + instrument + '","measurement_method":"' + method + '"}')
    return "{" + ",".join(parts) + "}"


# ============================================================
# 5. DataGenerator 流式 COPY 管道
# ============================================================

class CopyStream:
    """将生成器的行字符串适配为 psycopg2 copy_expert 所需的 file-like 对象。"""

    def __init__(self, line_gen: Iterator[str]):
        self._gen = line_gen
        self._buf = ""

    def read(self, size: int = -1) -> str:
        if size < 0:
            # 读取全部剩余（仅在小规模时使用）
            data = self._buf
            self._buf = ""
            for line in self._gen:
                data += line
            return data
        while len(self._buf) < size:
            try:
                self._buf += next(self._gen)
            except StopIteration:
                break
        if not self._buf:
            return ""
        data, self._buf = self._buf[:size], self._buf[size:]
        return data


def _worker_generate_chunk(task: tuple) -> str:
    """多进程 worker：接收 (seed_seq, offset, size, total_rows)，返回该块的完整 COPY TEXT。

    SeedSequence 可 pickle，在子进程内重建 numpy Generator，保证跨进程可复现。
    """
    seed_seq, offset, size, total_rows = task
    rng = np.random.default_rng(seed_seq)
    gen = ChunkGenerator(rng, offset, size, total_rows)
    # 一次性 join 该块所有行，通过 IPC 返回给主进程
    return "".join(gen.generate())


class ParallelCopyStream:
    """适配 multiprocessing.Pool.imap 迭代器为 psycopg2 copy_expert 所需的 file-like 对象。

    主进程按顺序从 imap 拉取各 chunk 的完整文本，再按 read(size) 切片喂给 COPY。
    这样生成（子进程）与写入（主进程 I/O）可重叠。
    """

    def __init__(self, chunk_iter: Iterator[str]):
        self._iter = chunk_iter
        self._buf = ""
        self._exhausted = False

    def read(self, size: int = -1) -> str:
        if size < 0:
            data = self._buf
            self._buf = ""
            for chunk in self._iter:
                data += chunk
            return data
        while len(self._buf) < size and not self._exhausted:
            try:
                self._buf += next(self._iter)
            except StopIteration:
                self._exhausted = True
                break
        if not self._buf:
            return ""
        data, self._buf = self._buf[:size], self._buf[size:]
        return data


class DataGenerator:
    """管理数据库连接、分块生成与流式 COPY 写入。"""

    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.total_rows = args.rows
        self.seed = args.seed
        self.chunk_size = args.chunk_size
        self.workers = getattr(args, "workers", 1)

    def connect(self):
        import psycopg2
        return psycopg2.connect(
            host=self.args.host,
            dbname=self.args.db,
            user=self.args.user,
            password=self.args.password,
        )

    def _build_tasks(self) -> list:
        """预派生所有块的 (SeedSequence, offset, size, total_rows) 任务列表。

        用 SeedSequence（可 pickle）而非 Generator 做跨进程种子派生，
        串行与并行模式均用 np.random.default_rng(seed_seq) 重建 Generator，
        保证两种模式产生完全相同的数据（与原 Generator.spawn 等价）。
        """
        base_ss = np.random.SeedSequence(_seed_to_int(self.seed))
        n_chunks = (self.total_rows + self.chunk_size - 1) // self.chunk_size
        seed_seqs = base_ss.spawn(n_chunks)
        tasks = []
        for i in range(n_chunks):
            offset = i * self.chunk_size
            size = min(self.chunk_size, self.total_rows - offset)
            tasks.append((seed_seqs[i], offset, size, self.total_rows))
        return tasks

    def run(self) -> None:
        conn = self.connect()
        conn.autocommit = False
        cur = conn.cursor()

        # 清空表（RESTART IDENTITY 让 material_id 从 1 开始）
        print(f"[INFO] TRUNCATE materials_bench_v3 RESTART IDENTITY ...")
        cur.execute("TRUNCATE TABLE materials_bench_v3 RESTART IDENTITY;")
        conn.commit()

        copy_sql = f"COPY materials_bench_v3 {COPY_COLUMN_LIST} FROM STDIN"
        tasks = self._build_tasks()
        n_chunks = len(tasks)
        t0 = time.time()
        written = 0

        if self.workers > 1:
            # ---- 多进程并行生成 ----
            print(f"[INFO] 并行模式: {self.workers} workers, {n_chunks} chunks, "
                  f"chunk_size={self.chunk_size}")
            ctx = mp.get_context("fork")
            pool = ctx.Pool(self.workers)
            try:
                def _progress_iter(it: Iterator[str]) -> Iterator[str]:
                    nonlocal written
                    for idx, chunk_text in enumerate(it):
                        written += tasks[idx][2]
                        elapsed = time.time() - t0
                        rate = written / elapsed if elapsed > 0 else 0
                        print(f"[INFO] chunk {idx + 1}/{n_chunks}: "
                              f"{written}/{self.total_rows} rows ({rate:.0f} rows/s)")
                        yield chunk_text

                raw_iter = pool.imap(_worker_generate_chunk, tasks)
                stream = ParallelCopyStream(_progress_iter(raw_iter))
                cur.copy_expert(copy_sql, stream)
                conn.commit()
            finally:
                pool.close()
                pool.join()
        else:
            # ---- 串行模式 ----
            for chunk_idx, task in enumerate(tasks):
                seed_seq, offset, size, _ = task
                gen = ChunkGenerator(np.random.default_rng(seed_seq),
                                     offset, size, self.total_rows)
                stream = CopyStream(gen.generate())
                cur.copy_expert(copy_sql, stream)
                conn.commit()
                written += size
                elapsed = time.time() - t0
                rate = written / elapsed if elapsed > 0 else 0
                print(f"[INFO] chunk {chunk_idx + 1}/{n_chunks}: "
                      f"{written}/{self.total_rows} rows ({rate:.0f} rows/s)")

        # 统计信息
        cur.execute("SELECT count(*) FROM materials_bench_v3;")
        actual = cur.fetchone()[0]
        print(f"[INFO] INSERTED {actual} rows in {time.time() - t0:.1f}s")

        # ANALYZE
        print("[INFO] ANALYZE materials_bench_v3 ...")
        cur.execute("ANALYZE materials_bench_v3;")
        conn.commit()

        cur.close()
        conn.close()
        print(f"[DONE] materials_bench_v3 数据生成完成，共 {actual} 行。")


# ============================================================
# 6. CLI 入口
# ============================================================

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="materials_bench_v3 数据生成器（Python 流式 COPY）",
    )
    parser.add_argument("--scale", choices=list(SCALE_PRESETS.keys()),
                        help="规模档位：small(100K)/medium(1M)/large(10M)/xlarge(30M)/xxlarge(50M)/xxxlarge(100M)")
    parser.add_argument("--rows", type=int, help="直接指定行数（覆盖 --scale）")
    parser.add_argument("--seed", type=float, default=DEFAULT_SEED,
                        help=f"随机种子（默认 {DEFAULT_SEED}）")
    parser.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE,
                        help=f"每块行数（默认 {DEFAULT_CHUNK_SIZE}）")
    parser.add_argument("--workers", type=int, default=1,
                        help="并行生成进程数（默认 1 串行；>1 启用多进程并行，"
                             "利用多核加速，数据与串行模式完全一致）")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--user", default=DEFAULT_USER)
    parser.add_argument("--password", default=DEFAULT_PASSWORD)
    args = parser.parse_args()

    if args.rows is not None:
        pass
    elif args.scale is not None:
        args.rows = SCALE_PRESETS[args.scale]
    else:
        parser.error("请指定 --scale 或 --rows")

    return args


def main() -> None:
    args = parse_args()
    print(f"[CONFIG] rows={args.rows} seed={args.seed} chunk_size={args.chunk_size} "
          f"workers={args.workers}")
    print(f"[CONFIG] db={args.db}@{args.host} user={args.user}")
    gen = DataGenerator(args)
    gen.run()


if __name__ == "__main__":
    main()
