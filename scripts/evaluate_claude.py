#!/usr/bin/env python3
"""Controlled, report-only live evaluation of the configured Claude classifier."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mailtracker.classifier import AIClassificationError, ClaudeClassifier, Directory
from mailtracker.config import Staff, load_config
from mailtracker.mailparse import parse_message

DATASET_PATH = ROOT / "tests" / "classification_evaluation.json"
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens",
                "cache_creation_input_tokens")


class UsageMessages:
    def __init__(self, wrapped, totals):
        self._wrapped = wrapped
        self._totals = totals

    def create(self, **kwargs):
        response = self._wrapped.create(**kwargs)
        usage = getattr(response, "usage", None)
        for key in TOKEN_FIELDS:
            value = getattr(usage, key, 0) if usage is not None else 0
            if type(value) is int and value >= 0:
                self._totals[key] += value
        return response


class UsageClient:
    def __init__(self, wrapped, totals):
        self.beta = SimpleNamespace(messages=UsageMessages(wrapped.beta.messages, totals))


def build_mail(case, received_at):
    message = EmailMessage()
    message["From"] = case["from"]
    message["To"] = ", ".join(case["to"])
    message["Date"] = format_datetime(
        datetime.fromisoformat(received_at).astimezone(ZoneInfo("UTC"))
    )
    message["Message-ID"] = f"<{case['id']}@evaluation.sample.test>"
    message["Subject"] = case["subject"]
    for name, value in case.get("headers", {}).items():
        message[name] = value
    message.set_content(case["body"])
    return parse_message(message.as_bytes())


def task_pairs(expected, actual):
    candidates = []
    for ei, wanted in enumerate(expected):
        terms = [set(re.findall(r"\w+", term.casefold())) for term in wanted["match_terms"]]
        terms = [term for term in terms if term]
        for ai, got in enumerate(actual):
            text = set(re.findall(r"\w+", f"{got.title}\n{got.description}".casefold()))
            score = sum(term <= text for term in terms)
            if score:
                candidates.append((score, ei, ai))
    used_expected, used_actual, pairs = set(), set(), {}
    for _, ei, ai in sorted(candidates, reverse=True):
        if ei not in used_expected and ai not in used_actual:
            used_expected.add(ei)
            used_actual.add(ai)
            pairs[ei] = ai
    return pairs


def parse_rates(args):
    rates = {}
    for name in ("input", "output", "cache_read", "cache_write"):
        try:
            value = Decimal(getattr(args, f"{name}_rate"))
        except (InvalidOperation, TypeError):
            raise ValueError(f"--{name.replace('_', '-')}-rate must be nonnegative") from None
        if not value.is_finite() or value < 0:
            raise ValueError(f"--{name.replace('_', '-')}-rate must be nonnegative")
        rates[name] = value
    try:
        budget = Decimal(args.max_estimated_cost)
    except (InvalidOperation, TypeError):
        raise ValueError("--max-estimated-cost must be positive") from None
    if not budget.is_finite() or budget <= 0:
        raise ValueError("--max-estimated-cost must be positive")
    return rates, budget


def estimate_cost(tokens, rates):
    return (
        Decimal(tokens["input_tokens"]) * rates["input"]
        + Decimal(tokens["output_tokens"]) * rates["output"]
        + Decimal(tokens["cache_read_input_tokens"]) * rates["cache_read"]
        + Decimal(tokens["cache_creation_input_tokens"]) * rates["cache_write"]
    ) / Decimal(1_000_000)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true",
                      help="validate labels and show the case plan without an API call")
    mode.add_argument("--confirm-live", action="store_true",
                      help="explicitly permit one sequential API call per case")
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    parser.add_argument("--dataset", type=Path, default=DATASET_PATH,
                        help="synthetic evaluation JSON located inside tests/")
    parser.add_argument("--output", type=Path, help="optional JSON report path")
    parser.add_argument("--input-rate", help="USD per million uncached input tokens")
    parser.add_argument("--output-rate", help="USD per million output tokens")
    parser.add_argument("--cache-read-rate", help="USD per million cache-read input tokens")
    parser.add_argument("--cache-write-rate", help="USD per million cache-creation input tokens")
    parser.add_argument("--max-estimated-cost", help="stop before the next case after this estimated USD amount")
    args = parser.parse_args()

    dataset_path = args.dataset.resolve()
    tests_root = (ROOT / "tests").resolve()
    if tests_root not in dataset_path.parents or dataset_path.suffix.lower() != ".json":
        raise SystemExit("Evaluation dataset must be a JSON file inside tests/")
    whole = json.loads(dataset_path.read_text(encoding="utf-8"))
    evaluation = whole["live_evaluation"]
    cases, staff_data = evaluation["cases"], evaluation["staff"]
    if not 1 <= len(cases) <= 100 or len({case["id"] for case in cases}) != len(cases):
        raise SystemExit("Evaluation dataset must contain 1 to 100 uniquely named cases")
    addresses = [person["email"] for person in staff_data]
    addresses += [case["from"] for case in cases]
    addresses += [address for case in cases for address in case["to"]]
    addresses += [task["assignee"] for case in cases for task in case["expected"]["tasks"]]
    if not all(address.endswith(".test") for address in addresses):
        raise SystemExit("Evaluation dataset contains a non-synthetic address")

    config_path = args.config.resolve()
    if config_path != ROOT and ROOT not in config_path.parents:
        raise SystemExit("Evaluation config must be inside the development project")
    cfg = load_config(config_path)
    if cfg.get("environment") != "development":
        raise SystemExit("Evaluation requires a development-only configuration")
    ai = cfg.get("ai", {})
    model, effort = ai.get("model"), ai.get("effort", "low")
    if not isinstance(model, str) or not model.strip() or effort not in ("low", "medium", "high"):
        raise SystemExit("Configured model or effort is invalid")

    plan = {
        "dataset": str(dataset_path),
        "case_count": len(cases),
        "staff_count": len(staff_data),
        "model": model,
        "effort": effort,
        "application_ai_enabled": bool(ai.get("enabled")),
        "expected_labels": evaluation["expected_labels"],
        "api_calls_in_plan_mode": 0,
    }
    if args.plan:
        print(json.dumps(plan, indent=2))
        return 0

    if not ai.get("enabled"):
        raise SystemExit("Use a separate development evaluation config with ai.enabled: true")
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        raise SystemExit("Provide an Anthropic credential through the process environment")
    if not all((args.input_rate, args.output_rate, args.cache_read_rate,
                args.cache_write_rate, args.max_estimated_cost)):
        raise SystemExit("Supply current model input/output/cache rates and --max-estimated-cost")
    rates, budget = parse_rates(args)

    import anthropic

    totals = Counter({key: 0 for key in TOKEN_FIELDS})
    sdk_client = anthropic.Anthropic(max_retries=0, timeout=90.0)
    classifier = ClaudeClassifier(
        Directory([Staff(**item) for item in staff_data]),
        model=model,
        effort=effort,
        client=UsageClient(sdk_client, totals),
    )
    started = time.monotonic()
    report = {**plan, "status": "running", "results": []}
    confusion, outcomes = Counter(), Counter()
    task_split_total = task_split_exact = 0
    task_denominator = assignment_correct = deadline_correct = priority_correct = 0
    completion_total = completion_correct = valid_responses = invalid_responses = api_errors = 0
    spent = Decimal(0)

    for case in cases:
        if spent >= budget:
            report["status"] = "stopped_at_estimated_cost_limit"
            break
        case_started = time.monotonic()
        expected = case["expected"]
        row = {"id": case["id"], "category": case["category"]}
        status = "ok"
        try:
            result = classifier.classify(build_mail(case, evaluation["received_at"]))
            actual = result.tasks
            actionable = result.actionable
            valid_responses += 1
            completion_total += 1
            completion_correct += int(result.completes_thread_tasks
                                      is expected["completes_thread_tasks"])
            row.update(
                status=status, actionable=actionable,
                completes_thread_tasks=result.completes_thread_tasks,
                tasks=[{
                    "title": task.title, "description": task.description,
                    "assignee": task.assignee,
                    "priority": task.priority,
                    "due_date": task.due_date.isoformat() if task.due_date else None,
                    "due_reason": task.due_reason,
                } for task in actual],
            )
            outcomes["valid_response"] += 1
        except AIClassificationError as exc:
            actual, actionable = [], False
            code = exc.code
            if code in ("AI_INVALID_RESPONSE", "AI_OUTPUT_LIMIT"):
                status = "invalid_response"
                invalid_responses += 1
                row.update(status=status, code=code, actionable=False, tasks=[])
                outcomes["invalid_response"] += 1
            else:
                status = "classification_error"
                api_errors += 1
                row.update(status=status, code=code)
                outcomes[code] += 1
        except ValueError:
            actual, actionable = [], False
            status = "invalid_response"
            invalid_responses += 1
            row.update(status=status, code="ASSIGNMENT_REJECTED", actionable=False, tasks=[])
            outcomes["assignment_rejected"] += 1
        except Exception as exc:
            actual, actionable = [], False
            status = "operational_error"
            api_errors += 1
            code = type(exc).__name__
            row.update(status=status, code=code)
            outcomes["operational_error"] += 1

        row["elapsed_seconds"] = round(time.monotonic() - case_started, 3)
        report["results"].append(row)
        if status in ("ok", "invalid_response"):
            if expected["actionable"] and actionable:
                confusion["tp"] += 1
            elif expected["actionable"]:
                confusion["fn"] += 1
            elif actionable:
                confusion["fp"] += 1
            else:
                confusion["tn"] += 1
            wanted = expected["tasks"]
            pairs = task_pairs(wanted, actual)
            denom = max(len(wanted), len(actual))
            task_denominator += denom
            task_split_total += 1
            task_split_exact += int(len(wanted) == len(actual))
            for ei, target in enumerate(wanted):
                ai = pairs.get(ei)
                if ai is None:
                    continue
                predicted = actual[ai]
                assignment_correct += int(predicted.assignee == target["assignee"])
                deadline_correct += int(
                    (predicted.due_date.isoformat() if predicted.due_date else None)
                    == target["due_date"]
                )
                priority_correct += int(predicted.priority == target["priority"])
        spent = estimate_cost(totals, rates)

    tp, fp, tn, fn = (confusion[key] for key in ("tp", "fp", "tn", "fn"))
    classification_n = tp + fp + tn + fn
    elapsed = time.monotonic() - started
    report.update({
        "status": report["status"] if report["status"] != "running" else "complete",
        "elapsed_seconds": round(elapsed, 3),
        "processed_cases": len(report["results"]),
        "valid_responses": valid_responses,
        "invalid_responses": invalid_responses,
        "operational_errors": api_errors,
        "outcome_counts": dict(outcomes),
        "classification": {
            "tp": tp, "fp": fp, "tn": tn, "fn": fn,
            "accuracy": (tp + tn) / classification_n if classification_n else None,
            "false_positive_rate": fp / (fp + tn) if fp + tn else None,
            "false_negative_rate": fn / (fn + tp) if fn + tp else None,
            "denominator": classification_n,
            "note": "Invalid classifier responses are counted as no task (fail-closed); operational/API errors are excluded.",
        },
        "task_splitting": {
            "exact_case_count": task_split_exact, "evaluated_case_count": task_split_total,
            "accuracy": task_split_exact / task_split_total if task_split_total else None,
        },
        "assignment_accuracy": assignment_correct / task_denominator if task_denominator else None,
        "deadline_accuracy": deadline_correct / task_denominator if task_denominator else None,
        "priority_accuracy": priority_correct / task_denominator if task_denominator else None,
        "thread_completion_accuracy": completion_correct / completion_total if completion_total else None,
        "task_field_denominator": task_denominator,
        "thread_completion_denominator": completion_total,
        "token_usage": dict(totals),
        "estimated_cost_usd": str(spent.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)),
        "pricing_usd_per_million": {key: str(value) for key, value in rates.items()},
        "configured_cost_stop_usd": str(budget),
        "cost_limit_note": "The runner stops before the next case; an in-flight response can exceed this estimate. Set a provider-side project spend limit before live use.",
    })
    rendered = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        output_path = args.output.resolve()
        if ROOT not in output_path.parents:
            raise SystemExit("Evaluation report must be written inside the development project")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
