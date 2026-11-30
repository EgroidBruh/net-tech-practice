"""Report HTTP endpoints exercised by pytest without recording credentials."""

import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

import pytest
from fastapi.testclient import TestClient


UUID_IN_PATH = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I
)


class EndpointReport:
    def __init__(self):
        self.requests = []
        self.phases = defaultdict(dict)
        self.collection_errors = []
        self.lock = Lock()

    def record(self, test, client, request, status=None, error=None):
        with self.lock:
            self.requests.append(
                {
                    "test": test,
                    "endpoint": request.method + " " + UUID_IN_PATH.sub("{id}", request.url.path),
                    "service": getattr(client.app, "title", "ASGI"),
                    "status": status,
                    "error": error,
                }
            )

    def result(self, test):
        phases = self.phases[test]
        if "failed" in phases.values():
            return "failed"
        if "skipped" in phases.values():
            return "skipped"
        return "passed" if phases.get("call") == "passed" else "not_run"

    def documents(self, exit_code):
        grouped = defaultdict(list)
        for request in self.requests:
            grouped[request["endpoint"]].append(request)
        results = {}
        endpoints = []
        priority = ("failed", "not_run", "passed", "skipped")
        for endpoint, requests in sorted(grouped.items()):
            tests = sorted({request["test"] for request in requests})
            outcomes = {self.result(test) for test in tests}
            result = next(value for value in priority if value in outcomes)
            results[endpoint] = result
            endpoints.append(
                {
                    "endpoint": endpoint,
                    "result": result,
                    "requests": len(requests),
                    "http_statuses": dict(sorted(Counter(
                        str(request["status"])
                        for request in requests if request["status"] is not None
                    ).items())),
                    "errors": sorted({request["error"] for request in requests if request["error"]}),
                    "services": sorted({request["service"] for request in requests}),
                    "tests": tests,
                }
            )
        tests = [
            {
                "name": test,
                "result": self.result(test),
                "endpoints": sorted({r["endpoint"] for r in self.requests if r["test"] == test}),
            }
            for test in sorted(self.phases)
        ]
        counts = Counter(test["result"] for test in tests)
        details = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "summary": {
                "tests": len(tests),
                **{name: counts[name] for name in priority},
                "requests": len(self.requests),
                "endpoints": len(results),
                "exit_code": int(exit_code),
            },
            "endpoints": endpoints,
            "tests": tests,
            "collection_errors": self.collection_errors,
        }
        return results, details


def pytest_addoption(parser):
    parser.addoption(
        "--endpoint-report", metavar="PATH", default=None,
        help="Save endpoint results as JSON and write a companion details report.",
    )


def pytest_configure(config):
    config.endpoint_report = EndpointReport()
    config.endpoint_report_written = False


@pytest.fixture(autouse=True)
def record_test_requests(request, monkeypatch):
    if not request.config.getoption("--endpoint-report"):
        return
    report = request.config.endpoint_report
    original = TestClient.send

    def send(client, outgoing, *args, **kwargs):
        try:
            response = original(client, outgoing, *args, **kwargs)
        except Exception as exc:
            report.record(request.node.nodeid, client, outgoing, error=type(exc).__name__)
            raise
        for received in [*response.history, response]:
            report.record(
                request.node.nodeid, client, received.request, received.status_code
            )
        return response

    monkeypatch.setattr(TestClient, "send", send)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    item.config.endpoint_report.phases[item.nodeid][report.when] = report.outcome


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector):
    outcome = yield
    report = outcome.get_result()
    if report.failed:
        collector.config.endpoint_report.collection_errors.append(report.nodeid)


def pytest_sessionfinish(session, exitstatus):
    target = session.config.getoption("--endpoint-report")
    if not target or session.config.option.collectonly:
        return
    path = Path(target).expanduser()
    results, details = session.config.endpoint_report.documents(exitstatus)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        for output, value in [
            (path, results),
            (path.with_name(path.stem + "-details.json"), details),
        ]:
            temporary = output.with_suffix(output.suffix + ".tmp")
            temporary.write_text(
                json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            temporary.replace(output)
        session.config.endpoint_report_written = True
    except OSError as exc:
        session.exitstatus = pytest.ExitCode.INTERNAL_ERROR
        terminal = session.config.pluginmanager.get_plugin("terminalreporter")
        if terminal:
            terminal.write_line(f"Не удалось сохранить JSON-отчет: {exc}", red=True)


def pytest_terminal_summary(terminalreporter, config):
    target = config.getoption("--endpoint-report")
    if target and config.endpoint_report_written:
        terminalreporter.write_line(f"JSON-отчет по endpoint: {target}")
