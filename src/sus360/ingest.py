"""Local CLI for source ingestion. No serving/publication side effects."""
import argparse
import json
from pathlib import Path

from .bronze import BronzeStore
from .connectors.http import HttpClient
from .connectors.ibge import HOSTS, IBGEConnector, YEARS

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=["ibge"])
    parser.add_argument("--years", nargs="+", type=int, choices=YEARS, default=[2024])
    parser.add_argument("--output", type=Path, default=Path(".local/bronze"))
    args = parser.parse_args()
    try:
        connector = IBGEConnector(HttpClient(HOSTS), years=tuple(args.years))
        receipt = BronzeStore(args.output).collect(connector)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"Ingestion could not complete: {type(exc).__name__}\n")
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    if not receipt["success"]:
        raise SystemExit(1)

if __name__ == "__main__":
    main()
