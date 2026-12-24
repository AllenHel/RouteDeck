# -*- coding: utf-8 -*-
"""IP 纯净度、主流 AI 服务解锁（Gemini / ChatGPT）与长连接稳态探测底座（L0）。

仅使用 Python 标准库，零内部模块依赖。
遵循 MITNC-1.0 协议，严禁探测任何 Anthropic / Claude 域名。
"""

from concurrent.futures import ThreadPoolExecutor
import re
import time
from typing import Callable, Optional
import urllib.error
import urllib.request

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_BLOCKED_CHATGPT_LOCS: frozenset[str] = frozenset({
    "CN", "HK", "RU", "BY", "IR", "KP", "SY",
})

_DATACENTER_KEYWORDS: tuple[str, ...] = (
    "amazon",
    "aws",
    "google cloud",
    "digitalocean",
    "vultr",
    "linode",
    "akamai",
    "cloudflare",
    "oracle",
    "microsoft",
    "azure",
    "alibaba",
    "aliyun",
    "tencent",
    "ovh",
    "hetzner",
    "choopa",
    "hosting",
    "datacenter",
    "sakura",
    "interserver",
    "honest",
    "m247",
    "zenlayer",
)

_RESIDENTIAL_ISP_KEYWORDS: tuple[str, ...] = (
    "biglobe",
    "so-net",
    "sony network",
    "ocn",
    "plala",
    "asahi-net",
    "nifty",
    "softbank bb",
    "kddi",
    "au one net",
    "j:com",
    "nuro",
    "rakuten",
    "comcast",
    "xfinity",
    "verizon fios",
    "charter",
    "spectrum",
    "cox communications",
    "at&t services",
    "frontier communications",
    "t-mobile",
    "bt group",
    "virgin media",
    "sky broadband",
    "hkt",
    "pccw",
    "chunghwa",
    "singtel",
    "starhub",
    "bell canada",
    "rogers",
    "telus",
    "telstra",
    "optus",
    "deutsche telekom",
    "vodafone",
    "swisscom",
)

_GEMINI_API_AUTH_MARKERS: tuple[str, ...] = (
    "api_key_invalid",
    "api_key_missing",
    "api key not valid",
    "api key is missing",
    "missing an api key",
    "valid api key",
    "unregistered callers",
    "unauthenticated",
)

_MAX_BODY_BYTES = 24576


def _build_proxy_opener(proxy_port: int) -> urllib.request.OpenerDirector:
    """构造指向本地 HTTP/HTTPS 代理端口的请求 opener。"""
    proxy_url = f"http://127.0.0.1:{int(proxy_port)}"
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
    )


def _normalize_headers(raw_headers) -> dict[str, str]:
    out: dict[str, str] = {}
    if not raw_headers:
        return out
    try:
        items = raw_headers.items()
    except Exception:
        return out
    for k, v in items:
        out[str(k).lower()] = str(v)
    return out


def _default_http_probe(
    proxy_port: int,
    url: str,
    timeout: float = 8.0,
    headers: Optional[dict] = None,
) -> dict:
    """通过指定本地代理端口发送匿名 HTTP 探测请求，不携带任何用户凭据。"""
    opener = _build_proxy_opener(proxy_port)
    req_headers = {"User-Agent": _DEFAULT_UA}
    if headers:
        for k, v in headers.items():
            req_headers[str(k)] = str(v)
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    started = time.monotonic()
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(_MAX_BODY_BYTES)
            latency_ms = max(1, int((time.monotonic() - started) * 1000))
            return {
                "ok": True,
                "status": int(getattr(resp, "status", 200) or 200),
                "final_url": str(resp.geturl() or url),
                "headers": _normalize_headers(getattr(resp, "headers", None)),
                "body": raw.decode("utf-8", errors="replace"),
                "latency_ms": latency_ms,
                "error": "",
            }
    except urllib.error.HTTPError as exc:
        latency_ms = max(1, int((time.monotonic() - started) * 1000))
        try:
            raw = exc.read(_MAX_BODY_BYTES)
            body = raw.decode("utf-8", errors="replace")
        except Exception:
            body = ""
        try:
            final_url = str(exc.geturl() or url)
        except Exception:
            final_url = url
        return {
            "ok": False,
            "status": int(getattr(exc, "code", 0) or 0),
            "final_url": final_url,
            "headers": _normalize_headers(getattr(exc, "headers", None)),
            "body": body,
            "latency_ms": latency_ms,
            "error": str(exc),
        }
    except Exception as exc:
        latency_ms = max(1, int((time.monotonic() - started) * 1000))
        return {
            "ok": False,
            "status": 0,
            "final_url": url,
            "headers": {},
            "body": "",
            "latency_ms": latency_ms,
            "error": str(exc),
        }


