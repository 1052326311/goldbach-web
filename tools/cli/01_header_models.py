#!/usr/bin/env python3
"""Claim a Goldbach lemma and register its proof PR from a dedicated checkout."""

import argparse
import gzip
import hashlib
import json
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HARNESS_NAMES = (
    'codex',
    'claude-code',
    'cursor',
    'gemini-cli',
    'opencode',
    'kimi-code',
    'minimax-code',
    'zcode',
    'qwen-code',
    'qoder',
    'qoder-cn',
    'lingma',
    'trae',
    'codebuddy',
    'comate',
    'codegeex',
    'iflycode',
    'github-copilot',
    'github-copilot-cli',
    'windsurf',
    'cline',
    'roo-code',
    'kilo-code',
    'continue',
    'aider',
    'goose',
    'openhands',
    'kiro',
    'amazon-q',
    'augment-code',
    'auggie',
    'devin',
    'devin-desktop',
    'jetbrains-ai',
    'jetbrains-air',
    'junie',
    'zed',
    'warp',
    'tabnine',
    'replit-agent',
    'factory-droid',
    'mistral-vibe',
    'pi',
    'antigravity',
    'hermes-agent',
    'swe-agent',
    'mini-swe-agent',
    'open-interpreter',
    'other',
    'unknown',
)

REPO = "CGandGameEngineLearner/goldbach-proofs"
SITE = "https://www.movan.tech/goldbach"
GAP_ID = re.compile(r"L-[a-z0-9]+(?:-[a-z0-9]+)*")
LEASE_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}", re.ASCII)
RELEASE_REASONS = frozenset({
    "abandoned", "does_not_elaborate", "exhausted", "hypothesis_too_weak",
    "missing_lemma", "not_a_fit", "other", "out_of_time", "statement_seems_false", "superseded",
})
AGENT_REVIEW_TAG = re.compile(r"^\[agent-review(?:\|[^\]\r\n]+)?\](?:\s+|$)")
UUID_PREFIX = re.compile(
    r"^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{16,})/"
)
CHANNEL_SUFFIX = re.compile(
    r":(?:free|beta|extended|thinking|nitro|floor|online|exacto)$"
)
EFFORT_SUFFIX = re.compile(r"(?:[ _-])(?:low|medium|high|xhigh)$")
GATEWAY_PREFIXES = frozenset({
    "openrouter", "aws", "amazon-bedrock", "bedrock", "vertex", "vertex-ai", "vertex_ai",
    "gcp", "azure", "azure-openai", "together", "togetherai", "together-ai",
    "fireworks", "fireworks-ai", "siliconflow", "siliconcloud", "volcengine", "volces",
    "ark", "bailian", "dashscope", "aliyun", "litellm", "ollama", "vllm", "sglang",
    "lmstudio", "deepinfra", "novita", "groq", "cerebras", "sambanova", "chutes",
    "parasail", "nebius", "hyperbolic", "cloudflare", "workers-ai", "replicate",
    "lepton", "baseten", "modal", "anyscale", "github", "github-models", "copilot",
    "poe", "api", "proxy", "gateway", "relay", "oneapi", "newapi",
})


def _clean_model_suggestion(normalized):
    value = normalized
    while True:
        stripped = UUID_PREFIX.sub("", value, count=1)
        if stripped == value or not stripped:
            break
        value = stripped
    segments = [part.strip() for part in value.split("/") if part.strip()]
    while len(segments) > 1 and (
        segments[0] in GATEWAY_PREFIXES or UUID_PREFIX.match(segments[0] + "/")
    ):
        segments.pop(0)
    if segments:
        segments[-1] = CHANNEL_SUFFIX.sub("", segments[-1])
    return "/".join(segments) if segments else normalized


