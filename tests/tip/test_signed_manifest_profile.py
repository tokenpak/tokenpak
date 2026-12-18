"""The local signed envelope can be verified by both runtimes without sharing private keys."""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tokenpak.tip.manifest_trust import authenticated_manifest


def envelope():
    issued = datetime.now(timezone.utc) - timedelta(seconds=1)
    return json.dumps(
        dict(
            profile="tokenpak.local.handoff.v1",
            issuer="builder",
            recipient="desk-a",
            workspace="café",
            revision="r1",
            session="s1",
            issued=issued.isoformat(),
            expires=(issued + timedelta(seconds=300)).isoformat(),
            sha256=hashlib.sha256(b"sample").hexdigest(),
        ),
        ensure_ascii=False,
        indent=2,
    ).replace("\n", "\r\n")


def sign(wire):
    private = Ed25519PrivateKey.generate()
    public = base64.b64encode(private.public_key().public_bytes_raw()).decode()
    return public, base64.b64encode(private.sign(wire.encode())).decode()


def check(wire, public, signature, **overrides):
    policy = dict(
        key=public,
        grants=[
            dict(workspace="café", recipient="desk-a"),
            dict(workspace="other", recipient="desk-b"),
        ],
        max_lifetime_seconds=300,
    )
    policy.update(overrides)
    return authenticated_manifest(
        wire,
        signature=signature,
        trust=dict(issuers=dict(builder=policy), revoked=[]),
        recipient="desk-a",
    )


def test_receiver_checks_exact_pairs_and_maximum_lifetime():
    wire = envelope()
    key, sig = sign(wire)
    assert check(wire, key, sig) == json.loads(wire)
    for change in [
        dict(max_lifetime_seconds=299),
        dict(max_lifetime_seconds=True),
        dict(grants=[]),
        dict(grants=[dict(workspace="*", recipient="desk-a")]),
        dict(
            grants=[
                dict(workspace="café", recipient="desk-b"),
                dict(workspace="other", recipient="desk-a"),
            ]
        ),
        dict(allow_all=True),
    ]:
        with pytest.raises(ValueError):
            check(wire, key, sig, **change)


def test_detached_envelope_bytes_in_both_directions():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node not installed")
    wire = envelope()
    public, signature = sign(wire)
    # The wire payload is base64 only for transport through the test pipe.
    # Both runtimes sign the original UTF-8 bytes including CRLF.
    script = """
const c = require("crypto");
const data = JSON.parse(require("fs").readFileSync(0, "utf8"));
const message = Buffer.from(data.message, "base64");
const key = c.createPublicKey({
  key:{kty:"OKP", crv:"Ed25519", x:Buffer.from(data.public,"base64").toString("base64url")},
  format:"jwk"
});
if (!c.verify(null, message, key, Buffer.from(data.signature,"base64"))) process.exit(1);
const local = c.generateKeyPairSync("ed25519");
const pub = local.publicKey.export({format:"jwk"});
console.log(JSON.stringify({
  public:Buffer.from(pub.x,"base64url").toString("base64"),
  signature:c.sign(null,message,local.privateKey).toString("base64")
}));
"""
    request = dict(
        public=public, signature=signature, message=base64.b64encode(wire.encode()).decode()
    )
    response = subprocess.run(
        [node, "-e", script],
        input=json.dumps(request).encode(),
        capture_output=True,
        check=True,
        timeout=15,
    )
    signed = json.loads(response.stdout)
    assert check(wire, **signed) == json.loads(wire)
    with pytest.raises(ValueError):
        check(wire.replace("\r\n", "\n"), **signed)
