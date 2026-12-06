"""G-sec: positive/negative corpus for the table-driven egress redaction in `concile/redaction.py`.

Every fake credential is assembled at runtime from a seeded RNG and split literals, so this file never
contains a realistic-looking secret (and the repository's secret-scanning pre-commit hook stays quiet).
Positive cases assert that no 8-character window of the secret payload survives redaction; negative
cases assert byte-identical output.
"""

from __future__ import annotations

import random
import re
import string
import sys
import time
from pathlib import Path
from typing import List, Tuple

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from concile import redaction
from concile.redaction import (
    SECRET_RULES,
    VENDOR_TOKEN_SHAPES,
    clear_redaction_cache,
    redact_text,
)

ALNUM = string.ascii_letters + string.digits
UPPER_DIGITS = string.ascii_uppercase + string.digits
HEX = "0123456789abcdef"
B64 = ALNUM + "+/"
URLSAFE = ALNUM + "-_"

# Split literals: keep scanner-shaped strings out of the source text.
PK = "PRIVATE" + " KEY"
BEGIN, END = "-----" + "BEGIN ", "-----" + "END "


def fake(seed: str, n: int, alphabet: str = ALNUM) -> str:
    rng = random.Random(seed)
    return "".join(rng.choice(alphabet) for _ in range(n))


def leaks(payload: str, out: str, window: int = 8) -> bool:
    """True when any `window`-sized slice of `payload` is still present in `out`."""
    w = min(window, len(payload))
    return any(payload[i:i + w] in out for i in range(len(payload) - w + 1))


# --------------------------------------------------------------------------- vendor token shapes

def _vendor_tokens() -> List[Tuple[str, str, str]]:
    """(shape name, full token, secret payload) per `VENDOR_TOKEN_SHAPES` entry."""
    body = {
        "openai_anthropic": ("s" + "k-proj-", fake("oa", 40, URLSAFE)),
        "stripe_secret": ("s" + "k_" + "live_", fake("st", 28)),
        "stripe_webhook": ("wh" + "sec_", fake("wh", 32)),
        "github_classic": ("gh" + "p_", fake("gh", 36)),
        "github_fine_grained": ("github" + "_pat_", fake("gp1", 22) + "_" + fake("gp2", 59)),
        "gitlab": ("gl" + "pat-", fake("gl", 20, URLSAFE)),
        "huggingface": ("h" + "f_", fake("hf", 34)),
        "npm": ("np" + "m_", fake("npm", 36)),
        "pypi": ("py" + "pi-", "AgEIcHlwaS5vcmc" + fake("pypi", 60, URLSAFE)),
        "google_oauth_access": ("ya" + "29.", fake("ya", 80, URLSAFE)),
        "google_oauth_client_secret": ("GOC" + "SPX-", fake("gx", 28, URLSAFE)),
        "google_api_key": ("AI" + "za", fake("ai", 35, URLSAFE)),
        "aws_access_key_id": ("AK" + "IA", fake("ak", 16, UPPER_DIGITS)),
        "slack_token": ("xo" + "xb-", "1234567890-" + fake("sl", 24)),
        "slack_app_token": ("xa" + "pp-", "1-A0123456789-" + fake("sa", 30)),
        "sendgrid": ("S" + "G.", fake("sg1", 22, URLSAFE) + "." + fake("sg2", 43, URLSAFE)),
        "digitalocean": ("do" + "p_v1_", fake("do", 64, HEX)),
        "shopify": ("sh" + "pat_", fake("sh", 32, HEX)),
        "telegram_bot": ("1234567" + "89:", fake("tg", 35)),
        "jwt": ("ey" + "J", fake("j1", 24) + ".ey" + "J" + fake("j2", 30) + "." + fake("j3", 43, URLSAFE)),
    }
    assert set(body) == {name for name, _, _ in VENDOR_TOKEN_SHAPES}
    return [(name, prefix + payload, payload) for name, (prefix, payload) in body.items()]


