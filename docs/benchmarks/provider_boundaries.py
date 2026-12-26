"""Deterministic mock transport boundary probe; no network or model inference."""

import gc
import json
import statistics
import time
import tracemalloc

import httpx
import psutil

from nexuscli.provider import AIClient, ProviderConfig

SIZE = 768
ROWS = 1024
REPEAT = 4
response = json.dumps(
    {
        "data": [
            {"index": i, "embedding": [round((j % 29) / 29, 6) for j in range(SIZE)]}
            for i in range(32)
        ]
    },
    separators=(",", ":"),
).encode()
requests = 0


def handler(request):
    global requests
    requests += 1
    assert len(json.loads(request.content)["input"]) == 32
    return httpx.Response(200, content=response)


client = AIClient(ProviderConfig("ollama"), transport=httpx.MockTransport(handler))
p = psutil.Process()
durations, rss, fds = [], [], []
tracemalloc.start()
for i in range(REPEAT):
    gc.collect()
    t = time.perf_counter()
    result = client.embed(["deterministic fixture text " + str(j) for j in range(ROWS)])
    durations.append(time.perf_counter() - t)
    assert len(result) == ROWS and len(result[-1]) == SIZE
    del result
    gc.collect()
    rss.append(round(p.memory_info().rss / 1024**2, 1))
    fds.append(p.num_fds())
current, peak = tracemalloc.get_traced_memory()
print(
    json.dumps(
        {
            "dimensions": SIZE,
            "rows_per_batch_call": ROWS,
            "repeats": REPEAT,
            "http_requests_mock": requests,
            "seconds": [round(x, 3) for x in durations],
            "median_s": round(statistics.median(durations), 3),
            "rss_after_gc_mib": rss,
            "descriptors": fds,
            "tracemalloc_peak_mib": round(peak / 1024**2, 1),
            "tracemalloc_end_mib": round(current / 1024**2, 1),
        },
        indent=2,
    )
)
