"""Bind a catalog entry to a LangChain chat model with SDK retries disabled."""

from __future__ import annotations

import math
from typing import Any

from app.core.domain.manual_model_catalog import ManualModelEntry


def build_chat_model(entry: ManualModelEntry, *, timeout_s: float, vertex_project_id: str | None) -> Any:
    if entry.provider == "bedrock":
        import boto3
        from botocore.config import Config
        from langchain_aws import ChatBedrockConverse

        config = Config(
            connect_timeout=timeout_s,
            read_timeout=timeout_s,
            retries={"total_max_attempts": 1, "mode": "standard"},
        )
        # A session per call: calls run on worker threads and the default
        # session is not safe for concurrent client creation.
        session = boto3.session.Session()
        clients = {
            key: session.client(service, region_name=entry.location, config=config)
            for key, service in (("client", "bedrock-runtime"), ("bedrock_client", "bedrock"))
        }
        return ChatBedrockConverse(
            model=entry.model,
            region_name=entry.location,
            max_tokens=entry.max_output_tokens,
            **clients,
        )
    if entry.provider == "vertex":
        from langchain_google_genai import ChatGoogleGenerativeAI

        return ChatGoogleGenerativeAI(
            model=entry.model,
            vertexai=True,
            project=vertex_project_id,
            location=entry.location,
            max_output_tokens=entry.max_output_tokens,
            timeout=math.ceil(timeout_s),
            # 1 means a single attempt; 0 would restore the SDK default.
            max_retries=1,
        )
    raise ValueError("unsupported agent model provider")
