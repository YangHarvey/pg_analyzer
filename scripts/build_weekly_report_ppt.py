#!/usr/bin/env python3
"""生成「本周工作汇报」PPTX（约 10 分钟、偏顶层设计）。"""

from pathlib import Path
from typing import Optional

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.text import PP_ALIGN
from pptx.util import Inches, Pt


def _set_title(slide, text: str) -> None:
    t = slide.shapes.title
    t.text = text
    for p in t.text_frame.paragraphs:
        p.font.size = Pt(28)
        p.font.bold = True
        p.font.color.rgb = RGBColor(0x1A, 0x23, 0x7E)


def _fill_body(slide, bullets: list[str], *, title: Optional[str] = None) -> None:
    if slide.shapes.title and title:
        slide.shapes.title.text = title
    body = slide.placeholders[1]
    tf = body.text_frame
    tf.clear()
    for i, line in enumerate(bullets):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.text = line
        p.level = 0
        p.font.size = Pt(18)
        p.space_after = Pt(8)


def main() -> None:
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)

    # 1 封面
    slide = prs.slides.add_slide(prs.slide_layouts[0])
    slide.shapes.title.text = "本周工作汇报"
    slide.placeholders[1].text = "PostgreSQL JSONB「热点字段」分析原型\n观测驱动 · 可演示 · 可扩展"

    # 2 背景与目标
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    _set_title(slide, "背景与目标")
    _fill_body(
        slide,
        [
            "痛点：真实业务尚未接入时，缺少 SQL 负载与 JSONB 访问路径的可视化依据",
            "目标：在无真实流量前提下，仍能自动造数、模拟查询、产出「字段级」热度排序",
            "定位：分析原型 —— 只做观测与统计，不做自动建索引 / 查询改写 / Planner 侵入",
        ],
    )

    # 3 顶层设计（思路）
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    _set_title(slide, "顶层设计思路")
    _fill_body(
        slide,
        [
            "以 PostgreSQL 内置能力为「真源」：pg_stat_statements 反映真实执行次数与耗时",
            "上层做「语义补全」：从 SQL 文本恢复 JSONB 访问路径，并与统计做关联聚合",
            "Demo 闭环：重置统计 → 建表灌数 → 可控 workload → 分析输出，形成可重复演示",
        ],
    )

    # 4 分层架构
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    _set_title(slide, "分层架构（逻辑视图）")
    _fill_body(
        slide,
        [
            "数据层：扩展 pg_stat_statements + 结果表（热点排名落库）",
            "采集层：按 SELECT 拉取 queryid / calls / 耗时等指标",
            "解析层：SQL 解析 + 路径抽取（应对服务端查询规范化）",
            "计算层：按「表 · JSON 列 · 子路径」聚合得分与冷/热标签",
            "呈现层：CLI 输出 Top-K，便于评审与迭代",
        ],
    )

    # 5 数据流（一页）
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    _set_title(slide, "端到端数据流")
    _fill_body(
        slide,
        [
            "Workload 执行 SQL → 内核写入 pg_stat_statements",
            "应用侧读取语句样本 → 抽取 JSONB 访问路径",
            "路径 × 统计 → 加权得分（如 WHERE 子句权重更高）→ 排序与分级",
            "结果：可解释的热点列表（支撑后续索引/建模讨论，而非自动替业务决策）",
        ],
    )

    # 6 本周交付
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    _set_title(slide, "本周交付物")
    _fill_body(
        slide,
        [
            "可运行 Python 工程：配置、数据库访问、demo / analyze 两种模式",
            "Demo：自动生成 JSONB 订单数据 + 多频次模拟查询",
            "分析：热点字段排名、状态分级（hot / candidate / cold）、结果入库",
            "文档：环境准备（含 pg_stat_statements）、依赖与运行方式说明",
        ],
    )

    # 7 技术选型（高层）
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    _set_title(slide, "技术选型（摘要）")
    _fill_body(
        slide,
        [
            "语言与运行时：Python 3.10+，便于快速原型与集成",
            "数据库访问：psycopg2；SQL 解析：pglast",
            "工程化：模块化拆分（采集 / 抽取 / 打分 / 持久化 / 入口）",
        ],
    )

    # 8 工程化与可重复性
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    _set_title(slide, "工程化与可重复性")
    _fill_body(
        slide,
        [
            "一键 demo：重置统计后重跑，结果可对比，便于演示与回归",
            "与「规范化 SQL」现实对齐：统计侧常出现 $1/$2，需注释或等价策略锚定语义",
            "刻意区分语句结构，避免不同业务路径在统计上被合并成一条",
        ],
    )

    # 9 边界与后续
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    _set_title(slide, "边界与后续方向")
    _fill_body(
        slide,
        [
            "本阶段明确不做：自动建索引、查询重写、执行计划 Hook、列存等",
            "可演进：更丰富的路径抽取、与审计/慢查询平台联动、阈值策略产品化",
            "风险与依赖：需正确开启 pg_stat_statements；权限与连接配置需规范",
        ],
    )

    # 10 结束页
    slide = prs.slides.add_slide(prs.slide_layouts[0])
    slide.shapes.title.text = "谢谢"
    slide.placeholders[1].text = "欢迎讨论与反馈"

    out = Path(__file__).resolve().parents[1] / "本周工作汇报_JSONB热点分析原型.pptx"
    prs.save(out)
    print(out)


if __name__ == "__main__":
    main()
