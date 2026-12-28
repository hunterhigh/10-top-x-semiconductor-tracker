"""Offline replacement reproducer for the four reported defects.

Uses the repository's Chromium fixture tests. No X session is read.
"""
import argparse
import sys
import unittest
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repo', type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.repo.resolve() / 'tests'))
    from test_x_correctness_browser import CorrectnessTests
    cases = [('identity', 'test_rename_failure_leaves_files_unchanged'),
             ('repost attribution and nested content', 'test_browser_scenarios'),
             ('pinned boundary', 'test_browser_pinned_timeline_scrolls_to_new_post'),
             ('field preservation', 'test_merge_preserves_full_body_and_metadata')]
    failures = 0
    for label, method in cases:
        result = unittest.TestResult()
        CorrectnessTests(method).run(result)
        passed = result.wasSuccessful()
        print(f'{label}: {"OK" if passed else "DEFECT"}')
        for _, trace in result.errors + result.failures:
            print(trace, file=sys.stderr)
        failures += not passed
    print(f'{failures} DEFECT')
    return int(bool(failures))


if __name__ == '__main__':
    raise SystemExit(main())