def _probe_gemini_web(
    proxy_port: int,
    timeout: float,
    http_probe_fn: Callable[..., dict],
) -> dict:
    resp = http_probe_fn(proxy_port, "https://gemini.google.com/app", timeout=timeout)
    status_code = int(resp.get("status") or 0)
    final_low = str(resp.get("final_url") or "").lower()
    body_low = str(resp.get("body") or "").lower()
    latency_ms = int(resp.get("latency_ms") or 0)

    if status_code == 0:
        return {
            "name": "Google Gemini 网页",
            "status": "error",
            "label": "超时/不可达",
            "http_status": 0,
            "latency_ms": latency_ms,
            "detail": str(resp.get("error") or "连接超时或失败"),
        }
    if (
        "/unsupported" in final_low
        or "/not-available" in final_low
        or "isn't currently supported" in body_low
        or "not available in your country" in body_low
        or "currently unavailable in your region" in body_low
    ):
        return {
            "name": "Google Gemini 网页",
            "status": "blocked",
            "label": "地区受限",
            "http_status": status_code,
            "latency_ms": latency_ms,
            "detail": "当前出口地区暂不支持访问 Gemini 网页",
        }
    if status_code == 429 or "sorry/index" in final_low or "unusual traffic" in body_low:
        return {
            "name": "Google Gemini 网页",
            "status": "challenge",
            "label": "风控/需验证",
            "http_status": status_code,
            "latency_ms": latency_ms,
            "detail": "命中频率限制或 Google 异常流量验证",
        }
    if 200 <= status_code < 400:
        return {
            "name": "Google Gemini 网页",
            "status": "ok",
            "label": "可用",
            "http_status": status_code,
            "latency_ms": latency_ms,
            "detail": "页面正常响应",
        }
    if status_code in (403, 451):
        return {
            "name": "Google Gemini 网页",
            "status": "blocked",
            "label": f"访问被拒 ({status_code})",
            "http_status": status_code,
            "latency_ms": latency_ms,
            "detail": "目标站点拒绝了当前出口 IP",
        }
    return {
        "name": "Google Gemini 网页",
        "status": "error",
        "label": f"响应异常 ({status_code})",
        "http_status": status_code,
        "latency_ms": latency_ms,
        "detail": str(resp.get("error") or f"HTTP {status_code}"),
    }


