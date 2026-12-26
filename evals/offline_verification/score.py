"""Render a blind offline exercise or score one JSON answer on stdin."""

import argparse
import json
from pathlib import Path
import sys


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def load_cases():
    source = Path(__file__).with_name("cases.json").read_text(encoding="utf-8")
    groups = json.loads(source, object_pairs_hook=unique_object)
    if not isinstance(groups, dict) or not groups:
        raise ValueError
    for cases in groups.values():
        if not isinstance(cases, dict) or not cases:
            raise ValueError
        for name, case in cases.items():
            options = case["options"]
            if not isinstance(options, dict) or len(options) < 2 or case["answer"] not in options:
                raise ValueError
            for text in (name, case["question"], case["why"], *options.values()):
                if not isinstance(text, str) or not text.strip():
                    raise ValueError
    return groups


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    try:
        groups = load_cases()
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        parser.error("Neplatná alebo prázdna sada v cases.json.")
    parser.add_argument("split", choices=groups)
    parser.add_argument("--prompt", action="store_true", help="print questions without the key")
    args = parser.parse_args()
    cases = groups[args.split]
    if args.prompt:
        print("Vyber jedinú najlepšiu odpoveď pre každý nezávislý syntetický prípad.")
        print('Vráť iba jeden JSON objekt {"id": "písmeno", ...} so všetkými odpoveďami.')
        for name, case in cases.items():
            print(f"\n{name}: {case['question']}")
            for letter, text in case["options"].items():
                print(f"  {letter}. {text}")
        return 0

    try:
        answers = json.load(sys.stdin, object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        parser.error("Očakáva sa jeden JSON objekt bez duplicitných kľúčov.")
    if not isinstance(answers, dict) or answers.keys() != cases.keys():
        parser.error("Odpovede musia obsahovať presne všetky ID zvolenej sady.")
    for name, letter in answers.items():
        if not isinstance(letter, str) or letter not in cases[name]["options"]:
            parser.error("Každá odpoveď musí byť jedno z ponúknutých písmen.")
    passed = 0
    for name, case in cases.items():
        if answers.get(name) == case["answer"]:
            passed += 1
        else:
            print(f"{name}: {case['answer']} — {case['why']}")
    print(f"{args.split}: {passed}/{len(cases)}")
    return 0 if passed == len(cases) else 1


if __name__ == "__main__":
    sys.exit(main())
