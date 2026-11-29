# 半导体测试规范问答与版本管理系统

测试工程师在 25 °C、VDD = 3.3 V 时测得待机电流 9 µA，该按哪一版规范判定？在仓库的演示规范中，Rev. A 允许最高 10 µA，Rev. B 将上限收紧到 8 µA。同一测量值在两个版本下会得到不同结论。

这个个人项目用 RAG 回答芯片规格与测试条件问题，在答案旁返回文档版本、章节和原文。工程师也可以直接比较两版规格表，核对变化，再决定是否恢复旧版。规格差值与单位换算由 Python 计算。

![演示规范的版本对比页面，待机电流上限从 10 µA 收紧至 8 µA，两侧原文已展开](docs/spec-diff.png)

*图为项目页面的浏览器截图，使用仓库自建的 DEMO 规范和内存存储生成。*

## 复现 10 µA → 8 µA

两份 Markdown 演示文件使用相同型号与测试条件。除待机电流外，它们还覆盖单位等价、温度条件变化和参数增删。[Rev. A](evaluation/spec_diff/Rev-A.md) · [Rev. B](evaluation/spec_diff/Rev-B.md)

**离线验证。** 在仓库根目录使用 Python 3.11+ 执行以下命令。两项测试仅依赖标准库，分别检查差异与双侧证据、回滚与同型号其他文档的隔离。

```bash
python -m unittest -v test.test_spec_diff.SpecDiffTests.test_demo test.test_document_qa.PublicationTests.test_rollback_by_publication_and_roll_forward
```

**页面演示。** 配好下文的服务后：

1. 打开导入页 `http://127.0.0.1:8000/html`。展开「上传版本信息」，两次都填型号 `DEMO`、文档 ID `demo-electrical`。先以修订号 `Rev. A` 上传第一份文件，等待发布完成，再以 `Rev. B` 上传第二份。
2. 在「文档版本」选择这份规范，以 A 为基准、B 为目标，点击「对比」。展开待机电流两侧的「查看原文」，核对限值和适用条件。休眠电流的 `0.01 mA` 与 `10 µA` 会显示为单位等价。
3. 在查询页 `http://127.0.0.1:8001/html` 提问「DEMO 在 25 °C、VDD = 3.3 V 时，待机电流上限是多少？」验收时核对答案 **8 µA** 及 Rev. B 引用。在导入页恢复 Rev. A，再发起新查询，核对 **10 µA** 及 Rev. A 引用。

## 实现

| 能力 | 关键设计 |
| --- | --- |
| 版本发布 | 同一型号下按文档 ID 管理多份资料。新版切片分批写入 Milvus，全部成功后才在 MongoDB 中原子切换生效批次。中途写入失败时，旧版继续可查。 |
| 回滚与并发 | 回滚复用已发布批次。普通检索与 HyDE 检索共用一次请求的版本范围。回滚请求携带清单修订号，遇到并发更新返回 HTTP 409。 |
| 规格对比 | 对同一文档的两个发布批次读取 Markdown 规格表，按型号、测试项、限值类型和条件配对。条件不同单独列出；无法唯一匹配的行标记为「需核对」。 |
| 带引用问答 | FastAPI 和 LangGraph 组织型号识别、问题改写、BGE-M3 稠密与稀疏检索、RRF 融合和重排。同步回答与 SSE 均返回通过引用校验的原文；证据不足时给出相应说明。 |

[版本发布逻辑](app/rag/document_versions.py) · [规格对比算法](app/rag/spec_diff.py) · [引用校验](app/rag/evidence.py) · [项目架构](docs/architecture.md)

## 评测与验证范围

基于 TMP116、TMP117 的公开数据手册整理了 30 道标注题。离线对照中，三种策略均在 26 道可回答题中有 **25 道**于前五个候选内找到全部必需章节。最终有 **18/30** 道回答通过规则评分，4 道资料不足题均正确拒答。例如跨文档题 Q25 需要同时回答电源上限和寄存器地址，重排找全了两段证据，单句抽取仍漏答了一项。

上述数字来自 LSA、TF-IDF、BM25 与抽取式回答的本地基线。真实 BGE、Milvus、MongoDB 和聊天模型的端到端指标待实测。完整环境可运行服务对照和临时集合上的集成测试。[题库、指标定义与运行命令](evaluation/README.md)

## 运行服务

使用 Python 3.11+ 和 uv。在仓库根目录安装依赖，复制配置模板，再填写实际连接信息。

```powershell
uv sync
Copy-Item .env.example .env
```

文档发布和回滚使用 Milvus 与 MongoDB。向量检索和生成需要 BGE-M3、重排模型与聊天服务；PDF 解析、图片处理和联网检索分别使用 MinerU、MinIO／视觉模型和 DashScope MCP。具体配置见[环境变量模板](.env.example)。

分别在两个终端启动导入和查询服务，各服务的 `/docs` 提供交互式 API 文档，`/health` 提供健康检查。

```bash
uv run uvicorn app.api.http.import_server:app --host 127.0.0.1 --port 8000
uv run uvicorn app.api.http.query_server:app --host 127.0.0.1 --port 8001
```

| 接口 | 用途 |
| --- | --- |
| `POST /upload`、`GET /status/{task_id}` | 上传 PDF 或 Markdown，查询任务状态。上传表单支持 `item_name`、`document_id`、`document_version`。 |
| `GET /documents`、`GET /documents/{key}/versions` | 查看文档与已登记的发布历史。 |
| `GET /documents/{key}/compare?before=…&after=…` | 按两个历史批次只读对比规格表。 |
| `POST /documents/{key}/rollback` | 提交目标批次 `publication` 与列表中的 `expected_revision`，成功返回 204。 |
| `POST /query`、`GET /stream/{session_id}`、`GET /history/{session_id}` | 提问、接收 SSE 结果、查阅历史引用。 |

规格对比支持 Markdown 管道表。原文含有页码时可展示页码，其余引用按章节或切片定位。升级前仅登记生效批次的旧文档会保留该批次，发布时间显示为未知。