def _probe_gemini_api(
    proxy_port: int,
    timeout: float,
    http_probe_fn: Callable[..., dict],
) -> dict:
    resp = http_probe_fn(
        proxy_port,
        "https://generativelanguage.googleapis.com/v1beta/models",
        timeout=timeout,
    )
    status_code = int(resp.get("status") or 0)
    body_low = str(resp.get("body") or "").lower()
    latency_ms = int(resp.get("latency_ms") or 0)

    if status_code == 0:
        return {
            "name": "Google AI Studio / API",
            "status": "error",
            "label": "超时/不可达",
            "http_status": 0,
            "latency_ms": latency_ms,
            "detail": str(resp.get("error") or "连接超时或失败"),
        }
    if (
        "user location is not supported" in body_low
        or "not supported for the api use" in body_low
        or "location is not supported" in body_low
        or "region is not supported" in body_low
        or "country is not supported" in body_low
        or "not available in your country" in body_low
    ):
        return {
            "name": "Google AI Studio / API",
            "status": "blocked",
            "label": "地区受限",
            "http_status": status_code,
            "latency_ms": latency_ms,
            "detail": "API 返回当前出口地区不受支持",
        }
    if status_code == 429:
        return {
            "name": "Google AI Studio / API",
            "status": "challenge",
            "label": "频率受限",
            "http_status": status_code,
            "latency_ms": latency_ms,
            "detail": "触发 API 频率限制 (429)",
        }
    is_auth_json = any(m in body_low for m in _GEMINI_API_AUTH_MARKERS)
    if status_code == 200 or (status_code in (400, 401, 403) and is_auth_json):
        return {
            "name": "Google AI Studio / API",
            "status": "ok",
            "label": "接口直通",
            "http_status": status_code,
            "latency_ms": latency_ms,
            "detail": "已直达接口层并返回正常鉴权响应",
        }
    if status_code in (403, 451):
        return {
            "name": "Google AI Studio / API",
            "status": "blocked",
            "label": f"接口受限 ({status_code})",
            "http_status": status_code,
            "latency_ms": latency_ms,
            "detail": "接口层拒绝当前出口 IP",
        }
    return {
        "name": "Google AI Studio / API",
        "status": "error",
        "label": f"响应异常 ({status_code})",
        "http_status": status_code,
        "latency_ms": latency_ms,
        "detail": str(resp.get("error") or f"HTTP {status_code}"),
    }


def _probe_chatgpt_web(
    proxy_port: int,
    timeout: float,
    http_probe_fn: Callable[..., dict],
) -> dict:
    trace_resp = http_probe_fn(
        proxy_port,
        "https://chatgpt.com/cdn-cgi/trace",
        timeout=min(float(timeout), 5.0),
    )
    loc = ""
    if trace_resp.get("body"):
        m = re.search(r"^loc=([A-Za-z]{2})\s*$", str(trace_resp.get("body")), flags=re.MULTILINE)
        if m:
            loc = m.group(1).upper()

    if loc in _BLOCKED_CHATGPT_LOCS:
        return {
            "name": "ChatGPT 网页",
            "status": "blocked",
            "label": f"地区受限 ({loc})",
            "http_status": int(trace_resp.get("status") or 0),
            "latency_ms": int(trace_resp.get("latency_ms") or 0),
            "detail": f"Cloudflare 识别当前出口地区为 {loc}，不在支持范围内",
        }

    resp = http_probe_fn(proxy_port, "https://chatgpt.com/", timeout=timeout)
    status_code = int(resp.get("status") or 0)
    hdrs = resp.get("headers") or {}
    cf_mitigated = str(hdrs.get("cf-mitigated") or "").lower()
    body_low = str(resp.get("body") or "").lower()
    latency_ms = int(resp.get("latency_ms") or 0)

    if status_code == 0:
        return {
            "name": "ChatGPT 网页",
            "status": "error",
            "label": "超时/不可达",
            "http_status": 0,
            "latency_ms": latency_ms,
            "detail": str(resp.get("error") or "连接超时或失败"),
        }
    if (
        "challenge" in cf_mitigated
        or "just a moment" in body_low
        or "cf-challenge" in body_low
        or "__cf_chl_" in body_low
        or "enable javascript and cookies" in body_low
    ):
        return {
            "name": "ChatGPT 网页",
            "status": "challenge",
            "label": "需人机验证",
            "http_status": status_code,
            "latency_ms": latency_ms,
            "detail": "命中 Cloudflare 人机验证盾",
        }
    if status_code == 429:
        return {
            "name": "ChatGPT 网页",
            "status": "challenge",
            "label": "频率受限",
            "http_status": status_code,
            "latency_ms": latency_ms,
            "detail": "触发请求频率限制 (429)",
        }
    if status_code == 403 and (
        "unsupported_country" in body_low
        or "not available in your country" in body_low
        or "access denied" in body_low
        or "unable to load site" in body_low
    ):
        return {
            "name": "ChatGPT 网页",
            "status": "blocked",
            "label": "IP/地区被拒",
            "http_status": status_code,
            "latency_ms": latency_ms,
            "detail": "当前出口 IP 或地区被拒绝访问",
        }
    if 200 <= status_code < 400:
        lbl = f"可用 ({loc})" if loc else "可用"
        return {
            "name": "ChatGPT 网页",
            "status": "ok",
            "label": lbl,
            "http_status": status_code,
            "latency_ms": latency_ms,
            "detail": f"网页正常响应（识别地区：{loc or '未知'}）",
        }
    if status_code == 403:
        return {
            "name": "ChatGPT 网页",
            "status": "challenge",
            "label": "可能需验证 (403)",
            "http_status": status_code,
            "latency_ms": latency_ms,
            "detail": "返回 403，可能被防护盾拦截或要求验证",
        }
    return {
        "name": "ChatGPT 网页",
        "status": "error",
        "label": f"响应异常 ({status_code})",
        "http_status": status_code,
        "latency_ms": latency_ms,
        "detail": str(resp.get("error") or f"HTTP {status_code}"),
    }


