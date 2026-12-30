# XCAGI vendored langgraph-checkpoint-sqlite (LG-W0-04)

以 [LangGraph 3.1.1 的 SQLite 包](https://github.com/langchain-ai/langgraph/tree/b2926a0ff9589c28c7e01fe7cdbb337b86d5a4b4/libs/checkpoint-sqlite) 为基线，保留 MIT 许可证。本地 3.1.2 回补官方命名空间校验，保留缓存和异常兼容处理。同步存储继承基类的批量 GET 和过滤条件生成逻辑。
依赖 `langgraph-checkpoint` 经 `[tool.uv.sources]` 指向 `../../xcagi_langgraph_checkpoint`。

`python verify_vendor.py --offline` 校验来源记录、许可证、补丁及两份清单，逆向还原上游再正向重放。去掉 `--offline` 还会从上游获取固定提交核对完整清单。
为保留上游 SQL 行尾空格，沿用 PostgreSQL 的 Base64 存储方式。用 `python -m base64 -d patches/xcagi-runtime-and-namespace-validation.patch.b64` 审阅 Git diff。编码前后的 SHA-256 见 `PROVENANCE.json`。
