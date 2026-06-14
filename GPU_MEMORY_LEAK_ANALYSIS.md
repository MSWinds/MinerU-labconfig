# MinerU GPU 显存泄漏 — 诊断与本地落地方案

> 本文基于本机实际部署（GPU0 A4000 16GB 独占给 MinerU；GPU1 给 llama.cpp）核实后重写。
> 上一版只给了"理论方向"，这一版给可直接执行的步骤。

---

## 1. 实测诊断（已核实，非推测）

抓到的进程树（`pstree -sp` + `docker top mineru-gradio`）：

```
mineru-gradio 容器 (端口 7860, 用户 UI 入口)
  └─ python3 -m mineru.cli.fast_api --host 127.0.0.1 --port 58581   ← gradio 自己内部拉起的 worker
       └─ VLLM::EngineCore (PID 1089907)  ← 霸占 7884 MiB，闲置不释放
```

同时 `mineru-api` 容器（端口 18088）也在跑，但 **gradio 根本没用它**。

### 根因（两层）

1. **gradio 内嵌了一个独立 vLLM 引擎。**
   gradio 的 `--api-url` 没设置 → 它会"自己启动一个本地 mineru-api 服务"
   （见 [gradio_app.py:1554](mineru/cli/gradio_app.py#L1554) 的 help 文案）。
   这个内嵌 worker 跑完不退、vLLM 引擎不释放 → 常驻 7.9GB。
   它和独立的 `mineru-api` 容器完全重复。

2. **`vllm-engine` / `hybrid-engine` 本地模式本身就是"每个 worker 内嵌一个引擎"。**
   默认后端是 `hybrid-engine`（[backend_options.py:11](mineru/cli/backend_options.py#L11)），
   即只要用户在 UI 里用默认后端，worker 就会本地拉 vLLM。
   并发两个任务 → 两个引擎各申请显存 → A4000 16GB 不够 → OOM。

> 结论：这不是"bug 导致的内存泄漏"，而是**架构错配**——把重量级常驻服务（vLLM）
> 当成可随用随起的库在用。`kill` 进程或调 `MINERU_VIRTUAL_VRAM_SIZE` 都只是打补丁。

---

## 2. 关于"像 llama.cpp 那样闲置睡眠"——必须先讲清楚的事实

你问的是：能不能像现在 llama.cpp 那样闲时睡眠、用时唤醒？

- **vLLM 原生不支持**这种 idle-sleep/wake。它只有实验性的 `sleep_level` API，
  需要手动调、不稳定，且唤醒仍要重新分配显存，救不了并发 OOM。MinerU 也**没有**这个指南。
- 你们现在的 `llama-cpp-server` 其实**也不是自动睡眠**：它是 `restart: unless-stopped`
  常驻，命令里没有 idle-timeout，25GB 一直占着，靠手动 `docker stop` 才释放。
  也就是说"闲置自动睡眠"这个能力，目前两边都没有，是我们这次要新建的。

我们选定的形态：**闲置自停 + 按需拉起**（systemd 管理 docker 容器）。
效果最接近你想要的 llama.cpp 体验：闲时显存 0，首个请求自动拉起（首次约 30s 加载），
之后多人共享同一个常驻引擎；连续 N 分钟无请求自动停、释放显存。

---

## 3. 目标架构

```
gradio(7860) ─┐                              ┌─ 闲置 N 分钟自动停（显存归零）
              ├─→ 常驻 vLLM server (30000) ──┤
api 直连 ─────┘   = mineru-openai-server     └─ 首个请求自动拉起（systemd path/socket 触发）
                  GPU0，单实例，显存只申请一次

关键：gradio 和 api 都不再内嵌引擎，全部走 *-http-client → 30000
```

三件事缺一不可：
1. 起一个**常驻** `mineru-openai-server`（30000），限定显存比例。
2. 让 gradio / api **不再内嵌引擎**，改走 `*-http-client` 指向 30000。
3. 给这个 server 套上 **systemd 闲置自停 + 按需拉起**。

---

## 4. 落地步骤

### 4.1 改 docker/compose.yaml

让常驻 server 限定显存，并让 gradio 默认走 http-client（不再内嵌）。
（具体改动见本仓库已修改的 `docker/compose.yaml`，下方为要点。）

- `mineru-openai-server`：加 `--gpu-memory-utilization 0.6`（A4000 独占，约 10GB，KV cache 足够），
  端口改 `30001:30000`（让出 30000 给代理）。
- `mineru-gradio`：加 `--enable-http-client true --api-url http://mineru-api:8000`
  让它转发给独立 api、不再自己拉 worker；加 `extra_hosts` 与 `MINERU_DEFAULT_SERVER_URL`。
- `mineru-api`：加 `--allow-public-http-client`（绑 0.0.0.0 时默认会禁用 http-client/server_url，
  必须显式放开，内网部署 SSRF 风险可接受）；加 `extra_hosts` 让容器经 `host.docker.internal` 访问宿主代理。

> 后端类型（`hybrid-engine` vs `hybrid-http-client`）原本是**每个请求传入**的。本方案已在
> [gradio_app.py:1854](mineru/cli/gradio_app.py#L1854) 把 UI 默认后端在 `--enable-http-client` 时
> 设为 `hybrid-http-client`、server_url 默认 `host.docker.internal:30000`（见 §6），
> **用户无需手动改任何选项，开箱即走常驻 server。**

### 4.2 闲置自停 + 按需拉起（容器化代理）

> 最初想用宿主 systemd + `host.docker.internal` 回连，但**本机 docker 网桥禁止容器经宿主网关
> 访问宿主端口**（实测超时）。故改为：代理作为容器接入 `docker_default`，用容器名通信。

- `mineru-vllm-proxy` 容器（复用 `mineru:latest`，挂宿主 `docker` 二进制 + `docker.sock`）：
  监听 30000 → 首请求 `docker start mineru-openai-server` 并等 /health → 透明转发；
  连续 10 分钟无活动 `docker stop`，显存归零。
- `mineru-openai-server`：`restart: "no"`（否则 docker 会自动重启被代理停掉的容器），
  不映射宿主端口，只走容器网。

脚本 `scripts/systemd/mineru_vllm_proxy.py`，部署/验证/调参/回退见 `scripts/systemd/README.md`。
**本方案已在本机部署并端到端验证通过**（闲置 GPU0≈0；唤醒后≈9.3GB；demo1.pdf 解析 completed）。

---

## 5. 应急清理（过渡期）

当前那个 7.9GB 僵尸可以立刻清掉（它在 gradio 容器内部）：

```bash
# 最干净：重启 gradio 容器即可带走内嵌 worker
docker restart mineru-gradio
# 或精确 kill（PID 以实际为准）
sudo kill -9 <VLLM::EngineCore_PID> <mineru.cli.fast_api_PID>
```

---

## 6. 已固化进代码：默认走常驻 server

为避免用户误选内嵌引擎后端，已改 [gradio_app.py:1854](mineru/cli/gradio_app.py#L1854)：
当 `--enable-http-client` 开启时，UI 默认后端为 `hybrid-http-client`，
server_url 默认 `http://host.docker.internal:30000`（可用环境变量 `MINERU_DEFAULT_SERVER_URL` 覆盖）。

> 这是对上游源码的侵入式改动，**升级 MinerU 时需重新打补丁**。改动很小（两处），
> 见 git diff `mineru/cli/gradio_app.py`。若日后上游提供等价开关，可移除本补丁。
