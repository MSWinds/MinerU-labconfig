# MinerU 服务使用指南

> 面向实验室同学的傻瓜教程。服务已经部署好了，你不需要安装任何东西。

---

## 服务地址

| 服务 | 地址 | 用途 |
|---|---|---|
| **网页界面 (UI)** | http://134.173.236.127:7860 | 上传文件、手动操作，日常用这个 |
| **API 接口** | http://134.173.236.127:8000 | 批量处理、脚本调用 |
| **API 文档** | http://134.173.236.127:8000/docs | 接口参数说明，可在线试调 |

---

## 一、网页界面（推荐新手）

打开 http://134.173.236.127:7860，界面如下：

```
┌──────────────────┬──────────────────┬──────────────────┐
│  左栏：上传/设置  │   中栏：文档预览  │  右栏：输出结果   │
└──────────────────┴──────────────────┴──────────────────┘
```

### 操作步骤

1. **上传文件** — 把 PDF / 图片 / Word / PPT / Excel 拖进左上角的上传框
2. **选解析后端**（默认 Hybrid，一般不用改）：
   - `Hybrid` — 推荐，精度最高，中英文都支持
   - `VLM` — 纯大模型解析，中英文文档效果极好
   - `Pipeline` — 传统多模型流水线，速度快，支持 109 种语言
3. **点击「转换」** — 等待处理完成
4. **查看结果** — 右栏显示渲染后的 Markdown；点「结果文件」可下载 ZIP 压缩包

### 高级选项（点「Advanced options」展开）

| 选项 | 说明 |
|---|---|
| 启用表格识别 | 默认开启，关闭后表格以图片形式保留 |
| 启用公式识别 | 默认开启，关闭后公式以图片形式保留 |
| 最大转换页数 | 默认处理全文，可限制页数加快速度 |
| 强制启用 OCR | 扫描版 PDF 识别很差时才勾选 |

---

## 二、批量处理（用 API）

适合需要处理很多文件、或者要在自己代码里调用的场景。

### 最简单的调用示例

```python
import requests

# 单个文件
with open("my_paper.pdf", "rb") as f:
    response = requests.post(
        "http://134.173.236.127:8000/file_parse",
        files={"files": f},
        data={"backend": "vlm-auto-engine"},
    )

result = response.json()
print(result["results"]["my_paper"]["md_content"])  # Markdown 文本
```

### 批量处理多个文件

```python
import requests

pdf_paths = ["paper1.pdf", "paper2.pdf", "paper3.pdf"]

files = [("files", open(p, "rb")) for p in pdf_paths]
response = requests.post(
    "http://134.173.236.127:8000/file_parse",
    files=files,
    data={
        "backend": "vlm-auto-engine",
        "return_md": True,
        "return_content_list": True,  # 同时返回结构化 JSON
    },
)

result = response.json()
for file_stem, item in result["results"].items():
    print(f"===== {file_stem} =====")
    print(item["md_content"])
```

> API 返回的是一个对象，Markdown 位于 `results` 字段下，key 通常是文件名去掉扩展名。
> 例如 `my_paper.pdf` 对应 `result["results"]["my_paper"]["md_content"]`。

### 常用参数说明

| 参数 | 默认值 | 说明 |
|---|---|---|
| `files` | 必填 | 支持一次传多个文件 |
| `backend` | `hybrid-auto-engine` | 见下方后端选择 |
| `return_md` | `true` | 返回 Markdown 文本 |
| `return_content_list` | `false` | 返回结构化 JSON（段落、表格、图片分块） |
| `return_images` | `false` | 返回提取出的图片 |
| `response_format_zip` | `false` | 打包成 ZIP 文件返回 |
| `start_page_id` | `0` | 从第几页开始（0-based） |
| `end_page_id` | `99999` | 到第几页结束（0-based） |

### 后端选择

