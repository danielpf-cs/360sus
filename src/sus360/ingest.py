"""Local CLI for source ingestion. No serving/publication side effects."""
import argparse
import json
from pathlib import Path

from .bronze import BronzeStore
from .connectors.http import HttpClient
from .connectors.ibge import HOSTS, IBGEConnector, YEARS
from .connectors.cnes import CNESConnector, CNES_HOSTS, ZIP_MEDIA_TYPES, MAX_ARCHIVE_BYTES

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=["ibge", "cnes"])
    parser.add_argument("--years", nargs="+", type=int, choices=YEARS, default=[2024])
    parser.add_argument("--output", type=Path, default=Path(".local/bronze"))
    args = parser.parse_args()
    try:
        if args.source == "ibge":
            connector = IBGEConnector(HttpClient(HOSTS), years=tuple(args.years))
        else:
            connector = CNESConnector(HttpClient(CNES_HOSTS, timeout=20,
                max_bytes=MAX_ARCHIVE_BYTES, accepted_media_types=ZIP_MEDIA_TYPES), years=tuple(args.years))
        receipt = BronzeStore(args.output).collect(connector)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"Ingestion could not complete: {exc}\n" if isinstance(exc, ValueError) else "Ingestion could not complete: STORAGE_ERROR\n")
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    if not receipt["success"]:
        raise SystemExit(1)

if __name__ == "__main__":
    main()
