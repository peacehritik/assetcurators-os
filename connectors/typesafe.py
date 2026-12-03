#!/usr/bin/env python3
"""
Official TypeSafe AI client - System One probabilistic and typed decision engine (Jev).

Docs: https://docs.typesafe.ai/
  - Inference entry point: POST https://api.typesafe.ai/v1/systemone
  - Catalog entry point: GET https://api.typesafe.ai/v1/models
  - Authentication: Bearer token via TYPESAFE_API_KEY
  - Supported primitives:
    * Choice : returns choice (str), probabilities (dict), confidence (float)
    * Score  : returns score (float, mathematical expectation), probabilities (dict), confidence (float)
    * Noul   : returns noul (float probability 0.0 - 1.0, no separate confidence field)
"""

import os
import json
from datetime import datetime, timezone
from typing import Dict, Any, Optional, List, Tuple
import requests


class TypeSafeError(Exception):
    pass


_TIER1_TLDS = frozenset({".com", ".ai", ".io"})
_TIER2_TLDS = frozenset({".net", ".org", ".app", ".dev", ".co"})
_ACQ_ALIAS = {
    "BUY": "BUY_NOW",
    "BUY_NOW": "BUY_NOW",
    "WATCH": "WATCHLIST",
    "WATCHLIST": "WATCHLIST",
    "PASS": "SKIP",
    "SKIP": "SKIP",
    "INSUFFICIENT_DATA": "INSUFFICIENT_DATA",
}


def _extract_domain_metrics(clean_name: str, tld: Optional[str] = None) -> Dict[str, Any]:
    """Extracts deterministic lexical and TLD tier signals for System One state."""
    parts = clean_name.rsplit(".", 1)
    sld = parts[0] if len(parts) == 2 else clean_name
    raw_tld = tld if tld else (("." + parts[1]) if len(parts) == 2 else ".com")
    norm_tld = "." + str(raw_tld).strip().lower().lstrip(".")
    if norm_tld in _TIER1_TLDS:
        tier = "tier1_core"
    elif norm_tld in _TIER2_TLDS:
        tier = "tier2_standard"
    else:
        tier = "tier3_niche"
    n_len = max(1, len(sld))
    vowels = sum(1 for ch in sld if ch in "aeiouy")
    return {
        "sld": sld,
        "sld_length": len(sld),
        "has_hyphen": "-" in sld,
        "has_digits": any(ch.isdigit() for ch in sld),
        "tld": norm_tld,
        "tld_tier": tier,
        "vowel_ratio": round(vowels / n_len, 3),
    }


def _compute_choice_confidence(probs: Dict[str, Any], api_confidence: Any) -> float:
    """Uses API confidence when provided, else computes official Choice confidence:
    (p_max - 1/n) / (1 - 1/n), clamped to [0.0, 1.0]."""
    if api_confidence is not None:
        try:
            val = float(api_confidence)
            return max(0.0, min(1.0, val))
        except (TypeError, ValueError):
            pass
    if isinstance(probs, dict):
        vals = []
        for v in probs.values():
            try:
                vals.append(float(v))
            except (TypeError, ValueError):
                continue
        n = len(vals)
        if n >= 2:
            max_p = max(vals)
            raw_conf = (max_p - (1.0 / n)) / (1.0 - (1.0 / n))
            return max(0.0, min(1.0, raw_conf))
    return 0.0


def _classify_epistemic_uncertainty(recommendation: str, confidence: float, probs: Dict[str, Any]) -> Dict[str, Any]:
    """Quantifies epistemic uncertainty from INSUFFICIENT_DATA mass and normalized confidence."""
    insuff_prob = 0.0
    if isinstance(probs, dict) and probs.get("INSUFFICIENT_DATA") is not None:
        try:
            insuff_prob = max(0.0, min(1.0, float(probs.get("INSUFFICIENT_DATA") or 0.0)))
        except (TypeError, ValueError):
            insuff_prob = 0.0
    if recommendation == "INSUFFICIENT_DATA" or insuff_prob >= 0.35 or confidence < 0.40:
        level = "high"
    elif confidence < 0.72 or insuff_prob >= 0.15:
        level = "medium"
    else:
        level = "low"
    return {
        "level": level,
        "insufficient_data_probability": round(insuff_prob, 4),
        "requires_human_review": level != "low",
        "confidence_pct": round(confidence * 100.0, 1),
    }


