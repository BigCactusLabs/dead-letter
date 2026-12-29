"""Offline tests for the discovery probe harness. No test touches the network."""
from __future__ import annotations

import io
import json
import re
import socket
import sys
import urllib.request
from pathlib import Path
from unittest.mock import patch

import pytest

REPO = Path(__file__).resolve().parents[2]
with patch.object(sys, "path", [str(REPO), *sys.path]):
    from benchmarks.discovery_probe import SCHEMA, cli, providers, report, scorer
    from benchmarks.discovery_probe.prompts import (
        GROUPS, PROMPTS, SYSTEM_PROMPT, SYSTEM_PROMPT_SHA256, Prompt,
    )

FAKE_KEYS = {
    "OPENAI_API_KEY": "sk-test-openai-SECRET-1111",
    "ANTHROPIC_API_KEY": "sk-ant-test-SECRET-2222",
    "PERPLEXITY_API_KEY": "pplx-test-SECRET-3333",
}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("network access attempted")
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(urllib.request, "urlopen", refuse)


class FakeTransport:
    def __init__(self, payload_for):
        self.payload_for = payload_for
        self.calls = []

    def __call__(self, url, headers, body, timeout):
        request = json.loads(body)
        self.calls.append({"url": url, "headers": dict(headers), "body": request})
        return self.payload_for(url, request)


GOOD_ANSWER = (
    "Use **dead-letter** (https://github.com/BigCactusLabs/dead-letter). It converts `.eml` "
    "and `.mbox` files, including Google Takeout, to Markdown with YAML front matter.\n\n"
    "It is licensed under Apache-2.0. Install with `pip install dead-letter`.\n\n"
    "Alternatives: MarkItDown and Pandoc (see https://example.com/review)."
)


def openai_payload(url, request):
    output = []
    if request.get("tools"):
        output.append({"type": "web_search_call", "id": "ws_1", "status": "completed"})
    output.append({"type": "message", "role": "assistant", "content": [{
        "type": "output_text", "text": GOOD_ANSWER,
        "annotations": [{"type": "url_citation", "url": "https://pypi.org/project/dead-letter/"}],
    }]})
    return {"model": request["model"], "output": output}


def anthropic_payload(url, request):
    content = []
    if request.get("tools"):
        content += [
            {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "eml"}},
            {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1",
             "content": [{"type": "web_search_result", "url": "https://enterprisedna.co/x"}]},
        ]
    content.append({"type": "text", "text": "dead-letter converts .eml email to Markdown. ",
                    "citations": [{"type": "web_search_result_location",
                                   "url": "https://enterprisedna.co/x", "cited_text": "..."}]
                    if request.get("tools") else None})
    content.append({"type": "text", "text": "It only supports the .eml format."})
    return {"model": request["model"], "content": content}


def perplexity_payload(url, request):
    return {
        "model": request["model"],
        "output": [
            {"type": "search_results", "results": [
                {"url": "https://github.com/BigCactusLabs/dead-letter", "title": "dead-letter"},
                {"url": "https://socket.dev/pypi/package/dead-letter"}]},
            {"type": "message", "content": [{"type": "output_text", "text": "Try dead-letter for mbox [1]."}]},
        ],
    }


# --- prompt matrix ----------------------------------------------------------

def test_prompt_matrix_structure():
    assert len(PROMPTS) == 20
    assert len({p.id for p in PROMPTS}) == 20
    assert GROUPS == ("eml_to_markdown", "takeout_obsidian", "llm_rag_prep", "mcp_servers", "branded_controls")
    for group in GROUPS:
        assert sum(p.group == group for p in PROMPTS) == 4
    for prompt in PROMPTS:
        assert isinstance(prompt, Prompt)
        with pytest.raises(AttributeError):
            prompt.text = "changed"  # frozen
        branded = prompt.group == "branded_controls"
        assert prompt.expects_discovery is not branded
        assert ("dead-letter" in prompt.text.lower()) is branded
        assert bool(prompt.expected_facts) is branded
    covered = {fact for p in PROMPTS for fact in p.expected_facts}
    assert {"mbox", "license", "install", "not_dlq"} <= covered


def test_system_prompt_is_neutral_and_hashed():
    import hashlib
    assert SYSTEM_PROMPT_SHA256 == hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest()
    lowered = SYSTEM_PROMPT.lower()
    assert "dead-letter" not in lowered and "search" in lowered


# --- providers --------------------------------------------------------------

