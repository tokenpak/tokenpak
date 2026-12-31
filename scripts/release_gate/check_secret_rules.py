#!/usr/bin/env python3
"""Check that the secret scan finds a key of each provider that the product knows.

    python3 scripts/release_gate/check_secret_rules.py

It makes values of each form that tokenpak/security/dlp.py finds by its prefix,
puts them into files and runs the installed gitleaks with .gitleaks.toml on them.
Ordinary text in other files must pass. The output names the form, never a value.
Exit 1: a form was missed, or ordinary text was taken for a key. Exit 2: gitleaks
did not run.
"""

from __future__ import annotations

import base64
import json
import random
import string
import subprocess
import tempfile
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[2] / ".gitleaks.toml"
ALNUM = string.ascii_letters + string.digits
URL = ALNUM + "_-"
HEX = "0123456789abcdef"
BASE32 = string.ascii_uppercase + "234567"
SAMPLES = 10
_random = random.Random(20261231)


def _text(length: int, letters: str = URL) -> str:
    return "".join(_random.choice(letters) for _ in range(length))


def _private_key() -> str:
    first, last = (f"-----{edge} PRIVATE KEY-----" for edge in ("BEGIN", "END"))
    return f"{first}\n{_text(200)}\n{last}"


# The forms that need a rule of .gitleaks.toml: the default rules miss some or all of them.
OWN = {
    **{
        f"Anthropic {kind}": lambda kind=kind: f"sk-ant-{kind}-{_text(93)}AA"
        for kind in ("api03", "admin01", "oat01", "ort01", "sid01")
    },
    **{
        f"OpenAI {kind}": lambda kind=kind: f"sk-{kind}-{_text(74)}T3BlbkFJ{_text(74)}"
        for kind in ("proj", "svcacct", "admin")
    },
    "OpenRouter": lambda: f"sk-or-v1-{_text(64, HEX)}",
    "API key with the plain prefix": lambda: f"sk-{_text(48, ALNUM)}",
    "Google API key": lambda: f"AIza{_text(17)}-{_text(17)}",
    "Google client secret": lambda: f"GOCSPX-{_text(28)}",
    "Google login": lambda: f"ya29.{_text(150)}",
    "xAI": lambda: f"xai-{_text(80, ALNUM)}",
    "Groq": lambda: f"gsk_{_text(52, ALNUM)}",
    "Hugging Face": lambda: f"hf_{_text(34, string.ascii_letters)}",
    "Stripe webhook": lambda: f"whsec_{_text(32, ALNUM)}",
    "private key in base64": lambda: base64.b64encode(_private_key().encode()).decode(),
}
# The forms that the default rules of gitleaks find.
DEFAULT = {
    **{
        f"AWS access key {kind}": lambda kind=kind: kind + _text(16, BASE32)
        for kind in ("AKIA", "ASIA", "ABIA", "ACCA")
    },
    **{
        f"GitHub {kind}": lambda kind=kind: f"gh{kind}_{_text(36, ALNUM)}"
        for kind in ("p", "o", "u", "s", "r")
    },
    "GitHub fine-grained": lambda: f"github_pat_{_text(22, ALNUM)}_{_text(59, ALNUM)}",
    "Slack bot": lambda: f"xoxb-{'1' * 12}-{'2' * 12}-{_text(24, ALNUM)}",
    "Slack app": lambda: f"xapp-1-A{_text(10, BASE32)}-{'3' * 13}-{_text(64, HEX)}",
    "Stripe secret": lambda: f"sk_live_{_text(24, ALNUM)}",
    "Stripe restricted": lambda: f"rk_live_{_text(24, ALNUM)}",
    "SendGrid": lambda: f"SG.{_text(22)}.{_text(43)}",
    "GitLab": lambda: f"glpat-{_text(20)}",
    "npm": lambda: f"npm_{_text(36, ALNUM)}",
    "PyPI": lambda: f"pypi-AgEIcHlwaS5vcmc{_text(120)}",
    **{
        f"DigitalOcean {kind}": lambda kind=kind: f"do{kind}_v1_{_text(64, HEX)}"
        for kind in ("p", "o", "r")
    },
    "signed login": lambda: ".".join(
        base64.urlsafe_b64encode(json.dumps(part).encode()).decode().rstrip("=")
        for part in ({"alg": "RS256", "typ": "JWT"}, {"sub": _text(20)}, _text(200))
    ),
    "private key": _private_key,
}
PLACES = {
    "settings line": "X={}\n",
    "JSON file": '{{"x": {{"y": "{}"}}}}\n',
    "text": "Use {} here.\n",
}
AWS_SECRET = {
    "AWS secret, settings line": lambda: f"AWS_SECRET_ACCESS_KEY={_text(40, ALNUM + '/+')}\n",
    "AWS secret, JSON file": lambda: f'{{"SecretAccessKey": "{_text(40, ALNUM + "/+")}"}}\n',
}
ORDINARY = {
    "placeholders": "".join(
        f"{prefix}{'x' * 95}\n"
        for prefix in ("sk-ant-api03-", "sk-proj-", "sk-", "AIza", "ya29.", "xai-", "gsk_", "hf_")
    ),
    "short examples": "sk-ant-... sk-proj-your-key sk-ant-api03-YOUR_KEY_HERE hf_your_token\n",
    "other words with these letters": f"task-{HEX * 3} risk-{'fedcba98' * 5}\n",
    "names without a value": (
        "aws_secret_access_key = os.environ['AWS_SECRET_ACCESS_KEY']\n"
        "secret_key = settings.credentials.aws.secret_access_key\n"
    ),
    "digests": f"sha256:{HEX * 4}\nintegrity sha512-{'Ab3/' * 21}==\n",
    "a certificate": "-----BEGIN CERTIFICATE-----\nTUlJQ2V4YW1wbGU=\n-----END CERTIFICATE-----\n",
}