def _build_structured_rationale(
    mode: str,
    recommendation: str,
    confidence: float,
    score_val: float,
    noul_val: float,
    uncertainty: Dict[str, Any],
    state: Dict[str, Any],
    secondary_noul: Optional[float] = None,
) -> Dict[str, Any]:
    """Builds a deterministic structured justification grounded strictly in Jev answers and state."""
    conf_pct = round(confidence * 100.0, 1)
    signals: List[str] = []
    risks: List[str] = []

    if mode == "acquisition":
        signals.append(f"Commercial score: {round(score_val, 2)}/4.0")
        signals.append(f"Brandability probability: {round(noul_val * 100.0, 1)}%")
        if secondary_noul is not None:
            signals.append(f"Trademark safety probability: {round(secondary_noul * 100.0, 1)}%")
            if secondary_noul < 0.6:
                risks.append("Elevated trademark similarity risk detected")
        if state.get("availability"):
            signals.append(f"Availability: {state['availability']}")
        if state.get("dnrater_bin_usd"):
            signals.append(f"DNRater BIN reference: ${float(state['dnrater_bin_usd']):,.0f}")
        if state.get("has_hyphen") or state.get("has_digits"):
            risks.append("SLD contains hyphen or digits (lower radio-test quality)")
        if state.get("trademark_risk") in ("medium", "high"):
            risks.append(f"Reported trademark risk: {state['trademark_risk']}")
        summary = (
            f"Jev acquisition verdict {recommendation} ({conf_pct}% confidence): "
            f"commercial score {round(score_val, 2)}/4.0, brandability {round(noul_val * 100.0, 1)}%."
        )
        next_step = {
            "BUY_NOW": "Verify registrar checkout price and acquire if registration cost fits ROI target.",
            "WATCHLIST": "Monitor availability or run DNRater BIN appraisal before committing capital.",
            "SKIP": "Do not acquire; low liquidity or structural naming weaknesses.",
            "INSUFFICIENT_DATA": "Gather WHOIS availability and DNRater BIN evidence before deciding.",
        }.get(recommendation, "Review candidate metrics manually.")
    else:
        signals.append(f"Market liquidity score: {round(score_val, 2)}/4.0")
        signals.append(f"Worth renewal probability: {round(noul_val * 100.0, 1)}%")
        if secondary_noul is not None:
            signals.append(f"Pricing alignment probability: {round(secondary_noul * 100.0, 1)}%")
            if secondary_noul < 0.5:
                risks.append("Asking prices may be misaligned with current demand")
        if state.get("inbound_offers_count"):
            signals.append(
                f"Inbound offers: {state['inbound_offers_count']} (max ${float(state.get('max_inbound_offer_usd') or 0):,.0f})"
            )
        if state.get("dnrater_bin_usd"):
            signals.append(f"DNRater BIN reference: ${float(state['dnrater_bin_usd']):,.0f}")
        if state.get("days_until_expiry") is not None:
            signals.append(f"Days until expiry: {state['days_until_expiry']}")
        if not state.get("inbound_offers_count") and not state.get("leads_30d") and not state.get("views_30d"):
            risks.append("No observed inbound offers, leads, or 30d views")
        summary = (
            f"Jev portfolio verdict {recommendation} ({conf_pct}% confidence): "
            f"liquidity score {round(score_val, 2)}/4.0, worth renewal {round(noul_val * 100.0, 1)}%."
        )
        next_step = {
            "RENEW": "Keep asset active and renew ahead of expiration.",
            "REVIEW": "Re-evaluate pricing matrix, lander, or outbound pitch before expiration.",
            "DROP": "Do not renew at expiry unless new buyer traction emerges.",
            "INSUFFICIENT_DATA": "Sync marketplace analytics or run DNRater BIN appraisal to reduce uncertainty.",
        }.get(recommendation, "Inspect domain dossier before expiration.")

    if uncertainty.get("requires_human_review"):
        risks.append(
            f"Epistemic uncertainty is {uncertainty.get('level')} ({conf_pct}% confidence) - human review advised"
        )

    return {
        "summary": summary,
        "signals": signals,
        "risks": risks,
        "next_step": next_step,
    }


