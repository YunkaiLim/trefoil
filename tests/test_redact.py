"""Secrets are replaced before any transcript analysis."""

import json

from trefoil.crystallizer.redact import redact


def fake(prefix: str, length: int) -> str:
    # Built at run time so that no secret-shaped literal sits in the repository.
    return prefix + ("x7Qm2Lp9" * 8)[:length]


def test_known_token_formats_are_replaced():
    samples = {
        "github-token": fake("ghp_", 36),
        "api-key": fake("sk-", 40),
        "aws-key": "AKIA" + "IOSFODNN7EXAMPLE",
        "slack-token": fake("xoxb-", 30),
        "google-key": fake("AIza", 35),
        "jwt": ".".join([fake("eyJ", 20), fake("", 20), fake("", 20)]),
    }
    for kind, secret in samples.items():
        text, count = redact(f"value {secret} end")
        assert secret not in text, kind
        assert f"[REDACTED:{kind}]" in text
        assert count == 1


def test_assignments_flags_bearer_tokens_and_url_passwords_are_replaced():
    text, count = redact(
        "password=hunter2-fixture\n"
        "deploy --token fixture-token-0001 --env staging\n"
        "export API_KEY: fixture-key-0002\n"
        "Authorization: Bearer " + fake("", 32) + "\n"
        "git clone https://fixture-user:fixture-pass@example.invalid/repo.git\n"
    )
    for secret in ("hunter2-fixture", "fixture-token-0001", "fixture-key-0002", fake("", 32), "fixture-pass"):
        assert secret not in text
    assert "--env staging" in text  # what is not a secret stays
    assert count == 5


def test_private_key_blocks_are_replaced_whole():
    block = "-----BEGIN RSA PRIVATE KEY-----\nabc\ndef\n-----END RSA PRIVATE KEY-----"
    text, count = redact(f"before\n{block}\nafter")
    assert text == "before\n[REDACTED:private-key]\nafter"
    assert count == 1


def test_a_redacted_json_line_is_still_json():
    line = json.dumps({"input": {"command": 'curl -H "Authorization: Bearer ' + fake("", 30) + '" --password "s3cret-fixture" https://example.invalid'}})
    text, count = redact(line)
    assert count == 2
    command = json.loads(text)["input"]["command"]
    assert "s3cret-fixture" not in command and fake("", 30) not in command


def test_ordinary_text_is_left_alone():
    text = "git commit -m 'Add token counting to the report' && pytest tests/test_tokens.py"
    assert redact(text) == (text, 0)


def test_token_counts_in_usage_records_stay_valid_json():
    line = json.dumps({"message": {"usage": {"input_tokens": 12345, "output_tokens": 678.5, "token_cache": True, "secret_count": None}}})
    text, count = redact(line)
    assert count == 0
    assert json.loads(text) == json.loads(line)
