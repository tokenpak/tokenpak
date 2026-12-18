"""Fixed, synthetic Node-signed bytes replayed with a test-only historical clock."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone

from tokenpak.cli.commands.context import build_context_parser
from tokenpak.tip import handoff_evidence, manifest_trust

# Created with Node's Ed25519 implementation. The example expired on
# 2025-01-01. The public verification key is only for this fixture.
PAK = '{"pak_id":"pak_reroute_000000000001","pak_type":"handoff","title":"Example","summary":"Recent established state:\\n- A1 Preserve café names.\\n\\nNext request:\\nCheck the report.","scope":{"user":null,"project":"sample","topic":"on_topic"},"source":{"platform":"tokenpak_reroute","source_type":"llm_response","created_at":"2025-01-01T00:00:00Z","source_hash":"9a2f106c0153cb89b4ffaf4b30677a5efd0152e49a32fa0ee87660aeacbfc25c"},"status":"proposed","authority":"llm_generated","confidence":"medium","retention":{"ttl":"session"},"privacy":{"class":"local_only"},"anchors":[],"relationships":{"depends_on":[],"supersedes":[],"related":[],"conflicts_with":[]},"reroute_metadata":{"source_session_id":"sample","model":"example","topic_drift":{"label":"on_topic","score":0.1},"next_task":"Check the report.","tokens_shed":0,"estimated_savings_usd":0,"referenced_files":[]}}'
MANIFEST = '{\r\n  "profile": "tokenpak.local.handoff.v1",\r\n  "issuer": "sample-builder",\r\n  "recipient": "reader",\r\n  "workspace": "sample-repo",\r\n  "revision": "r1",\r\n  "session": "sample",\r\n  "issued": "2025-01-01T00:00:00Z",\r\n  "expires": "2025-01-01T00:10:00Z",\r\n  "required": {\r\n    "A1": "11eded312dddb8535bfaec3559df0220e664713d8ecaa7e191647ead7cc5ce77"\r\n  },\r\n  "sha256": "5517ab8ee54413b35c95422db86e43cf2afc13a594e94d47197cf8d15f54eb42"\r\n}'
SIGNATURE = (
    "ipHni1ZRoBV8SUfUstJQopI8Kf+jOgOhPp5vYJSdiPef1z/7yhN26fY27ZmFZQUvh9M8qTkXQfTEEpqwkQ2MBQ=="
)
PUBLIC_KEY = "cjKrxSyst3a5JuWd004B+dAzy/h112n3gDXyl70i8Qk="
RECEIPT = dict(
    status="verified",
    trust="signed",
    fact_count=1,
    recovered_count=0,
    manifest_sha256="f8316d12249b8f1f2aa28812a4c6577adf34b416fcc8ca1d40d05f3e00f3e0d6",
    pak_sha256="5517ab8ee54413b35c95422db86e43cf2afc13a594e94d47197cf8d15f54eb42",
)


def test_portable_receipt(tmp_path, monkeypatch, capsys):
    class ReplayTime(datetime):
        minute = 5

        @classmethod
        def now(cls, tz=None):
            return datetime(2025, 1, 1, 0, cls.minute, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(handoff_evidence, "datetime", ReplayTime)
    monkeypatch.setattr(manifest_trust, "datetime", ReplayTime)

    def write(name, data):
        path = tmp_path / name
        path.write_bytes(data.encode())
        return str(path)

    registry = dict(
        issuers={
            "sample-builder": dict(
                key=PUBLIC_KEY,
                grants=[dict(workspace="sample-repo", recipient="reader")],
                max_lifetime_seconds=600,
            )
        },
        revoked=[],
    )
    parser = argparse.ArgumentParser()
    build_context_parser(parser.add_subparsers())
    opts = parser.parse_args(
        [
            "context",
            "verify",
            "--receipt-only",
            "--manifest",
            write("manifest", MANIFEST),
            "--pak",
            write("pak", PAK),
            "--signature",
            write("signature", SIGNATURE),
            "--trust",
            write("registry", json.dumps(registry)),
            "--session",
            "sample",
            "--recipient",
            "reader",
            "--workspace",
            "sample-repo",
            "--revision",
            "r1",
        ]
    )
    assert opts.func(opts) == 0
    assert json.loads(capsys.readouterr().out) == RECEIPT
    for changed in [MANIFEST.replace("\r\n", "\n"), MANIFEST + " "]:
        write("manifest", changed)
        assert opts.func(opts) == 2
        assert json.loads(capsys.readouterr().out) == dict(operation="verify", status="blocked")
    write("manifest", MANIFEST)
    ReplayTime.minute = 10
    assert opts.func(opts) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "blocked"
