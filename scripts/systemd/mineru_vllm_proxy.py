#!/usr/bin/env python3
"""
MinerU vLLM 按需唤醒 + 闲置自停 代理（容器化版本）。

设计背景：本机 docker 网桥禁止容器经宿主网关访问宿主端口，因此代理不能跑在宿主，
必须作为容器接入同一 docker 网络（docker_default），用容器名与后端通信。

行为（模仿 llama.cpp"用时唤醒、闲时释放"，vLLM 自身不支持）：
  - 监听 :LISTEN_PORT(30000)。
  - 收到连接 → 若后端容器(BACKEND_HOST:BACKEND_PORT = mineru-openai-server:30000)未就绪，
    用 docker CLI `docker start <容器>` 拉起并等 /health。
  - 然后透明转发流量（支持流式/长连接）。
  - 后台线程：连续 IDLE_SECONDS 无活动 → `docker stop <容器>`，显存归零。

依赖：容器内需有 `docker` CLI 且挂载 /var/run/docker.sock。零 Python 第三方依赖。
"""
import os
import socket
import subprocess
import threading
import time
import urllib.request

LISTEN_HOST = os.getenv("MINERU_PROXY_HOST", "0.0.0.0")
LISTEN_PORT = int(os.getenv("MINERU_PROXY_PORT", "30000"))
# 独立的存活探测端口：docker healthcheck 只连这个端口，绝不触碰转发端口(LISTEN_PORT)。
# 这样 healthcheck 既不会刷新闲置计时器(touch)，也不会经 handle() 把后端唤醒。
HEALTH_PORT = int(os.getenv("MINERU_PROXY_HEALTH_PORT", "30001"))
BACKEND_HOST = os.getenv("MINERU_BACKEND_HOST", "mineru-openai-server")
BACKEND_PORT = int(os.getenv("MINERU_BACKEND_PORT", "30000"))
IDLE_SECONDS = int(os.getenv("MINERU_IDLE_SECONDS", "600"))      # 10 分钟无活动则停
HEALTH_TIMEOUT = int(os.getenv("MINERU_HEALTH_TIMEOUT", "300"))  # 拉起后最多等 5 分钟 healthy
CONTAINER = os.getenv("MINERU_SERVER_CONTAINER", "mineru-openai-server")
DOCKER_BIN = os.getenv("MINERU_DOCKER_BIN", "docker")

_last_activity = time.time()
_lock = threading.Lock()
_starting = threading.Lock()  # 防止并发重复拉起
_conn_lock = threading.Lock()
_conns = 0  # 当前在途转发连接数(诊断 + 观察突发并发)

# 后端连接突发重试：整本书(数百页)会瞬间打开 ~100 条并发连接，单次 connect 偶发超时/瞬断
# 会被误判为"后端挂了"而 client.close()，客户端即收到 "Server disconnected"。改为带退避的重试。
BACKEND_CONNECT_TIMEOUT = int(os.getenv("MINERU_BACKEND_CONNECT_TIMEOUT", "10"))
BACKEND_CONNECT_RETRIES = int(os.getenv("MINERU_BACKEND_CONNECT_RETRIES", "5"))


def log(msg):
    print(f"[mineru-vllm-proxy] {msg}", flush=True)


def _docker(*args):
    return subprocess.run([DOCKER_BIN, *args], capture_output=True, text=True)


def backend_healthy():
    try:
        with urllib.request.urlopen(
            f"http://{BACKEND_HOST}:{BACKEND_PORT}/health", timeout=2
        ) as r:
            return r.status == 200
    except Exception:
        return False


def backend_busy():
    """vLLM 是否还有在跑/排队的请求。架构改为 API 直连 server 后，解析流量不再经本代理，
    故不能只看本代理转发的字节是否空闲——必须直接问 vLLM 的 metrics，否则会把正在解析的
    长任务(整本书)中途 docker stop 掉。任一 running/waiting > 0 即视为忙。"""
    try:
        with urllib.request.urlopen(
            f"http://{BACKEND_HOST}:{BACKEND_PORT}/metrics", timeout=2
        ) as r:
            body = r.read().decode("utf-8", "ignore")
    except Exception:
        return False  # 取不到 metrics 时不阻止停机(健康检查另有 deadline 兜底)
    for line in body.splitlines():
        if line.startswith("#"):
            continue
        if "num_requests_running" in line or "num_requests_waiting" in line:
            try:
                if float(line.rsplit(" ", 1)[1]) > 0:
                    return True
            except (ValueError, IndexError):
                pass
    return False


def ensure_backend_up():
    if backend_healthy():
        return True
    with _starting:
        if backend_healthy():
            return True
        log(f"backend not ready -> docker start {CONTAINER} ...")
        res = _docker("start", CONTAINER)
        if res.returncode != 0:
            log(f"docker start failed: {res.stderr.strip()}")
            return False
        deadline = time.time() + HEALTH_TIMEOUT
        while time.time() < deadline:
            if backend_healthy():
                log("backend healthy.")
                return True
            time.sleep(2)
        log("backend did not become healthy in time.")
        return False