def samples(forms: dict) -> list[tuple[str, str]]:
    """(form and place, text of a file) for each form."""
    files = [
        (f"{form} ({place})", template.format(value))
        for form, make in forms.items()
        for place, template in PLACES.items()
        for value in (make() for _ in range(SAMPLES))
    ]
    return [(name, text.replace("\n", "\\n", text.count("\n") - 1)) for name, text in files]


def all_samples() -> list[tuple[str, str]]:
    secrets = [(form, make()) for form, make in AWS_SECRET.items() for _ in range(SAMPLES)]
    return samples(OWN) + samples(DEFAULT) + secrets


def found_by_gitleaks(texts: list[str], program: tuple[str, ...]) -> set[int]:
    """The numbers of the texts in which gitleaks finds something."""
    with tempfile.TemporaryDirectory() as folder:
        source, report = Path(folder, "files"), Path(folder, "report.json")
        source.mkdir()
        for number, text in enumerate(texts):
            Path(source, f"{number}.txt").write_text(text, encoding="utf-8", newline="")
        options = ["--redact", "--no-banner", "--exit-code", "0", "--report-format", "json"]
        command = [*program, "detect", "--no-git", "--source", str(source), *options]
        command += ["--config", str(CONFIG), "--report-path", str(report)]
        subprocess.run(command, check=True, capture_output=True)
        return {int(Path(x["File"]).stem) for x in json.loads(report.read_text(encoding="utf-8"))}


def main(program: tuple[str, ...] = ("gitleaks",)) -> int:
    keys, ordinary = all_samples(), list(ORDINARY.items())
    try:
        found = found_by_gitleaks([text for _, text in keys + ordinary], program)
    except (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError) as error:
        print(f"::error::The rules were not checked. gitleaks: {type(error).__name__}.")
        return 2
    missed = sorted({name for number, (name, _) in enumerate(keys) if number not in found})
    wrong = [name for number, (name, _) in enumerate(ordinary, len(keys)) if number in found]
    for name in missed:
        print(f"::error::The secret scan does not find this form: {name}.")
    for name in wrong:
        print(f"::error::The secret scan takes ordinary text for a key: {name}.")
    if missed or wrong:
        return 1
    print(f"OK: the secret scan finds each of {len(OWN | DEFAULT | AWS_SECRET)} forms.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
