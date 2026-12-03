"""Constrained-decoding spike: per-step cost of logits processors on the sampler hook
(mlx-lm 0.32.2), measured on this machine with synthetic logits — no model required."""

import statistics
import time

import mlx.core as mx
from mlx_lm.sample_utils import make_logits_processors, make_sampler

VOCAB = 128256
ALLOW = 1411  # tokens plausible at some point in a short tool-call JSON
BAN_COUNT = VOCAB - ALLOW
logits = mx.random.uniform(shape=(1, VOCAB))
base = mx.random.uniform(shape=(1, VOCAB))  # every trial starts from the same values
tokens = mx.array(list(range(64)))

sampler = make_sampler(temp=0.7, top_p=0.9, top_k=50)
penalties = make_logits_processors(repetition_penalty=1.05)
disallowed = mx.array(list(range(BAN_COUNT)))
ban = mx.full((BAN_COUNT,), -1e9)


def enum_mask(_, logits_ids: mx.array) -> mx.array:
    return logits_ids.at[:, disallowed].add(ban)


def timeit(fn, iterations=500, warmup=25):
    samples = []
    for i in range(iterations + warmup):
        t0 = time.perf_counter()
        fn()
        mx.eval(logits)  # the step is not finished until the array is materialized
        if i >= warmup:
            samples.append((time.perf_counter() - t0) * 1e6)
    return statistics.median(samples)


cases = {
    "sampler only (baseline)": lambda: sampler(base),
    "penalty chain (repetition)": lambda: ([p(tokens, base) for p in penalties], sampler(base)),
    f"enum mask only ({BAN_COUNT} of {VOCAB} banned)": lambda: (
        enum_mask(tokens, base),
        sampler(base),
    ),
    "penalty + enum mask": lambda: (
        [p(tokens, base) for p in penalties],
        enum_mask(tokens, base),
        sampler(base),
    ),
}
print(f"device={mx.default_device()} vocab={VOCAB} banned={BAN_COUNT} iters=500")
for name, fn in cases.items():
    print(f"{name}: {timeit(fn):.1f} us/step")