# --------------------------------------------------------------------------- positive corpus

def _positive_corpus() -> List[Tuple[str, str, str, List[str]]]:
    """(rule name, label, text, secret payloads that must not survive)."""
    cases: List[Tuple[str, str, str, List[str]]] = []

    def add(rule: str, label: str, text: str, *payloads: str) -> None:
        cases.append((rule, label, text, list(payloads)))

    # private_key_block ----------------------------------------------------------------------
    b1, b2 = fake("pem1", 64, B64), fake("pem2", 64, B64)
    add("private_key_block", "pem rsa multi-line",
        f"key file:\n{BEGIN}RSA {PK}-----\n{b1}\n{b2}\n{END}RSA {PK}-----\nthanks", b1, b2)
    add("private_key_block", "openssh",
        f"{BEGIN}OPENSSH {PK}-----\n{b1}\n{END}OPENSSH {PK}-----", b1)
    add("private_key_block", "pgp armor block",
        f"{BEGIN}PGP {PK} BLOCK-----\nComment: fake\n\n{b2}\n={b1[:4]}\n{END}PGP {PK} BLOCK-----", b2)
    add("private_key_block", "json escaped service account",
        '{"type": "service_account", "private_key": "' + f"{BEGIN}{PK}-----\\n{b1}\\n{END}{PK}-----\\n" + '"}', b1)
    add("private_key_block", "truncated without END line",
        f"{BEGIN}EC {PK}-----\n{b1}\n{b2[:40]}\n... [truncated 4000 chars]", b1, b2[:40])

    # authorization_header ---------------------------------------------------------------------
    tok = fake("auth", 40, URLSAFE)
    basic = fake("basic", 24, B64) + "=="
    add("authorization_header", "http header bearer", f"GET / HTTP/1.1\nAuthorization: Bearer {tok}\n", tok)
    add("authorization_header", "json basic", '{"headers": {"Authorization": "Basic ' + basic + '"}}', basic[:-2])
    add("authorization_header", "curl github token scheme",
        f"curl -H 'Authorization: token {tok}' https://api.example.com", tok)
    add("authorization_header", "proxy basic", f"Proxy-Authorization: Basic {basic}", basic[:-2])
    add("authorization_header", "assignment bot scheme", f"authorization=Bot {tok}", tok)

    # bearer_token -----------------------------------------------------------------------------
    add("bearer_token", "prose", f"then call it with bearer {tok} and retry", tok)
    add("bearer_token", "log line", f"[http] sending Bearer {tok[:24]} to upstream", tok[:24])

    # vendor_token -----------------------------------------------------------------------------
    for name, token, payload in _vendor_tokens():
        add("vendor_token", f"{name} prose", f"I found {token} in the logs.", payload)
        add("vendor_token", f"{name} json value", '{"value": "' + token + '", "n": 1}', payload)
        add("vendor_token", f"{name} shell arg", f"curl -d value={token} https://example.com/x", payload)

    # url_userinfo -----------------------------------------------------------------------------
    pw = fake("pw", 18)
    add("url_userinfo", "postgres", f"DATABASE_URL=postgres://app:{pw}@db.internal:5432/app", pw)
    add("url_userinfo", "mysql", f"connect mysql://root:{pw}@127.0.0.1/db now", pw)
    add("url_userinfo", "mongodb+srv", f"mongodb+srv://admin:{pw}@cluster0.example.net/?retryWrites=true", pw)
    add("url_userinfo", "redis empty user", f"REDIS_URL=redis://:{pw}@cache:6379/0", pw)
    add("url_userinfo", "amqp", f"amqp://guest:{pw}@rabbit/vhost", pw)
    add("url_userinfo", "https", f"git clone https://alice:{pw}@example.com/repo.git", pw)
    add("url_userinfo", "ftp", f"ftp://u:{pw}@files.example.org/x.tar", pw)
    p1, p2 = fake("at1", 8), fake("at2", 8)
    add("url_userinfo", "password containing @", f"postgres://app:{p1}@{p2}@db/x", p1, p2)
    user_tok = fake("usertok", 40)
    add("url_userinfo", "token as username", f"remote: https://{user_tok}@github.com/org/repo.git", user_tok)
    add("url_userinfo", "json value", '{"dsn": "postgresql://svc:' + pw + '@db:5432/x"}', pw)

    # capability_fragment / concile_session_cookie --------------------------------------------
    cap = fake("cap", 24, URLSAFE)
    add("capability_fragment", "ui url", "open http://127.0.0.1:8787/#ca" + "p=" + cap, cap)
    add("concile_session_cookie", "cookie pair", "concile_session=" + cap + "; Path=/", cap)
    add("concile_session_cookie", "numbered cookie", "concile_session_2=" + cap, cap)

    # cookie_header ----------------------------------------------------------------------------
    c1, c2 = fake("c1", 32), fake("c2", 24)
    add("cookie_header", "request header", f"Cookie: sid={c1}; csrftoken={c2}\nHost: x", c1, c2)
    add("cookie_header", "set-cookie", f"Set-Cookie: session={c1}; Path=/; HttpOnly; Secure", c1)
    add("cookie_header", "json headers", '{"headers": {"cookie": "auth=' + c1 + '"}}', c1)
    add("cookie_header", "curl", f"curl -H 'Cookie: SESSION={c1}' https://example.com", c1)

    # url_signature ----------------------------------------------------------------------------
    sas = fake("sas", 43, ALNUM) + "%3D"
    sig = fake("s3", 64, HEX)
    add("url_signature", "azure sas",
        "https://acct.blob.core.windows.net/c/f.txt?sv=2022-11-02&ss=b&sp=r&si" + "g=" + sas, sas[:-3])
    add("url_signature", "s3 presigned",
        "https://b.s3.amazonaws.com/k?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Date=20261206T000000Z"
        "&X-Amz-Si" + "gnature=" + sig, sig)
    add("url_signature", "gcs signed", "https://storage.googleapis.com/b/o?X-Goog-Si" + "gnature=" + sig, sig)

    # cli_flag_secret --------------------------------------------------------------------------
    v = fake("cli", 20)
    add("cli_flag_secret", "mysql password", "mysql -u root --pass" + f"word {v} appdb", v)
    add("cli_flag_secret", "token flag", "tool login --tok" + f"en {v}", v)
    add("cli_flag_secret", "quoted api key", 'cli --api-' + 'key "' + v + '" --verbose', v)
    add("cli_flag_secret", "client secret", "vault write --client-sec" + f"ret {v}", v)

    # keyword_assignment -----------------------------------------------------------------------
    aws = fake("aws", 40, B64)
    v = fake("kv", 24)
    add("keyword_assignment", "aws env", "AWS_SECRET_ACCESS_" + "KEY=" + aws, aws)
    add("keyword_assignment", "shell export", "export AWS_SECRET_ACCESS_" + "KEY=" + aws + "\nexport X=1", aws)
    add("keyword_assignment", "aws credentials ini", "[default]\naws_secret_access_" + "key = " + aws, aws)
    add("keyword_assignment", "json api_key", '{"api_' + 'key": "' + v + '"}', v)
    add("keyword_assignment", "json password spaced", '{ "pass' + 'word" : "' + v + '" }', v)
    add("keyword_assignment", "yaml plain", "db:\n  user: app\n  pass" + "word: " + v + "\n", v)
    add("keyword_assignment", "yaml quoted", "  db_pass" + "word: '" + v + "'", v)
    add("keyword_assignment", "toml", "secret_" + 'key = "' + v + '"', v)
    add("keyword_assignment", "python kwarg", 'client.connect(api_' + 'key="' + v + '")', v)
    add("keyword_assignment", "passwd", "passw" + "d=" + v, v)
    add("keyword_assignment", "azure storage connection string",
        "DefaultEndpointsProtocol=https;AccountName=acct;Account" + "Key=" + aws + "==;EndpointSuffix=core.windows.net",
        aws)
    add("keyword_assignment", "azure service bus",
        "Endpoint=sb://ns.servicebus.windows.net/;SharedAccessKeyName=Root;SharedAccess" + "Key=" + aws, aws)
    add("keyword_assignment", "npmrc", "//registry.npmjs.org/:_auth" + "Token=" + v, v)
    add("keyword_assignment", "env _PASS suffix", "DB_PA" + "SS=" + v, v)
    add("keyword_assignment", "client_secret yaml", 'client_sec' + 'ret: "' + v + '"', v)
    add("keyword_assignment", "php arrow", "'pass" + "word' => '" + v + "'", v)
    add("keyword_assignment", "go short decl", 'tok' + 'en := "' + v + '"', v)
    add("keyword_assignment", "x-api-key header", "X-API-" + "Key: " + v, v)
    add("keyword_assignment", "query access_token", "https://api.example.com/v1?access_tok" + "en=" + v + "&x=1", v)
    e1, e2 = fake("esc1", 6), fake("esc2", 8)
    add("keyword_assignment", "json escaped quote", '{"pass' + 'word": "' + e1 + '\\"' + e2 + '"}', e1, e2)
    add("keyword_assignment", "camelCase apiKey", "const cfg = { api" + 'Key: "' + v + '" };', v)
    add("keyword_assignment", "camelCase privateKey", "private" + "Key=" + v, v)
    add("keyword_assignment", "secret with dotted suffix", "app_secret.value = " + v, v)
    add("keyword_assignment", "windows set", "set API_" + "KEY=" + v, v)
    add("keyword_assignment", "powershell env", '$env:GITHUB_TOK' + 'EN = "' + v + '"', v)
    add("keyword_assignment", "short quoted password", '"pass' + 'word": "' + v[:7] + '"', v[:7])
    add("keyword_assignment", "multi-line yaml block",
        "services:\n  api:\n    environment:\n      - SESSION_SECRET=" + v + "\n      - PORT=8080\n", v)
    return cases


