"""Ground enterprise support answers in the published product knowledge dataset."""

from __future__ import annotations

import re
from functools import cache
from urllib.parse import urlsplit

from app.infrastructure.rag.citation_tracker import CitationTracker
from app.infrastructure.rag.hybrid_retriever import HybridRetriever, RetrievedChunk

_PRODUCT_HOSTS = {"xiu-ci.com", "www.xiu-ci.com", "xcagi.com", "www.xcagi.com"}
_PUBLIC_PRODUCT_GUIDE = {
    "/download": "XCAGI 主程序（软件）怎么装：打开官方下载页，选择当前 Windows 64 位、Mac Apple Silicon 或 Intel 企业版。核对 SHA-256 后按系统提示安装。启动后用购买时的企业账号登录。不需另装 Python 或 Node.js。",
    "/index.html#product": "XCAGI 首次启动：填公司、行业、配置方案进入工作区。打开扩展市场，查看当前企业账号已授权员工。在员工目录核对版本并打开员工。首次用样例预演并核对草稿，不确认写入真实账目。使用 XCAGI 交办任务：在对话中描述想处理的工作，查看任务执行过程和输出，然后复核结果。",
    "/market/customer-service": "定制员工安装与售后：.xcemp 是签名员工交付包而非主程序。先登录购买时的企业账号。将已收到的正式签名.xcemp拖入XCAGI窗口，确认安装。安装后在员工目录核对版本并打开员工。也可从扩展市场已授权员工入口操作。确认同一台电脑和企业账号，刷新员工目录，核对姓名和版本。不重复购买或重装。安装报错时请提供设备和错误原文，隐藏敏感信息。公开指导不证明某客户的授权或发送完成。",
    "/market/deliveries": "领取企业开通码：打开「我的交付」中的「我的企业方案」，授权后确认方案领码。用同一企业账号在桌面登录页填写开通码。不要把码发给客服。",
    "/market/workbench/employees": "AI 员工上架：在「我的员工」中选择自己的员工，点「进入制作」，运行上架测试，通过后定价并提交审核。",
    "/market/wallet": "查分成：定制组件和 AI 员工审核上架后，发布账号可在钱包「上架分成」查看付费成交记录、分成金额和结算状态。待结算尚未到账。",
}


@cache
def _public_guide_retriever() -> HybridRetriever:
    retriever = HybridRetriever(mode="keyword", top_k=3)
    retriever.index(
        [
            RetrievedChunk(text=text, score=0, source_url="https://xiu-ci.com" + path)
            for path, text in _PUBLIC_PRODUCT_GUIDE.items()
        ]
    )
    return retriever


def is_product_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return (
        len(url) <= 512
        and parsed.scheme == "https"
        and parsed.netloc.lower() in _PRODUCT_HOSTS
        and not parsed.query
        and all(char.isprintable() and not char.isspace() and char not in '[]()<>"' for char in url)
        and "\\" not in url
    )


def retrieve_public_product_guide(query: str) -> list[RetrievedChunk]:
    return _public_guide_retriever().retrieve(query)


_URL_PATTERN = re.compile(r"(?:https?://|www\.)[^\s<>\"'()\[\]，。；！？、）】]+")


def _url_key(url: str) -> str:
    for prefix in ("https://", "http://"):
        if url.startswith(prefix):
            url = url[len(prefix) :]
            break
    return url.rstrip("/")


def cite_product_reply(reply: str, evidence: CitationTracker) -> str:
    """Append only sources independently resolved from retrieved citation indexes."""
    known = {
        _url_key(str(getattr(chunk, "source_url", "") or ""))
        for chunk in getattr(evidence, "_chunks", ())
        if getattr(chunk, "source_url", "")
    }

    def _strip_known(match: re.Match[str]) -> str:
        token = match.group(0).rstrip(".,;:")
        if _url_key(token) in known:
            return ""
        raise ValueError("unverified url in reply")

    try:
        cleaned = _URL_PATTERN.sub(_strip_known, reply)
    except ValueError:
        return ""
    cleaned = re.sub(r"[ \t]+([，。；、！？])", r"\1", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    if "://" in cleaned or "www." in cleaned.lower():
        return ""
    clean, citations = evidence.attach_citations(cleaned)
    indexes = set(CitationTracker.CITE_PATTERN.findall(cleaned))
    if not clean or not citations or {str(citation.index) for citation in citations} != indexes:
        return ""
    references = dict.fromkeys(citation.source_url for citation in citations)
    answer = f"{clean}\n\n产品资料\n" + "\n".join(references)
    return answer if len(answer) <= 4000 else ""
