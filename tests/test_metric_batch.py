"""Pin transport behavior, vector separation and incomplete-data handling."""

from urllib.parse import parse_qs

import httpx

from copilot.context import PrometheusClient, gather_logs, gather_metrics
from tests.conftest import make_alert


def gather(handler):
    prom = PrometheusClient("http://metrics.invalid")
    prom._client.close()
    with httpx.Client(
        base_url="http://metrics.invalid", transport=httpx.MockTransport(handler)
    ) as client:
        prom._client = client
        return gather_metrics(prom, make_alert())


def vector(*rows):
    return httpx.Response(200, json={"status": "success", "data": {"result": rows}})


def sample(field, value, **labels):
    return {"metric": {"copilot_field": field, **labels}, "value": [1, str(value)]}


def test_one_metrics_snapshot():
    queries = []

    def handle(request):
        queries.append(parse_qs(request.content.decode())["query"][0])
        return vector(
            sample("target_up", 1),
            sample("pg_up", 0),
            sample("request_rate", "NaN"),
            sample("burn_rate_1h", "+Inf"),
            sample("errors_by_route", 2.0048, route="/events", status="503"),
            sample("errors_by_route", "NaN"),
            sample("errors_by_route", 4, route="/purchase", status="500"),
        )

    result = gather(handle)
    assert len(queries) == 1 and queries[0].count("label_replace(") == 13
    assert result["pg_up"] == 0 and result["target_up"] == 1 and result["errors"] == []
    assert result["request_rate"] is None and result["burn_rate_1h"] is None
    assert result["errors_by_route"] == [
        {"route": "/purchase", "status": "500", "rps": 4},
        {"route": "/events", "status": "503", "rps": 2.005},
    ]


def test_get_fallback_retains_partial_results():
    calls = []

    def handle(request):
        calls.append(request.method)
        if request.method == "POST" or "pg_up" in request.url.params["query"]:
            return httpx.Response(422)
        return vector(sample("field", 1))

    result = gather(handle)
    assert calls == ["POST"] + ["GET"] * 13
    assert result["pg_up"] is None and result["target_up"] == 1
    assert result["errors"] == ["pg_up: HTTPStatusError"]


def test_outage_costs_only_one_timeout():
    calls = []

    def handle(request):
        calls.append(request.method)
        raise httpx.ReadTimeout("offline")

    result = gather(handle)
    assert calls == ["POST"] and len(result["errors"]) == 13
    assert result["pg_up"] is None and result["errors_by_route"] == []


def test_local_metrics_only_mode():
    logs = gather_logs(None, make_alert())
    assert logs["disabled"] and not logs["samples"] and logs["total"] == 0