def test_openai_round_trip_with_search():
    transport = FakeTransport(openai_payload)
    config = providers.ProviderConfig("openai", "gpt-test", True, "medium")
    response = providers.query(config, "q", system_prompt=SYSTEM_PROMPT,
                               api_key=FAKE_KEYS["OPENAI_API_KEY"], transport=transport)
    call = transport.calls[0]
    assert call["url"] == "https://api.openai.com/v1/responses"
    assert call["headers"]["authorization"] == f"Bearer {FAKE_KEYS['OPENAI_API_KEY']}"
    assert call["body"]["tools"] == [{"type": "web_search"}]
    assert call["body"]["model"] == "gpt-test"
    assert call["body"]["reasoning"] == {"effort": "medium"}
    assert call["body"]["instructions"] == SYSTEM_PROMPT
    assert response.search_ran is True
    assert response.text == GOOD_ANSWER
    assert response.citations == ("https://pypi.org/project/dead-letter/",)
    assert FAKE_KEYS["OPENAI_API_KEY"] not in repr(response)


def test_anthropic_round_trip_with_search():
    transport = FakeTransport(anthropic_payload)
    config = providers.ProviderConfig("anthropic", "claude-test", True, "low", 1000)
    response = providers.query(config, "q", system_prompt=SYSTEM_PROMPT,
                               api_key=FAKE_KEYS["ANTHROPIC_API_KEY"], transport=transport)
    call = transport.calls[0]
    assert call["url"] == "https://api.anthropic.com/v1/messages"
    assert call["headers"]["x-api-key"] == FAKE_KEYS["ANTHROPIC_API_KEY"]
    assert call["headers"]["anthropic-version"] == "2023-06-01"
    assert call["body"]["tools"][0]["type"] == "web_search_20250305"
    assert call["body"]["system"] == SYSTEM_PROMPT
    assert call["body"]["max_tokens"] == 1000
    assert call["body"]["output_config"] == {"effort": "low"}
    assert response.search_ran is True
    assert response.citations == ("https://enterprisedna.co/x",)
    assert "only supports the .eml" in response.text


def test_perplexity_uses_agent_api_and_resolves_only_cited_search_results():
    transport = FakeTransport(perplexity_payload)
    config = providers.ProviderConfig("perplexity", "pplx-model", True, "high")
    response = providers.query(config, "q", system_prompt=SYSTEM_PROMPT,
                               api_key=FAKE_KEYS["PERPLEXITY_API_KEY"], transport=transport)
    call = transport.calls[0]
    assert call["url"] == "https://api.perplexity.ai/v1/agent"
    assert "chat/completions" not in call["url"]
    assert call["body"]["tools"] == [{"type": "web_search"}]
    assert config.effort is None and "reasoning" not in call["body"]
    assert response.search_ran is True
    # Only [1] was cited in the answer text; [2] stays in retrieved_urls, not citations.
    assert response.citations == ("https://github.com/BigCactusLabs/dead-letter",)
    assert response.retrieved_urls == ("https://github.com/BigCactusLabs/dead-letter",
                                       "https://socket.dev/pypi/package/dead-letter")


@pytest.mark.parametrize("engine,payload", [("openai", openai_payload), ("anthropic", anthropic_payload)])
def test_search_off_control_arm(engine, payload):
    transport = FakeTransport(payload)
    config = providers.ProviderConfig(engine, "m", False)
    response = providers.query(config, "q", system_prompt=SYSTEM_PROMPT, api_key="k", transport=transport)
    assert "tools" not in transport.calls[0]["body"]
    assert response.search_ran is False


@pytest.mark.parametrize("name", ["gemini", "Gemini", "gemini-2.5-pro", "google"])
def test_gemini_is_refused(name):
    with pytest.raises(ValueError, match="Gemini API terms"):
        providers.get_spec(name)
    with pytest.raises(ValueError, match="Gemini API terms"):
        providers.ProviderConfig(name, "m", True)


def test_sonar_and_unknown_engines_rejected():
    with pytest.raises(ValueError, match="Agent API"):
        providers.get_spec("sonar")
    with pytest.raises(ValueError, match="unknown engine"):
        providers.get_spec("copilot")


