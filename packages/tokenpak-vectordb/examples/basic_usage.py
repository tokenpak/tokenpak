# SPDX-License-Identifier: Apache-2.0
"""Convert an offline vector response into a budgeted prompt with a source path."""

from types import SimpleNamespace

from tokenpak_vectordb import PineconeAdapter


def main():
    def query(**request):
        assert request["top_k"] == 1
        return {
            "matches": [
                {
                    "id": "c1",
                    "score": 0.91,
                    "metadata": {"path": "test_cart.py", "text": "assert cart([]) == 0"},
                }
            ]
        }

    adapter = PineconeAdapter(SimpleNamespace(query=query), namespace="tests")
    batch = adapter.batch_query_as_blocks([[1.0, 0.0]], top_k=1, strict=True)
    hit = batch[0][0]
    assert hit.metadata["path"] == "test_cart.py"
    assert hit.provenance["namespace"] == "tests"
    print(hit.content, hit.quality)

    # Carry file identity into the context decision and the receipt.
    from tokenpak import ContextPack, PackBlock

    pack = ContextPack(budget=64)
    pack.add(
        PackBlock(hit.id, "code", hit.metadata["path"] + "\n" + hit.content, priority="critical")
    )
    result = pack.compile(strict=True)
    assert "test_cart.py" in result.text
    print(result.text, result.report.output_tokens)


if __name__ == "__main__":
    main()