def stop_backend():
    log(f"idle {IDLE_SECONDS}s -> docker stop {CONTAINER}, releasing VRAM.")
    res = _docker("stop", CONTAINER)
    if res.returncode != 0:
        log(f"docker stop failed: {res.stderr.strip()}")


def idle_watcher():
    while True:
        time.sleep(30)
        with _lock:
            idle = time.time() - _last_activity
        if idle < IDLE_SECONDS:
            continue
        if not backend_healthy():
            continue
        # 直连架构下解析流量不经本代理：必须确认 vLLM 真的没有在跑/排队的请求，才停机，
        # 否则会把正在直连解析的长任务中途 kill 掉。忙则把活动时间往后推，下个周期再看。
        if backend_busy():
            touch()
            continue
        stop_backend()


def touch():
    global _last_activity
    with _lock:
        _last_activity = time.time()


def pump(src, dst):
    """单向转发 src->dst，直到 src 读到 EOF 或出错。只有真正有字节流动才算活动(touch)。

    关键：src 这端读完(EOF)后，只对 dst **半关闭写方向**(SHUT_WR)以传播 EOF，
    绝不 SHUT_RDWR 两端整条连接。早期版本两端都 shutdown(SHUT_RDWR)，会在一端正常半关闭时
    把整条 TCP 连接拆掉——而 http-client 用的是连接池+keep-alive，被拆的连接客户端仍以为可复用，
    复用时即报 "Server disconnected without sending a response"。整本书(数百页)大量复用池化连接，
    必然踩中，单页/少页因复用少而侥幸不中。两个 pump 线程各自半关，连接才会被干净地双向关闭。"""
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
            touch()
    except OSError:
        # 出错时对端整条连接已不可用，强制拆掉以免悬挂
        try:
            dst.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        return
    # src 干净 EOF：只半关 dst 的写方向，传播 EOF，保留反方向直到对面 pump 也完成
    try:
        dst.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def connect_backend():
    """带退避重试地连后端，吸收突发并发下的瞬时 connect 失败/超时。成功返回 socket，失败返回 None。"""
    delay = 0.2
    for attempt in range(1, BACKEND_CONNECT_RETRIES + 1):
        try:
            return socket.create_connection(
                (BACKEND_HOST, BACKEND_PORT), timeout=BACKEND_CONNECT_TIMEOUT
            )
        except OSError as e:
            if attempt == BACKEND_CONNECT_RETRIES:
                log(f"connect backend failed after {attempt} tries (active={_conns}): {e}")
                return None
            time.sleep(delay)
            delay = min(delay * 2, 2.0)
    return None


def handle(client):
    # 注意：此处不再 touch()。仅"建立连接"不算活动，否则任何 TCP 连接(含探活/扫描)
    # 都会刷新闲置计时器，导致后端永不释放显存。活动只由 pump() 在真正转发字节时记录。
    global _conns
    with _conn_lock:
        _conns += 1
    try:
        if not ensure_backend_up():
            try:
                client.sendall(b"HTTP/1.1 503 Service Unavailable\r\n"
                               b"Content-Length: 21\r\n\r\nbackend start failed\n")
            finally:
                client.close()
            return
        backend = connect_backend()
        if backend is None:
            client.close()
            return
        t1 = threading.Thread(target=pump, args=(client, backend), daemon=True)
        t2 = threading.Thread(target=pump, args=(backend, client), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        client.close()
        backend.close()
    finally:
        with _conn_lock:
            _conns -= 1


def health_server():
    """独立存活端口：接受连接后立刻关闭，不触碰 handle()/touch()/后端。
    docker healthcheck 连这里即可确认代理进程存活，且不会唤醒后端或刷新闲置计时器。"""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((LISTEN_HOST, HEALTH_PORT))
    srv.listen(16)
    log(f"health probe listening on {LISTEN_HOST}:{HEALTH_PORT} (passive, never wakes backend)")
    while True:
        try:
            c, _ = srv.accept()
            c.close()
        except OSError:
            pass


def main():
    threading.Thread(target=idle_watcher, daemon=True).start()
    threading.Thread(target=health_server, daemon=True).start()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((LISTEN_HOST, LISTEN_PORT))
    srv.listen(512)  # 整本书突发并发(~100 连接)需要更大 accept backlog
    log(f"listening on {LISTEN_HOST}:{LISTEN_PORT} -> {BACKEND_HOST}:{BACKEND_PORT}, "
        f"idle stop after {IDLE_SECONDS}s")
    while True:
        client, _ = srv.accept()
        threading.Thread(target=handle, args=(client,), daemon=True).start()


if __name__ == "__main__":
    main()