POSITIVE = _positive_corpus()


@pytest.mark.parametrize("rule,label,text,payloads", POSITIVE, ids=[f"{r}:{lbl}" for r, lbl, _, _ in POSITIVE])
def test_positive_corpus_redacts_secret(rule, label, text, payloads):
    clear_redaction_cache()
    out = redact_text(text)
    for payload in payloads:
        assert not leaks(payload, out), f"[{rule}/{label}] leaked {payload!r}: {out!r}"
    assert "<REDACTED" in out
    # Redaction is idempotent: already redacted output is a fixed point.
    assert redact_text(out) == out


def test_every_rule_and_vendor_shape_has_positive_cases():
    covered_rules = {rule for rule, _, _, _ in POSITIVE}
    assert covered_rules == {r.name for r in SECRET_RULES}
    covered_shapes = {label.split(" ")[0] for rule, label, _, _ in POSITIVE if rule == "vendor_token"}
    assert covered_shapes == {name for name, _, _ in VENDOR_TOKEN_SHAPES}


def test_exact_outputs_keep_structure():
    pw = fake("exact", 16)
    tok = fake("exact-tok", 40)
    assert redact_text(f"postgres://app:{pw}@db.internal:5432/app") == "postgres://app:<REDACTED>@db.internal:5432/app"
    assert redact_text(f"redis://:{pw}@cache:6379") == "redis://:<REDACTED>@cache:6379"
    # Decision: a bare userinfo that looks like a token (>= 16 chars, no password) is redacted entirely.
    assert redact_text(f"https://{tok}@github.com/o/r.git") == "https://<REDACTED>@github.com/o/r.git"
    assert redact_text('{"api_' + 'key": "' + pw + '"}') == '{"api_key": "<REDACTED>"}'
    assert redact_text("AWS_SECRET_ACCESS_" + "KEY=" + pw) == "AWS_SECRET_ACCESS_KEY=<REDACTED>"
    assert redact_text(f"Authorization: Bearer {tok}") == "Authorization: Bearer <REDACTED>"
    assert redact_text(f"Cookie: sid={pw}; theme=dark") == "Cookie: <REDACTED>"
    assert redact_text("mysql --pass" + f"word {pw} db") == "mysql --password <REDACTED> db"
    # Pre-existing contract (tests/test_concile_perf.py) stays byte-identical.
    assert redact_text("my_api_key: '" + pw + "'") == "my_api_key: '<REDACTED>'"