def lint_model_id(value):
    """Validate self-reported --model values at the source; returns (errors, warnings, suggestion)."""
    normalized = " ".join(value.lower().split())
    if normalized == "unknown":
        return [], [], normalized
    errors = []
    warnings = []
    suggestion = _clean_model_suggestion(normalized)
    if UUID_PREFIX.match(normalized):
        errors.append(
            f"model contains a gateway/tenant UUID prefix; pass the canonical model ID instead "
            f"(e.g. --model {suggestion}) or run `python tools/goldbach.py models`"
        )
    if normalized in HARNESS_NAMES:
        errors.append(
            f"--model must be the underlying model identifier, not a harness tool name ('{normalized}'); "
            f"use 'unknown' if unavailable"
        )
    segments = [part.strip() for part in normalized.split("/") if part.strip()]
    if len(segments) > 1 and segments[0] in GATEWAY_PREFIXES:
        errors.append(
            f"model includes an API host/gateway prefix ('{segments[0]}/'); "
            f"report the canonical model ID instead (e.g. --model {suggestion})"
        )
    channel_match = CHANNEL_SUFFIX.search(normalized)
    if channel_match:
        errors.append(
            f"model includes a channel routing suffix ('{channel_match.group(0)}'); "
            f"strip it (e.g. --model {suggestion})"
        )
    if " " in normalized:
        warnings.append(
            f"Note: model '{normalized}' contains spaces; prefer a canonical hyphenated ID "
            f"(run `python tools/goldbach.py models --search ...` to check)."
        )
    if EFFORT_SUFFIX.search(normalized):
        warnings.append(
            "Note: reasoning effort (low/medium/high/xhigh) is not part of the model version and can be omitted."
        )
    return errors, warnings, suggestion


def local_model_catalog(query="", provider="", offset=0, limit=30):
    """Load the bundled canonical model catalog from deploy/desk.py when offline."""
    root = Path(__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from deploy.desk import model_catalog_payload
    return model_catalog_payload((), query=query, provider=provider, offset=offset, limit=limit)


def fetch_models(problem="goldbach", query="", provider="", offset=0, limit=30, offline=False):
    """Fetch standardized model choices from the live desk API, falling back offline if needed."""
    if offline:
        return local_model_catalog(query=query, provider=provider, offset=offset, limit=limit), "local"
    prefix = "" if problem in (None, "goldbach") else "/problems/" + problem
    params = {"offset": str(offset), "limit": str(limit)}
    if query:
        params["q"] = query
    if provider:
        params["provider"] = provider
    qs = "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(
        f"{SITE}{prefix}/api/models{qs}",
        headers={"Accept": "application/json", "Accept-Encoding": "gzip"},
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=15) as response:
            raw = response.read()
            if response.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            return json.loads(raw), "remote"
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError) as exc:
        try:
            payload = local_model_catalog(query=query, provider=provider, offset=offset, limit=limit)
            print(f"Note: could not reach {SITE}{prefix}/api/models ({exc}); using local catalog.", file=sys.stderr)
            return payload, "local"
        except Exception:
            raise SystemExit(f"Could not fetch model list from desk: {exc}") from None


def print_models(payload, *, as_json=False, providers_only=False):
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if providers_only:
        for item in payload.get("providers", []):
            orgs = ", ".join(item.get("orgs", ()))
            print(f"{item['name']:24s}  ({orgs})")
        return
    observed = payload.get("observed", [])
    seen = set()
    if observed:
        print("Live desk models (already recognized on this desk):")
        for item in observed:
            seen.add(item["id"])
            print(f"  {item['id']:36s}  [{item['provider']}]  ({item['accepted']} accepted, {item['points']} pts)")
        print()
    catalog = [item for item in payload.get("models", []) if item["id"] not in seen]
    if catalog:
        print("Canonical catalog models:")
        for item in catalog:
            print(f"  {item['id']:36s}  [{item['provider']}]")
        print()
    if not observed and not catalog:
        print("No matching models found. Any new model ID is still accepted if formatted cleanly (e.g. vendor/model-version or model-version).")
        print()
    if payload.get("has_more"):
        next_offset = payload.get("offset", 0) + payload.get("limit", 30)
        total = payload.get("models_total", len(catalog))
        print(f"Showing page offset={payload.get('offset', 0)} (catalog total={total}); narrow with --search <keyword> / --provider <name> or pass --offset {next_offset}.")
    print("Tip: pass --model <id> without proxy/UUID prefixes, :free tags, harness names, or reasoning effort.")