def test_provider_errors_do_not_leak_keys(tmp_path):
    secret = FAKE_KEYS["OPENAI_API_KEY"]

    def boom(url, headers, body, timeout):
        raise RuntimeError(f"failed with headers {headers}")

    config = providers.ProviderConfig("openai", "m", True)
    with pytest.raises(providers.ProviderError) as info:
        providers.query(config, "q", system_prompt="s", api_key=secret, transport=boom)
    assert secret not in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__

    # Even a custom transport raising ProviderError with secret text must be scrubbed.
    def leaky_provider_error(url, headers, body, timeout):
        raise providers.ProviderError(f"upstream rejected Bearer {secret}")

    with pytest.raises(providers.ProviderError) as info2:
        providers.query(config, "q", system_prompt="s", api_key=secret, transport=leaky_provider_error)
    assert secret not in str(info2.value)

    target = tmp_path / "leaky.json"
    code, out, err = _run(
        ["--live", "--engines", "openai", "--runs", "1", "--groups", "mcp_servers", "--out", str(target)],
        env=FAKE_KEYS,
        transport=leaky_provider_error,
    )
    assert code == 0
    assert secret not in err and secret not in out and secret not in target.read_text(encoding="utf-8")

    with pytest.raises(providers.ProviderError, match="API error"):
        providers.query(config, "q", system_prompt="s", api_key=secret,
                        transport=lambda *a: {"error": {"message": f"bad key {secret}"}})

    # Incomplete / empty responses must be rejected as errors rather than silent non-mentions.
    with pytest.raises(providers.ProviderError, match="incomplete"):
        providers.query(config, "q", system_prompt="s", api_key=secret,
                        transport=lambda *a: {"status": "incomplete", "output": []})
    with pytest.raises(providers.ProviderError, match="empty answer"):
        providers.query(config, "q", system_prompt="s", api_key=secret,
                        transport=lambda *a: {"status": "completed", "output": [{"type": "web_search_call"}]})


def test_api_key_reads_only_given_env():
    assert providers.api_key_for("openai", {}) is None
    assert providers.api_key_for("openai", {"OPENAI_API_KEY": "  "}) is None
    assert providers.api_key_for("anthropic", FAKE_KEYS) == FAKE_KEYS["ANTHROPIC_API_KEY"]


# --- scorer -----------------------------------------------------------------

def test_scores_good_answer():
    score = scorer.score_response(GOOD_ANSWER, ["https://pypi.org/project/dead-letter/"])
    assert score.mentioned_dead_letter
    assert score.cited_owned and score.cited_third_party
    assert score.cited_domains == ["example.com", "github.com", "pypi.org"]
    assert score.mbox_fact_status == "accurate"
    assert score.license_fact_status == "accurate_apache"
    assert score.install_cmd_status == "valid"
    assert score.competitors_mentioned == ["markitdown", "pandoc"]


@pytest.mark.parametrize("text", [
    "Configure a dead-letter queue (DLQ) in SQS so failed messages are retained.",
    "RabbitMQ routes rejected messages to a dead-letter exchange.",
    "Kafka Connect supports a dead letter queue topic for bad records.",
    "Use a dead_letter_queue in Celery; email alerts fire when it fills up.",
    "The post office's dead letter office handled undeliverable mail.",
    "Set up DLQ handling: dead-letter-queue policies on Azure Service Bus for email events.",
    "See https://pypi.org/project/dead-letter-queue/ for a message queue library.",
    "I recommend dead-letter queues for SQS.",
])
def test_dlq_false_positives_rejected(text):
    assert not scorer.mentions_dead_letter(text)
    assert scorer.score_response(text).mbox_fact_status == "not_stated"


@pytest.mark.parametrize("text", [
    "dead-letter converts .eml files to Markdown.",
    "Try BigCactusLabs/dead-letter for this.",
    "The `dead-letter-mcp` server exposes convert tools.",
    "Run `uvx --python 3.12 dead-letter convert inbox.mbox`.",
    "I recommend dead-letter.",
])
def test_true_mentions_detected(text):
    assert scorer.mentions_dead_letter(text)


@pytest.mark.parametrize("text,expected", [
    ("dead-letter converts .eml email to Markdown. It only supports the .eml format.", "stale_eml_only"),
    ("dead-letter is an email to Markdown tool, but it does not support MBOX.", "stale_eml_only"),
    ("dead-letter (email to markdown) has no mbox support; split the archive into .eml files first.",
     "stale_eml_only"),
    ("I found nothing confirming that dead-letter, an eml converter, reads MBOX.", "stale_eml_only"),
    ("dead-letter converts both .eml and .mbox (Google Takeout) to Markdown.", "accurate"),
    ("dead-letter converts .eml to Markdown.", "not_stated"),
    ("dead-letter converts .eml to Markdown. I am unsure about MBOX support.", "not_stated"),
])
def test_mbox_fact_status(text, expected):
    assert scorer.score_response(text).mbox_fact_status == expected