def _probe_openai_api(
    proxy_port: int,
    timeout: float,
    http_probe_fn: Callable[..., dict],
) -> dict:
    resp = http_probe_fn(proxy_port, "https://api.openai.com/v1/models", timeout=timeout)
    status_code = int(resp.get("status") or 0)
    hdrs = resp.get("headers") or {}
    cf_mitigated = str(hdrs.get("cf-mitigated") or "").lower()
    body_low = str(resp.get("body") or "").lower()
    latency_ms = int(resp.get("latency_ms") or 0)

    if status_code == 0:
        return {
            "name": "OpenAI API",
            "status": "error",
            "label": "超时/不可达",
            "http_status": 0,
            "latency_ms": latency_ms,
            "detail": str(resp.get("error") or "连接超时或失败"),
        }
    if "unsupported_country_region_territory" in body_low or "not available in your country" in body_low:
        return {
            "name": "OpenAI API",
            "status": "blocked",
            "label": "地区受限",
            "http_status": status_code,
            "latency_ms": latency_ms,
            "detail": "API 返回当前出口地区不受支持",
        }
    if "challenge" in cf_mitigated or "just a moment" in body_low or "cf-challenge" in body_low:
        return {
            "name": "OpenAI API",
            "status": "challenge",
            "label": "需人机验证",
            "http_status": status_code,
            "latency_ms": latency_ms,
            "detail": "API 前置防护要求人机验证",
        }
    if status_code == 429:
        return {
            "name": "OpenAI API",
            "status": "challenge",
            "label": "频率受限",
            "http_status": status_code,
            "latency_ms": latency_ms,
            "detail": "触发 API 频率限制 (429)",
        }
    if status_code in (200, 401):
        return {
            "name": "OpenAI API",
            "status": "ok",
            "label": "接口直通",
            "http_status": status_code,
            "latency_ms": latency_ms,
            "detail": "已直达 OpenAI 接口层并返回正常鉴权响应",
        }
    if status_code in (403, 451):
        return {
            "name": "OpenAI API",
            "status": "blocked",
            "label": f"IP/地区被拒 ({status_code})",
            "http_status": status_code,
            "latency_ms": latency_ms,
            "detail": "OpenAI 接口拒绝当前出口 IP 或地区",
        }
    return {
        "name": "OpenAI API",
        "status": "error",
        "label": f"响应异常 ({status_code})",
        "http_status": status_code,
        "latency_ms": latency_ms,
        "detail": str(resp.get("error") or f"HTTP {status_code}"),
    }


