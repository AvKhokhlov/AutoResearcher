#!/usr/bin/env python3
import argparse
import json
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--fail", action="store_true")
    args = parser.parse_args()

    config = json.loads(args.config.read_text(encoding="utf-8"))
    prompt = config.get("prompt", "A")
    model_block = config.get("model", {})
    model = (
        model_block.get("name")
        if isinstance(model_block, dict)
        else str(model_block)
    )
    prompt_scores = {"A": 10, "B": 20}
    model_bonus = {"M": 0, "N": 5}
    score = prompt_scores.get(prompt, 0) + model_bonus.get(model, 0) + args.seed

    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "artifact.txt").write_text(
        f"prompt={prompt} model={model} seed={args.seed}\n", encoding="utf-8"
    )
    (args.out_dir / "run.log").write_text(
        f"{'failed' if args.fail else 'completed'} seed={args.seed}\n",
        encoding="utf-8",
    )
    if args.fail:
        (args.out_dir / "metrics.json").write_text(
            json.dumps({"score": 999, "seed": args.seed}), encoding="utf-8"
        )
        sys.stderr.write("simulated failure\n")
        return 1
    (args.out_dir / "metrics.json").write_text(
        json.dumps({"score": score, "seed": args.seed}), encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
