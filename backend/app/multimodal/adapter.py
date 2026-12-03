"""
Phase 6: Multimodal Model Adapter
Defines the abstract interface and concrete implementations for multimodal vision-language models:
- IMultimodalModelAdapter (Contract)
- GeminiMultimodalAdapter (Real Vision Model integration via HTTP REST API)
- MockMultimodalModelAdapter (Deterministic test adapter covering all 14 required evaluation scenarios)
"""

import base64
import json
import logging
import os
from abc import ABC, abstractmethod
from typing import Any, Dict, Optional
import httpx

from .config import MultimodalConfig
from .prompts import SYSTEM_INSTRUCTION_V1, USER_INSTRUCTION_V1
from ..schemas.error import ErrorCode
from ..services.pipeline_interface import PipelineProcessingError, UpstreamInferenceError

import re

logger = logging.getLogger(__name__)


def sanitize_secret_text(text: str) -> str:
    """Scrubs API keys, bearer tokens, or query strings from error text to prevent log leaks."""
    if not text:
        return ""
    sanitized = re.sub(r"AIza[0-9A-Za-z-_]{30,}", "[REDACTED_API_KEY]", text)
    sanitized = re.sub(r"AQ\.[0-9A-Za-z._-]{20,}", "[REDACTED_API_KEY]", sanitized)
    sanitized = re.sub(r"(key|token|secret|password)=([^& \t\n\r]+)", r"\1=[REDACTED]", sanitized, flags=re.IGNORECASE)
    sanitized = re.sub(r"(x-goog-api-key['\":\s]+)([^'\"\s,\}]+)", r"\1[REDACTED]", sanitized, flags=re.IGNORECASE)
    return sanitized


class IMultimodalModelAdapter(ABC):
    """
    Abstract interface for multimodal vision-language model execution.
    Decouples the extraction service from specific cloud or local model providers.
    """

    @abstractmethod
    def is_available(self) -> bool:
        """Returns True if the adapter has valid credentials/weights and can be invoked."""
        pass

    @abstractmethod
    async def extract(
        self,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
        config: Optional[MultimodalConfig] = None,
        scenario: Optional[str] = None,
    ) -> str:
        """
        Executes multimodal vision-language inference on raw prescription image bytes.

        Args:
            image_bytes: Raw binary image payload.
            mime_type: Image MIME type ('image/jpeg', 'image/png', etc.).
            config: Multimodal inference configuration.
            scenario: Optional deterministic scenario override for test adapters.

        Returns:
            str: Raw text output from model (expected to contain structured JSON).

        Raises:
            PipelineProcessingError: Standardized error envelope on failure.
        """
        pass