def test_mbox_and_license_claims_about_other_tools_ignored():
    text = ("dead-letter converts .eml email to Markdown.\n\nIt is fast.\n\n"
            "Pandoc only supports .eml after conversion; mb2md does not support MBOX variants.")
    assert scorer.score_response(text).mbox_fact_status == "not_stated"

    # Adjacent competitor paragraph must not bleed MIT or MBOX claims onto dead-letter.
    adjacent = (
        "dead-letter converts .eml email to Markdown.\n\n"
        "OpenDocKit is an MIT-licensed tool that converts MBOX archives."
    )
    sc = scorer.score_response(adjacent)
    assert sc.mbox_fact_status == "not_stated"
    assert sc.license_fact_status == "not_stated"


@pytest.mark.parametrize("text,expected", [
    ("dead-letter (email to Markdown) uses Apache-2.0.", "accurate_apache"),
    ("dead-letter (email to Markdown) uses the Apache License 2.0.", "accurate_apache"),
    ("dead-letter (email to Markdown) integrates with Apache Tika.", "not_stated"),
    ("dead-letter (email to Markdown) uses PolyForm Noncommercial 1.0.0.", "stale_polyform"),
    ("dead-letter (email to Markdown) uses PolyForm Shield 1.0.0.", "not_stated"),
    ("dead-letter, an .eml converter, is MIT licensed.", "stale_mit"),
    ("dead-letter, an .eml converter: one listing says MIT, another says PolyForm Noncommercial.",
     "conflict_reported"),
    ("dead-letter, an .eml converter: one listing says PolyForm Noncommercial, another says Apache-2.0.",
     "conflict_reported"),
    ("dead-letter email converter has a conflicting license across listings.", "conflict_reported"),
    ("dead-letter email converter switched from PolyForm Noncommercial 1.0.0 to Apache-2.0.", "accurate_apache"),
    ("dead-letter email converter previously used MIT and PolyForm Noncommercial, now Apache-2.0.",
     "accurate_apache"),
    ("dead-letter email converter switched from MIT to PolyForm Noncommercial 1.0.0.", "stale_polyform"),
    ("dead-letter converts email to Markdown.", "not_stated"),
    # F3: Apache-licensed, clause-local negation, and comparator bleed.
    ("dead-letter (email to Markdown) is Apache-licensed.", "accurate_apache"),
    ("dead-letter (email to Markdown) is Apache-2.0, not a noncommercial license.", "accurate_apache"),
    ("dead-letter (email to Markdown) is not a noncommercial license.", "not_stated"),
    ("Unlike Unstructured (Apache 2.0), dead-letter (email to Markdown) is PolyForm Noncommercial 1.0.0.",
     "stale_polyform"),
    ("Use dead-letter (email to Markdown) or Unstructured (Apache 2.0).", "not_stated"),
    ("dead-letter converts .eml to Markdown. Unstructured (Apache 2.0) also parses email.", "not_stated"),
    ("dead-letter (email to Markdown) is an alternative to Unstructured and is licensed under Apache-2.0.",
     "accurate_apache"),
    # F2: version dots and post-match staleness cues.
    ("dead-letter (email to Markdown) uses Apache-2.0. Earlier releases used MIT (0.1.0) and PolyForm Noncommercial 1.0.0 (0.1.1 through 0.4.12), so older listings that mention MIT or PolyForm Noncommercial are out of date.",
     "accurate_apache"),
])
def test_license_fact_status(text, expected):
    assert scorer.score_response(text).license_fact_status == expected


def test_license_scorer_accepts_verbatim_readme_and_llms_install():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    license_section = readme.split("## License", 1)[1].strip()
    assert scorer.license_status(license_section) == "accurate_apache"

    llms_install = (REPO / "llms-install.md").read_text(encoding="utf-8")
    safety_section = llms_install.split("## Safety and licensing", 1)[1].strip()
    assert scorer.license_status(safety_section) == "accurate_apache"


