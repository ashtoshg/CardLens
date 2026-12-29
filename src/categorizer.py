from __future__ import annotations

import json
import logging
import re
from typing import Optional

from src.models import CategorizationResult
from src.storage import SpendStorage

logger = logging.getLogger(__name__)

# Strip common Indian payment gateway prefixes & location suffixes for cleaner matching
GATEWAY_PREFIXES = re.compile(
    r"^(?:RAZORPAY\*|RZP\*|PAYU\*|PAYTM\*|PHONEPE\*|BILLDESK\*|CCA\*|UPI[-/]|POS[-/]|IND\*|IN\*)\s*",
    re.I,
)
CITY_SUFFIXES = re.compile(
    r"\s+(?:BANGALORE|BENGALURU|MUMBAI|DELHI|NEW DELHI|HYDERABAD|CHENNAI|PUNE|KOLKATA|GURUGRAM|GURGAON|NOIDA|BHILAI|RAIPUR|IN|IND)\b.*$",
    re.I,
)


def normalize_merchant_name(raw: str) -> str:
    cleaned = GATEWAY_PREFIXES.sub("", raw.strip())
    cleaned = CITY_SUFFIXES.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -*.,/")
    return cleaned or raw.strip()


class MerchantCategorizer:
    """Maps merchant names to 4-digit MCC + Credit Card Reward Category.

    Resolution order:
      1. Local rule table (`config/merchant_rules.yaml`)
      2. SQLite merchant cache (`merchant_cache` table)
      3. Gemini API fallback (`gemini-3.5-flash-lite` structured JSON) -> cached in SQLite
      4. Default fallback ("5999", "Other")
    """

    def __init__(
        self,
        merchant_rules: dict,
        storage: Optional[SpendStorage] = None,
        gemini_api_key: str = "",
        gemini_model: str = "gemini-3.5-flash-lite",
        gemini_enabled: bool = True,
    ) -> None:
        self.categories: list[str] = merchant_rules.get("categories", ["Other"])
        self.rules: list[dict] = merchant_rules.get("rules", [])
        self.storage = storage
        self.gemini_api_key = gemini_api_key
        self.gemini_model = gemini_model
        self.gemini_enabled = gemini_enabled and bool(gemini_api_key)
        self._genai_client = None

    def categorize_batch(self, merchants_raw: list[str]) -> dict[str, CategorizationResult]:
        """Categorize many merchants at once: resolves rules & SQLite cache first, then batches unknowns into ONE Gemini call."""
        results: dict[str, CategorizationResult] = {}
        unknowns: dict[str, tuple[str, str]] = {}  # key -> (merchant_raw, merchant_clean)

        for raw in merchants_raw:
            if raw in results:
                continue
            merchant_clean = normalize_merchant_name(raw)
            key = merchant_clean.lower()

            rule_hit = self._match_rules(raw, merchant_clean)
            if rule_hit:
                results[raw] = rule_hit
                continue

            if self.storage:
                cached = self.storage.get_cached_merchant(key)
                if cached:
                    results[raw] = cached
                    continue

            unknowns.setdefault(key, (raw, merchant_clean))

        if unknowns and self.gemini_enabled:
            batch_res = self._categorize_batch_with_gemini(unknowns)
            for key, res in batch_res.items():
                if self.storage:
                    self.storage.cache_merchant(key, res)
            for raw in merchants_raw:
                if raw not in results:
                    clean = normalize_merchant_name(raw)
                    k = clean.lower()
                    if k in batch_res:
                        results[raw] = batch_res[k]

        # Fill any remaining with default
        for raw in merchants_raw:
            if raw not in results:
                results[raw] = CategorizationResult(
                    mcc="5999",
                    category="Other",
                    merchant_clean=normalize_merchant_name(raw),
                    source="default",
                    confidence=0.2,
                )
        return results

    def _categorize_batch_with_gemini(
        self, unknowns: dict[str, tuple[str, str]]
    ) -> dict[str, CategorizationResult]:
        try:
            from google import genai
            from google.genai import types
        except ImportError:
            return {}

        if self._genai_client is None:
            self._genai_client = genai.Client(
                api_key=self.gemini_api_key,
                http_options=types.HttpOptions(timeout=45000),
            )

        items_list = [{"key": k, "raw": raw, "clean": clean} for k, (raw, clean) in unknowns.items()]
        out: dict[str, CategorizationResult] = {}

        # Process in chunks of 25 merchants per call
        for i in range(0, len(items_list), 25):
            chunk = items_list[i : i + 25]
            schema = {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "key": {"type": "string"},
                                "mcc": {"type": "string"},
                                "category": {"type": "string", "enum": self.categories},
                                "merchant_clean": {"type": "string"},
                            },
                            "required": ["key", "mcc", "category", "merchant_clean"],
                        },
                    }
                },
                "required": ["items"],
            }
            lines = "\n".join(f"- key={it['key']!r} | raw={it['raw']!r}" for it in chunk)
            prompt = (
                "Classify each Indian credit card merchant below into its most likely 4-digit ISO 18245 MCC "
                "and one of the allowed spend categories. Return the exact `key` for each merchant.\n"
                f"Allowed categories: {', '.join(self.categories)}\n\n"
                f"MERCHANTS:\n{lines}"
            )
            try:
                interaction = self._genai_client.interactions.create(
                    model=self.gemini_model,
                    input=prompt,
                    store=False,
                    response_format={
                        "type": "text",
                        "mime_type": "application/json",
                        "schema": schema,
                    },
                )
                parsed = json.loads(interaction.output_text or "{}")
                for row in parsed.get("items", []):
                    k = str(row.get("key") or "")
                    if k not in unknowns:
                        continue
                    mcc = re.sub(r"\D", "", str(row.get("mcc", "5999")))[:4].zfill(4)
                    cat = row.get("category", "Other")
                    if cat not in self.categories:
                        cat = "Other"
                    clean_name = str(row.get("merchant_clean") or unknowns[k][1]).strip()
                    out[k] = CategorizationResult(
                        mcc=mcc,
                        category=cat,
                        merchant_clean=clean_name,
                        source="gemini",
                        confidence=0.85,
                    )
            except Exception as exc:
                logger.warning("Gemini batch categorization failed (%d merchants): %s", len(chunk), exc)
        return out

    def categorize(self, merchant_raw: str) -> CategorizationResult:
        merchant_clean = normalize_merchant_name(merchant_raw)
        key = merchant_clean.lower()

        # 1. Rule-based match (check both raw and cleaned string)
        rule_hit = self._match_rules(merchant_raw, merchant_clean)
        if rule_hit:
            return rule_hit

        # 2. SQLite cache lookup
        if self.storage:
            cached = self.storage.get_cached_merchant(key)
            if cached:
                return cached

        # 3. Gemini API fallback
        if self.gemini_enabled:
            llm_res = self._categorize_with_gemini(merchant_raw, merchant_clean)
            if llm_res:
                if self.storage:
                    self.storage.cache_merchant(key, llm_res)
                return llm_res

        # 4. Default
        return CategorizationResult(
            mcc="5999",
            category="Other",
            merchant_clean=merchant_clean,
            source="default",
            confidence=0.2,
        )

    def _match_rules(self, merchant_raw: str, merchant_clean: str) -> Optional[CategorizationResult]:
        raw_l = merchant_raw.lower()
        clean_l = merchant_clean.lower()
        for rule in self.rules:
            pat = str(rule.get("pattern", "")).strip()
            if not pat:
                continue
            matched = False
            if pat.startswith("re:"):
                regex = pat[3:]
                if re.search(regex, raw_l, re.I) or re.search(regex, clean_l, re.I):
                    matched = True
            else:
                pat_l = pat.lower()
                if pat_l in raw_l or pat_l in clean_l:
                    matched = True
            if matched:
                return CategorizationResult(
                    mcc=str(rule.get("mcc", "5999")),
                    category=str(rule.get("category", "Other")),
                    merchant_clean=merchant_clean,
                    source="rule",
                    confidence=1.0,
                )
        return None

    def _categorize_with_gemini(
        self, merchant_raw: str, merchant_clean: str
    ) -> Optional[CategorizationResult]:
        try:
            from google import genai
        except ImportError:
            logger.warning("google-genai not installed; skipping Gemini categorization.")
            return None

        if self._genai_client is None:
            self._genai_client = genai.Client(api_key=self.gemini_api_key)

        schema = {
            "type": "object",
            "properties": {
                "mcc": {
                    "type": "string",
                    "description": "4-digit ISO 18245 Merchant Category Code (e.g. 5812, 5411, 5541)",
                },
                "category": {
                    "type": "string",
                    "enum": self.categories,
                },
                "merchant_clean": {
                    "type": "string",
                    "description": "Human-readable brand/merchant name",
                },
            },
            "required": ["mcc", "category", "merchant_clean"],
        }

        prompt = (
            "Classify this Indian credit card merchant into its most likely 4-digit ISO 18245 MCC "
            "and one of the allowed spend categories.\n"
            f"Raw merchant descriptor: {merchant_raw}\n"
            f"Cleaned merchant name: {merchant_clean}\n"
            f"Allowed categories: {', '.join(self.categories)}"
        )

        try:
            interaction = self._genai_client.interactions.create(
                model=self.gemini_model,
                input=prompt,
                store=False,
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": schema,
                },
            )
            parsed = json.loads(interaction.output_text or "{}")
            mcc = re.sub(r"\D", "", str(parsed.get("mcc", "5999")))[:4].zfill(4)
            category = parsed.get("category", "Other")
            if category not in self.categories:
                category = "Other"
            clean_name = str(parsed.get("merchant_clean") or merchant_clean).strip()
            return CategorizationResult(
                mcc=mcc,
                category=category,
                merchant_clean=clean_name,
                source="gemini",
                confidence=0.85,
            )
        except Exception as exc:
            logger.warning("Gemini categorization failed for '%s': %s", merchant_raw, exc)
            return None
