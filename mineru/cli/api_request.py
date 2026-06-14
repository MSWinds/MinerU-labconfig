# Copyright (c) Opendatalab. All rights reserved.
import os
import time as _time
import urllib.request as _urllib_request
from dataclasses import dataclass
from typing import Annotated, Optional

from fastapi import File, Form, HTTPException, Request, UploadFile

from mineru.cli.backend_options import (
    BACKEND_HYBRID_ENGINE,
    BACKEND_HYBRID_HTTP_CLIENT,
    BACKEND_SCHEMA_EXTRA,
    BACKEND_VLM_ENGINE,
    BACKEND_VLM_HTTP_CLIENT,
    DEFAULT_BACKEND,
    DEFAULT_HYBRID_EFFORT,
    HYBRID_EFFORT_SCHEMA_EXTRA,
    validate_backend as validate_public_backend,
    validate_effort as validate_public_effort,
)
from mineru.cli.public_http_client_policy import validate_public_http_client_request

ALLOWED_PARSE_METHODS = {"auto", "txt", "ocr"}
SWAGGER_UI_FILE_ARRAY_SCHEMA_EXTRA = {
    # Swagger UI 5 currently fails to render a usable multi-file picker when
    # FastAPI emits OpenAPI 3.1 byte arrays with contentMediaType.
    "items": {"type": "string", "format": "binary"}
}

# 部署补丁(本机 fork)：把"进程内引擎"后端自动改写为对应的 http-client，转发给常驻 vLLM server。
# 本机 A4000 16GB 上常驻 server 已占满显存，若 API 再在进程内起 vLLM(vlm-engine/hybrid-engine)
# 必 OOM。设置 MINERU_DEFAULT_SERVER_URL 后，同事可继续用 vlm-auto-engine/hybrid-auto-engine
# (规范化为 *-engine)而无需手填 server_url——服务端透明改写到 *-http-client + server_url。
# 与 gradio_app.py 的"默认走常驻 server"补丁同源。
#
# 重要架构决策(2026-06)：MINERU_DEFAULT_SERVER_URL 直连 vLLM server(mineru-openai-server:30000)，
# **不经 TCP 代理**。原因：代理是裸 TCP relay，在 http-client 连接池 + keep-alive 下有断连竞态——
# 服务端(uvicorn)5s 空闲会关掉 keep-alive 连接，而代理把这条已被服务端关闭的连接仍当通路，
# 客户端复用时即报 "Server disconnected without sending a response" → 整本书(数百页、大量池化复用)
# 必中 → 任务 failed → API 409。直连消除该竞态(整本 267 页实测稳过)。
# 代理只保留"按需唤醒/闲置释放显存"职责：解析前先 poke MINERU_WAKE_URL(代理:30000)触发 docker start，
# 再轮询直连 server 的 /health 直到就绪，然后把解析流量直接打到 server。
_ENGINE_TO_HTTP_CLIENT = {
    BACKEND_VLM_ENGINE: BACKEND_VLM_HTTP_CLIENT,
    BACKEND_HYBRID_ENGINE: BACKEND_HYBRID_HTTP_CLIENT,
}
_HTTP_CLIENT_BACKENDS = {BACKEND_VLM_HTTP_CLIENT, BACKEND_HYBRID_HTTP_CLIENT}