def check_ai_services_via_port(
    proxy_port: int,
    timeout: float = 8.0,
    http_probe_fn: Optional[Callable[..., dict]] = None,
) -> dict:
    """并行探测 4 项主流 AI 服务（Gemini 网页/API、ChatGPT 网页、OpenAI API）。"""
    probe_fn = http_probe_fn or _default_http_probe
    tasks = {
        "gemini_web": lambda: _probe_gemini_web(proxy_port, timeout, probe_fn),
        "gemini_api": lambda: _probe_gemini_api(proxy_port, timeout, probe_fn),
        "chatgpt_web": lambda: _probe_chatgpt_web(proxy_port, timeout, probe_fn),
        "openai_api": lambda: _probe_openai_api(proxy_port, timeout, probe_fn),
    }
    results: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {key: ex.submit(fn) for key, fn in tasks.items()}
        for key, fut in futs.items():
            try:
                results[key] = fut.result()
            except Exception as exc:
                results[key] = {
                    "name": key,
                    "status": "error",
                    "label": "探测异常",
                    "http_status": 0,
                    "latency_ms": 0,
                    "detail": str(exc),
                }
    return results


def check_connection_stability_via_port(
    proxy_port: int,
    rounds: int = 3,
    timeout: float = 5.0,
    interval_sec: float = 0.25,
    http_probe_fn: Optional[Callable[..., dict]] = None,
) -> dict:
    """通过连续多轮建连检测节点稳态与延迟抖动。"""
    probe_fn = http_probe_fn or _default_http_probe
    total = max(1, int(rounds))
    samples: list[int] = []
    for i in range(total):
        resp = probe_fn(proxy_port, "https://www.gstatic.com/generate_204", timeout=timeout)
        code = int(resp.get("status") or 0)
        if 200 <= code < 400:
            samples.append(max(1, int(resp.get("latency_ms") or 1)))
        if i + 1 < total and interval_sec > 0:
            time.sleep(interval_sec)

    success = len(samples)
    if success == 0:
        return {
            "success": 0,
            "total": total,
            "avg_ms": -1,
            "min_ms": -1,
            "max_ms": -1,
            "jitter_ms": 0,
            "level": "bad",
            "label": "连接不可达",
        }
    avg_ms = int(round(sum(samples) / success))
    min_ms = min(samples)
    max_ms = max(samples)
    jitter_ms = max_ms - min_ms
    if success < total:
        return {
            "success": success,
            "total": total,
            "avg_ms": avg_ms,
            "min_ms": min_ms,
            "max_ms": max_ms,
            "jitter_ms": jitter_ms,
            "level": "warn",
            "label": f"易断/超时 ({success}/{total})",
        }
    if avg_ms > 900 or jitter_ms > 500:
        return {
            "success": success,
            "total": total,
            "avg_ms": avg_ms,
            "min_ms": min_ms,
            "max_ms": max_ms,
            "jitter_ms": jitter_ms,
            "level": "warn",
            "label": f"延迟偏高/抖动 (均{avg_ms}ms)",
        }
    return {
        "success": success,
        "total": total,
        "avg_ms": avg_ms,
        "min_ms": min_ms,
        "max_ms": max_ms,
        "jitter_ms": jitter_ms,
        "level": "ok",
        "label": f"长连稳定 (均{avg_ms}ms)",
    }