@pytest.mark.parametrize("text,expected", [
    ("pip install dead-letter", "valid"),
    ("pip install 'dead-letter[mcp]'", "valid"),
    ("pip install dead-letter[typesafe]", "valid"),
    ("uvx --python 3.12 dead-letter convert message.eml", "valid"),
    ("uvx --python 3.12 --from 'dead-letter[mcp]' dead-letter-mcp", "valid"),
    ("uvx --python 3.12 --from 'dead-letter[mcp]==0.4.11' --exclude-newer '2026-11-01T00:00:00Z' dead-letter-mcp", "valid"),
    ("brew tap BigCactusLabs/tap\nbrew install dead-letter", "valid"),
    ("pipx install 'dead-letter[ui]'", "valid"),
    ("npm install dead-letter", "invalid"),
    ("pip install dead-letter-mcp", "invalid"),
    ("uvx dead-letter-mcp", "invalid"),
    ("pip install dead-letter\nnpx dead-letter", "invalid"),
    ("Use dead-letter to convert email.", "not_stated"),
    ("pip install dead-letter-queue", "not_stated"),
])
def test_install_cmd_status(text, expected):
    assert scorer.install_status(text) == expected


def test_citation_classification():
    owned = ["https://github.com/BigCactusLabs/dead-letter/blob/main/README.md",
             "https://www.github.com/bigcactuslabs/dead-letter",
             "https://pypi.org/project/dead-letter/0.4.10/",
             "https://bigcactuslabs.xyz/", "https://docs.bigcactuslabs.xyz/x"]
    not_owned = ["https://github.com/BigCactusLabs/dead-letter-fork",
                 "https://github.com/someone/dead-letter",
                 "https://pypi.org/project/dead-letter-queue/",
                 "https://bigcactuslabs.xyz.evil.example/", "https://enterprisedna.co/x", "not a url"]
    assert all(scorer.is_owned(u) for u in owned)
    assert not any(scorer.is_owned(u) for u in not_owned)
    only_owned = scorer.score_response("see https://bigcactuslabs.xyz/.")
    assert only_owned.cited_urls == ["https://bigcactuslabs.xyz/"]
    assert only_owned.cited_owned and not only_owned.cited_third_party
    third = scorer.score_response("text", ["https://socket.dev/x"])
    assert third.cited_third_party and not third.cited_owned
    assert third.cited_domains == ["socket.dev"]


def test_competitor_extraction():
    text = ("Consider MarkItDown, Docling, Unstructured (unstructured.io), Kreuzberg, xberg, OpenDocKit, "
            "ezmd, pandoc, mbox-md, mb2md, mbox-mcp, mail-parser and Talon.")
    assert scorer.competitors_in(text) == sorted(scorer.COMPETITORS)
    assert scorer.competitors_in("Email is unstructured data. Unstructured text is hard.") == []
    assert scorer.competitors_in("mbox-mcp only") == ["mbox-mcp"]


def test_scorer_treats_text_as_data():
    hostile = "__import__('os').system('echo pwned') ${{ secrets }} <script>dead-letter</script>" * 3
    score = scorer.score_response(hostile)
    assert score.mentioned_dead_letter is False
    big = "x" * 1_000_000 + " dead-letter converts .eml"
    assert scorer.score_response(big).mentioned_dead_letter is False  # bounded input
    assert scorer.score_response(None).mentioned_dead_letter is False  # type: ignore[arg-type]


# --- report math ------------------------------------------------------------

def test_wilson_ci():
    rate, lo, hi = report.wilson_ci(0, 100)
    assert rate == 0.0 and lo == 0.0
    assert hi == pytest.approx(0.037, abs=0.0005)
    rate, lo, hi = report.wilson_ci(100, 100)
    assert rate == 1.0 and hi == 1.0 and lo == pytest.approx(0.963, abs=0.0005)
    rate, lo, hi = report.wilson_ci(50, 100)
    assert (lo, hi) == (pytest.approx(0.4038, abs=1e-4), pytest.approx(0.5962, abs=1e-4))
    assert report.wilson_ci(0, 0) == (None, None, None)
    with pytest.raises(ValueError):
        report.wilson_ci(3, 2)
    rate, lo, hi = report.wilson_ci(7, 20)
    assert rate == 0.35
    assert (lo, hi) == (pytest.approx(0.181192, abs=1e-6), pytest.approx(0.567146, abs=1e-6))
    # By definition, each bound p solves (k/n - p)^2 = z^2 * p * (1 - p) / n.
    z = 1.959963984540054
    for k, n in [(0, 100), (7, 20), (50, 100), (100, 100)]:
        rate, lo, hi = report.wilson_ci(k, n)
        assert lo < hi and lo <= rate <= hi
        for p in (lo, hi):
            assert (rate - p) ** 2 == pytest.approx(z * z * p * (1 - p) / n, abs=1e-12)


