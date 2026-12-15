# Measure local compression

Run `python examples/performance_benchmarking/main.py` from a checkout with
TokenPak installed. The example was checked on Windows 11 Home build 26300
with Python 3.12.11. The script measures the heuristic engine on sample prose,
code, chat and documentation. Replace the fixtures with representative inputs.

The cost table uses illustrative rates and a four-character token estimate.
Actual input and output billing, caching, latency, retry rates and task accuracy
depend on the provider and workload. Check which facts survived before using
a lower budget.
