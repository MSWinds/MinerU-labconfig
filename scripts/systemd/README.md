# MinerU vLLM — 按需唤醒 + 闲置自停（容器化代理）

让常驻 vLLM server 像 llama.cpp 那样"用时拉起、闲时释放显存"。
vLLM 自身不支持闲置睡眠，这里用一个零依赖的 Python 代理容器实现。

> 注意：本目录名为 `systemd/` 是历史原因。**最终方案不用 systemd**——代理已容器化、由
> docker compose 管理。这里只保留代理脚本 `mineru_vllm_proxy.py`，`.service` 文件已废弃。

## 为什么是容器化代理（而非宿主 systemd）

最初设计让代理跑在宿主、容器经 `host.docker.internal` 回连。但**本机 docker 网桥禁止容器
经宿主网关访问宿主端口**（实测超时）。因此代理必须作为容器接入同一 docker 网络
（`docker_default`），用容器名 `mineru-openai-server:30000` 与后端通信。

## 组成（全部在 docker/compose.yaml 的 `openai-server` profile）

| 服务 | 作用 |
|------|------|
| `mineru-vllm-proxy` | 监听 :30000(转发/唤醒) 与 :30001(被动探活)；被 poke 时 `docker start` server 并等 /health；闲置 10 分钟且 vLLM 无在跑请求时 `docker stop`，释放显存。复用 `mineru:latest`(含 python3)，挂载宿主 `docker` 二进制 + `docker.sock` |
| `mineru-openai-server` | 常驻 vLLM(`--gpu-memory-utilization 0.6 --mm-processor-cache-gb 0`，约 9.3GB)。`restart: "no"`，由代理按需启停；不映射宿主端口，只走容器网 |

### 数据路径直连 server，代理只管唤醒（关键架构，别改回经代理）

整本书(数百页)曾报 409，真因有二，均**非**"请求太大"：
1. **vLLM 多模态缓存竞态**：vllm 0.21.0 的 `mm_receiver_cache` 高并发下丢条目 →
   `AssertionError: Expected a cached item for mm_hash=...` → 500。
   **修法**：server 加 `--mm-processor-cache-gb 0`（关掉该缓存，重算换稳定）。
2. **裸 TCP 代理 + HTTP keep-alive 连接池的断连竞态**：uvicorn ~5s 关掉空闲 keep-alive 连接，
   而代理把这条已被服务端关闭的连接仍当通路，客户端(httpx 连接池)复用时即
   `RemoteProtocolError: Server disconnected` → 任务 failed → API 409。整本书大量池化复用必中。
   **修法**：解析流量**直连** `mineru-openai-server:30000`，不经代理 → 竞态消失（267 页实测稳过）。

于是职责拆开：
- **数据路径**：api 解析直连 server（`MINERU_DEFAULT_SERVER_URL=http://mineru-openai-server:30000`）。
- **唤醒**：api 解析前 poke 代理（`MINERU_WAKE_URL=http://mineru-vllm-proxy:30000`）触发 `docker start`，
  再轮询直连 server 的 `/health` 直到就绪（`api_request.py` 的 `_ensure_server_awake()`）。
- **闲置自停防误杀**：因解析不再经代理，`idle_watcher` 不能只看转发字节，必须读 vLLM `/metrics`
  的 `num_requests_running`/`waiting`——有在跑/排队就不停，避免把直连的整本书长任务中途 kill。

### 唤醒只由"真实请求"触发（关键设计，别改坏）

- **闲置计时**：只有 `pump()` 在真正转发字节时才 `touch()`。仅"建立 TCP 连接"不算活动——
  否则任何探针/扫描连一下就会把闲置计时器顶住，server 永不睡眠（这正是历史 bug 的根因）。
- **探活走独立端口 30001**：docker healthcheck 连 :30001（accept 后立刻 close，不经 `handle()`、
  不 `touch()`、不碰后端）。**绝不能让 healthcheck 连 :30000**——连转发端口会经
  `handle()`→`ensure_backend_up()` 把 vLLM 唤醒，且刷新闲置计时，"闲时释放"彻底失效。
- **转发端口 30000 不发布到宿主**：只供 api/gradio 经容器名 `mineru-vllm-proxy:30000` 访问。
  若发布到 `0.0.0.0:30000`，对宿主该端口的任意 TCP 连接（端口扫描、666 主页探针误配、误触）都会
  唤醒 vLLM。故不发布——**只有点进 UI 卡片真正解析、或调 API 解析，才会真唤醒。**
  666 主页(server-gateway monitor)只探 gradio :7860 的首页 HTML，不触发解析，不会唤醒 server。