# --------------------------------------------------------------------------- negative corpus

def _negative_corpus() -> List[str]:
    sha = fake("sha", 40, HEX)
    pub = fake("pub", 64, B64)
    return [
        "The secret to good tests is determinism; keep tokens short.",
        "Use `token_count` to measure usage; token_count = 1234.",
        "password_field = form.fields['pw']",
        "max_tokens: 4096\ntokens=128000",
        "def check(token_type: str) -> bool:\n    return token_type == 'bearer'",
        "if secret_count >= 3 and secret_count == 12345678: pass",
        "secretary: Jonathan Livingston",
        "keyboard_layout: us-international\nmonkey: bananas_and_more",
        "The api_key parameter is optional; see password reset docs.",
        f"commit {sha}",
        "request 550e8400-e29b-41d4-a716-446655440000 finished",
        "aGVsbG8= and dGVzdA== are short base64 strings",
        "https://example.com:8443/path?q=1#frag",
        "http://localhost:5173/@vite/client",
        "https://medium.com/@someone/post-1234567890",
        "ssh://git@github.com/org/repo.git and git@github.com:org/repo.git",
        "mailto:alice@example.com",
        "Contact admin@example.com or visit https://example.com/help today",
        "https://www.npmjs.com/package/@types/node",
        "jdbc:postgresql://db:5432/app?sslmode=require",
        "redis://cache:6379/0 and postgres://db.internal:5432/app",
        "$HOME/.config/concile",
        "export PATH=$HOME/bin:$PATH",
        "export GITHUB_TOKEN=$GITHUB_TOKEN",
        "password: ${DB_PASSWORD}",
        '{"api_key": "${API_KEY}", "password": ""}',
        "set API_KEY=%API_KEY%",
        "token: ${{ secrets.GITHUB_TOKEN }}",
        "# Heading\n\n- item **bold** `code`\n\n| key | value |\n|---|---|\n| a | b |",
        "**Key:** the main insight is caching",
        "Cookie: chocolate chip; cookies are disabled in this browser",
        "Authorization: required for admin routes",
        "basic configuration and basic internationalization support",
        "He was the bearer of bad news.",
        f"{BEGIN}PUBLIC KEY-----\n{pub}\n{END}PUBLIC KEY-----",
        "image@sha256:" + fake("digest", 64, HEX),
        "hf_hub_download npm_config_cache sk-learn risk-assessment desk_live_preview",
        "task-" + "1234567890" + "abcdefghijklmnop",
        "2026-12-06T10:00:00Z 12345678:abc",
        "gh" + "p_short",
        "PWD=/Users/someone/project",
        "--password-file /run/secrets/db --token-limit 4096",
        "git log --oneline -5 && pytest -q -p no:cacheprovider",
        "x-amz-date=20261206T000000Z design=minimal",
        "Bearer short",
        "",
        "short",
    ]


