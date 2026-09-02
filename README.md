# PlateAgent：车牌识别 Agent 应用原型

[![Python](https://img.shields.io/badge/Python-3.12-blue)](https://www.python.org/)
[![tRPC-Agent](https://img.shields.io/badge/tRPC--Agent-SDK-green)](https://github.com/trpc-group/trpc-agent-python)
[![License](https://img.shields.io/badge/License-Apache%202.0-orange)](LICENSE)

PlateAgent 是一个基于 **tRPC-Agent SDK、Tesseract OCR、OpenCV、ChromaDB、FastAPI 和 Vue 3** 构建的本地车牌识别 Agent 应用原型。

项目重点不是训练新的车牌算法模型，而是实践一条可观察的 AI 应用工程链路：图像处理、OCR、条件路由、知识检索、Session/Memory、SSE 流式接口、前端展示和批量评测。

> 项目状态：个人学习与 PoC 原型，尚未生产部署，也不代表已被腾讯犀牛鸟开源计划收录或获奖。下文会明确区分已经实现的功能与当前限制。

## 项目概览

识别主流程由 GraphAgent 编排，当前源码共注册 7 个节点：

```text
image_path
    │
    ▼
preprocess → locate → recognize → validate
                                    │
                  ┌─────────────────┼────────────────┐
                  ▼                 ▼                ▼
             human_review       llm_verify      format_output
                  ▲                 │                ▲
                  └── VLM不可用/不确定 ──────────────┘
```

`segment` 垂直投影仍作为实验工具保留，但没有证据证明它能改善当前整牌
Tesseract OCR，因此不再伪装成主链必经节点。

项目同时提供一个独立的 LlmAgent 对话入口，用于自然语言交互和动态工具选择。识别主流程与对话入口的职责不同：

- GraphAgent：步骤由代码预先定义，更容易复现、跟踪和测试；
- LlmAgent：模型根据工具描述动态决定是否调用工具，更灵活但不确定性更高。

## 已实现功能

### 1. Tesseract 候选集 OCR

- OpenCV 预处理用于定位，定位坐标从原始彩色图裁剪车牌区域；
- 原图和定位区域都会进入 OCR 候选集，避免过紧裁剪删除省份字符；
- 如果首轮候选都不满足车牌结构，再对原图模糊副本补做一次 OCR；
- 候选选择优先合法结构，其次是长度接近 7/8 位，最后才比较置信度；
- 使用 `chi_sim + eng` 语言数据处理中文省份简称、字母和数字。

这是一条启发式选择策略，不代表已经得到最优阈值或生产级准确率。

### 2. 置信度条件路由

- 结构非法或任一识别项置信度低于 `0.5`：进入 `human_review`；
- 结构合法但存在低于 `0.85` 的识别项：进入 `llm_verify`；
- 其余情况：直接进入 `format_output`。

`llm_verify` 会先召回混淆字符候选，再调用可选的 OpenAI-compatible VLM。
只有合法的结构化结果和足够置信度才能通过；未配置、超时、低置信度或
响应非法都会使用 Graph interrupt 转人工复核，禁止 Top-1 盲替换。

### 3. ChromaDB 知识检索

项目维护三个 collection：

- `plate_blacklist`：车辆黑名单候选索引；
- `plate_specs`：车牌规范文档；
- `confusion_chars`：易混淆字符对照。

当前 `SimpleChineseEmbedding` 使用字符 1-gram/2-gram 计数向量和 L2 归一化，适合离线 Demo 和字符重合检索，不是通用语义 Embedding 模型。

当前 Demo JSON 是黑名单精确事实源；ChromaDB 只召回相似候选，向量距离
不能直接确认命中。生产升级时应由 MySQL/业务数据库替换 Demo JSON。

### 4. Session 与 Memory

- 默认使用 InMemory Session/Memory；
- 可通过环境变量切换 Redis 后端；
- 项目层负责服务选择、配置、Runner 注入和业务查询工具；
- Session/Event、存储服务和工具执行循环等通用机制来自 tRPC-Agent SDK。

### 5. FastAPI 与 SSE

- `GET /api/health`：健康检查；
- `POST /api/recognize`：运行 GraphAgent 识别流程并返回 SSE 事件；
- `POST /api/recognize/review`：提交人工决定并恢复同一个 Graph 检查点；
- `POST /api/chat`：运行 LlmAgent 对话并返回 SSE 事件；
- Vue 前端使用 `fetch + ReadableStream` 消费流式响应，并提供人工确认/拒绝卡片。

### 6. 评测骨架

- 30 张带 ground truth 的合成车牌图片；
- 整牌准确率和字符级准确率；
- 编辑距离 CER、平均耗时和 P95；
- 按清晰、模糊、倾斜、噪声条件分组；
- 系统异常、人工复核、自动放行精确率/覆盖率和错误拦截率；
- 可选 LLM Judge 辅助评分。

30 张图片主要由系统字体生成后添加扰动，只适合验证评测流程，不能代表真实道路或真实车牌场景效果。

当前代码在本机 Tesseract 5.4 环境对这 30 张图片的回归结果为：21/30
整牌正确（70%），字符准确率 83.8%，0 个系统异常；11 个自动放行结果
全部正确，9 个错误结果全部进入复核。完整证据见
[`eval/regression-after-fixes.md`](eval/regression-after-fixes.md)。

## 当前重要边界

为了避免把原型包装成生产系统，使用本项目时请注意：

1. 30 张图片主要是合成样本，70% 不能外推到真实道路；倾斜组仍只有 40%；
2. 当前 VLM 代码和失败降级已实现，但本次回归未配置真实视觉模型，不能声称完成了在线 VLM 效果验证；
3. 安全门控偏保守：自动覆盖率 36.7%，有 10 个正确结果也进入人工复核；
4. 字符分割和旧仿射工具是实验能力，不属于当前经过评测支持的主链；
5. 黑名单权威源仍是 Demo JSON；MySQL 生产事实源尚未接入；
6. `/api/recognize` 只允许项目目录内的本地图片，尚未实现安全上传、鉴权和限流；
7. 默认 InMemory 检查点不支持进程重启恢复，真实多实例服务需要外部持久化验证；
8. Docker Compose、Redis、OpenTelemetry、Spring Boot 后台等目录或配置存在，不等于已经完成生产部署验证。

## 快速开始

### 环境要求

- Python 3.12+
- Tesseract OCR 5.4（需要简体中文 `chi_sim` 和英文 `eng` 语言数据）
- Node.js 18+（运行 Vue 前端时需要）
- DeepSeek API Key
- Redis 可选，默认不启用

Windows 默认从以下位置寻找 Tesseract：

```text
C:\Program Files\Tesseract-OCR\tesseract.exe
```

仓库不会提交 `tessdata/` 中的大型语言文件。请在本地安装对应语言数据，或自行准备 `chi_sim.traineddata` 与 `eng.traineddata`。

### 1. 获取代码并安装Python依赖

```bash
git clone https://github.com/woshidage77/plate-agent.git
cd plate-agent

python -m venv .venv
```

Windows：

```powershell
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

macOS/Linux：

```bash
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. 配置环境变量

复制 `.env.example` 为 `.env`，至少填写：

```dotenv
DEEPSEEK_API_KEY=
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-chat
USE_REDIS=false
CHROMA_PERSIST_DIR=./chroma_data

# 可选；不填写则低置信度结果转人工
VLM_API_KEY=
VLM_BASE_URL=
VLM_MODEL=
```

`.env` 已被 Git 忽略，不要把真实密钥提交到仓库。

### 3. 启动FastAPI服务

```bash
python -m server.main --reload
```

启动后访问：

- API 文档：<http://localhost:8000/docs>
- 健康检查：<http://localhost:8000/api/health>

### 4. 启动Vue前端

打开另一个终端：

```bash
cd frontend
npm install
npm run dev
```

Agent 实验室：<http://localhost:3001/#/agent-lab>

前端的 `/agent-api/*` 请求会被 Vite 代理到 FastAPI 的 `/api/*`。完整后台页面还会访问 `8080` 端口；如果只体验 AgentLab，主要依赖 FastAPI 服务。

### 5. 调用识别接口

接口返回 `text/event-stream`，使用 `-N` 可以关闭 curl 缓冲：

```bash
curl -N -X POST http://localhost:8000/api/recognize \
  -H "Content-Type: application/json" \
  -d '{"image_path":"eval/dataset/test_plates/plate_001.jpg","user_id":"demo"}'
```

当前接口接收的是服务端能够访问的文件路径，只适用于本地演示。
路径必须位于 PlateAgent 项目目录内。

如果 SSE 返回 `review_required`，前端可直接填写人工结果；API 客户端则把
事件中的 `session_id` 与 `interrupt_id` 提交到 `/api/recognize/review`：

```json
{
  "user_id": "demo",
  "session_id": "原会话ID",
  "interrupt_id": "原中断ID",
  "status": "approved",
  "corrected_plate": "宁B66778"
}
```

## 运行评测

快速评测前 5 张图片：

```bash
python -m eval.main --limit 5
```

运行全部 30 张合成图片：

```bash
python -m eval.main
```

生成 Markdown 报告：

```bash
python -m eval.main --limit 5 --output report.md
```

启用 LLM Judge：

```bash
python -m eval.main --limit 5 --judge
```

评测结果会受 Tesseract 版本、语言数据、图片和当前代码影响。请以实际命令输出为准，不要沿用旧版本中的准确率数字。

## RAG验证脚本说明

项目提供：

```bash
python -m scripts.main_rag
```

该脚本会调用 `reset_knowledge_base()` 并重建 collection。运行前请确认当前 ChromaDB 数据可以恢复，或改用临时持久化目录，避免覆盖需要保留的本地数据。

## 项目结构

```text
plate-agent/
├── agent/
│   ├── graph_agent.py          # GraphAgent/LlmAgent创建与条件路由
│   ├── graph_nodes.py          # 7个图节点
│   ├── graph_state.py          # PlateState状态结构
│   ├── plate_validation.py     # 车牌结构校验与规范化
│   ├── vlm_verify.py           # 可选多模态复核与失败降级
│   ├── llm_agent.py            # 对话入口与FunctionTool注册
│   ├── session_manager.py      # Session/Memory服务配置
│   ├── telemetry.py            # OpenTelemetry节点追踪
│   ├── tools/                  # 图像处理、OCR与知识查询工具
│   └── knowledge/              # ChromaDB加载器和演示数据
├── server/                     # FastAPI、Pydantic和SSE接口
├── frontend/                   # Vue 3前端与AgentLab
├── eval/                       # 合成测试集、评测器和报告
├── scripts/                    # 对话、Graph、RAG等验证脚本
├── skills/                     # SKILL.md示例
├── backend/                    # Spring Boot管理后台原型
├── docker/                     # Docker/Compose实验配置
└── docs/                       # 项目方案、使用说明和实验报告
```

## 技术栈

- Agent：tRPC-Agent SDK、GraphAgent、LlmAgent、FunctionTool
- OCR/CV：Tesseract 5.4、pytesseract、OpenCV、Pillow、NumPy
- 知识检索：ChromaDB、自定义字符 n-gram Embedding
- 服务：FastAPI、Pydantic、SSE、Uvicorn
- 会话：InMemory Session/Memory、Redis（可选）
- 前端：Vue 3、Vite、Pinia、ECharts
- 评测与观测：确定性指标、可选 LLM Judge、OpenTelemetry

## 后续改进方向

- 使用合规真实样本建立可复现基线和失败案例集；
- 用真实道路样本评估定位 ROI、原图 fallback 和字符分割的增益；
- 根据验证集校准置信度阈值和人工复核策略；
- 配置并评测真实 VLM，比较其复核准确率、延迟和成本；
- 用 MySQL/业务数据库替换 Demo JSON 权威事实源；
- 为上传、路径、鉴权、限流、日志和异常增加生产安全边界；
- 对比精确查询、关键词检索、向量检索和混合检索的真实收益；
- 补充接口测试、故障注入和端到端部署验证。

## 开源计划说明

本项目围绕 [腾讯犀牛鸟开源人才培养计划](https://opensource.tencent.com/) 与 tRPC-Agent 生态进行个人学习和实践，不代表项目已获奖、入选或被官方采用。

## 许可证

本项目使用 [Apache License 2.0](LICENSE)。

---

作者：张正浩（[GitHub @woshidage77](https://github.com/woshidage77)）
