# 芯片测试文档问答评测

三份中文 Markdown 笔记覆盖两个芯片型号、16 个章节。TMP117 的电气参数和寄存器核对是同一份原厂资料整理出的两份笔记，可用于演示同型号多文档导入。页码按所列修订版计。TMP117 参见 Rev. D 第 1、25、32 页，TMP116 参见 Rev. A 第 1 页。[TI TMP117 数据手册](https://www.ti.com/lit/ds/symlink/tmp117.pdf) · [TI TMP116 数据手册](https://www.ti.com/lit/ds/symlink/tmp116.pdf)

`questions.jsonl` 包含 30 道人工编写标注的问题，覆盖温区和单位、相近型号、寄存器、跨文档比较及资料缺失。26 道可回答题标注了必需章节和答案要点；其余 4 道要求说明依据不足。金标准只传给评分器。题库用于回归检查，样本有限。

## 运行

在项目根目录执行。离线模式使用 Python 3.11+ 和 NumPy；它在本机执行，不调用模型服务。报告含每题的候选章节、回答、实际引用、规则评分与耗时。

```powershell
python -m evaluation.benchmark --output output/evaluation-offline.json
python -m unittest -v test.test_document_qa
```

`offline` 的稠密表示来自本语料的 LSA，混合方案加入 TF-IDF，再用 BM25 重排前 10 个候选。答案端采用单句抽取，与应用共用引用校验器。

安装仓库依赖、配置 Milvus、MongoDB、BGE-M3、BGE reranker 及聊天服务后，可以运行同一题库的服务对照。该模式创建以 `rag_eval_` 开头的临时集合，复用项目的切块、向量化、版本发布、Milvus 检索、重排和带引用回答逻辑。正常退出或异常退出时由运行器回收其临时集合。进程被强制终止时可能留下临时集合。

模型模式会向配置的聊天服务发送题目和公开资料片段，每题对三种策略各生成一次，共 90 个回答。三种策略均在相同的型号范围内取前 10 个候选，再比较前 5 个结果。评测聚焦库内检索和回答，不包含 HyDE、联网搜索和 HTTP 排队耗时。

```powershell
python -m evaluation.benchmark --backend bge --output output/evaluation-bge.json
```

真实数据库集成测试使用项目配置的 Milvus 与 MongoDB。它为每次测试创建独立的临时集合并在结束时清理，验证旧切片可读、同型号多文档、部分写入不可见和更新后切换。

```powershell
$env:RAG_LIVE_TEST = "1"
python -m unittest -v test.test_live_document_versions
Remove-Item Env:RAG_LIVE_TEST
```

## 阅读指标

- `hit_at_5` 统计前 5 个候选覆盖**全部必需章节**的题数，分母为 26。跨文档题只找回一份资料即记为未命中。
- `answer_rule_pass` 要求可回答题的最终回答包含标注要点，且引用覆盖必需章节。资料缺失题要求明确依据不足。该规则可复算，参数条件与行列语义仍需结合逐题原文复核。
- `correct_abstentions` 的分母为 4。可回答题被拒答会降低答案得分。
- `p95_retrieval_ms` 和 `p95_total_ms` 取 30 次逐题耗时中第 29 个顺序统计量。前者含候选检索与所选重排，后者另含答案生成和引用验证。建索引耗时不计入。

## 离线运行记录

| 检索方式 | 全部证据命中 Top 5 | 回答通过规则 | 资料不足题正确拒答 |
| --- | ---: | ---: | ---: |
| LSA 稠密检索 | 25/26 | 18/30 | 4/4 |
| LSA 与 TF-IDF 混合 | 25/26 | 18/30 | 4/4 |
| 混合后用 BM25 重排 | 25/26 | 18/30 | 4/4 |

Q25 同时需要 TMP117 的供电章节和器件 ID 章节。重排找全了两段依据，单句抽取只答出了寄存器地址。Q26 比较两个型号的最低供电，重排漏掉一段证据。Q17 的抽取答案只选中了表格说明，没有返回对应温区的数值。逐题对照比总命中数更容易看出这些差异。