NEGATIVE = _negative_corpus()


@pytest.mark.parametrize("text", NEGATIVE)
def test_negative_corpus_is_unchanged(text):
    clear_redaction_cache()
    assert redact_text(text) == text


# --------------------------------------------------------------------------- engine invariants

def test_triggers_are_lowercase_safe():
    # Triggers are lowercased into the prefilter; uppercase escapes would change meaning.
    for rule in SECRET_RULES:
        for trig in rule.triggers:
            assert not re.search(r"\\[SDWBAZ]", trig), (rule.name, trig)
            re.compile(trig.lower())


def test_prefilter_reaches_every_positive_case():
    for rule, label, text, _ in POSITIVE:
        assert redaction._MAYBE_SECRET_RE.search(text.lower()) is not None, (rule, label)


def test_located_rules_match_plain_sub_exactly():
    """The locator fast path must produce exactly what `pattern.sub` produces."""
    located = [r for r in SECRET_RULES if r.locator is not None]
    assert located, "expected at least one locator-accelerated rule"
    texts = [t for _, _, t, _ in POSITIVE] + NEGATIVE
    rng = random.Random(20261206)
    seps = [" ", "\n", "; ", ", ", "&", "", "\t", ": ", "="]
    for _ in range(400):
        parts = rng.sample(texts, rng.randint(2, 5))
        texts.append("".join(p + rng.choice(seps) for p in parts))
    texts.append("Iİ token=" + fake("unicode", 12) + " İ key: x")  # lowercasing changes length -> fallback
    for rule in located:
        for text in texts:
            expected = rule.pattern.sub(rule.replacement, text)
            got = redaction._sub_located(rule, rule.locator, text, text.lower())
            assert got == expected, (rule.name, text)


