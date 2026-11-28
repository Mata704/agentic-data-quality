"""OpenAI model selection and credentials."""

import os
import re

from dotenv import load_dotenv

DEFAULT_MODEL = "gpt-6-luna"
SUGGESTED_MODELS = (DEFAULT_MODEL, "gpt-4.1-mini", "gpt-6.2-sol")
# Limits shared by the whole team in one investigation.
REQUEST_TIMEOUT_SECONDS = 60
INVESTIGATION_TIMEOUT_SECONDS = 240
MAX_MODEL_REQUESTS = 40
MAX_TOOL_CALLS = 80


def validate_model_name(name: str) -> str:
    name = name.strip()
    if not name or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", name) or name.startswith("openai:"):
        raise ValueError("Indica um identificador de modelo OpenAI válido, sem o prefixo openai:.")
    return name


def configured_model(name: str = DEFAULT_MODEL) -> str:
    name = validate_model_name(name)
    load_dotenv()
    if not os.getenv("OPENAI_API_KEY"):
        raise ValueError("OPENAI_API_KEY não está configurada. Os agentes não foram iniciados.")
    return f"openai:{name}"