class GeminiMultimodalAdapter(IMultimodalModelAdapter):
    """
    Real multimodal vision-language adapter connecting directly to the Google Gemini
    generateContent API via asynchronous HTTP.
    """

    def __init__(self, config: Optional[MultimodalConfig] = None, settings: Optional[Any] = None):
        self.config = config or MultimodalConfig()
        self.settings = settings

    def get_active_settings(self) -> Optional[Any]:
        if self.settings is not None:
            return self.settings
        try:
            from ..main import app
            from ..config import get_settings
            if get_settings in getattr(app, "dependency_overrides", {}):
                return app.dependency_overrides[get_settings]()
        except Exception:
            pass
        return None

    def _resolve_api_key(self, active_config: MultimodalConfig) -> Optional[str]:
        settings = self.get_active_settings()
        if settings is not None:
            key = getattr(settings, "GEMINI_API_KEY", None)
            if key is None:
                key = getattr(settings, "GOOGLE_API_KEY", None)
            if key is not None:
                if active_config.is_valid_key(key):
                    return key.strip().strip("'\"")
                return None
        return active_config.get_api_key()

    def _resolve_model_id(self, active_config: MultimodalConfig) -> str:
        settings = self.get_active_settings()
        if settings is not None:
            mid = getattr(settings, "MULTIMODAL_MODEL_ID", None) or getattr(settings, "GEMINI_MODEL", None)
            if mid:
                return str(mid).strip()
        return active_config.model_id

    def _resolve_max_tokens(self, active_config: MultimodalConfig, model_id: str) -> int:
        configured = active_config.max_tokens
        settings = self.get_active_settings()
        if settings is not None:
            s_tokens = getattr(settings, "MULTIMODAL_MAX_TOKENS", None)
            if isinstance(s_tokens, int) and s_tokens > configured:
                configured = s_tokens
        if "gemini-3" in model_id.lower() and configured <= 4096:
            return 8192
        return configured

    def _resolve_timeout_seconds(self, active_config: MultimodalConfig) -> float:
        configured = active_config.timeout_seconds
        settings = self.get_active_settings()
        if settings is not None:
            s_timeout = getattr(settings, "MULTIMODAL_TIMEOUT_SECONDS", None)
            if isinstance(s_timeout, (int, float)) and s_timeout > configured:
                configured = float(s_timeout)
        return configured

    def _build_endpoint_and_headers(self, model_id: str, api_key: str) -> tuple[str, Dict[str, str], bool]:
        settings = self.get_active_settings()
        use_vertex = False
        vertex_location = "global"
        base_url = "https://generativelanguage.googleapis.com"

        if settings is not None:
            use_vertex = bool(getattr(settings, "GEMINI_USE_VERTEX_AI", False))
            vertex_location = str(getattr(settings, "VERTEX_AI_LOCATION", "global") or "global").strip()
            custom_base = getattr(settings, "GEMINI_API_BASE_URL", None)
            if custom_base:
                base_url = str(custom_base).strip()
        else:
            use_vertex = os.environ.get("GEMINI_USE_VERTEX_AI", "").lower().strip() in ("1", "true", "yes")
            vertex_location = os.environ.get("VERTEX_AI_LOCATION", "global").strip() or "global"
            base_url = (os.environ.get("GEMINI_API_BASE_URL") or base_url).strip()

        base_url = base_url.rstrip("/")
        if use_vertex:
            host = "aiplatform.googleapis.com" if vertex_location == "global" else f"{vertex_location}-aiplatform.googleapis.com"
            url = f"https://{host}/v1/publishers/google/models/{model_id}:generateContent?key={api_key}"
            headers = {"Content-Type": "application/json"}
            return url, headers, True

        url = f"{base_url}/v1beta/models/{model_id}:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }
        return url, headers, False

    def is_available(self) -> bool:
        api_key = self._resolve_api_key(self.config)
        return bool(api_key and self.config.is_valid_key(api_key))

    async def extract(
        self,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
        config: Optional[MultimodalConfig] = None,
        scenario: Optional[str] = None,
    ) -> str:
        active_config = config or self.config
        api_key = self._resolve_api_key(active_config)
        model_id = self._resolve_model_id(active_config)

        if not api_key:
            raise UpstreamInferenceError(
                code=ErrorCode.MODEL_UNAVAILABLE,
                message=(
                    f"Multimodal vision model provider '{active_config.provider}' is unavailable: "
                    f"GEMINI_API_KEY is missing or is an invalid placeholder in .env."
                ),
                stage="multimodal_inference_dispatch",
                status_code=503,
                retryable=True,
                details={
                    "provider": active_config.provider,
                    "model_id": model_id,
                    "env_var": active_config.api_key_env_var,
                },
            )

        # Validate input image
        if not image_bytes or len(image_bytes) < 10 or image_bytes == b"VALID_IMAGE_MOCK_STREAM":
            raise PipelineProcessingError(
                code=ErrorCode.PROCESSING_FAILED,
                message="Cannot perform multimodal extraction: Prescription image payload is empty or invalid.",
                stage="multimodal_input_validation",
                status_code=400,
                retryable=False,
            )

        b64_image = base64.b64encode(image_bytes).decode("utf-8")
        url, headers, is_vertex = self._build_endpoint_and_headers(model_id, api_key)
        max_tokens = self._resolve_max_tokens(active_config, model_id)
        timeout_sec = self._resolve_timeout_seconds(active_config)

        generation_config: Dict[str, Any] = {
            "temperature": active_config.temperature,
            "maxOutputTokens": max_tokens,
            "responseMimeType": "application/json",
        }
        if "gemini-3" in model_id.lower():
            generation_config["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}

        content_entry: Dict[str, Any] = {
            "parts": [
                {"text": USER_INSTRUCTION_V1},
                {
                    "inlineData": {
                        "mimeType": mime_type,
                        "data": b64_image,
                    }
                },
            ]
        }
        if is_vertex:
            content_entry["role"] = "user"

        request_body = {
            "systemInstruction": {
                "parts": [{"text": SYSTEM_INSTRUCTION_V1}]
            },
            "contents": [content_entry],
            "generationConfig": generation_config,
        }

        timeout = httpx.Timeout(
            timeout=timeout_sec,
            connect=15.0,
            read=timeout_sec,
            write=max(30.0, timeout_sec),
        )

        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(
                        url,
                        json=request_body,
                        headers=headers,
                    )

                    if response.status_code != 200:
                        raw_err = response.text[:500]
                        sanitized_error = sanitize_secret_text(raw_err)
                        logger.error(f"Gemini API returned status {response.status_code}: {sanitized_error}")

                        err_msg = ""
                        err_status = ""
                        try:
                            err_json = response.json()
                            if isinstance(err_json, dict) and isinstance(err_json.get("error"), dict):
                                err_msg = str(err_json["error"].get("message") or "")
                                err_status = str(err_json["error"].get("status") or "")
                        except Exception:
                            pass

                        if response.status_code in (429, 503) and attempt < max_attempts:
                            delay_sec = 1.5 * attempt
                            logger.info(
                                "Transient Gemini %s encountered on attempt %d/%d; retrying in %.1fs...",
                                response.status_code,
                                attempt,
                                max_attempts,
                                delay_sec,
                            )
                            import asyncio
                            await asyncio.sleep(delay_sec)
                            continue

                        if response.status_code == 400:
                            lower_err = f"{err_msg} {sanitized_error}".lower()
                            if "location is not supported" in lower_err or err_status == "FAILED_PRECONDITION":
                                raise UpstreamInferenceError(
                                    code=ErrorCode.MODEL_UNAVAILABLE,
                                    message=(
                                        f"Cloud AI provider rejected the request because the backend server region "
                                        f"is not supported by the Gemini free tier ({err_msg or 'User location is not supported for the API use.'}). "
                                        f"Deploy the backend to a supported region (e.g., Render US-West Oregon or US-East Ohio) "
                                        f"or enable Cloud Billing in Google AI Studio."
                                    ),
                                    stage="multimodal_inference_dispatch",
                                    status_code=503,
                                    retryable=False,
                                    details={
                                        "http_status": 400,
                                        "provider_status": err_status or "FAILED_PRECONDITION",
                                        "model_id": model_id,
                                        "raw_error": sanitized_error,
                                    },
                                )
                            if "api key not valid" in lower_err or "api_key_invalid" in lower_err:
                                raise UpstreamInferenceError(
                                    code=ErrorCode.MODEL_UNAVAILABLE,
                                    message="Gemini authentication failed (API key is invalid). Verify GEMINI_API_KEY.",
                                    stage="multimodal_inference_dispatch",
                                    status_code=503,
                                    retryable=False,
                                    details={"http_status": 400, "provider_status": err_status, "raw_error": sanitized_error},
                                )
                            safe_detail = sanitize_secret_text(err_msg) if err_msg else sanitized_error
                            raise UpstreamInferenceError(
                                code=ErrorCode.PROCESSING_FAILED,
                                message=f"Multimodal inference failed with provider error (400): {safe_detail[:200]}",
                                stage="multimodal_inference_dispatch",
                                status_code=502,
                                retryable=False,
                                details={"http_status": 400, "provider_status": err_status, "raw_error": sanitized_error},
                            )

                        if response.status_code in (401, 403):
                            raise UpstreamInferenceError(
                                code=ErrorCode.MODEL_UNAVAILABLE,
                                message=f"Gemini authentication failed ({response.status_code}). Verify GEMINI_API_KEY.",
                                stage="multimodal_inference_dispatch",
                                status_code=503,
                                retryable=True,
                                details={"http_status": response.status_code, "raw_error": sanitized_error},
                            )
                        if response.status_code == 404:
                            raise UpstreamInferenceError(
                                code=ErrorCode.MODEL_UNAVAILABLE,
                                message=f"Gemini model '{model_id}' was not found or is unsupported.",
                                stage="multimodal_inference_dispatch",
                                status_code=503,
                                retryable=False,
                                details={"http_status": response.status_code, "model_id": model_id, "raw_error": sanitized_error},
                            )
                        if response.status_code == 429:
                            raise UpstreamInferenceError(
                                code=ErrorCode.MODEL_UNAVAILABLE,
                                message=f"Gemini API rate limit or quota exceeded for model '{model_id}'. The model is temporarily unavailable; please check your Google AI Studio plan quota or retry in a few moments.",
                                stage="multimodal_inference_dispatch",
                                status_code=503,
                                retryable=True,
                                details={"http_status": 429, "model_id": model_id, "raw_error": sanitized_error},
                            )
                        if response.status_code in (502, 503, 504):
                            raise UpstreamInferenceError(
                                code=ErrorCode.MODEL_UNAVAILABLE,
                                message=f"Google Gemini service is temporarily unavailable or experiencing high demand ({response.status_code}). The document has been kept in memory; please retry in a few moments.",
                                stage="multimodal_inference_dispatch",
                                status_code=response.status_code if response.status_code in (502, 504) else 503,
                                retryable=True,
                                details={"http_status": response.status_code, "model_id": model_id, "raw_error": sanitized_error},
                            )
                        raise UpstreamInferenceError(
                            code=ErrorCode.PROCESSING_FAILED,
                            message=f"Multimodal inference failed with provider error ({response.status_code}).",
                            stage="multimodal_inference_dispatch",
                            status_code=502,
                            retryable=True,
                            details={"http_status": response.status_code, "raw_error": sanitized_error},
                        )

                    data = response.json()
                    prompt_feedback = data.get("promptFeedback", {})
                    if prompt_feedback.get("blockReason"):
                        raise PipelineProcessingError(
                            code=ErrorCode.PROCESSING_FAILED,
                            message=f"Multimodal vision model blocked request: {prompt_feedback.get('blockReason')}",
                            stage="multimodal_extraction_decoding",
                            status_code=422,
                            retryable=False,
                            details={"block_reason": prompt_feedback.get("blockReason")},
                        )

                    candidates = data.get("candidates", [])
                    if not candidates:
                        raise UpstreamInferenceError(
                            code=ErrorCode.PROCESSING_FAILED,
                            message="Multimodal vision model returned no extraction candidates.",
                            stage="multimodal_extraction_decoding",
                            status_code=502,
                            retryable=True,
                        )

                    parts = candidates[0].get("content", {}).get("parts", [])
                    text_part = next(
                        (p.get("text") for p in parts if isinstance(p, dict) and "text" in p and not p.get("thought")),
                        next((p.get("text") for p in parts if isinstance(p, dict) and "text" in p), None),
                    )
                    if not text_part:
                        raise UpstreamInferenceError(
                            code=ErrorCode.PROCESSING_FAILED,
                            message="Multimodal vision model returned empty candidate content.",
                            stage="multimodal_extraction_decoding",
                            status_code=502,
                            retryable=True,
                        )

                    return text_part

            except httpx.TimeoutException as exc:
                raise UpstreamInferenceError(
                    code=ErrorCode.MODEL_UNAVAILABLE,
                    message=f"Multimodal vision model request timed out after {timeout_sec}s.",
                    stage="multimodal_inference_dispatch",
                    status_code=504,
                    retryable=True,
                    details={"timeout_seconds": timeout_sec},
                ) from exc
            except httpx.RequestError as exc:
                if attempt < max_attempts:
                    import asyncio
                    await asyncio.sleep(2.0)
                    continue
                raise UpstreamInferenceError(
                    code=ErrorCode.MODEL_UNAVAILABLE,
                    message=f"Multimodal network request failed: {sanitize_secret_text(str(exc))}",
                    stage="multimodal_inference_dispatch",
                    status_code=503,
                    retryable=True,
                ) from exc


class MockMultimodalModelAdapter(IMultimodalModelAdapter):
    """
    Deterministic test adapter implementing all 14 required Phase 6 evaluation scenarios.
    Ensures complete, reproducible test execution in offline and CI environments.
    """

    def __init__(self, default_scenario: str = "single_medicine_confident"):
        self.default_scenario = default_scenario

    def is_available(self) -> bool:
        return True

    async def extract(
        self,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
        config: Optional[MultimodalConfig] = None,
        scenario: Optional[str] = None,
    ) -> str:
        # Production environment security gate: forbid mock adapter execution in production
        env_str = (os.environ.get("ENV") or os.environ.get("ENVIRONMENT") or "").lower().strip()
        if env_str == "production":
            raise PipelineProcessingError(
                code=ErrorCode.PROCESSING_FAILED,
                message="Security / Safety Violation: MockMultimodalModelAdapter is strictly forbidden from executing in production environment (ENV=production).",
                stage="multimodal_security_gate",
                status_code=500,
                retryable=False,
            )

        active_scenario = (scenario or self.default_scenario).lower().strip()

        # Case 11: Model Unavailable
        if active_scenario in ("model_unavailable", "service_unavailable", "offline"):
            raise PipelineProcessingError(
                code=ErrorCode.MODEL_UNAVAILABLE,
                message="Prescription multimodal vision service is currently unavailable.",
                stage="multimodal_inference_dispatch",
                status_code=503,
                retryable=True,
                details={"provider": "mock", "scenario": active_scenario},
            )

        # Case 12: Processing Failure (corrupt non-JSON text)
        if active_scenario in ("processing_failure", "corrupt_output", "malformed_json"):
            return "<<CORRUPTED RAW OUTPUT - NON JSON STREAM>>"

        # Case 13: Invalid Image
        if active_scenario in ("invalid_image", "unreadable_image"):
            raise PipelineProcessingError(
                code=ErrorCode.PROCESSING_FAILED,
                message="Corrupted or unreadable image stream provided to multimodal adapter.",
                stage="multimodal_input_validation",
                status_code=400,
                retryable=False,
                details={"scenario": active_scenario},
            )

        # Case 14: Blank Page or Empty Canvas
        if active_scenario in ("empty_extraction", "blank_page", "blank_white_page", "empty_result"):
            return json.dumps({
                "is_prescription": False,
                "document_type": "blank_page",
                "rejection_reason": "The uploaded image is blank and contains no discernible medical prescription or ink strokes.",
                "document_type_confidence": 0.99,
                "medicines": [],
                "requires_human_review": True,
                "visual_observations": "Blank paper or no legible handwritten medication text observed.",
            })

        # Rejection Scenario: Landscape / Scenic Photograph
        if active_scenario in ("landscape", "unrelated_image", "nature", "scenery"):
            return json.dumps({
                "is_prescription": False,
                "document_type": "unrelated_image",
                "rejection_reason": "The uploaded image appears to be a landscape photograph and does not contain a medical prescription.",
                "document_type_confidence": 0.98,
                "medicines": [],
                "requires_human_review": True,
                "visual_observations": "Visual scene contains outdoor natural landscape features with zero clinical or prescription evidence.",
            })

        # Rejection Scenario: Selfie or Portrait
        if active_scenario in ("selfie", "portrait", "person"):
            return json.dumps({
                "is_prescription": False,
                "document_type": "unrelated_image",
                "rejection_reason": "The uploaded image appears to be a personal selfie or portrait photograph and does not contain a medical prescription.",
                "document_type_confidence": 0.98,
                "medicines": [],
                "requires_human_review": True,
                "visual_observations": "Human portrait photograph detected without clinical document structure or prescription pad.",
            })

        # Rejection Scenario: Food or Animal
        if active_scenario in ("food", "animal", "pet", "food_animal", "meal"):
            return json.dumps({
                "is_prescription": False,
                "document_type": "unrelated_image",
                "rejection_reason": "The uploaded image appears to be a photograph of food or animals and does not contain a medical prescription.",
                "document_type_confidence": 0.97,
                "medicines": [],
                "requires_human_review": True,
                "visual_observations": "Non-document subject matter (food/animal) with zero prescription pad evidence.",
            })

        # Rejection Scenario: Shopping or Payment Receipt
        if active_scenario in ("receipt", "shopping_receipt", "payment_receipt", "bill", "invoice"):
            return json.dumps({
                "is_prescription": False,
                "document_type": "receipt",
                "rejection_reason": "The uploaded image appears to be a commercial or retail shopping/payment receipt, not a clinical prescription.",
                "document_type_confidence": 0.96,
                "medicines": [],
                "requires_human_review": True,
                "visual_observations": "Point-of-sale thermal receipt layout detected. No medical prescriber credentials or clinical posology present.",
            })

        # Rejection Scenario: Medicine packaging without prescription
        if active_scenario in ("packaging_only", "medicine_packaging", "medication_box", "pill_bottle"):
            return json.dumps({
                "is_prescription": False,
                "document_type": "packaging_only",
                "rejection_reason": "The uploaded image shows commercial medicine packaging or a medication box, but does not contain an individualized doctor prescription.",
                "document_type_confidence": 0.95,
                "medicines": [],
                "requires_human_review": True,
                "visual_observations": "Commercial pharmaceutical product packaging observed without an individualized doctor order.",
            })

        # Rejection Scenario: Printed medical literature or textbook
        if active_scenario in ("medical_literature", "printed_literature", "textbook", "journal"):
            return json.dumps({
                "is_prescription": False,
                "document_type": "medical_literature",
                "rejection_reason": "The uploaded image contains printed medical literature or reference text, not an authorized patient prescription order.",
                "document_type_confidence": 0.94,
                "medicines": [],
                "requires_human_review": True,
                "visual_observations": "Academic textbook or journal typography detected. No individual patient posology order present.",
            })

        # Case 1: Single medicine — all fields confident
        if active_scenario in ("single_medicine_confident", "confident", "sample_confident"):
            return json.dumps({
                "is_prescription": True,
                "document_type": "prescription",
                "rejection_reason": None,
                "document_type_confidence": 0.98,
                "medicines": [
                    {
                        "medicine_name": {
                            "value": "Amoxicillin",
                            "status": "confident",
                            "candidates": ["Amoxicillin"],
                            "explanation": "Clear pen stroke in cursive script",
                            "bounding_box": {"x": 12.5, "y": 34.0, "width": 45.0, "height": 8.5},
                        },
                        "dosage": {
                            "value": "500 mg",
                            "status": "confident",
                            "candidates": ["500 mg"],
                            "explanation": "Legible numeral and unit",
                            "bounding_box": {"x": 58.0, "y": 34.0, "width": 18.0, "height": 8.0},
                        },
                        "frequency": {
                            "value": "1-0-1",
                            "status": "confident",
                            "candidates": ["1-0-1"],
                            "explanation": "Distinct dash-delimited schedule notation",
                            "bounding_box": {"x": 77.0, "y": 34.0, "width": 12.0, "height": 7.5},
                        },
                        "duration": {
                            "value": "5 days",
                            "status": "confident",
                            "candidates": ["5 days"],
                            "explanation": "Legible duration string",
                            "bounding_box": {"x": 12.5, "y": 43.0, "width": 20.0, "height": 6.5},
                        },
                        "abbreviations": ["BD", "PC"],
                        "status": "confident",
                        "overall_confidence": 0.96,
                    }
                ],
                "requires_human_review": False,
                "visual_observations": "Prescription pad legible with minimal degradation.",
            })

        # Case 2: Multiple medicines
        if active_scenario in ("multiple_medicines", "multi_med"):
            return json.dumps({
                "medicines": [
                    {
                        "medicine_name": {
                            "value": "Paracetamol",
                            "status": "confident",
                            "candidates": ["Paracetamol"],
                            "explanation": "First line medication item",
                            "bounding_box": {"x": 10.0, "y": 25.0, "width": 40.0, "height": 8.0},
                        },
                        "dosage": {
                            "value": "650 mg",
                            "status": "confident",
                            "candidates": ["650 mg"],
                            "explanation": "Clear dosage",
                            "bounding_box": {"x": 52.0, "y": 25.0, "width": 18.0, "height": 8.0},
                        },
                        "frequency": {
                            "value": "1-1-1",
                            "status": "confident",
                            "candidates": ["1-1-1", "TDS"],
                            "explanation": "Three times daily notation",
                            "bounding_box": {"x": 72.0, "y": 25.0, "width": 15.0, "height": 8.0},
                        },
                        "duration": {
                            "value": "3 days",
                            "status": "confident",
                            "candidates": ["3 days"],
                            "explanation": "Duration stated clearly",
                            "bounding_box": {"x": 10.0, "y": 34.0, "width": 20.0, "height": 6.0},
                        },
                        "abbreviations": ["TDS"],
                        "status": "confident",
                        "overall_confidence": 0.94,
                    },
                    {
                        "medicine_name": {
                            "value": "Cetirizine",
                            "status": "confident",
                            "candidates": ["Cetirizine"],
                            "explanation": "Second line medication item",
                            "bounding_box": {"x": 10.0, "y": 45.0, "width": 38.0, "height": 8.0},
                        },
                        "dosage": {
                            "value": "10 mg",
                            "status": "confident",
                            "candidates": ["10 mg"],
                            "explanation": "Clear dosage strength",
                            "bounding_box": {"x": 50.0, "y": 45.0, "width": 16.0, "height": 8.0},
                        },
                        "frequency": {
                            "value": "0-0-1",
                            "status": "confident",
                            "candidates": ["0-0-1", "HS"],
                            "explanation": "Bedtime frequency notation",
                            "bounding_box": {"x": 68.0, "y": 45.0, "width": 15.0, "height": 8.0},
                        },
                        "duration": {
                            "value": "5 days",
                            "status": "confident",
                            "candidates": ["5 days"],
                            "explanation": "Duration stated clearly",
                            "bounding_box": {"x": 10.0, "y": 54.0, "width": 20.0, "height": 6.0},
                        },
                        "abbreviations": ["HS"],
                        "status": "confident",
                        "overall_confidence": 0.92,
                    }
                ],
                "requires_human_review": False,
                "visual_observations": "Two distinct prescribed medication entries recognized.",
            })

        # Case 3: Missing dosage
        if active_scenario in ("missing_dosage", "no_dosage"):
            return json.dumps({
                "medicines": [
                    {
                        "medicine_name": {
                            "value": "Azithromycin",
                            "status": "confident",
                            "candidates": ["Azithromycin"],
                            "explanation": "Legible drug name",
                            "bounding_box": {"x": 15.0, "y": 30.0, "width": 42.0, "height": 8.0},
                        },
                        "dosage": {
                            "value": None,
                            "status": "uncertain",
                            "presence": "absent",
                            "extraction_state": "missing",
                            "candidates": [],
                            "explanation": "Field is not present in the prescription or cannot be located",
                            "uncertainty_reason": None,
                            "verification_instruction": "Confirm strength (250mg or 500mg) with prescriber",
                            "bounding_box": None,
                        },
                        "frequency": {
                            "value": "1-0-0",
                            "status": "confident",
                            "candidates": ["1-0-0", "OD"],
                            "bounding_box": {"x": 60.0, "y": 30.0, "width": 15.0, "height": 8.0},
                        },
                        "duration": {
                            "value": "3 days",
                            "status": "confident",
                            "candidates": ["3 days"],
                            "bounding_box": {"x": 15.0, "y": 40.0, "width": 20.0, "height": 6.0},
                        },
                        "abbreviations": ["OD"],
                        "status": "uncertain",
                        "overall_confidence": 0.70,
                    }
                ],
                "requires_human_review": True,
                "visual_observations": "Prescription contains Azithromycin without explicit dosage strength.",
            })

        # Scenario: Blurry Prescription
        if active_scenario in ("blurry_prescription", "blurry", "severe_blur"):
            return json.dumps({
                "is_prescription": True,
                "document_type": "prescription",
                "rejection_reason": None,
                "document_type_confidence": 0.85,
                "medicines": [
                    {
                        "medicine_name": {
                            "value": "Amoxcillin",
                            "status": "uncertain",
                            "candidates": ["Amoxcillin", "Amoxicillin"],
                            "explanation": "Severe optical blur obscures letter strokes",
                            "uncertainty_reason": "High optical defocus blur across medicine header",
                            "verification_instruction": "Request a sharper, clearer photograph of the prescription pad",
                            "bounding_box": {"x": 10.0, "y": 30.0, "width": 40.0, "height": 8.0},
                        },
                        "dosage": {
                            "value": None,
                            "status": "uncertain",
                            "presence": "absent",
                            "extraction_state": "missing",
                            "candidates": [],
                            "explanation": "Dosage illegible due to blur",
                            "uncertainty_reason": "Severe blur prevents numeral identification",
                        },
                        "frequency": {
                            "value": "1-0-1",
                            "status": "uncertain",
                            "candidates": ["1-0-1"],
                            "explanation": "Blurry schedule strokes",
                        },
                        "duration": {
                            "value": None,
                            "status": "uncertain",
                            "presence": "absent",
                            "extraction_state": "missing",
                            "candidates": [],
                        },
                        "status": "uncertain",
                        "overall_confidence": 0.55,
                    }
                ],
                "requires_human_review": True,
                "visual_observations": "Prescription exhibits severe optical defocus blur. Request clearer capture.",
            })

        # Scenario: Partially Cropped Prescription
        if active_scenario in ("partially_cropped", "cropped", "cropped_prescription"):
            return json.dumps({
                "is_prescription": True,
                "document_type": "prescription",
                "rejection_reason": None,
                "document_type_confidence": 0.90,
                "medicines": [
                    {
                        "medicine_name": {
                            "value": "Amoxicillin",
                            "status": "confident",
                            "candidates": ["Amoxicillin"],
                            "explanation": "Medicine name is intact inside visible crop area",
                            "bounding_box": {"x": 12.0, "y": 30.0, "width": 40.0, "height": 8.0},
                        },
                        "dosage": {
                            "value": "500 mg",
                            "status": "confident",
                            "candidates": ["500 mg"],
                            "bounding_box": {"x": 55.0, "y": 30.0, "width": 18.0, "height": 8.0},
                        },
                        "frequency": {
                            "value": None,
                            "status": "uncertain",
                            "presence": "absent",
                            "extraction_state": "missing",
                            "candidates": [],
                            "explanation": "Frequency field cropped out at paper boundary",
                            "uncertainty_reason": "Bottom and right margin crop truncates posology instructions",
                            "verification_instruction": "Re-photograph the full prescription pad including right and bottom margins",
                        },
                        "duration": {
                            "value": None,
                            "status": "uncertain",
                            "presence": "absent",
                            "extraction_state": "missing",
                            "candidates": [],
                            "explanation": "Duration field cropped out at paper boundary",
                            "uncertainty_reason": "Prescription paper is partially cropped",
                            "verification_instruction": "Confirm course duration with prescribing practitioner",
                        },
                        "status": "uncertain",
                        "overall_confidence": 0.65,
                    }
                ],
                "requires_human_review": True,
                "visual_observations": "Document edges are partially cropped, cutting off frequency and duration instructions.",
            })

        # Case 4: Uncertain medicine name
        if active_scenario in ("uncertain", "uncertain_medicine_name", "uncertain_name", "ambiguous_name", "handwritten_uncertain_medicine"):
            return json.dumps({
                "is_prescription": True,
                "document_type": "prescription",
                "rejection_reason": None,
                "medicines": [
                    {
                        "medicine_name": {
                            "value": "Amoxcillin",
                            "status": "uncertain",
                            "candidates": ["Amoxcillin", "Ampicillin"],
                            "explanation": "Cursive terminal loop is partially collapsed",
                            "uncertainty_reason": "Ambiguous cursive stroke between -ox- and -pi- ligatures",
                            "verification_instruction": "Inspect physical prescription to verify whether Amoxicillin or Ampicillin was prescribed",
                            "bounding_box": {"x": 14.0, "y": 28.0, "width": 40.0, "height": 9.0},
                        },
                        "dosage": {
                            "value": "500 mg",
                            "status": "confident",
                            "candidates": ["500 mg"],
                            "bounding_box": {"x": 56.0, "y": 28.0, "width": 18.0, "height": 8.0},
                        },
                        "frequency": {
                            "value": "1-0-1",
                            "status": "confident",
                            "candidates": ["1-0-1"],
                            "bounding_box": {"x": 76.0, "y": 28.0, "width": 14.0, "height": 8.0},
                        },
                        "duration": {
                            "value": "5 days",
                            "status": "confident",
                            "candidates": ["5 days"],
                            "bounding_box": {"x": 14.0, "y": 38.0, "width": 20.0, "height": 6.0},
                        },
                        "abbreviations": ["BD"],
                        "status": "uncertain",
                        "overall_confidence": 0.65,
                    }
                ],
                "requires_human_review": True,
                "visual_observations": "Primary medication brand name exhibits severe cursive ambiguity.",
            })

        # Case 5: Uncertain dosage
        if active_scenario in ("uncertain_dosage", "ambiguous_dosage"):
            return json.dumps({
                "medicines": [
                    {
                        "medicine_name": {
                            "value": "Metformin",
                            "status": "confident",
                            "candidates": ["Metformin"],
                            "bounding_box": {"x": 12.0, "y": 32.0, "width": 38.0, "height": 8.0},
                        },
                        "dosage": {
                            "value": "500 mg",
                            "status": "uncertain",
                            "candidates": ["500 mg", "850 mg"],
                            "explanation": "First digit ink loop resembles both '5' and '8'",
                            "uncertainty_reason": "Ambiguous digit stroke in dosage strength",
                            "verification_instruction": "Confirm patient renal profile and intended Metformin dose",
                            "bounding_box": {"x": 52.0, "y": 32.0, "width": 20.0, "height": 8.0},
                        },
                        "frequency": {
                            "value": "1-0-1",
                            "status": "confident",
                            "candidates": ["1-0-1"],
                            "bounding_box": {"x": 74.0, "y": 32.0, "width": 14.0, "height": 8.0},
                        },
                        "duration": {
                            "value": "1 month",
                            "status": "confident",
                            "candidates": ["1 month"],
                            "bounding_box": {"x": 12.0, "y": 42.0, "width": 22.0, "height": 6.0},
                        },
                        "abbreviations": ["BD", "PC"],
                        "status": "uncertain",
                        "overall_confidence": 0.68,
                    }
                ],
                "requires_human_review": True,
                "visual_observations": "Dosage number has ambiguous stroke.",
            })

        # Case 6: Uncertain frequency
        if active_scenario in ("uncertain_frequency", "ambiguous_frequency"):
            return json.dumps({
                "medicines": [
                    {
                        "medicine_name": {
                            "value": "Pantoprazole",
                            "status": "confident",
                            "candidates": ["Pantoprazole"],
                            "bounding_box": {"x": 10.0, "y": 30.0, "width": 42.0, "height": 8.0},
                        },
                        "dosage": {
                            "value": "40 mg",
                            "status": "confident",
                            "candidates": ["40 mg"],
                            "bounding_box": {"x": 54.0, "y": 30.0, "width": 16.0, "height": 8.0},
                        },
                        "frequency": {
                            "value": "1-0-0",
                            "status": "uncertain",
                            "candidates": ["1-0-0", "1-0-1"],
                            "explanation": "Smudged stroke after first numeral",
                            "uncertainty_reason": "Smudge obscures evening slot",
                            "verification_instruction": "Verify once daily vs twice daily administration",
                            "bounding_box": {"x": 72.0, "y": 30.0, "width": 18.0, "height": 8.0},
                        },
                        "duration": {
                            "value": "14 days",
                            "status": "confident",
                            "candidates": ["14 days"],
                            "bounding_box": {"x": 10.0, "y": 40.0, "width": 22.0, "height": 6.0},
                        },
                        "abbreviations": ["OD", "AC"],
                        "status": "uncertain",
                        "overall_confidence": 0.72,
                    }
                ],
                "requires_human_review": True,
                "visual_observations": "Frequency entry exhibits optical smudge.",
            })

        # Case 7: Uncertain duration
        if active_scenario in ("uncertain_duration", "ambiguous_duration"):
            return json.dumps({
                "medicines": [
                    {
                        "medicine_name": {
                            "value": "Augmentin",
                            "status": "confident",
                            "candidates": ["Augmentin"],
                            "bounding_box": {"x": 15.0, "y": 28.0, "width": 38.0, "height": 8.0},
                        },
                        "dosage": {
                            "value": "625 mg",
                            "status": "confident",
                            "candidates": ["625 mg"],
                            "bounding_box": {"x": 55.0, "y": 28.0, "width": 18.0, "height": 8.0},
                        },
                        "frequency": {
                            "value": "1-0-1",
                            "status": "confident",
                            "candidates": ["1-0-1"],
                            "bounding_box": {"x": 75.0, "y": 28.0, "width": 14.0, "height": 8.0},
                        },
                        "duration": {
                            "value": "5 days",
                            "status": "uncertain",
                            "candidates": ["5 days", "7 days"],
                            "explanation": "Numeral top stroke is faint",
                            "uncertainty_reason": "Faint top stroke resembles both 5 and 7",
                            "verification_instruction": "Verify prescribed course length",
                            "bounding_box": {"x": 15.0, "y": 38.0, "width": 20.0, "height": 6.0},
                        },
                        "abbreviations": ["BD", "PC"],
                        "status": "uncertain",
                        "overall_confidence": 0.74,
                    }
                ],
                "requires_human_review": True,
                "visual_observations": "Course duration numeral has faint ink stroke.",
            })

        # Case 8: Abbreviations present
        if active_scenario in ("abbreviations_present", "abbreviations"):
            return json.dumps({
                "medicines": [
                    {
                        "medicine_name": {
                            "value": "Ciprofloxacin",
                            "status": "confident",
                            "candidates": ["Ciprofloxacin"],
                            "bounding_box": {"x": 12.0, "y": 30.0, "width": 42.0, "height": 8.0},
                        },
                        "dosage": {
                            "value": "500 mg",
                            "status": "confident",
                            "candidates": ["500 mg"],
                            "bounding_box": {"x": 56.0, "y": 30.0, "width": 18.0, "height": 8.0},
                        },
                        "frequency": {
                            "value": "1-0-1",
                            "status": "confident",
                            "candidates": ["1-0-1"],
                            "bounding_box": {"x": 76.0, "y": 30.0, "width": 14.0, "height": 8.0},
                        },
                        "duration": {
                            "value": "5 days",
                            "status": "confident",
                            "candidates": ["5 days"],
                            "bounding_box": {"x": 12.0, "y": 40.0, "width": 20.0, "height": 6.0},
                        },
                        "abbreviations": ["BD", "AC", "PC", "SOS"],
                        "status": "confident",
                        "overall_confidence": 0.95,
                    }
                ],
                "requires_human_review": False,
                "visual_observations": "Prescription contains multiple Latin posology abbreviations.",
            })

        # Case 9: Multiple uncertain fields
        if active_scenario in ("multiple_uncertain_fields", "multiple_uncertain"):
            return json.dumps({
                "medicines": [
                    {
                        "medicine_name": {
                            "value": "Cefixime",
                            "status": "uncertain",
                            "candidates": ["Cefixime", "Cefuroxime"],
                            "explanation": "Severe handwriting degradation",
                            "uncertainty_reason": "Collapsed vowels and ligature",
                            "verification_instruction": "Pharmacist must contact prescriber for clarification",
                            "bounding_box": {"x": 10.0, "y": 25.0, "width": 40.0, "height": 9.0},
                        },
                        "dosage": {
                            "value": "200 mg",
                            "status": "uncertain",
                            "candidates": ["200 mg", "400 mg"],
                            "explanation": "First digit smudged",
                            "uncertainty_reason": "Smudge across numeral",
                            "verification_instruction": "Confirm dosage strength",
                            "bounding_box": {"x": 52.0, "y": 25.0, "width": 18.0, "height": 8.0},
                        },
                        "frequency": {
                            "value": "1-0-1",
                            "status": "uncertain",
                            "candidates": ["1-0-1", "1-0-0"],
                            "explanation": "Indistinct final numeral",
                            "uncertainty_reason": "Faint stroke",
                            "verification_instruction": "Verify daily frequency",
                            "bounding_box": {"x": 72.0, "y": 25.0, "width": 16.0, "height": 8.0},
                        },
                        "duration": {
                            "value": "5 days",
                            "status": "confident",
                            "candidates": ["5 days"],
                            "bounding_box": {"x": 10.0, "y": 36.0, "width": 20.0, "height": 6.0},
                        },
                        "abbreviations": ["BD"],
                        "status": "uncertain",
                        "overall_confidence": 0.45,
                    }
                ],
                "requires_human_review": True,
                "visual_observations": "Multiple posology fields are visually ambiguous.",
            })

        # Case 10: Human-review-required case
        if active_scenario in ("human_review_required", "review_required", "flagged"):
            return json.dumps({
                "medicines": [
                    {
                        "medicine_name": {
                            "value": "Atorvastatin",
                            "status": "confident",
                            "candidates": ["Atorvastatin"],
                            "bounding_box": {"x": 14.0, "y": 30.0, "width": 40.0, "height": 8.0},
                        },
                        "dosage": {
                            "value": "80 mg",
                            "status": "flagged",
                            "candidates": ["80 mg", "10 mg"],
                            "explanation": "High potency statin dose with ambiguous first digit",
                            "uncertainty_reason": "Significant clinical risk if 10mg was intended instead of 80mg",
                            "verification_instruction": "Mandatory pharmacist verification before dispensing",
                            "bounding_box": {"x": 56.0, "y": 30.0, "width": 18.0, "height": 8.0},
                        },
                        "frequency": {
                            "value": "0-0-1",
                            "status": "confident",
                            "candidates": ["0-0-1", "HS"],
                            "bounding_box": {"x": 76.0, "y": 30.0, "width": 14.0, "height": 8.0},
                        },
                        "duration": {
                            "value": "30 days",
                            "status": "confident",
                            "candidates": ["30 days"],
                            "bounding_box": {"x": 14.0, "y": 40.0, "width": 22.0, "height": 6.0},
                        },
                        "abbreviations": ["HS"],
                        "status": "flagged",
                        "overall_confidence": 0.50,
                    }
                ],
                "requires_human_review": True,
                "visual_observations": "High-risk dosage discrepancy requires human clinical confirmation.",
            })

        # Default fallback: single medicine confident
        return json.dumps({
            "medicines": [
                {
                    "medicine_name": {
                        "value": "Amoxicillin",
                        "status": "confident",
                        "candidates": ["Amoxicillin"],
                        "bounding_box": {"x": 12.5, "y": 34.0, "width": 45.0, "height": 8.5},
                    },
                    "dosage": {
                        "value": "500 mg",
                        "status": "confident",
                        "candidates": ["500 mg"],
                        "bounding_box": {"x": 58.0, "y": 34.0, "width": 18.0, "height": 8.0},
                    },
                    "frequency": {
                        "value": "1-0-1",
                        "status": "confident",
                        "candidates": ["1-0-1"],
                        "bounding_box": {"x": 77.0, "y": 34.0, "width": 12.0, "height": 7.5},
                    },
                    "duration": {
                        "value": "5 days",
                        "status": "confident",
                        "candidates": ["5 days"],
                        "bounding_box": {"x": 12.5, "y": 43.0, "width": 20.0, "height": 6.5},
                    },
                    "abbreviations": ["BD", "PC"],
                    "status": "confident",
                    "overall_confidence": 0.95,
                }
            ],
            "requires_human_review": False,
            "visual_observations": "Deterministic mock extraction executed.",
        })