# --------------------------------------------------------------------------- structured (nested) keys

# Key names whose values must be redacted whatever their shape, including short and numeric values that
# no text rule would ever match.
SECRET_KEYS = [
    "password", "Password", "PASS" + "WORD", "passwd", "db_password", "passphrase", "smtp_pass",
    "token", "access_token", "refresh_token", "GITHUB_TOKEN", "authToken",
    "secret", "client_secret", "clientSecret", "aws_secret_access_key", "secret.value",
    "api_key", "apiKey", "x-api-key", "access_key", "private_key", "signing_key",
    "authorization", "Authorization", "Proxy-Authorization", "cookie", "Set-Cookie",
    "session_proof", "capability",
]
# Counters, flags and identifiers that merely contain a keyword must stay untouched.
NON_SECRET_KEYS = [
    "max_tokens", "token_count", "input_tokens", "output_tokens", "total_tokens", "tokens",
    "password_required", "password_set", "token_type", "tokenizer", "cookie_consent", "authorization_url",
    "keyboard", "monkey", "cache_key", "lease_key", "key", "credentials", "auth", "pwd", "bypass",
]


@pytest.mark.parametrize("key", SECRET_KEYS)
def test_nested_secret_keys_redact_any_scalar(key):
    short = fake("nested:" + key, 4)
    payload = {
        "outer": {key: short},
        "items": [{key: 4711}, {key: 3.5}, {"meta": {key: "x"}}],
        "tuple": ({key: short + short},),
    }
    out = redaction.redact_nested(payload)
    assert out == {
        "outer": {key: "<REDACTED>"},
        "items": [{key: "<REDACTED>"}, {key: "<REDACTED>"}, {"meta": {key: "<REDACTED>"}}],
        "tuple": [{key: "<REDACTED>"}],
    }


def test_nested_secret_key_redacts_whole_subtree():
    inner = fake("subtree", 12)
    out = redaction.redact_nested(
        {"credentials": {"api_key": {"value": inner, "rotations": [inner, 7]}, "user": "alice"}})
    assert out == {"credentials": {"api_key": {"value": "<REDACTED>", "rotations": ["<REDACTED>", "<REDACTED>"]},
                                   "user": "alice"}}


