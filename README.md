# 万龙滑雪学校 · 教练知识库与考试系统

## 目录结构

- `api/`：FastAPI + SQLAlchemy 2 + psycopg 3 后端接口与测试
- `web/`：Vue 3 + Vite + TypeScript 双入口前端（教练端 `/`、管理后台 `/admin/`）
- `worker/`：后台任务（夜间视频转码等）
- `db/`：数据库建表与迁移脚本
- `scripts/`：运维与部署脚本
- `tools/`：一次性数据处理工具
- `handoff/`：需求、规格、工单与验收脚本（只读）

## 本地开发准备

1. 复制 `.env.example` 为 `.env`，并填入随机生成的本地开发密钥（`.env` 与 `data/` 已加入 `.gitignore`，禁止提交到仓库）。
2. 创建 Python 3.12 虚拟环境并安装依赖：
   ```bash
   cd api
   uv venv --python 3.12 .venv
   uv pip install --python .venv/bin/python -r requirements.txt
   ```
3. 启动后端接口：
   ```bash
   cd api
   .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
   ```
4. 运行后端测试：
   ```bash
   cd api
   .venv/bin/python -m pytest -q
   ```
5. 前端构建与开发：
   ```bash
   cd web
   npm ci
   npm run build
   # 本地开发服务器（已代理 /api 与 /hls 到 http://127.0.0.1:8000）
   npm run dev
   ```
