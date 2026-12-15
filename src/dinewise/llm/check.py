"""`make check-llm` - one real call per configured step, asserting structured output works.

This is the key-arrival checklist, item 1. It exists because "the gateway is implemented" and
"the gateway can talk to the provider you actually hold a key for" are different claims, and
only the second one is worth anything. It makes real calls and costs real money - a few tenths
of a cent - which is why it is a separate target and not part of `make check`.

What it reports is deliberately uncomfortable: which step resolves to which model, whether the
judge is genuinely a different model from the writer, and the measured latency of each. A
config that claims a tier ladder it does not have should be visible here rather than in an
eval result nobody can explain.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time

from pydantic import BaseModel, Field

from dinewise.config import get_settings
from dinewise.llm.router import LLMRouter, Step, router_health
from dinewise.llm.structured import StructuredOutputError, complete_structured
from dinewise.llm.voice import VoiceNotFoundError, load_voice


class _Probe(BaseModel):
    """Small enough to be cheap, structured enough to prove schema compliance.

    `ready` is a bool and `neighborhood` an enum-ish string because a provider that merely
    echoes JSON-shaped text usually gets types wrong, and a probe that only checks
    parseability would pass.
    """

    ready: bool = Field(description="always true")
    neighborhood: str = Field(description="one of: mission, chinatown, bayview")
    party_size: int = Field(ge=1, le=20)


_PROMPT = (
    "A group of four wants dinner in the Mission. Reply with ready=true, "
    "neighborhood='mission', party_size=4."
)


async def _check_step(router: LLMRouter, step: Step, *, verbose: bool) -> tuple[bool, str]:
    model = router.model_for(step)
    started = time.monotonic()
    try:
        result = await complete_structured(
            router, step, _Probe, [{"role": "user", "content": _PROMPT}]
        )
    except StructuredOutputError as exc:
        elapsed = int((time.monotonic() - started) * 1000)
        detail = f"{model:40s} FAIL  {elapsed:>6}ms  {exc}"
        if verbose and exc.raw:
            detail += f"\n      raw: {exc.raw[:300]}"
        return False, detail
    elapsed = int((time.monotonic() - started) * 1000)
    ok = result.ready and result.party_size == 4
    status = "OK  " if ok else "WARN"
    note = "" if ok else f"  (schema valid but content wrong: {result!r})"
    return ok, f"{model:40s} {status}  {elapsed:>6}ms  party_size={result.party_size}{note}"


async def _main(steps: list[Step], *, verbose: bool) -> int:
    settings = get_settings()
    providers = sorted(settings.configured_providers)
    if not providers:
        print(
            "No provider API key is configured. Set one in .env; nothing to check.", file=sys.stderr
        )
        return 2

    router = LLMRouter()
    health = router_health(router)

    print(f"providers with a key : {', '.join(providers)}")
    print(f"active profile       : {health.profile}")
    print(f"judge != writer      : {router.judge_differs_from_writer()}")
    if not router.judge_differs_from_writer():
        # Not fatal, but it must be said out loud: an LLM judge scoring its own family's
        # output is a documented bias, and numbers produced this way carry a caveat.
        print("  WARNING: the judge and the writer resolve to the same model. Judge scores")
        print("  from this configuration are subject to self-preference bias and must be")
        print("  reported with that caveat.")
    try:
        print(f"voice document       : {len(load_voice())} chars")
    except (VoiceNotFoundError, OSError) as exc:
        # A finding to report, not a crash: the model calls below are still worth making,
        # and "the gateway works but the voice file is missing" is a useful thing to learn
        # in one run rather than two.
        print(f"voice document       : MISSING ({exc})")
    print()

    failures = 0
    for step in steps:
        ok, line = await _check_step(router, step, verbose=verbose)
        print(f"  {step.value:12s} {line}")
        if not ok:
            failures += 1

    print()
    if failures:
        print(f"{failures} of {len(steps)} steps failed.")
        return 1
    print(f"All {len(steps)} configured steps returned schema-valid structured output.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--step",
        action="append",
        choices=[s.value for s in Step],
        help="Check only these steps (repeatable). Default: all.",
    )
    parser.add_argument("--verbose", action="store_true", help="Print raw output on failure.")
    args = parser.parse_args()

    steps = [Step(s) for s in args.step] if args.step else list(Step)
    return asyncio.run(_main(steps, verbose=args.verbose))


if __name__ == "__main__":
    raise SystemExit(main())
