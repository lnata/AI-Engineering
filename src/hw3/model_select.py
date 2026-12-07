"""Choose the HW3 model. A key selects Gemini tool calling. No key keeps the offline policy."""

from __future__ import annotations

import os

from dotenv import load_dotenv

from src.config import ROOT
from src.hw3.policy import ScriptedReactModel


def gemini_key() -> str:
    load_dotenv(ROOT / ".env")
    return (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()


def select_hw3_model():
    if gemini_key():
        from src.hw3.gemini_model import GeminiToolModel

        return GeminiToolModel()
    return ScriptedReactModel()