def _server_healthy(base_url: str, timeout: float = 2.0) -> bool:
    try:
        with _urllib_request.urlopen(f"{base_url.rstrip('/')}/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def _ensure_server_awake(server_url: str) -> None:
    """解析前确保常驻 vLLM server 就绪：若未就绪，poke 代理(MINERU_WAKE_URL)触发 docker start，
    然后轮询直连 server 的 /health 直到 healthy 或超时。代理只负责唤醒，不在数据路径上。"""
    if not server_url or _server_healthy(server_url):
        return
    wake_url = os.getenv("MINERU_WAKE_URL", "").strip()
    if wake_url:
        # 连一下代理的转发端口即可触发其 ensure_backend_up()(docker start)，无需等它的响应。
        try:
            with _urllib_request.urlopen(f"{wake_url.rstrip('/')}/health", timeout=5):
                pass
        except Exception:
            pass  # 代理会在后台把 server 拉起；下面轮询直连 server 即可
    deadline = _time.time() + float(os.getenv("MINERU_WAKE_TIMEOUT", "300"))
    while _time.time() < deadline:
        if _server_healthy(server_url):
            return
        _time.sleep(2)


def _apply_default_server_url(backend: str, server_url: Optional[str]) -> tuple[str, Optional[str]]:
    """若设了 MINERU_DEFAULT_SERVER_URL 且后端是进程内引擎，则改写为 http-client 并注入默认地址；
    对所有走常驻 server 的 http-client 请求，解析前确保 server 已唤醒。
    显式传了 server_url 的请求保持原样(尊重调用方意图)。"""
    default_url = os.getenv("MINERU_DEFAULT_SERVER_URL", "").strip()
    http_client_backend = _ENGINE_TO_HTTP_CLIENT.get(backend)
    if default_url and http_client_backend is not None:
        backend = http_client_backend
        server_url = server_url or default_url
    # 对最终落在常驻 server 上的 http-client 请求，先唤醒(仅当用的是默认地址时)。
    if backend in _HTTP_CLIENT_BACKENDS and server_url and server_url == default_url:
        _ensure_server_awake(server_url)
    return backend, server_url


@dataclass
class ParseRequestOptions:
    """保存公开解析接口共用的表单参数，供 API 与 Router 复用。"""

    files: list[UploadFile]
    lang_list: list[str]
    backend: str
    effort: str
    parse_method: str
    formula_enable: bool
    table_enable: bool
    image_analysis: bool
    server_url: Optional[str]
    return_md: bool
    return_middle_json: bool
    return_model_output: bool
    return_content_list: bool
    return_images: bool
    response_format_zip: bool
    return_original_file: bool
    client_side_output_generation: bool
    start_page_id: int
    end_page_id: int


def validate_parse_method(parse_method: str) -> str:
    """校验公开 API 允许的 PDF 解析方式，避免各入口维护不同规则。"""
    if parse_method not in ALLOWED_PARSE_METHODS:
        raise HTTPException(
            status_code=400,
            detail=(
                "Invalid parse_method. Allowed values: "
                + ", ".join(sorted(ALLOWED_PARSE_METHODS))
            ),
        )
    return parse_method


def validate_parse_backend(backend: str) -> str:
    """校验公开 API 允许的解析后端，避免旧入口名进入下游执行链路。"""
    try:
        return validate_public_backend(backend)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def validate_parse_effort(effort: str) -> str:
    """校验公开 API 允许的 hybrid effort，避免非法值进入解析链路。"""
    try:
        return validate_public_effort(effort)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def parse_request_form(
    request: Request,
    files: Annotated[
        list[UploadFile],
        File(
            description="Upload PDF, image, DOCX, PPTX, or XLSX files for parsing",
            json_schema_extra=SWAGGER_UI_FILE_ARRAY_SCHEMA_EXTRA,
        ),
    ],
    lang_list: Annotated[
        list[str],
        Form(
            description="""(Adapted for pipeline backend only) Input the languages in the pdf to improve OCR accuracy. Options:
- ch: Chinese, English, Chinese Traditional.
- ch_lite: Chinese, English, Chinese Traditional, Japanese.
- ch_server: Chinese, English, Chinese Traditional, Japanese.
- en: English.
- korean: Korean, English.
- japan: Chinese, English, Chinese Traditional, Japanese.
- chinese_cht: Chinese, English, Chinese Traditional, Japanese.
- ta: Tamil, English.
- te: Telugu, English.
- ka: Kannada.
- th: Thai, English.
- el: Greek, English.
- latin: French, German, Afrikaans, Italian, Spanish, Bosnian, Portuguese, Czech, Welsh, Danish, Estonian, Irish, Croatian, Uzbek, Hungarian, Serbian (Latin), Indonesian, Occitan, Icelandic, Lithuanian, Maori, Malay, Dutch, Norwegian, Polish, Slovak, Slovenian, Albanian, Swedish, Swahili, Tagalog, Turkish, Latin, Azerbaijani, Kurdish, Latvian, Maltese, Pali, Romanian, Vietnamese, Finnish, Basque, Galician, Luxembourgish, Romansh, Catalan, Quechua.
- arabic: Arabic, Persian, Uyghur, Urdu, Pashto, Kurdish, Sindhi, Balochi, English.
- east_slavic: Russian, Belarusian, Ukrainian, English.
- cyrillic: Russian, Belarusian, Ukrainian, Serbian (Cyrillic), Bulgarian, Mongolian, Abkhazian, Adyghe, Kabardian, Avar, Dargin, Ingush, Chechen, Lak, Lezgin, Tabasaran, Kazakh, Kyrgyz, Tajik, Macedonian, Tatar, Chuvash, Bashkir, Malian, Moldovan, Udmurt, Komi, Ossetian, Buryat, Kalmyk, Tuvan, Sakha, Karakalpak, English.
- devanagari: Hindi, Marathi, Nepali, Bihari, Maithili, Angika, Bhojpuri, Magahi, Santali, Newari, Konkani, Sanskrit, Haryanvi, English.
""",
        ),
    ] = ["ch"],
    backend: Annotated[
        str,
        Form(
            description="""The backend for parsing:
- pipeline: More general, supports multiple languages, hallucination-free.
- vlm-engine: High accuracy via local computing power, supports Chinese and English documents only.
- vlm-http-client: High accuracy via remote computing power(client suitable for openai-compatible servers), supports Chinese and English documents only.
- hybrid-engine: Hybrid parsing via local computing power, supports multiple languages. Use effort to switch medium/high behavior.
- hybrid-http-client: Hybrid parsing via remote computing power but requires a little local computing power(client suitable for openai-compatible servers), supports multiple languages. Use effort to switch medium/high behavior.""",
            json_schema_extra=BACKEND_SCHEMA_EXTRA,
        ),
    ] = DEFAULT_BACKEND,
    effort: Annotated[
        str,
        Form(
            description="""(Adapted only for hybrid backend) Hybrid parsing effort:
- medium: Faster parsing for most documents, balancing accuracy and efficiency. Image/chart analysis is disabled.
- high: Higher-accuracy parsing with image/chart analysis support, which may take longer.""",
            json_schema_extra=HYBRID_EFFORT_SCHEMA_EXTRA,
        ),
    ] = DEFAULT_HYBRID_EFFORT,
    parse_method: Annotated[
        str,
        Form(
            description="""(Adapted only for pipeline and hybrid backend)The method for parsing PDF:
- auto: Automatically determine the method based on the file type
- txt: Use text extraction method
- ocr: Use OCR method for image-based PDFs
""",
        ),
    ] = "auto",
    formula_enable: Annotated[
        bool,
        Form(description="Enable formula parsing."),
    ] = True,
    table_enable: Annotated[
        bool,
        Form(description="Enable table parsing."),
    ] = True,
    image_analysis: Annotated[
        bool,
        Form(
            description=(
                "Enable image/chart analysis for VLM and hybrid backends. "
                "Hybrid medium effort automatically disables image/chart analysis."
            ),
        ),
    ] = True,
    server_url: Annotated[
        Optional[str],
        Form(
            description="(Adapted only for <vlm/hybrid>-http-client backend)openai compatible server url, e.g., http://127.0.0.1:30000",
        ),
    ] = None,
    return_md: Annotated[
        bool,
        Form(description="Return markdown content in response"),
    ] = True,
    return_middle_json: Annotated[
        bool,
        Form(description="Return middle JSON in response"),
    ] = False,
    return_model_output: Annotated[
        bool,
        Form(description="Return model output JSON in response"),
    ] = False,
    return_content_list: Annotated[
        bool,
        Form(description="Return content list JSON in response"),
    ] = False,
    return_images: Annotated[
        bool,
        Form(description="Return extracted images in response"),
    ] = False,
    response_format_zip: Annotated[
        bool,
        Form(description="Return results as a ZIP file instead of JSON"),
    ] = False,
    return_original_file: Annotated[
        bool,
        Form(
            description=(
                "Include the processed original input file in the ZIP result; "
                "ignored unless response_format_zip=true"
            ),
        ),
    ] = False,
    client_side_output_generation: Annotated[
        bool,
        Form(
            description=(
                "Defer final markdown/content-list generation to the client. "
                "When enabled, the server returns staged middle JSON, model output, and images."
            ),
        ),
    ] = False,
    start_page_id: Annotated[
        int,
        Form(description="The starting page for PDF parsing, beginning from 0"),
    ] = 0,
    end_page_id: Annotated[
        int,
        Form(description="The ending page for PDF parsing, beginning from 0"),
    ] = 99999,
) -> ParseRequestOptions:
    """解析 API/Router 共用的 multipart 表单，并保持 Swagger 参数同源。"""
    backend = validate_parse_backend(backend)
    effort = validate_parse_effort(effort)
    # 部署补丁：进程内引擎 -> http-client + 默认代理地址(避免 API 自起 vLLM 把 GPU OOM)。
    # 必须在 SSRF 策略校验之前改写，让策略看到的是最终的 *-http-client + server_url。
    backend, server_url = _apply_default_server_url(backend, server_url)
    validate_public_http_client_request(
        public_bind_exposed=bool(
            getattr(request.app.state, "public_bind_exposed", False)
        ),
        allow_public_http_client=bool(
            getattr(request.app.state, "allow_public_http_client", False)
        ),
        backend=backend,
        server_url=server_url,
    )
    if client_side_output_generation:
        return_md = False
        return_middle_json = True
        return_model_output = True
        return_content_list = False
        return_images = True

    effective_return_original_file = return_original_file and response_format_zip
    return ParseRequestOptions(
        files=files,
        lang_list=lang_list,
        backend=backend,
        effort=effort,
        parse_method=validate_parse_method(parse_method),
        formula_enable=formula_enable,
        table_enable=table_enable,
        image_analysis=image_analysis,
        server_url=server_url,
        return_md=return_md,
        return_middle_json=return_middle_json,
        return_model_output=return_model_output,
        return_content_list=return_content_list,
        return_images=return_images,
        response_format_zip=response_format_zip,
        return_original_file=effective_return_original_file,
        client_side_output_generation=client_side_output_generation,
        start_page_id=start_page_id,
        end_page_id=end_page_id,
    )