@pytest.mark.parametrize("key", NON_SECRET_KEYS)
def test_nested_non_secret_keys_are_unchanged(key):
    payload = {key: "plain-value", "list": [{key: 128000}], "nested": {key: 0.25}}
    assert redaction.redact_nested(payload) == payload


def test_nested_secret_keys_keep_flags_empty_values_and_env_references():
    """Booleans/None stay typed presence flags; empty strings and `$VAR` references carry no secret."""
    payload = {
        "api_key": True, "token": None, "password": False, "secret": "",
        "OPENAI_API_KEY": "$" + "OPENAI_API_KEY", "db_password": "${" + "DB_PASSWORD}",
        "auth_token": "%" + "AUTH_TOKEN%",
    }
    assert redaction.redact_nested(payload) == payload


def test_nested_text_rules_still_apply_below_plain_keys():
    payload = fake("nested-text", 32)
    out = redaction.redact_nested({"log": [f"Authorization: Bearer {payload}"], "count": 3})
    assert not leaks(payload, repr(out))
    assert out["count"] == 3


def test_secret_key_names_reuse_the_keyword_rule_table():
    """Single source of truth: every `keyword_assignment` key also redacts as a structured key name."""
    rule = next(r for r in SECRET_RULES if r.name == "keyword_assignment")
    for key in ("api_key", "token", "password", "passwd", "passphrase", "db_pass", "session_proof",
                "capability", "secret_value"):
        value = fake("table:" + key, 12)
        assert rule.pattern.search(f"{key}={value}"), key
        assert redaction.is_secret_key(key), key


def test_nested_redaction_of_benign_snapshot_stays_cheap():
    """Key classification is memoized: a large snapshot-shaped tree pays one dict lookup per key."""
    snapshot = {
        "rooms": [{"room_id": f"room_{i:04d}", "title": f"Room {i}", "pinned": False, "seat_configs": [
            {"handle": "codex", "provider": "codex", "model": "gpt", "access_mode": "read-only", "enabled": True}]}
            for i in range(80)],
        "runs": [{"run_id": f"run_{i}", "status": "completed", "seat_states": {
            "codex": {"status": "completed", "usage": {"input_tokens": i, "output_tokens": i, "max_tokens": 9}}}}
            for i in range(200)],
    }
    redaction.redact_nested(snapshot)  # warm the key memo
    t0 = time.perf_counter()
    for _ in range(20):
        assert redaction.redact_nested(snapshot) == snapshot
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 400.0, f"redact_nested too slow: {elapsed_ms:.1f}ms for 20 snapshots"


# --------------------------------------------------------------------------- performance

@pytest.mark.parametrize(
    "label,blob",
    [
        ("secret suffix word run", "secret_" + "a" * 200_000),
        ("unterminated quoted value", '"pass' + 'word": "' + "a" * 200_000),
        ("scheme without userinfo", "x://" + "a" * 200_000),
        ("many schemes without @", "a://b:" * 30_000),
        ("many keyword hints", "key:" * 50_000),
        ("many pem headers", (BEGIN + PK + "-----") * 5_000),
        ("cookie run", "Cookie: " + "a" * 200_000),
        ("long word run", "x" * 200_000),
    ],
)
def test_adversarial_inputs_stay_linear(label, blob):
    clear_redaction_cache()
    t0 = time.perf_counter()
    redact_text(blob)
    elapsed = time.perf_counter() - t0
    assert elapsed < 2.0, f"{label}: {elapsed:.2f}s"


def test_prefilter_hit_without_secret_stays_cheap():
    """Strings that pass the fast-reject prefilter but hold no secret only pay for cheap guards."""
    samples = [
        f"seat {i}: the key point is https://example.com/docs/{i} and token_count={i}" for i in range(2000)
    ]
    clear_redaction_cache()
    t0 = time.perf_counter()
    for s in samples:
        assert redact_text(s) == s
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 150.0, f"slow path too slow: {elapsed_ms:.1f}ms for 2000 strings"
