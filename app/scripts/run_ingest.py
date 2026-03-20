from __future__ import annotations

import argparse

from app.services.pipeline_runner import run_pipeline


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("inputs", nargs="+", help="CSV 文件或目录")
    parser.add_argument("--sector-map", dest="sector_map_path", default=None)
    args = parser.parse_args()

    run_pipeline(
        inputs=args.inputs,
        sector_map_path=args.sector_map_path,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
