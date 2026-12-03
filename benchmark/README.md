# materials_bench_v3 复现资源包

本资源包用于生成“复合数据类型自适应索引构建算法”的测试数据。测试数据不单独提供，由脚本按固定随机种子生成，相同参数下数据内容一致。

## 数据概况

- 数据库：PostgreSQL 15 及以上
- 数据表：`materials_bench_v3`
- 正式规模：10,000,000 行，约 10 GB
- 字段数量：34 列
- 随机种子：`0.42`
- 数据性质：合成测试数据，不含真实个人信息或生产业务数据

## 文件说明

- `materials_bench_schema_v3.sql`：表结构和复合类型定义
- `materials_bench_data_v3_gen.py`：数据生成脚本
- `materials_bench_validate_v3.sql`：数据分布和选择率校验
- `materials_bench_workload_selected.sql`：22 条测试查询（10M 行下中位响应时间均低于 1 秒）。demo 使用这一份
- `materials_bench_workload_v3.sql`：完整 36 条测试查询
- `materials_bench_data_v3_generation_plan.md`：数据生成设计说明
- `requirements_v3.txt`：Python 依赖

## 生成步骤

```bash
pip install -r requirements_v3.txt
psql -h 127.0.0.1 -U bench_user -d materials_bench -f materials_bench_schema_v3.sql
python3 materials_bench_data_v3_gen.py --host 127.0.0.1 --db materials_bench --user bench_user --password <密码> --rows 10000000 --seed 0.42
psql -h 127.0.0.1 -U bench_user -d materials_bench -c "ANALYZE materials_bench_v3;"
psql -h 127.0.0.1 -U bench_user -d materials_bench -f materials_bench_validate_v3.sql
```

只做功能验证时，可将 `--rows` 改为 `1000000` 生成百万级数据。