| 参数值 | 对应 UI 选项 | 适用场景 |
|---|---|---|
| `hybrid-auto-engine` | Hybrid | 推荐默认，精度高，多语言 |
| `vlm-auto-engine` | VLM | 中英文学术文档，精度最高 |
| `pipeline` | Pipeline | 非中英文语言，或资源受限时 |

> **直接用上面的参数值即可，三个都能用。** 你不需要、也不要传 `server_url`：
> `hybrid-auto-engine` / `vlm-auto-engine` 会由服务端自动转发到常驻的 GPU 推理服务，
> 无需你关心后端在哪。（之前若遇到「前两个用不了、只有 pipeline 能用」，已修复。）

### 只处理部分页（节省时间）

```python
data = {
    "backend": "vlm-auto-engine",
    "start_page_id": 0,   # 第 1 页
    "end_page_id": 9,     # 到第 10 页（含）
}
```

### 返回 ZIP 文件（包含 Markdown + 图片）

```python
response = requests.post(
    "http://134.173.236.127:8000/file_parse",
    files={"files": open("paper.pdf", "rb")},
    data={
        "backend": "vlm-auto-engine",
        "response_format_zip": True,
        "return_images": True,
    },
)

with open("result.zip", "wb") as f:
    f.write(response.content)
```

> 注意：`response_format_zip=true` 时返回的是 ZIP 二进制，不能再用 `response.json()` 解析。

---

## 三、查看完整 API 文档

打开 http://134.173.236.127:8000/docs

里面可以看到所有参数的详细说明，还可以直接在页面上填参数、上传文件试调，不用写代码。

---

## 常见问题

**Q：第一次处理很慢，要等很久？**
A：正常。为了不长期占用实验室 GPU 显存，VLM 推理服务在**空闲约 10 分钟后会自动休眠释放显存**。
你发起请求时，如果它正在休眠，会先自动唤醒（从磁盘把模型加载到 GPU，约 1-2 分钟），之后这一批
和后续请求都很快。也就是说：**长时间没人用之后的第一次请求会慢，属正常现象，不用重试。** 客户端
超时建议设到 300 秒以上（示例里用的 600 秒）。

**Q：调用 `vlm-auto-engine` / `hybrid-auto-engine` 报错或卡住、只有 `pipeline` 能用？**
A：这是已修复的老问题，原因是这两个后端曾在 API 端误起了第二个 GPU 引擎导致显存不足。现在三个
后端都能正常用，直接传参数值即可，**不要自己传 `server_url`**。若仍异常，联系管理员确认服务版本。

**Q：处理中文 PDF 用哪个后端最好？**
A：`vlm-auto-engine` 或 `hybrid-auto-engine`，两个都很好，可以都试试比较一下。

**Q：表格识别出来是什么格式？**
A：HTML 格式，嵌在 Markdown 里，可以直接渲染成表格。

**Q：公式识别出来是什么格式？**
A：LaTeX 格式，用 `$...$` 或 `$$...$$` 包裹。

**Q：支持哪些文件格式？**
A：PDF、图片（JPG/PNG）、Word（DOCX）、PowerPoint（PPTX）、Excel（XLSX）。

**Q：API 调用出错 422？**
A：参数格式不对，去 http://134.173.236.127:8000/docs 对照参数说明检查一下。

**Q：整本书/几百页的大 PDF 报 409（"Task execution failed" / "Server disconnected"）？**
A：这是已修复的问题。之前整本书会让推理服务在高并发下断连导致整个任务失败（单页、几十页正常，
整本就崩）。现在已修好，整本几百页可以一次性发。若你用的是较老的客户端脚本，确认：
①超时设到 600 秒以上（整本要跑几分钟）；②不要自己传 `server_url`。仍异常就联系管理员。

**Q：处理大文件要注意什么？**
A：①客户端 `timeout` 设大（600 秒起）；②第一份会先唤醒服务（约 1-2 分钟），之后快；
③如果只需要其中几页，用 `start_page_id`/`end_page_id` 限定范围会快很多。
