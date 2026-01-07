# GCPsubfinder

Subdomain discovery with Google Custom Search Engine (CSE).

This tool uses adaptive host-prefix sharding against a pre-configured CSE, extracts URLs from results (including snippets and pagemap metadata), then outputs a deterministic JSON with all unique subdomains found.

## Quick Start

Install dependencies:

```bash
pip install -r requirements.txt
```

```bash
python gcpsubfinder.py --cseid YOUR_CSE_ID --api-key YOUR_API_KEY --json-file output.json
```

```bash
python gcpsubfinder.py --cseid YOUR_CSE_ID --api-key YOUR_API_KEY --json-file output.json --resume-file resume.json
```

Create a **Google Custom Search Engine** at https://programmablesearchengine.google.com/, configure the **domain(s)** you want to search (your in-scope domains), then copy the **Search engine ID** and pass it via `--cseid`.

When `--resume-file` is provided, the tool saves the current prefix, page offset, queue, and counters after every page. If you stop the scan, rerun the same command to continue from the exact query and page where it left off.

Create an **API key** for the Custom Search API in GCP: https://console.cloud.google.com/apis/api/customsearch.googleapis.com/metrics

## Output format

```json
{
  "metadata": {
    "cse_id": "abc123",
    "queried_at": "2025-01-01T00:00:00Z",
    "last_updated": "2025-01-01T00:05:00Z",
    "root_token_count": 36,
    "expand_token_count": 39,
    "max_prefix_length": 5,
    "request_count": 1420,
    "query_count": 312,
    "root_query_count": 36,
    "shard_query_count": 276,
    "item_count": 3500,
    "subdomain_count": 420,
    "failed_queries": 2,
    "runtime_seconds": 123.45
  },
  "subdomains": [
    "https://a.example.com",
    "https://b.example.com"
  ]
}
```

## Notes
- This tool is intentionally aggressive and may consume API quota quickly.
- Customize the shard tokens or prefix depth in `gcpsubfinder.py` if you want to tailor coverage.
- Use `--resume-file` to continue from the exact query and page after interruptions.
