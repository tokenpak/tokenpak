# Vector databases with TokenPak

Normalize search results into evidence with source IDs, quality and provenance. The example uses a local Pinecone-shaped result. No database is contacted.

## Try it locally

Use a virtual environment from the repository root. Install the core and this adapter from the same checkout. Published versions may differ.

```bash
python -m pip install -e . -e ./packages/tokenpak-vectordb
```

```python
from types import SimpleNamespace
from tokenpak_vectordb import PineconeAdapter

def query(**request):
    assert request["top_k"] == 1
    return {"matches": [{
        "id": "c1", "score": 0.91,
        "metadata": {"path": "test_cart.py", "text": "assert cart([]) == 0"},
    }]}

adapter = PineconeAdapter(SimpleNamespace(query=query), namespace="tests")
batch = adapter.batch_query_as_blocks([[1.0, 0.0]], top_k=1, strict=True)
hit = batch[0][0]
assert hit.metadata["path"] == "test_cart.py"
assert hit.provenance["namespace"] == "tests"
print(hit.content, hit.quality)
```

## Connect a collection

Install the optional client you use, for example `python -m pip install -e . -e "./packages/tokenpak-vectordb[qdrant]"`. Pass an already configured index, collection or client. Choose the metric used by that collection.

| Extra | Adapter | Quality calculation |
| --- | --- | --- |
| `pinecone` | `PineconeAdapter(index)` | Score clamped to 0 through 1. Raw score stays in provenance. |
| `weaviate` | `WeaviateAdapter(client, collection_name)` | Certainty or 1 − distance / 2. Use `distance_metric=True` for distance-only queries. |
| `qdrant` | `QdrantAdapter(client, collection_name)` | Shifted cosine, reciprocal Euclidean distance or sigmoid of dot product. |
| `chroma` | `ChromaAdapter(collection)` | Reciprocal L2 distance, shifted cosine or sigmoid of negative inner-product distance. |

`query_as_blocks` returns a list. `batch_query_as_blocks` keeps input order and records exceptions by query index in `errors`. Set `strict=True` to raise instead. An empty result with an error represents a failed query. A limit of zero skips dispatch.

`VectorBlock.truncate` cuts text by a four-character estimate. For required code, pass the whole block to `ContextPack` as a critical `PackBlock` with a distinct ID. Include the path in the content for visible citations. Similarity scores from unrelated metrics need calibration before comparing indexes.

See the [coding workflow](https://github.com/tokenpak/tokenpak/blob/main/docs/guides/sdk-workflows.md) for a full prompt budget, retention checks and an example that requires no provider. Licensed under Apache-2.0.