class TypeSafeClient:
    DEFAULT_BASE = "https://api.typesafe.ai/v1"
    DEFAULT_MODEL = "jev-latest"
    DEFAULT_TIMEOUT = 30

    def __init__(self, api_key: Optional[str] = None, model: Optional[str] = None, base_url: Optional[str] = None):
        self._key_override = (api_key or "").strip()
        self._model_override = (model or "").strip()
        self._base_override = (base_url or "").strip()

    @property
    def api_key(self) -> str:
        return (self._key_override or os.environ.get("TYPESAFE_API_KEY", "")).strip()

    @property
    def model(self) -> str:
        return (
            self._model_override
            or os.environ.get("TYPESAFE_MODEL", "").strip()
            or self.DEFAULT_MODEL
        )

    @property
    def base_url(self) -> str:
        return (
            self._base_override
            or os.environ.get("TYPESAFE_API_BASE", "").strip()
            or self.DEFAULT_BASE
        ).rstrip("/")

    @property
    def timeout(self) -> int:
        try:
            return max(5, int(os.environ.get("TYPESAFE_TIMEOUT_SECONDS", "").strip() or self.DEFAULT_TIMEOUT))
        except ValueError:
            return self.DEFAULT_TIMEOUT

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "User-Agent": "DomainPortfolioCRM-TypeSafe/1.0"
        }

    def check_api_status(self) -> Dict[str, Any]:
        """GET /v1/models: validates the API key and returns the accessible model versions."""
        if not self.is_configured():
            return {
                "status": "not_configured",
                "message": "TYPESAFE_API_KEY missing in .env"
            }
        url = f"{self.base_url}/models"
        try:
            resp = requests.get(url, headers=self._headers(), timeout=15)
            if resp.status_code == 200:
                data = resp.json() or {}
                models_list = []
                raw_models = data.get("models") or data.get("data") or []
                if isinstance(raw_models, list):
                    for m in raw_models:
                        if isinstance(m, dict) and m.get("id"):
                            models_list.append(str(m["id"]))
                        elif isinstance(m, str):
                            models_list.append(m)
                return {
                    "status": "ok",
                    "message": "TypeSafe API connected",
                    "current_model": self.model,
                    "available_models": models_list,
                    "detail": f"{len(models_list)} model(s) accessible on account"
                }
            if resp.status_code == 401:
                return {"status": "invalid_key", "message": "Invalid TypeSafe key (401)"}
            if resp.status_code == 403:
                return {"status": "forbidden", "message": "Access denied by TypeSafe (403)"}
            return {"status": "error", "message": f"HTTP {resp.status_code}: {resp.text[:140]}"}
        except Exception as e:
            return {"status": "unreachable", "message": f"Unreachable: {str(e)[:140]}"}

    def execute_system_one(self, state: Any, questions: Dict[str, Any], model: Optional[str] = None) -> Dict[str, Any]:
        """POST /v1/systemone: runs a typed decisional inference with Jev."""
        if not self.is_configured():
            raise TypeSafeError("TYPESAFE_API_KEY missing in .env")

        target_model = (model or self.model).strip() or self.DEFAULT_MODEL
        url = f"{self.base_url}/systemone"
        payload = {
            "model": target_model,
            "state": state,
            "questions": questions
        }

        try:
            resp = requests.post(url, headers=self._headers(), json=payload, timeout=self.timeout)
        except requests.exceptions.RequestException as e:
            raise TypeSafeError(f"TypeSafe API network failure: {e}") from e

        if resp.status_code >= 400:
            err_msg = resp.text[:280]
            try:
                j = resp.json()
                err_msg = j.get("error") or j.get("message") or err_msg
            except Exception:
                pass
            raise TypeSafeError(f"TypeSafe {resp.status_code} [{target_model}]: {err_msg}")

        try:
            return resp.json() or {}
        except Exception as e:
            raise TypeSafeError(f"TypeSafe response not decodable as JSON: {e}") from e

    # ---------------- Acquisition Evaluation (Wino / WHOIS / Combiner / Assistant) ----------------

    def evaluate_acquisition(self, domain_name: str, trend_topic: Optional[str] = None,
                             headline_context: Optional[str] = None, tld: Optional[str] = None,
                             model: Optional[str] = None,
                             evidence: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Evaluates an acquisition candidate with TypeSafe Jev System One.
        Returns BUY_NOW / WATCHLIST / SKIP / INSUFFICIENT_DATA, calibrated confidence,
        decimal commercial score (0.0-4.0), brandability & trademark safety Noul probabilities,
        epistemic uncertainty, and structured rationale."""
        clean_name = str(domain_name or "").strip().lower()
        if not clean_name:
            raise ValueError("domain name is required for evaluation")

        ev = dict(evidence) if isinstance(evidence, dict) else {}
        metrics = _extract_domain_metrics(clean_name, tld=tld)

        state: Dict[str, Any] = {
            "mode": "acquisition",
            "candidate_domain": clean_name,
            **metrics,
            "trend_topic": trend_topic or "Emergent Tech & Business Trend",
            "context": headline_context or "Global B2B market trend and buyer demand evaluation",
            "evaluated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        }
        for opt_k in (
            "source_tool", "availability", "investment_thesis", "buyer_persona",
            "trademark_risk", "dnrater_bin_usd", "ai_estimated_bin_usd",
            "registration_cost_usd", "asking_price_usd", "local_heuristic_score",
        ):
            if ev.get(opt_k) is not None and ev.get(opt_k) != "":
                state[opt_k] = ev[opt_k]

        questions = {
            "acquisition_recommendation": {
                "type": "choice",
                "instructions": "Should an institutional domain investor acquire this candidate domain given its lexical quality, TLD, availability, valuation signals, and trend durability?",
                "criteria": {
                    "BUY_NOW": "Strong commercial liquidity: short, clean radio-test name in a durable B2B vertical with attractive resale upside over acquisition cost",
                    "WATCHLIST": "Promising or speculative candidate; monitor availability, wait for price drop, or gather extra valuation evidence before buying",
                    "SKIP": "Low liquidity, weak naming structure, hyphen/digit friction, trademark conflict risk, or insufficient buyer demand",
                    "INSUFFICIENT_DATA": "Insufficient context or valuation evidence to decide reliably"
                }
            },
            "commercial_score": {
                "type": "score",
                "instructions": "Rate the aftermarket market value and the commercial resale potential of this domain on a scale of 0 to 4",
                "criteria": [
                    "0: No potential, illiquid, term with no market value",
                    "1: Low potential, very hard to resell on the marketplaces",
                    "2: Standard brandable name, regular catalog listing",
                    "3: Excellent premium domain, strong buyer demand",
                    "4: Exceptional name, ultra-short or category killer"
                ]
            },
            "brandability": {
                "type": "noul",
                "instructions": "Is this domain name clean, passes the radio test, smooth to pronounce, and free of ugly digits or hyphens?"
            },
            "trademark_safety": {
                "type": "noul",
                "instructions": "Is this domain name free of obvious trademark conflicts with existing major brands or protected marks?"
            }
        }

        raw = self.execute_system_one(state=state, questions=questions, model=model)
        answers = raw.get("answers") or {}

        # Contract-conform parsing: confidence on Choice and Score, direct probability on Noul
        q_rec = answers.get("acquisition_recommendation") or {}
        q_score = answers.get("commercial_score") or {}
        q_brand = answers.get("brandability") or {}
        q_tm = answers.get("trademark_safety") or {}

        raw_choice = str(q_rec.get("choice") or "WATCHLIST").strip().upper()
        recommendation = _ACQ_ALIAS.get(raw_choice, raw_choice if raw_choice in ("BUY_NOW", "WATCHLIST", "SKIP", "INSUFFICIENT_DATA") else "WATCHLIST")
        rec_probs = q_rec.get("probabilities") or {}
        rec_conf = _compute_choice_confidence(rec_probs, q_rec.get("confidence"))

        score_val = float(q_score.get("score") or 0.0) if q_score.get("score") is not None else 0.0
        score_probs = q_score.get("probabilities") or {}
        score_conf = _compute_choice_confidence(score_probs, q_score.get("confidence"))

        brand_noul = float(q_brand.get("noul") or 0.0) if q_brand.get("noul") is not None else 0.0
        tm_noul = float(q_tm.get("noul") or 0.0) if q_tm.get("noul") is not None else 0.0

        uncertainty = _classify_epistemic_uncertainty(recommendation, rec_conf, rec_probs)
        rationale = _build_structured_rationale(
            mode="acquisition",
            recommendation=recommendation,
            confidence=rec_conf,
            score_val=score_val,
            noul_val=brand_noul,
            uncertainty=uncertainty,
            state=state,
            secondary_noul=tm_noul if q_tm else None,
        )
        actionable = "WATCHLIST" if recommendation == "INSUFFICIENT_DATA" else recommendation
        usage = raw.get("usage") or {}

        return {
            "success": True,
            "mode": "acquisition",
            "domain_name": clean_name,
            "evaluation_type": "acquisition",
            "provider": "typesafe-jev",
            "model_requested": (model or self.model),
            "model_actual": str(raw.get("model") or (model or self.model)),
            "recommendation": recommendation,
            "actionable_decision": actionable,
            "recommendation_confidence": round(rec_conf, 4),
            "confidence_pct": uncertainty["confidence_pct"],
            "recommendation_probabilities": rec_probs,
            "commercial_score": round(score_val, 2),
            "score_confidence": round(score_conf, 4),
            "score_probabilities": score_probs,
            "brandability_probability": round(brand_noul, 4),
            "trademark_safety_probability": round(tm_noul, 4),
            "epistemic_uncertainty": uncertainty,
            "rationale": rationale,
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "state_snapshot": state,
            "raw_response": raw
        }

    # ---------------- Portfolio Renewal Evaluation (AI Assistant & Dashboard) ----------------

    def evaluate_portfolio(self, domain_data: Dict[str, Any], model: Optional[str] = None) -> Dict[str, Any]:
        """Evaluates an existing portfolio domain (portfolio.db) to steer the RENEW / REVIEW / DROP decision."""
        clean_name = str(domain_data.get("domain_name") or "").strip().lower()
        if not clean_name:
            raise ValueError("domain_name is required in domain_data")

        metrics = _extract_domain_metrics(clean_name, tld=domain_data.get("tld"))
        renewal_cost = float(domain_data.get("renewal_cost") or 12.0)
        buy_now_price = float(domain_data.get("buy_now_price") or 0.0)
        bin_ratio = round(buy_now_price / renewal_cost, 2) if (buy_now_price > 0 and renewal_cost > 0) else None

        state: Dict[str, Any] = {
            "mode": "renewal",
            "domain_name": clean_name,
            **metrics,
            "registrar": domain_data.get("registrar") or "Unknown",
            "category": domain_data.get("category") or "Brandable",
            "status": domain_data.get("status") or "Actif",
            "purchase_cost_usd": float(domain_data.get("purchase_cost") or 0.0),
            "renewal_cost_usd": renewal_cost,
            "total_renewal_spend_usd": float(domain_data.get("total_renewal_spend") or 0.0),
            "buy_now_price_usd": buy_now_price,
            "floor_price_usd": float(domain_data.get("floor_price") or 0.0),
            "min_offer_usd": float(domain_data.get("min_offer") or 0.0),
            "target_price_usd": float(domain_data.get("target_price") or 0.0),
            "dnrater_bin_usd": float(domain_data["dnrater_bin_usd"]) if domain_data.get("dnrater_bin_usd") is not None else None,
            "dnrater_note": domain_data.get("dnrater_note") or None,
            "bin_to_renewal_ratio": bin_ratio,
            "inbound_offers_count": int(domain_data.get("offers_count") or 0),
            "max_inbound_offer_usd": float(domain_data.get("max_offer") or 0.0),
            "leads_count": int(domain_data.get("leads_count") or 0),
            "views_30d": int(domain_data.get("views_30d") or 0),
            "leads_30d": int(domain_data.get("leads_30d") or 0),
            "marketplaces_listed": domain_data.get("marketplaces") or "",
            "sales_lander": domain_data.get("sales_lander") or "",
            "days_until_expiry": domain_data.get("days_until_expiry"),
            "expiration_date": domain_data.get("expiration_date"),
            "current_jev_decision": domain_data.get("jev_decision") or None,
            "previous_evaluations_count": int(domain_data.get("previous_evaluations_count") or 0),
        }

        questions = {
            "portfolio_decision": {
                "type": "choice",
                "instructions": "Which portfolio management decision should be taken for this domain, given its holding costs, DNRater valuation, inbound traction, and aftermarket liquidity?",
                "criteria": {
                    "RENEW": "Profitable or strategic asset with solid liquidity or valuation upside to keep and renew",
                    "REVIEW": "Uncertain performance; requires a price adjustment, sales lander update, or outbound push before expiration",
                    "DROP": "Unprofitable or tractionless asset whose renewal would be a recurring financial loss",
                    "INSUFFICIENT_DATA": "Insufficient traffic history, valuation, or offer data to decide with high certainty"
                }
            },
            "market_liquidity": {
                "type": "score",
                "instructions": "Rate the market liquidity and observed buyer demand on this domain",
                "criteria": [
                    "0: No traction, zero buyer interest",
                    "1: Low activity, resale very unlikely without a major discount",
                    "2: Average traction, standard investment profile",
                    "3: Good liquidity, regular consultations or buyer offers",
                    "4: Strong liquidity, fast-turnover asset"
                ]
            },
            "worth_renewal": {
                "type": "noul",
                "instructions": "Does the expected resale value of this domain significantly exceed its annual renewal cost?"
            },
            "pricing_alignment": {
                "type": "noul",
                "instructions": "Are the current Buy Now and floor prices realistically aligned with aftermarket demand and valuation signals?"
            }
        }

        raw = self.execute_system_one(state=state, questions=questions, model=model)
        answers = raw.get("answers") or {}

        q_dec = answers.get("portfolio_decision") or {}
        q_liq = answers.get("market_liquidity") or {}
        q_worth = answers.get("worth_renewal") or {}
        q_align = answers.get("pricing_alignment") or {}

        recommendation = str(q_dec.get("choice") or "REVIEW").strip().upper()
        if recommendation not in ("RENEW", "REVIEW", "DROP", "INSUFFICIENT_DATA"):
            recommendation = "REVIEW"
        rec_probs = q_dec.get("probabilities") or {}
        rec_conf = _compute_choice_confidence(rec_probs, q_dec.get("confidence"))

        score_val = float(q_liq.get("score") or 0.0) if q_liq.get("score") is not None else 0.0
        score_probs = q_liq.get("probabilities") or {}
        score_conf = _compute_choice_confidence(score_probs, q_liq.get("confidence"))

        worth_noul = float(q_worth.get("noul") or 0.0) if q_worth.get("noul") is not None else 0.0
        align_noul = float(q_align.get("noul") or 0.0) if q_align.get("noul") is not None else 0.0

        uncertainty = _classify_epistemic_uncertainty(recommendation, rec_conf, rec_probs)
        rationale = _build_structured_rationale(
            mode="renewal",
            recommendation=recommendation,
            confidence=rec_conf,
            score_val=score_val,
            noul_val=worth_noul,
            uncertainty=uncertainty,
            state=state,
            secondary_noul=align_noul if q_align else None,
        )
        actionable = "REVIEW" if recommendation == "INSUFFICIENT_DATA" else recommendation
        usage = raw.get("usage") or {}

        return {
            "success": True,
            "mode": "renewal",
            "domain_name": clean_name,
            "domain_id": domain_data.get("id"),
            "evaluation_type": "portfolio",
            "provider": "typesafe-jev",
            "model_requested": (model or self.model),
            "model_actual": str(raw.get("model") or (model or self.model)),
            "recommendation": recommendation,
            "actionable_decision": actionable,
            "recommendation_confidence": round(rec_conf, 4),
            "confidence_pct": uncertainty["confidence_pct"],
            "recommendation_probabilities": rec_probs,
            "commercial_score": round(score_val, 2),
            "score_confidence": round(score_conf, 4),
            "score_probabilities": score_probs,
            "brandability_probability": round(worth_noul, 4),
            "pricing_alignment_probability": round(align_noul, 4),
            "epistemic_uncertainty": uncertainty,
            "rationale": rationale,
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "state_snapshot": state,
            "raw_response": raw
        }

    def evaluate(self, domain_name: str, mode: str = "renewal",
                 domain_data: Optional[Dict[str, Any]] = None,
                 evidence: Optional[Dict[str, Any]] = None,
                 model: Optional[str] = None) -> Dict[str, Any]:
        """Unified dual-mode Jev dispatcher: 'renewal'/'portfolio' or 'acquisition'."""
        m = str(mode or "renewal").strip().lower()
        if m == "acquisition":
            ev = dict(evidence) if isinstance(evidence, dict) else {}
            return self.evaluate_acquisition(
                domain_name=domain_name,
                trend_topic=ev.get("trend_topic"),
                headline_context=ev.get("context") or ev.get("headline_context"),
                tld=ev.get("tld"),
                model=model,
                evidence=ev,
            )
        payload = dict(domain_data) if isinstance(domain_data, dict) else {}
        payload.setdefault("domain_name", domain_name)
        return self.evaluate_portfolio(payload, model=model)