import json
import os
from typing import Literal
from google import genai
from google.genai import types
from pydantic import BaseModel, Field


class PriceVerdict(BaseModel):
    verdict: Literal["BUY_NOW", "WATCH", "SKIP"]
    score: int = Field(ge=0, le=100, description="0-100 值得买评分，>=80 才是真正的必买低价")
    summary: str = Field(description="一句话中文结论，不超过30字")
    reasoning: str = Field(description="结合90天历史分位、心理价与常见促销套路的具体理由，中文")
    risk_flags: list[str] = Field(
        default_factory=list,
        description="疑似风险，如：可能是配件/翻新/二手/伪降价/红眼航班",
    )


def _rule_fallback(current_price: float, target_price: float, stats_90d: dict, note: str) -> PriceVerdict:
    p15 = stats_90d.get("p15_90d")
    is_buy = current_price <= target_price and (p15 is None or current_price <= float(p15))
    return PriceVerdict(
        verdict="BUY_NOW" if is_buy else "WATCH",
        score=88 if is_buy else 55,
        summary="达到目标低价（规则兜底）" if is_buy else "暂未击穿目标或历史P15",
        reasoning=f"当前价 €{current_price:.2f}，目标价 €{target_price:.2f}，90天P15={p15}。（{note}）",
        risk_flags=[],
    )


def evaluate_deal_with_ai(
    item_type: Literal["product", "flight"],
    title: str,
    current_price: float,
    target_price: float,
    stats_90d: dict,
    extra_context: dict,
) -> tuple[PriceVerdict, str]:
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return _rule_fallback(current_price, target_price, stats_90d, "未配置AI密钥"), "rule_fallback"

    # 自动识别密钥类型：AQ. 开头走 Vertex AI Express 模式，AIza 开头走 Google AI Studio 模式
    is_vertex_key = api_key.startswith("AQ.")
    client = genai.Client(vertexai=is_vertex_key, api_key=api_key)

    env_model = (os.environ.get("GEMINI_MODEL") or "").strip()
    model_candidates: list[str] = []
    for m in [env_model, "gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash"]:
        if m and m not in model_candidates:
            model_candidates.append(m)

    prompt = f"""你是西班牙全网盯价顾问（CholloHunter ES），专门帮用户避开“先涨后降/配件误判/虚假低价/烂时刻航班”，只推荐真正的低价。

标的类别: {item_type}
标的标题: {title}
当前价格: €{current_price:.2f}
用户心理目标价/预算: €{target_price:.2f}
近90天历史价格统计: {json.dumps(stats_90d, ensure_ascii=False)}
附加信息: {json.dumps(extra_context, ensure_ascii=False)}

判定标准：
1. 若为商品：核查标题是否疑似配件、耗材、二手/翻新（Reacondicionado）、旧款混充或需要凑单/返现券；若是则严厉扣分并写入 risk_flags，判定为 SKIP。
2. 只有在价格 <= 目标价，且（样本不足10条 OR 当前价 <= 90天 P15 低价带 OR 明显处于史低附近）时，才可给出 BUY_NOW（score >= 80）。
3. 若为机票：综合考虑直飞/转机、起降时刻是否舒适、总停留时长以及是否明显低于同航线90天 P15 低价带；如果只是当下刚建单看到的常规价，应给 WATCH。
4. 用简洁直接的中文返回结构化 JSON。"""

    last_err = ""
    for model_name in model_candidates:
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=PriceVerdict,
                    temperature=0.2,
                ),
            )
            verdict = PriceVerdict.model_validate_json(resp.text)
            mode_tag = "vertex" if is_vertex_key else "aistudio"
            return verdict, f"{model_name} ({mode_tag})"
        except Exception as exc:
            last_err = str(exc)
            print(f"[AI] 模型 {model_name} 调用失败，尝试下一个备选: {exc}")

    print(f"[AI] 所有模型均不可用，启用规则兜底。最后错误: {last_err}")
    return _rule_fallback(current_price, target_price, stats_90d, "AI接口暂不可用"), "rule_fallback_api_error"