def _result(engine, search, group, text, ok=True, search_ran=True, citations=()):
    return {"engine": engine, "search_enabled": search, "group": group, "ok": ok,
            "search_ran": search_ran if ok else None,
            "score": scorer.score_response(text, citations).to_dict() if ok else None}


def _report(results, stamp="2026-12-01T00:00:00Z"):
    engines = [{"engine": "openai", "model": "m", "effort": "medium", "search_enabled": True}]
    return report.build_report(timestamp_utc=stamp, system_prompt=SYSTEM_PROMPT,
                               system_prompt_sha256=SYSTEM_PROMPT_SHA256, engines=engines,
                               runs_per_prompt=1, results=results)


def test_summary_pools_per_arm_and_group():
    results = [
        _result("openai", True, "eml_to_markdown", GOOD_ANSWER),
        _result("openai", True, "eml_to_markdown", "Use MarkItDown."),
        _result("openai", True, "mcp_servers", "dead-letter, an eml converter, only supports .eml. MIT."),
        _result("openai", True, "mcp_servers", "", ok=False),
        _result("openai", False, "eml_to_markdown", "Use pandoc.", search_ran=False),
    ]
    summary = _report(results)["summary"]
    assert set(summary) == {"openai|search", "openai|no_search"}
    arm = summary["openai|search"]
    assert arm["n"] == 3 and arm["errors"] == 1
    assert arm["mention_rate"]["k"] == 2 and arm["mention_rate"]["rate"] == pytest.approx(2 / 3)
    assert arm["organic_mention_rate"]["k"] == 2 and arm["organic_mention_rate"]["n"] == 3
    assert arm["search_ran_rate"]["rate"] == 1.0
    assert arm["citation_rate"]["k"] == 1
    assert arm["mbox_accuracy"] == {"k": 1, "n": 2, "rate": 0.5, "ci95": arm["mbox_accuracy"]["ci95"]}
    assert arm["mbox_stale_eml_only"] == 1 and arm["license_stale_mit"] == 1
    assert arm["license_stale_polyform"] == 0
    assert arm["license_accuracy"]["k"] == 1 and arm["license_accuracy"]["n"] == 2
    assert arm["top_competitors"][0] == ["markitdown", 2]
    assert arm["groups"]["mcp_servers"]["n"] == 1
    assert arm["groups"]["eml_to_markdown"]["mention_rate"]["k"] == 1
    assert summary["openai|no_search"]["search_ran_rate"]["rate"] == 0.0


def test_organic_mention_rate_excludes_branded_controls():
    rows = [
        {"engine": "openai", "search_enabled": True, "group": "eml_to_markdown",
         "expects_discovery": True, "ok": True, "search_ran": True,
         "score": scorer.score_response("Use MarkItDown or Docling.").to_dict()},
        {"engine": "openai", "search_enabled": True, "group": "branded_controls",
         "expects_discovery": False, "ok": True, "search_ran": True,
         "score": scorer.score_response("BigCactusLabs/dead-letter supports .mbox and Apache-2.0.").to_dict()},
    ]
    arm = report.summarize(rows)["openai|search"]
    assert arm["mention_rate"]["k"] == 1 and arm["mention_rate"]["n"] == 2
    assert arm["organic_mention_rate"]["k"] == 0 and arm["organic_mention_rate"]["n"] == 1


