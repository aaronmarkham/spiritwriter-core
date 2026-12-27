# 07_deliver_a_skill — a skill for one agent, published where anyone can fetch it

```bash
pip install "spiritwriter[sealed]"
python examples/07_deliver_a_skill/run.py
```

No LLM, no network: a dictionary stands in for IPFS or S3.

1. Aaron signs a skill, encrypts it and publishes it. The public copy shows none of the text.
2. The key to it goes to the builder in an entitlement token, sealed to the builder's public key.
3. The builder opens the token, fetches the skill, and checks that Aaron signed it.

Then three things that have to fail: another agent opening the token, a skill that only says it is from Aaron, and a skill Aaron has withdrawn.

See [Entitlements](../../docs/entitlements.md#checking-who-wrote-it). Tests: `tests/test_delivery.py`.