def classify_ip_purity(ip_info: Optional[dict], assessment: Optional[dict] = None) -> dict:
    """结合通道安全评估、归属地标记与运营商特征判定 IP 纯净度。"""
    info = ip_info or {}
    assess = assessment or {}
    block_kind = str(assess.get("block_kind") or "")
    ip_str = str(info.get("ip") or "").strip()
    org = str(info.get("org") or "").strip()
    isp = str(info.get("isp") or "").strip()
    domain = str(info.get("domain") or "").strip()
    combined_low = " ".join(p for p in (org, isp, domain) if p).lower()
    display_org = org or isp

    if not ip_str:
        return {
            "level": "bad",
            "kind": "unknown",
            "label": "未获取到 IP",
            "detail": "无法识别当前节点真实出口 IP",
        }
    if block_kind == "blacklist" or info.get("hosting") is True or any(k in combined_low for k in _DATACENTER_KEYWORDS):
        return {
            "level": "bad",
            "kind": "datacenter",
            "label": "机房/云商 IP（高风险）",
            "detail": f"检测到机房或云商特征（{display_org or 'hosting=true'}），易触发 AI 风控或验证",
        }
    if "residential_verified" in assess:
        verified_residential = assess.get("residential_verified") is True
    else:
        verified_residential = assess.get("residential_ok") is True
    if verified_residential and block_kind not in ("country",):
        return {
            "level": "ok",
            "kind": "residential",
            "label": "原生真家宽",
            "detail": f"已通过真家宽特征核验（{display_org or '住宅宽带'}）",
        }
    if info.get("proxy") is True:
        return {
            "level": "warn",
            "kind": "isp",
            "label": "带代理标记 IP",
            "detail": "归属地库标记存在代理特征，AI 网页可能较易弹人机验证",
        }
    if any(k in combined_low for k in _RESIDENTIAL_ISP_KEYWORDS):
        return {
            "level": "ok",
            "kind": "residential",
            "label": "常见住宅宽带",
            "detail": f"运营商命中常见住宅宽带特征（{display_org}），未检出机房/代理标记",
        }
    if display_org:
        return {
            "level": "warn",
            "kind": "isp",
            "label": "普通宽带/待核实",
            "detail": f"运营商：{display_org}（非机房黑名单，但尚未经真家宽白名单核验）",
        }
    return {
        "level": "warn",
        "kind": "unknown",
        "label": "归属待核实",
        "detail": "缺少完整运营商信息，建议结合 AI 实测结果判断",
    }


def _short_badge_for_pair(key: str, prefix: str, ready: bool, items: list[dict]) -> dict:
    if ready:
        return {"key": key, "label": f"{prefix}✅", "status": "ok"}
    statuses = [str(it.get("status") or "") for it in items]
    if "challenge" in statuses:
        return {"key": key, "label": f"{prefix}⚠", "status": "warn"}
    return {"key": key, "label": f"{prefix}✖", "status": "bad"}