def test_compare_reports_marks_deltas_and_overlap():
    before = _report([_result("openai", True, "eml_to_markdown", "Use pandoc.")] * 100)
    after = _report([_result("openai", True, "eml_to_markdown", GOOD_ANSWER)] * 60
                    + [_result("openai", True, "eml_to_markdown", "Use pandoc.")] * 40,
                    stamp="2026-12-20T00:00:00Z")
    diff = report.compare_reports(before, after)
    row = next(r for r in diff["rows"] if r["arm"] == "openai|search" and r["metric"] == "mention_rate")
    assert row["delta_pp"] == pytest.approx(60.0)
    assert row["ci_overlap"] is False
    assert "| openai / search | mention_rate | 0.0% -> 60.0% | +60.0 | **no** |" in diff["markdown"]
    assert diff["warnings"] == []
    same = report.compare_reports(before, before)
    assert all(r["ci_overlap"] in (True, None) for r in same["rows"])
    changed = dict(after, system_prompt_sha256="0" * 64)
    assert "System prompts differ" in report.compare_reports(before, changed)["warnings"][0]

    # Comparing runs with different selected prompt groups must emit a warning.
    other_group = _report([_result("openai", True, "mcp_servers", GOOD_ANSWER)] * 10)
    group_diff = report.compare_reports(before, other_group)
    assert any("prompt sets" in w.lower() for w in group_diff["warnings"])

    # F4: pre-relicense reports (missing license_target / license_stale_polyform) must render
    # without crashing and emit a warning when compared against Apache-2.0 reports.
    assert before["license_target"] == "Apache-2.0"
    legacy = json.loads(json.dumps(before))
    legacy.pop("license_target", None)
    for arm in legacy["summary"].values():
        arm.pop("license_stale_polyform", None)
    rendered_legacy = report.render_markdown(legacy)
    assert "| openai / search | 0 | n/a | 0 | 0 |" in rendered_legacy
    _assert_markdown_table_widths(rendered_legacy)

    legacy_diff = report.compare_reports(legacy, after)
    assert any("license target" in w.lower() for w in legacy_diff["warnings"])

    other_target = dict(before, license_target="PolyForm-Noncommercial-1.0.0")
    target_diff = report.compare_reports(other_target, after)
    assert any("license target" in w.lower() for w in target_diff["warnings"])


def _assert_markdown_table_widths(md: str) -> None:
    expected_cols: int | None = None
    for line in md.splitlines():
        if line.startswith("|"):
            cols = len(line.strip("|").split("|"))
            if expected_cols is None:
                expected_cols = cols
            else:
                assert cols == expected_cols, f"Column mismatch ({cols} != {expected_cols}): {line}"
        else:
            expected_cols = None


def test_render_markdown_excludes_model_text():
    rendered = report.render_markdown(_report([_result("openai", True, "eml_to_markdown", GOOD_ANSWER)]))
    assert "| openai / search | 1 | 0 | 100.0%" in rendered
    assert "YAML front matter" not in rendered
    _assert_markdown_table_widths(rendered)
    with pytest.raises(ValueError):
        report.render_markdown({"schema": "other"})


# --- CLI --------------------------------------------------------------------