配套改动：
- `mineru-api`：`--allow-public-http-client`（绑 0.0.0.0 时默认禁用 http-client，必须放开）；
  `--max-concurrency 30`（默认 100 过载本卡 ~58x 安全并发）；
  `MINERU_DEFAULT_SERVER_URL=http://mineru-openai-server:30000`（解析**直连** server）、
  `MINERU_WAKE_URL=http://mineru-vllm-proxy:30000`（仅唤醒走代理）；挂载本地 `api_request.py` 补丁。
- `mineru-gradio`：`--enable-http-client true --api-url http://mineru-api:8000`（不再内嵌引擎）；
  挂载本地 `gradio_app.py` 补丁。（gradio 把解析转给 api，由 api 直连 server。）
- `gradio_app.py`：UI 默认后端在 `--enable-http-client` 时为 `hybrid-http-client`。
  **用户无需手动改任何选项，开箱即走常驻 server。**
- `api_request.py`：`_apply_default_server_url()` 把进程内引擎后端(`vlm-engine`/`hybrid-engine`，
  含旧别名 `vlm-auto-engine`/`hybrid-auto-engine`)透明改写为对应 `*-http-client` + 直连 server_url，
  并 `_ensure_server_awake()` 解析前唤醒 server。**同事用 `vlm-auto-engine`/`hybrid-auto-engine`
  调 API 即走常驻 server，不会在 API 端自起 vLLM 把 GPU OOM。** UI 与 API 共享同一个常驻/挂起的 vLLM。

> 注：上面"转发端口不发布到宿主"仍成立——代理只用于唤醒(api 经容器名 poke)，解析流量不经它。

## 数据流

```
浏览器(7860) ─► mineru-gradio ─► mineru-api(8000) ──解析(直连)──► mineru-openai-server(30000, GPU0)
                                       │                                    ▲
                                       └─唤醒(poke)─► mineru-vllm-proxy(30000)│ docker start + 等 /health
                                                          └ 空闲 10min 且 vLLM 无在跑请求 → docker stop（显存归零）
```

## 部署（已在本机执行并验证通过）

```bash
cd /home/yuri/github_projects/_services/MinerU/docker

# 1) 创建但不启动 server 容器(让代理可 docker start，初始不占显存)
docker-compose -p docker -f compose.yaml --profile openai-server up -d --no-start mineru-openai-server

# 2) 启动代理
docker-compose -p docker -f compose.yaml --profile openai-server up -d mineru-vllm-proxy

# 3) 重建 api / gradio(应用新参数与补丁)
docker-compose -p docker -f compose.yaml --profile api    up -d --force-recreate mineru-api
docker-compose -p docker -f compose.yaml --profile gradio up -d --force-recreate mineru-gradio
```

## 验证（已通过）

```bash
# 闲置态：server 容器 Created/Exited，GPU0 MinerU 占用 ~0
docker ps -a --filter name=mineru-openai-server --format '{{.Names}} {{.Status}}'
nvidia-smi --query-gpu=index,memory.used --format=csv

# 手动触发唤醒(poke 代理，首次约 1-2 分钟加载)，之后 GPU0 占用 ~9.3GB
docker exec mineru-api python3 -c "import urllib.request; print(urllib.request.urlopen('http://mineru-vllm-proxy:30000/health',timeout=200).status)"

# 端到端解析(api 会自动唤醒 server 再直连解析)。同事直接用别名即可：
curl -sS -X POST http://localhost:8000/file_parse -F files=@../demo/pdfs/demo1.pdf \
  -F backend=vlm-auto-engine -F return_md=true
# 整本书(数百页)也一次性发，超时给足(>600s)：
# curl --max-time 1200 -sS -X POST http://localhost:8000/file_parse -F files=@/path/to/book.pdf \
#   -F backend=vlm-auto-engine -F return_md=true

# 看代理唤醒/自停日志
docker logs -f mineru-vllm-proxy
```

UI：浏览器开 7860，后端与 server_url 已默认填好，直接传文件即可，第一份会自动唤醒 server。

## 调参

改 `compose.yaml` 中 `mineru-vllm-proxy` 的 `environment`：
- `MINERU_IDLE_SECONDS`：闲置多久自停（默认 600s）。
- 显存比例改 `mineru-openai-server` 的 `--gpu-memory-utilization`（默认 0.6）。

改完 `docker-compose -p docker -f compose.yaml --profile openai-server up -d --force-recreate mineru-vllm-proxy`。

## 回退

```bash
cd /home/yuri/github_projects/_services/MinerU/docker
docker-compose -p docker -f compose.yaml --profile openai-server down
# compose.yaml: 删除 mineru-vllm-proxy 服务；mineru-openai-server 改回 restart:always + ports 30000:30000；
# 删 api 的 --allow-public-http-client / MINERU_DEFAULT_SERVER_URL / api_request.py 挂载、
# gradio 的 http-client/api-url/volume。
```
