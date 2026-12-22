"""Vidai Mock draft provider fixtures for generation-run recovery scenarios."""

import json
import typing as typ

if typ.TYPE_CHECKING:
    from pathlib import Path

_VALID_DRAFT = json.dumps({
    "title": "A deterministic recovery draft",
    "turns": [
        {"speaker": "host", "text": "Welcome to the recovery draft."},
        {"speaker": "guest", "text": "The provider answered deterministically."},
    ],
})


def write_provider_config(provider_dir: Path) -> None:
    """Write the draft provider configuration for recovery scenarios."""
    provider_file = provider_dir / "draft.yaml"
    provider_file.write_text(
        "\n".join((
            'name: "recovery-draft"',
            'matcher: "/v1/chat/completions"',
            "request_mapping:",
            '  model: "{{ json.model }}"',
            'response_template: "recovery/response.json.j2"',
        ))
        + "\n",
        encoding="utf-8",
    )


def write_response_template(template_dir: Path) -> None:
    """Write the valid draft response template with deterministic usage."""
    valid_content = json.dumps(_VALID_DRAFT)
    template_file = template_dir / "response.json.j2"
    template_file.write_text(
        f"""{{
  "id": "chatcmpl-{{{{ uuid() }}}}",
  "created": {{{{ timestamp() }}}},
  "object": "chat.completion",
  "model": "{{{{ model }}}}",
  "choices": [{{"index": 0, "message": {{"role": "assistant", "content":
    {valid_content}
  }}, "finish_reason": "stop"}}],
  "usage": {{"prompt_tokens": 20, "completion_tokens": 12, "total_tokens": 32}}
}}
""",
        encoding="utf-8",
    )