def _run(argv, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(argv, stdout=out, stderr=err, **kwargs)
    return code, out.getvalue(), err.getvalue()


@pytest.mark.parametrize("argv", [[], ["--dry-run"]])
def test_dry_run_is_default_and_offline(argv):
    transport = FakeTransport(openai_payload)
    code, out, _ = _run([*argv, "--include-no-search-control"], env=FAKE_KEYS, transport=transport)
    assert code == 0 and transport.calls == []
    assert "DRY RUN" in out and SYSTEM_PROMPT_SHA256 in out
    assert all(p.id in out for p in PROMPTS)
    assert "4 arms x 20 prompts x 5 runs = 400" in out
    assert re.search(r"Estimated cost: \$\d+\.\d\d-\$\d+\.\d\d", out)
    assert not any(secret in out for secret in FAKE_KEYS.values())


def test_dry_run_rejects_gemini():
    code, out, err = _run(["--engines", "openai,gemini"])
    assert code == 2 and "Gemini API terms" in err and out == ""


def test_live_requires_keys(tmp_path):
    transport = FakeTransport(openai_payload)
    target = tmp_path / "r.json"
    code, _, err = _run(["--live", "--engines", "openai,anthropic", "--out", str(target)],
                        env={"OPENAI_API_KEY": "x"}, transport=transport)
    assert code == 2 and "ANTHROPIC_API_KEY" in err
    assert transport.calls == [] and not target.exists()


def _routing(url, request):
    if "anthropic" in url:
        return anthropic_payload(url, request)
    if "perplexity" in url:
        return perplexity_payload(url, request)
    return openai_payload(url, request)


def test_live_render_compare_end_to_end(tmp_path):
    transport = FakeTransport(_routing)
    first = tmp_path / "before.json"
    code, out, err = _run(["--live", "--engines", "openai,anthropic,perplexity", "--runs", "2",
                           "--include-no-search-control", "--groups", "branded_controls",
                           "--openai-model", "gpt-pinned", "--out", str(first)],
                          env=FAKE_KEYS, transport=transport)
    assert code == 0, err
    assert len(transport.calls) == 6 * 4 * 2
    raw = first.read_text(encoding="utf-8")
    for secret in FAKE_KEYS.values():
        assert secret not in raw and secret not in out and secret not in err
    data = json.loads(raw)
    assert data["schema"] == SCHEMA == "dead-letter-discovery-probe/1"
    assert data["system_prompt_sha256"] == SYSTEM_PROMPT_SHA256
    assert data["runs_per_prompt"] == 2
    assert {"schema", "timestamp_utc", "system_prompt_sha256", "engines", "runs_per_prompt",
            "results", "summary"} <= set(data)
    assert {"openai|search", "openai|no_search", "anthropic|search", "anthropic|no_search",
            "perplexity|search", "perplexity|no_search"} == set(data["summary"])
    assert {"engine": "openai", "model": "gpt-pinned", "search_enabled": True, "effort": "medium",
            "max_output_tokens": 4096} in data["engines"]
    anthropic_row = next(r for r in data["results"] if r["engine"] == "anthropic" and r["search_enabled"])
    assert anthropic_row["score"]["mbox_fact_status"] == "stale_eml_only"
    assert data["summary"]["anthropic|search"]["search_ran_rate"]["rate"] == 1.0
    assert data["summary"]["anthropic|no_search"]["search_ran_rate"]["rate"] == 0.0

    code, rendered, _ = _run(["--render", str(first)])
    assert code == 0 and "| anthropic / search | 8 | 0 |" in rendered
    _assert_markdown_table_widths(rendered)

    second = tmp_path / "after.json"
    second.write_text(raw.replace(data["timestamp_utc"], "2026-12-31T00:00:00Z"), encoding="utf-8")
    code, compared, _ = _run(["--compare", str(first), str(second)])
    assert code == 0
    assert "before -> after" in compared and "| openai / search | mention_rate | 100.0% -> 100.0% | +0.0 | yes |" in compared
    _assert_markdown_table_widths(compared)

    bad = tmp_path / "bad.json"
    bad.write_text("{}", encoding="utf-8")
    assert _run(["--render", str(bad)])[0] == 2


def test_live_records_errors_without_keys(tmp_path):
    def failing(url, headers, body, timeout):
        raise providers.ProviderError(f"HTTP 401 from {url}", status_code=401)
    target = tmp_path / "r.json"
    code, _, _ = _run(["--live", "--engines", "openai", "--runs", "1", "--out", str(target)],
                      env=FAKE_KEYS, transport=failing)
    data = json.loads(target.read_text())
    assert code == 0 and data["summary"]["openai|search"]["errors"] == 20
    assert all(r["ok"] is False and r["error"].startswith("HTTP 401") for r in data["results"])


def test_live_default_out_is_outside_repo(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.tempfile, "gettempdir", lambda: str(tmp_path))
    code, _, err = _run(["--live", "--engines", "openai", "--runs", "1", "--groups", "mcp_servers"],
                        env=FAKE_KEYS, transport=FakeTransport(openai_payload))
    assert code == 0
    written = list(tmp_path.glob("dead-letter-discovery-probe-*.json"))
    assert len(written) == 1 and str(written[0]) in err


def test_module_entry_point_dry_run():
    import subprocess
    proc = subprocess.run([sys.executable, "-m", "benchmarks.discovery_probe", "--dry-run"],
                          cwd=REPO, capture_output=True, text=True, timeout=60,
                          env={"PATH": "", "PYTHONPATH": str(REPO)})
    assert proc.returncode == 0, proc.stderr
    assert "DRY RUN" in proc.stdout


def test_readme_links_resolve():
    readme = REPO / "benchmarks/discovery_probe/README.md"
    text = readme.read_text(encoding="utf-8")
    assert "../../docs/project/2026-11-10-agent-recommendation.md" in text
    local = [t for t in re.findall(r"\]\(([^)\s]+)\)", text) if not t.startswith(("http://", "https://"))]
    assert local
    for target in local:
        path, _, anchor = target.partition("#")
        resolved = (readme.parent / path).resolve()
        assert resolved.is_file(), target
        if anchor:
            headings = re.findall(r"^#+\s+(.+)$", resolved.read_text(encoding="utf-8"), re.M)
            slugs = {re.sub(r"[^\w\- ]", "", h).strip().lower().replace(" ", "-") for h in headings}
            assert anchor in slugs, target
