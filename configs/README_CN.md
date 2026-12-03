# 配置入口

**中文** | [English](README_EN.md)

首次使用先按[快速上手](../Quick_Start_CN.md)配置本机演示 OpenSearch。环境优先级、完整参数表和生效时机见[配置指南](../docs/Configuration_Guide_CN.md)。

## 默认知识库

默认 B/C 发布和查询只需本机独立 OpenSearch 地址及集群 UUID。在正确的项目中保留并编辑本机 `.env`。默认已发布库自动发现，补充授权库见[库目录与查询目标](../docs/Configuration_Guide_CN.md#catalog)。

## 模型和诊断

启用 Agentic Ask 时，将[模型模板](llm.config.example.toml)复制为尚未存在的 `llm.config.toml`，按[模型配置](../docs/Configuration_Guide_CN.md#model-config)填写端点。密钥仅由本地 `.env` 或进程中的 `LLM_API_KEY` 提供。研究预算用 [agent.yaml](agent.yaml)，排错优先用[平台诊断摘要](../docs/KB_TOOL_DIAGNOSTIC_CN.md#debug)。

## 管理员配置

[显式查询样例](query.example.json)用于管理员核验查询配置。

## 第一次配置时编辑哪些文件

从[环境模板](../.env.example)开始。只做 Basic Query 可先跳过模型和其他可选配置。
