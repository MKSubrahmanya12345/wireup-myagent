"""Command-line Bedrock config check: ``python -m backend.wireup.agent.bedrock_check [--probe]``.

Prints exactly what the backend process sees — every supported variable, where
each value came from, what is missing and how to fix it — then optionally makes
one real 16-token call. Secret values are never printed (names, lengths and
fingerprints only), so the output is safe to paste into an issue or a chat.

Exit codes: 0 configured (and the probe succeeded, when requested), 1 not
configured, 2 configured but the probe failed.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# `python -m backend.wireup.agent.bedrock_check` from the repository root must find the
# package even when only a virtualenv's site-packages is on the path.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Report the AWS Bedrock configuration this process resolves.')
    parser.add_argument('--probe', action='store_true', help='Also make one real, minimal Bedrock call.')
    parser.add_argument('--model', default=None, help='Model id to probe (default: BEDROCK_DEFAULT_MODEL).')
    parser.add_argument('--values', action='store_true', help='Show masked value shapes (still never raw secrets).')
    parser.add_argument('--json', action='store_true', help='Print the raw JSON report.')
    args = parser.parse_args(argv)

    import backend.wireup.agent.bedrock_provider as bedrock_provider

    report = bedrock_provider.diagnostics(include_values=args.values)
    if args.probe:
        report['probe'] = bedrock_provider.probe_sync(args.model)

    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        _print_human(report)

    if not report.get('configured'):
        return 1
    probe = report.get('probe')
    if probe is not None and not probe.get('ok'):
        return 2
    return 0


def _print_human(report: dict) -> None:
    verdict = 'CONFIGURED' if report.get('configured') else 'NOT CONFIGURED'
    print(f'\nAWS Bedrock: {verdict}')
    if report.get('reason'):
        print(f'  reason      : {report["reason"]}')
    print(f'  region      : {report.get("region") or "—"}  ({report.get("region_source") or "no source"})')
    print(f'  auth        : {report.get("auth") or "—"}  ({report.get("auth_source") or "no source"})')

    print('\nVariables')
    for row in report.get('variables') or []:
        state = f'set ({row["length"]} chars)' if row.get('present') else 'missing'
        print(f'  {row["field"]:<13} {state:<20} {row.get("source") or "—"}')
        if row.get('problem'):
            print(f'  {"":13} problem: {row["problem"]}')
        if row.get('value_safe'):
            print(f'  {"":13} value:   {row["value_safe"]}')

    unknown = report.get('unknown_variables') or []
    if unknown:
        print('\nUnrecognised AWS/BEDROCK variables (typos?)')
        for item in unknown:
            print(f'  {item["name"]}  ({item["length"]} chars{", empty" if item["empty"] else ""})')

    sources = report.get('sources') or {}
    print('\nSources')
    print(f'  env files   : {", ".join(sources.get("env_files") and [e.get("path", "") for e in sources["env_files"]] or []) or "none found"}')
    runtime = (sources.get('runtime_file') or {})
    print(f'  runtime file: {runtime.get("path")} ({"present" if runtime.get("exists") else "absent"})')
    chain = report.get('credential_chain') or {}
    print(f'  boto3 chain : {chain.get("method") or chain.get("error") or "unknown"}')

    runtime_info = report.get('runtime') or {}
    print('\nProcess')
    for key in ('service', 'commit', 'branch', 'instance', 'deployment', 'python', 'boto3', 'boot_time', 'external_url'):
        if runtime_info.get(key):
            print(f'  {key:<12}: {runtime_info[key]}')

    if report.get('issues'):
        print('\nIssues')
        for issue in report['issues']:
            print(f'  [{issue.get("severity", "error")}] {issue.get("message")}')
            if issue.get('fix'):
                print(f'      fix: {issue["fix"]}')
    if report.get('notes'):
        print('\nNotes')
        for note in report['notes']:
            print(f'  • {note}')

    probe = report.get('probe')
    if probe is not None:
        print('\nLive probe')
        if probe.get('ok'):
            print(f'  OK  {probe.get("model")} via {probe.get("transport")} in {probe.get("elapsed_ms")} ms'
                  f'  reply={probe.get("reply")!r}')
        else:
            print(f'  FAILED at {probe.get("stage")}: {probe.get("error")}')

    print('\nWhere to plug the keys in')
    for hint in report.get('hints') or []:
        print(f'  • {hint}')
    print()


if __name__ == '__main__':
    raise SystemExit(main())