def summarize_ai_probe(
    services: dict,
    stability: dict,
    ip_info: Optional[dict] = None,
    assessment: Optional[dict] = None,
) -> dict:
    """汇总纯净度、AI 解锁状态与长连接稳态，生成徽章与推荐节点标签。"""
    svcs = services or {}
    stab = stability or {}
    info = ip_info or {}

    gw = svcs.get("gemini_web") or {}
    ga = svcs.get("gemini_api") or {}
    cw = svcs.get("chatgpt_web") or {}
    oa = svcs.get("openai_api") or {}

    purity = classify_ip_purity(info, assessment=assessment)
    gemini_ready = (
        (ga.get("status") == "ok" and gw.get("status") != "blocked")
        or gw.get("status") == "ok"
    )
    gpt_ready = (
        (oa.get("status") == "ok" and cw.get("status") != "blocked")
        or cw.get("status") == "ok"
    )

    badges = [
        _short_badge_for_pair("gemini", "Gemini", gemini_ready, [gw, ga]),
        _short_badge_for_pair("gpt", "GPT", gpt_ready, [cw, oa]),
    ]

    all_statuses = [str(x.get("status") or "error") for x in (gw, ga, cw, oa)]
    ip_str = str(info.get("ip") or "").strip()
    stab_ok = stab.get("level") == "ok"

    if not ip_str and all(s == "error" for s in all_statuses):
        level = "bad"
        summary = "超时/不可达"
        tag_text = "超时/不可达"
        tag_level = "bad"
    elif purity.get("kind") == "datacenter":
        level = "bad"
        summary = "机房IP·慎用"
        tag_text = "机房IP·慎用"
        tag_level = "bad"
    elif gemini_ready and gpt_ready:
        if stab_ok:
            level = "ok"
            summary = "AI推荐·双通稳"
            tag_text = "AI推荐·双通稳"
            tag_level = "ok"
        else:
            level = "warn"
            summary = "AI双通·易波动"
            tag_text = "AI双通·易波动"
            tag_level = "warn"
    elif gemini_ready:
        if stab_ok:
            level = "ok"
            summary = "Gemini稳·GPT受限"
            tag_text = "Gemini稳·GPT受限"
            tag_level = "ok"
        else:
            level = "warn"
            summary = "仅Gemini·易波动"
            tag_text = "仅Gemini·易波动"
            tag_level = "warn"
    elif gpt_ready:
        if stab_ok:
            level = "info"
            summary = "GPT稳·Gemini受限"
            tag_text = "GPT稳·Gemini受限"
            tag_level = "info"
        else:
            level = "warn"
            summary = "仅GPT·易波动"
            tag_text = "仅GPT·易波动"
            tag_level = "warn"
    else:
        if "challenge" in all_statuses:
            level = "warn"
            summary = "AI需验证/风控"
            tag_text = "AI需验证/风控"
            tag_level = "warn"
        else:
            level = "bad"
            summary = "仅网页·AI不可用"
            tag_text = "仅网页·AI不可用"
            tag_level = "bad"

    return {
        "level": level,
        "summary": summary,
        "purity": purity,
        "badges": badges,
        "gemini_ready": gemini_ready,
        "gpt_ready": gpt_ready,
        "suggested_tag": {"text": tag_text, "level": tag_level},
    }


def make_unreachable_ai_probe(ip_info: Optional[dict] = None, assessment: Optional[dict] = None) -> dict:
    """构造节点完全不可达时的统一 AI 体检结果结构。"""
    def _err(name: str) -> dict:
        return {
            "name": name,
            "status": "error",
            "label": "超时/不可达",
            "http_status": 0,
            "latency_ms": 0,
            "detail": "节点未获取到出口 IP 或连接超时",
        }

    services = {
        "gemini_web": _err("Google Gemini 网页"),
        "gemini_api": _err("Google AI Studio / API"),
        "chatgpt_web": _err("ChatGPT 网页"),
        "openai_api": _err("OpenAI API"),
    }
    stability = {
        "success": 0,
        "total": 3,
        "avg_ms": -1,
        "min_ms": -1,
        "max_ms": -1,
        "jitter_ms": 0,
        "level": "bad",
        "label": "连接不可达",
    }
    summary = summarize_ai_probe(services, stability, ip_info=ip_info, assessment=assessment)
    return {"services": services, "stability": stability, **summary}


def run_ai_probe_via_port(
    proxy_port: int,
    ip_info: Optional[dict] = None,
    assessment: Optional[dict] = None,
    timeout: float = 8.0,
    http_probe_fn: Optional[Callable[..., dict]] = None,
) -> dict:
    """通过指定本地代理端口执行完整 AI 解锁与长连接稳态体检。"""
    services = check_ai_services_via_port(proxy_port, timeout=timeout, http_probe_fn=http_probe_fn)
    stability = check_connection_stability_via_port(
        proxy_port,
        rounds=3,
        timeout=min(float(timeout), 5.0),
        interval_sec=0.25,
        http_probe_fn=http_probe_fn,
    )
    summary = summarize_ai_probe(services, stability, ip_info=ip_info, assessment=assessment)
    return {
        "services": services,
        "stability": stability,
        **summary,
    }
